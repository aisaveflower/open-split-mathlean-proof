"""Program orchestration: formalize -> red-team gate -> work rounds -> glue.

The orchestrator is a *supervisor*, not a solver.  It reads the desk, asks the
Coordinator what to do, dispatches specialized workers, and lets Lean arbitrate.
Every round is recorded under `logs/rounds/round-XX.json` so a run can be audited
after the fact.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.adk.runners import InMemoryRunner
from google.genai import types

from . import artifacts as A
from .agents import build_agent
from .config import SETTINGS
from .desk import DeskError
from .models import Kind, Level, Program, Status, Unit
from .runtime import Runtime


@dataclass
class RunConfig:
    rounds: int = 6
    issue_budget: int = 18
    builders_per_round: int = 2
    cutters_per_round: int = 1
    concurrency: int = 3
    agent_timeout_s: int = 2400
    deadline_s: int = 4 * 3600          # wall-clock budget for the whole program
    do_formalize: bool = True
    do_gate: bool = True
    stop_when_root_checked: bool = True
    strategy: str = "auto"          # auto | cut-first | prove-first | policy


class Orchestrator:
    def __init__(self, runtime: Runtime, config: RunConfig | None = None):
        self.rt = runtime
        self.cfg = config or RunConfig()
        self.agent_calls = 0
        self.agent_seconds = 0.0
        self.roles: dict[str, int] = {}
        self.rounds: list[dict] = []
        self._deadline_at = 0.0

    # ------------------------------------------------------------ agent calls
    async def run_agent(self, role: str, prompt: str, *, label: str | None = None) -> str:
        # reserve the invocation number *before* any await, so concurrent workers
        # never share an agent name (and therefore never share a lease identity)
        self.agent_calls += 1
        call_no = self.agent_calls
        name = f"{role}_{call_no}"
        agent = build_agent(self.rt, role, name=name)
        runner = InMemoryRunner(agent=agent, app_name=name)
        session = await runner.session_service.create_session(app_name=name, user_id="desk")
        msg = types.Content(role="user", parts=[types.Part(text=prompt)])
        text: list[str] = []
        calls: list[str] = []
        started = time.time()

        async def pump(new_message: types.Content) -> None:
            async for event in runner.run_async(user_id="desk", session_id=session.id, new_message=new_message):
                for fc in event.get_function_calls() or []:
                    calls.append(fc.name or "?")
                if event.is_final_response() and event.content:
                    for part in event.content.parts or []:
                        if part.text and not part.thought:
                            text.append(part.text)

        timed_out = False
        try:
            await asyncio.wait_for(pump(msg), timeout=self.cfg.agent_timeout_s)
            for _ in range(2):
                if "\n".join(text).strip():
                    break
                self.rt.log(role, f"({label or ''}) empty answer; nudging the agent")
                kick = types.Content(role="user", parts=[types.Part(text=(
                    "You ended without a visible answer and without completing the task. "
                    "Continue now: call the required tool (check_lean and then "
                    "propose_statement / submit_cut / submit_proof / record_review, "
                    "whichever your role requires). Do not reply with an empty message."))])
                await asyncio.wait_for(pump(kick), timeout=self.cfg.agent_timeout_s)
        except asyncio.TimeoutError:
            timed_out = True
            self.rt.log(role, f"TIMEOUT after {self.cfg.agent_timeout_s}s ({label or ''})")
        elapsed = time.time() - started
        self.agent_seconds += elapsed
        self.roles[role] = self.roles.get(role, 0) + 1
        out = "\n".join(text).strip()
        self.rt.log(role, f"({label or ''}) {elapsed:.0f}s tools={calls} -> {_short(out)}")
        return out

    # ------------------------------------------------------------ phases
    def ensure_root(self) -> Unit:
        st = self.rt.desk.state()
        if st.program.root_unit and st.program.root_unit in st.units:
            return st.units[st.program.root_unit]
        root = Unit(
            id="root", program=st.program.slug, kind=Kind.prove,
            level=_level_from(st.program.difficulty), statement_name="target_theorem",
            statement="def target_theorem : Prop := True\n",
            points=100, context=st.program.goal,
            sketch="Formalize the problem statement exactly; this is the root of the proof tree.",
        )
        self.rt.desk.add_unit(root)
        return self.rt.desk.state().units["root"]

    async def formalize(self, max_repairs: int = 1) -> bool:
        st = self.rt.desk.state()
        root = st.units[st.program.root_unit or ""]
        if root.notes.get("gate") == "passed" and "True" not in root.statement:
            self.rt.log("orchestrator", "statement already accepted and gated; skipping formalization")
            return True
        self.rt.desk.set_phase("formalize")
        prompt = f"""Program: {st.program.title}
Domain: {st.program.domain}
Difficulty: {st.program.difficulty}

Prose statement (verbatim from the source):
---
{st.program.informal_statement}
---
{f'Claimed answer / answer type: {st.program.informal_answer}' if st.program.informal_answer else ''}

The root gap is `{root.id}`, its Lean name must be `{root.statement_name}`.
Formalize it. Then call `propose_statement` with the `def {root.statement_name} : Prop := ...`.
"""
        for attempt in range(max_repairs + 1):
            reply = await self.run_agent("formalizer", prompt, label=f"statement-{attempt}")
            if self._statement_landed():
                return True
            prompt = ("The tool rejected the statement. Read the error, fix it, and call "
                      "propose_statement again with a statement that compiles.\n\n" + reply[-3000:])
        return self._statement_landed()

    def _statement_landed(self) -> bool:
        st = self.rt.desk.state()
        root = st.units.get(st.program.root_unit or "")
        if root is None:
            return False
        return bool(root.statement and "Prop := True" not in root.statement
                    and root.statement != "def target_theorem : Prop := True\n")

    async def gate(self, max_revisions: int = 2) -> bool:
        self.rt.desk.set_phase("gate")
        root_id = self.rt.desk.state().program.root_unit or ""

        async def ask(attempt: int, extra: str = "") -> tuple[str | None, str]:
            st = self.rt.desk.state()
            root = st.units[root_id]
            prompt = f"""Red-team the root statement of this program.

Prose statement:
---
{st.program.informal_statement}
---

Formal statement now in the desk (`{root.statement_name}`):
```lean
{root.statement}
```

Check *every clause* of the prose: if the prose asks for two things (prove X and
also find/characterize Y), the formal statement must be the conjunction of both.
If a clause is missing, the verdict is `revise`, not `pass`.
Use `check_lean` / `try_counterexample` if you want to test a small case.

End your reply with a JSON object on its own line, exactly:
{{"verdict": "pass|revise|refute", "reason": "<one or two concrete sentences>"}}
You may also call `record_review`; the JSON is enough. A reply without a verdict is
treated as `revise`, never as approval.
{extra}
"""
            reply = await self.run_agent("redteam", prompt, label=f"gate-{attempt}")
            st = self.rt.desk.state()
            gate = st.units[root_id].notes.get("gate")
            if gate is None:
                js = _extract_json(reply)
                verdict = (js or {}).get("verdict", "").lower()
                if verdict in ("pass", "revise", "refute"):
                    self.rt.desk.review(root_id, verdict, str((js or {}).get("reason", ""))[:2000],
                                        "redteam")
                    gate = verdict
            return gate, reply

        for attempt in range(max_revisions + 1):
            gate, reply = await ask(attempt)
            if gate is None:
                gate, reply = await ask(attempt, extra=(
                    "Your previous reply contained no verdict. This time you MUST end with the "
                    "JSON verdict object."))
            if gate == "passed" or gate == "pass":
                self.rt.desk.set_phase("work")
                return True
            if gate is None:
                self.rt.log("orchestrator", "red team produced no verdict twice; treating as revise")
                self.rt.desk.review(root_id, "revise",
                                    "red team produced no verdict; statement not approved", "system")
                gate = "revise"
            if gate in ("revise", "refute"):
                if attempt >= max_revisions:
                    break
                fix_prompt = ("The Red Team did not pass the statement. Take its objection seriously, "
                              "fix the statement with propose_statement (including every clause of the "
                              "prose), and reply with the new statement.\n\n" + reply[-2500:])
                await self.run_agent("formalizer", fix_prompt, label=f"fix-{attempt}")
                self.rt.desk.reset_gate(root_id)
        self.rt.log("orchestrator", "gate failed: statement never approved")
        return False

    # ------------------------------------------------------------ rounds
    def digest(self) -> dict:
        st = self.rt.desk.state()
        gaps = []
        for u in st.units.values():
            rejected_cuts = sum(1 for c in u.cuts if c.verdict == "rejected")
            gaps.append({
                "gap": u.id, "kind": u.kind.value, "level": u.level.value,
                "status": u.status.value, "attempts": u.attempts,
                "children": u.children, "statement_name": u.statement_name,
                "statement": u.statement[:700],
                "failed_proofs": len([f for f in u.failures if f.kind == "lean_error"]),
                "rejected_cuts": rejected_cuts,
                "cut_exhausted": rejected_cuts >= 2,
                "dead": u.dead[-3:],
            })
        return {
            "program": st.program.slug, "title": st.program.title, "phase": st.program.phase,
            "root": st.program.root_unit, "stats": st.stats(), "gaps": gaps,
            "note": "A gap with children closes only through glue, not by a builder.",
        }

    async def plan(self, round_no: int) -> dict:
        st = self.rt.desk.state()
        prompt = f"""Round {round_no}. Current desk state:
```json
{json.dumps(self.digest(), ensure_ascii=False, indent=1)}
```

Issue budget left: {max(0, self.cfg.issue_budget - self.agent_calls)}.
Reply with a JSON object only, no prose:
{{"actions": [{{"type": "cut|prove|refute", "gap": "<gap id>", "why": "<one line>"}}],
 "rationale": "<one line>"}}
"""
        reply = await self.run_agent("coordinator", prompt, label=f"round-{round_no}")
        plan = _extract_json(reply)
        if not plan or "actions" not in plan:
            plan = self._fallback_plan()
        return plan

    def _fallback_plan(self) -> dict:
        st = self.rt.desk.state()
        actions = []
        leaves = [u for u in st.units.values()
                  if u.status in (Status.open, Status.rejected) and u.deps_met(st.units)]
        for u in leaves[: self.cfg.builders_per_round]:
            actions.append({"type": "prove", "gap": u.id, "why": "fallback: buildable leaf"})
        return {"actions": actions, "rationale": "coordinator output unparsable; fallback heuristics"}

    def _apply_strategy(self, plan: dict, round_no: int) -> dict:
        """`cut-first` guarantees at least one decomposition attempt per program."""
        if self.cfg.strategy != "cut-first" or round_no > 1:
            return plan
        st = self.rt.desk.state()
        root = st.units.get(st.program.root_unit or "")
        if root is None or root.children:
            return plan
        actions = [a for a in plan.get("actions") or [] if a.get("type") == "cut"]
        if not actions:
            actions = [{"type": "cut", "gap": root.id, "why": "cut-first strategy"}]
            plan["actions"] = actions + [a for a in plan.get("actions") or []
                                         if a.get("type") != "cut" and a.get("gap") != root.id]
        plan["rationale"] = (plan.get("rationale") or "") + " [strategy=cut-first]"
        return plan

    def _policy_plan(self) -> dict:
        """Deterministic scheduler: prove fresh leaves, cut stuck ones.

        This is the ceiling-oriented policy: it does not spend an LLM call on
        coordination and it never leaves a stuck gap un-cut for more than one round.
        """
        st = self.rt.desk.state()
        leaves = [u for u in st.units.values()
                  if not u.children and u.deps_met(st.units)
                  and u.status in (Status.open, Status.rejected, Status.blocked)]
        leaves.sort(key=lambda u: -u.score)
        actions: list[dict] = []
        cut_ids: set[str] = set()
        # 1) decompose gaps whose direct attempts have plateaued (or are blocked)
        for u in leaves:
            if u.status == Status.blocked or u.attempts >= 2:
                actions.append({"type": "cut", "gap": u.id,
                                "why": f"policy: attempts={u.attempts} status={u.status.value}"})
                cut_ids.add(u.id)
                if len(cut_ids) >= self.cfg.cutters_per_round:
                    break
        # 2) prove the remaining fresh leaves, easiest first
        for u in leaves:
            if u.id in cut_ids:
                continue
            actions.append({"type": "prove", "gap": u.id, "why": "policy: direct attempt"})
            if sum(1 for a in actions if a["type"] == "prove") >= self.cfg.builders_per_round:
                break
        return {"actions": actions, "rationale": "deterministic policy"}

    async def work_round(self, round_no: int) -> dict:
        if self.cfg.strategy == "policy":
            plan = self._policy_plan()
        else:
            plan = self._apply_strategy(await self.plan(round_no), round_no)
            if not plan.get("actions"):
                plan = self._policy_plan()
        record = {"round": round_no, "plan": plan, "dispatched": [], "errors": []}
        jobs: list[tuple[str, str, str, str]] = []
        n_cut = n_prove = n_refute = 0
        cut_gaps = {(a.get("gap") or "") for a in (plan.get("actions") or [])
                    if (a.get("type") or "").lower() == "cut"}
        for action in plan.get("actions") or []:
            kind = (action.get("type") or "").lower()
            gap = action.get("gap") or ""
            if not gap:
                continue
            if kind == "prove" and gap in cut_gaps:
                # one gap cannot be both cut and proved in the same round
                continue
            st = self.rt.desk.state()
            if gap not in st.units:
                record["errors"].append(f"unknown gap {gap}")
                continue
            if kind == "cut":
                if sum(1 for c in st.units[gap].cuts if c.verdict == "rejected") >= self.rt.settings.max_cut_rejections:
                    record["errors"].append(f"{gap}: cut attempts exhausted; skipped")
                    continue
                if n_cut >= self.cfg.cutters_per_round:
                    continue
                actor = f"cutter_{round_no}_{n_cut}"
                prompt = self._cutter_prompt(gap)
                n_cut += 1
            elif kind == "prove":
                if n_prove >= self.cfg.builders_per_round:
                    continue
                actor = f"builder_{round_no}_{n_prove}"
                prompt = self._builder_prompt(gap)
                n_prove += 1
            elif kind == "refute":
                actor = f"redteam_{round_no}_{n_refute}"
                prompt = self._refute_prompt(gap)
                n_refute += 1
            else:
                continue
            try:
                self.rt.desk.bind(actor, gap, lease_seconds=self.rt.settings.max_lease_s)
            except DeskError as exc:
                record["errors"].append(f"{gap}: {exc}")
                continue
            role = "cut" if kind == "cut" else ("redteam" if kind == "refute" else "builder")
            record["dispatched"].append({"role": role, "actor": actor, "gap": gap, "why": action.get("why")})
            jobs.append((role, prompt, actor, gap))
        await self._run_jobs(jobs, record, round_no)
        # a worker that ends without submitting or releasing must not keep the lease.
        # the lease owner is the agent's own generated name, not the dispatch label.
        dispatched_gaps = {a["gap"] for a in record["dispatched"]}
        for gap in dispatched_gaps:
            st = self.rt.desk.state()
            u = st.units.get(gap)
            if u is not None and u.status == Status.claimed and u.lease_owner:
                owner = u.lease_owner
                self.rt.desk.release(owner, gap,
                                     "worker ended without submit_cut/submit_proof/release_gap")
                record["errors"].append(f"{gap}: orphan lease released from {owner}")
        record["glue"] = await self.glue_all()
        for a in record["dispatched"]:
            st = self.rt.desk.state()
            u = st.units.get(a["gap"])
            if u is not None:
                a["status_after"] = u.status.value
        self.rounds.append(record)
        return record

    async def _run_jobs(self, jobs: list[tuple[str, str, str, str]], record: dict,
                        round_no: int = 0) -> None:
        """Event-driven worker pool.

        The old pool awaited every job in the round and only then looked at the
        desk, so a builder that released a gap at t=10 min sat idle until a slow
        sibling finished at t=25 min.  Here each completion is handled at once:
        a released/failed builder immediately enqueues a cutter for that gap, and
        an accepted cut immediately enqueues builders for its fresh children.
        """
        sem = asyncio.Semaphore(max(1, self.cfg.concurrency))
        queue: deque[tuple[str, str, str, str]] = deque(jobs)
        running: set[asyncio.Task] = set()
        meta: dict[asyncio.Task, tuple[str, str, str, str]] = {}
        cut_inflight: set[str] = set()
        proof_inflight: set[str] = {g for r, _, _, g in jobs if r in ("builder", "prove")}
        cut_count = sum(1 for r, _, _, _ in jobs if r == "cut")
        # Auto-cuts are failure-driven, not part of the round's planned cut budget:
        # a deep tree can legitimately need several (root -> h2 -> h3 -> ...).
        auto_cut_cap = max(2, self.cfg.cutters_per_round) + 2 * max(1, self.cfg.builders_per_round)
        auto = 0

        async def one(job: tuple[str, str, str, str]) -> None:
            role, prompt, actor, gap = job
            role_name = "cutter" if role == "cut" else role
            async with sem:
                try:
                    await self.run_agent(role_name, prompt, label=f"{actor}:{gap}")
                except Exception as exc:
                    record["errors"].append(f"{actor}: {type(exc).__name__}: {exc}")

        def past_deadline() -> bool:
            return bool(self._deadline_at) and time.time() >= self._deadline_at

        while queue or running:
            while queue:
                if len(running) >= max(1, self.cfg.concurrency) or past_deadline():
                    break
                job = queue.popleft()
                t = asyncio.create_task(one(job))
                running.add(t)
                meta[t] = job
            if not running:
                break
            timeout = (max(0.0, self._deadline_at - time.time())
                       if self._deadline_at else None)
            done, _ = await asyncio.wait(running, timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if not done:
                # Hard deadline: cancel in-flight agents instead of waiting for
                # their per-agent 2400s timeout to elapse after the run is over.
                for t in running:
                    t.cancel()
                await asyncio.gather(*running, return_exceptions=True)
                break
            for t in done:
                running.discard(t)
                role, _prompt, actor, gap = meta.pop(t)
                if past_deadline():
                    continue
                st = self.rt.desk.state()
                u = st.units.get(gap)
                if u is None:
                    continue
                # A worker that timed out or crashed without submitting/releasing
                # leaves the gap `claimed`; free it now so the auto-cut below can fire.
                if (role in ("builder", "prove", "cut", "strengthener")
                        and u.status == Status.claimed and u.lease_owner):
                    self.rt.desk.release(u.lease_owner, gap,
                                         "worker ended without submit/release")
                    st = self.rt.desk.state()
                    u = st.units.get(gap)
                    if u is None:
                        continue
                if role == "strengthener" and not u.children:
                    self.rt.desk.note_strengthen_attempt(
                        gap, "strengthener released without an accepted S")
                # Builder/strengthener released -> cut this gap NOW.
                if (role in ("builder", "prove", "strengthener") and gap not in cut_inflight
                        and not u.children
                        and u.status in (Status.open, Status.rejected, Status.blocked)):
                    rejected = sum(1 for c in u.cuts if c.verdict == "rejected")
                    if (rejected < self.rt.settings.max_cut_rejections
                            and cut_count < auto_cut_cap):
                        if u.status == Status.blocked:
                            self.rt.desk.reopen(gap)
                        auto += 1
                        actor2 = f"cutter_{round_no}_auto{auto}"
                        try:
                            self.rt.desk.bind(actor2, gap,
                                              lease_seconds=self.rt.settings.max_lease_s)
                        except DeskError as exc:
                            record["errors"].append(f"{gap}: auto-cut bind: {exc}")
                        else:
                            cut_count += 1
                            cut_inflight.add(gap)
                            record["dispatched"].append({
                                "role": "cut", "actor": actor2, "gap": gap,
                                "why": "auto: builder released/failed"})
                            queue.append(("cut", self._cutter_prompt(gap), actor2, gap))
                # Cut/strengthening accepted -> dispatch its fresh children NOW.
                if role in ("cut", "strengthener"):
                    cut_inflight.discard(gap)
                    if u.children:
                        for child in u.children:
                            c = st.units.get(child)
                            if c is None or c.status != Status.open or child in proof_inflight:
                                continue
                            auto += 1
                            actor3 = f"builder_{round_no}_auto{auto}"
                            try:
                                self.rt.desk.bind(actor3, child,
                                                  lease_seconds=self.rt.settings.max_lease_s)
                            except DeskError as exc:
                                record["errors"].append(f"{child}: auto-builder bind: {exc}")
                                continue
                            proof_inflight.add(child)
                            record["dispatched"].append({
                                "role": "builder", "actor": actor3, "gap": child,
                                "why": "auto: child of fresh cut"})
                            queue.append(("builder", self._builder_prompt(child), actor3, child))
                    else:
                        # Cutter gave up without a Lean-rejected proposal: remember
                        # it, and after the second release re-cut the *parent*.
                        self.rt.desk.note_cut_release(
                            actor, gap, "cutter released without an accepted cut")
                        st2 = self.rt.desk.state()
                        u2 = st2.units.get(gap)
                        if (u2 is not None and u2.parent
                                and int(u2.notes.get("cut_releases", 0)) >= 2):
                            p = st2.units.get(u2.parent)
                            if (p is not None and p.accepted_cut
                                    and int(p.notes.get("cut_revisions", 0)) < 2):
                                self.rt.desk.revoke_cut(
                                    p.id, f"child {gap} was released twice")
                                auto += 1
                                if int(p.notes.get("strengthen_attempts", 0)) < 2:
                                    role4 = "strengthener"
                                    actor4 = f"str_l_{round_no}_{auto}"
                                    prompt4 = self._strengthener_prompt(p.id, gap, "released twice")
                                    why4 = "auto: strengthen parent after child released twice"
                                else:
                                    role4 = "cut"
                                    actor4 = f"cutter_{round_no}_re{auto}"
                                    prompt4 = self._cutter_prompt(p.id)
                                    why4 = "auto: re-cut parent after strengthening failed"
                                try:
                                    self.rt.desk.bind(
                                        actor4, p.id,
                                        lease_seconds=self.rt.settings.max_lease_s)
                                except DeskError as exc:
                                    record["errors"].append(
                                        f"{p.id}: re-cut bind: {exc}")
                                else:
                                    record["dispatched"].append({
                                        "role": role4, "actor": actor4, "gap": p.id,
                                        "why": why4})
                                    queue.append((role4, prompt4, actor4, p.id))

    async def glue_all(self, max_rounds: int = 3) -> list[dict]:
        """Close every parent whose children are checked, bottom-up."""
        out: list[dict] = []
        for _ in range(max_rounds):
            ready = self.rt.desk.ready_for_glue()
            if not ready:
                break
            for unit in ready:
                res = self._glue_one(unit.id)
                out.append(res)
                self.rt.log("glue", f"{unit.id}: {res}")
        return out

    def _glue_one(self, unit_id: str) -> dict:
        st = self.rt.desk.state()
        unit = st.units[unit_id]
        cut = next((c for c in unit.cuts if c.id == unit.accepted_cut), None)
        if cut is None:
            return {"gap": unit_id, "ok": False, "error": "no accepted cut"}
        hyps = [st.units[c] for c in cut.child_ids if c in st.units]
        proofs = {}
        for h in hyps:
            p = next((p for p in reversed(h.proofs) if p.lean_ok and p.source), None)
            if p is None:
                return {"gap": unit_id, "ok": False, "error": f"child {h.id} has no passing proof"}
            proofs[h.id] = p.source
        self.rt.sync()
        res = self.rt.verifier.check_glue(unit, hyps, cut.id, cut.reduction_source, proofs,
                                          timeout=self.rt.settings.lean_timeout_s,
                                          log_path=self.rt._log_path(f"glue-{unit_id}"))
        self.rt.lean_checks += 1
        self.rt.lean_seconds += res.seconds
        if not res.ok:
            self.rt.desk.attach_assembly(unit_id, {}, A.glue_name(unit_id), False, res.feedback())
            return {"gap": unit_id, "ok": False, "error": res.feedback()[:600]}
        axioms = res.axioms.get(A.glue_name(unit_id)) or []
        self.rt.desk.close_with_glue(unit_id, A.glue_name(unit_id), axioms, res.seconds)
        self.rt.log("glue", f"CLOSED {unit_id} ({res.seconds:.0f}s, axioms={axioms})")
        return {"gap": unit_id, "ok": True, "seconds": round(res.seconds, 1), "axioms": axioms}

    # ------------------------------------------------------------ prompts
    def _common_header(self, gap: str) -> str:
        st = self.rt.desk.state()
        u = st.units[gap]
        dead = "\n".join(f"  - {d}" for d in u.dead[-6:]) or "  (none)"
        return f"""Program: {st.program.title} ({st.program.domain}, {st.program.difficulty})
Root goal: {st.program.goal}
---
Gap `{gap}` ({u.kind.value}/{u.level.value}), status {u.status.value}, attempts {u.attempts}.
Lean statement (frozen, in `Program/Prog/Statements.lean`):
```lean
{u.statement}
```
Parent: {u.parent or '(root)'}
Dead ends already recorded:
{dead}
---
"""

    def _cutter_prompt(self, gap: str) -> str:
        u = self.rt.desk.state().units.get(gap)
        dead = [d for d in (u.dead if u else []) if d][-4:]
        dead_block = ""
        if dead:
            dead_block = (
                "\nPreviously failed sub-goals / decompositions for this gap "
                "(do NOT propose them again; choose a different cut):\n"
                + "\n".join(f"- {d[:300]}" for d in dead) + "\n")
        strategies = [
            "direct induction: isolate a base case and a step",
            "strong induction / auxiliary invariant: strengthen the hypothesis to all smaller parameters",
            "double counting or shadow: count a richer object (embedding, shadow, rooted copy)",
            "case split on the extremal or structural configuration",
        ]
        strat = strategies[int(u.notes.get("cut_releases", 0)) % len(strategies)] if u else strategies[0]
        return self._common_header(gap) + f"""
Your task: reduce `{gap}` to 2-4 strictly easier, independent Lean propositions and have
Lean verify the reduction.
Preferred decomposition strategy for this attempt: {strat}.
{dead_block}
1. First call `request_specific_gap` with gap "{gap}" to take the lease.
2. Sketch the mathematical proof architecture in 3-6 sentences before writing code.
3. Write each hypothesis as `def <gap>_h1 : Prop := ...` etc. (you will pass them to
   `submit_cut` as `hypotheses=[{{"statement_name": ..., "statement": ..., "rationale": ...}}]`).
4. Write the reduction body. The desk wraps it as
   `theorem red_<cut> (h1 : <H1>) (h2 : <H2>) ... : <gap> := by <body>`
   Hypotheses are `def`s; the harness unfolds them with `dsimp only [...] at h1 h2`
   before your body, so `obtain`/`linarith` see their real structure.
   If the goal is `∃ S : Finset α, ...`: `obtain` one witness per hypothesis, build
   the literal `{{x1, x2, x3, x4}}`, and close the cardinality with
   `Finset.card_insert_of_notMem` (capital M in this Mathlib) and `omega`;
   do not use the old `card_insert_of_not_mem` spelling.
5. Iterate with `check_lean` if useful, then `submit_cut`.
6. If no honest reduction exists, `release_gap` with a precise reason.

Do not submit a reduction whose hypotheses assume the goal, and do not submit `sorry`.
"""

    def _strengthener_prompt(self, gap: str, failed_child: str = "", reason: str = "") -> str:
        u = self.rt.desk.state().units.get(gap)
        dead = [d for d in (u.dead if u else []) if d][-3:]
        dead_block = ""
        if dead:
            dead_block = ("\nFailed decompositions (do NOT repeat them):\n"
                          + "\n".join(f"- {d[:240]}" for d in dead) + "\n")
        return self._common_header(gap) + f"""
The gap `{gap}` could not be proved, and its decomposition child `{failed_child}` was
released as hard as the parent ({reason}). Do NOT cut `{gap}` again: cut cannot escape
a hard core that is the parent itself.

Your job is to STRENGTHEN the statement: propose S with a Lean proof `S ⇒ {gap}`,
where S keeps an auxiliary object that the failed induction step lost.
{dead_block}
Generic patterns (pick one; there is no problem-specific answer here):
* add an auxiliary parameter: root edge, subtree, prefix, partial sum;
* strengthen the induction hypothesis to all smaller parameters t' ≤ t;
* count richer objects (embeddings / rooted copies / ordered tuples) instead of edges;
* expose the invariant lost by the failed step and conjoin it to S.

Protocol:
1. `request_specific_gap("{gap}")`.
2. Write `def {gap}_strong : Prop := ...` and the reduction body proving
   `Program.{u.statement_name if u else gap}` from `h1 : {gap}_strong`.
3. `check_lean` the reduction, then `submit_strengthen(gap, statement, reduction, rationale)`.
S must be strictly stronger than {gap}; Lean verifies `S ⇒ {gap}`.
If no strengthening works after real effort, `release_gap` with a precise reason.
"""

    def _builder_prompt(self, gap: str) -> str:
        stmt_name = self.rt.desk.state().units[gap].statement_name
        return self._common_header(gap) + f"""
Your task: prove `{gap}` in Lean 4 and submit it.

1. `request_specific_gap` with gap "{gap}".
2. Plan the proof. Then write a complete proof of `{A.proved_name(gap)} : Program.{stmt_name}`
   (the statement is `Program.{stmt_name}` in `Program/Prog/Statements.lean`).
   If the goal is `∃ x, a < x ∧ x < b ∧ f x = 0` and a sign change is available,
   use Mathlib's `intermediate_value_Ioo` (or `intermediate_value_Ioo'` for the
   reverse sign) with `ContinuousOn f (Icc a b)`; do not reprove IVT by hand.
3. Iterate with `check_lean` until it compiles cleanly with no `sorry`.
4. `submit_proof` with gap "{gap}" and the code. Lean's verdict is final.
5. If you cannot finish, `release_gap` with a precise reason (what blocked you, what you
   tried). Do not fake a proof, and do not weaken the statement.
"""

    def _refute_prompt(self, gap: str) -> str:
        return self._common_header(gap) + f"""
Your task: attack `{gap}`. Try to prove its negation in Lean (`¬ <statement>`), or find a
concrete counterexample and check it with `check_lean`. If the statement is fine, say so
with the strongest small-case evidence you produced.
"""

    # ------------------------------------------------------------ main
    async def run(self) -> dict:
        cfg = self.cfg
        self.rt.log("orchestrator", f"program {self.rt.program.slug} ({cfg.rounds} rounds max)")
        self.rt.desk.set_phase("ingest", "started")
        root = self.ensure_root()
        self.rt.sync()
        if cfg.do_formalize:
            ok = await self.formalize()
            self.rt.log("orchestrator", f"formalization {'ok' if ok else 'INCOMPLETE'}")
        if cfg.do_gate:
            ok = await self.gate()
            self.rt.log("orchestrator", f"red-team gate {'passed' if ok else 'FAILED'}")
            if not ok:
                self.rt.log("orchestrator", "gate failed: not spending lean budget on an unvetted statement")
                self.rt.desk.set_phase("failed", "gate")
                return self.report()
        started = time.time()
        self._deadline_at = started + cfg.deadline_s
        eff_budget = max(cfg.issue_budget, 4 * len(self.rt.desk.state().units) + 8)
        self.rt.log("orchestrator",
                    f"budget={eff_budget} calls, deadline={cfg.deadline_s}s, max_rounds={cfg.rounds}")
        no_progress = 0
        for r in range(1, cfg.rounds + 1):
            st = self.rt.desk.state()
            root_u = st.units.get(st.program.root_unit or "")
            if cfg.stop_when_root_checked and root_u and root_u.status == Status.checked:
                self.rt.log("orchestrator", "root is checked; stopping the loop")
                break
            if self.agent_calls >= eff_budget:
                self.rt.log("orchestrator", "issue budget exhausted")
                break
            if time.time() - started >= cfg.deadline_s:
                self.rt.log("orchestrator", "deadline reached")
                break
            before = _snapshot(st)
            rec = await self.work_round(r)
            self._save_round(rec)
            after = _snapshot(self.rt.desk.state())
            progressed = before != after or bool(rec.get("glue"))
            no_progress = 0 if progressed else no_progress + 1
            self.rt.log("orchestrator", f"round {r}: {json.dumps(_brief(rec), ensure_ascii=False)}")
            if no_progress >= 2:
                self.rt.log("orchestrator", "no progress for 2 rounds; stopping")
                break
        await self.glue_all()
        st = self.rt.desk.state()
        root_u = st.units.get(st.program.root_unit or "")
        if root_u and root_u.status == Status.checked:
            self.rt.desk.set_phase("done", "root checked")
        else:
            self.rt.desk.set_phase("work", "budget exhausted")
        return self.report()

    def _save_round(self, rec: dict) -> None:
        p = self.rt.paths.logs / "rounds"
        p.mkdir(parents=True, exist_ok=True)
        (p / f"round-{rec['round']:02d}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    def report(self) -> dict:
        st = self.rt.desk.state()
        root = st.units.get(st.program.root_unit or "")
        rows = []
        for depth, u in self.rt.desk.tree():
            rows.append({"depth": depth, "gap": u.id, "kind": u.kind.value,
                         "level": u.level.value, "status": u.status.value,
                         "statement_name": u.statement_name,
                         "statement": u.statement,
                         "attempts": u.attempts})
        return {
            "program": st.program.slug,
            "title": st.program.title,
            "phase": st.program.phase,
            "root": st.program.root_unit,
            "root_status": root.status.value if root else "missing",
            "root_verified": bool(root and root.status == Status.checked),
            "stats": st.stats(),
            "tree": rows,
            "agent_calls": self.agent_calls,
            "agent_seconds": round(self.agent_seconds, 1),
            "roles": self.roles,
            "lean_checks": self.rt.lean_checks,
            "lean_seconds": round(self.rt.lean_seconds, 1),
            "root_statement": root.statement if root else "",
        }


def _level_from(difficulty: str) -> Level:
    d = (difficulty or "").lower()
    if d in ("warmup", "easy"):
        return Level.warmup
    if d == "hard":
        return Level.hard
    if d == "open":
        return Level.open
    return Level.solid


def _extract_json(text: str) -> dict | None:
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    candidates.append(text)
    for cand in candidates:
        start = cand.find("{")
        end = cand.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            return json.loads(cand[start:end + 1])
        except json.JSONDecodeError:
            continue
    return None


def _short(text: str, n: int = 220) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n] + "..."


def _snapshot(st) -> tuple:
    """Cheap progress signature for the no-progress guard."""
    return tuple(sorted((u.id, u.status.value, u.attempts, len(u.proofs), len(u.cuts))
                        for u in st.units.values()))


def _brief(rec: dict) -> dict:
    return {
        "dispatched": [(d["role"], d["gap"], d.get("status_after")) for d in rec.get("dispatched", [])],
        "glue": rec.get("glue"),
        "errors": rec.get("errors")[:3],
    }
