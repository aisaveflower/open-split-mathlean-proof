"""Timing probe: how cheap can a per-file Lean check be on this machine?

 1. direct `lean` with LEAN_PATH (sources + package oleans)
 2. `lake env lean`
 3. persistent `lean --server` LSP with one didOpen per file

Run from the repo root:  python scripts/probe_lean_timing.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lean4_gapdesk.config import SETTINGS  # noqa: E402

WS = ROOT / "_probe_lean"


def scaffold() -> Path:
    WS.mkdir(exist_ok=True)
    (WS / "lean-toolchain").write_text("leanprover/lean4:v4.33.0-rc2\n", encoding="utf-8")
    pkg = Path.home() / "Documents" / "数学解题" / "lean" / ".lake" / "packages"
    from lean4_gapdesk.lean_check import LAKEFILE
    (WS / "lakefile.toml").write_text(LAKEFILE.replace("{{PACKAGES}}", str(pkg).replace("\\", "/")),
                                      encoding="utf-8", newline="\n")
    src = pkg.parent.parent / "lake-manifest.json"
    data = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {"version": "1.2.0", "packages": []}
    data["packagesDir"] = str(pkg).replace("\\", "/")
    (WS / "lake-manifest.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    (WS / "Program").mkdir(exist_ok=True)
    (WS / "Program" / "Program.lean").write_text("import Program.Prog.Statements\n", encoding="utf-8")
    (WS / "Program" / "Prog").mkdir(exist_ok=True)
    (WS / "Program" / "Prog" / "Statements.lean").write_text(
        "import Mathlib\n\nnamespace Program\n\ndef demo : Prop := (1 : Nat) + 1 = 2\n\nend Program\n",
        encoding="utf-8", newline="\n")
    return WS


def lib_paths(pkg: Path) -> list[str]:
    return [str(p / ".lake" / "build" / "lib" / "lean") for p in sorted(pkg.iterdir())
            if (p / ".lake" / "build" / "lib" / "lean").is_dir()]


def lake_build_first() -> None:
    t0 = time.time()
    proc = subprocess.run(["lake", "build", "Program"], cwd=WS, capture_output=True,
                          env={**os.environ, "LAKE_NO_UPDATE": "1"})
    print(f"first `lake build Program`: {time.time()-t0:.1f}s exit={proc.returncode} "
          f"err={proc.stderr[:300]!r}")


def lake_build() -> None:
    f = WS / "Program" / "Prog" / "N.lean"
    f.write_text("import Program.Prog.Statements\n\ntheorem n : (1:Nat) + 1 = 2 := by norm_num\n",
                 encoding="utf-8", newline="\n")
    for i in range(3):
        t0 = time.time()
        proc = subprocess.run(["lake", "build", "Program.Prog.N"], cwd=WS, capture_output=True,
                              env={**os.environ, "LAKE_NO_UPDATE": "1"})
        print(f"lake build N #{i}: {time.time()-t0:.1f}s exit={proc.returncode} {proc.stdout[-200:]!r}")


if __name__ == "__main__":
    import shutil
    shutil.rmtree(WS, ignore_errors=True)
    scaffold()
    lake_build_first()
    lake_build()
