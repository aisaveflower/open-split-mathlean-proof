# Open Lean Gap Desk

**An open, Lean-verified task desk for hard mathematics.**  
Decompose a theorem into machine-checked sub-goals, strengthen the stuck core, and let a pool of agents prove the pieces. Nothing counts until `lake build` says so.

[![Lean 4](https://img.shields.io/badge/Lean-4.33-6a4c93)](https://lean-lang.org/)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776ab)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

> 中文一句话：把高难度数学题拆成 **Lean 4 可验证的子任务**，用多智能体并行证明，卡住时允许系统**强化命题**而不是反复拆同一个核心；每一步都由 Lean 编译器和 axiom 审计裁决。

---

## Why this exists

Most “AI math” systems produce convincing prose. This one produces **artifacts**:

- every theorem is a `def ... : Prop` in `Statements.lean`, with no `sorry` in the environment;
- every proof is a Lean module compiled by `lake build`;
- every decomposition is a **Lean-verified reduction** `H1 → ... → Hn → P`, not a lemma list;
- a parent closes only through **glue**, which re-checks `P := red proved_h1 ... proved_hn`.

If a step is wrong, Lean rejects it. The model cannot talk its way past the checker.

---

## Architecture

```
informal problem
      │  Formalizer
      ▼
Statements.lean          def target_theorem : Prop := ...
      │  Red Team gate   (pass / revise / refute)
      ▼
┌───────────────────── Task Desk ─────────────────────┐
│  gaps · leases · points · cut wall · dead-ends      │
└───────────┬───────────────────────────────┬─────────┘
            │                               │
      Coordinator                      event-driven
      (what next?)                     worker pool
            │                               │
   ┌────────┼──────────┬──────────┐         │
   ▼        ▼          ▼          ▼         ▼
 Cutter  Strengthener Builder   Glue   immediate dispatch
```

### The four gates

| Gate | What Lean checks |
|---|---|
| **Statement** | `Statements.lean` contains only `def … : Prop`; no proof terms, no `sorry`. |
| **Proof** | A builder’s module compiles; `#print axioms` ⊆ `{propext, Classical.choice, Quot.sound}`. |
| **Cut** | `theorem red (h1 : H1) … : P` compiles from the sorry-free statements environment. |
| **Glue** | `P` is rebuilt as `red proved_h1 … proved_hn`; the parent is not “trusted”. |

---

## Cut vs. Strengthen

A cut can only **split** `P`:

```
P  ⇐  H1 ∧ H2 ∧ H3
```

If the hard mathematical content *is* `P`, every cut reproduces the same core. This
repository adds the missing move: **strengthening**.

A `Strengthener` proposes a strictly stronger statement `S` and proves

```lean
theorem red (h1 : S) : P := by …
```

so the hard part can be re-stated in an inductive form (auxiliary parameter, rooted
embedding count, a bound for all smaller parameters, …). The new gap is `S`, and the
induction hypothesis is stronger.

The supervisor triggers this automatically:

1. a child is released as “as hard as the parent” twice;
2. the parent’s cut is **revoked** (`revoke_cut`);
3. a Strengthener is dispatched with the failed decompositions in `dead`;
4. if strengthening also fails twice, the system falls back to a cutter.

---

## Scheduler

The worker pool is event-driven, not round-barrier-driven:

- a builder that releases a gap **immediately** enqueues a cutter for it
  (4–5 s in the Kalai runs, previously up to 15 min);
- an accepted cut **immediately** enqueues builders for its fresh children (≈2 s);
- timed-out / crashed workers release their leases at once;
- the global deadline cancels in-flight agents;
- auto-cuts are bounded by `max(2, cutters) + 2 × builders`, not by the round’s
  planned cut budget;
- cutters rotate through generic strategies after a release: direct induction,
  strong induction / auxiliary invariant, double counting/shadow, structural case split.

---

## Quickstart

```powershell
git clone https://github.com/aisaveflower/open-lean-gapdesk.git
cd open-lean-gapdesk
pip install -r requirements.txt

$env:DEEPSEEK_API_KEY = "..."          # or DQ_API_KEY
$env:DQ_MATHLIB_PKG   = "C:\path\to\mathlib\.lake\packages"
$env:DQ_MODEL_FAST    = "deepseek-flash"
$env:DQ_MODEL_STRONG  = "deepseek-flash"
$env:DQ_MAX_OUTPUT_TOKENS = "48000"
```

Ingest and run:

```powershell
python -m lean4_gapdesk.cli ingest `
  --statement "def target_theorem : Prop := ∀ x : ℝ, x ^ 2 + 1 ≥ x" `
  --title demo --slug demo

python -m lean4_gapdesk.cli run --program demo --rounds 12 --builders 4 `
  --cutters 1 --strategy cut-first --agent-timeout 1800 --deadline 2400

python -m lean4_gapdesk.cli show --program demo
```

Tests:

```powershell
$env:DQ_SKIP_LEAN = "1"; python test_gapdesk.py
```

Benchmark harness (single agent vs. multi-agent, both judged by Lean):

```powershell
python scripts/bench.py --bench benchmarks/bench10_multi.jsonl --mode both `
  --parallel 2 --timeout 540 --builders 3 --strategy cut-first
```

See [`QUICKSTART.md`](QUICKSTART.md) for details.

---

## What has actually been proved

Honest status — this is a research prototype, not a theorem prover that solves
everything.

| Experiment | Result |
|---|---|
| `L-gct-137` (PequalNP open step: 200x¹⁴−200x¹³+25x²−25x+6 has 4 roots in (0,1)) | ✅ Lean proof produced; single agent, 1579 s |
| 10 multi-part Lean theorems (`benchmarks/bench10_multi.jsonl`) | tight budget: baseline 5/7, system 4/7; generous system 6/7, baseline 7/7 — **system not yet better on this set** |
| MathArena tree-walk log-concavity | cut into base + induction step; base checked; full root not proved |
| Kalai’s Conjecture for Tight Trees (MathArena 2609.08012) | 3 structural lemmas checked; hard induction step isolated and cut; root **not** proved |

The 10-problem benchmark shows the honest gap: a strong single agent with Lean
feedback is hard to beat on short problems. The system’s advantage appears when a
proof needs several independent sub-proofs, or when the statement itself must be
strengthened to make induction go through.

---

## Repository layout

```
lean4_gapdesk/
  config.py          endpoints / models / Mathlib path (all env-overridable)
  models.py          Program / Unit / CutProposal / Status / legal transitions
  store.py           desk.json persistence, file lock, atomic write
  desk.py            task pool: claim / lease / score / cut registration / glue
  lean_check.py      the only judge: lake build, diagnostics, axiom audit, forbidden tokens
  artifacts.py       Lean source generation: statements / proof wrapping / red_ / glue
  deepseek_model.py  ADK BaseLlm adapter for DeepSeek
  runtime.py         desk + Lean project + tool closures
  tools.py           tool sets and system prompts for each role
  agents.py          ADK LlmAgent construction
  orchestrator.py    formalize → red-team gate → event-driven work → glue
  cli.py             ingest / run / show / export / desk
scripts/             benchmark and demo drivers
benchmarks/          Lean benchmark items + reports
test_gapdesk.py      unit + real-Lean tests
```

---

## Status and roadmap

- [x] Lean-verified cut / proof / glue pipeline
- [x] Red-team gate and statement repair
- [x] Event-driven scheduler with immediate re-cut and child dispatch
- [x] Strengthener (`S ⇒ P`) with automatic fallback
- [ ] Difficulty oracle: reject cuts whose children are as hard as the parent
- [ ] Parallel cut portfolio with quality scoring
- [ ] Proof-plan retrieval from papers/lemma libraries
- [ ] More open benchmarks (PequalNP TRACTABLE steps, MathArena arXivLean)

Contributions and counterexamples are welcome. If a `cut` is invalid, Lean will
say so; if a statement is false, a refutation is a legitimate result.

---

## Security

- The API key is read from the environment only (`DEEPSEEK_API_KEY` / `DQ_API_KEY` / `deepseek`).
- `.gitignore` excludes `.env`, `*.key`, `_workspace/`, `.lake/`, logs and `llm-trace.jsonl`.
- No key is stored in this repository or its history.

---

## Acknowledgements

Built on [Lean 4](https://lean-lang.org/) and [Mathlib](https://leanprover-community.github.io/),
[Google ADK](https://google.github.io/adk-docs/), and a DeepSeek-compatible API.
The `cut / Task Desk / Red Team` vocabulary is inspired by the public
[PequalNP](https://pequalnp.com) effort; this repository is an independent
implementation, not a mirror.
