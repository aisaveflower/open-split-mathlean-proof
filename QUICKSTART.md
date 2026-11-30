# Quickstart

A verifiable Lean 4 gap-desk: one hard theorem is decomposed into Lean-checked
sub-goals, dispatched to agents (Coordinator / Cutter / Builder / Strengthener),
and every accepted step is checked by `lake build` plus `#print axioms`.

## 1. Requirements

- Python 3.11
- Lean 4 (`lake` on PATH) with a **prebuilt Mathlib** package directory
- A DeepSeek-compatible API key

```bash
pip install -r requirements.txt
```

## 2. Configure (no secrets in the repo)

```powershell
$env:DEEPSEEK_API_KEY = "..."          # or DQ_API_KEY
$env:DQ_API_BASE      = "https://api.deepseek.com"
$env:DQ_MODEL_FAST    = "deepseek-flash"
$env:DQ_MODEL_STRONG  = "deepseek-flash"   # or a stronger model
$env:DQ_MATHLIB_PKG   = "C:\path\to\mathlib\.lake\packages"
$env:DQ_MAX_OUTPUT_TOKENS = "48000"
```

`lean4_gapdesk/config.py` only reads keys from the environment (or a local,
git-ignored notes file); **no key is stored in this repository**.

## 3. Run

```powershell
# ingest a formal statement
python -m lean4_gapdesk.cli ingest `
  --statement "def target_theorem : Prop := âˆ€ x : â„, x ^ 2 + 1 â‰¥ x" `
  --title demo --slug demo

# run the multi-agent search (cut-first, 4 builders, 40 min deadline)
python -m lean4_gapdesk.cli run --program demo --rounds 12 --builders 4 `
  --cutters 1 --strategy cut-first --agent-timeout 1800 --deadline 2400

# inspect
python -m lean4_gapdesk.cli show --program demo
```

Benchmark harness (single-agent baseline vs multi-agent system, both scored by
Lean compilation):

```powershell
python scripts/bench.py --bench benchmarks/bench10_multi.jsonl --mode both `
  --parallel 2 --timeout 540 --builders 3 --strategy cut-first
```

## 4. Tests

```powershell
$env:DQ_SKIP_LEAN = "1"; python test_gapdesk.py
```

The real-Lean tests are skipped unless `DQ_SKIP_LEAN` is unset.

## 5. Security

- `.gitignore` excludes `.env`, `*.key`, `_workspace/`, `.lake/`, logs and
  `llm-trace.jsonl`.
- Never commit `DEEPSEEK_API_KEY` or any token; pass it through the environment.

