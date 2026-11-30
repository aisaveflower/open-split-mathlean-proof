# Changelog

## 2026-11-30

### Scheduler

- **Event-driven worker pool** (`orchestrator._run_jobs`): each completed job is
  inspected immediately, instead of waiting for the slowest sibling in a round.
  * a builder/strengthener that releases a gap immediately enqueues a cutter for
    that gap (4–5 s in the Kalai runs, previously up to 15 min);
  * an accepted cut immediately enqueues builders for its fresh children
    (2 s in the Kalai runs);
  * workers that time out or crash while holding a lease are released at once;
  * the global deadline cancels in-flight agents instead of waiting for their
    per-agent timeout.
- Auto-cuts are no longer capped by the round's planned cut budget:
  `auto_cut_cap = max(2, cutters_per_round) + 2 * builders_per_round`.
  (Previously a deep tree such as `root -> h2 -> h3` was blocked after two cuts
  and had to wait for the next round.)
- Cutter prompts rotate through generic strategies after a release:
  direct induction, strong induction/auxiliary invariant, double counting/shadow,
  structural case split.

### Strengthening (the escape from a hard core)

- New `Strengthener` role and `submit_strengthen(gap, statement, reduction)`:
  replaces `P` by a strictly stronger `S`, with Lean verifying `S ⇒ P`, and
  registers a one-hypothesis cut. This is what lets the system leave a core that
  every cut reproduces.
- `CutProposal.kind: "cut" | "strengthen"`; `Desk.register_cut` accepts exactly
  one child for a strengthening.
- When a child is released twice, the supervisor revokes the parent cut and
  dispatches a Strengthener (not another cutter). If strengthening also fails
  twice, it falls back to a cutter with the failed decompositions in `dead`.
- Cutter/Strengthener prompts list the failed sub-goals and say not to repeat
  them.

### Correctness / plumbing fixes

- `lean_check.check`: `expected_axioms` now checks the axiom list of a theorem
  (not each character of a string); axiom-free reductions are accepted.
- `deepseek_model.client`: uses `httpx.AsyncClient(trust_env=False)`. On Windows
  httpx was picking up a dead system proxy and every call died with
  `APIConnectionError` although a direct TLS connection worked.
- `check_lean` stages snippets under `Program/Prog/Scratch/` (Lean module names
  cannot start with `_`).
- `submit_proof` stores `as_proof_body` (a complete theorem module), so glue can
  reuse the source.
- Automatic alias `Finset.card_insert_of_not_mem` -> `..._notMem` in cut bodies.
- `_indent_body` aligns the first tactic with its siblings and cut bodies get a
  `dsimp only [...] at h1 ...` prelude for `let`-wrapped hypotheses.

### Tests

- `test_gapdesk.py` (unit, `DQ_SKIP_LEAN=1`).
- `_test_event_cut.py`: release -> cutter in 0.13 s.
- `_test_strengthen.py`: `S ⇒ P` verified, one-child cut registered.
- `_test_strengthen_glue.py`: stronger child proved, `glue` closes the parent.
- `_test_strengthen_fallback.py`: `cutter -> strengthener -> cutter`, parent cut
  revoked, `cut_revisions = 1`.

### Benchmarks

- 10 multi-part Lean theorems (`benchmarks/bench10_multi.jsonl`), all gold proofs
  checked.
- 50-minute Kalai tight-tree run: 3 structural sub-goals checked; the hard
  induction step isolated and cut; full root not yet proved.
- 90-minute MathArena tree-walk run: cut into base + induction step; base checked.
- L-gct-137 (PequalNP open step): Lean proof produced (`gct137_baseline_solution.lean`).
