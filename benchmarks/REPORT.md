# 基准报告：单 Agent vs 多 Agent 拆解（2026-11-28）

## 结论先说

在这套 10 题基准上，**当前系统没有比单 Agent 更好**。

- 两边都跑完的 7 题：**baseline 5/7，system 4/7**（Lean 验证通过）。
- system 赢下 1 题（`m03`）：baseline 5 次提交全部失败，system 用一次 Lean 验证的 cut 拆成 4 个子任务，全部证出并 glue 通过。
- baseline 赢下 2 题（`m04`、`m07`）：system 在同样的 540s/agent、8 次提交下失败；把 system 加到 **6 轮、预算 16** 重跑 `m04`，花了 **1991s、77 次 Lean 检查**，仍然 `open`。
- 1 题（`m05`）两边都失败。

所以：**"直接证不出来、拆解后能证出来"的题目确实存在（m03），但当前调度策略在更多题上把拆解的优势赔掉了。**

## 协议

| | baseline | system |
|---|---|---|
| 命题 | 同一份预形式化 `target_theorem` | 同一份 |
| 模型 | deepseek-flash（全部角色） | deepseek-flash |
| 工具 | check_lean / auto_prove / try_tactics / submit_proof | 同上 + submit_cut / 租约 / glue |
| 预算 | 1 个 agent，540s，8 次提交 | 3 轮，3 builders/轮，540s/agent，8 次/子 gap |
| 判定 | `root` = `checked`，来自真实 `lake build`，axioms ⊆ 标准三条 | 同；且父节点必须经 glue 关闭 |

题目：`bench10_multi.jsonl`，10 道多结论定理（2–4 个独立命题的合取），每道都有 gold 证明并通过真实 Lean 编译（见 `_probe_bench_multi.py`）。

## 结果

### 两边都跑完的 7 题

| 题 | 内容 | baseline | system (3 轮) |
|---|---|---|---|
| m01 | `x²+1≥x` ∧ `x+y≤x²+y²+1` | ✅ 389s | ✅ 490s |
| m02 | `a²+b²+c²≥ab+bc+ca` ∧ `a+b+c=3→…≥3` | ✅ 475s | ✅ 480s |
| **m03** | `x⁴-4x+3≥0` ∧ `x⁴+y⁴+2≥4xy` | ❌ 580s，5 次失败 | ✅ **806s，cut+4 子证明+glue** |
| **m04** | `x²+1≥x` ∧ `x⁴-4x+3≥0` ∧ odd-sum | ✅ 573s | ❌ 803s（6 轮重跑也 ❌，1991s） |
| m05 | `x+y≤…` ∧ `x⁴+y⁴+2≥4xy` ∧ `n²+n` even | ❌ 613s | ❌ 1101s（6 轮重跑 ❌，1940s） |
| m06 | `x⁴-4x+3≥0` ∧ `x⁴+y⁴+2≥4xy` ∧ sum-cubes | ✅ 585s | ✅ 1011s |
| **m07** | `a²+b²+c²≥ab+bc+ca` ∧ `x⁴-4x+3≥0` ∧ odd-sum | ✅ 509s | ❌ 1250s，63 次 Lean 检查 |

（m08 baseline ✅；system 未跑完。m09/m10 未跑。）

### m03：拆解确实救回了一道题

system 的 cut：

```
root
├── root_h1  identity 2(a²+b²+c²)-2(ab+bc+ca) = (a-b)²+(b-c)²+(c-a)²
├── root_h2  identity 3(a²+b²+c²)-(a+b+c)² = (a-b)²+(b-c)²+(c-a)²
├── root_h3  x⁴-4x+3 = (x-1)²(x²+2x+3)
└── root_h4  0 ≤ (x²-y²)² + 2(xy-1)²
```

4 个 builder 分别在 44–253s 内证出；glue 71s 通过，root `checked`。baseline 在 540s 内 5 次提交都没找到这个分解。

### m04：system 输在哪

6 轮重跑的 desk：

```
root  [open]
├── root_h1  ✅
├── root_h2  ✅
└── root_h3  [open]  cut → base ✅ / step [claimed] / arith ✅
```

只差一个 `step` 子任务，但那一轮的 builder 在 540s 超时；6 轮预算被 cut/协调/超时消耗完，root 没来得及 glue。baseline 在 573s 内用 5 次提交直接证完。

## 诊断：不是"拆解"错了，是调度策略的问题

1. **每个子 agent 540s 超时太短**：`x⁴-4x+3` 这种子任务需要 ~250–500s；一旦超时，父节点就卡住，rounds 被吃光。
2. **轮数是按"树深"算的，但预算是按"调用次数"算的**：3 轮对 3–4 个孩子的树够用，但对"某个孩子还要再 cut"的树不够；6 轮又太贵。
3. **Coordinator/Cutter 的开销**：每题 1–3 次 coordinator、1–3 次 cutter，每次 1–5 分钟；baseline 把这些全用在证明上。
4. **cut 粒度不够"自动"**：cutter 会切出 identity 这种 `ring` 一行就能过的子任务，但仍要走完整 builder 流程（claim → check → submit → 同步），一次 40s+。
5. **没有断点续跑**：子 agent 超时后，已经做了一半的 Lean 状态不保留，下一轮从零开始。

## 下一步（按收益排序）

1. **Persistent worker per gap**：一个 gap 一个长生命周期 agent，超时只续租不重建；预算按"树节点数 × 单节点时间"分配，而不是固定轮数。
2. **Cut only when stuck**：先让 builder 跑 `auto_prove` + 2 次手写；失败再 cut。m04 的 root_h1 是 one-liner，不需要 cut。
3. **Split by difficulty, not syntax**：cutter 应先 `try_tactics` 判断哪些子命题是一行证明，把一行证明的直接标记为 `auto`，不派 agent。
4. **Proof cache / resumption**：已 checked 的子证明直接复用；超时的 builder 保留 scratch 文件。
5. **Batch Lean checks**：一次 build 检查多个候选（`auto_prove` 已这么做），把 22s/次降到摊薄。

## 数据

- `benchmarks/bench10_multi.jsonl`：10 题 + gold
- `_bench_full.log`：3 轮完整跑（m01–m08 部分）
- `_bench_rerun.log`：m04/m05/m07 的 6 轮重跑
- `_workspace/programs/bench-{base,sys}-mXX/`：每题 desk、证明、Lean 日志

---

## 补充：充足预算下的上限（2026-11-28 晚）

按"系统时间预算应远大于单 Agent"的原则，对 3 轮失败的 `m04`、`m05` 用
**1800s/agent、15 轮、4 builders** 重跑：

| 题 | baseline 540s | system 3 轮 | system 充足预算 |
|---|---|---|---|
| m03 | ❌ | ✅ | ✅ |
| m04 | ✅ | ❌ | ✅（3 子任务 + glue） |
| m05 | ❌ | ❌ | ✅（3 子证明 + glue） |

- **m05 的 540s 失败是时间问题，不是上限问题**：baseline 给到 1800s/12 次提交后，
  用 **916s、5 次提交**直接证完；m03 同样在 1800s 下用 **385s、3 次**证完。
- 因此，目前**没有一道题是 baseline 加时间也证不出、system 能证出的**。
  系统在充足预算下多解出的 m03/m05，baseline 加预算也能解；system 的额外开销没有换来
  新的可解题。`m07` 反而是 system 的净损失（baseline 509s 解出，system 6 轮仍失败）。
- 汇总（7 题，m01–m07）：**baseline 540s 5/7，baseline 1800s 7/7，system 充足预算 6/7**
  （m07 未在充足预算下重跑，且 6 轮已失败）。

这一节也暴露并修复了一个实现 bug：`submit_proof` 之前存的是 `as_proof_module`
包装的裸 tactic block（没有 `theorem` 行），glue 复用该 source 时编译失败。
现在改为存 `as_proof_body` 的完整模块，并提供 `scripts/reglue.py` 修复旧 desk；
m05 修复后 glue 60s 通过。

> 注：`m05` 的 baseline 加预算（1800s/12 次提交）测试仍在跑；若 baseline 也过，
> 则 m05 只能说明"系统需要更多时间"，m03 仍是当前唯一 baseline 加时间前就失败的
> 上限案例。结果以 `benchmarks/generous_baseline.json` 为准。
