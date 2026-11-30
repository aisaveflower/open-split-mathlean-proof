"""Runtime: binds the desk, the Lean project and the LLM tools together.

One `Runtime` per program run.  Tools are plain Python functions; ADK turns them
into function declarations for the model.  Every mutating tool closes over the
actor name (the agent role), so the desk's audit trail is real: a proof cannot
claim to have been submitted by anyone but the agent that produced it.
"""
from __future__ import annotations

import json
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from . import artifacts as A
from .config import SETTINGS
from .desk import Desk, DeskError
from .lean_check import LeanProject, strip_markdown_fence, axioms_summary
from .models import (
    CutProposal, Kind, Level, Program, ProofSubmission, Status, Unit, new_id, now,
)
from .store import Paths, Store


# ---------------------------------------------------------------- helpers

def _strip_own_namespace(body: str) -> str:
    """Agents like to wrap everything in `namespace Program`; the desk already opens it."""
    lines = body.splitlines()
    if any(line.strip() == "namespace Program" for line in lines):
        lines = [line for line in lines if line.strip() not in ("namespace Program", "end Program")]
    return "\n".join(lines)


def ensure_imports(code: str, header: str, open_ns: bool = True) -> str:
    """Prepend the desk-owned imports so an agent may submit a bare body."""
    body = strip_markdown_fence(code or "")
    lines = [l for l in body.splitlines() if not l.strip().startswith("import ")]
    body = _strip_own_namespace("\n".join(lines)).lstrip("\n")
    ns = "open Program\n\n" if open_ns and not body.lstrip().startswith(("namespace", "open Program")) else ""
    return header.rstrip() + "\n\n" + ns + body


def as_proof_module(unit: Unit, code: str) -> str:
    """Agent body -> a module that defines `Program.proved_<id>`."""
    return A.as_proof_module(unit, code)


def card_text(card: dict) -> str:
    dead = "\n".join(f"  - {d}" for d in card.get("dead") or []) or "  (none)"
    return (
        f"gap: {card['gap']}   kind: {card['kind']}   level: {card['level']}   points: {card['points']}\n"
        f"theorem to prove: {card['theorem']} : Program.{card['statement_name']}\n"
        f"file you are writing: {card['target_file']}\n"
        f"imports available: {', '.join(card['imports'])}\n"
        f"attempt: {card['attempt']}\n"
        f"statement (Lean):\n{card['statement']}\n"
        f"context:\n{card.get('context') or '(none)'}\n"
        f"sketch from the orchestrator:\n{card.get('sketch') or '(none)'}\n"
        f"known dead ends:\n{dead}\n"
    )


# ---------------------------------------------------------------- runtime

@dataclass
class Runtime:
    program: Program
    settings: Any = SETTINGS
    store: Store = field(init=False)
    desk: Desk = field(init=False)
    paths: Paths = field(init=False)
    project: LeanProject = field(init=False)
    verifier: A.Verifier = field(init=False)
    run_id: str = field(default_factory=lambda: time.strftime("%Y%m%d-%H%M%S"))
    lean_checks: int = 0
    lean_seconds: float = 0.0
    trace: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.store = Store(self.settings.programs_dir)
        self.desk = Desk(self.store, self.program.slug, attempt_budget=self.settings.attempt_budget)
        self.paths = Paths(self.settings.programs_dir, self.program.slug)
        self.paths.ensure()
        self.project = LeanProject(self.paths.lean)
        self.project.scaffold()
        self.verifier = A.Verifier(self.project)

    # -- logging ---------------------------------------------------------
    def log(self, actor: str, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {actor}: {msg}"
        print(line, flush=True)
        self.trace.append({"ts": time.time(), "actor": actor, "msg": msg})
        p = self.paths.logs / f"run-{self.run_id}.log"
        try:
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    # -- lean ------------------------------------------------------------
    def _log_path(self, tag: str) -> Path:
        return self.paths.logs / "lean" / f"{tag}-{int(time.time())}.log"

    def run_lean_check(self, modules: dict[str, str], block: str, tag: str,
                       expected_axioms=()) -> Any:
        self.lean_checks += 1
        res = self.project.check(modules, block, log_path=self._log_path(tag),
                                 timeout=self.settings.lean_timeout_s,
                                 expected_axioms=expected_axioms)
        self.lean_seconds += res.seconds
        self.log("lean", f"{tag}: verdict={res.verdict} in {res.seconds:.0f}s "
                         f"axioms=({axioms_summary(res.axioms)})")
        return res

    # -- state sync ------------------------------------------------------
    def sync(self) -> None:
        """Regenerate the whole Lean project from the desk."""
        st = self.desk.state()
        units = list(st.units.values())
        self.project.scaffold()
        self.verifier.write_statements(st.program.title, units)
        for u in units:
            body = self._proof_body(u)
            path = self.paths.lean / A.node_rel(u.id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(A.node_proof_source(u, body), encoding="utf-8", newline="\n")
            if u.accepted_cut:
                cut = next((c for c in u.cuts if c.id == u.accepted_cut), None)
                if cut:
                    hyps = [st.units[c] for c in cut.child_ids if c in st.units]
                    cp = self.paths.lean / A.cut_rel(cut.id)
                    cp.parent.mkdir(parents=True, exist_ok=True)
                    cp.write_text(A.cut_module_source(cut.id, cut.by, u, hyps, self._cut_body(cut)),
                                  encoding="utf-8", newline="\n")
            if u.children and u.accepted_cut:
                cut = next((c for c in u.cuts if c.id == u.accepted_cut), None)
                hyps = [st.units[c] for c in cut.child_ids if c in st.units]
                gp = self.paths.lean / "Program" / "Prog" / "Nodes" / f"{A.safe_id(u.id)}_Glue.lean"
                gp.write_text(A.glue_source(u, hyps, cut.id), encoding="utf-8", newline="\n")

    def _proof_body(self, u: Unit) -> str:
        if u.status == Status.checked:
            for p in reversed(u.proofs):
                if p.lean_ok and p.source:
                    return _body_of(p.source)
        return "  sorry"

    def _cut_body(self, cut: CutProposal) -> str:
        return _body_of(cut.reduction_source or "  sorry")

    # -- verification API ------------------------------------------------
    def verify_proof(self, unit_id: str, code: str) -> Any:
        st = self.desk.state()
        u = st.units[unit_id]
        self.sync()
        res = self.verifier.check_proof(u, code, timeout=self.settings.lean_timeout_s,
                                        log_path=self._log_path(f"proof-{unit_id}"))
        self.lean_checks += 1
        self.lean_seconds += res.seconds
        return res

    def verify_cut(self, cut_id: str, by: str, parent_id: str, hyp_specs: list[dict],
                   body: str) -> tuple[Any, list[Unit]]:
        st = self.desk.state()
        parent = st.units[parent_id]
        hyps = []
        for i, spec in enumerate(hyp_specs, 1):
            name = (spec.get("statement_name") or "").strip()
            if not A.lean_ident_ok(name) or name in st.units:
                raise DeskError(f"hypothesis {i}: bad or duplicate name {name!r}")
            src = spec.get("statement") or ""
            stmt, err = A.statement_ok(src, name)
            if err:
                raise DeskError(f"hypothesis {i}: {err}")
            hyps.append(Unit(
                id=name, program=self.program.slug, kind=Kind.prove, level=parent.level,
                statement_name=name, statement=stmt, statement_hash=A.statement_hash(stmt),
                statement_source=src, parent=parent_id, points=max(3, parent.points // 2),
                sketch=(spec.get("rationale") or "")[:1500],
                context=f"Sub-goal of {parent_id} ({parent.statement_name}).",
            ))
        self.sync()
        res = self.verifier.check_cut(cut_id, by, parent, hyps, body,
                                      timeout=self.settings.lean_timeout_s,
                                      log_path=self._log_path(f"cut-{cut_id}"))
        self.lean_checks += 1
        self.lean_seconds += res.seconds
        return res, hyps

    # -- report ----------------------------------------------------------
    def report(self) -> dict:
        st = self.desk.state()
        root = st.units.get(st.program.root_unit or "")
        return {
            "program": st.program.slug,
            "phase": st.program.phase,
            "root": st.program.root_unit,
            "root_checked": bool(root and root.status == Status.checked),
            "stats": st.stats(),
            "lean_checks": self.lean_checks,
            "lean_seconds": round(self.lean_seconds, 1),
        }


def _body_of(source: str) -> str:
    """Cut a `theorem ... := by\n<body>` down to <body> (indentation preserved)."""
    src = strip_markdown_fence(source or "")
    lines = src.splitlines()
    for i, line in enumerate(lines):
        if ":=" in line and "by" in line.split(":=", 1)[1]:
            return "\n".join(lines[i + 1:]) or "  sorry"
    return src or "  sorry"
