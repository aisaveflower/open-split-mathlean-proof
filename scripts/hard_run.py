"""Run one hard problem from the local dataset through the pipeline, with a budget.

    python scripts/hard_run.py --index 1 --slug china-tst-2026-3 --rounds 3 --budget 12

Unlike the warm-up demo, success here usually means: the statement was formalized
and red-teamed, and a *verified* cut exists (or the run honestly reports where it
stalled).  Nothing in the output is claimed to be proved unless `root_verified`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lean4_gapdesk.cli import _load_problem, _problem_fields, _level  # noqa: E402
from lean4_gapdesk.config import SETTINGS  # noqa: E402
from lean4_gapdesk.models import Kind, Program, Unit  # noqa: E402
from lean4_gapdesk.orchestrator import Orchestrator, RunConfig  # noqa: E402
from lean4_gapdesk.runtime import Runtime  # noqa: E402
from lean4_gapdesk.store import Store, slugify  # noqa: E402

DATASET = ROOT / "math-contests-2026" / "hard_problems.jsonl"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", type=int, default=1)
    ap.add_argument("--problem-id", default=None)
    ap.add_argument("--slug", default=None)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--budget", type=int, default=12)
    ap.add_argument("--builders", type=int, default=1)
    ap.add_argument("--cutters", type=int, default=1)
    args = ap.parse_args()

    store = Store(SETTINGS.programs_dir)
    row = _load_problem(DATASET, index=args.index, problem_id=args.problem_id)
    fields = _problem_fields(row)
    slug = args.slug or slugify(fields["problem_id"] or "hard-problem")
    if store.exists(slug):
        print(f"program {slug!r} exists; reusing its desk")
    else:
        program = Program(id=slug, slug=slug, title=fields["problem_id"] or slug,
                          goal=fields["statement"][:2000], domain=fields["domain"],
                          source=f"{DATASET.name}#{row.get('_index')}",
                          informal_statement=fields["statement"], informal_answer=fields["answer"],
                          difficulty=fields["difficulty"], phase="ingest")
        store.create(program)
    state = store.load(slug)
    rt = Runtime(state.program)
    if state.program.root_unit not in state.units:
        rt.desk.add_unit(Unit(id="root", program=slug, kind=Kind.prove,
                              level=_level(fields["difficulty"]), statement_name="target_theorem",
                              statement="def target_theorem : Prop := True\n", points=100,
                              context=fields["statement"]))
    rt.sync()
    orch = Orchestrator(rt, RunConfig(rounds=args.rounds, issue_budget=args.budget,
                                      builders_per_round=args.builders,
                                      cutters_per_round=args.cutters, agent_timeout_s=1800,
                                      strategy="cut-first"))
    report = asyncio.run(orch.run())
    print(json.dumps(report, ensure_ascii=False, indent=1))
    out = rt.paths.root / "report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nreport: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
