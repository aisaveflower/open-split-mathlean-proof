# 本地高难度题实测：deepseek-flash 全流程

**题目**：`math-contests-2026/hard_problems.jsonl` 第 1 题（China TST 2026 第 3 题，IMO P3/P6 难度）

> 设整数 `n > k > 1`，`z_i` 为模不超过 1 的复数。证明
> `|C(n,k) − Σ_{|I|=k} Π_{i∈I} z_i| ≤ C(n−1,k−1)·|n − Σ z_i|`，并求等号条件。

**配置**：所有角色都用本地 env 的 `deepseek-flash`；`DQ_MAX_OUTPUT_TOKENS=48000`；
`rounds=5, budget=22, builders=3, cutters=1`；Lean 4.33 + 已编译 Mathlib。

```powershell
$env:DQ_MODEL_FAST="deepseek-flash"; $env:DQ_MODEL_STRONG="deepseek-flash"
$env:DQ_MAX_OUTPUT_TOKENS="48000"; $env:DQ_MAX_CUT_REJECTIONS="3"; $env:DQ_MAX_ATTEMPTS="6"
python scripts/hard_run.py --index 1 --slug hard-china-tst-flash --rounds 5 --budget 22 --builders 3 --cutters 1
```

---

## 结果总览

| 阶段 | 结果 | Lean 证据 |
|---|---|---|
| 自然语言 → Lean 命题 | **成功**，包含不等式 + 等号条件两个 clause | `lake build ...Statements` exit 0，日志 `logs/lean/stmt-*` |
| 红队闸门（读全部 clause、逐条核对） | **pass** | 红队 `record_review` + JSON verdict，理由："both the inequality and the iff equality condition" |
| Cut 1：`root` → 3 个子任务 | **成功，Lean 验证归约** | `cut-0a1ca551`，`#print axioms` 只有标准三条 |
| Cut 2：`root_h2` → 2 个孙任务 | **成功，Lean 验证归约** | `cut-7dba14fe` |
| 子代理领取 | **成功**，不同 actor 各自持有不同 gap | desk 事件：`builder_6→root_h1`、`builder_7→root_h2`、`builder_8→root_h3` |
| 子任务证明 | **失败**（6 次 builder 尝试，全部被 Lean 拒绝） | 65 次真实 `lake build`，819 秒 |
| 根定理 | **未验证**（`root_status: open`） | `report.json: root_verified=false` |

最终证明树（`report.json` 摘录）：

```
root                              [open]    target_theorem
├── root_h1  (不等式)              [claimed] root_h1
├── root_h2  (等号 ⇒ 至多一个 z_i≠1) [open]    root_h2
│   ├── root_h2_h1 (|n−Σz|=0 ⇒ 全 1) [blocked] root_h2_h1
│   └── root_h2_h2 (|n−Σz|≠0 情形)   [open]    root_h2_h2
└── root_h3  (至多一个 z_i≠1 ⇒ 等号) [claimed] root_h3
```

两次 cut 的 `red_*` 归约都在**无 sorry 的 statements 环境**里编译通过，这是"分解本身被 Lean 验证"，
而不是模型口头说"应该拆成这些"。

---

## 这回答了什么

**能分解成多个 Lean 任务吗？——能。**
Cutter 在 227 秒内把根定理拆成 3 个独立子命题（不等式 / 等号方向 1 / 等号方向 2），
归约 `(h1 : H1) (h2 : H2) (h3 : H3) → root` 由 Lean 编译通过；随后又把 `root_h2`
继续拆成 2 个孙命题，同样通过。**两层分解、两次 Lean 验证。**

**能分配子代理领取吗？——能。**
第 2 轮 Coordinator 派发 3 个 Builder，desk 分别给 `builder_6/7/8` 发了租约和任务卡
（精确 statement、文件、imports、失败路线）。第 5 轮又给两个孙任务派了
`builder_14/15`。租约、`max_held`、孤儿租约回收都实际跑过。

**最终 Lean 验证解决了吗？——没有。**
6 次 builder 尝试全部被 Lean 拒绝；`root_h1`（核心不等式）、`root_h3`（等号构造）
和两个孙任务都没证出来。系统没有伪造：`root_verified=false`，`phase=work`，
失败原因写在 `desk.json` 的 `failures`/`dead` 里。

**那这套机器的"闭环"存在吗？——存在，只是需要可证的子任务。**
`scripts/golden_path.py`（无 LLM）把 `x+y ≤ x²+y²+1` 拆成两个子命题、分别证明、
再 `glue` 装配，根定理 `checked`；`demo-final2` 用 flash 把一道 warm-up 从形式化一路证到
`root_verified: true`。也就是说：**分解/领取/验证/装配的机制是通的；瓶颈在
flash 对高难子命题的证明能力，而不是流水线本身。**

---

## 失败点定位（可复现）

1. **`DQ_MAX_OUTPUT_TOKENS` 太小会"假死"**：DeepSeek 的 reasoning tokens 计入
   `max_tokens`。16k 时 Formalizer/Red Team 会把 16000 全用在推理上，返回空内容、
   不调用工具；表现为"Agent 什么都不做"。48k 后两者都稳定工作。
2. **子任务太难**：`root_h1` 是原题的核心不等式，`root_h3` 需要
   `powersetCard` 求和与组合恒等式；flash 的 `nlinarith`/`simp`/`aesop` 组合和
   手写证明都没过。这不是"提示词没写好"，而是证明搜索能力不足。
3. **Builder 的失败是诚实的**：每次 `submit_proof` 都真的跑了 `lake build`，
   被拒绝后 desk 记录 failure，6 次后 `blocked`；没有 `sorry` 进过
   `Statements`/最终证明。

---

## 结论

- **分解 + 分配 + 验证分解：可以，已用真实 Lean 证明。**
- **高难定理的最终证明：deepseek-flash 目前不行**，需要更强的证明模型，
  或把高难子命题继续人工/更强模型拆到 `nlinarith` 能解决的程度。
- 这套系统的价值在于：**它不会把"没证出来"伪装成"证出来了"**，并且把失败
  定位到具体 gap、具体 tactic、具体 Lean 报错。
