# 运行记录（真实模型 + 真实 Lean）

这个文件记录本目录里实际跑出来的东西，包括没成功的部分。所有"验证通过"都是 Lean 说的，不是模型说的。

## 1. 确定性金路径：cut → 子证明 → glue（无 LLM）

命令：`python scripts/golden_path.py`

题：`x + y ≤ x² + y² + 1`（两变量版本），cut 成 `x ≤ x² + ½` 与"加法保序"两个子命题。

```
[1/5] statement gate: pass (~50s)      # def target_theorem 编译
[2/5] cut wall: pass (~60-78s)         # (h1 : H1) (h2 : H2) → target 编译，无 sorry
      axioms: propext, Classical.choice, Quot.sound
[3/5] cut registered: root -> [root_h1, root_h2]
[4/5] root_h1 proved (~60-99s)         # axioms: 仅标准三条
[4/5] root_h2 proved (~40-73s)
[5/5] glue: pass (~60-75s) -> root is checked
```

产物：`_workspace/programs/golden-two-lemma/GOLDEN.json`，Lean 源码在
`_workspace/programs/golden-two-lemma/lean/Program/Prog/Facility/`。

## 2. 真实 ADK 智能体运行（DeepSeek）

命令：

```powershell
python -m lean4_gapdesk.cli ingest --dataset datasets/warmups.jsonl --index 3 --slug demo-final2
python -m lean4_gapdesk.cli run --program demo-final2 --rounds 3 --budget 14 `
    --builders 2 --cutters 0 --strategy prove-first
```

实测时间线（`_run_final2.log`，2026-11-28）：

```
02:33:26  formalizer: statement accepted        # def target_theorem : Prop := ∀ x y, x + y ≤ x² + y² + 1
02:34:01  redteam: review:pass                  # 4 次 check_lean 后确认
02:34:05  builder_3: claimed root
02:41:15  builder_3: PROVED root in 6s          # 前面 13 次提交被 Lean 拒绝
02:41:18  orchestrator: root is checked; stopping
```

最终 `report.json`：`root_verified: true`，`lean_checks: 26`，`lean_seconds: 384`
（26 次真实 `lake build`，平均 15 秒/次）。

关键观察：

- **Formalizer / Red Team 表现稳定**：一次通过命题闸门和红队闸门，红队给出的理由
  （配方法 `(x−½)²+(y−½)²+½ ≥ 0`）与后来 Builder 的证明一致。
- **Builder 是真实瓶颈**：它 13 次提交都被 Lean 拒绝，每次都能拿到诊断并改；第 14 次用
  `try intro x y; nlinarith [sq_nonneg (x - 1/2), sq_nonneg (y - 1/2)]` 通过。
  这不是"假证明"，因为 Lean 真的接受了它；但也说明**它在盲试**，不是每次都能收敛。
- **Cutter（另一轮实验）**：在同类 warm-up 题上 3 次归约全被 Lean 拒绝（每次约 41 秒）。
  它的数学分解通常是对的（例如 `root_h1 : x ≤ x²+½`），但写成 `H1 → … → P` 的 tactic
  block 时经常出语法/作用域错误；desk 的"两次拒绝即封顶"规则避免了无限重试。

同样在 `demo-three-square`（`a+b+c=3 → a²+b²+c²≥3`）上也复现过 `root_verified: true`
（Builder 用了 305 秒、5 次提交）。该目录已被清理，只保留一次完整成功运行
`demo-final2` 和确定性金路径 `golden-two-lemma`。

## 3. 本地高难度题：China TST 2026 第 3 题

`math-contests-2026/hard_problems.jsonl` 第 1 题（IMO P3/P6 难度）：

> Let integers n > k > 1, z_i complex with |z_i| ≤ 1. Prove
> |C(n,k) − Σ_{|I|=k} Π_{i∈I} z_i| ≤ C(n−1,k−1) |n − Σ z_i|, and find the equality condition.

命令：`python scripts/hard_run.py --index 1 --slug china-tst-2026-3 --rounds 1 --budget 4`

**实际结果**（`_run_hard.log` + `_workspace/programs/china-tst-2026-3/`）：

1. Formalizer 前两轮返回空文本（日志里 final message 为空），desk 里仍是占位符
   `def target_theorem : Prop := True`。
2. Red Team 面对占位符给出 `revise`，理由准确："这不是原题"——闸门读的是 desk，不是模型自述。
3. 循环没有继续花钱，而是用最后一次预算做 `fix-0`：模型读了红队意见，把整道题形式化成

```lean
def target_theorem : Prop :=
  ∀ n k : ℕ, 1 < k → k < n →
  ∀ z : Fin n → ℂ, (∀ i, ‖z i‖ ≤ 1) →
    ‖((n.choose k : ℕ) : ℂ) - Finset.sum ((Finset.univ : Finset (Fin n)).powersetCard k)
        (fun s => Finset.prod s (fun i => z i))‖
      ≤ (((n - 1).choose (k - 1) : ℕ) : ℝ) *
        ‖(n : ℂ) - Finset.sum (Finset.univ : Finset (Fin n)) (fun i => z i)‖
    ∧
    (‖…‖ = (((n - 1).choose (k - 1) : ℕ) : ℝ) * ‖…‖
     ↔ ∃ i₀ : Fin n, ∀ i : Fin n, i ≠ i₀ → z i = 1)
```

4. 这个命题通过了 **Lean 命题闸门**（`lake build Program.Prog.Statements_Check` 退出码 0，
   日志 `logs/lean/stmt-root-*.log`），也就是说它不只是"看起来像"，而是真的能编译。
5. 流程随后停在 gate/work 阶段，没有伪造证明。
   （**后续**：2026-11-28 用 deepseek-flash 重跑，做出了**两层 Lean 验证的 cut**，
   见下面的第 5 节与 [HARD_RUN.md](HARD_RUN.md)。）

**这道题证明了什么、没证明什么**：证明了"自然语言 → Lean 命题 + 红队纠错"这条链能在一个
IMO P3/P6 级题目上跑通，且形式化结果可被 Lean 接受；**没有**证明这道题本身。

## 4. 单元测试

```
$env:DQ_SKIP_LEAN="1"; python test_gapdesk.py     # 10 项，全部通过，秒级
$env:DQ_SKIP_LEAN="0"; python test_gapdesk.py     # 含两次真实 lake build（~15s / ~35s），全部通过
```

覆盖：状态迁移、租约（含过期回收、抢占、每人上限）、计分、cut 的"假设即结论"拒绝、
禁用 token、axiom 审计、Lean 诊断解析。

## 5. deepseek-flash 跑高难度题（2026-11-28）

所有角色都用 `deepseek-flash`，`DQ_MAX_OUTPUT_TOKENS=48000`，题目仍是 China TST 2026 第 3 题。
详细记录见 [HARD_RUN.md](HARD_RUN.md)，摘要：

- **命题**：flash 形式化出完整命题（不等式 ∧ 等号条件），Lean 编译通过；红队 pass。
- **分解**：Cutter 做出 `root → root_h1 / root_h2 / root_h3`，归约 Lean 验证；
  又把 `root_h2 → root_h2_h1 / root_h2_h2`，同样 Lean 验证。
- **分配**：3 个 Builder 分别领取 3 个子任务（不同 actor、不同租约）。
- **求解**：6 次子证明全部被 Lean 拒绝；根定理 `root_verified: false`。
  系统没有伪造，`desk.json` 里有每次失败的 Lean 报错。

结论：**分解 + 分配 + 验证分解可以；高难定理的最终证明，flash 目前不行。**
