# 研究内核 + Profile 适配 + 投影：aistock 后端架构定位总纲

> 日期：2026-11-28
> 状态：**历史设计稿（brain_v4 新架构路线已放弃）**。当前路线是在原链基础上渐进修改；现行规范见 `2026-11-30-team-integration-spec.md`，现状总纲见 `audit/2026-11-30-architecture-audit.md`。本文只作历史参考。
> 前置文档：`docs/archive/2026-11/specs/2026-11-28-expert-analysis-methodology-exploration.md`（方法论探索稿）
> 关联文档：
> - V4 完整设计：`aistock-agent-py/docs/archive/2026-11/brain-v4/smart-brain-v4-design.md`
> - V4 落地记录：`aistock-agent-py/docs/archive/2026-11/brain-v4/packets/`（28 个执行包）
> - V4 代码实现：`aistock-agent-py/src/aistock_agent/brain_v4/`（10,412 行）
> - 当前各 worker 实现：morning/review/event/stock/sector/wind_leader/hot_burst/broadcast/alert/iterate/rhythm_master

---

## 0. 一句话定位（大白话）

> 这个系统不是一个"输入股票代码出评级"的单一引擎，而是一个**虚拟投研部**。
>
> 投研部里面有一个**共享的研究内核**——它像资深分析师那样收集事实、形成竞争假设、找反证、允许回改判断、最后由一个单写者裁决出结论。这个内核不关心你是早报还是对话还是播报，它只关心"这个问题该怎么研究、用什么方法、形成什么假设、找到什么反证、得出什么判断"。
>
> 投研部外面套着多个**播报窗口**——早报窗口、对话窗口、风口窗口、语音窗口、提醒窗口。每个窗口定义自己的触发方式（定时/对话/事件）、时间预算（分钟级/秒级）、输出格式（长文/卡片/语音脚本/通知）、消费渠道（推送/对话/专题/播报）、风险保障级别。
>
> 同一个研究内核产出的判断，会根据你从哪个窗口要，被**投影**成不同形态——早报窗口看到的是长文+基准/乐观/悲观情景，对话窗口看到的是结构化卡片+关键证据+失效条件，语音窗口听到的是双人讨论脚本，提醒窗口收到的是一句话+触发条件。
>
> 方法库、事实层、验证学习这些重型能力**只建一次，所有窗口共享**。但每个窗口的输出格式、时间预算、风险保障是独立的，互不干扰。简单窗口（提醒）只走 evidence→判断→投影 三步；复杂窗口（早报/复盘）才走全套 问题定义→方法选择→研究→反证→单写者→输出→验证。
>
> 大部分窗口走**静态路由**（早报永远用市场溯源方法，复盘永远用验证方法），只有用户对话问了新问题类型时才让 LLM 动态选方法。

---

## 1. 为什么是这个定位

### 1.1 当前系统的特殊性

aistock 和参考项目 TradingAgents 的定位根本不同：

| 维度 | TradingAgents | aistock |
|------|---------------|---------|
| 触发方式 | 单一（输入股票+日期） | 多触发（定时/对话/事件驱动） |
| 输出形态 | 单一（五档评级） | 多形态（长文/卡片/语音脚本/通知） |
| 消费渠道 | 单一（CLI/Python 返回） | 多渠道（App 推送/网页/对话/语音/通知） |
| 延迟要求 | 统一（可深度） | 分层（秒级对话 vs 分钟级深度） |
| 时间预算 | 统一 | 分层（提醒秒级 vs 早报分钟级 vs 复盘可深度） |

TradingAgents 的"分析师→辩论→交易员→风控"单链路设计适合它的定位，但不能照搬到 aistock——因为 aistock 的提醒窗口不可能跑全套辩论，对话窗口也不能让用户等几分钟。

### 1.2 当前触发与消费场景梳理

| 触发方式 | Worker | 延迟要求 | 输出形态 | 消费渠道 |
|---------|--------|---------|---------|---------|
| 定时（scheduler） | morning/midday/review/broadcast/rhythm_master | 分钟级可深度 | 长文+情景+播报脚本 | App 推送+网页+语音 |
| 用户对话（HTTP） | stock/sector | 秒级响应 | 结构化卡片+关键证据 | 对话气泡+详情页 |
| 事件驱动（盘中异动） | hot_burst/alert | 秒级响应 | 一句话+触发条件 | 推送通知 |
| 定时深度（盘后） | wind_leader/iterate | 分钟级可深度 | 专题页+复盘报告 | 网页+沉淀 |

这意味着：
- 同一个研究内核不能只产出一种形态
- 同一个方法库不能只服务一种延迟
- 同一个事实层要被多个 profile 共享

### 1.3 工程先例支撑

**DSA 框架**（Evidence-Aware LLM-Agent Orchestration for Multi-Market Stock Research）已验证"共享 evidence + model-routing，profile 特化输出验证"的路径：

- 链路：evidence acquisition → structured context construction → model-routed analysis → optional role and Strategy Skill reasoning → report generation
- **两个 profile（Default Report + Agentic）共享 evidence 和 model-routing，但 profile-specific 输出验证和风险保障**
- **15 个 bundled Strategy Skills**——方法库的工程实现
- **signal-eligibility partition**——方法输出进入综合前的资格门禁
- **disagreement 显式供应给 decision agent + conservative risk override**——分歧交给单写者 + 保守风险覆盖

**FinResearch（MS-Agent）** 也证明了 Orchestrator/Searcher/Collector/Analyst/Aggregator 五个专用 agent DAG 协同可行，且"遵循 MECE、SWOT、金字塔原理等方法论，逐章生成并跨章节一致性校验"。

**多 Agent 协调工程原则**（搜索资料共识）：
- 主流程静态路由保底 + 边缘 LLM 动态兜底
- 每增加一层协调机制，都必须对应一个明确瓶颈
- 多智能体系统最容易犯的错误是过度设计
- 演化路径：先验证单 Agent 是否足够 → 需要质量控制引入 Generator-Verifier → 上下文过大或可拆引入 Orchestrator-Subagent

---

## 2. 三层架构

```
共享研究内核层（只建一次）
  ├─ 事实层（event_scrape，已有）
  ├─ 方法库（Strategy Skills，待建）
  ├─ 研究循环（假设→取证→反证→回改→单写者，待建）
  └─ 验证学习（iterate sandbox，已有，需扩展错误分类）

Profile 适配层（每个 profile 独立定义，保留现有 worker 链路）
  ├─ 触发方式（定时/对话/事件）
  ├─ 时间预算（分钟级/秒级）
  ├─ 方法路由（静态预设 vs 动态选择）
  ├─ signal-eligibility partition（哪些方法输出有资格进入综合）
  └─ 风险保障级别（轻/重）

投影层（同一个判断 → 多形态输出）
  ├─ 长文+情景（早报/复盘）
  ├─ 结构化卡片+证据（对话）
  ├─ 语音脚本（播报）
  └─ 通知+触发条件（提醒）
```

### 2.1 共享研究内核层

这一层是所有 profile 共享的，只建一次。

**事实层（已有基础）**：
- event_scrape 中台（content_hash 去重、A/B/C/D 分级、scope/origin 双维度）
- Node.js `/internal/*` 数据反代 + yfinance 境外 + Tavily 全网搜索
- 待补：按需自由搜索工具（让 agent 根据推理需要自己生成搜索词去全网搜）+ 知识缺口检测

**方法库（待建）**：
- 方法卡（method_id / 适用问题 / 不适用问题 / 研究步骤 / 证据要求 / 反证条件 / 停止条件 / 输出结构 / 失败案例 / 评测案例 / 版本）
- 分四层：通用分析方法 / 市场状态和行为方法 / 特定问题方法 / 过程和质量方法
- 优先建设的 5 个特定问题方法：
  1. 市场追因（六因子是其中的归因投影，不是固定表格）
  2. 基本面与市场行为强烈冲突
  3. 重大政策或事件传导
  4. 估值与预期差
  5. 红队、反证和高置信度审查
- **长远眼光 / 预见**（2026-11-28 老师补充）不是 review 的方法卡，而是**独立的预见 agent**（复用/改造现有 prediction，多轮 ReAct 自由选工具）。它可参考一张 `regime_perspective` 方法卡（趋势 vs 暂时 + 回归/观望），但判断由 LLM 自由发挥，**不填固定字段**

**研究循环（待建，含研究/议事分离）**：
```
研究循环（负责"找到足够证据"）
  问题定义（判断问题类型/时间周期/适合单人还是协作）
    → 方法选择（静态路由为主，边缘动态选择）
    → 研究（按方法指引，形成竞争假设，按需搜索补证，允许自检回改）
    → 充分性审查（证据够不够，Gap / Revise / Stop）
议事循环（负责"多解释间形成可审计决定"，分档位按需触发）
    → 协作路由（档位 0 不协作 / 1 单人+反证 / 2 轻量协作 / 3 红队，确定性按冲突+影响度升档）
    → 默认单人+反证；竞争假设接近才升轻量协作，高影响才升红队
裁决（单写者）
    → judgment_writer 单写最终判断（方法/席位只产生中间产物）
    → 保守风险覆盖（裁决后的强制风险检查）
```
关键：研究循环和议事循环**不能合成一个自由对话节点**（V4 §2.4）。简单 profile 只走研究循环，深度 profile 才进议事循环。

**四层循环（V4 §2.10，独立计数器与预算）**：
- Analyst Inner Loop（单个分析师拆题取证，2-6 步）
- Research Refinement Loop（围绕 Gap 补证/修改假设/局部回改，1-5 轮）
- Deliberation Refinement Loop（分析师观点相互影响、交叉质询，0-3 轮）
- Verification Learning Loop（用真实结果改方法，跨 run，离线）

**验证学习（已有，需扩展成闭环）**：
- iterate sandbox（回放 + 变体 + 评分）——已有，但缺"错误分类"和"方法晋级"
- attribution_feedback（溯源弱反馈 observe 模式）——已有
- 待补：错误标签（direction_wrong/cause_wrong/overconfidence 等，吸收 V4 §10.2）
- 待补：验证学习闭环（Judgment → 到期验证 → ErrorTags → MethodCandidate → 回放 A/B 晋级，吸收 V4 §10）
- 待补：六类记忆（FACT/CLAIM/JUDGMENT/CASE/METHOD/GOV，吸收 V4 §10.1）

### 2.2 Profile 适配层（保留现有 worker）

这一层是每个 profile 独立定义的，**现有 worker 链路保留**。

现有 worker 已经打磨几个月的资产：
- 各自的 prompt 工程
- 各自的工具调用逻辑
- 各自的 ReAct 循环
- 各自的输出格式
- 各自的 state 字段

这些是 Profile 适配层的核心资产，**不丢弃**。

Profile 分类（按复杂度分层）：

**深度 Profile**（走全套研究循环）：
- morning / midday / review（定时深度）
- wind_leader / iterate（盘后深度）

**中度 Profile**（走 ReAct + 轻量反证检查，不走多轮辩论）：
- stock / sector（对话，秒级响应但需要结构化判断）
- event（事件分析）

**轻量 Profile**（只走 evidence→判断→投影）：
- hot_burst / alert（秒级响应）
- broadcast（语音脚本，复用其他 profile 判断）
- rhythm_master（节奏判断）

### 2.3 投影层

同一个判断 → 多形态输出。现有双层输出 schema（display_report + podcast_brief）已经是投影层的雏形，保留。

待补：
- 情景+失效条件+观察项的结构化字段（不只是单点结论+风险提示）
- 事实/解释/假设/判断四层显式分离在输出中的体现

---

## 3. 是否需要重构架构

### 3.1 结论：不需要推倒重来，做"抽离共享层 + 在 worker 链路里插入新增节点"

现有 worker 链路是 Profile 适配层资产，保留。要做的是：
1. **保留**：现有所有 worker 的 ReAct 链路、prompt、工具调用、输出格式
2. **抽离**：把 worker 里重复的事实获取逻辑、event_scrape 调用抽到共享事实层（部分已有）
3. **新增**：方法库、研究循环节点（debate_gate / judgment_writer / method_selector / problem_definer）——新增节点，不改 worker 内部
4. **接入**：在现有 worker 链路里"插入"新节点，而不是替换 worker

### 3.2 改造前后对比

**改造前（当前）**：
```
worker: supervisor → intent → worker.run() → ReAct+tools → 双层输出 → DB
```

**改造后**：
```
worker: supervisor → intent →
  [共享] problem_definer（轻量，profile 特化）→
  [共享] method_selector（静态路由为主）→
  [Profile 保留] worker 现有 ReAct 链路（带方法卡上下文增强）→
  [新增] debate_gate（竞争假设+反证，仅深度 profile）→
  [新增] judgment_writer（单写者裁决，仅深度 profile）→
  [新增] risk_override（保守风险覆盖，按 profile 级别）→
  [Profile 保留] 现有双层输出格式 →
  [共享] DB+iterate
```

关键：
- worker 现有的 ReAct 链路**不丢**，只是被"方法卡上下文"增强
- worker 现有的输出格式**不丢**，只是输入从"worker 自己写最终结论"变成"judgment_writer 裁决后投影"
- 简单 profile（alert/hot_burst）只走 worker 现有链路 + 投影，不插 debate_gate/judgment_writer
- 深度 profile（morning/review）才插 debate_gate/judgment_writer

### 3.3 重构会发生什么变化（逐项）

**变化1：state schema 分层**
- 当前：`analysis_reports: dict[str, str]`（flat）
- 改造后：分 FactLayer / HypothesisLayer / JudgmentLayer 三层
- worker 只能写 FactLayer 和 HypothesisLayer，judgment_writer 才能写 JudgmentLayer
- 影响：需要 state schema 迁移，但可渐进——新字段加上去，旧字段保留兼容期

**变化2：worker 调用方式**
- 当前：worker 自己写最终结论
- 改造后：worker 产出"假设+证据"，judgment_writer 裁决最终结论
- 影响：worker 的 prompt 要调整——从"写报告"变成"写假设+证据"。但 worker 的工具调用、ReAct 循环不变

**变化3：新增节点**
- problem_definer（问题定义，轻量）
- method_selector（方法选择，静态路由为主）
- debate_gate（竞争假设+反证，仅深度 profile）
- judgment_writer（单写者裁决，仅深度 profile）
- risk_override（保守风险覆盖，按 profile 级别）
- 影响：graph 里新增节点和边，但不删除现有节点

**变化4：新增方法库目录**
- `prompts/methods/` 下放方法卡（YAML 定义）
- 每张卡：适用边界 / 研究步骤 / 反证条件 / 停止条件 / 输出结构
- 影响：新增目录和文件，不影响现有代码

**变化5：iterate 扩展**
- 当前：snapshot_builder 做 4 维偏差（方向/幅度/板块/驱动）
- 改造后：扩展错误分类十类 + 方法 A/B 回放
- 影响：iterate/evaluator.py 扩展，不推倒

**变化6：投影层显式化**
- 当前：双层输出在 worker 内部生成
- 改造后：judgment_writer 裁决后，投影节点按 profile 格式投影
- 影响：现有 display_report + podcast_brief schema 保留，但生成位置从 worker 内部后移到投影节点

**变化7：按需自由搜索 + 知识缺口检测**
- 当前：worker 调预定义查询工具
- 改造后：增加自由搜索工具（Tavily 全网）+ worker prompt 里要求识别知识缺口
- 影响：工具层增强，worker prompt 加一段

### 3.4 不变的部分

- Node.js / Python 双层服务边界（Python 推理 + Node.js 数据）——不变
- supervisor 意图路由——不变
- 现有 worker 的 ReAct 循环、工具调用、prompt 工程核心——不变
- 双层输出 schema 2.0（display_report + podcast_brief）——不变
- scheduler 时间窗（08:50/09:00/12:30/15:30/...）——不变
- event_scrape 中台、event_store、event_scoring——不变
- iterate sandbox worktree A/B 机制——不变
- structlog + MetricsCollector + LangSmith 可观测性——不变

---

## 4. 演化路径（P0-P4）

> 主线（详细改动点见第 7.9 节和各阶段执行 spec）。吸收 V4 精华后，协作层和验证学习闭环从次要项提为主线。

### P0：review.py 增强（已完成 ✅）
竞争假设（custom 槽 + 不强迫填满）+ debate_gate（反证）+ judgment_writer（单写者）+ risk_override + feature flag。只动 review 一个 worker。

### P1：方法库 + 共享逻辑 + 研究内核骨架（已完成 ✅）
方法卡 + method_selector + problem_definer + state 分层 + 抽离双层输出 + morning gap_search。

### P2：扩展到其他深度 profile + 错误分类
- event 轻量 C→C+：传导链反证 + 单写者裁决（适配"传导链"而非 review 的"候选"）
- iterate 接入错误标签（direction_wrong/cause_wrong/overconfidence，吸收 V4 §10.2）
- attribution_feedback 打通数据流
- **morning 不做 debate_gate**：长文总览无竞争假设结构，深度靠方法卡 + 按需搜索（已做）

### P3：协作层（分档位）

把 review 的单次 debate_gate 升级为分档位协作（按冲突+影响度升档，默认低档）：
- 复用 `brain_v4/analysts/kernel.py` 的 `run_analyst`（真 LLM 执行器）
- 档位 0 不协作（轻量功能秒级）/ 1 单人+反证（默认）/ 2 轻量协作（confidence 差 < 阈值 spawn 1-2 并行 analyst）/ 3 红队（高影响/高置信）
- 默认档位 1（P0 已做），高冲突才升 2/3，不搞 TradingAgents 式的"每次都跑多角色议会"

### P4：验证学习闭环（系统迭代 agent，吸收 V4 §10）
把 iterate 从"prompt 优化器"升级为"方法学习闭环"：
- Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → 回放 A/B 晋级 → 发布 method_version
- 六类记忆（FACT/CLAIM/JUDGMENT/CASE/METHOD/GOV）
- 方法卡成为 MethodCandidate，iterate 的回放/评分基础设施复用
- brain_v4 剩余模块（contracts/controller/deliberation/verification）迁移收尾 + 归档

---

## 5. 风险与边界

### 5.1 不要做的事

- 不推倒现有 worker 重写
- 不让每个 profile 都跑全套 7 阶段（简单 profile 走轻量路径）
- 不让方法库变成第二套研究流程（方法只产生中间产物，不直接写最终结论）
- 不让某一位专家/流派/阶段市场环境支配方法库
- 不在线自动改方法版本（方法改进必须离线 A/B 后发布）
- 不通过多数投票消除方法冲突（保留多时间周期结论）

### 5.2 主要风险

1. **过度设计**：最容易犯的错。每加一层协调机制必须对应明确瓶颈。
2. **方法库泛滥**：一次研究最多三类方法（主+辅+质量）。
3. **专家方法隐性知识难提取**：必须区分作者案例结论和反复使用的研究过程。
4. **幸存者偏差**：方法库必须加入失败案例和不适用案例。
5. **state schema 迁移**：新字段加上去，旧字段保留兼容期，渐进迁移。

### 5.3 成功标准

不以"报告更长"或"专家术语更多"为标准，而以以下结果为标准：
- 能提出更少但更有区分力的假设
- 能发现旧链遗漏的关键变量
- 能更早发现时间顺序错误
- 能区分主因、触发因素和放大器
- 能在反证出现时局部修订，而不是整篇重写
- 能更准确识别证据不足和方法不适用
- 在冻结案例上提高判断过程质量，且没有明显增加不可接受的成本和延迟

---

## 6. 参考材料

### 6.1 工程先例

- **DSA**（Evidence-Aware LLM-Agent Orchestration for Multi-Market Stock Research）：共享 evidence + model-routing，profile 特化输出验证，15 个 Strategy Skills，signal-eligibility partition，conservative risk override
- **FinResearch**（MS-Agent）：Orchestrator/Searcher/Collector/Analyst/Aggregator DAG，MECE/SWOT/金字塔原理方法论驱动
- **TradingAgents**：分析师团队→多空辩论→交易员→风控三方辩论→资金经理，五阶段流水线，反思记忆
- **Hive 多入口点 Agent 架构**：Webhook/定时器/前端会话多入口共享主会话，isolation_level shared/isolated

### 6.2 方法论来源

- **ACH（Analysis of Competing Hypotheses）**：CIA Heuer 八步，以证伪而非证实方式推进，假设×证据矩阵，诊断性证据
- **Howard Marks 第二层思维**：市场已经相信什么？在哪里是错的？KSINQ 三重视角操作化（基本面/风险/市场结构），成文前定义证伪标准
- **冯柳三个研究着力点**：产品研究/格局研究/股价阶段分析；研究三层次（同步理解→超越深度→找相反点）
- **机构老研究员打分框架**：生意好不好/经营稳不稳/价格划不划算/情绪热度，自洽的打分框架比记住方法更重要
- **吴圣涛成长投资**：前瞻研究+持续验证，自上而下+自下而上相互补充

### 6.3 多 Agent 协调工程原则

- 主流程静态路由保底 + 边缘 LLM 动态兜底
- 五种编排模式：Supervisor/Handoff/Scatter-Gather/Pipeline/Blackboard，组合架构是生产系统常态
- 每增加一层协调机制必须对应明确瓶颈
- 演化路径：单 Agent → Generator-Verifier → Orchestrator-Subagent
- 共享状态用 LangGraph（依赖明确流水线），消息总线用 Message Bus（独立并行解耦）

---

## 7. 与 V4 的关系及合并路径

### 7.1 V4 现状（截至 2026-11-28）

V4（`aistock-agent-py/src/aistock_agent/brain_v4/`）不是空壳设计，而是已经有实质落地的平行实现：

- **代码量**：10,412 行（比现有 workers/ 的 7,851 行还大）
- **目录结构**：contracts / controller / deliberation / analysts / events / features / verification / tools / graph / runtime
- **28 个执行包（packets）**：记录落地过程中解决的真实工程问题
- **真实 LLM 跑通**：market_trace 的 live run 可跑，真实 token 消耗、可审计
- **未启动**：影子模式，不影响线上产品

### 7.2 V4 已解决的关键工程问题（packets 提炼）

V4 落地过程中踩过并解决的坑，在渐进路径里同样会遇到，必须留档参考：

| Packet | 问题 | 解决方案 | 对渐进路径的意义 |
|--------|------|---------|----------------|
| P12 token-budget | 真实运行 token 消耗 7 倍超预算（228k vs 32k），usage 计数没工作 | 真实 usage callback + 工具结果结构化压缩 + thinking 终局推理 | worker 接入 debate_gate 后 token 预算必须真实计数 |
| P27 on-demand-news-search | 分析师按需搜索关键词（用户核心诉求） | 预取新闻 TopN + 分析师写 `requested_gaps` → `gap_search` 节点执行 `news_search`，结果逐条入账为 `ev_search_*` | **直接可复用**，这是用户最想要的能力 |
| P28 judgment-narrative | 研判结论是模板句复述假设，不是叙事 | V4Judgment 增 `narrative` 字段，从分析师 claim 组合最终叙事 + thinking 合成输入压缩根治超预算 | judgment_writer 的叙事生成逻辑可参考 |
| P7 solo-analyst | SOLO_DEEP 路径无模型参与（token=0） | solo_node 改 async，有模型时调主分析师 | 单人深研路径的节点实现可参考 |
| P22 seat-budget-floor | 席位预算裁剪导致分析师结论被丢 | 最低可用成本裁剪 + 不丢弃结论 | 多席位协作时的预算分配策略 |
| P18 briefing-frozen-evidence | 证据未冻结，分析师引用不一致 | evidence_sources 声明为图状态通道 + 证据引用对齐冻结 ledger | state 分层的证据管理可参考 |
| P14 analyst-context | 分析师上下文携带原始工具结果大 JSON | 结构化压缩 + 只带必要字段 | worker 接入方法卡后的上下文管理 |
| V4-01 contracts-state | 18 个状态契约的定义 | Hypothesis/EvidenceLedger/CausalGraph/CaseFile 等完整定义 | **直接可复用**为 state schema 分层 |

### 7.3 V4 与本方案的关系

V4 不是对立的参考，而是"可吸收精华的完整设计"。本方案吸收 V4 的精华（研究/议事分离、验证学习闭环、假设版本化回改），保留自己的定位（虚拟投研部 + 渐进路径），并新增 V4 没有的"预见 agent"：

| 维度 | V4 | 本方案（aistock 目标架构） |
|------|-----|-------|
| 设计完整度 | 非常完整，18 契约 + 11 阶段议事 + 4 协作模式 + 9 边界 | P0-P4 + 预见 agent + 分档位协作 + 验证学习闭环 |
| 现有 worker 处理 | 把旧 worker 拆成 tool/skill/adapter/profile，较激进 | **保留** worker 链路，渐进插入节点 |
| 协作 | 默认 9 席位案卷制议会 | **分档位**（0-4 档），默认低档 |
| 预见 | prediction 只做"验证" | **独立预见 agent**（多轮 ReAct 自由搜索）—— V4 没有 |
| 方法论系统 | 弱（提了 METHOD 记忆，没展开方法库设计） | 强（方法卡 8 字段 + 四层分类 + 主辅质量） |
| 按需搜索 | 已实现（P27） | P1 已做 morning gap_search |
| 已有实现 | 有代码落地（10k+ 行），market_trace live run 可跑 | P0/P1 已实现（代码 + 测试绿） |

**结论：不是"V4 是最终目标、本方案向 V4 演化"，而是"吸收 V4 精华 + 保留 aistock 定位 + 新增预见 agent"。两者关系见 7.14 精华吸收清单和 7.10.1 区别对比。**

### 7.4 V4 越做越复杂的根因

V4 越做越复杂的根本原因：**它试图把所有 worker 的分析逻辑都重新实现一遍**（`features/` 下的 briefing/market_trace 试点链，把旧 worker 拆成 tool/skill/adapter/profile），而不是复用现有 worker 几个月打磨的逻辑。

这就是"把 worker 拆开重组会出现更多意料之外的情况"的来源——每个 worker 的分析逻辑都不一样，V4 要为每种逻辑重新实现，复杂度指数级增长。

**但要注意一处纠正**：`analysts/kernel.py` 本身是**通用分析师内核**（`create_agent` + 工具注入 + 结构化输出 + token 预算 + 步数上限），`analysts/profiles.py` 只是席位/工具映射，里面**没有 worker 专属逻辑**。真正"重写 worker"的是 `features/` 试点链，不是 `analysts/`。所以 `analysts/kernel.py` 是协作层最该复用的资产（见 7.14）。

### 7.5 合并方案：开分支 + 嫁接 V4 资产

**决策：停止在 brain_v4 文件夹里作为独立系统继续开发；开新分支，在现有后端基础上做，把 V4 的可复用模块"嫁接"过来。**

V4 的代码不是浪费，它的价值分两类：
1. **可直接复用的设计资产**：contracts / controller / deliberation / verification / tools（gap_search）
2. **不应复用的部分**：analysts/（试图重写 worker 的部分，应该用现有 worker 替代）

迁移映射：

| V4 模块 | 去向 | 处理方式 |
|---------|------|---------|
| `contracts/`（18 个状态契约） | 现有 `state/schema.py` | 直接迁移，作为 state 分层定义 |
| `controller/`（回改/充分性/停止策略） | 现有 graph 新增节点 | 作为 debate_gate / judgment_writer 的实现 |
| `deliberation/`（议事层） | 现有 `agents/deliberation/` | 作为深度 profile 协作层，仅 morning/review 用 |
| `verification/`（错误分类/验证） | 合并到现有 `iterate/` | 扩展 iterate 的错误分类 |
| `tools/`（gap_search / news prefetch） | 现有工具层 | **重点迁移**，这是用户核心诉求（按需搜索） |
| `analysts/kernel.py`（通用分析师内核） | 迁移到 `research/analyst_kernel.py` | **复用**：run_analyst 是通用内核（create_agent+工具+结构化输出+token 预算+步数上限），作为协作层单个分析师执行器；profiles.py 复用为席位/工具映射。**不是 worker 重写，是协作层的执行器** |
| `features/`（briefing/market_trace） | profile 适配层参考 | 部分参考，不直接迁移 |
| `graph/` / `runtime/` | 现有 graph/builder.py | 参考拓扑设计，不直接迁移 |

### 7.6 brain_v4 文件夹的处理

- **保留**：brain_v4 文件夹的代码和文档不删除，作为"设计参考和可复用模块库"
- **冻结**：不再在 brain_v4 文件夹里继续开发新功能
- **迁移**：按 7.5 的映射表，逐步把可复用模块迁移到现有后端
- **留档**：28 个 packets 的核心经验已提炼到 7.2 表格中，原始文件保留备查

### 7.7 P0 调整（基于 V4 已有资产）

P0 范围调整为最小可验证单元：

1. 开分支 `feat/research-kernel`（从现有 main 出）
2. 把 V4 的 `contracts/` 迁移到现有 `state/schema.py`（state 分层）
3. 把 V4 的 `tools/gap_search` + news prefetch（P27 成果）迁移到现有工具层
4. 在 morning worker 上试插 debate_gate（复用 V4 的 `deliberation/` 模块）
5. 验证"V4 契约 + 现有 morning 链路 + 按需搜索"能不能跑通

### 7.8 现有 worker 三类模式（代码分析结论）

看完所有 worker 代码，现有 worker 不是"逻辑相似"那么简单，而是分三类完全不同的推理模式：

**A类：ReAct 自主搜索（morning/stock/wind_leader/sector/broadcast/alert/hot_burst）**
- 用 `create_react_agent(llm, tools)`，LLM 自主决定调什么工具、搜什么
- 产出：双层输出（display_report + podcast_brief）
- 离 V4 最远——没有事实冻结、没有候选假设、没有校验
- 这类 worker 的价值：prompt 工程、工具集配置、输出格式

**B类：事实冻结 + LLM 归因推理 + 校验（review）**
- `build_market_trace_snapshot` 冻结事实 → `get_deep_think().ainvoke` 单次推理 → `validate_trace_against_snapshot` 校验
- **已有 V4 基因**：
  - `CandidateExplanation`（4 个固定类别）= 竞争假设的雏形
  - `TRACE_CHAIN_STAGES` 六阶段 = 因果链/六因子
  - `counter_evidence_ids` = 反证字段（已有字段，但没有主动找反证的机制）
  - `attribution_status`（confirmed/hypothesis/insufficient/not_applicable）= 事实/假设分层
  - `confidence`（low/medium/high）= 置信度
  - `prediction_validation`（hit/partial/miss）= 预判对照
  - `unresolved_questions` = 未解问题
- **缺的**：候选解释是固定 4 类不是动态生成；没有主动反证挑战；没有回改；没有单写者；没有按需搜索；没有情景+失效条件
- 这类 worker 离 V4 最近，是 P0 试点最佳选择

**C类：多步模块化（event）**
- 5 个独立 LLM 调用：Understanding（flash）→ Transmission（deep+ReAct）→ History（flash+ReAct）→ Investment（flash）→ Podcast（flash）
- 每步不同模型、不同工具、不同 prompt
- 这类 worker 的结构和 V4 的"多节点图"最接近，但缺反证/回改/单写者

**重复逻辑（可抽离，但优先级低于 V4 增强层）**：
- Redis 缓存（get_cached_*/set_cached_*）
- 归档（archive_*）
- 双层输出格式（_ensure_dual_layer / parse_dual_layer_response / repair_dual_layer_with_llm）
- data_client 调用（node_api）
- date 解析（shanghai_today / _resolve_report_date）
- 数据预检（ensure_data_available）

### 7.9 后续执行路线图

**记录文件**：所有后续方向调整统一记录在本文件（`2026-11-28-research-kernel-architecture-design.md`）。

**P0：review.py 增强（最小验证，只动一个 worker）**

review.py 已经有 V4 基因，只缺三块，在它身上增强最省力：

1. 把 4 个固定候选类别改成"LLM 根据问题动态生成 2-3 条竞争假设"——复用现有 CandidateExplanation 结构，只是不再写死类别
2. 在 LLM 归因后加一个 debate_gate 节点：对主假设主动找反证（复用 V4 的 deliberation 模块 + gap_search 按需搜索）
3. 把 LLM 直接输出完整结果改成 judgment_writer 单写者裁决（汇总主假设+反证后出结论）
4. feature flag 控制：`REVIEW_V4_ENHANCEMENT=true/false`，false 走旧链路，true 走新链路
5. 双链跑：scheduler 同时触发旧链路和新链路，对比结果

不动：其他 10 个 worker、brain_v4 文件夹（冻结引用）

**P1：方法库 + 共享逻辑抽离 + 研究内核骨架**

1. 建 3-5 张方法卡（市场追因/估值预期差/基本面-市场冲突/政策传导/红队反证）
2. method_selector 静态路由：review→市场追因方法，morning→宏观方法
3. 抽离重复逻辑：双层输出函数组（morning.py 的 _ensure_dual_layer/_is_degraded_report 等）+ 日期解析 → 公共模块（注：Redis 缓存/归档已中心化，无需再抽）
4. morning 加 gap_search（按需搜索，复用 V4 P27 成果）
5. problem_definer（问题定义节点，轻量）——研究循环的第一环
6. state 分层：FactLayer / HypothesisLayer / JudgmentLayer（渐进迁移，旧字段兼容）

**P2：扩展到其他深度 profile + 错误分类**

1. event 的 5 步模块化加传导链反证/单写者（C类 → 增强为 C+类；反证对象是"传导链"而非 review 的"候选"，需适配 debate_gate）
2. iterate 接入错误标签（direction_wrong/cause_wrong/overconfidence，吸收 V4 §10.2；十类对齐口径先定再扩展）
3. attribution_feedback 从 observe 升级为 method_selector 输入（只打通数据流，自动降权留 P4）
4. risk_override（保守风险覆盖，已完成✅）+ 投影层显式化（情景/失效条件/观察项字段，已完成✅）
5. morning **不做** debate_gate（长文总览无竞争假设结构，深度靠方法卡+按需搜索，P1 已做）
6. 改造 prediction 为「预见 agent」（老师 2026-11-28 新提，见 north-star §1.3/§3.7）：把 prediction 从"单次推理、禁止工具的持续性推演"改成"多轮 ReAct + 自由选工具的长远眼光分析"。**配合链路已存在**（review_done 事件 → PredictionConsumer → predict_from_trace → run_predict），改造只动 run_predict 的执行方式（单次 LLM → 多轮 ReAct 自由选工具）+ 定位（持续性推演 → 长远眼光），事件驱动配合骨架保留不变。

**P3：协作层（分档位）**

协作按"冲突程度 + 影响度 + 深度需求"确定性路由分 4 档（不是有/没有，是分档位）：

| 档位 | 名称 | 触发 | 场景 |
|---|---|---|---|
| 0 | 不协作 | 轻量功能 | chat 科普/提醒/播报/盘中异动，秒级，只走 evidence→判断→投影 |
| 1 | 单人深研 + 反证 | 深度功能默认 | 复盘/早报/事件，单人 + debate_gate + judgment_writer（P0 已做） |
| 2 | 轻量协作 | 竞争假设接近（confidence 差 < 阈值） | spawn 1-2 并行 analyst 独立判断 → 单写者收敛 |
| 3 | 红队/深度协作 | 高影响/高置信/准备发布 | 红队挑战击穿条件 + 替代解释 |

1. 复用 `brain_v4/analysts/kernel.py` 的 `run_analyst`（真 LLM 执行器）做档位 2/3 的并行 analyst
2. 档位路由确定性（冲突程度/影响度/深度需求），默认档位 0/1，高冲突才升 2/3
3. 知识缺口检测一般化（其余 A 类 worker）

**P4：验证学习闭环（系统迭代 agent，吸收 V4 §10）**

1. 把 iterate 从"prompt 优化器"升级为"方法学习闭环"：Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → 回放 A/B 晋级 → 发布 method_version
2. 六类记忆（FACT/CLAIM/JUDGMENT/CASE/METHOD/GOV）
3. 方法卡成为 MethodCandidate，复用 iterate 回放/评分基础设施；attribution_feedback 自动降权在此落地
4. brain_v4 剩余模块（contracts/controller/deliberation/verification）迁移完毕 + 归档
5. 深度 profile 按任务形态区分：归因/传导类上反证+单写者，总览类（morning/midday/wind_leader）上方法卡+按需搜索（不再"全覆盖 debate_gate"）

> **遗漏补录说明（2026-11-28 03:57 补录；04:28 按 V4 精华重排）**：P1 第 5/6 项、P2 第 4 项、P3 第 5 项、P4 第 5 项是总纲第 2.1 研究循环、第 3.3 七个变化、第 7.10 目标架构里明确列过、但最初 P0-P3 路线图遗漏的架构改造项。04:28 吸收 V4 精华后，协作层（真多角色议会）和验证学习闭环（系统迭代 agent）从 P3 次要项提为 P3/P4 主线；morning debate_gate 判定不适用删除。对应各执行 spec 已同步补齐。

### 7.10 目标架构（收口 P0-P4 全部调整，2026-11-28 最新）

**现在**：supervisor 路由 → worker 自己干完自己写报告 → 双层输出。worker 包揽查数据、推理、写结论全部工作。

**目标（研究内核 + 一个独立 agent + 投影）**：

```
supervisor（保留，意图路由）
  ↓
【研究循环】problem_definer（问题定义）→ method_selector（方法选择）→ worker 带方法卡（保留增强 + 按需搜索）→ 充分性审查 → 局部回改
  ↓
【议事循环·分档位】0 不协作 / 1 单人+反证(debate_gate) / 2 轻量协作(spawn 1-2 analyst) / 3 红队
  ↓
【单写者】judgment_writer 单写裁决 → risk_override 保守风险覆盖
  ↓
【投影层】同一判断 → 长文/卡片/语音/通知（情景/失效条件/观察项）
```

**独立 agent（与 review 配合，复用 prediction）**：

```
review 溯源（"今天为什么这样"）
  → review_done 事件
  → 预见 agent（多轮 ReAct + 自由选工具，自由搜索历史溯源/政策/产业数据）
  → 预见未来（"未来会怎样"：趋势 vs 暂时 / 回归 / 观望 / 三情景）
```

**离线闭环（P4，跨 run）**：

```
Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → 回放 A/B 晋级 → 发布 method_version
```

**分层 Profile**：
- 深度 profile（review/morning/event/wind_leader）走完整研究循环 + 议事（分档位）
- 轻量 profile（chat/alert/hot_burst/broadcast/rhythm）只走 evidence→判断→投影 三步（档位 0，不协作）

### 7.10.1 和 V4 的区别（关键 4 点）

| 维度 | V4 | aistock 目标架构 |
|---|---|---|
| 现有 worker | 拆成 tool/skill/adapter/profile（重写） | **保留** worker 链路，渐进插入节点 |
| 协作 | 默认 9 席位案卷制议会（11 阶段议事） | **分档位**（0-4 档），默认低档，高冲突才升档 |
| 预见 | prediction 只做"验证"（Verification Service） | **独立预见 agent**（多轮 ReAct 自由搜索）—— V4 没有这一环 |
| 迁移 | 逐功能绞杀（大爆炸） | 渐进插入，feature flag 双链 |

**一句话**：aistock 吸收 V4 的「研究/议事分离 + 验证学习闭环 + 假设版本化回改」，但**保留 worker、协作分档位（不默认议会）、多了预见 agent、渐进迁移**。

### 7.10.2 六层职责边界（业界主流分层，2026-11-28 定）

> 依据业界主流分层思路（beehive 五层 / 阿里云 Agent 手册 / 观微录微服务拆分 / Anthropic Harness），aistock 采用「**功能五层 + 离线调优层**」六层，对齐 V4 §2.1 的「负责什么 / 不负责什么」写法。**这是后续加新功能、判断代码建在哪一层的标准**，也是 §7.11 目录结构的逻辑依据。

**六条分层原则**（业界共识，新功能落位按此判断）：
1. 模型与工程外壳解耦（换模型不改编排/工具）；
2. 状态外置（状态/记忆/制品持久化，可恢复可回放）；
3. 记忆分短期/长期（会话内 state vs 跨 run memory）；
4. 工具标准化（工具独立可演化，不跟编排绑死）；
5. 编排薄、能力下沉（编排只做规划/选工具/分支/恢复，业务能力下沉为工具）；
6. 每层独立测试/版本化/演化（关注点分离）。

**六层职责边界**：

| 层 | 负责 | 不负责 | 现状载体 |
|---|---|---|---|
| 1. 交互与运行时 | 流式输出、会话管理、护栏、人工审批、投影（同一判断 → 长文/卡片/语音/通知） | 研究推理、取数、写结论 | `agents/general` + `api` + ws + 前端 |
| 2. 编排 | 意图路由、规划、选工具、竞争假设、回改、充分性审查、议事（分档位协作）、单写者裁决 | 直接取业务数据、确定性计算 | `graph/supervisor` + `agents/workers` + `research/` |
| 3. 工具与集成 | 取数（行情/板块/事件/新闻）、搜索、计算、实体链接，**返回带 provenance**（来源/时间/质量） | 写最终结论、业务判断、编排 | `tools/` + `data_client` |
| 4. 记忆与知识 | 短期状态（AgentState）+ 长期六类记忆 + RAG 检索 + 会话检查点 | 推理、取数、写结论 | `state/` + `memory/` + `search_*` |
| 5. 模型 | 推理核心，按任务复杂度路由（quick/deep） | 业务逻辑、取数 | `services/llm.py` |
| 6. 离线调优（不属运行时） | 到期验证、错误分类、方法候选、回放 A/B、方法晋级 | 在线改方法、参与运行时推理 | `verification` + `iterate` + `research/methods` |

**`services/` 大杂烩的拆目录映射**（2026-11-30 已完成：`services/` 已按此表拆散到各层，本表保留作迁移依据）：

| services 里的文件 | 归属层 |
|---|---|
| `llm.py` | 模型层 |
| `search_*` / `cache.py` / `redis_pool.py` / `report_cache.py` | 记忆与知识层 |
| `data_client.py` 及数据取数类 | 工具与集成层 |
| `event_*` / `rhythm_*` / `prediction_*` 等业务编排 | 编排层 |

**与 V4 / 业界的对应**：六层 ≈ V4 §2.1 九边界的归并（Trigger/Profile → 编排；EvidenceFabric → 工具；AnalystKernel/Deliberation/Judgment → 编排；Verification → 离线调优）；也 ≈ 业界功能五层（beehive）+ 阿里云「调优层」。目录（§7.11）是六层的物理落地，逻辑分层以本节为准。

### 7.11 目标目录结构（按六层组织）

> 逻辑分层以 §7.10.2 六层为准；现状代码 → 六层归属的完整盘点见 `2026-11-28-code-layering-inventory.md`。目录迁移已完成（`services/` 拆散、`brain_v4/` 删除、`state/` 并入 `memory/`），下表为迁移后现状。

**六层 → 目录映射总览**（2026-11-30 更新：目录迁移已完成，`services/` 已拆散、`brain_v4/` 已删除、`state/` 已并入 `memory/`）：

| 层 | 目录 |
|---|---|
| 1 交互与运行时 | `agents/general`、`api`、`consumers`、`projection` |
| 2 编排 | `agents/supervisor`、`agents/workers`、`agents/registry`+`task_runner`、`graph`、`research`、`domain`、`skills`、`prompts` |
| 3 工具与集成 | `tools/`（含 `data/data_client`、`data/tavily`、`data_guard`、`registry`） |
| 4 记忆与知识 | `memory/`（`state`、`cache`、`facts`、`checkpointer`、`session_store`、`preferences`） |
| 5 模型 | `model/`（`llm`、`token_usage`） |
| 6 离线调优 | `iterate/`、`verification/`、`research/methods` |
| 横切 | `common/`、`schemas/`、`trace/`、`utils/`、`observability/`、`errors/`、`constants/`、`data/` |

**物理目录树（2026-11-30 迁移后现状，标注层归属）**：

**aistock-agent-py（Python 推理层）**：

```
src/aistock_agent/          # 六层组织见 §7.10.2
├── agents/                 # 层2 编排 + 层1 交互
│   ├── general/            # 层1：chat 链路（轻量 Profile）
│   ├── supervisor/         # 层2：意图路由
│   ├── workers/            # 层2：16 个 worker（深度 profile 加增强层）
│   ├── registry.py         # 层2：worker 注册
│   └── task_runner.py      # 层2：任务运行
│
├── api/                    # 层1：HTTP 接入 + ws
├── common/                 # 横切：archiver/http_client/key_pool/mail_sender/scheduler 等
├── consumers/              # 层1：事件消费者（insight/stock_trace）
├── data/                   # 横切：种子数据（json）
├── domain/                 # 层2 编排：业务逻辑（attribution/briefing/event/insight/market/prediction/rhythm/sector/stock + jobs）
├── errors/                 # 横切：异常
├── graph/                  # 层2 编排：builder/nodes/routers
├── iterate/                # 层6 离线调优：回放/评分/变体/方法学习
├── memory/                 # 层4 记忆：state/cache/facts/checkpointer/session_store/preferences
├── model/                  # 层5 模型：llm/token_usage
├── observability/          # 横切：追踪/计费/日志
├── projection/             # 层1 投影：长文/卡片/通知（source/view 分离）
├── prompts/                # 层2 编排：提示词 + methods/ 方法卡
├── research/               # 层2 编排：研究内核（从 brain_v4 实体化）
│   ├── analyst_kernel.py   # 层2：brain_v4 run_analyst 桥接
│   ├── debate_gate.py      # 层2：反证
│   ├── judgment_writer.py  # 层2：单写者裁决
│   ├── risk_override.py    # 层2：保守风险覆盖
│   ├── problem_definer.py  # 层2：问题定义
│   ├── on_demand_search.py # 层2：按需搜索 + 证据账本
│   ├── local_revision.py   # 层2：局部回改
│   ├── stop_check.py       # 层2：停止条件检查（B6）
│   ├── token_meter.py      # 层2：token 计量
│   ├── profiles.py         # 层2：分层 profile
│   ├── collaboration/      # 层2：协作分档位（router/executor）
│   ├── contracts/          # 层4：状态契约
│   ├── controller/         # 层2：回改/充分性/停止
│   └── methods/            # 层2+层6：方法卡 + method_selector + 评测
│
├── schemas/                # 横切：数据契约
├── skills/                 # 层2 编排：技能
├── tools/                  # 层3 工具：取数/搜索/计算 + data/data_client + registry
├── trace/                  # 横切：溯源链
├── utils/                  # 横切：工具函数
└── verification/           # 层6 离线调优：到期验证/错误标签/预测统计
```

**aistock-app-api（Node.js 数据层 + HTTP 接入层）**：

```
src/
├── modules/
│   ├── brain-v4/        # 已有（snapshotController/snapshotService/BrainV4ArchiveService）
│   │                    # 随 brain_v4 冻结，不再新增功能
│   ├── agent/           # 保留不动
│   ├── chat/            # 保留不动
│   └── ...              # 其他模块保留不动
│
├── core/routes/
│   ├── internal.ts      # 已有大量 /internal/* 接口
│   │                    # 需补：/internal/news/search 关键词搜索接口（给 gap_search 用）
│   │                    # 或 Python 直接用 Tavily，不走 app-api
│   ├── briefingEnvelope.ts  # 已有，早午晚报统一出口
│   │                        # BriefingSection 已有 claim_ids/judgment_id 字段
│   │                        # 需补：scenario/invalidation/observation 结构化字段
│   ├── morning_trigger_handler.ts  # 已有
│   │                                # 需补：feature flag 双链触发（新旧链路同时跑）
│   └── review_trigger_handler.ts   # 已有
│                                    # 需补：feature flag 双链触发
│
├── core/services/       # 保留不动
├── core/ws/             # 保留不动（流式输出）
└── db/                  # 保留不动（数据库结构不大改）
```

### 7.12 chat 链路处理

chat 链路在 `agents/general/chat.py`，是双模式入口：
- **科普模式**：单次 quick_think 轻量回答，不搜索、无工具（解释"什么是 K 线"）
- **缺口模式**：create_react_agent + tavily_finance_search 自由搜索（回答"这个概念对市场有什么影响"）

**chat 属于轻量 Profile，不需要 V4 深度增强**：
- chat 是秒级回答，不能跑竞争假设+反证挑战+单写者（太慢）
- chat 回答的是科普和缺口问题，不是深度市场分析
- P0/P1 不动 chat

**P2 可以加 gap_search**：把 chat 缺口模式的简单 ReAct 搜索升级为 V4 P27 成果（识别知识缺口 → 按关键词搜索 → 结果逐条入账），让 chat 回答"这个政策对 XX 板块有什么影响"时更有依据。

### 7.13 app-api 改动评估

**app-api 现状（已有 V4 基础设施）**：
- `modules/brain-v4/`：已有 snapshotController/snapshotService/BrainV4ArchiveService/internalRouter
- `core/routes/briefingEnvelope.ts`：已有早午晚报统一出口，"只做只读投影，不改生成链路"
- BriefingSection 已有 `claim_ids` 和 `judgment_id` 字段——已在为 V4 的 claim/judgment 概念做准备
- `core/routes/internal.ts`：已有大量 /internal/* 接口（行情/板块/事件/新闻/预测等）
- 已有 `/internal/news/search/:symbol`（按股票搜索新闻）和 `/internal/news/telegraph`（电报新闻）

**需要改的部分（按阶段）**：

| 阶段 | 改动 | 说明 |
|------|------|------|
| P0 | briefingEnvelope 加 scenario/invalidation/observation 字段 | BriefingSection 已有 claim_ids/judgment_id，只需加情景+失效条件+观察项三个可选字段 |
| P0 | review_trigger_handler 加 feature flag 双链触发 | `REVIEW_V4_ENHANCEMENT=true/false`，true 时同时触发新旧链路 |
| P1 | morning_trigger_handler 加 feature flag 双链触发 | 同 review |
| P1 | /internal/news/search 增加关键词搜索能力 | 现在只有按 symbol 搜索，加按关键词搜索（给 gap_search 用）。或 Python 直接用 Tavily |
| P2 | briefingEnvelope 投影层适配 | 深度 profile 走 judgment_writer 后投影，briefingEnvelope 从 judgment 投影而非从 worker 原始输出投影 |
| P2 | chat 缺口模式接 gap_search | 不改 app-api，Python 侧 chat.py 引用 gap_search 工具 |

**不需要改的部分**：
- 数据接口（/internal/* 行情/板块/事件/新闻接口）——Python 继续调用
- HTTP 接入层——前端请求入口不变
- DB 层——数据库结构不大改
- WS 流式输出——保留
- brain-v4 模块——随 brain_v4 冻结，不再新增功能

**结论：app-api 改动很小，主要是 briefingEnvelope 加字段 + trigger handler 加 feature flag。大部分接口不需要动。**

---

### 7.14 V4 精华吸收清单（取精华去糟粕）

V4 设计文档（`smart-brain-v4-design.md`）最完善的地方是「协作层」和「验证学习闭环」，这两块总纲此前严重弱化。按北极星逐条吸收，明确"吸收什么 / 丢弃什么"。

**吸收（V4 更完善，总纲缺失或弱化）**：

| # | 精华 | V4 出处 | 去向 |
|---|---|---|---|
| 1 | **研究循环 vs 议事循环分离** | §2.4 | 研究循环负责"找到足够证据"，议事循环负责"多解释间形成可审计决定"，两者不合成自由对话。吸收进 §2.1 |
| 2 | **四层循环** | §2.10 | Analyst Inner Loop（2-6 步）/ Research Refinement Loop（1-5 轮）/ Deliberation Refinement Loop（0-3 轮）/ Verification Learning Loop（跨 run）。三层在线 + 一层离线，独立计数器与预算 |
| 3 | **协作（分档位吸收）** | §2.5/§2.7 | V4 的四种协作模式（SOLO→CONSULTANTS→COUNCIL→RED_TEAM）的**分档思想是对的**，吸收为 4 档（0 不协作 / 1 单人+反证 / 2 轻量协作 / 3 红队）。但 V4"默认跑议会"是 TradingAgents 影子，aistock 应**默认低档、高冲突才升档** |
| 4 | **验证学习闭环 + 六类记忆** | §10 | Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → 回放 A/B → 置信校准 → 发布 method_version；记忆分 FACT/CLAIM/JUDGMENT/CASE/METHOD/GOV |
| 5 | **错误标签** | §10.2 | ~~固定枚举~~ → **方向轴（metadata filter）+ 自由诊断文本（语义检索）**：错误分类不再固定枚举，改为「方向轴 + AI 自由归纳失败代码 + RAG 双路检索方法」，见 §7.15（2026-11-28 定案，依据 AdaMAST） |
| 6 | **假设版本化回改** | §3.2/§1.2 | HypothesisVersion + RevisionEvent + ImpactAnalysis，旧版本不被覆盖（系统需要知道"何时因何证据改结论"） |
| 7 | **案卷制 + 单写规则** | §2.8 | 公共状态/私有状态分离；并行只追加 reducer 通道；HypothesisGraph/CausalGraph/JudgmentDraft 由 RevisionCommitter/CouncilJudge/JudgmentWriter 单写 |
| 8 | **早午晚报是三种 Profile + 日内版本链** | §2.12 | briefing_morning → midday → evening，confirm/weaken/revise/reverse 串联，前一时点结论不被后一时点静默覆盖 |

**丢弃（V4 的糟粕，总纲已否掉）**：

| 糟粕 | 为什么不吸收 |
|---|---|
| 逐功能绞杀迁移（大爆炸） | §1.5"架构先行→试点→逐功能绞杀"是重写式迁移，总纲用"渐进插入节点"替代 |
| 打碎所有 worker 竖井 | §2.11 把每个功能拆成 tool/skill/adapter/profile，丢掉 worker 几个月打磨的逻辑 |
| 自由群聊议事 | §0 协作承诺明确"禁止无对象自由聊天"，议事围绕带 ID 的 claim/edge/evidence |
| 线上自动改方法 | §10.2 明确"线上不因单个案例自动改 prompt/阈值"，方法必须离线 A/B 后发布 |

**为什么弱化协作（TradingAgents 关系）**：V4 的"多角色议会"源于 TradingAgents 的"分析师团队→多空辩论→交易员→风控"单链路。但 aistock 定位与 TradingAgents 根本不同（总纲 §1.1）：aistock 是"虚拟投研部"多窗口，提醒/对话/早报是秒级/分钟级，跑不了议会。北极星 §2.3 也说协作只用于**极少数复杂场景**（多空分歧、竞争假设接近）。所以协作做**分档位**（0 不协作 / 1 单人+反证 / 2 轻量协作 / 3 红队，默认低档、高冲突才升档），不做 9 席位案卷制议会。

**五条硬承诺 + 协作承诺（吸收进 north-star 作为分析纪律）**：

1. 没有证据的因果边必须标为假设，不能伪装成事实。
2. 后面发现矛盾时，定位并解锁受影响的上游假设，不是整篇重写。
3. 不同时间档位拥有独立快照、预算、状态和 judgment owner。
4. 越用越聪明由真实结果和离线评测驱动，不允许线上自动改方法。
5. 裁决者只比较已有证据；发现新缺口退回研究循环，不能在裁决时创造证据。
6. 未解决分歧、少数意见和 insufficient 必须保留，不能为了一致而抹平冲突。
7. 同伴观点可相互影响，但每次落成 BeliefUpdate/InfluenceEdge；同伴意见本身不是证据。

> **老师新提（非 V4，2026-11-28）**：「跨期溯源 + 长远眼光」——趋势 vs 暂时 + 预见性观点（回归/持续/观望）。V4 只有"日内版本链"对账（§2.12 morning→midday→evening），没有"跨日长远"这一维。这是老师补充的增量，见 north-star §1.3/§3.7，落点：**预见 agent（复用 prediction，多轮 ReAct 自由选工具）+ P2 改动 6**。

---

### 7.15 错误反思与验证剥离（2026-11-28 讨论定案）

本节记录 P4 五个待定口径中「错误分类」与「验证能力归属」两个方向的最终决策，含依据的权威来源。**决策原则：每项都对照北极星原话 + 业界主流做法，不猜。**

#### 7.15.1 口径 5：错误分类从「固定枚举」改为「方向轴 + 自由诊断 + RAG 双路检索」

**结论**：错误分类不再固定为枚举标签（direction_wrong/cause_wrong/overconfidence…），改为：

```
错误方向轴（ErrorAxis，稳定少而稳，用作检索索引 / 聚合维度）
    direction / cause / magnitude / timing / evidence / causality / confidence / scope
        │
        └── 每轴内 AI 自由归纳「失败代码」（name + definition + evidence pattern）
            —— 可命名、可复用、可淘汰，不预设枚举
```

- **轴命中由确定性信号兜底**（如 `direction_score == 0` → 方向轴命中），AI 不负责「哪个轴错了」，只负责「具体错在哪、为什么」——避免纯 LLM 幻觉。
- **方法改进用 RAG 双路检索**：方向轴做结构化精确匹配（metadata filter）+ 诊断文本做语义相似匹配，交集后按置信度排序，再经 LLM 适用性判断过滤误召回，命中方法卡后走**离线 A/B 门禁**才发布（替换原 `_ERROR_TAG_CHANGE_HINTS` 固定映射死表）。
- **纪律不变**：反思也可能有害（见下 VRL-Bench），方法改进必须离线回放 + 配对 A/B 后人工复核，绝不线上自动改方法。

#### 7.15.2 验证能力归属：门（结果验证）/ 审查者（过程验证）分离

**结论**：把「验证」按两种语义切分，与生成/迭代分离（judgment 与 execution 分离）：

| 语义 | 别名（主流术语） | 对象 | 判定方式 | 载体 |
|---|---|---|---|---|
| **结果验证**（outcome） | 验证门（gate） | 方向预判、条件成立、量级阈值 | 确定性 hit/miss/成立与否，禁 LLM | `prediction_validator` / `condition_met_judge` / `evaluate_verification` |
| **过程验证**（process） | 审查者（reviewer） | 溯源归因、因果链、主因判断 | 证据可追溯 + 时间顺序一致 + 反证强度 + 停止条件 | `debate_gate` / `risk_override` / 方法卡 `falsification_conditions`/`stop_conditions` |

- **剥离边界**：确定性验证评分（`evaluate_verification`/`verification_gt_from_case`/`VerificationScore`）抽到 `research/verification/`（门侧）；归因评分（`evaluate_attribution`，LLM 语义相似度）留在 `iterate/`（审查者侧，本质是「对照标准答案的评测」不是「验证」）。
- **无法确定性判定怎么办**：溯源/归因结论没有客观「对错」，走**过程验证**——验证推理过程是否合规（证据可追溯、时间顺序、反证、证据不足降级 insufficient），而非强行给「对/错」。
- **上下文隔离**（主流硬要求）：审查者不看生成者的推理过程，只看产物 + 独立 checklist，否则自我检查会降低准确率（见下 ICLR 2024）。

#### 7.15.3 已认同的其他 4 个口径

1. **overconfidence 用 agent 自报置信度**（不再用 GT 侧置信度代理）。
2. **重大事件才搜**：预见 agent 的按需搜索加「事件冲击量级」门槛。
3. **暂不加候选数值置信度**：留到置信校准阶段。
4. **方法卡 A/B 回放接线下一轮**：`promote_after_ab` 已就绪但未接 replay，留待下一轮增量。

#### 7.15.4 权威来源（本次决策依据）

| 来源 | 关键结论 | 落点 |
|---|---|---|
| **AdaMAST**（UC Berkeley/Apple，arXiv 2026《Fantastic Adaptive Taxonomies and How to Use Them》） | 从 agent 自身轨迹自动归纳失败分类法，沿固定轴组织，代码不人工编写；分类法编码诊断在 5 基准全面优于自由反思，SWE-agent 解析率 60%→70%；不同领域分类法共享代码 Jaccard 仅 0.14（固定清单追不上系统自身失败模式） | 口径 5 的方向轴 + 自由归纳 |
| **RAG metadata filtering**（Google Vertex AI / Qdrant / RAGWire 原生支持） | 结构化维度过滤 + 自由文本语义检索是生产级 RAG 标准；双路召回（结构化精确匹配 + 语义相似）> 朴素向量检索 | 口径 5 的双路检索 |
| **Anthropic Harness Design / Planner-Generator-Evaluator** | Generator 无法可靠自评（总给自己打过高分），必须独立 Evaluator agent，独立上下文 + 客观 checklist | 验证剥离 + 上下文隔离 |
| **ICLR 2024《LLMs Cannot Self-Correct Reasoning Yet》**（Huang et al.） | 无外部反馈的「再检查一遍」反而降低准确率；自我批评用产生错误的那套直觉检查那套直觉 | 审查者必须独立上下文 |
| **Reflexion / ExpeL / 经验库**（多篇） | 教训沉淀用外部记忆 + 检索注入；经验/方法分库管理 + 质量闸门 + 定期淘汰 | 口径 5 的方法库检索 |
| **VRL-Bench（2026）** | 反思也可能有害，某些设置下表现下降 → 记忆系统需要回归测试 | 方法改进必须离线 A/B |

---

## 8. 待继续讨论的问题

1. 方法选择器初始默认比例：静态路由覆盖多少场景，动态选择留给哪些边缘情况？
2. 方法之间冲突时：输出多时间周期结论，还是要求进一步研究？
3. 专家材料中的"隐性经验"如何转成可验证步骤，而不伪装成确定规律？
4. 方法评测中如何区分：方法有效 / 运气好 / 数据质量好 / 模型表达更好？
5. 哪些方法适合普通快速分析（中度/轻量 profile），哪些只能用于深度研究？
6. 投影层的结构化字段（情景/失效条件/观察项）如何在不破坏现有双层输出 schema 的前提下加入？
7. Profile 适配层的边界：worker 现有 prompt 调整到什么程度算"被方法卡增强"vs"被方法卡替换"？
8. V4 的 18 个状态契约迁移到现有 state schema 时，哪些是 P0 必须，哪些可以后补？
9. V4 的 deliberation（议事层）迁移后，深度 profile 的延迟是否可接受？（V4 的 11 阶段议事可能太重）
10. brain_v4 文件夹的代码冻结后，如何保证后续开发者不会误用？
11. gap_search 走 app-api 的 /internal/news/search 还是 Python 直接用 Tavily？
12. feature flag 双链跑时，新旧链路结果如何对比？briefingEnvelope 是否需要同时展示两版本？
---

## 9. 多会话协作指南

本架构升级可能跨多个会话完成。每个新会话的 AI 没有当前会话的上下文，必须通过文件传递上下文。

### 9.1 新会话启动语（复制给新会话）

在新会话里说以下这段话即可让 AI 快速进入状态：

> 我在做一个 aistock 后端架构升级项目。请按以下顺序读文件：
> 1. 总纲文档：`docs/architecture/2026-11-28-research-kernel-architecture-design.md`——先读第 0 章（定位）和第 7 章（与 V4 的关系及合并路径）
> 2. 当前执行 spec：`docs/archive/2026-11/specs/2026-11-28-p2-extend-deep-profiles-spec.md`——P2 阶段具体要改什么
> 3. brain_v4 文件夹状态：`aistock-agent-py/docs/brain-v4/README.md`——brain_v4 已冻结，不在里面开发，只 import 不复制
> 4. 北极星目标：`aistock-agent-py/docs/brain-v4/north-star.md`——产品目标和 AI 工作纪律
>
> 当前阶段是 P2（P0/P1 已完成并测试通过；P2 event C→C+ + iterate 错误标签 + 改造 prediction 预见 agent；P3 协作分档位；P4 验证学习闭环）。brain_v4 文件夹已冻结作为参考库。

### 9.2 文件体系（上下文传递靠这些文件）

| 文件 | 作用 | 更新时机 |
|------|------|---------|
| `docs/architecture/2026-11-28-research-kernel-architecture-design.md` | **总纲**——架构定位、目标架构、目录结构、演化路径、与 V4 关系 | 每次方向调整都更新此文件 |
| `docs/archive/2026-11/specs/2026-11-28-p0-review-enhancement-spec.md` | **P0 执行 spec**——review.py 具体改动点、验证方式 | P0 执行过程中更新进度 |
| `docs/archive/2026-11/specs/2026-11-28-p1-method-library-and-shared-logic-spec.md` | **P1 执行 spec**——方法库 + 共享逻辑抽离 + morning gap_search | P1 执行过程中更新进度 |
| `docs/archive/2026-11/specs/2026-11-28-p2-extend-deep-profiles-spec.md` | **P2 执行 spec**——event C→C+ + iterate 错误标签 + 改造 prediction 预见 agent | P2 执行过程中更新进度 |
| `docs/archive/2026-11/specs/2026-11-28-p3-collaboration-and-method-evaluation-spec.md` | **P3 执行 spec**——协作层（分档位） | P3 执行过程中更新进度 |
| `docs/archive/2026-11/specs/2026-11-28-p4-verification-learning-loop-spec.md` | **P4 执行 spec**——验证学习闭环（系统迭代 agent） | P4 执行过程中更新进度 |
| `docs/archive/2026-11/specs/2026-11-28-p2-multilabel-attribution-and-residual-notes.md` | **P2 预写入**——多标签归因 + 残差链 + 假设空间分类（两次 AI 咨询素材沉淀） | P2 开始前定稿 |
| `docs/archive/2026-11/specs/2026-11-28-expert-analysis-methodology-exploration.md` | **方法论探索**——资深分析师思维框架、方法库设计 | 方法论讨论有新结论时更新 |
| `aistock-agent-py/docs/brain-v4/README.md` | **brain_v4 状态**——每个文件的状态、冻结说明 | brain_v4 迁移进度变化时更新 |
| `aistock-agent-py/docs/brain-v4/north-star.md` | **北极星**——产品目标原话 + AI 工作纪律 | 用户补充新目标时追加 |
| `aistock-agent-py/docs/archive/2026-11/brain-v4/smart-brain-v4-design.md` | **V4 完整设计（参考）** | 冻结，不改 |
| `aistock-agent-py/docs/archive/2026-11/brain-v4/packets/` | **V4 落地经验（参考）** | 冻结，28 个执行包备查 |

### 9.3 各阶段对应的文件

| 阶段 | 执行 spec | 总纲章节 |
|------|----------|---------|
| P0 | `2026-11-28-p0-review-enhancement-spec.md` | 第 7.9 节 P0 |
| P1 | `2026-11-28-p1-method-library-and-shared-logic-spec.md` | 第 7.9 节 P1 |
| P2 | `2026-11-28-p2-extend-deep-profiles-spec.md`（附 `2026-11-28-p2-multilabel-attribution-and-residual-notes.md` 预写入素材） | 第 7.9 节 P2 |
| P3 | `2026-11-28-p3-collaboration-and-method-evaluation-spec.md`（协作层·分档位） | 第 7.9 节 P3 |
| P4 | `2026-11-28-p4-verification-learning-loop-spec.md`（验证学习闭环） | 第 7.9 节 P4 |

**每个新阶段开始前，先写该阶段的执行 spec**，格式参考 P0 spec（目标/现状/改动清单/不动的部分/验证方式/文件清单/风险回滚）。

### 9.4 协作注意事项（给功能负责人）

当多个功能负责人同时在不同 worker 上做增强时：

1. **各自只改自己的 worker 目录**——不争抢公共文件（state/schema.py / graph/builder.py 等红区文件由平台 owner 统一改）
2. **feature flag 各自独立**——`REVIEW_V4_ENHANCEMENT` / `MORNING_V4_ENHANCEMENT` / `EVENT_V4_ENHANCEMENT` 互不影响
3. **research/ 目录是共享层**——debate_gate / judgment_writer / method_selector 等共享节点放在 research/ 下，各 worker import 引用，不各自重写
4. **brain_v4 只 import 不修改**——如果多个功能都需要 brain_v4 的某个模块，由平台 owner 统一迁移到 research/，不各自 import
5. **方法卡放在 prompts/methods/**——各 worker 共享方法库，不各自维护
6. **briefingEnvelope 字段变更由 app-api owner 统一改**——不各自改 app-api
7. **每个改动都先写单元测试**——参考 V4 packets 的红态→绿态→live run 验证格式

### 9.5 AI 工作纪律（从 north-star.md 继承，所有会话必须遵守）

1. 改任何代码前，先写清"要达成的分析师行为"，并用真实证据核实当前行为
2. 不许把"架构上应该是这样"当作事实；无法验证的判断必须标注"未核实"
3. 发现实现与目标冲突时，以目标为准改造；不许把目标降级成现有架构能做到的样子
4. 每次修改记录：目标行为 → 现状证据 → 改动 → 验证输出
5. 用户补充新的目标效果时，追加到 north-star.md，并在实现前复述确认

### 9.6 brain-v4 文件夹处理

**结论：冻结不删，作为设计参考库。**

- `docs/brain-v4/README.md` 已写好，说明每个文件状态
- 代码目录 `src/aistock_agent/brain_v4/` 同样冻结
- 后续 P0-P4 各阶段按需 import 对应模块到 `research/` 目录，不一次性全部迁移
- `analysts/` 目录废弃（试图重写 worker 逻辑的部分，用现有 worker 替代）
- `team-integration-spec.md` 需更新为基于新架构的协作规范（当前以总纲第 9.4 节为准）

---

## 10. 已创建的文件清单

| 文件 | 路径 | 状态 |
|------|------|------|
| 架构总纲 | `docs/architecture/2026-11-28-research-kernel-architecture-design.md` | 完成 |
| 方法论探索 | `docs/archive/2026-11/specs/2026-11-28-expert-analysis-methodology-exploration.md` | 完成（探索稿） |
| P0 执行 spec | `docs/archive/2026-11/specs/2026-11-28-p0-review-enhancement-spec.md` | 完成（待执行） |
| P1 执行 spec | `docs/archive/2026-11/specs/2026-11-28-p1-method-library-and-shared-logic-spec.md` | 完成（待执行） |
| P2 执行 spec | `docs/archive/2026-11/specs/2026-11-28-p2-extend-deep-profiles-spec.md` | 完成（待执行） |
| P3 执行 spec | `docs/archive/2026-11/specs/2026-11-28-p3-collaboration-and-method-evaluation-spec.md` | 完成（待执行） |
| P4 执行 spec | `docs/archive/2026-11/specs/2026-11-28-p4-verification-learning-loop-spec.md` | 完成（待执行） |
| P2 预写入 | `docs/archive/2026-11/specs/2026-11-28-p2-multilabel-attribution-and-residual-notes.md` | 完成（预写入草稿，P2 再定稿） |
| brain-v4 README | `aistock-agent-py/docs/brain-v4/README.md` | 完成 |
