"""Tests that never touch an LLM: desk invariants, Lean artifacts, cut wall.

Run:  python -m pytest test_gapdesk.py -q     (or python test_gapdesk.py)
Set DQ_SKIP_LEAN=1 to skip the (slow) real Lean elaborations.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lean4_gapdesk import artifacts as A
from lean4_gapdesk.config import SETTINGS
from lean4_gapdesk.desk import Desk, DeskError
from lean4_gapdesk.lean_check import LeanProject
from lean4_gapdesk.models import CutProposal, Kind, Level, Program, ProofSubmission, Status, Unit
from lean4_gapdesk.store import Store, slugify

ROOT = Path(__file__).resolve().parent / "_test_ws"
SKIP_LEAN = os.environ.get("DQ_SKIP_LEAN") == "1"


def fresh_store(name: str) -> tuple[Store, Desk]:
    store = Store(ROOT / "programs")
    slug = slugify(name)
    if store.exists(slug):
        import shutil
        shutil.rmtree(store.dir(slug))
    store.create(Program(id=slug, slug=slug, title=name, goal="test"))
    return store, Desk(store, slug)


def root_unit(slug: str, statement: str = "def target_theorem : Prop := (1 : Nat) + 1 = 2\n") -> Unit:
    return Unit(id="root", program=slug, kind=Kind.prove, level=Level.warmup,
                statement_name="target_theorem", statement=statement, points=10)


# ---------------------------------------------------------------- desk

def test_transition_guards():
    store, desk = fresh_store("guards")
    desk.add_unit(root_unit(desk.slug))
    card = desk.claim("w1", "root", lease_seconds=60)
    assert card["gap"] == "root"
    # idempotent for the same holder (a dispatched worker takes up its own lease)
    again = desk.claim("w1", "root", lease_seconds=60)
    assert again["gap"] == "root" and desk.state().units["root"].attempts == 1
    desk.submit_proof("w1", "root", ProofSubmission(submitted_by="w1", verdict="pass"))
    assert desk.state().units["root"].status == Status.submitted
    desk.verdict("root", True, "ok")
    assert desk.state().units["root"].status == Status.checked
    with pytest_raises(DeskError):
        desk.verdict("root", True, "again")


def test_lease_limit_and_expiry():
    store, desk = fresh_store("leases")
    desk.add_unit(root_unit(desk.slug))
    for i in range(5):
        desk.add_unit(Unit(id=f"g{i}", program=desk.slug, kind=Kind.prove, level=Level.warmup,
                           statement_name=f"g{i}", statement=f"def g{i} : Prop := True\n"))
    # one worker holding three gaps; another worker may not steal one of them
    for i in range(3):
        desk.claim("worker", f"g{i}", lease_seconds=60, max_held=5)
    with pytest_raises(DeskError):
        desk.claim("other", "g0", lease_seconds=60, max_held=3)
    # a different worker takes over an expired lease instead of being deadlocked
    st = desk.state()
    st.units["g1"].lease_expires = time.time() - 1
    desk.store.save(st)
    card = desk.claim("b", "g1", lease_seconds=60)
    assert card["gap"] == "g1"
    # the per-holder limit is enforced
    for i in (3, 4):
        desk.claim("worker", f"g{i}", lease_seconds=60, max_held=6)
    desk.claim("worker", "root", lease_seconds=60, max_held=6)
    with pytest_raises(DeskError):
        desk.claim("worker", "g1", lease_seconds=60, max_held=5)


def test_cut_registers_children_and_rejects_trivial():
    store, desk = fresh_store("cuts")
    desk.add_unit(root_unit(desk.slug, "def target_theorem : Prop := True\n"))
    hyps = [Unit(id="h1", program=desk.slug, statement_name="h1", statement="def h1 : Prop := True\n"),
            Unit(id="h2", program=desk.slug, statement_name="h2", statement="def h2 : Prop := True\n")]
    cut = CutProposal(id="cut-x", by="c1", reduction_source="  exact h1")
    desk.register_cut("c1", "root", cut, hyps)
    st = desk.state()
    assert st.units["root"].children == ["h1", "h2"]
    assert st.units["root"].accepted_cut == "cut-x"
    # a hypothesis that restates the goal is not a cut
    with pytest_raises(DeskError):
        desk.register_cut("c2", "root", CutProposal(id="cut-y", by="c2"), [
            Unit(id="z1", program=desk.slug, statement_name="z1", statement="def z1 : Prop := True\n"),
            Unit(id="z2", program=desk.slug, statement_name="z2", statement="def target_theorem : Prop := True\n")])


def test_retry_budget_blocks():
    store, desk = fresh_store("budget")
    desk.attempt_budget = 4
    desk.add_unit(root_unit(desk.slug))
    for i in range(4):
        desk.claim("w", "root", lease_seconds=60)
        desk.release("w", "root", f"fail {i}")
    assert desk.state().units["root"].status == Status.blocked


def test_scoring_prefers_high_value_gaps():
    store, desk = fresh_store("score")
    desk.add_unit(root_unit(desk.slug))
    desk.add_unit(Unit(id="hard", program=desk.slug, kind=Kind.prove, level=Level.open,
                       statement_name="hard", statement="def hard : Prop := True\n", points=100))
    desk.add_unit(Unit(id="easy", program=desk.slug, kind=Kind.prove, level=Level.warmup,
                       statement_name="easy", statement="def easy : Prop := True\n", points=10))
    card = desk.claim_next("w")
    # score = points * (1 + level_rank) / (1 + attempts) / (1 + failures)
    assert card["gap"] == "hard", card


# ---------------------------------------------------------------- artifacts

def test_statement_normalisation():
    src, err = A.statement_ok("theorem wrong_name : Prop := True", "target_theorem")
    assert err and "named" in err
    src, err = A.statement_ok("def target_theorem : Prop := (1:Nat) = 1", "target_theorem")
    assert not err and src.startswith("def target_theorem")
    src, err = A.statement_ok("∀ n : Nat, n = n", "target_theorem")
    assert not err and "∀ n : Nat" in src
    src, err = A.statement_ok("def target_theorem : Prop := True := by trivial", "target_theorem")
    assert err


def test_glue_and_check_texts():
    u = Unit(id="root", program="p", statement_name="target_theorem",
             statement="def target_theorem : Prop := True\n")
    h1 = Unit(id="h1", program="p", statement_name="h1", statement="def h1 : Prop := True\n")
    h2 = Unit(id="h2", program="p", statement_name="h2", statement="def h2 : Prop := True\n")
    glue = A.glue_source(u, [h1, h2], "cut-1")
    assert "import Program.Prog.Cuts.cut_1" in glue
    assert A.glue_name("root") in glue and A.red_name("cut-1") in glue
    cut = A.cut_module_source("cut-1", "c", u, [h1, h2], "exact fun _ _ => by trivial")
    assert "(h1 : Program.h1)" in cut and "(h2 : Program.h2)" in cut
    # the cut wall never allows the goal to be assumed
    block = A.cut_check_block("cut-1", u, [h1, h2])
    assert "example (h1 : Program.h1) (h2 : Program.h2) : Program.target_theorem" in block


def test_forbidden_tokens():
    proj = LeanProject(ROOT / "tokenproj")
    res = proj.check({"Program/Prog/X.lean": "theorem x : True := by\n  sorry\n"}, "")
    assert res.verdict == "forbidden"


# ---------------------------------------------------------------- real Lean

def _project(name: str) -> LeanProject:
    proj = LeanProject(ROOT / "lean" / name)
    proj.scaffold()
    return proj


def test_lean_accepts_real_proof_and_prints_axioms():
    if SKIP_LEAN:
        return
    proj = _project("accept")
    (proj.root / "Program" / "Prog" / "Statements.lean").write_text(
        "import Mathlib\n", encoding="utf-8", newline="\n")
    res = proj.check({"Program/Prog/T.lean": "import Program.Prog.Statements\n"
                                               "theorem t : (1:Nat) + 1 = 2 := by norm_num\n"},
                     "#print axioms t\n", expected_axioms=["t"], timeout=600)
    assert res.ok, res.feedback()
    assert set(res.axioms.get("t") or []) <= {"propext", "Classical.choice", "Quot.sound"}, res.axioms


def test_lean_rejects_false_and_sorry():
    if SKIP_LEAN:
        return
    proj = _project("reject")
    (proj.root / "Program" / "Prog" / "Statements.lean").write_text(
        "import Mathlib\n", encoding="utf-8", newline="\n")
    res = proj.check({"Program/Prog/T.lean": "import Program.Prog.Statements\n"
                                               "theorem t : (1:Nat) + 1 = 3 := by norm_num\n"},
                     "#print axioms t\n", timeout=600)
    assert not res.ok and res.verdict == "error"


def pytest_raises(exc):
    class Ctx:
        def __enter__(self):
            return self

        def __exit__(self, et, ev, tb):
            assert et is not None and issubclass(et, exc), f"expected {exc}, got {et}"
            return True
    return Ctx()


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            t0 = time.time()
            try:
                fn()
                print(f"PASS {name} ({time.time()-t0:.1f}s)")
            except Exception as exc:
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    print("failed:", failed)
    sys.exit(1 if failed else 0)
