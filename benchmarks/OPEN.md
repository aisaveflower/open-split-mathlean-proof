# 本地高难度开放题：PequalNP 开放步骤

## 本地有什么

`C:\Users\13115\Documents\数学题1\pequalnp-proofs\.pnp` 是 PequalNP（P vs NP 公开攻击）的本地快照：

- `records/lemma/*.json`：**6455** 条步骤记录；状态 `conjecture` **6112**、`checked` **308**、`refuted` **35**。
- `index/stmts.json`：5528 条已上主干的 Lean 命题（含 imports）。
- `index/onmain.txt`：7496 个已合并文件。
- `lean/PEqualNP`：本地 Mathlib + PEqualNP 库（101 个 olean，可增量构建）。
- `records/lemma` 里有 `title` 直接标注 **TRACTABLE** 的开放步骤，并给出证明思路。

这比 35 道奥赛题更合适：**命题已经是 Lean 4**，不用再形式化，而且有明确的“开放/已证”状态。

## 选的题：L-gct-137

- 记录：`records/lemma/L-gct-137.json`
- 状态：`conjecture`（2026-11-26 快照，公开 desk 上仍开放）
- 标题：*TRACTABLE: the polynomial 200 x^14 - 200 x^13 + 25 x^2 - 25 x + 6 has at least four distinct real roots in (0,1)*
- Lean 命题（Mathlib only）：

```lean
∃ S : Finset ℝ, 4 ≤ S.card ∧
  ∀ x ∈ S, 0 < x ∧ x < 1 ∧
    200 * x ^ 14 - 200 * x ^ 13 + 25 * x ^ 2 - 25 * x + 6 = 0
```

- 证明思路（记录里给的）：在 `0, 1/2, 7/10, 9/10, 1` 处符号为 `+,-,+,-,+`，四次介值定理。

## 我们给出的 Lean 证明

`benchmarks/gct137_proof.lean`：

- 定义 `p x = 200x^14 - 200x^13 + 25x^2 - 25x + 6`
- 两个介值定理引理：`exists_root_pos_neg` / `exists_root_neg_pos`
- 四个区间各取一个根：`(0,1/2)`、`(1/2,7/10)`、`(7/10,9/10)`、`(9/10,1)`
- 四个根由区间不相交得到互异，装进 `Finset`，`card = 4`

**已通过真实 Lean 编译**：`_probe_gct137.py` → `verdict pass, 40.6s`（Mathlib 4.33）。

这条证明本身如果未被别人提交，就是对 PequalNP 开放步骤 L-gct-137 的一个 Lean 证明。

## 基准测试结果

| | 结果 | 时间 | 提交 | Lean 检查 |
|---|---|---|---|---|
| baseline（单 Agent，1800s/12 次） | ✅ **solved** | **1578.8s** | 10 | 19 |
| system（cut-first，4 builders，1800s deadline） | ❌ blocked | 2114.8s | 12 | 40 |

**baseline 的证明**：`benchmarks/gct137_baseline_solution.lean`（3422 字节，`lake build` 通过、
axioms 仅标准三条）。它用 `intermediate_value_Ioo` 在四个区间直接取根，再用
`Finset.card` 组装——比我们手写的 `Icc` 版本更简洁。

这是对 PequalNP 开放步骤 **L-gct-137** 的一个 Lean 证明（本地快照中状态为
`conjecture`、`attempts: []`，且不在 `onmain.txt` 里）。

**system 为什么失败**：cutter 花了 461s、5 次 `submit_cut` 都没能把
“四个存在性根 → Finset 基数 4” 的组装写成 Lean；放弃后 fallback builder 只剩 ~1300s，
12 次提交全部失败。`cuts: 0`。

这暴露了 system 的具体短板：**存在性见证的组装（rcases 四个 witness → Finset → card）**
没有模板，cutter 每次都在 reduction 上编译失败；而单 Agent 反而能直接写出来。

## 结论

- **本地开放题是真的**：`records/lemma` 里有 6112 条 `conjecture`，其中标注 TRACTABLE 的
  步骤确实可以在 Mathlib 里做出来。
- **我们解出了一道**：L-gct-137，证明已通过 Lean；这是这轮工作最实在的产出。
- **system 在这道题上不如单 Agent**：不是模型不够，是 cutter 的“存在性组装”能力不够，
  且 cut 失败后没有把时间还给一个有完整预算的 builder。
