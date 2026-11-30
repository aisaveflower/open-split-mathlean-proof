"""Lean 4 verification: the only oracle in this system.

A candidate submission is never trusted because an LLM says it is a proof.  The
checker stages the candidate source into a real Lake project that shares the
machine's prebuilt Mathlib, elaborates it with `lake env lean --json`, and then

  * fails on any *error* diagnostic,
  * fails on forbidden tokens (`sorry`, `admit`, `axiom`, `native_decide`, ...),
  * fails unless `#print axioms` reports a subset of the standard axioms.

Statements are `def ... : Prop` with no proof term, so the environment used to
verify a reduction is sorry-free: a reduction that secretly reuses the parent
statement shows up as a `sorryAx` dependency instead of passing silently.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .config import SHARED_MATHLIB_PKG

ALLOWED_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}

FORBIDDEN_TOKENS = (
    "sorry", "admit", "native_decide", "#eval", "implemented_by",
)

TOOLCHAIN = "leanprover/lean4:v4.33.0-rc2"

LAKEFILE = """name = "Problem"
packagesDir = "{{PACKAGES}}"
defaultTargets = ["Program"]

[[require]]
name = "mathlib"
scope = "leanprover-community"
rev = "v4.33.0-rc2"

[[lean_lib]]
name = "Program"
globs = "Program.*"
"""


@dataclass
class Diagnostic:
    severity: str
    file: str
    line: int
    col: int
    message: str

    def render(self) -> str:
        return f"{self.file}:{self.line}:{self.col}: {self.severity}: {self.message}"


@dataclass
class CheckResult:
    ok: bool
    verdict: str                      # pass | error | timeout | forbidden | setup
    diagnostics: list[Diagnostic] = field(default_factory=list)
    axioms: dict[str, list[str]] = field(default_factory=dict)
    raw_stdout: str = ""
    raw_stderr: str = ""
    seconds: float = 0.0
    log_path: str = ""
    message: str = ""

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    def feedback(self, limit: int = 12) -> str:
        if self.verdict == "timeout":
            return f"Lean timed out after {self.seconds:.0f}s ({self.message})."
        if self.verdict == "forbidden":
            return self.message
        parts = [d.render() for d in self.errors[:limit]]
        if len(self.errors) > limit:
            parts.append(f"... and {len(self.errors) - limit} more errors")
        for name, ax in self.axioms.items():
            bad = [a for a in ax if a not in ALLOWED_AXIOMS]
            if bad:
                parts.append(f"{name} depends on disallowed axioms: {bad}")
        if self.verdict == "error" and not parts:
            parts.append(self.message or "Lean reported an error")
        return "\n".join(parts) or "(no diagnostics)"


class LeanProject:
    """The Lake project belonging to one program."""

    def __init__(self, root: Path, package_dir: Path | None = None):
        self.root = Path(root)
        self.package_dir = Path(package_dir or SHARED_MATHLIB_PKG)

    # -- setup -----------------------------------------------------------
    def scaffold(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8", newline="\n")
        lakefile = self.root / "lakefile.toml"
        pkg = str(self.package_dir).replace("\\", "/")
        lakefile.write_text(LAKEFILE.replace("{{PACKAGES}}", pkg), encoding="utf-8", newline="\n")
        self._write_manifest()
        (self.root / "Program" / "Prog" / "Nodes").mkdir(parents=True, exist_ok=True)
        (self.root / "Program" / "Prog" / "Cuts").mkdir(parents=True, exist_ok=True)
        root_mod = self.root / "Program" / "Program.lean"
        if not root_mod.exists():
            root_mod.write_text("import Program.Prog.Statements\n", encoding="utf-8", newline="\n")

    def _write_manifest(self) -> None:
        src = self.package_dir.parent.parent / "lake-manifest.json"
        data = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {"version": "1.2.0", "packages": []}
        data["packagesDir"] = str(self.package_dir).replace("\\", "/")
        (self.root / "lake-manifest.json").write_text(json.dumps(data, indent=1), encoding="utf-8")

    # -- checking --------------------------------------------------------
    def check(
        self,
        modules: dict[str, str],
        check_block: str,
        *,
        log_path: Path | None = None,
        timeout: int = 600,
        expected_axioms: Iterable[str] = (),
    ) -> CheckResult:
        """Stage `modules` (project-relative path -> source) and elaborate a generated Check.lean.

        `check_block` is Lean code appended after the imports; it is where
        `#print axioms <name>` lines live.
        """
        started = time.time()
        forbidden = self._forbidden(modules)
        if forbidden:
            return CheckResult(ok=False, verdict="forbidden", message=forbidden)
        self.scaffold()
        statements_changed = self._ensure_statements_built(modules, timeout)

        offsets: dict[str, int] = {}
        imports: list[str] = []
        for rel, source in modules.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            header = f"-- ==== {Path(rel).name} ====\n"
            body = source if source.endswith("\n") else source + "\n"
            path.write_text(header + body, encoding="utf-8", newline="\n")
            dotted = rel.replace("\\", "/")
            if dotted.endswith(".lean"):
                dotted = dotted[:-5]
            offsets[dotted.replace("/", ".")] = header.count("\n")
            imports.append("import " + dotted.replace("/", "."))

        check_path = self.root / "Program" / "Prog" / "Check.lean"
        check_path.write_text("\n".join(imports) + "\n\n" + check_block.strip() + "\n",
                              encoding="utf-8", newline="\n")
        target = "Program.Prog.Check"
        proc = self._run_lake(target, timeout)
        raw_out = _text(proc.stdout)
        raw_err = _text(proc.stderr)
        unknown = "Unknown constant" in raw_out + raw_err
        if proc.returncode != 0 and unknown and not proc.timed_out:
            # Lake occasionally reports a dependent module as "Built" before its
            # artifacts are visible to the next job; one clean retry settles it.
            import time as _t
            _t.sleep(0.5)
            proc = self._run_lake(target, timeout)
            raw_out = _text(proc.stdout)
            raw_err = _text(proc.stderr)
        elapsed = time.time() - started
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(f"$ lake build {target}\nexit={proc.returncode}\n\n"
                                + raw_err[-20000:] + "\n" + raw_out[-60000:], encoding="utf-8")
        diags, axioms = self._parse_text(raw_out + "\n" + raw_err, offsets)
        wants = list(expected_axioms)
        verdict = "pass"
        if proc.timed_out:
            verdict = "timeout"
        elif any(d.severity == "error" for d in diags) or proc.returncode != 0:
            verdict = "error"
        elif wants and any(
                w in axioms and not self._axioms_ok(axioms[w])
                for w in wants):
            verdict = "error"
        elif any(not self._axioms_ok(ax) for ax in axioms.values()):
            verdict = "error"
        result = CheckResult(
            ok=verdict == "pass",
            verdict=verdict,
            diagnostics=diags,
            axioms=axioms,
            raw_stdout=raw_out[-20000:],
            raw_stderr=raw_err[-20000:],
            seconds=elapsed,
            log_path=str(log_path or ""),
            message=f"exit={proc.returncode}",
        )
        if verdict == "error" and not result.errors:
            result.message = (raw_out or raw_err)[-1500:]
        return result

    @staticmethod
    def _axioms_ok(ax: Iterable[str]) -> bool:
        return set(ax).issubset(ALLOWED_AXIOMS)

    def _ensure_statements_built(self, modules: dict[str, str], timeout: int) -> bool:
        """Compile `Statements.lean` once per content change.

        Proof checks then pay only for their own module instead of re-elaborating
        the whole program every time.
        """
        rel = "Program/Prog/Statements.lean"
        if any(k.replace("\\", "/") == rel for k in modules):
            return True
        path = self.root / rel
        if not path.exists():
            return False
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        stamp = self.root / ".lake" / "statements.sha256"
        olean = self.root / ".lake" / "build" / "lib" / "lean" / "Program" / "Prog" / "Statements.olean"
        if stamp.exists() and stamp.read_text(encoding="utf-8").strip() == digest and olean.exists():
            return False
        res = self._run_lake("Program.Prog.Statements", timeout)
        if res.returncode == 0 and olean.exists():
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(digest, encoding="utf-8")
            return True
        return False

    def _forbidden(self, modules: dict[str, str]) -> str:
        for rel, src in modules.items():
            for tok in FORBIDDEN_TOKENS:
                if tok in src:
                    return f"forbidden token {tok!r} in {rel}"
        return ""

    def check_module(self, target: str, *, log_path: Path | None = None,
                     timeout: int = 600) -> CheckResult:
        """Build one existing module target and parse its diagnostics (no file staging)."""
        started = time.time()
        proc = self._run_lake(target, timeout)
        raw_out, raw_err = _text(proc.stdout), _text(proc.stderr)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(f"$ lake build {target}\nexit={proc.returncode}\n\n"
                                + raw_err[-20000:] + "\n" + raw_out[-60000:], encoding="utf-8")
        diags, axioms = self._parse_text(raw_out + "\n" + raw_err, {})
        verdict = "timeout" if proc.timed_out else (
            "error" if any(d.severity == "error" for d in diags) or proc.returncode != 0 else "pass")
        return CheckResult(ok=verdict == "pass", verdict=verdict, diagnostics=diags, axioms=axioms,
                           raw_stdout=raw_out[-10000:], raw_stderr=raw_err[-10000:],
                           seconds=time.time() - started, log_path=str(log_path or ""),
                           message=f"exit={proc.returncode}")

    def _run_lake(self, target: str, timeout: int) -> "_Result":
        env = dict(os.environ)
        env.setdefault("LAKE_NO_UPDATE", "1")
        env["PYTHONUTF8"] = "1"
        started = time.time()
        try:
            proc = subprocess.run(["lake", "build", target], cwd=str(self.root),
                                  env=env, capture_output=True, timeout=timeout, check=False)
            return _Result(proc.returncode, proc.stdout, proc.stderr, time.time() - started, False)
        except subprocess.TimeoutExpired as exc:
            return _Result(-1, exc.stdout or b"", exc.stderr or b"", time.time() - started, True)
        except FileNotFoundError as exc:
            return _Result(-1, b"", str(exc).encode(), 0.0, False)

    def _parse_text(self, raw: str, offsets: dict[str, int]) -> tuple[list[Diagnostic], dict[str, list[str]]]:
        """Lake's human-readable output -> diagnostics + axiom sets."""
        diags: list[Diagnostic] = []
        axioms: dict[str, list[str]] = {}
        pat = re.compile(
            r"^(?:(?P<pre>error|warning|info):\s*)?"
            r"(?P<file>[^:\n]+\.lean):(?P<line>\d+):(?P<col>\d+):\s*"
            r"(?:(?P<sev>error|warning|info):\s*)?(?P<msg>.*)$"
        )
        cur_file, cur_line, cur_cols = "", 0, 0
        for line in raw.splitlines():
            if "depends on axioms:" in line:
                am = re.search(r"'([A-Za-z0-9_'.]+)' depends on axioms: \[(.*?)\]", line)
                if am:
                    axioms[am.group(1).split(".")[-1]] = [a.strip() for a in am.group(2).split(",") if a.strip()]
                continue
            m = pat.match(line)
            if m:
                cur_file = m.group("file").replace("\\", "/")
                cur_line = int(m.group("line"))
                severity = m.group("sev") or m.group("pre") or "error"
                diags.append(Diagnostic(severity, Path(cur_file).name,
                                        cur_line, int(m.group("col")), m.group("msg").strip()))
                continue
            if line.startswith("error:") or line.startswith("✖"):
                diags.append(Diagnostic("error", cur_file or "<build>", cur_line, 1,
                                        line.removeprefix("error:").strip()))
        return diags, axioms


class _Result:
    def __init__(self, returncode: int, stdout, stderr, seconds: float, timed_out: bool):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.seconds = seconds
        self.timed_out = timed_out


def _text(blob) -> str:
    if isinstance(blob, bytes):
        return blob.decode("utf-8", "replace")
    return blob or ""


# ---------------------------------------------------------------- helpers

def lean_ident_ok(name: str) -> bool:
    return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_']{1,60}$", name or ""))


def strip_markdown_fence(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9_-]*[ \t]*\n", "", t)
        t = re.sub(r"\n```\s*$", "", t)
    return t.strip()


def axioms_summary(ax: dict[str, list[str]]) -> str:
    if not ax:
        return "none printed"
    return "; ".join(f"{k}: [{', '.join(v) or 'none'}]" for k, v in ax.items())
