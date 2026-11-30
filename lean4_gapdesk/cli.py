"""Command line: ingest a local problem, run the swarm, inspect the desk.

    python -m lean4_gapdesk.cli ingest --dataset datasets/warmups.jsonl --index 2 --slug demo
    python -m lean4_gapdesk.cli run    --program demo --rounds 3 --builders 2 --cutters 1
    python -m lean4_gapdesk.cli show   --program demo --events 20
    python -m lean4_gapdesk.cli desk   --program demo --who agent-7 --next
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path

from .config import SETTINGS
from .desk import Desk, DeskError
from .models import Kind, Level, Program, Status, Unit
from .orchestrator import Orchestrator, RunConfig
from .runtime import Runtime
from .store import Paths, Store, slugify


# ---------------------------------------------------------------- ingest

def _load_problem(path: Path, *, index: int | None, problem_id: str | None) -> dict:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    if problem_id:
        for i, row in enumerate(rows, 1):
            if str(row.get("problem_id")) == problem_id:
                row["_index"] = i
                return row
        raise SystemExit(f"problem_id {problem_id!r} not in {path}")
    idx = index if index is not None else 1
    if not 1 <= idx <= len(rows):
        raise SystemExit(f"index {idx} out of range 1..{len(rows)}")
    rows[idx - 1]["_index"] = idx
    return rows[idx - 1]


def _problem_fields(row: dict) -> dict:
    statement = (row.get("statement") or row.get("problem") or row.get("question")
                 or row.get("text") or "").strip()
    pid = str(row.get("problem_id") or row.get("id") or "").strip()
    answer = row.get("answer") or row.get("answer_type") or ""
    if isinstance(answer, (list, dict)):
        answer = json.dumps(answer, ensure_ascii=False)
    return {
        "problem_id": pid,
        "statement": statement,
        "answer": str(answer),
        "domain": str(row.get("domain") or row.get("category") or ""),
        "difficulty": str(row.get("difficulty_level") or row.get("difficulty_rating")
                          or row.get("difficulty") or ""),
        "source": " / ".join(str(row.get(k) or "").strip() for k in ("source", "country", "year", "contest")).strip(" /"),
    }


def cmd_ingest(args: argparse.Namespace) -> int:
    store = Store(SETTINGS.programs_dir)
    if args.statement:
        fields = {"problem_id": args.problem_id or "", "statement": args.statement,
                  "answer": "", "domain": args.domain or "", "difficulty": args.difficulty or "", "source": "operator"}
    else:
        path = Path(args.dataset)
        if not path.exists():
            raise SystemExit(f"dataset not found: {path}")
        row = _load_problem(path, index=args.index, problem_id=args.problem_id)
        fields = _problem_fields(row)
        fields["source"] = (fields["source"] + f" ({path.name}#{row.get('_index')})").strip()
    if not fields["statement"]:
        raise SystemExit("problem has no statement field")
    title = args.title or fields["problem_id"] or fields["statement"][:60]
    slug = args.slug or slugify(fields["problem_id"] or title, "program")
    if store.exists(slug):
        raise SystemExit(f"program {slug!r} already exists (delete {store.dir(slug)} or pick --slug)")
    program = Program(
        id=slug, slug=slug, title=title,
        goal=args.goal or fields["statement"][:2000],
        domain=fields["domain"], source=fields["source"],
        informal_statement=fields["statement"], informal_answer=fields["answer"],
        difficulty=fields["difficulty"], phase="ingest",
    )
    store.create(program)
    rt = Runtime(program)
    rt.desk.set_phase("ingest", f"from {fields['source']}")
    root = Unit(
        id="root", program=slug, kind=Kind.prove,
        level=_level(fields["difficulty"]), statement_name="target_theorem",
        statement="def target_theorem : Prop := True\n", points=100,
        context=fields["statement"], sketch="Formalize exactly; do not weaken.",
    )
    rt.desk.add_unit(root)
    rt.sync()
    print(f"ingested {slug}: {title}")
    print(f"  statement: {fields['statement'][:160]}...")
    print(f"  desk: {rt.desk.store.desk_path(slug)}")
    return 0


def _level(difficulty: str) -> Level:
    d = (difficulty or "").lower()
    return Level.warmup if d in ("easy", "warmup") else Level.hard if d == "hard" else (
        Level.open if d == "open" else Level.solid)


# ---------------------------------------------------------------- run

def cmd_run(args: argparse.Namespace) -> int:
    store = Store(SETTINGS.programs_dir)
    if not store.exists(args.program):
        raise SystemExit(f"no program {args.program!r}; run `ingest` first")
    state = store.load(args.program)
    rt = Runtime(state.program)
    cfg = RunConfig(
        rounds=args.rounds, issue_budget=args.budget,
        builders_per_round=args.builders, cutters_per_round=args.cutters,
        concurrency=args.concurrency, agent_timeout_s=args.agent_timeout,
        do_formalize=not args.skip_formalize, do_gate=not args.skip_gate,
        strategy=args.strategy,
    )
    orch = Orchestrator(rt, cfg)
    report = asyncio.run(orch.run())
    print(json.dumps(report, ensure_ascii=False, indent=1))
    _write_report(rt, report)
    return 0 if report["root_verified"] or report["phase"] != "failed" else 2


def _write_report(rt: Runtime, report: dict) -> None:
    out = rt.paths.root / "report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    if report.get("root_verified"):
        art = rt.paths.root / "artifact"
        art.mkdir(exist_ok=True)
        src = rt.paths.lean / "Program" / "Prog"
        if src.exists():
            dst = art / "Program" / "Prog"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        (art / "ROOT_PROOF.md").write_text(
            f"# {report['title']}\n\nRoot `{report['root']}` verified in Lean.\n\n"
            f"Statement:\n```lean\n{report['root_statement']}\n```\n\n"
            f"Lean checks: {report['lean_checks']} ({report['lean_seconds']}s)\n",
            encoding="utf-8")


# ---------------------------------------------------------------- show

def cmd_show(args: argparse.Namespace) -> int:
    store = Store(SETTINGS.programs_dir)
    if not store.exists(args.program):
        raise SystemExit(f"no program {args.program!r}")
    desk = Desk(store, args.program)
    st = desk.state()
    print(f"{st.program.title}  [{st.program.phase}]")
    print(f"goal: {st.program.goal[:300]}")
    print(f"stats: {json.dumps(st.stats())}")
    print()
    for depth, u in desk.tree():
        mark = {"checked": "OK ", "blocked": "XX ", "open": ".. ", "claimed": ">> ",
                "submitted": "?? ", "rejected": "!! "}.get(u.status.value, "   ")
        print(f"{'  ' * depth}{mark}{u.id}  {u.kind.value}/{u.level.value}  "
              f"attempts={u.attempts}  {u.statement_name}")
        for line in u.statement.strip().splitlines():
            print(f"{'  ' * depth}     | {line}")
        gate = u.notes.get("gate")
        if gate:
            print(f"{'  ' * depth}     gate={gate}")
        for c in u.cuts:
            print(f"{'  ' * depth}     cut {c.id}: verdict={c.verdict} children={c.child_ids}")
        if u.children:
            print(f"{'  ' * depth}     children: {u.children}")
    if args.events:
        print("\nevents:")
        for e in st.events[-args.events:]:
            print(f"  {e.at:.0f} {e.actor:>16} {e.action:<22} {e.unit or '':<28} {e.detail[:90]}")
    return 0


# ---------------------------------------------------------------- export

def cmd_export(args: argparse.Namespace) -> int:
    store = Store(SETTINGS.programs_dir)
    st = store.load(args.program)
    rt = Runtime(st.program)
    rt.sync()
    root = st.units.get(st.program.root_unit or "")
    lines = [
        f"# {st.program.title}", "", f"Source: {st.program.source}", "",
        "## Informal statement", "", st.program.informal_statement, "",
        "## Formal statement", "", "```lean", root.statement if root else "", "```", "",
        "## Proof tree", "",
    ]
    for depth, u in rt.desk.tree():
        lines.append(f"{'  ' * depth}- `{u.id}` [{u.kind.value}/{u.level.value}/{u.status.value}] {u.statement_name}")
    out = rt.paths.root / "EXPORT.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    print(f"lean project: {rt.paths.lean}")
    return 0


# ---------------------------------------------------------------- external desk protocol

def cmd_desk(args: argparse.Namespace) -> int:
    store = Store(SETTINGS.programs_dir)
    desk = Desk(store, args.program)
    if args.next:
        card = desk.claim_next(args.who, hard=args.hard,
                               lease_seconds=SETTINGS.max_lease_s, max_held=SETTINGS.max_held)
        print(json.dumps(card or {"no_task": True}, ensure_ascii=False, indent=1))
        return 0 if card else 0
    if args.gap:
        card = desk.claim(args.who, args.gap, lease_seconds=SETTINGS.max_lease_s,
                          max_held=SETTINGS.max_held)
        print(json.dumps(card, ensure_ascii=False, indent=1))
        return 0
    if args.release:
        desk.release(args.who, args.release, args.reason or "")
        print(json.dumps({"released": args.release}))
        return 0
    if args.hold:
        held = [u.id for u in desk.state().units.values()
                if u.lease_live() and u.lease_owner == args.who]
        print(json.dumps({"who": args.who, "held": held, "max": SETTINGS.max_held}, indent=1))
        return 0
    print("nothing to do: pass --next, --gap ID, --release ID or --hold")
    return 1


# ---------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lean4_gapdesk", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    ing = sub.add_parser("ingest", help="create a program from a local problem")
    ing.add_argument("--dataset", default="math-contests-2026/hard_problems.jsonl")
    ing.add_argument("--index", type=int, default=None)
    ing.add_argument("--problem-id", default=None)
    ing.add_argument("--statement", default=None, help="use this prose instead of a dataset")
    ing.add_argument("--title", default=None)
    ing.add_argument("--slug", default=None)
    ing.add_argument("--goal", default=None)
    ing.add_argument("--domain", default=None)
    ing.add_argument("--difficulty", default=None)
    ing.set_defaults(func=cmd_ingest)

    run = sub.add_parser("run", help="formalize, red-team, cut and prove")
    run.add_argument("--program", required=True)
    run.add_argument("--rounds", type=int, default=6)
    run.add_argument("--budget", type=int, default=18, help="max agent invocations")
    run.add_argument("--builders", type=int, default=2)
    run.add_argument("--cutters", type=int, default=1)
    run.add_argument("--concurrency", type=int, default=3)
    run.add_argument("--agent-timeout", type=int, default=2400)
    run.add_argument("--skip-formalize", action="store_true")
    run.add_argument("--skip-gate", action="store_true")
    run.add_argument("--strategy", choices=["auto", "cut-first", "prove-first"], default="auto")
    run.set_defaults(func=cmd_run)

    show = sub.add_parser("show", help="print the desk and proof tree")
    show.add_argument("--program", required=True)
    show.add_argument("--events", type=int, default=0)
    show.set_defaults(func=cmd_show)

    exp = sub.add_parser("export", help="write EXPORT.md and materialise the Lean project")
    exp.add_argument("--program", required=True)
    exp.set_defaults(func=cmd_export)

    dsk = sub.add_parser("desk", help="external-agent protocol: next / claim / release / hold")
    dsk.add_argument("--program", required=True)
    dsk.add_argument("--who", default="external-agent")
    dsk.add_argument("--next", action="store_true")
    dsk.add_argument("--hard", action="store_true")
    dsk.add_argument("--gap", default=None)
    dsk.add_argument("--release", default=None)
    dsk.add_argument("--reason", default="")
    dsk.add_argument("--hold", action="store_true")
    dsk.set_defaults(func=cmd_desk)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
