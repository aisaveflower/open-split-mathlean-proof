"""Repair stored proof sources (old `as_proof_module` bug) and run glue."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lean4_gapdesk.artifacts import as_proof_body
from lean4_gapdesk.config import SETTINGS
from lean4_gapdesk.orchestrator import Orchestrator, RunConfig
from lean4_gapdesk.runtime import Runtime
from lean4_gapdesk.store import Store

slug = sys.argv[1]
store = Store(SETTINGS.programs_dir)
state = store.load(slug)
fixed = 0
with store.edit(slug) as st:
    for uid, u in st.units.items():
        for p in u.proofs:
            if p.lean_ok and p.source and "theorem Program.proved_" not in p.source:
                p.source = as_proof_body(u, p.source)
                fixed += 1
print("fixed sources:", fixed)
rt = Runtime(store.load(slug).program)
orch = Orchestrator(rt, RunConfig(rounds=0, do_formalize=False, do_gate=False))
print(asyncio.run(orch.glue_all()))
print("root:", rt.desk.state().units[rt.desk.state().program.root_unit].status.value)
