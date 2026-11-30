"""Finish the system's L-gct-137 decomposition: prove the stuck IVT child and glue."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lean4_gapdesk.config import SETTINGS
from lean4_gapdesk.orchestrator import Orchestrator, RunConfig
from lean4_gapdesk.runtime import Runtime
from lean4_gapdesk.store import Store

slug = "bench-sys-L-gct-137"
store = Store(SETTINGS.programs_dir)
state = store.load(slug)
u = state.units["root_h4"]
if u.status.value == "blocked":
    rt0 = Runtime(state.program)
    rt0.desk.reopen("root_h4")

rt = Runtime(store.load(slug).program)
orch = Orchestrator(rt, RunConfig(rounds=0, issue_budget=1, do_formalize=False,
                                  do_gate=False, agent_timeout_s=900))
stmt = rt.desk.state().units["root_h4"].statement
prompt = f"""Prove gap `root_h4` in Lean 4.

Statement:
```lean
{stmt}
```

Hint: the hypothesis is a disjunction of two sign changes. `rcases h with
⟨ha, hb⟩ | ⟨ha, hb⟩`; in the first case `intermediate_value_Ioo (le_of_lt hab)
hcont ⟨ha, hb⟩`, in the second `intermediate_value_Ioo' (le_of_lt hab) hcont
⟨hb, ha⟩`, where `hcont : ContinuousOn (fun x => 200*x^14 - ...) (Icc a b)` by
`fun_prop` (or `continuity`).  The result is exactly `∃ x ∈ Ioo a b, f x = 0`.

Call `request_specific_gap("root_h4")`, then `submit_proof`. Lean's verdict is final.
"""
print(asyncio.run(orch.run_agent("builder", prompt, label="finish-h4")))
print(asyncio.run(orch.glue_all()))
st = rt.desk.state()
root = st.units[st.program.root_unit]
print("root:", root.status.value)
for k, u in st.units.items():
    print(k, u.status.value, u.attempts)
