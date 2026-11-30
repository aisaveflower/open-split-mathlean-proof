# MathArena 2026 Q3/Q4 测试：树上的游走计数不等式

## 题目

- 来源：`matharena-2026-q3q4/arxivlean-0926/problems.jsonl`
- 标题：*Polynomial positivity cones for Coxeter roots and walks in trees*
- arXiv：2609.11323
- Lean 命题（已预形式化，`import Mathlib`）：

```lean
noncomputable def walkSequenceCount {V : Type*} [Fintype V]
    (G : SimpleGraph V) (j : ℕ) : ℕ :=
  Nat.card {p : Fin (j + 1) → V //
    ∀ i : Fin j, G.Adj (p i) (p (i+1))}

def target_theorem : Prop :=
  ∀ (V : Type) [Fintype V] [Nonempty V] (T : SimpleGraph V),
  T.IsTree →
  ∀ k : ℕ, 1 ≤ k →
    walkSequenceCount T 1 * walkSequenceCount T k ≤
      walkSequenceCount T 0 * walkSequenceCount T (k + 1)
```

即：树 `T` 的游走数序列 `W_j` 满足 `W₁·W_k ≤ W₀·W_{k+1}`（对数凹性）。

## 运行配置

- 单题，system：cut-first，4 builders，1800s/agent，全局 deadline 2400s
- 模型：`deepseek-flash`（全部角色）
- 实际墙钟：**2539.5s**，7 次 agent 调用，**33 次 Lean 检查**，**2 个 cut 被接受**

## 结果：未完全证出，但分解链是通的

```
root  [open]
├── root_h1  ✅ checked   （k=1 的基例）
└── root_h2  [open]       （归纳步）
    ├── root_h2_h1 [open] （偶指标传递）
    └── root_h2_h2 [open] （奇指标传递）
```

1. **第一个 cut**：`root → [root_h1, root_h2]`，Lean 验证通过。
   - `root_h1`：`W₁·W₁ ≤ W₀·W₂`（即 `(Σdeg)² ≤ n·Σdeg²`，Cauchy）。
   - `root_h2`：从 `W₁·W_k ≤ W₀·W_{k+1}` 推出 `W₁·W_{k+1} ≤ W₀·W_{k+2}`。
2. **root_h1 证出**：builder 用了 **1478s、多次 Lean 迭代**，最终 `checked`，axioms 仅标准三条。
3. **root_h2 没证出**：builder 562s 后 `release_gap`；Coordinator 把它再拆成
   `root_h2_h1`（偶指标）和 `root_h2_h2`（奇指标），第二个 cut 在 18:04 被 Lean 接受。
4. **deadline 到**：两个新的子 gap 还没来得及派 builder，root 保持 `open`。

## 评价

- 这是一道**真实研究级**题（arXiv 论文的结论），不是合成的合取题。
- system 完成了：形式化语句编译 → 拆成“基例 + 归纳步”（Lean 验证）→ 证出基例 → 把归纳步再拆成偶/奇两个传递引理（Lean 验证）。
- 没完成的是研究级的归纳步本身；时间用在了证明基例和两次 cut 上。
- 与之前 10 题基准相比，这次 system 的分解不是“把合取拆开”，而是**按数学结构（归纳、奇偶）拆**，这是更有意义的信号。

## 数据

- `benchmarks/bench_matharena.jsonl`：题目 + preamble + 命题
- `benchmarks/matharena_system.json`：运行摘要
- `_workspace/programs/bench-sys-matharena-walks/`：desk、两次 cut 的 Lean 文件、证明
