"""Resume the Kalai run: h1/h2 are checked; h3 is still open and needs cutting."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lean4_gapdesk.config import SETTINGS
from lean4_gapdesk.orchestrator import Orchestrator, RunConfig
from lean4_gapdesk.runtime import Runtime
from lean4_gapdesk.store import Store

slug = "bench-sys-kalai-tight-trees"
store = Store(SETTINGS.programs_dir)
state = store.load(slug)
print("before:", {k: u.status.value for k, u in state.units.items()})

rt = Runtime(state.program)
orch = Orchestrator(rt, RunConfig(
    rounds=8,
    issue_budget=30,
    builders_per_round=4,
    cutters_per_round=1,
    concurrency=4,
    do_formalize=False,
    do_gate=False,
    strategy="policy",
    agent_timeout_s=1800,
    deadline_s=3000,
))
report = asyncio.run(orch.run())
print(json.dumps(report, ensure_ascii=False, indent=1, default=str)[:3000])
st = rt.desk.state()
print("after:", {k: u.status.value for k, u in st.units.items()})
