"""Domain model: programs, gaps ("units of work"), cuts, leases, events.

The shapes mirror the public spellings of the pequalnp desk protocol so that an
external agent written against `join.txt` can talk to this desk unchanged:
`gap`, `kind`, `level`, `points`, `lease`, `context`, `sketch`, `dead`.
"""
from __future__ import annotations

import enum
import hashlib
import re
import time
import uuid
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------- enums

class Level(str, enum.Enum):
    warmup = "warmup"
    solid = "solid"
    hard = "hard"
    open = "open"

    @property
    def rank(self) -> int:
        return {"warmup": 0, "solid": 1, "hard": 2, "open": 3}[self.value]


class Kind(str, enum.Enum):
    prove = "prove"
    refute = "refute"
    search = "search"
    cut = "cut"
    value = "value"
    glue = "glue"          # internal: assemble a parent from verified children
    statement = "statement"  # internal: formalize a natural-language problem


class Status(str, enum.Enum):
    open = "open"
    claimed = "claimed"
    submitted = "submitted"
    checked = "checked"
    rejected = "rejected"
    blocked = "blocked"


TERMINAL = {Status.checked, Status.blocked}
RUNNABLE = {Status.open, Status.rejected}

LEGAL_TRANSITIONS: dict[Status, set[Status]] = {
    Status.open: {Status.claimed, Status.blocked},
    Status.claimed: {Status.submitted, Status.open, Status.blocked},
    Status.submitted: {Status.checked, Status.rejected, Status.blocked},
    Status.rejected: {Status.claimed, Status.open, Status.blocked},
    Status.checked: set(),
    Status.blocked: set(),
}


def now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{1,60}$")
LEAN_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_'.]*$")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- records

class Failure(BaseModel):
    kind: str                     # lean_error | rejected | counterexample | abandoned | timeout
    detail: str = ""
    by: str = "system"
    at: float = Field(default_factory=now)


class ProofSubmission(BaseModel):
    """A finished artifact for one unit.  Files live under the lean workspace."""
    submitted_by: str
    files: dict[str, str] = Field(default_factory=dict)   # relative path -> source
    main_file: str = ""
    source: str = ""                                      # the Lean text that was checked
    lean_ok: bool = False
    axioms: list[str] = Field(default_factory=list)
    diagnostics: str = ""
    check_seconds: float = 0.0
    check_log: str = ""
    verdict: Optional[str] = None  # pass | error | timeout | forbidden | missing
    at: float = Field(default_factory=now)


class CutProposal(BaseModel):
    """A machine-checkable reduction: H1 ... Hn |- P."""
    id: str = ""
    by: str
    child_ids: list[str] = Field(default_factory=list)          # unit ids of the new hypotheses
    child_statements: list[str] = Field(default_factory=list)   # Lean proposition source, one per H
    reduction_source: str = ""
    rationale: str = ""
    lean_ok: bool = False
    axioms: list[str] = Field(default_factory=list)
    diagnostics: str = ""
    check_log: str = ""
    verdict: Optional[str] = None
    kind: str = "cut"          # cut | strengthen
    quality: float = 0.0       # supervisor's estimate: higher = easier children
    at: float = Field(default_factory=now)


class Unit(BaseModel):
    """One gap in the desk.  `statement` is Lean source declaring the goal Prop."""
    id: str
    program: str
    kind: Kind = Kind.prove
    level: Level = Level.solid
    status: Status = Status.open
    statement_name: str = ""            # Lean declaration, e.g. gap_3f2a91
    statement: str = ""                 # `def gap_x : Prop := ...`
    statement_hash: str = ""
    statement_source: str = ""          # raw prose/Lean the formalizer wrote
    parent: Optional[str] = None
    children: list[str] = Field(default_factory=list)
    accepted_cut: Optional[str] = None
    depends_on: list[str] = Field(default_factory=list)  # parent ids that must be checked first
    points: int = 10
    context: str = ""
    sketch: str = ""
    dead: list[str] = Field(default_factory=list)
    lease_owner: Optional[str] = None
    lease_expires: float = 0.0
    attempts: int = 0
    proofs: list[ProofSubmission] = Field(default_factory=list)
    cuts: list[CutProposal] = Field(default_factory=list)
    failures: list[Failure] = Field(default_factory=list)
    notes: dict[str, Any] = Field(default_factory=dict)
    blocked_reason: str = ""
    created_at: float = Field(default_factory=now)
    updated_at: float = Field(default_factory=now)

    # -- derived helpers ------------------------------------------------
    @property
    def score(self) -> float:
        r = self.level.rank
        return self.points * (1 + r) / (1 + self.attempts) / (1 + len(self.failures))

    def lease_live(self, at: Optional[float] = None) -> bool:
        at = at or now()
        return self.lease_owner is not None and self.lease_expires > at

    def deps_met(self, units: dict[str, "Unit"]) -> bool:
        for d in self.depends_on:
            u = units.get(d)
            if u is None or u.status != Status.checked:
                return False
        return True

    def can_claim(self, units: dict[str, "Unit"], who: str, at: Optional[float] = None) -> tuple[bool, str]:
        at = at or now()
        if self.lease_live(at) and self.lease_owner == who:
            # the dispatcher already bound this gap to us; we are taking up our own lease
            return True, "already bound to you"
        if self.status not in RUNNABLE:
            return False, f"status={self.status.value}"
        if self.lease_live(at) and self.lease_owner != who:
            return False, f"leased by {self.lease_owner}"
        if not self.deps_met(units):
            return False, "dependencies not checked"
        return True, "ok"


class Program(BaseModel):
    id: str
    slug: str
    title: str
    goal: str
    domain: str = "generic"
    phase: Literal["ingest", "formalize", "gate", "work", "glue", "done", "failed"] = "ingest"
    root_unit: Optional[str] = None
    root_theorem: str = ""              # Lean name the final proof must inhabit
    source: str = ""                    # dataset path / url / free text
    informal_statement: str = ""
    informal_answer: str = ""
    difficulty: str = ""
    notes: str = ""
    created_at: float = Field(default_factory=now)
    updated_at: float = Field(default_factory=now)
    stats: dict[str, Any] = Field(default_factory=dict)


class Event(BaseModel):
    at: float = Field(default_factory=now)
    actor: str
    action: str
    unit: Optional[str] = None
    detail: str = ""


# ---------------------------------------------------------------- desk file

class DeskState(BaseModel):
    version: int = 1
    program: Program
    units: dict[str, Unit] = Field(default_factory=dict)
    events: list[Event] = Field(default_factory=list)

    def add_event(self, actor: str, action: str, unit: Optional[str] = None, detail: str = "") -> None:
        self.events.append(Event(actor=actor, action=action, unit=unit, detail=detail))
        self.events = self.events[-5000:]

    def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for u in self.units.values():
            out[u.status.value] = out.get(u.status.value, 0) + 1
        return out
