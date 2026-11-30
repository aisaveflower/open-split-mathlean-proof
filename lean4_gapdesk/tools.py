"""ADK agents and the tools they are allowed to call.

Five roles, one per mechanism the system is built around:

  formalizer  turns the prose problem into a Lean `def ... : Prop`
  red team    tries to kill the statement (counterexample) before work is spent
  cutter      submits a machine-checked reduction `H1 -> ... -> Hn -> P`
  builder     proves one gap and submits the proof
  coordinator reads the desk and decides what to do this round

Tool names are part of the prompt, so keep them stable.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from google.adk.agents import LlmAgent

from . import artifacts as A
from .artifacts import as_proof_body
from .desk import DeskError
from .models import CutProposal, Level, ProofSubmission, Status, Unit, new_id
from .runtime import Runtime, as_proof_module, card_text, ensure_imports
from .config import SETTINGS

_MAX_DIAG = 7000


def _lean_feedback(res, limit: int = 10) -> str:
    txt = res.feedback(limit=limit)
    return txt[:_MAX_DIAG]


def _cap(txt: str, n: int = _MAX_DIAG) -> str:
    txt = txt or ""
    return txt if len(txt) <= n else txt[:n] + "\n... (truncated)"


# ---------------------------------------------------------------- tools

def tools_for(rt: Runtime, actor: str, *, allow_proof: bool = False, allow_cut: bool = False,
              allow_strengthen: bool = False,
              allow_statement: bool = False, allow_review: bool = False,
              only: set[str] | None = None) -> list[Callable]:
    settings = rt.settings

    def read_program_brief() -> dict:
        """Read the program goal, the formal statements so far, and the gap tree."""
        st = rt.desk.state()
        root = st.units.get(st.program.root_unit or "")
        rows = []
        for depth, u in rt.desk.tree():
            rows.append(f"{'  ' * depth}{u.id} [{u.kind.value}/{u.level.value}/{u.status.value}] {u.statement_name}")
        return {
            "title": st.program.title,
            "goal": st.program.goal,
            "phase": st.program.phase,
            "root": st.program.root_unit,
            "root_statement": root.statement if root else "",
            "informal_statement": st.program.informal_statement[:4000],
            "informal_answer": st.program.informal_answer[:800],
            "tree": rows,
            "stats": st.stats(),
        }

    def list_gaps(status: str = "open") -> list[dict]:
        """List gaps with their statement and status. status: open|claimed|checked|all."""
        st = rt.desk.state()
        out = []
        for u in st.units.values():
            if status != "all" and u.status.value != status:
                continue
            out.append({"gap": u.id, "kind": u.kind.value, "level": u.level.value,
                        "status": u.status.value, "statement_name": u.statement_name,
                        "statement": u.statement[:900], "children": u.children,
                        "attempts": u.attempts})
        return out

    def check_lean(code: str) -> dict:
        """Typecheck a Lean snippet against Mathlib and return compiler diagnostics.

        Use this to iterate on a statement or a proof before submitting it.  The
        snippet may start with `import` lines; otherwise the program's statements
        are already in scope as `Program.<name>`.  A `sorry` here does not fail the
        build (it is only a warning), so read the warnings.
        """
        header = "import Mathlib\nimport Program.Prog.Statements"
        src = ensure_imports(code, header)
        # Lean module names cannot start with `_`; stage under the library's Scratch
        # namespace so `lake build` can import the snippet.
        rel = f"Program/Prog/Scratch/check_{A.safe_id(actor)}_{int(time.time() * 1000)}.lean"
        res = rt.run_lean_check({rel: src}, "", f"scratch-{actor}")
        warns = [d.render() for d in res.diagnostics if d.severity == "warning"]
        return {"ok": res.verdict == "pass", "verdict": res.verdict,
                "errors": _cap(_lean_feedback(res)), "warnings": _cap("\n".join(warns[:8]), 2000),
                "seconds": round(res.seconds, 1)}

    def try_counterexample(code: str, claim: str = "") -> dict:
        """Compile a Lean refutation of the statement.  Must be a complete proof of `Not <statement>`."""
        return check_lean(code)

    def propose_statement(statement: str, unit_id: str = "", rationale: str = "") -> dict:
        """Formalize (or revise) the Lean statement of a gap, then check it compiles.

        `statement` must be `def <statement_name> : Prop := ...`.  For the root gap,
        leave unit_id empty.  A statement can only be revised while it has no children.
        """
        st = rt.desk.state()
        target = unit_id or st.program.root_unit or ""
        u = st.units.get(target)
        if u is None:
            return {"accepted": False, "error": f"unknown gap {target!r}"}
        if u.children:
            return {"accepted": False, "error": "gap already has children; its statement is frozen"}
        src, err = A.statement_ok(statement, u.statement_name)
        if err:
            return {"accepted": False, "error": err}
        trial = u.model_copy(deep=True)
        trial.statement = src
        units = [x.model_copy(deep=True) for x in st.units.values()]
        units = [trial if x.id == u.id else x for x in units]
        res = rt.verifier.check_statement(st.program.title, units, trial,
                                          timeout=settings.lean_timeout_s,
                                          log_path=rt._log_path(f"stmt-{u.id}"))
        rt.lean_checks += 1
        rt.lean_seconds += res.seconds
        if res.verdict != "pass":
            return {"accepted": False, "lean_errors": _cap(_lean_feedback(res))}
        rt.desk.set_statement(u.id, src, rationale)
        rt.log(actor, f"statement accepted for {u.id}: {u.statement_name}")
        return {"accepted": True, "gap": u.id, "statement_name": u.statement_name,
                "statement": src, "seconds": round(res.seconds, 1)}

    def record_review(verdict: str, note: str, unit_id: str = "") -> dict:
        """Record the red-team verdict on a statement: pass | revise | refute."""
        st = rt.desk.state()
        target = unit_id or st.program.root_unit or ""
        if verdict not in ("pass", "revise", "refute"):
            return {"ok": False, "error": "verdict must be pass, revise or refute"}
        rt.desk.review(target, verdict, note, actor)
        rt.log(actor, f"review:{verdict} on {target}")
        return {"ok": True, "gap": target, "verdict": verdict}

    def request_gap(kind: str = "prove") -> dict:
        """Claim the best available gap of `kind` (prove|cut) and return its task card."""
        card = rt.desk.claim_next(actor, kinds=[_kind(kind)], hard=False,
                                  lease_seconds=settings.max_lease_s, max_held=settings.max_held)
        if card is None:
            return {"claimed": False, "reason": "nothing claimable of that kind right now"}
        rt.log(actor, f"claimed {card['gap']} ({kind})")
        return {"claimed": True, "card": card, "brief": card_text(card)}

    def request_specific_gap(gap: str) -> dict:
        """Claim one specific gap by id."""
        try:
            card = rt.desk.claim(actor, gap, lease_seconds=settings.max_lease_s,
                                 max_held=settings.max_held)
        except DeskError as exc:
            return {"claimed": False, "reason": str(exc)}
        rt.log(actor, f"claimed {gap}")
        return {"claimed": True, "card": card, "brief": card_text(card)}

    def _ensure_lease(gap: str) -> str | None:
        """Return an error string if we cannot act on this gap, else None."""
        st = rt.desk.state()
        unit = st.units.get(gap)
        if unit is None:
            return f"unknown gap {gap!r}"
        if unit.children:
            return (f"{gap} is decomposed into {unit.children}; prove those and close the parent "
                    f"through glue, not through a direct proof")
        if unit.lease_owner == actor and unit.lease_live():
            return None
        try:
            rt.desk.claim(actor, gap, lease_seconds=settings.max_lease_s, max_held=settings.max_held)
        except DeskError as exc:
            return str(exc)
        return None

    def _submit_source(gap: str, source: str, note: str = "") -> dict:
        err = _ensure_lease(gap)
        if err:
            return {"accepted": False, "error": err}
        res = rt.verify_proof(gap, source)
        sub = ProofSubmission(
            submitted_by=actor, files={f"{A.safe_id(gap)}_Proof.lean": source},
            main_file=f"{A.safe_id(gap)}_Proof.lean", source=source,
            lean_ok=res.ok, axioms=(res.axioms.get(A.proved_name(gap)) or []),
            diagnostics=_cap(_lean_feedback(res)), check_seconds=res.seconds,
            check_log=res.log_path, verdict=res.verdict,
        )
        if res.ok:
            try:
                rt.desk.submit_proof(actor, gap, sub)
                rt.desk.verdict(gap, True, f"lean {res.verdict}, axioms {sub.axioms}")
                rt.log(actor, f"PROVED {gap} in {res.seconds:.0f}s")
                rt.sync()
                return {"accepted": True, "gap": gap, "axioms": sub.axioms,
                        "seconds": round(res.seconds, 1), "note": note}
            except DeskError as exc:
                return {"accepted": False, "lean_ok": True, "error": str(exc)}
        rt.desk.release(actor, gap, f"lean rejected: {sub.diagnostics[:500]}")
        rt.log(actor, f"proof rejected for {gap}: {res.verdict} ({res.seconds:.0f}s)")
        return {"accepted": False, "lean_ok": False, "verdict": res.verdict,
                "lean_errors": _cap(_lean_feedback(res)), "seconds": round(res.seconds, 1),
                "hint": "fix the diagnostics and call submit_proof again, or release the gap if it is beyond reach"}

    def submit_proof(gap: str, code: str, note: str = "") -> dict:
        """Submit a Lean proof for a claimed gap.  Lean is the judge; you get its verdict back."""
        return _submit_source(gap, as_proof_body(rt.desk.state().units[gap], code), note)

    def _portfolio(extra: str = "") -> list[str]:
        base = ["rfl", "simp", "norm_num", "positivity", "nlinarith", "linarith",
                "omega", "ring", "aesop", "simp_all", "gcongr"]
        cands: list[str] = []
        if extra:
            cands.extend(t.strip() for t in extra.split("||") if t.strip())
        cands.extend(base)
        for t in ("simp", "norm_num", "positivity", "nlinarith", "linarith", "omega",
                  "ring", "aesop", "simp_all"):
            cands.append("intros\n" + t)
        seen: set[str] = set()
        out: list[str] = []
        for c in cands:
            if c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def _portfolio_scan(unit: Unit, cands: list[str]) -> tuple[str | None, list[dict], Any]:
        """Try all candidates in ONE Lean file: `example : <stmt> := by <tac>` per candidate.

        Lean keeps elaborating after an error, so one build gives every verdict.  The
        batch costs about one check (20-30s) instead of one check per candidate.
        """
        stmt = f"Program.{unit.statement_name}"
        unfold_variants = [f"unfold Program.{unit.statement_name}\nintros\n{t}"
                           for t in ("simp", "norm_num", "positivity", "nlinarith", "linarith",
                                     "omega", "ring", "aesop", "simp_all")]
        cands = list(dict.fromkeys(list(cands) + unfold_variants))
        lines: list[str] = ["import Program.Prog.Statements", "set_option maxErrors 200", ""]
        blocks: list[tuple[int, int, str]] = []
        for tac in cands:
            start = len(lines) + 1
            lines.append(f"example : {stmt} := by")
            lines.extend("  " + l for l in tac.splitlines())
            lines.append("")
            blocks.append((start, len(lines), tac))
        src = "\n".join(lines)
        rel = f"Program/Prog/Scratch/portfolio_{int(time.time() * 1000)}.lean"
        res = rt.project.check({rel: src}, "", log_path=rt._log_path("portfolio"),
                               timeout=settings.lean_timeout_s)
        rt.lean_checks += 1
        rt.lean_seconds += res.seconds
        # `check` prepends a one-line header comment, so file line = source line + 1
        bad_lines = {d.line - 1 for d in res.diagnostics if d.severity == "error"}
        if __import__("os").environ.get("DQ_DEBUG_SCAN"):
            print("SCAN bad_lines", sorted(bad_lines)[:24], "blocks", blocks[:4], flush=True)
        results = []
        winner = None
        for start, end, tac in blocks:
            failed = any(start <= ln <= end for ln in bad_lines)
            results.append({"tactic": tac.replace("\n", " "), "ok": not failed})
            if not failed and winner is None:
                winner = tac
        return winner, results, res

    def try_tactics(gap: str, tactics: str = "") -> dict:
        """Try a portfolio of closing tactics on the gap's exact statement; report which compile.

        `tactics` may add candidates separated by `||`, e.g. "linarith [h] || nlinarith".
        Nothing is submitted; use it to discover a one-line proof.
        """
        st = rt.desk.state()
        unit = st.units.get(gap)
        if unit is None:
            return {"ok": False, "error": f"unknown gap {gap!r}"}
        winner, results, res = _portfolio_scan(unit, _portfolio(tactics))
        return {"ok": winner is not None, "working_tactic": winner,
                "tried": [r for r in results if r["ok"]] + results[:10],
                "seconds": round(res.seconds, 1),
                "hint": None if winner else "no one-liner compiled; write a structured proof with check_lean"}

    def auto_prove(gap: str, tactics: str = "") -> dict:
        """Search a tactic portfolio for the gap and submit the first proof Lean accepts.

        One batched Lean check tries rfl/simp/norm_num/positivity/nlinarith/linarith/
        omega/ring/aesop and `intros; ...` variants.  It is a one-line-proof search, not
        a proof planner; it fails honestly when none fit.
        """
        st = rt.desk.state()
        unit = st.units.get(gap)
        if unit is None:
            return {"accepted": False, "error": f"unknown gap {gap!r}"}
        winner, results, res = _portfolio_scan(unit, _portfolio(tactics))
        if winner is None:
            return {"accepted": False, "tried": [r["tactic"] for r in results],
                    "seconds": round(res.seconds, 1),
                    "hint": "no one-line tactic closed the goal; write a structured proof"}
        src = A.as_proof_body(unit, winner)
        out = _submit_source(gap, src, note=f"auto_prove: {winner}")
        out["working_tactic"] = winner
        out["candidates"] = len(results)
        out["scan_seconds"] = round(res.seconds, 1)
        return out

    def submit_cut(gap: str, hypotheses: list[dict], reduction: str, rationale: str = "") -> dict:
        """Submit a verifiable decomposition of a gap into 2-4 strictly easier hypotheses.

        `hypotheses` is a list of {"statement_name": "gap_x_h1", "statement": "def gap_x_h1 : Prop := ...", "rationale": "..."}.
        `reduction` is the body of
          `theorem red_<cut> (h1 : <H1>) (h2 : <H2>) ... : <gap> := by ...`
        Lean must accept the body using only h1..hn and Mathlib.
        """
        if not isinstance(hypotheses, list) or not 2 <= len(hypotheses) <= 4:
            return {"accepted": False, "error": "a cut must have 2, 3 or 4 hypotheses"}
        st = rt.desk.state()
        if st.units[gap].children:
            return {"accepted": False,
                    "error": f"{gap} is already decomposed into {st.units[gap].children}; "
                             f"cut one of those children or prove them"}
        if st.units[gap].status == Status.blocked:
            rt.desk.reopen(gap)
        rejected = [c for c in st.units[gap].cuts if c.verdict == "rejected"]
        if len(rejected) >= settings.max_cut_rejections:
            return {"accepted": False,
                    "error": f"this gap already has {len(rejected)} rejected cuts; cut attempts are "
                             f"exhausted (limit {settings.max_cut_rejections}). Release the gap and "
                             f"let the coordinator switch strategy."}
        cut_id = new_id("cut")
        try:
            res, hyps = rt.verify_cut(cut_id, actor, gap, hypotheses, reduction)
        except DeskError as exc:
            return {"accepted": False, "error": str(exc)}
        proposal = CutProposal(
            id=cut_id, by=actor, child_statements=[h.statement for h in hyps],
            reduction_source=reduction, rationale=rationale, lean_ok=res.ok,
            axioms=res.axioms.get(A.red_name(cut_id)) or [], diagnostics=_cap(_lean_feedback(res)),
            verdict=res.verdict,
        )
        if not res.ok:
            try:
                rt.desk.note_cut_rejected(actor, gap, proposal, _lean_feedback(res))
            except DeskError:
                pass
            rt.log(actor, f"cut rejected for {gap}: {res.verdict} ({res.seconds:.0f}s)")
            return {"accepted": False, "lean_errors": _cap(_lean_feedback(res)),
                    "seconds": round(res.seconds, 1)}
        try:
            rt.desk.register_cut(actor, gap, proposal, hyps)
            rt.desk.clear_lease(actor, gap)
        except DeskError as exc:
            return {"accepted": False, "lean_ok": True, "error": str(exc)}
        rt.log(actor, f"CUT {gap} -> {[h.id for h in hyps]} in {res.seconds:.0f}s")
        rt.sync()
        return {"accepted": True, "cut": cut_id, "parent": gap,
                "new_gaps": [{"gap": h.id, "statement_name": h.statement_name,
                              "statement": h.statement} for h in hyps],
                "axioms": proposal.axioms, "seconds": round(res.seconds, 1)}

    def submit_strengthen(gap: str, statement: str, reduction: str, rationale: str = "") -> dict:
        """Replace `gap` by a strictly stronger proposition S, with a Lean proof `S ⇒ gap`.

        This is the escape hatch when every cut of `gap` produces a child that is just
        as hard: the hard part must be made inductive by *strengthening* the statement
        (adding an auxiliary parameter / counting rooted objects), not by cutting again.
        `statement` must be `def <name> : Prop := ...`; `reduction` is the body of
        `theorem red_<cut> (h1 : <S>) : <gap> := by ...`.
        """
        st = rt.desk.state()
        parent = st.units.get(gap)
        if parent is None:
            return {"accepted": False, "error": f"unknown gap {gap!r}"}
        if parent.children:
            return {"accepted": False,
                    "error": f"{gap} is already decomposed into {parent.children}; "
                             f"strengthening applies to an undecomposed gap"}
        if parent.status == Status.blocked:
            rt.desk.reopen(gap)
        name = f"{A.safe_id(gap)}_strong"
        if name in st.units:
            name = f"{name}_{int(time.time() * 1000) % 100000}"
        hyp = {"statement_name": name, "statement": statement, "rationale": rationale}
        cut_id = new_id("cut")
        try:
            res, hyps = rt.verify_cut(cut_id, actor, gap, [hyp], reduction)
        except DeskError as exc:
            return {"accepted": False, "error": str(exc)}
        proposal = CutProposal(
            id=cut_id, by=actor, kind="strengthen",
            child_statements=[h.statement for h in hyps],
            reduction_source=reduction, rationale=rationale, lean_ok=res.ok,
            axioms=res.axioms.get(A.red_name(cut_id)) or [],
            diagnostics=_cap(_lean_feedback(res)), verdict=res.verdict, quality=1.0,
        )
        if not res.ok:
            try:
                rt.desk.note_cut_rejected(actor, gap, proposal, _lean_feedback(res))
            except DeskError:
                pass
            rt.log(actor, f"strengthen rejected for {gap}: {res.verdict} ({res.seconds:.0f}s)")
            return {"accepted": False, "lean_errors": _cap(_lean_feedback(res)),
                    "seconds": round(res.seconds, 1)}
        try:
            rt.desk.register_cut(actor, gap, proposal, hyps)
            rt.desk.clear_lease(actor, gap)
        except DeskError as exc:
            return {"accepted": False, "lean_ok": True, "error": str(exc)}
        rt.log(actor, f"STRENGTHEN {gap} -> {hyps[0].id} in {res.seconds:.0f}s")
        rt.sync()
        return {"accepted": True, "cut": cut_id, "parent": gap,
                "stronger_gap": {"gap": hyps[0].id, "statement_name": hyps[0].statement_name,
                                 "statement": hyps[0].statement},
                "axioms": proposal.axioms, "seconds": round(res.seconds, 1)}

    def release_gap(gap: str, reason: str) -> dict:
        """Give a claimed gap back (with the reason) if you cannot finish it."""
        try:
            rt.desk.release(actor, gap, reason)
        except DeskError as exc:
            return {"ok": False, "error": str(exc)}
        rt.log(actor, f"released {gap}")
        return {"ok": True, "gap": gap}

    tools = [read_program_brief, list_gaps, check_lean, request_gap, request_specific_gap,
             release_gap, try_counterexample]
    if allow_statement:
        tools.append(propose_statement)
    if allow_review:
        tools.append(record_review)
    if allow_proof:
        tools.extend([submit_proof, auto_prove, try_tactics])
    if allow_cut:
        tools.append(submit_cut)
    if allow_strengthen:
        tools.append(submit_strengthen)
    if only is not None:
        tools = [t for t in tools if getattr(t, "__name__", "") in only]
    return tools


def _strip(src: str) -> str:
    return src


def _kind(kind: str):
    from .models import Kind
    try:
        return Kind(kind)
    except ValueError:
        return Kind.prove


# ---------------------------------------------------------------- instructions

_BASE = """You are {role} in a formal mathematics factory built on Lean 4 + Mathlib.
Hard rules:
* Only Lean decides truth. Never claim a result is proved because it looks right.
* The proposition of every gap is a `def ... : Prop` in `Program/Prog/Statements.lean`.
  You may not restate, weaken or strengthen it. If it looks wrong, say so out loud.
* `sorry`, `admit`, `axiom`, `native_decide`, `#eval` are rejected by the checker.
* Do not invent Mathlib lemma names. If unsure, use `check_lean` and read the error.
"""

FORMALIZER_INSTRUCTION = _BASE.format(role="the Formalizer") + """
Your job: turn the program's prose statement into a Lean proposition.

The proposition must:
1. be a `def <statement_name> : Prop :=` and nothing else (no proof, no `sorry`);
2. quantify over exactly the objects the prose quantifies over;
3. be *the* theorem, not a special case of it, and not an assumption of it;
4. include **every clause** of the prose: if the prose says "prove X and find the
   condition for equality / determine all functions", the proposition is the
   conjunction `X ∧ (equality condition)` (or `∀ f, ... ↔ f ∈ answer`), not just X;
5. compile. Use `check_lean` while drafting, then `propose_statement`.

Conventions used elsewhere in the workspace: `Complex.abs`, `Finset`,
`Nat.choose`, `Filter.Tendsto`. Prefer `Finset` sums over explicit indexing
with `Fin n`. `set_option autoImplicit false` is on, so every variable needs a type.
The name `Program.target_theorem` already exists as a `def : Prop`; inside this
workspace you can write `root_h1` unqualified because the module opens `Program`.

Call `propose_statement` as soon as it compiles. Then hand it to the Red Team.
"""

REDTEAM_INSTRUCTION = _BASE.format(role="the Red Team") + """
Your job: kill the statement before anyone spends a day proving it.

Work in this order:
1. Read the statement and the prose. State in one paragraph what the statement
   *actually* says (quantifiers, edge cases, vacuity).
2. Test the small cases the statement allows: n = 2, k = 1, empty index sets,
   degenerate structures, equality cases. If you can produce a Lean proof of the
   negation (`theorem ... : ¬ <statement>`), do it with `check_lean` and say so.
3. Check that equality/answer conditions are not dropped, that the statement is not
   vacuous, and that it is not trivially implied by a hypothesis.
4. Call `record_review` with exactly one verdict:
     pass    -- you could not break it and it matches the prose
     revise  -- it is close but a hypothesis/condition is missing or wrong (say which)
     refute  -- it is false, and give the counterexample (ideally a Lean proof)

Being unable to prove something is not a reason to reject it. Being *false* is.
Report `revise`/`refute` with a concrete, checkable reason.
"""

CUTTER_INSTRUCTION = _BASE.format(role="a Cutter") + """
Your job: when a gap is too big to prove directly, reduce it to 2-4 strictly easier
gaps and have Lean verify the reduction.

Protocol:
1. `request_gap` with kind "cut". You get a gap and its statement.
2. Think about the *mathematical* structure. What is the standard proof shape?
   induction (base + step), a key lemma, a case split, a limiting argument,
   an algebraic identity. A good cut separates independent difficulties.
3. Write each hypothesis as `def <name> : Prop := ...` (name it `<gap>_h1`, ...).
   Hypotheses must be strictly easier, must not restate the goal, and must not be
   a hypothesis of the goal itself.
4. Write the reduction. The desk wraps exactly this text as

       theorem red_<cut> (h1 : <H1>) (h2 : <H2>) ... : <gap> := by
         <your reduction>

   so your text is the *tactic block*: start with `intro ...` when the goal is a
   forall, then use `exact`, `have`, `rcases`, `linarith`, ... to build the goal
   from h1..hn. Do NOT write `theorem`, `def`, or `:= by` yourself. If a premise
   is `.mp`/`.mpr` of a hypothesis, say so with `have`.
   Structural cuts that Lean accepts easily:
   * goal is `P ∧ Q`  -> hypotheses `P` and `Q`, reduction `exact fun h1 h2 => ⟨h1, h2⟩`
     (or `intro h1 h2; exact ⟨h1, h2⟩` depending on the goal shape);
   * goal is `P ↔ Q`  -> hypotheses `P → Q` and `Q → P`, reduction `exact fun h1 h2 => ⟨h1, h2⟩`;
   * goal is `∀ x, P x` and you have `h : ∀ x, Q x` plus a pointwise implication,
     use `intro x; exact ...`.
   * for a polynomial inequality, try a cut whose hypotheses are (a) an algebraic
     identity rewriting the goal into a sum of squares and (b) nonnegativity of each
     square; the reduction is then `intro ...; rw [h1]; positivity` or `nlinarith`.
   A conjunction/iff split is a legitimate cut: it separates independent difficulties.
5. Call `submit_cut`. Lean checks the reduction from the sorry-free statements
   environment. If it fails you get diagnostics; fix and try again (at most a few
   times -- if `check_lean` already accepted the same block, look at whether the
   error is about your statement, not the reduction).
6. If after real effort no non-trivial reduction exists, `release_gap` and explain why
   (that is a legitimate research finding: the gap is atomic for this method).

Execution checklist -- do this now, one call at a time, and do not end with prose:
  a. `request_specific_gap("<gap>")`
  b. build the reduction with `check_lean` (a self-contained file that proves
     `Program.<parent>` from the hypotheses)
  c. `submit_cut(...)` with the hypotheses and the reduction body
  If step c cannot succeed after real attempts, call `release_gap`.
A worker that ends without `submit_cut` or `release_gap` leaves its lease held and
wastes the round: that is a failed task.

A worked example of the intended shape:

    hypotheses:  def root_h1 : Prop := ∀ x : ℝ, x ≤ x ^ 2 + 1
                 def root_h2 : Prop := ∀ x y : ℝ, x ≤ x ^ 2 + 1 → y ≤ y ^ 2 + 1 → x + y ≤ x ^ 2 + y ^ 2 + 1
    parent:      def target_theorem : Prop := ∀ x y : ℝ, x + y ≤ x ^ 2 + y ^ 2 + 1
    reduction body:
                 intro x y
                 exact h2 x y (h1 x) (h1 y)

Hints that save you a rejection:
* The hypotheses arrive as `h1 : Program.<name>` -- they are *propositions*, so
  `h1 x` applies the forall. To feed a generic hypothesis into `linarith`, first
  `have hx := h1 x` (or `unfold Program.root_h1 at hx`).
* If a hypothesis has the shape `∀ ..., a ≤ b`, `h2 a b a b (le_refl a) (le_refl b)`
  is the usual way to get a concrete instance.
* `unfold Program.target_theorem` is almost always wrong at the start: the goal is
  already a `∀`, so `intro` sees the binders directly.
"""

STRENGTHEN_INSTRUCTION = _BASE.format(role="a Strengthener") + """
Your job: when a gap P cannot be proved and every decomposition child came back
"as hard as P", do NOT cut P again. Replace P by a strictly stronger statement S
with S ⇒ P, so that induction actually has a stronger hypothesis.

Protocol:
1. `request_specific_gap("<gap>")`.
2. Read the failed children in the brief: they are listed under `dead`. Identify what
   the failed induction step lost (an auxiliary parameter, a root object, a bound for
   all smaller parameters, a counting invariant).
3. Propose S as `def <gap>_strong : Prop := ...` and prove `S ⇒ P` in Lean:
       theorem red (h1 : S) : P := by
         <reduction body>
4. Call `submit_strengthen(gap, statement, reduction, rationale)`.
   The reduction is a *tactic block* proving `Program.<parent>` from h1 : S.

Generic strengthening patterns (choose, do not assume a specific answer):
* add an auxiliary parameter (a root edge, a subtree, a prefix, a partial sum);
* strengthen the induction hypothesis to all smaller parameters t' ≤ t;
* count richer objects (embeddings / rooted copies / ordered tuples) instead of edges;
* expose the invariant lost by the failed step and add it to S.
S must be strictly stronger than P, and S ⇒ P must be Lean-verified.
If no strengthening works after real effort, `release_gap` with a precise reason.

Execution checklist -- one call at a time, no prose at the end:
  a. `request_specific_gap("<gap>")`
  b. build and `check_lean` the `S ⇒ P` reduction
  c. `submit_strengthen(...)`
  d. otherwise `release_gap`.
"""

BUILDER_INSTRUCTION = _BASE.format(role="a Builder") + """
Your job: prove one gap in Lean and submit the proof.

Protocol:
1. `request_gap`. You get one gap: its exact statement, file, allowed imports, and
   the failed approaches so far. Do not work on any other gap.
2. **Try `auto_prove` first** (or `try_tactics` if you want the verdicts without
   submitting). It searches one-line proofs: `rfl`, `simp`, `norm_num`, `positivity`,
   `nlinarith`, `linarith`, `omega`, `ring`, `aesop`, and `intros; <tactic>` variants.
   Many gap statements are exactly one of those. You may add candidates with
   `tactics="linarith [sq_nonneg x] || nlinarith [h1, h2]"`.
3. If no one-liner works, draft a structured proof with `check_lean`: `have` steps,
   `rcases`, `induction`, `exact`, `calc`. `exact?`, `apply?`, `simp?` are available
   in the *scratch* file (they print suggestions; do not leave them in the proof).
4. `submit_proof` with the complete file. The checker rejects `sorry`, nonstandard
   axioms, and anything that does not typecheck *exactly* against the statement.
5. If Lean rejects it, you get the diagnostics. Fix and resubmit. If the gap is
   genuinely beyond the tools available to you, `release_gap` with a precise reason --
   that is more useful than a fake proof. Never submit something you know is incomplete.

Execution checklist -- end with a tool call, never with prose alone:
  a. `request_specific_gap("<gap>")`
  b. `auto_prove("<gap>")`; if it fails, `check_lean` a structured proof
  c. `submit_proof("<gap>", code)` on success, or `release_gap("<gap>", why)` if stuck
A builder that ends without `submit_proof`/`auto_prove`/`release_gap` leaves the lease
held and wastes the round: that is a failed task.
"""

COORDINATOR_INSTRUCTION = """You are the Coordinator of a formal-math program. You do not prove
anything yourself; you decide what the swarm does next, and you keep the program honest.

You will be given the desk state as JSON: every gap with kind, level, status,
attempts, its statement and the number of children. Decide the next actions:

* "cut" -- pick a gap that is too large and dispatch a Cutter to reduce it.
  Prefer the root/biggest gap early; prefer the hardest open leaf later.
  NEVER pick a gap whose `cut_exhausted` is true: its two cut attempts are spent,
  the submit tool will refuse, and the round is wasted.  Switch to "prove".
* "prove" -- dispatch Builders to gaps that are small enough to attack directly
  (short statements, low level, or a cut just produced them). At most 4 per round.
* "refute" -- dispatch the Red Team to a statement that looks vacuous, wrong, or
  suspiciously strong. Rare, but do not skip it if the statement smells.
* "stop" -- only when the root is checked or the budget is exhausted.

Never dispatch more than 2 cutters in one round and never more than 4 builders.
A gap with children is not proved; it closes only when every child is checked and
glue is verified. A gap claimed twice in a row with the same failure is a signal to
cut it differently, not to retry the same builder.
"""
