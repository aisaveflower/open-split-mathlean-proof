"""Golden-path integration test: drive the desk + Lean verifier without any LLM.

This is the regression proof that the machinery itself works.  It builds a real
program, proves a root by a machine-checked reduction into two children, proves
the children, glues, and asserts that the root theorem is closed in Lean.

    python scripts/golden_path.py

Every check runs actual `lake build` against the prebuilt Mathlib (about 1-2 min
the first time, then seconds).
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lean4_gapdesk import artifacts as A
from lean4_gapdesk.config import SETTINGS
from lean4_gapdesk.desk import Desk
from lean4_gapdesk.models import CutProposal, Kind, Level, Program, ProofSubmission, Status, Unit
from lean4_gapdesk.runtime import Runtime
from lean4_gapdesk.store import Store

SLUG = "golden-two-lemma"

ROOT_STATEMENT = "def target_theorem : Prop :=\n  ∀ x y : ℝ, x + y ≤ x ^ 2 + y ^ 2 + 1\n"
H1 = "def root_h1 : Prop :=\n  ∀ x : ℝ, x ≤ x ^ 2 + 1\n"
H2 = "def root_h2 : Prop :=\n  ∀ x y : ℝ, x ≤ x ^ 2 + 1 → y ≤ y ^ 2 + 1 → x + y ≤ x ^ 2 + y ^ 2 + 1\n"

# proofs written the way a Builder would submit them (imports are owned by the desk)
H1_PROOF = """theorem proved_root_h1 : Program.root_h1 := by
  intro x
  nlinarith [sq_nonneg (x - 1/2)]
"""
H2_PROOF = """theorem proved_root_h2 : Program.root_h2 := by
  intro x y hx hy
  nlinarith [sq_nonneg (x - 1/2), sq_nonneg (y - 1/2)]
"""
REDUCTION = """intro x y
exact h2 x y (h1 x) (h1 y)"""


def main() -> int:
    store = Store(SETTINGS.programs_dir)
    if store.exists(SLUG):
        shutil.rmtree(store.dir(SLUG))
    program = Program(id=SLUG, slug=SLUG, title="Golden path: two-lemma reduction",
                      goal="Prove x + y ≤ x² + y² + 1 by cutting into one-variable lemmas.",
                      domain="algebra", difficulty="warmup", phase="work")
    store.create(program)
    rt = Runtime(program)
    rt.sync()

    root = Unit(id="root", program=SLUG, kind=Kind.prove, level=Level.warmup,
                statement_name="target_theorem", statement=ROOT_STATEMENT, points=100,
                notes={"gate": "passed"})
    rt.desk.add_unit(root)

    # --- 1. statement gate -------------------------------------------------
    res = rt.verifier.check_statement(program.title, [root], root, timeout=SETTINGS.lean_timeout_s,
                                      log_path=rt._log_path("golden-stmt"))
    assert res.ok, f"statement gate failed:\n{res.feedback()}"
    print(f"[1/5] statement gate: pass ({res.seconds:.0f}s)")

    # --- 2. cut ------------------------------------------------------------
    cut_id = "cut-golden"
    hyps = [
        Unit(id="root_h1", program=SLUG, kind=Kind.prove, level=Level.warmup,
             statement_name="root_h1", statement=H1, statement_source=H1, parent="root",
             sketch="one-variable base case: x ≤ x² + 1"),
        Unit(id="root_h2", program=SLUG, kind=Kind.prove, level=Level.warmup,
             statement_name="root_h2", statement=H2, statement_source=H2, parent="root",
             sketch="two-variable assembly step"),
    ]
    rt.sync()
    res = rt.verifier.check_cut(cut_id, "fixture-cutter", root, hyps, REDUCTION,
                                timeout=SETTINGS.lean_timeout_s, log_path=rt._log_path("golden-cut"))
    assert res.ok, f"cut wall rejected the reduction:\n{res.feedback()}"
    print(f"[2/5] cut wall: pass ({res.seconds:.0f}s, axioms={res.axioms})")
    cut = CutProposal(id=cut_id, by="fixture-cutter", child_statements=[H1, H2],
                      reduction_source=REDUCTION, rationale="H1 and H2 imply the goal", lean_ok=True,
                      axioms=res.axioms.get(A.red_name(cut_id)) or [], verdict="pass")
    rt.desk.register_cut("fixture-cutter", "root", cut, hyps)
    rt.sync()  # the hypotheses are real statements now
    for h in ("root_h1", "root_h2"):
        rt.desk.bind(f"builder-{h}", h, lease_seconds=600)
    rt.sync()
    print(f"[3/5] cut registered: root -> {cut.child_ids}")

    # --- 3. prove the children --------------------------------------------
    for uid, src in (("root_h1", H1_PROOF), ("root_h2", H2_PROOF)):
        unit = rt.desk.state().units[uid]
        res = rt.verifier.check_proof(unit, src, timeout=SETTINGS.lean_timeout_s,
                                      log_path=rt._log_path(f"golden-{uid}"))
        assert res.ok, f"proof of {uid} rejected:\n{res.feedback()}"
        sub = ProofSubmission(submitted_by=f"builder-{uid}", source=src, lean_ok=True,
                              main_file=f"{uid}_Proof.lean", verdict="pass",
                              axioms=res.axioms.get(A.proved_name(uid)) or [],
                              check_seconds=res.seconds)
        rt.desk.submit_proof(f"builder-{uid}", uid, sub)
        rt.desk.verdict(uid, True, "lean pass")
        rt.sync()
        print(f"[4/5] {uid} proved ({res.seconds:.0f}s, axioms={sub.axioms})")

    # --- 4. glue -----------------------------------------------------------
    st = rt.desk.state()
    proofs = {h: rt.desk.state().units[h].proofs[-1].source for h in ("root_h1", "root_h2")}
    res = rt.verifier.check_glue(st.units["root"], [st.units[h] for h in ("root_h1", "root_h2")],
                                 cut_id, REDUCTION, proofs, timeout=SETTINGS.lean_timeout_s,
                                 log_path=rt._log_path("golden-glue"))
    assert res.ok, f"glue rejected:\n{res.feedback()}"
    rt.desk.close_with_glue("root", A.glue_name("root"),
                            res.axioms.get(A.glue_name("root")) or [], res.seconds)
    rt.sync()
    print(f"[5/5] glue: pass ({res.seconds:.0f}s) -> root is {rt.desk.state().units['root'].status.value}")

    final = rt.desk.state()
    assert final.units["root"].status == Status.checked
    for depth, u in rt.desk.tree():
        print(f"      {'  ' * depth}{u.id}  {u.status.value:8}  {u.statement_name}")
    out = final.program
    out.phase = "done"
    rt.store.save(final)
    (rt.paths.root / "GOLDEN.json").write_text(json.dumps({
        "verified": True, "root": "root", "cut": cut_id,
        "children": ["root_h1", "root_h2"],
        "statement": ROOT_STATEMENT, "reduction": REDUCTION,
        "axioms": final.units["root"].proofs[-1].axioms,
        "lean_checks": rt.lean_checks, "lean_seconds": round(rt.lean_seconds, 1),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nGolden path verified in Lean. See", rt.paths.root / "GOLDEN.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
