# 上限测试：给系统足够的预算

## 原则

系统比单 Agent 多一层协调（Coordinator、Cutter、租约、glue），所以**同样的墙钟时间下，系统的有效证明时间必然更少**。公平的比较不是"同样 540s"，而是：

1. 先让单 Agent 跑到**边际收益为零**（加时间也不再通过）；
2. 再给系统**足够大的截止时间、轮数和调用预算**，看它能否解决单 Agent 停下的题。

系统的价值不在于更快，而在于**上限更高**：单 Agent 在一个上下文里卡住之后，系统还能通过拆解、并行子任务和 Lean 反馈继续推进。

## 已实现的预算/调度改进

| 改进 | 之前 | 现在 |
|---|---|---|
| 单 agent 超时 | 540s | `agent_timeout_s`，上限测试用 **1800s** |
| 总轮数 | 固定 3 轮 | `rounds` 可设 15+，并按 deadline 提前停 |
| 总调用预算 | 固定 9 | `max(issue_budget, 4 × 节点数 + 8)` |
| 全局截止时间 | 无 | `deadline_s`（默认 4h） |
| 无进展检测 | 无 | 连续 2 轮状态不变则停，避免空转 |
| 停滞 gap | 等 Coordinator 决定 | 确定性 policy：`attempts ≥ 2` 或 `blocked` 就 cut |
| 协调开销 | 每轮一次 Coordinator LLM 调用 | `strategy="policy"` 可完全跳过 Coordinator |
| 并行度 | 2 builders | 上限测试用 **4 builders** |

## 上限测试的题目

选单 Agent 已经"加时间也没用"的题：

- `m03`：单 Agent 540s、5 次提交失败；系统 3 轮已解（cut→4 子证明→glue）。
- `m05`：单 Agent 613s 失败；系统 3 轮也失败，6 轮仍失败。
- `m04`：单 Agent 573s **成功**；系统 3 轮失败——这是"预算不足"而非"上限不足"的对照。

## 目标

- 对 `m04`：给足 1800s/agent、15 轮、4 builders，系统应当补上"差一个 step 子任务"的缺口，完成 glue。
- 对 `m05`：如果单 Agent 在 1800s/12 次提交后仍失败，而系统能通过拆解（F 的 SOS 恒等式 + 非负性）证出，则说明系统的上限确实更高。

## 运行

```powershell
# 系统，充足预算
python scripts/bench.py --bench benchmarks/bench10_multi.jsonl --mode system `
    --problems m04,m05 --parallel 2 --timeout 1800 --builders 4 `
    --rounds 15 --budget 40 --strategy policy --out benchmarks/generous_system.json

# 单 Agent，同样充足预算（测边际收益是否为零）
$env:DQ_MAX_ATTEMPTS="12"
python scripts/bench.py --bench benchmarks/bench10_multi.jsonl --mode baseline `
    --problems m03,m05 --parallel 2 --timeout 1800 --out benchmarks/generous_baseline.json
```

## 结果

### 充足预算下 system 的翻盘

| 题 | baseline 540s | system 3 轮 | system 充足预算（1800s/agent，15 轮，4 builders） |
|---|---|---|---|
| m03 | ❌ 5 次失败 | ✅ | ✅ |
| m04 | ✅ 573s | ❌ 803s | ✅ **全部 3 个子任务 + glue** |
| m05 | ❌ 613s | ❌ 1101s | ✅ **cut + 3 子证明 + glue** |

- `m04`：3 轮失败是因为 `x⁴-4x+3` 子任务超时；1800s 后同一个 gap 在 3 次尝试内证出，`root_h3` 的归纳基/步/算术也在 4 次内证出，glue 关闭 root。
- `m05`：baseline 在 540s 内失败；system 充足预算下把三部分都证出（`root_h1` 用了 9 次尝试），root 通过 glue 关闭。
  这里还暴露并修复了一个实现 bug：`submit_proof` 存的是 `as_proof_module` 的裸 tactic block（没有 `theorem` 行），导致后续 glue 复用该 source 时编译失败；已改为存 `as_proof_body` 包装后的模块，并提供 `scripts/reglue.py` 修复旧 desk。修复后 m05 glue 60s 通过。

### 汇总（7 道两边都跑过的题）

| | baseline 540s | system 充足预算 |
|---|---|---|
| 通过 | **5/7** | **6/7**（m01–m06；m07 未跑充足预算） |

system 多解出 **m03、m05** 两道 baseline 解不出的题；代价是 **m07**（baseline 解出，system 未在充足预算下重跑）。

### 边际收益测试：baseline 加预算后也过了

| 题 | baseline 540s | baseline 1800s / 12 次 | system 充足预算 |
|---|---|---|---|
| m03 | ❌ | ✅ **385s，3 次** | ✅ |
| m05 | ❌ | ✅ **916s，5 次** | ✅ |
| m04 | ✅ 573s | — | ✅ |

这是这次上限测试最重要的（也是不利于"系统上限更高"的）结果：

- `m03`、`m05` 在 540s 下 baseline 失败，但**不是因为能力上限**，只是时间不够；
  给到 1800s 后 baseline 分别用 385s / 916s 直接证完。
- 因此，**目前没有一道题是"baseline 加时间也证不出、system 能证出"的**。
  系统在充足预算下多解出的 m03/m05，baseline 加预算也能解。
- `m07`：baseline 509s 解出；system 3 轮/6 轮都失败，是 system 的净损失。

### 结论（修正）

1. **调度改进是有效的**：1800s/15 轮/4 builders 让 system 从 4/7 提升到 6/7（m01–m06）。
2. **但"上限更高"尚未被证明**：在 2–4 个结论的合取题上，单 Agent 加时间后能解同样的题；
   系统的额外开销没有换来新的可解题。
3. 要证明上限优势，题目必须超出**单 Agent 的上下文/输出/时间上限**，而不只是超出 540s：
   - 证明文本长度超过单次输出上限（例如 10+ 个引理、每个都要独立发现）；
   - 需要不同子 Agent 并行探索不同路线（而不是把一个合取拆开）；
   - 或者单 Agent 在 1800s 内仍然失败的真难题（China TST 那类，但 system 目前也只做到形式化+cut）。

**当前判断：在这套 10 题基准上，system 的 ceiling 没有高于 baseline；它只是更慢、更贵。**
下一步应该换"长证明/深拆解"基准，而不是继续调超时。

### 追加：4 个高次不等式的"长证明"题（long01）

`(x⁴-4x+3≥0) ∧ (x⁴+y⁴+2≥4xy) ∧ (x⁶-6x+5≥0) ∧ (x⁸-8x+7≥0)`

- gold 证明已通过真实 Lean 编译（42.9s）。
- baseline 1800s / 12 次提交：**478s、4 次提交、12 次 Lean 构建，直接证完**。
- 结论：4 个高次因式分解/SOS 题仍然在单 Agent 的能力范围内；它找到模式后很快复用到四个分句。
  要超过单 Agent，需要 **20+ 个不同技巧的分句**（顺序时间 > 1800s，系统 4 路并行才可能赢），
  或者让证明文本超过单次 48k 输出上限。这两者都还没建。

**所以"系统解决单 Agent 解决不了的题"这一目标，目前没有达成。** 现有证据只能说明：
调度改进了系统自身的通过数（4/7 → 6/7），但没有找到单 Agent 的真正上限题。
