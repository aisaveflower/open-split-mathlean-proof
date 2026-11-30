# Lean 4 基准：单 Agent vs 多 Agent 拆解

这个目录是"系统到底有没有用"的客观测试。两边拿到**完全相同的 Lean 命题**、**同一个 Lean 检查器**、**同一个模型**（`deepseek-flash`）、**相同的提交次数上限**；唯一区别是工作流。

## 为什么题目要预先形式化

形式化（自然语言 → Lean 命题）本身是另一条能力轴，方差很大。为了只测"拆解/分工/验证"这一件事，基准里的每道题都带一个已经写好的 `def target_theorem : Prop := ...`，两种模式都直接从这个命题开始，不跑 Formalizer。

## 两种模式

| | baseline（单 Agent） | system（多 Agent） |
|---|---|---|
| 上下文 | 一个 Builder，一个对话 | Coordinator + Cutter + Builder 池 |
| 工具 | `check_lean`, `auto_prove`, `try_tactics`, `request_specific_gap`, `submit_proof` | 同上 + `submit_cut`、租约、glue |
| 提交上限 | 8 次（每个 gap） | 8 次/子 gap |
| 时间上限 | 540s | 540s/agent，3 轮 |
| 拆解 | 无（没有 cut 工具） | cut-first，3 Builders/轮 |

## 判定标准（客观）

一个题目记为 **solved**，当且仅当：

1. `root` 的最终状态是 `checked`；
2. 这个 `checked` 来自 Lean 编译通过（`lake build` 退出码 0）；
3. `#print axioms` 只含 `propext, Classical.choice, Quot.sound`；
4. 若是拆解路径，父节点必须通过 **glue**（而不是直接对父节点提交证明）关闭。

第 4 条是硬约束：`Desk` 拒绝对已有 children 的 gap 直接 `submit_proof`，防止"绕过拆解、直接证根"把系统成绩虚高。

## 题目集

`bench10_multi.jsonl`：10 道**多结论**数学题，每道是 2–4 个独立命题的合取，例如

- `m03`：`(∀ x, x^4-4x+3 ≥ 0) ∧ (∀ x y, x^4+y^4+2 ≥ 4xy)`
- `m10`：`(∀ x, x^4-4x+3 ≥ 0) ∧ (∀ x y, x^4+y^4+2 ≥ 4xy) ∧ (odd-sum) ∧ (n^2+n even)`

每个分命题都有独立的 gold 证明（`gold` 字段），并且 10 条 gold 一起通过了一次真实 `lake build`（`_probe_bench_multi.py`）。所以这些题**确实可证**，不是不可证的伪题。

`bench10.jsonl` 是同一批分命题的"单命题版"，用来校准 baseline 的强度（结果见下）。

## 复现

```powershell
$env:DQ_MODEL_FAST="deepseek-flash"; $env:DQ_MODEL_STRONG="deepseek-flash"
$env:DQ_MAX_OUTPUT_TOKENS="48000"; $env:DQ_MAX_ATTEMPTS="8"
python scripts/bench.py --bench benchmarks/bench10_multi.jsonl --mode both `
    --parallel 2 --timeout 540 --builders 3 --strategy cut-first `
    --out benchmarks/results_multi.json
```

## 结果

详见 [REPORT.md](REPORT.md)。摘要（两边都跑完的 7 题，Lean 验证）：

| | baseline | system（3 轮） |
|---|---|---|
| 通过 | **5/7** | **4/7** |

- system 赢 `m03`（baseline 5 次提交全失败；system 一次 Lean 验证 cut 拆 4 个子任务，全部证出，glue 通过）。
- baseline 赢 `m04`、`m07`；`m05` 两边都失败。
- `m04` 用 6 轮/预算 16 重跑 system：1991s、77 次 Lean 检查，仍 `open`。

**结论：当前系统没有比单 Agent 更好。** 拆解机制在 `m03` 上被证明能救题，但调度策略（540s/agent 超时、固定轮数、协调开销）在更多题上把优势赔掉了。诊断与改进项见 REPORT.md。

## 已知的公平性边界

- **题目是"多结论"设计**：它测的是"一次上下文里组合多个证明" vs "拆开并行"。它不是 IMO 难度的单一定理，结论只在这个范围内成立。
- **baseline 也有 `auto_prove`**：它不是一个"裸模型"，而是一个带 Lean 反馈和 tactic 组合搜索的单 Agent。这会让 baseline 偏强，属于保守设定。
- **时间/次数不是 token 等额**：system 的协调调用更多，单题总 token 更高；baseline 的单次上下文更长。两边都受 540s/agent 和 8 次提交约束。
- **模型方差**：flash 同一题多次运行结果可能不同；单次 10 题的结果应视为样本，不是定律。
