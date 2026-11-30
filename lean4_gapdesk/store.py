"""JSON persistence for one program's desk, with a cross-process file lock.

The desk file is human-readable on purpose: an operator can `git diff` it, and a
crashed run leaves inspectable state behind.  Mutations go through `Store.edit`,
which takes an exclusive lock (inter-process via msvcrt/flock, inter-task via an
asyncio lock) and writes atomically.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .models import DeskState, Program


class StoreBusy(RuntimeError):
    pass


def _lock_file(fh, exclusive: bool = True) -> None:
    try:
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK if exclusive else msvcrt.LK_RLCK, 1)
    except ImportError:  # posix
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)


def _unlock_file(fh) -> None:
    try:
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except ImportError:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+b")
    try:
        fh.seek(0)
        if fh.read(1) == b"":
            fh.write(b" ")
            fh.flush()
        _lock_file(fh)
        yield
    finally:
        try:
            _unlock_file(fh)
        finally:
            fh.close()


_LOCKS: dict[str, asyncio.Lock] = {}


def async_lock(key: str) -> asyncio.Lock:
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = asyncio.Lock()
    return lock


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)

    # ---------------------------------------------------------------- paths
    def dir(self, slug: str) -> Path:
        return self.root / slug

    def desk_path(self, slug: str) -> Path:
        return self.dir(slug) / "desk.json"

    def lock_path(self, slug: str) -> Path:
        return self.dir(slug) / ".desk.lock"

    def exists(self, slug: str) -> bool:
        return self.desk_path(slug).exists()

    def list_slugs(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(p.parent.name for p in self.root.glob("*/desk.json"))

    # ---------------------------------------------------------------- io
    def load(self, slug: str) -> DeskState:
        path = self.desk_path(slug)
        if not path.exists():
            raise FileNotFoundError(f"no desk for program {slug!r} at {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return DeskState.model_validate(raw)

    def save(self, state: DeskState) -> None:
        path = self.desk_path(state.program.slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        state.program.updated_at = time.time()
        state.program.stats = state.stats()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(state.model_dump_json(indent=1), encoding="utf-8")
        os.replace(tmp, path)

    @contextmanager
    def edit(self, slug: str) -> Iterator[DeskState]:
        with file_lock(self.lock_path(slug)):
            state = self.load(slug)
            yield state
            self.save(state)

    def create(self, program: Program) -> DeskState:
        with file_lock(self.lock_path(program.slug)):
            if self.desk_path(program.slug).exists():
                raise FileExistsError(f"program {program.slug!r} already exists")
            state = DeskState(program=program)
            state.add_event("operator", "program_created", detail=program.title)
            self.save(state)
            return state


# ---------------------------------------------------------------- helpers

def slugify(text: str, fallback: str = "program") -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:48].strip("-")
    return s or fallback


class Paths:
    """Where every artifact of one program lives."""

    def __init__(self, root: Path, slug: str):
        self.root = Path(root) / slug
        self.slug = slug

    @property
    def lean(self) -> Path:
        return self.root / "lean"

    @property
    def program_lean(self) -> Path:
        return self.lean / "Program" / "Prog"

    @property
    def statements(self) -> Path:
        return self.program_lean / "Statements.lean"

    @property
    def nodes(self) -> Path:
        return self.program_lean / "Nodes"

    @property
    def cuts(self) -> Path:
        return self.program_lean / "Cuts"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    def node_statement(self, unit_id: str) -> Path:
        return self.nodes / f"{unit_id}.lean"

    def cut_reduction(self, cut_id: str) -> Path:
        return self.cuts / f"{cut_id}.lean"

    def ensure(self) -> None:
        for p in (self.lean, self.program_lean, self.nodes, self.cuts, self.logs):
            p.mkdir(parents=True, exist_ok=True)
