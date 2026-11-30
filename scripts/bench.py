"""Controlled benchmark: single-agent baseline vs multi-agent decomposition.

Both modes get the *same* pre-formalized Lean statement and the *same* Lean checker.
The only difference is the workflow:

  baseline : one Builder agent, one context, up to 6 submissions, no cut tools
  system   : Coordinator + Cutter + Builders, cut-first, same total call budget

The metric is objective: `root verified` means the checker compiled the theorem
from the sorry-free statements environment with only standard axioms.

    python scripts/bench.py --mode both --problems q01,q05,q07,q09 --parallel 2
    python scripts/bench.py --mode both --out benchmarks/results.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lean4_gapdesk.config import SETTINGS  # noqa: E402
from lean4_gapdesk.models import Kind, Level, Program, Status, Unit  # noqa: E402
from lean4_gapdesk.orchestrator import Orchestrator, RunConfig  # noqa: E402
from lean4_gapdesk.runtime import Runtime  # noqa: E402
from lean4_gapdesk.store import Store  # noqa: E402

BENCH = ROOT / "benchmarks" / "bench10.jsonl"


def load_problems(ids: list[str] | None = None, path: Path | None = None) -> list[dict]:
    src = path or BENCH
    rows = [json.loads(l) for l in src.read_text(encoding="utf-8").splitlines() if l.strip()]
    if ids:
        want = set(ids)
        rows = [r for r in rows if r["id"] in want]
    return rows


def seed_program(slug: str, p: dict) -> Runtime:
    store = Store(SETTINGS.programs_dir)
    if store.exists(slug):
        import shutil
        shutil.rmtree(store.dir(slug))
    program = Program(id=slug, slug=slug, title=p["id"], goal=p["prose"],
                      domain="benchmark", difficulty="hard", phase="work",
                      informal_statement=p["prose"], source="benchmarks/bench10.jsonl")
    store.create(program)
    rt = Runtime(program)
    preamble = (p.get("preamble") or "").strip()
    stmt = (preamble + "\n\n" if preamble else "") + \
        f"def target_theorem : Prop :=\n  {p['lean']}\n"
    unit = Unit(id="root", program=slug, kind=Kind.prove, level=Level.solid,
                statement_name="target_theorem", statement=stmt, points=100,
                notes={"gate": "passed"}, context=p["prose"])
    rt.desk.add_unit(unit)
    rt.sync()
    res = rt.verifier.check_statement(program.title, [unit], unit,
                                      timeout=SETTINGS.lean_timeout_s,
                                      log_path=rt._log_path("bench-stmt"))
    if not res.ok:
        raise RuntimeError(f"statement does not compile: {res.feedback()[:500]}")
    return rt


def solve(rt: Runtime) -> dict:
    st = rt.desk.state()
    root = st.units.get(st.program.root_unit or "")
    return {
        "solved": bool(root and root.status == Status.checked),
        "status": root.status.value if root else "missing",
        "attempts": root.attempts if root else 0,
        "agent_calls": rt.lean_checks,  # placeholder overwritten by caller
        "lean_checks": rt.lean_checks,
        "lean_seconds": round(rt.lean_seconds, 1),
    }


def run_baseline(p: dict, timeout_s: int = 900) -> dict:
    started = time.time()
    rt = seed_program(f"bench-base-{p['id']}", p)
    orch = Orchestrator(rt, RunConfig(rounds=0, issue_budget=1, do_formalize=False,
                                      do_gate=False, agent_timeout_s=timeout_s))
    prompt = f"""Prove the single gap `root` of this program.

Statement (`Program/Prog/Statements.lean`):
```lean
{rt.desk.state().units['root'].statement}
```

You are the only agent: no decomposition, no cut tools, no coordinator.
Call `request_specific_gap("root")`, then work with `check_lean` / `auto_prove` and
`submit_proof`. The desk accepts at most {SETTINGS.attempt_budget} submissions for this
gap (env `DQ_MAX_ATTEMPTS`); after that it blocks. Submit only a complete proof: the
checker rejects `sorry`, nonstandard axioms, and anything that does not typecheck
against the statement.
"""
    try:
        asyncio.run(orch.run_agent("builder", prompt, label="baseline"))
        error = ""
    except Exception as exc:  # keep the benchmark going
        error = f"{type(exc).__name__}: {exc}"
    out = solve(rt)
    out.update(mode="baseline", id=p["id"], seconds=round(time.time() - started, 1),
               agent_calls=orch.agent_calls, error=error[:300])
    return out


def run_system(p: dict, rounds: int = 3, budget: int = 9, timeout_s: int = 900,
               strategy: str = "cut-first", builders: int = 3,
               deadline_s: int = 4 * 3600) -> dict:
    started = time.time()
    rt = seed_program(f"bench-sys-{p['id']}", p)
    orch = Orchestrator(rt, RunConfig(rounds=rounds, issue_budget=budget,
                                      builders_per_round=builders, cutters_per_round=1,
                                      do_formalize=False, do_gate=False,
                                      strategy=strategy, agent_timeout_s=timeout_s,
                                      deadline_s=deadline_s))
    try:
        report = asyncio.run(orch.run())
        error = ""
    except Exception as exc:
        report = {"root_verified": False}
        error = f"{type(exc).__name__}: {exc}"
    out = solve(rt)
    out.update(mode="system", id=p["id"], seconds=round(time.time() - started, 1),
               agent_calls=getattr(orch, "agent_calls", 0), error=error[:300],
               cuts=sum(1 for u in rt.desk.state().units.values() for c in u.cuts
                        if c.verdict != "rejected"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["baseline", "system", "both"], default="both")
    ap.add_argument("--problems", default="", help="comma separated ids, default all")
    ap.add_argument("--parallel", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--out", default="benchmarks/results.json")
    ap.add_argument("--bench", default=str(BENCH))
    ap.add_argument("--strategy", default="cut-first")
    ap.add_argument("--builders", type=int, default=3)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--budget", type=int, default=9)
    ap.add_argument("--deadline", type=int, default=4 * 3600)
    args = ap.parse_args()
    ids = [x.strip() for x in args.problems.split(",") if x.strip()]
    problems = load_problems(ids or None, Path(args.bench))
    tasks = []
    for p in problems:
        if args.mode in ("baseline", "both"):
            tasks.append(("baseline", p))
        if args.mode in ("system", "both"):
            tasks.append(("system", p))

    def one(task):
        mode, p = task
        try:
            if mode == "baseline":
                return run_baseline(p, args.timeout)
            return run_system(p, timeout_s=args.timeout, strategy=args.strategy,
                              builders=args.builders, rounds=args.rounds, budget=args.budget,
                              deadline_s=args.deadline)
        except Exception as exc:
            return {"mode": mode, "id": p["id"], "solved": False,
                    "error": f"{type(exc).__name__}: {exc}"[:300]}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        for res in pool.map(one, tasks):
            results.append(res)
            print(f"{res['mode']:8} {res['id']:5} solved={res.get('solved')} "
                  f"status={res.get('status')} attempts={res.get('attempts')} "
                  f"lean={res.get('lean_checks')} {res.get('seconds')}s "
                  f"{res.get('error', '')[:80]}", flush=True)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    for mode in ("baseline", "system"):
        rows = [r for r in results if r["mode"] == mode]
        if rows:
            print(f"\n{mode}: {sum(bool(r.get('solved')) for r in rows)}/{len(rows)} Lean-verified")
    print("results:", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
