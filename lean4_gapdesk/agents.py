"""ADK agent construction (roles -> LlmAgent) and a small async job queue."""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable, Iterable

from google.adk.agents import LlmAgent

from .config import SETTINGS
from .deepseek_model import make_model
from .runtime import Runtime
from .tools import (
    BUILDER_INSTRUCTION, COORDINATOR_INSTRUCTION, CUTTER_INSTRUCTION,
    FORMALIZER_INSTRUCTION, REDTEAM_INSTRUCTION, STRENGTHEN_INSTRUCTION, tools_for,
)

ROLES = ("formalizer", "redteam", "cutter", "strengthener", "builder", "coordinator")


def build_agent(runtime: Runtime, role: str, *, name: str | None = None,
                model: str | None = None) -> LlmAgent:
    s = SETTINGS
    trace = str(runtime.paths.logs / "llm-trace.jsonl")
    if role == "formalizer":
        mdl, effort, temp = s.model_strong, "high", 0.2
        instruction, tool_kwargs = FORMALIZER_INSTRUCTION, {
            "allow_statement": True,
            "only": {"check_lean", "propose_statement"}}
    elif role == "redteam":
        mdl, effort, temp = s.model_strong, "high", 0.4
        instruction, tool_kwargs = REDTEAM_INSTRUCTION, {
            "allow_review": True,
            "only": {"check_lean", "try_counterexample", "record_review"}}
    elif role == "cutter":
        mdl, effort, temp = s.model_strong, "high", 0.3
        instruction, tool_kwargs = CUTTER_INSTRUCTION, {
            "allow_cut": True,
            "only": {"read_program_brief", "list_gaps", "check_lean", "request_gap",
                     "request_specific_gap", "release_gap", "submit_cut", "try_tactics"}}
    elif role == "strengthener":
        mdl, effort, temp = s.model_strong, "high", 0.3
        instruction, tool_kwargs = STRENGTHEN_INSTRUCTION, {
            "allow_strengthen": True,
            "only": {"read_program_brief", "list_gaps", "check_lean",
                     "request_specific_gap", "release_gap", "submit_strengthen",
                     "try_tactics"}}
    elif role == "builder":
        mdl, effort, temp = s.model_fast, "high", 0.25
        instruction, tool_kwargs = BUILDER_INSTRUCTION, {
            "allow_proof": True,
            "only": {"read_program_brief", "list_gaps", "check_lean", "request_gap",
                     "request_specific_gap", "release_gap", "submit_proof", "auto_prove",
                     "try_tactics"}}
    elif role == "coordinator":
        mdl, effort, temp = s.model_fast, "low", 0.2
        instruction, tool_kwargs = COORDINATOR_INSTRUCTION, {}
    else:
        raise ValueError(f"unknown role {role!r}")
    mdl = model or mdl
    tool_list = tools_for(runtime, name or role, **tool_kwargs)
    return LlmAgent(
        name=name or role,
        model=make_model(mdl, api_base=s.api_base, api_key=s.api_key, effort=effort,
                         max_tokens=s.max_output_tokens, temperature=temp, trace_path=trace),
        instruction=instruction,
        tools=tool_list,
        description=f"{role} in the Lean4 gap desk",
    )


class JobQueue:
    """Run coroutines with a concurrency cap, collecting failures instead of raising."""

    def __init__(self, concurrency: int = 3):
        self.sem = asyncio.Semaphore(concurrency)
        self.results: dict[str, object] = {}
        self.errors: dict[str, str] = {}

    async def run(self, key: str, fn: Callable[[], Awaitable[object]]) -> object | None:
        async with self.sem:
            try:
                out = await fn()
                self.results[key] = out
                return out
            except Exception as exc:  # keep the swarm alive
                self.errors[key] = f"{type(exc).__name__}: {exc}"
                return None

    async def gather(self, jobs: Iterable[tuple[str, Callable[[], Awaitable[object]]]]) -> None:
        await asyncio.gather(*(self.run(k, f) for k, f in jobs))
