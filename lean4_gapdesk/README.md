# Lean4 Gap Desk — 一个可验证的数学题分解系统（Google ADK + DeepSeek + Lean 4）

这个目录把「把一个高难度数学题拆成 Lean 4 子任务、由多个 Agent 并行推进、每一步都由 Lean 检查器判定」做成一个可运行的系统。它不是对 pequalnp.com 的复刻，而是把它公开的四条机制 —— **Orchestrator / 可验证的 Cut / Task Desk / Red Team** —— 落成一个本地实现，并补上它公开材料里没有详细说明的一环：**自然语言题目 → Lean 命题** 的形式化闸门。

> 环境你已经具备：Python 3.11 + `google-adk 2.14.1` + DeepSeek API，Lean `v4.33.0-rc2` 与一份已编译的 Mathlib（`C:\Users\13115\Documents\数学解题\lean\.lake\packages`，约 8700 个模块，校验时直接复用，不重新编译 Mathlib）。

---

## 1. 它跟 pequalnp 的对应关系

| pequalnp 公开机制 | 本实现 | 不成立/不同的地方 |
|---|---|---|
| Program / Orchestrator 维护研究路线 | `Orchestrator` + `Coordinator` Agent，每轮读 desk 状态、决定 cut / prove / refute | Coordinator 不做数学，只调度 |
| Unit of Work（已定义的 gap） | `Unit`：`gap` id、`statement_name`、Lean 命题、`level`、`points`、`status` |  |
| Desk：任务池、租赁、积分、状态 | `Desk`（`desk.py`）：`claim / claim_next / bind / release / verdict`，`lease` 过期自动回收，`max_held=5`，`points` 计分 | 后端排序就是 `points·(1+level)/(1+attempts)/(1+failures)`，**不是** 智能匹配 |
| 外部 Agent 通过 `next` 领任务 | `python -m lean4_gapdesk.cli desk --program X --who A --next` | 只有领取/释放，没有开放 PR 流程 |
| `cut`：提交 `H1∧…∧Hn → P`，通过后子任务入池 | `submit_cut`：Lean 在**无 sorry 的 statements 环境**里检查归约；通过才注册 2–4 个子 gap | 归约检查比"逻辑上能推出"更强：必须真的能在 Lean 里构造 |
| Red Team 找反例修正命题 | `redteam` Agent + 形式化闸门：`pass / revise / refute`，不通过就不花 Lean 预算 | 反例目前靠 `check_lean` 手写 `¬ P`，没有自动搜索 |
| Builder 形式化并提交 | `builder` Agent：`check_lean` 迭代 → `submit_proof` → Lean 判定 |  |

**没有实现**（避免夸大）：自动从 P vs NP 生成整棵证明树、隐藏的动态优先级模型、LLM 能力匹配、对外 PR/积分结算。

---

## 2. 三个"只有 Lean 能说不"的闸门

整个系统的可信度来自 `lean_check.py`，其它部分都只是调度。每个提交都是**源码文件**，不是一句"我证完了"：

1. **命题闸门**：`Statements.lean` 里只有 `def <name> : Prop := …`。没有证明项、没有 `sorry`，所以它是**无 sorry 环境**。
2. **证明闸门**：Builder 的证明被包进 `Program/Prog/Facility/<id>_Proof.lean`，`lake build` 通过且 `#print axioms` 只含 `propext, Classical.choice, Quot.sound` 才算数。`sorry / admit / native_decide / #eval` 在源码扫描阶段就被拒绝。
3. **归约闸门（cut wall）**：Cutter 提交
   ```lean
   theorem red_<cut> (h1 : H1) (h2 : H2) : P := by …
   ```
   Lean 在**只含 `def` 的**环境里检查它。如果归约偷偷用了 `P` 自己的证明（自证），`#print axioms` 会报 `sorryAx`，直接拒绝；如果某个 `Hi` 就是 `P` 换皮，desk 在注册阶段就拒绝。
4. **glue**：父节点的关闭不是"子节点都 checked"就算，而是再编译一次
   ```lean
   theorem glue_<id> : P := red_<cut> proved_h1 proved_h2
   ```

这套设计让"拆题"变成**可验证的数学归约**，而不是让模型输出一份 Lemma 清单。

---

## 3. 目录

```
lean4_gapdesk/
  config.py        端点/模型/Mathlib 路径（全部可用环境变量覆盖）
  models.py        Program / Unit / CutProposal / Status / 合法状态迁移
  store.py         desk.json 持久化 + 跨进程文件锁 + 原子写
  desk.py          任务池：claim / lease / score / cut 注册 / glue 关闭
  lean_check.py    Lean 唯一裁判：lake build、诊断解析、axiom 审计、禁用 token
  artifacts.py     Lean 源码生成：statements / proof 包装 / red_ 归约 / glue
  deepseek_model.py  ADK BaseLlm 的 DeepSeek 适配（reasoning_content 不进正文）
  runtime.py       desk + Lean 工程 + 工具闭包
  tools.py         5 个角色的工具集与系统提示
  agents.py        ADK LlmAgent 构造 + 并发任务队列
  orchestrator.py  形式化 → 红队闸门 → 工作轮次 → glue
  cli.py           ingest / run / show / export / desk
test_gapdesk.py    10 个不依赖 LLM 的测试（含真实 Lean 校验）
datasets/          warmup 题（自带，不依赖联网）
scripts/           探针脚本（Lean 计时等）
```

运行产物全部落在 `_workspace/programs/<slug>/`：

```
desk.json                 任务池 + 事件流（人可读，可 git diff）
lean/                     Lake 工程（共享已编译的 Mathlib）
  Program/Prog/Statements.lean        全部命题（只有 def，一个 Program 命名空间）
  Program/Prog/Facility/<gap>_Proof.lean   每个证明的独立可编译模块
  Program/Prog/Facility/<cut>_Cut.lean     每个归约的独立可编译模块
  Program/Prog/Facility/<cut>_Hyps.lean    归约检查用的假设命题
  Program/Prog/Facility/<gap>_Glue.lean    父命题的装配证明
  Program/Prog/Check.lean                  当前检查的入口
logs/run-*.log            逐轮日志
logs/lean/*.log           每次 lake build 的原始输出（审计用）
logs/llm-trace.jsonl      每次模型调用的消息与工具名
logs/rounds/round-XX.json 每轮 plan 与派发结果
report.json               最终报告
artifact/                 仅当根定理通过时导出
```

---

## 4. 快速开始

```powershell
cd C:\Users\13115\Documents\ai解决数学题

# 0) 不依赖 LLM 的端到端验证：命题闸门 → cut → 两个子证明 → glue
python scripts/golden_path.py

# 1) 从本地题库建一个 program
python -m lean4_gapdesk.cli ingest --dataset datasets/warmups.jsonl --index 3 --slug demo-two-lemma

# 2) 形式化 + 红队闸门 + 切割/证明循环
python -m lean4_gapdesk.cli run --program demo-two-lemma --rounds 4 --budget 16 `
    --builders 2 --cutters 1 --strategy cut-first

# 3) 看任务树与事件
python -m lean4_gapdesk.cli show --program demo-two-lemma --events 20

# 4) 跑测试（先跳过 Lean 会秒过；不设 DQ_SKIP_LEAN 会真编译）
$env:DQ_SKIP_LEAN="1"; python test_gapdesk.py
```

本地高难度题（`math-contests-2026/hard_problems.jsonl`，35 题，IMO P3/P6 难度）：

```powershell
python -m lean4_gapdesk.cli ingest --dataset math-contests-2026/hard_problems.jsonl --index 1 --slug china-tst-2026-3
python -m lean4_gapdesk.cli run --program china-tst-2026-3 --rounds 4 --budget 16 --strategy cut-first
```

外部 Agent 领取任务（等价于 `join.txt` 的 `next`）：

```powershell
python -m lean4_gapdesk.cli desk --program demo-three-square --who agent-7 --next
python -m lean4_gapdesk.cli desk --program demo-three-square --who agent-7 --hold
python -m lean4_gapdesk.cli desk --program demo-three-square --who agent-7 --release root --reason "stuck on case split"
```

---

## 5. 配置

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `DQ_API_BASE` | `https://api.deepseek.com` | OpenAI 兼容端点 |
| `DQ_API_KEY` / `DEEPSEEK_API_KEY` / `deepseek` | 读环境或 `~/.dsh/.credentials.yaml` | 密钥 |
| `DQ_MODEL_FAST` | `deepseek-flash` | Builder / Coordinator |
| `DQ_MODEL_STRONG` | `deepseek-v4-pro` | Formalizer / Red Team / Cutter |
| `DQ_EFFORT` | `high` | DeepSeek reasoning effort |
| `DQ_MAX_OUTPUT_TOKENS` | `32000` | 单次调用输出上限（**推理 token 也算在内**；难题建议 48000） |
| `DQ_MAX_CUT_REJECTIONS` | `3` | 同一个 gap 允许被拒绝的 cut 次数 |
| `DQ_MAX_ATTEMPTS` | `6` | 同一个 gap 的领取/失败预算 |
| `DQ_MATHLIB_PACKAGES` | `~\Documents\数学解题\lean\.lake\packages` | 已编译 Mathlib |
| `DQ_LEAN_TIMEOUT` | `600` | 单次 `lake build` 超时（秒） |

> **重要**：DeepSeek 的 `reasoning_tokens` 计入 `max_tokens`。如果输出上限太小，模型会把预算全花在推理上，返回空内容、不调用工具——表现为"Agent 什么都不做"。难题上把 `DQ_MAX_OUTPUT_TOKENS` 提到 48000 后，Formalizer 和 Red Team 才稳定工作。

**首次构建成本**：新 program 的第一次 `lake build` 约 50 秒（Mathlib 的 8700 个模块已缓存，不重编）；此后**没改 `Statements.lean` 时**一次证明/归约检查约 7–30 秒（`lake build` 有约 7 秒固定开销），改一次命题约 20–50 秒。

---

## 5. 已验证的东西

`scripts/golden_path.py` 不调用任何 LLM，只用 desk + Lean，跑通并断言：

```
[1/5] statement gate: pass (51s)      # def target_theorem 编译通过
[2/5] cut wall: pass (78s)            # (H1) (H2) → target 在无 sorry 环境编译
[3/5] cut registered: root -> [h1, h2]
[4/5] root_h1 proved (99s)            # axioms = [propext, Classical.choice, Quot.sound]
[4/5] root_h2 proved (73s)
[5/5] glue: pass (70s) -> root is checked
```

- 命题/证明/归约/装配四处都由真实 `lake build` 判定，日志在 `_workspace/programs/golden-two-lemma/logs/lean/`。
- `test_gapdesk.py`：10 个单元测试，覆盖状态机、租约、计分、cut 拒绝（假设即结论）、禁用 token、axiom 审计，其中 2 个会真编译 Lean。
- **真实智能体运行**：`demo-final2`（`x + y ≤ x² + y² + 1`）跑到 `root_verified: true`：
  Formalizer → Red Team 一次通过闸门，Builder 在 13 次 Lean 拒绝后第 14 次通过
  （`lean_checks: 26`，`lean_seconds: 384`）。`demo-three-square`（`a+b+c=3 → a²+b²+c²≥3`）
  上也复现过 `root_verified: true`。细节与失败面见 `DEMO.md`。
- **本地高难度题（deepseek-flash 全流程）**：`China TST 2026 第 3 题` 被形式化并通过红队；
  Cutter 做出**两层、两次 Lean 验证的 cut**（`root → 3 个子任务`，`root_h2 → 2 个孙任务`），
  Builder 分别领取；但 6 次子证明全被 Lean 拒绝，根定理未验证。
  完整实验记录见 [HARD_RUN.md](HARD_RUN.md)。

---

## 6. 这个实现的诚实边界

- **证明搜索能力 = 底层模型 + Mathlib 自动化的能力**。系统保证不产生"假证明"，不保证能证出 IMO P3。证不出来时它会诚实返回 `blocked` 并记下失败路线，这是给下一轮/下一个 Agent 的信息。
- **形式化闸门是第一道难关**。自然语言 → `def … : Prop` 往往比证明本身更容易"掉条件"；所以 Red Team 闸门不可省。
- **Cutter 是目前最弱的一环**：它提出的数学分解通常合理，但把 `H1 → … → P` 写成 Lean tactic block 时容易出语法/作用域错误。Warm-up 题上我观察到的实际失败是 `introN`（在错误 goal 上 intro）与 `unfold` 后块结构破坏。修复方向是实现"交互式 goal state"（在 Lean 里把 goal 作为结构化对象喂给 Cutter），而不是让它盲写整段证明。
- **对抗性 `cut`**：目前只拦"假设即结论"和"归约里引用结论"，没有拦"把原题换个等价说法当假设"。后者需要更强的一致性检查（例如只允许子命题的抽象复杂度严格下降），是下一步。
- **没有实现外部 PR/积分经济**；`points` 只用于本地调度排序。
- **deepseek-v4-pro 不支持图像输入**；本流程只用文本。
- **网络抖动的处理**：模型调用现在把 `APIConnectionError` 收敛成一次"MODEL CALL FAILED"的回合，而不是炸掉整个 run；但单次 run 仍是单进程，进程被杀就会丢 `asyncio` 任务。

---

## 7. 设计上值得复用的四点

1. **命题不可变 + 无 sorry 环境**：让 cut 检查有真正的证明论含义，而不是让模型自说自话。
2. **`cut` 是一等公民**：`submit_cut` 与 `submit_proof` 走同一套 Lean 闸门，所以"拆题"本身也需要被证明。
3. **Desk 是唯一状态**：Agent 只能改 desk（通过工具），不能互相改文件，租约防止重复劳动，事件流可审计。
4. **Red Team 在花钱之前**：命题闸门不过，直接停止，不浪费 Lean 预算——这是"猜想 → 反例 → 修正命题 → 再入队"循环的工程化版本。
