"""The Desk: a gap pool with leases, scoring, cut registration and glue.

This is the part that makes a swarm of agents behave like a research program
instead of a group chat.  Every change goes through one of these methods, every
method appends an event, and every status change is checked against
`LEGAL_TRANSITIONS`.  An external agent speaks to it through `claim_next` /
`submit`, which is exactly the `join.txt` protocol.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from .models import (
    LEGAL_TRANSITIONS, RUNNABLE, CutProposal, Failure, Kind, Level, Program,
    ProofSubmission, Status, Unit, now,
)
from .store import Paths, Store


class DeskError(RuntimeError):
    pass


class Desk:
    def __init__(self, store: Store, slug: str, attempt_budget: int = 6):
        self.store = store
        self.slug = slug
        self.attempt_budget = attempt_budget
        self.paths = Paths(store.root, slug)

    # ------------------------------------------------------------ read
    def state(self):
        return self.store.load(self.slug)

    def program(self) -> Program:
        return self.state().program

    def units(self) -> dict[str, Unit]:
        return self.state().units

    def unit(self, unit_id: str) -> Unit:
        u = self.units().get(unit_id)
        if u is None:
            raise DeskError(f"unknown gap {unit_id!r}")
        return u

    # ------------------------------------------------------------ create
    @staticmethod
    def new_program(title: str, goal: str, **kw) -> Program:
        from .store import slugify
        slug = kw.pop("slug", None) or slugify(title, "program")
        return Program(id=slug, slug=slug, title=title, goal=goal, **kw)

    def add_unit(self, unit: Unit) -> Unit:
        with self.store.edit(self.slug) as st:
            if unit.id in st.units:
                raise DeskError(f"duplicate gap id {unit.id}")
            if unit.parent and unit.parent not in st.units:
                raise DeskError(f"parent {unit.parent!r} not in desk")
            st.units[unit.id] = unit
            if unit.parent:
                st.units[unit.parent].children.append(unit.id)
            if st.program.root_unit is None and unit.parent is None:
                st.program.root_unit = unit.id
            st.add_event("system", "gap_registered", unit.id,
                         f"{unit.kind.value}/{unit.level.value} points={unit.points}")
            return unit

    def set_phase(self, phase: str, note: str = "") -> None:
        with self.store.edit(self.slug) as st:
            st.program.phase = phase  # type: ignore[assignment]
            st.add_event("system", "phase", detail=f"{phase} {note}".strip())

    def note_program(self, **fields) -> None:
        with self.store.edit(self.slug) as st:
            for k, v in fields.items():
                if hasattr(st.program, k):
                    setattr(st.program, k, v)

    # ------------------------------------------------------------ leases
    def reclaim_expired(self) -> list[str]:
        """A crashed worker must not freeze a gap forever."""
        freed: list[str] = []
        with self.store.edit(self.slug) as st:
            for u in st.units.values():
                if u.lease_owner and not u.lease_live():
                    u.lease_owner = None
                    u.lease_expires = 0.0
                    if u.status == Status.claimed:
                        u.status = Status.open
                    u.updated_at = now()
                    st.add_event("system", "lease_expired", u.id)
                    freed.append(u.id)
        return freed

    def claim(self, who: str, unit_id: str, lease_seconds: int = 3600, max_held: int = 5,
              context_chars: int = 6000) -> dict:
        """Claim one specific gap.  Returns the task card an agent would get."""
        with self.store.edit(self.slug) as st:
            unit = st.units.get(unit_id)
            if unit is None:
                raise DeskError(f"unknown gap {unit_id!r}")
            if unit.lease_owner == who and unit.lease_live():
                # already dispatched to us: hand back the same card, don't re-charge the attempt
                return self._card(st, unit, who, context_chars)
            stale = None
            if unit.lease_owner and unit.lease_owner != who:
                holder_holds = [x for x in st.units.values()
                                if x.lease_owner == unit.lease_owner and x.lease_live()]
                if len(holder_holds) >= max_held:
                    raise DeskError(f"cannot claim {unit_id}: leased by {unit.lease_owner} "
                                    f"(holder is at its {max_held}-gap limit)")
                stale = unit.lease_owner
            if unit.lease_owner and (not unit.lease_live() or stale):
                unit.lease_owner = None
                unit.lease_expires = 0.0
                if unit.status == Status.claimed:
                    unit.status = Status.open
                if stale:
                    st.add_event("system", "lease_preempted", unit.id, f"lease moved from {stale} to {who}")
            held = [u for u in st.units.values() if u.lease_live() and u.lease_owner == who]
            if len(held) >= max_held and unit.id not in {u.id for u in held}:
                raise DeskError(f"{who} already holds {len(held)} gaps (max {max_held})")
            ok, why = unit.can_claim(st.units, who)
            if not ok:
                raise DeskError(f"cannot claim {unit_id}: {why}")
            self._transition(unit, Status.claimed)
            unit.lease_owner = who
            unit.lease_expires = now() + lease_seconds
            unit.attempts += 1
            unit.updated_at = now()
            st.add_event(who, "claim", unit.id, f"attempt={unit.attempts} lease={lease_seconds}s")
            return self._card(st, unit, who, context_chars)

    def claim_next(self, who: str, *, kinds: Optional[Iterable[Kind]] = None,
                   levels: Optional[Iterable[Level]] = None, hard: bool = False,
                   lease_seconds: int = 3600, max_held: int = 5,
                   context_chars: int = 6000) -> Optional[dict]:
        """The `next` request: pick the best claimable gap and lease it."""
        with self.store.edit(self.slug) as st:
            held = {u.id for u in st.units.values() if u.lease_live() and u.lease_owner == who}
            if len(held) >= max_held:
                return None
            want_kinds = set(kinds or [])
            want_levels = set(levels or [])
            pool = []
            for u in st.units.values():
                if u.id in held:
                    continue
                ok, _ = u.can_claim(st.units, who)
                if not ok:
                    continue
                if want_kinds and u.kind not in want_kinds:
                    continue
                if want_levels and u.level not in want_levels:
                    continue
                if hard and u.level not in (Level.hard, Level.open):
                    continue
                pool.append(u)
            if not pool:
                return None
            pool.sort(key=lambda u: (-u.score, u.created_at))
            unit = pool[0]
            self._transition(unit, Status.claimed)
            unit.lease_owner = who
            unit.lease_expires = now() + lease_seconds
            unit.attempts += 1
            unit.updated_at = now()
            st.add_event(who, "claim_next", unit.id, f"score={unit.score:.1f} attempt={unit.attempts}")
            return self._card(st, unit, who, context_chars)

    def renew(self, who: str, unit_id: str, lease_seconds: int = 3600) -> bool:
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.lease_owner != who:
                return False
            u.lease_expires = now() + lease_seconds
            st.add_event(who, "renew", unit_id)
            return True

    def bind(self, who: str, unit_id: str, lease_seconds: int = 3600) -> None:
        """Assign a gap to a dispatched agent.  Keeps `claim_next` from double-booking it."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.lease_live() and u.lease_owner not in (None, who):
                raise DeskError(f"{unit_id} is leased by {u.lease_owner}")
            if u.status in RUNNABLE:
                self._transition(u, Status.claimed)
            u.lease_owner = who
            u.lease_expires = now() + lease_seconds
            u.updated_at = now()
            st.add_event(who, "bound_by_coordinator", unit_id)

    def clear_lease(self, who: str, unit_id: str) -> None:
        """Drop a lease without charging a failed attempt (used after a successful cut)."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.lease_owner not in (None, who):
                return
            u.lease_owner = None
            u.lease_expires = 0.0
            if u.status == Status.claimed:
                u.status = Status.open
            u.updated_at = now()
            st.add_event(who, "lease_released", unit_id)

    def reset_gate(self, unit_id: str) -> None:
        with self.store.edit(self.slug) as st:
            st.units[unit_id].notes.pop("gate", None)
            st.add_event("system", "gate_reset", unit_id)

    def reopen(self, unit_id: str) -> None:
        """Allow a different strategy (a cut) after the proof attempts were exhausted."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.status == Status.blocked:
                u.status = Status.open
                u.blocked_reason = ""
                u.attempts = 0
                u.updated_at = now()
                st.add_event("system", "reopened", unit_id, "strategy change (cut)")

    def release(self, who: str, unit_id: str, reason: str = "") -> None:
        """Hand a gap back after a failed attempt.  Requeues, or blocks after the budget."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.lease_owner = None
            u.lease_expires = 0.0
            u.failures.append(Failure(kind="abandoned", detail=reason[:2000], by=who))
            if reason:
                u.dead.append(reason[:600])
            if u.attempts >= self.attempt_budget:
                self._transition(u, Status.blocked)
                u.blocked_reason = "attempt budget exhausted: " + reason[:400]
            elif u.status != Status.open:
                self._transition(u, Status.open)
            u.updated_at = now()
            st.add_event(who, "release", unit_id, reason[:300])

    # ------------------------------------------------------------ submissions
    def submit_proof(self, who: str, unit_id: str, proof: ProofSubmission) -> ProofSubmission:
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.children:
                raise DeskError(f"{unit_id} is decomposed into {u.children}; it closes through glue, "
                                f"not through a direct proof")
            if u.lease_owner != who:
                raise DeskError(f"{who} does not hold a lease on {unit_id}")
            if u.status not in (Status.claimed, Status.rejected, Status.open):
                raise DeskError(f"{unit_id} is {u.status.value}, cannot accept a proof")
            proof.submitted_by = who
            u.proofs.append(proof)
            u.lease_owner = None
            u.lease_expires = 0.0
            self._transition(u, Status.submitted)
            u.updated_at = now()
            st.add_event(who, "submit_proof", unit_id,
                         f"verdict={proof.verdict} ok={proof.lean_ok} {proof.check_seconds:.0f}s")
            return proof

    def verdict(self, unit_id: str, ok: bool, reason: str = "", checker: str = "lean") -> Status:
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.status != Status.submitted:
                raise DeskError(f"{unit_id} is {u.status.value}, not submitted")
            if ok:
                self._transition(u, Status.checked)
                u.blocked_reason = ""
                st.add_event(checker, "checked", unit_id, reason[:300])
            else:
                self._transition(u, Status.open)
                u.failures.append(Failure(kind="lean_error", detail=reason[:4000], by=checker))
                st.add_event(checker, "rejected", unit_id, reason[:300])
            u.updated_at = now()
            return u.status

    def register_cut(self, who: str, parent_id: str, cut: CutProposal, children: list[Unit]) -> CutProposal:
        """Accept a reduction: the hypotheses become real gaps and depend on the parent's deps."""
        with self.store.edit(self.slug) as st:
            parent = st.units[parent_id]
            if parent.children:
                raise DeskError(f"{parent_id} is already decomposed into {parent.children}")
            if parent.status not in (Status.open, Status.claimed, Status.rejected):
                raise DeskError(f"{parent_id} is {parent.status.value}, cannot cut")
            if not ((cut.kind == "strengthen" and len(children) == 1)
                    or 2 <= len(children) <= 4):
                raise DeskError("a cut must contribute 2-4 hypotheses (or exactly 1 for a strengthening)")
            names = {c.statement.strip() for c in children}
            if parent.statement.strip() in names:
                raise DeskError("cut trivial: one hypothesis is the parent itself")
            cut.child_ids = []
            for child in children:
                if child.id in st.units:
                    raise DeskError(f"duplicate child id {child.id}")
                child.parent = parent_id
                child.depends_on = list(parent.depends_on)
                child.level = self._child_level(parent.level)
                child.points = max(3, parent.points // max(2, len(children)))
                st.units[child.id] = child
                parent.children.append(child.id)
                cut.child_ids.append(child.id)
            parent.cuts.append(cut)
            parent.accepted_cut = cut.id
            st.add_event(who, "cut_accepted", parent_id,
                         f"{len(children)} hyps: {', '.join(cut.child_ids)}")
            return cut

    def set_statement(self, unit_id: str, statement: str, source: str = "") -> None:
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.statement = statement
            u.statement_source = source or u.statement_source
            u.updated_at = now()
            st.add_event("formalizer", "statement_accepted", unit_id, u.statement_name)

    def review(self, unit_id: str, verdict: str, note: str, actor: str) -> None:
        """The red-team gate on a statement: pass | revise | refute."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.notes.setdefault("reviews", []).append(
                {"at": now(), "by": actor, "verdict": verdict, "note": note[:4000]})
            if verdict == "pass":
                u.notes["gate"] = "passed"
            else:
                u.notes["gate"] = verdict
                u.dead.append(f"red-team {verdict}: {note[:400]}".strip())
            st.add_event(actor, f"review:{verdict}", unit_id, note[:300])

    def note_cut_rejected(self, who: str, parent_id: str, cut: CutProposal, reason: str) -> None:
        with self.store.edit(self.slug) as st:
            parent = st.units[parent_id]
            cut.verdict = "rejected"
            parent.cuts.append(cut)
            parent.dead.append(f"rejected cut by {who}: {reason[:400]}")
            st.add_event(who, "cut_rejected", parent_id, reason[:400])

    def note_cut_release(self, who: str, unit_id: str, reason: str = "") -> None:
        """A cutter gave the gap back without an accepted cut (atomic / wrong scope).

        Unlike a Lean-rejected cut, this leaves no CutProposal behind; without a
        counter the supervisor cannot tell that a *decomposition strategy* failed.
        """
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.notes["cut_releases"] = int(u.notes.get("cut_releases", 0)) + 1
            reasons = u.notes.setdefault("cut_release_reasons", [])
            reasons.append(reason[:300])
            st.add_event(who, "cut_released", unit_id, reason[:300])

    def note_strengthen_attempt(self, unit_id: str, reason: str = "") -> None:
        """Record a failed attempt to strengthen a gap (so we fall back to cutting)."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.notes["strengthen_attempts"] = int(u.notes.get("strengthen_attempts", 0)) + 1
            u.notes.setdefault("strengthen_reasons", []).append(reason[:300])
            st.add_event("strengthener", "strengthen_failed", unit_id, reason[:300])

    def revoke_cut(self, parent_id: str, reason: str = "") -> bool:
        """Undo a decomposition whose child turned out unprovable / wrongly scoped.

        The parent becomes cuttable again; surviving checked children are kept as
        proofs but unlinked, and the failed child statements go into `parent.dead`
        so the next cutter is told not to propose the same decomposition.
        """
        with self.store.edit(self.slug) as st:
            parent = st.units.get(parent_id)
            if parent is None or not parent.accepted_cut:
                return False
            cut = next((c for c in parent.cuts if c.id == parent.accepted_cut), None)
            if cut is None:
                return False
            for cid in list(cut.child_ids):
                child = st.units.get(cid)
                if child is None:
                    continue
                if child.status != Status.checked:
                    reasons = child.notes.get("cut_release_reasons") or []
                    detail = reasons[-1] if reasons else reason
                    child.status = Status.rejected
                    child.blocked_reason = f"parent cut revoked: {detail}"[:300]
                    parent.dead.append(
                        f"cut {cut.id} hypothesis {child.statement_name} was released: {detail[:240]}")
                else:
                    child.notes["orphaned_by_revoke"] = True
                if child.statement_name and child.statement_name not in parent.dead:
                    parent.dead.append(child.statement_name)
            parent.children = []
            parent.accepted_cut = None
            parent.notes.setdefault("revoked_cuts", []).append(
                {"cut": cut.id, "reason": reason[:300]})
            parent.notes["cut_revisions"] = int(parent.notes.get("cut_revisions", 0)) + 1
            parent.updated_at = now()
            st.add_event("system", "revoke_cut", parent_id, reason[:300])
            return True

    def attach_assembly(self, unit_id: str, files: dict[str, str], theorem: str,
                        result_ok: bool, detail: str = "") -> None:
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            u.notes["assembly_files"] = files
            u.notes["assembly_theorem"] = theorem
            u.notes["assembly_ok"] = result_ok
            st.add_event("glue", "assembly", unit_id, "ok" if result_ok else detail[:300])

    def close_with_glue(self, unit_id: str, theorem: str, axioms: list[str], seconds: float,
                        detail: str = "") -> Status:
        """Close a parent whose children are all checked: the glue proof *is* its proof."""
        with self.store.edit(self.slug) as st:
            u = st.units[unit_id]
            if u.status == Status.checked:
                return u.status
            u.proofs.append(ProofSubmission(
                submitted_by="glue", main_file=f"{unit_id}_Glue.lean", source=theorem,
                lean_ok=True, axioms=axioms, check_seconds=seconds, verdict="pass",
                diagnostics=detail[:2000],
            ))
            u.lease_owner = None
            u.lease_expires = 0.0
            if u.status in (Status.claimed, Status.open, Status.rejected):
                u.status = Status.submitted
            self._transition(u, Status.checked)
            u.notes["assembly_ok"] = True
            u.updated_at = now()
            st.add_event("glue", "closed", unit_id, f"axioms={axioms}")
            return u.status

    # ------------------------------------------------------------ queries
    def claimable(self, who: str = "probe") -> list[Unit]:
        st = self.state()
        return [u for u in st.units.values() if u.can_claim(st.units, who)[0]]

    def blocked_inputs(self) -> list[Unit]:
        st = self.state()
        waiting = []
        for u in st.units.values():
            if u.status in (Status.open, Status.rejected) and not u.deps_met(st.units):
                waiting.append(u)
        return waiting

    def ready_for_glue(self) -> list[Unit]:
        st = self.state()
        out = []
        for u in st.units.values():
            if not u.children:
                continue
            if u.status == Status.checked:
                continue
            accepted = [c for c in u.cuts if c.verdict != "rejected"]
            if not accepted:
                continue
            kids = [st.units[c] for c in u.children if c in st.units]
            if kids and all(k.status == Status.checked for k in kids) and not u.notes.get("assembly_ok"):
                out.append(u)
        return out

    def tree(self) -> list[tuple[int, Unit]]:
        st = self.state()
        root = st.program.root_unit
        if not root or root not in st.units:
            return []
        rows: list[tuple[int, Unit]] = []

        def walk(uid: str, depth: int) -> None:
            u = st.units.get(uid)
            if u is None:
                return
            rows.append((depth, u))
            for c in u.children:
                walk(c, depth + 1)

        walk(root, 0)
        return rows

    # ------------------------------------------------------------ internals
    @staticmethod
    def _child_level(level: Level) -> Level:
        return {Level.warmup: Level.warmup, Level.solid: Level.warmup,
                Level.hard: Level.solid, Level.open: Level.hard}[level]

    @staticmethod
    def _transition(unit: Unit, to: Status) -> None:
        if to not in LEGAL_TRANSITIONS[unit.status]:
            raise DeskError(f"illegal transition {unit.status.value} -> {to.value} for {unit.id}")
        unit.status = to

    def _card(self, st, unit: Unit, who: str, context_chars: int) -> dict:
        return {
            "gap": unit.id,
            "kind": unit.kind.value,
            "level": unit.level.value,
            "points": unit.points,
            "lease": f"{who}:{int(unit.lease_expires)}",
            "parent": unit.parent,
            "statement_name": unit.statement_name,
            "statement": unit.statement,
            "target_file": f"Program/Prog/Nodes/{unit.id}.lean",
            "module": f"Program.Prog.Nodes.{unit.id}",
            "imports": ["Program.Prog.Statements", "Mathlib"],
            "theorem": theorem_name(unit.id),
            "context": unit.context[-context_chars:],
            "sketch": unit.sketch[-2000:],
            "dead": unit.dead[-6:],
            "attempt": unit.attempts,
        }


def theorem_name(unit_id: str) -> str:
    return "thm_" + re.sub(r"[^A-Za-z0-9_]", "_", unit_id)


def statement_module(unit_id: str) -> str:
    return f"Program.Prog.Nodes.{unit_id}"
