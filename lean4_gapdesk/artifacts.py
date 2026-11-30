"""Lean artifact generation and verification for one program.

Everything an agent submits is a *source file*, never a claim.  This module turns
submissions into the exact Lean text that gets compiled, and defines the three
places where Lean has to say yes before the desk moves on:

  statement gate  the `def gap_x : Prop` the agents agreed on elaborates
  proof gate      a builder's theorem of `gap_x` compiles and uses only
                  standard axioms
  cut wall        `H1 -> ... -> Hn -> gap_x` compiles from the *sorry-free*
                  statements environment, so a cut cannot smuggle the goal in

`Statements.lean` contains only `def`s (no proofs, no `sorry`).  That is what
makes the cut wall meaningful: if a reduction secretly depends on the statement
it is reducing, Lean reports `sorryAx` for it and the cut is refused.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from .lean_check import CheckResult, LeanProject, lean_ident_ok, strip_markdown_fence
from .models import CutProposal, Unit, sha

STATEMENT_HEADER = """import Mathlib

/-! # {title}

Formal statements for one research program.  Each `def` below is one gap in the
desk.  Nothing here is proved and nothing here may contain a proof term, so this
file is the sorry-free environment that every cut is checked against.
-/

set_option autoImplicit false
set_option maxHeartbeats 400000

namespace Program

"""

STATEMENT_FOOTER = "\nend Program\n"


STATEMENTS_MODULE = "Program.Prog.Statements"


def safe_id(unit_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", unit_id)


def thm_name(unit_id: str) -> str:
    return "thm_" + safe_id(unit_id)


def proved_name(unit_id: str) -> str:
    return "proved_" + safe_id(unit_id)


def red_name(cut_id: str) -> str:
    return "red_" + safe_id(cut_id)


def glue_name(unit_id: str) -> str:
    return "glue_" + safe_id(unit_id)


def node_rel(unit_id: str) -> str:
    return f"Program/Prog/Nodes/{safe_id(unit_id)}.lean"


def cut_rel(cut_id: str) -> str:
    return f"Program/Prog/Cuts/{safe_id(cut_id)}.lean"


def node_mod(unit_id: str) -> str:
    return f"Program.Prog.Nodes.{safe_id(unit_id)}"


def cut_mod(cut_id: str) -> str:
    return f"Program.Prog.Cuts.{safe_id(cut_id)}"


# ---------------------------------------------------------------- statement text

def normalise_statement(source: str, expected_name: str) -> tuple[str, str]:
    """Turn agent output into `def <name> : Prop := <prop>`; returns (source, error)."""
    src = strip_markdown_fence(source or "")
    if not src:
        return "", "empty statement"
    src = re.sub(r"^\s*import\s+[^\n]+\n", "", src)
    m = re.match(r"^\s*(?:theorem|lemma|def|abbrev)\s+([A-Za-z_][A-Za-z0-9_']*)", src)
    if m:
        name = m.group(1)
        if name != expected_name:
            return "", f"statement must be named {expected_name!r}, got {name!r}"
        src = re.sub(r"^\s*(?:theorem|lemma|abbrev)\s+", "def ", src, count=1)
        if re.search(r":=\s*by\b", src):
            return "", "statement must be a proposition, not a proof (`:= by` found)"
        if re.search(r"\bsorry\b", src):
            return "", "statement must not contain sorry"
        if "axiom" in src:
            return "", "statement must not declare axioms"
        return src.strip() + "\n", ""
    prop = src.strip()
    if prop.endswith(":="):
        prop = prop[:-2].rstrip()
    return f"def {expected_name} : Prop :=\n  {prop}\n", ""


def statements_source(program_title: str, units: Iterable[Unit]) -> str:
    body = [STATEMENT_HEADER.replace("{title}", program_title)]
    for u in units:
        body.append(f"/-- `{u.id}` -- {u.kind.value}/{u.level.value} --/")
        body.append(u.statement.strip() + "\n")
    body.append(STATEMENT_FOOTER)
    return "\n".join(body)


def statement_skeleton(statement_name: str) -> str:
    """A sorry-free illustration of what a proof file looks like, for prompts."""
    return (
        f"import Program.Prog.Statements\n\n"
        f"open Program\n\n"
        f"theorem {proved_name('<gap>')} : {statement_name} := by\n"
        f"  -- your proof here\n"
        f"  sorry  -- must be removed\n"
    )


# ---------------------------------------------------------------- node text

def node_proof_source(unit: Unit, body: str = "  sorry\n") -> str:
    return (
        "import Program.Prog.Statements\n\n"
        f"/-! # Gap `{unit.id}`\n\n"
        f"Prove `{unit.statement_name}`.  The statement is a `def ... : Prop` in\n"
        f"`Program/Prog/Statements.lean`; this file must not restate or weaken it.\n"
        f"-/\n\n"
        f"namespace Program\n\n"
        f"theorem {proved_name(unit.id)} : {unit.statement_name} := by\n"
        f"{_indent_body(body)}\n\n"
        f"end Program\n"
    )


def node_wrapper_source(unit: Unit, submission_rel: str) -> str:
    return (
        "import Program.Prog.Statements\n"
        f"import {submission_rel[:-5].replace('/', '.')}\n\n"
        f"namespace Program\n\n"
        f"theorem {thm_name(unit.id)} : {unit.statement_name} := {proved_name(unit.id)}\n\n"
        f"end Program\n"
    )


def proof_check_block(unit: Unit) -> str:
    return f"#print axioms Program.{proved_name(unit.id)}\n"


def _strip_own_namespace(body: str) -> str:
    """Normalise an agent's source so the desk can own namespaces and headers.

    * drop `namespace Program` / `end Program` (the desk places the declaration)
    * drop Lean block comments: the desk adds its own header, and Lean forbids
      nesting `/- ... -/`, so an agent comment would break the header
    * drop `#warning`/`#check`/`#eval` directives, which are noise in a proof file
    """
    body = re.sub(r"/-.*?-/", "", body, flags=re.S)
    lines = body.splitlines()
    if any(line.strip() == "namespace Program" for line in lines):
        lines = [line for line in lines if line.strip() not in ("namespace Program", "end Program")]
    kept = [line for line in lines if not re.match(r"^\s*#(warning|check|print|eval|reduce|simp)\b", line)]
    return "\n".join(kept)


def _drop_invented_wrappers(body: str, unit: Unit) -> str:
    """Agents sometimes add `theorem thm_<id> : <goal> := proved_<id>`.

    The desk never needs that second declaration, and after a qualified
    `Program.proved_<id>` a root-level wrapper cannot see it.  Drop it.
    """
    out: list[str] = []
    skipping = False
    for line in body.splitlines():
        if re.match(rf"^\s*(theorem|lemma)\s+(?:Program\.)?thm_{re.escape(safe_id(unit.id))}\b", line):
            skipping = True
            continue
        if skipping:
            if not line.strip():
                continue
            if re.match(r"^\s*(theorem|lemma|def|example|section|namespace|end)\b", line):
                skipping = False
            else:
                continue
        out.append(line)
    return "\n".join(out)


def _qualify_proved(body: str, unit: Unit) -> str:
    """A `theorem proved_x` written at root level must live at `Program.proved_x`."""
    body = _drop_invented_wrappers(body, unit)
    pat = re.compile(rf"(?m)^(\s*)(?:theorem|lemma)\s+(?:Program\.)?{re.escape(proved_name(unit.id))}\b")
    return pat.sub(rf"\1theorem Program.{proved_name(unit.id)}", body, count=1)


def as_proof_module(unit: Unit, code: str) -> str:
    """Agent body -> a module that defines `Program.proved_<id>`."""
    body = strip_markdown_fence(code or "")
    body = "\n".join(l for l in body.splitlines() if not l.strip().startswith("import ")).lstrip("\n")
    body = _strip_own_namespace(body)
    body = _qualify_proved(body, unit)
    head = (f"import {STATEMENTS_MODULE}\n\n"
            f"-- submitted proof for `{unit.id}`\n\n")
    if re.search(rf"(?m)^\s*theorem\s+Program\.{re.escape(proved_name(unit.id))}\b", body):
        return head + body.rstrip() + "\n"
    return head + "namespace Program\n\n" + body.rstrip() + "\n\nend Program\n"


def as_proof_body(unit: Unit, code: str) -> str:
    """Wrap a bare tactic block into `theorem Program.proved_<id> : <stmt> := by <body>`."""
    body = strip_markdown_fence(code or "")
    body = "\n".join(l for l in body.splitlines() if not l.strip().startswith("import ")).lstrip("\n")
    body = _strip_own_namespace(body)
    if re.search(rf"(?m)^\s*(theorem|lemma|def)\b", body):
        return as_proof_module(unit, body)
    head = (f"import {STATEMENTS_MODULE}\n\n"
            f"-- submitted proof for `{unit.id}`\n\n"
            f"theorem Program.{proved_name(unit.id)} : Program.{unit.statement_name} := by\n")
    return head + _indent_body(body) + "\n"


# ---------------------------------------------------------------- cut text

def _indent_body(body: str, pad: int = 2) -> str:
    """Put an agent's tactic block under `:= by`, keeping its internal structure intact.

    Models often write the first tactic at column 0 and its siblings at column 2.
    Lean then parses the sibling as an *argument* of the previous term
    (`h1 obtain ...`), which surfaces as "Function expected at h1".  Align the
    first line with the shallowest sibling before applying the uniform pad.
    """
    lines = (body or "").splitlines() or ["sorry"]
    if not any(l.strip() for l in lines):
        return " " * pad + "sorry"
    indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    first = indents[0]
    rest_min = min(indents[1:]) if len(indents) > 1 else first
    if first < rest_min:
        lines[0] = " " * (rest_min - first) + lines[0]
        base = rest_min
    else:
        base = min(indents)
    out = []
    for line in lines:
        if not line.strip():
            out.append("")
        else:
            cur = len(line) - len(line.lstrip())
            out.append(" " * (pad + max(0, cur - base)) + line.lstrip())
    return "\n".join(out)


def _normalise_tactic_block(body: str, parent_stmt: str = "", hyp_stmts: list[str] | None = None) -> str:
    """Repair two syntactic traps that account for most cut rejections.

    1. `unfold <parent>` at the start hides the forall binders from `intro`.
    2. hypotheses arrive as `h1 : Program.root_h1` (a `def`), so `linarith` cannot
       see inside them; unfolding them at the context makes the reduction provable.

    These are syntactic.  If the proof needed the opposite of a rewrite, Lean still
    rejects it -- nothing here can turn a false reduction into a true one.
    """
    if not body:
        return body
    out = "\n".join(l for l in body.splitlines()
                    if not re.match(rf"^(unfold|dsimp only \[)\s*.*\b{re.escape(parent_stmt)}\b", l.strip()))
    # Mathlib renamed this lemma (capital M); models still emit the old snake-case name.
    return out.replace("Finset.card_insert_of_not_mem", "Finset.card_insert_of_notMem")


def cut_module_source(cut_id: str, cut_by: str, parent: Unit, hyps: list[Unit],
                      body: str = "  sorry\n", hyps_module: str = "") -> str:
    args = " ".join(f"(h{i+1} : Program.{h.statement_name})" for i, h in enumerate(hyps))
    hypo_doc = "".join(f"  * `{h.statement_name}`\n" for h in hyps)
    imports = "import Program.Prog.Statements\n"
    if hyps_module:
        imports += f"import {hyps_module}\n"
    # Hypothesis names are `def`s; a `let` inside one is opaque to `obtain`/`linarith`
    # until it is unfolded in the local context.  This is purely syntactic.
    prelude = ""
    if hyps:
        defs = ", ".join(f"Program.{h.statement_name}" for h in hyps)
        vars_ = " ".join(f"h{i+1}" for i in range(len(hyps)))
        prelude = f"  dsimp only [{defs}] at {vars_}\n"
    return (
        imports + "\n"
        f"/-! # Cut `{cut_id}` by `{cut_by}`\n\n"
        f"Reduces `{parent.statement_name}` to:\n{hypo_doc}-/\n\n"
        "namespace Program\n\n"
        f"theorem {red_name(cut_id)} {args} : {parent.statement_name} := by\n"
        f"{prelude}"
        f"{_indent_body(_normalise_tactic_block(body, parent.statement_name, [h.statement_name for h in hyps]))}\n\n"
        "end Program\n"
    )


FACILITY = "Program/Prog/Facility"


def facility_rel(name: str) -> str:
    return f"{FACILITY}/{name}.lean"


def facility_mod(name: str) -> str:
    return f"Program.Prog.Facility.{name}"


def facility_proof_source(name: str, source: str) -> str:
    """Legacy helper: keep for callers that only have a name (raw module text)."""
    return source if source.lstrip().startswith("import ") else (
        f"import {STATEMENTS_MODULE}\n\nnamespace Program\n\n{source}\n\nend Program\n")


def hyps_module_source(hyps: list[Unit]) -> str:
    body = "\n".join(f"/-- hypothesis `{h.id}` --/\n{h.statement.strip()}\n" for h in hyps)
    return ("import Program.Prog.Statements\n\nnamespace Program\n\n" + body + "\nend Program\n")


def cut_check_block(cut_id: str, parent: Unit, hyps: list[Unit]) -> str:
    """Check the reduction and that the hypotheses genuinely suffice for the goal."""
    red = f"Program.{red_name(cut_id)}"
    params = " ".join(f"(h{i+1} : Program.{h.statement_name})" for i, h in enumerate(hyps))
    args = " ".join(f"h{i+1}" for i in range(len(hyps)))
    return (
        f"#check {red}\n"
        f"#print axioms {red}\n"
        f"example {params} : Program.{parent.statement_name} := {red} {args}\n"
    )


def glue_source(unit: Unit, hyps: list[Unit], cut_id: str) -> str:
    imports = ["Program.Prog.Statements", cut_mod(cut_id)] + [node_mod(h.id) for h in hyps]
    args = " ".join(f"Program.{thm_name(h.id)}" for h in hyps)
    return (
        "\n".join("import " + i for i in imports)
        + "\n\nnamespace Program\n\n"
        + f"/-- `{unit.id}` assembled from verified children --/\n"
        + f"theorem {glue_name(unit.id)} : {unit.statement_name} := {red_name(cut_id)} {args}\n\n"
        + "end Program\n"
    )


# ---------------------------------------------------------------- verifier

class Verifier:
    def __init__(self, project: LeanProject, statements_rel: str = "Program.Prog.Statements"):
        self.project = project
        self.statements_rel = statements_rel

    @property
    def statements_path(self) -> Path:
        return self.project.root / self.statements_rel.replace(".", "/")

    def write_statements(self, title: str, units: Iterable[Unit]) -> Path:
        path = self.statements_path.with_suffix(".lean")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(statements_source(title, units), encoding="utf-8", newline="\n")
        return path

    # -- statements ------------------------------------------------------
    def check_statement(self, title: str, units: list[Unit], unit: Unit, timeout: int,
                        log_path: Path | None = None) -> CheckResult:
        """Re-elaborate the whole statements file with `unit`'s (candidate) statement in it."""
        self.project.scaffold()
        self.write_statements(title, units)
        check = self.project.root / "Program" / "Prog" / "Statements_Check.lean"
        check.write_text(f"import {self.statements_rel}\n", encoding="utf-8", newline="\n")
        return self.project.check_module("Program.Prog.Statements_Check",
                                         timeout=timeout, log_path=log_path)

    # -- proofs ----------------------------------------------------------
    def check_proof(self, unit: Unit, source: str, timeout: int,
                    log_path: Path | None = None) -> CheckResult:
        """Build exactly one module: the proof, wrapped with the statement it must inhabit."""
        name = f"{safe_id(unit.id)}_Proof"
        modules = {facility_rel(name): as_proof_body(unit, source)}
        return self.project.check(
            modules, proof_check_block(unit), timeout=timeout, log_path=log_path,
            expected_axioms=[proved_name(unit.id)],
        )

    # -- cuts ------------------------------------------------------------
    def check_cut(self, cut_id: str, cut_by: str, parent: Unit, hyps: list[Unit],
                  reduction_body: str, timeout: int, log_path: Path | None = None) -> CheckResult:
        name = f"{safe_id(cut_id)}_Cut"
        hyps_mod = f"Program.Prog.Facility.{name}_Hyps"
        modules = {
            facility_rel(f"{name}_Hyps"): hyps_module_source(hyps),
            facility_rel(name): cut_module_source(
                cut_id, cut_by, parent, hyps, _strip_imports(reduction_body), hyps_module=hyps_mod),
        }
        return self.project.check(
            modules, cut_check_block(cut_id, parent, hyps), timeout=timeout, log_path=log_path,
            expected_axioms=[red_name(cut_id)],
        )

    # -- glue ------------------------------------------------------------
    def check_glue(self, unit: Unit, hyps: list[Unit], cut_id: str, reduction_body: str,
                   proofs: dict[str, str], timeout: int, log_path: Path | None = None) -> CheckResult:
        """After acceptance the hypotheses are real statements, so only `Statements` is imported."""
        cname = f"{safe_id(unit.id)}_Glue"
        modules = {
            facility_rel(f"{safe_id(cut_id)}_Cut"): cut_module_source(
                cut_id, "glue", unit, hyps, _strip_imports(reduction_body)),
        }
        imports = [f"Program.Prog.Facility.{safe_id(cut_id)}_Cut"]
        for h in hyps:
            pname = f"{safe_id(h.id)}_Proof"
            modules[facility_rel(pname)] = facility_proof_source(pname, proofs[h.id])
            imports.append(facility_mod(pname))
        glue = ("import Program.Prog.Statements\n"
                + "\n".join("import " + i for i in imports)
                + "\n\nnamespace Program\n\n"
                + f"theorem {glue_name(unit.id)} : {unit.statement_name} := "
                + f"{red_name(cut_id)} " + " ".join(f"Program.{proved_name(h.id)}" for h in hyps)
                + "\n\nend Program\n")
        modules[facility_rel(cname)] = glue
        return self.project.check(
            modules, f"#print axioms Program.{glue_name(unit.id)}\n", timeout=timeout, log_path=log_path,
            expected_axioms=[glue_name(unit.id)],
        )


def _strip_imports(source: str) -> str:
    """The desk owns imports (`Statements` first); drop duplicates from agents."""
    keep: list[str] = []
    for line in strip_markdown_fence(source or "").splitlines():
        if line.strip().startswith("import "):
            continue
        keep.append(line)
    return "\n".join(keep).strip() + "\n"


def statement_ok(source: str, expected_name: str) -> tuple[str, str]:
    if not lean_ident_ok(expected_name):
        return "", f"bad Lean identifier {expected_name!r}"
    src, err = normalise_statement(source, expected_name)
    if err:
        return "", err
    return src, ""


def statement_hash(statement: str) -> str:
    return sha(re.sub(r"\s+", " ", (statement or "").strip()))
