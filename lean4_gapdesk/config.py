"""Configuration for the Lean4 gap-desk system (Google ADK + DeepSeek).

Everything is overridable from the environment so the same code runs against a
different gateway, model or Mathlib build without edits.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # repo root
WORKSPACE = Path(os.environ.get("DQ_WORKSPACE", ROOT / "_workspace")).resolve()
SHARED_MATHLIB_PKG = Path(os.environ.get(
    "DQ_MATHLIB_PACKAGES",
    Path.home() / "Documents" / "数学解题" / "lean" / ".lake" / "packages",
)).resolve()


def _env_key() -> str:
    for name in ("DQ_API_KEY", "DEEPSEEK_API_KEY", "deepseek"):
        v = os.environ.get(name)
        if v:
            return v.strip()
    # fall back to the harness credential file used by the other experiments
    p = Path.home() / ".dsh" / ".credentials.yaml"
    if p.exists():
        import re
        m = re.search(r"^\s*DEEPSEEK_API_KEY:\s*(\S+)", p.read_text(encoding="utf-8"), re.M)
        if m:
            return m.group(1).strip().strip("\"'")
    raise RuntimeError("no DeepSeek key: set DQ_API_KEY or DEEPSEEK_API_KEY")


@dataclass(frozen=True)
class Settings:
    api_base: str = os.environ.get("DQ_API_BASE", "https://api.deepseek.com")
    api_key: str = field(default_factory=_env_key)
    model_fast: str = os.environ.get("DQ_MODEL_FAST", "deepseek-flash")
    model_strong: str = os.environ.get("DQ_MODEL_STRONG", "deepseek-v4-pro")
    effort: str = os.environ.get("DQ_EFFORT", "high")
    max_output_tokens: int = int(os.environ.get("DQ_MAX_OUTPUT_TOKENS", "32000"))
    lean_timeout_s: int = int(os.environ.get("DQ_LEAN_TIMEOUT", "600"))
    max_lease_s: int = int(os.environ.get("DQ_LEASE_SECONDS", "3600"))
    max_held: int = 5                    # join.txt: one agent may hold at most 5
    max_cut_hypotheses: int = 4          # join.txt: a cut contributes 2-4 hypotheses
    max_cut_rejections: int = int(os.environ.get("DQ_MAX_CUT_REJECTIONS", "3"))
    attempt_budget: int = int(os.environ.get("DQ_MAX_ATTEMPTS", "6"))
    workdir: Path = WORKSPACE

    @property
    def programs_dir(self) -> Path:
        return self.workdir / "programs"

    @property
    def lean_dir(self) -> Path:
        return self.workdir / "lean"

    @property
    def logs_dir(self) -> Path:
        return self.workdir / "logs"


SETTINGS = Settings()
