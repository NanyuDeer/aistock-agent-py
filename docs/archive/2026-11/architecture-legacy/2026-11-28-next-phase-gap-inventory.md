# 下一阶段待讨论差距清单（现状梳理稿）

> 日期：2026-11-28
> 状态：**历史快照**。已被 `docs/未接线处理方案/00-总览.md`（101 项逐项核实）与 `docs/架构清单/` 取代。
> 性质：**现状梳理稿，不是 spec，不写方案**。目的：把上一轮讨论里「凭记忆/猜测」的差距判断，逐一探查代码坐实，为下一阶段定计划提供事实基础。所有「确证」项均已 grep/读码核实，「待探查」项明确标注，不得据此直接写 spec。
> 归属：总纲 §8 待继续讨论问题的展开；北极星 north-star §5.3 的差距重排。

---

## 0. 先纠正一个上一轮说反的判断（重要）

上一轮我说「review 会搜了，morning/event 嘴上说会搜」——**探查后发现完全说反了**。

按需搜索的真实分布（已核实 tools/registry.py + 各 worker 模式）：

| Worker | LLM 形态 | 搜索工具 |
|---|---|---|
| **review（大盘溯源）** | **单次 `get_deep_think().ainvoke`，无任何工具** | ❌ 无 |
| morning | create_react_agent | ✅ tavily_finance_search + get_cls_news |
| midday | create_react_agent（复用 morning 工具组） | ✅ 同上 |
| event | create_react_agent | ✅ search_cls_news + tavily_finance_search |
| stock | create_react_agent | ✅ search_cls_news |
| alert（资讯情报子 Agent） | create_react_agent | ✅ search_cls_news + tavily_finance_search |
| sector | create_react_agent | ❌ 无搜索（行情/龙头工具） |
| wind_leader | create_react_agent | ❌ 无搜索（仅 get_wind_leaders） |
| hot_burst | create_react_agent | ❌ 无搜索（仅历史报告） |
| trend_score | create_react_agent | ❌ 无搜索（趋势工具） |
| **预见 agent** | create_react_agent + advisor 工具组 | ✅ 含 tavily_finance_search 等 |

**结论**：真正缺「按需搜索」的是 **review（大盘溯源）**——它是单次调用、没有工具，恰恰是北极星原话里「最需要资深分析」的地方。morning/event/stock/alert 反而早就有搜索工具了。这是一个必须写进下一阶段计划的反直觉事实。

---

## 1. 四个核心差距（探查确证）

### 差距 1：回改机制 —— 「有图纸，没装修」【确证】

北极星原话 §1.2 最核心的「想着想着发现前面不对，又返回去调整」，当前状态：

- `research/controller/`（revision / impact / sufficiency / stop_policy）+ `research/contracts/` 只是 **import 桥接**（re-export brain_v4 的契约和控制器）。
- **没有任何 worker 真实调用**：`build_revision_event` / `revise` / `ImpactResult` / `impacted_refs` / `evaluate_sufficiency` / `evaluate_stop` 在 `agents/` 目录下零引用（已 grep 核实）。
- 现在分析仍是「一口气往前写」，不会「写一半发现前面错，回头改」。

### 差距 2：方法论系统 —— 只有自写骨架【确证】

- 现有 5 张方法卡（market_trace / macro_overview / fundamental_market_conflict / policy_event_transmission / red_team_verification）是**自写的通用骨架**，内容是自己总结的研究步骤。
- 「从权威分析师（Howard Marks / 冯柳 / CFA 等）的思维框架提炼方法论」这件事**尚未开始**（north-star §6 明确这是长期探索方向）。
- 方法卡与 worker 之间是**静态路由**（method_selector 只映射 review→market_trace、morning→macro_overview），方法卡目前**没有被 worker 真正按卡驱动**（待探查：worker 是否真的读了方法卡内容并按其步骤执行）。

### 差距 3：跨期溯源 —— 数据通道没接【确证】

北极星 §2.5（老师补充）要「读过去 N 天的溯源结果（历史 attribution 序列），判断驱动是新的/持续的/消退的」：

- 预见 agent（`_run_foresight_agent`）**有搜索工具**（tavily/news），能搜政策/新闻/产业数据。
- 但 advisor 工具组里**没有「读过去 N 天大盘溯源结果」的工具**；`data_client` 只有 `list_stock_traces`（个股溯源列表），**没有「大盘 review 溯源历史序列」的读取接口**。
- 即：预见 agent 能「搜新闻」，但**不能「读历史溯源」**——§2.5 的「历史 attribution 序列」这条数据通道缺失。

### 差距 4：越用越聪明 —— 骨架没接电【确证】

闭环骨架（Judgment → ErrorTags → MethodCandidate → A/B 晋级）的代码都写好了，但**后半段没人调用**：

- 到期验证（`prediction_validator`）是**生产现役**，确实在跑 ✅。
- 但 `candidate_from_error_tags` / `candidate_from_error_axes` / `promote_after_ab` / `compare_method_ab` / `evaluate_method_card` / `verify_judgment` / `Verifier` 在 `src/` 下**均无真实调用**（已 grep 核实，只有纯函数 + 测试）。
- `variant_engine` **不消费 error_tags**（错误标签产出后没有下游消费者用它生成变体/方法候选）。
- `iterate/scheduler` 是 cron 定时跑「建案例 + 回放评分」，但「错误标签 → 方法候选 → A/B 晋级」这条 P4 新链路**没有接进这个 cron 流程**。

---

## 2. 骨架能力的真实接线状态（一览）

| 能力 | 代码载体 | 是否接线到 worker | 开关 |
|---|---|---|---|
| 竞争假设 + 反证（P0） | debate_gate | ✅ 已接 review | `review_v4_enhancement`（默认 false） |
| 单写者（P0） | judgment_writer + risk_override | ✅ 已接 review | 同上 |
| 方法卡（P1） | 5 张 YAML + method_selector | 🔶 静态路由已接，但方法卡是否真驱动分析待查 | — |
| 协作分档位（P3） | route_collaboration + run_collaboration | ✅ 已接 review._maybe_collaborate | `review_collaboration_enabled`（默认 false） |
| 预见 agent（P2） | _run_foresight_agent | ✅ 已接 run_predict | `prediction_foresight_enabled`（默认 false） |
| 错误分类（P4） | ErrorAxis + RAG 检索 | ❌ 无人真实调用（仅测试） | — |
| 验证剥离（P4） | verification_score | 🔶 evaluate_verification 被 iterate 用，但方向轴/检索未被用 | — |

> 注意：所有新能力都默认关（feature flag false），旧链路零回归，这是正确的；但「接了但默认关」≠「能跑」。下一阶段要区分「接线完成待开启」和「只写了函数没人调」。

---

## 3. 待探查点（尚未查清，下阶段需先查再讨论）

1. **sector / wind_leader / hot_burst / trend_score 是否需要按需搜索？** 它们的定位可能是「轻量/定向」，本就不需要深度搜索——需对照北极星 §2.2「不是全部功能都需要资深分析」确认边界。
2. **协作档位 2/3（轻量协作 / 红队）是否真能跑通？** `spawn_analysts` 是否真调 brain_v4 的 analyst kernel（run_analyst），还是只是桩？红队（档位 3）有没有真实触发路径？
3. **方法卡 A/B 回放「接线」具体差在哪一步？** 口径 4 说「留待下一轮」，但具体是「方法卡喂不进 replay_runner」还是「缺一个调度入口」，需要查。
4. **「验证结果 → 错误标签 → 方法候选」这后半段该由谁接？** 现在 evaluate_verification 被 iterate/run_case 用，但 error_tags 产出来没人消费——这是越用越聪明闭环的关键断点，需要先定「谁来消费」再谈实现。
5. **方法卡是否真的驱动了 worker 的分析？** method_selector 只是返回一个 method_id 字符串，worker 拿到 method_id 后是否真的加载方法卡、按其 research_steps/evidence_requirements 执行？还是 method_id 只是个标签？

---

## 4. 下一阶段讨论的切入点（只列问题，不写方案）

1. **回改机制接到哪个 worker、以什么粒度触发？** 这是北极星原话最核心、也最难的一块，必须想清楚「什么时候回改、改多大范围、怎么留痕」再动手。
2. **review 要不要从「单次 ainvoke」升级为「ReAct + 按需搜索」？** 这可能正是「分析深度不够」的直接原因——review 现在连搜索工具都没有。
3. **越用越聪明的断点（error_tags 没人消费）该在哪个环节补上？** 是接进 iterate 的 cron 流程，还是另起一条验证学习链路？
4. **「读了但没用」的方法卡怎么变成「真的按卡驱动」？** 方法卡现在可能只是标签，没有真正约束分析行为。

---

## 5. 共享层三层对照与参考建议（2026-11-28 讨论）

### 5.1 现状共享层（已经有什么）

| 层 | 现状载体 | 成熟度 |
|---|---|---|
| 状态层 | `state/schema.py` 的 AgentState | 已是 LangGraph `TypedDict + Annotated + add_messages`，有 fact/hypothesis/judgment 三层骨架 |
| 工具层 | `tools/registry.py`（register + get_tools） | 已有「按 category 共享工具」基础 |
| 服务层 | `services/`（100+ 文件） | 事实共享，但扁平无分层（event_* 20+ / rhythm_* 10+ / prediction_* 7+ 全平铺） |
| 记忆层 | `memory/`（checkpointer / preferences / session_store） | 最薄，无 V4 式记忆 |

**还要抽离的尾巴**：P1 已抽 morning 双层输出到 `services/dual_layer.py`，但 worker 仍有残留重复（event `_validate_podcast_brief` 3 参数版、midday_persister `_is_degraded_report`）。

### 5.2 V4 的三个可参考点

1. **公共状态 vs 私有状态分离（§2.8）**：公共状态（父图）只存可回放规范状态（CaseFile / EvidenceLedger / HypothesisGraph / CouncilDecision 等 14 契约）；私有状态（子图）存分析师 scratch/messages/工具轨迹，**不复制到共享 state、不存原始思考过程**。
2. **单写规则 + reducer 通道（§2.8）**：并行只允许追加 6 个 reducer 通道（submissions/objections/belief_updates/influence_edges/usage/errors）；`HypothesisGraph/CausalGraph/CouncilDecision` 禁止并行写，单写者独占，同 ID 冲突不「后到覆盖」。
3. **六类记忆（§10.1）**：FACT（append-only）/ CLAIM（版本化）/ JUDGMENT（版本化）/ CASE（验证后生成）/ METHOD（离线发布线上只读）/ GOV（全量审计）。P4 已落 `memory_kinds.py` 常量，但未真正实现。

### 5.3 TradingAgents 的 AgentState —— 现状已在用这个模式

- TradingAgents：继承 LangGraph `MessagesState`，`Annotated + reducer` 定义共享字段，13 角色接力写各自 report（market_report / sentiment_report / …），下游角色读这些字段。
- 现状 `state/schema.py` 已是 `TypedDict + Annotated + add_messages` 同款模式，即**已参考 TradingAgents**。
- 三者对照：

| 维度 | TradingAgents AgentState | V4 §2.8 | 现状 AgentState |
|---|---|---|---|
| 共享状态 | 一个 state 接力写 | 公共（父图）+ 私有（子图）分离 | 一个 state，偏对话/路由 |
| 字段语义 | 各写各的 report | 14 个研究契约 | fact/hypothesis/judgment 三层骨架 |
| reducer | add_messages 追加 | 追加通道 + 单写字段 | add_messages + NotRequired |
| 单写规则 | 无 | 有（关键字段单写者独占） | 无 |

**结论**：TradingAgents 的 AgentState 是「共享接力写」的简单版，现状已有底子；V4 §2.8 是进阶版（公共/私有分离 + 单写规则），更匹配北极星「单写者裁决」——值得吸收的是 V4，不是 TradingAgents 的「谁都能写一个 state」。

### 5.4 参考建议（方向，非方案）

1. 记忆层最该补：FACT（事实账本）+ CASE（历史结果）先做实。
2. 状态层吸收 V4 公共/私有分离 + 单写规则（北极星「单写者裁决」在状态层的落地）。
3. 工具层补 provenance 信封（来源/三时间/质量/错误），支撑「留痕」。
4. 服务层分层归桶（数据/事件/研判/节奏），工程整理，优先级低于前三条。

---

## 6. 待讨论事项总清单

> 汇总本文全部待议点，供下一阶段逐项讨论。**A/B/C 需讨论定方向，D 已定案只需排期，E 需先探查再讨论。**

> **讨论顺序（2026-11-29 已定）**：B5（含 E17 前置探查）→ C7 → C9 → C8 → C11 → C13。D14/D15/F21 是排期执行项、穿插不占讨论。D16/E18/E19/E20 已被 A4/B6 覆盖，可划掉。

### A. 四项核心差距（怎么补，需讨论）

1. 回改机制：接到哪个 worker、以什么粒度触发、怎么留痕？
2. 按需搜索：review 要不要从「单次 ainvoke」升级为「ReAct + 搜索」？sector / wind_leader / hot_burst / trend_score 是否本就不需要搜索（确认边界）？
3. 跨期溯源：怎么给预见 agent 加「读过去 N 天大盘溯源」的数据通道？
4. 越用越聪明：error_tags 产出来没人消费，断点该在哪个环节补上？

### B. 骨架能力的「接了但默认关」如何灰度启用（需讨论）

5. P0 反证+单写者 / P3 协作分档位 / P2 预见 agent —— 都「已接但 flag 默认关」，什么时候、怎么灰度开启？
6. 方法卡「读了但没用」怎么变成「真的按卡驱动」（method_selector 现在只返回 method_id 字符串，是否真加载方法卡并按其步骤执行）？ ✅ **框架已定稿**（2026-11-29，`2026-11-29-b6-method-card-drive-spec.md`）：配置驱动 + 结构化声明（Config 层）+ 通用/特定分层 + 分 4 阶段（定形态→补缺→打通→硬化机制），待分阶段执行。
   - **进展（2026-11-29，阶段 1-3 已落地）**：
     - 阶段 1（`23276ddf`）：`research/methods/card_schema.py` 定义 `MethodCard`/`CheckDecl`（元数据+软约束+硬约束，`method_kind=general|specific`）；删 4 张占位卡，重写 `market_trace.yaml` 为结构化硬约束，新增通用卡 `general_verification.yaml`；`load_method_card` 走 schema 校验；`morning→macro_overview` 路由移除。
     - 阶段 2（`a7b6e301`）：`research/methods/checks.py` 落地第一批 4 个确定性算子（evidence_traceable / time_order / evidence_weight / evidence_sufficiency）；`research/stop_check.py` 读 `stop_conditions` 做纯规则检查（禁 LLM、只报不改）。
     - 阶段 3（`b7d3c09c`）：`research/methods/card_interpreter.py` 解释器；`debate_gate` 读 `falsification_conditions`（失败确定性降置信）、`validate_trace_against_snapshot` 读 `evidence_requirements`（写死规则先跑兜底）、生成期校验也带卡——「换卡 = 改 YAML，节点行为跟着变」由测试锁死。
     - 总开关 `method_card_drive_enabled` 默认 `false`（零回归），待灰度开启。
   - **阶段 4（`442f3471`）只落文档 `research/methods/HARDENING.md`（YAGNI）**：4 个算子刚落地、开关默认关、零生产使用数据，暂不实现下沉工具。
   - **阶段 4 工具落地需另开 spec**：`list_hardenable_checks()`（只读扫描、只提示不自动下沉）+ `CheckDecl.hardened` 字段。触发条件：任一 check 在 ≥2 张方法卡稳定使用 ≥8 周，且冻结案例回放证明「声明式检查」与「硬编码检查」逐例一致。在此之前不新增字段/工具，也不自动下沉。

### C. 共享层设计（本次新讨论）

7. 记忆层补什么：FACT / CASE 先做实？
8. 状态层是否吸收 V4「公共/私有分离 + 单写规则」？
   - **进展（2026-11-29）**：单写规则已落地（阶段 1+2，提交 `a21aeb5d` / `7450c0ba`）——`AgentState.judgment_layer` 挂 `judgment_single_writer` reducer：首写/空写允许，已存在时非授权覆盖抛冲突；回改携带 `_revision_event` 解锁并累积留痕，凭证复用 A1 `RevisionEvent`（L4 不反向依赖 L2，状态层结构镜像 + 测试锁死字段集合）。探查坐实：全仓无生产节点写 `judgment_layer`，LangGraph 首写不经过 reducer，运行时惰性、零回归。
   - **阶段 3 已评估（2026-11-29）**：判定「现状已够用，本轮不落地」——fact/hypothesis 全仓零生产读写；worker 无原地写 state、scratch 为节点局部变量；图路径丢弃未声明键、直调路径显式消费，公共/私有已事实分离。将来触发条件（首个写入者 / `analysis_reports` 并发同 key / state 复用或原地写 / 协作档位 2/3 开启）与最小方案见 C8 spec §8。
9. 工具层是否补 provenance 信封？
10. 服务层是否分层归桶？
11. 工具是否改按「能力维度」（取行情/搜新闻/算指标）组织，而非「业务 category」硬绑一个全集？需区分「权限边界（要固定）」vs「候选池边界（可能力维度+检索）」，见 §7。
12. 四层分层（状态/工具/服务/记忆）是否写入总纲、怎么定义各自职责边界与共享规则？
13. 投影层是否独立成层/目录？现状投影逻辑（同一判断 → 长文/卡片/语音/通知）散在各 worker 与 briefing，六层里只能算「层1 交互」的一部分，无独立载体（盘点新发现，见 code-layering-inventory §八）。
    - **进展（2026-11-29）**：阶段 1-2 已落地（`aistock-agent-py/src/aistock_agent/projection/`：产物契约 + `Projector` 接口 + 注册中心 + `long_form` 迁移 + `card`/`notification` 确定性渲染）；review 通过 `PROJECTION_LAYER_ENABLED`（默认 False）接线，开关两条路径逐字节一致。
    - **阶段 3 收口（2026-11-29）**：review 已接三形态；morning/alert 复用 projection helper；midday/event 已落**附加 judgment**（`content.midday_judgment` / `analysis_reports.event_judgment`），既有报告与 `final_response` 不变；event 反证（`event_transmission_counter`）透出到 judgment 供前端上屏。详见 `2026-11-29-c13-projection-layer-spec.md` §8。
    - **后续阶段（judgment-first，待排期）**：让 midday 的 `display_report / details / podcast_brief` 由 judgment 投影生成（long_form / card / notification），event 同构；需 flag + 黄金对比 + 前端迁移，另开 spec，不在本期做（避免报告质量漂移）。
    - **消费侧（2026-11-29）**：`aistock-app-api` commit `cbb2775` 已透出午报 `judgment`；`aistock-app-frontend` commit `a6588e61` 已接入事件反证上屏；午报 tags 改动随 App 并行 briefing 重构提交；`aistock-frontend`（Web）本轮未同步，待后续补事件反证/午报卡。

### D. 已定案待落地（无需再讨论，只排期）

14. 口径 1：overconfidence 用 agent 自报置信度。 ✅ **已做**（`17880608`）：review 暴露 `confidence`、replay_runner 回传、evaluate_attribution 改用 `_structured_confidence(agent_structured)`（不用 GT 置信度）。
15. 口径 2：重大事件才搜（预见 agent 搜索触发加量级门槛）。 ✅ **已做**（`24521f9a`）：severity=high 走 ReAct 搜索、否则单次推理省 token。
16. 口径 4：方法卡 A/B 回放接线。 ✅ **已被 A4 覆盖**（`method_learning.run_method_ab` 双臂回放 + compare + promote）。

### E. 待探查点（先查再讨论，避免再「说反」）

17. 协作档位 2/3 能否跑通：spawn_analysts 是否真调 brain_v4 analyst kernel。 ✅ **已探查**（B5 runbook 前置事实）：`spawn_analysts` 真调 `run_analyst_async`（真模型、max_steps=4、token_budget=12000、90s 超时），非桩；档位 2/3 由 `collaboration/router.py` 确定性路由。
18. 方法卡 A/B 回放「接线」具体差哪一步？ ✅ **已被 A4 覆盖**。
19. 「验证结果 → 错误标签 → 方法候选」后半段该由谁接？ ✅ **已被 A4 覆盖**（`aggregate_error_axes → candidate_from_cluster → run_method_ab`）。
20. 方法卡是否真的驱动了 worker 分析？ ✅ **已被 B6 覆盖**（阶段 3 打通：方法卡硬约束字段驱动 debate_gate/validate/stop_check）。

### F. 待收口（六层边界稳定后统一处理）

21. 11 个 worker 的模块 docstring 补「层2 编排」标注。 ✅ **已做**（`17880608`）：16 个 worker docstring 标题行补「 · 层2编排」。

---

## 7. 错误分类思路的迁移边界（「分类该不该改」的统一判断）

> 2026-11-28 讨论产出。错误分类那次把「固定枚举」改成「方向轴 + 自由诊断 + RAG 检索」的**本质**，是把「分类」拆成两样东西：**稳定的轴（聚合/过滤/检索索引）+ 开放的实例（捕捉细节/检索 query）**。这个思路能不能迁移到别处，取决于该分类「给谁看、干什么用」。

### 7.1 判断标准：投影分类 vs 反思分类

| | 对外投影分类 | 对内反思分类 |
|---|---|---|
| 例子 | review 的 4 类 category | error_tags 的 8 个方向轴 |
| 给谁看 | 前端 / 下游 briefing / 复盘统计 | 系统自己（检索方法、聚合错误） |
| 要求 | **必须稳定枚举**（下游硬依赖） | 轴稳定即可，实例可开放 |
| 适不适合「轴 + 自由」 | 轴固定，实例也得固定 | ✅ 轴固定 + 实例自由 |

**一句话**：错误分类能这么改，是因为它是「内部反思、需要检索、实例开放」；「对外投影」的分类不能照搬。

### 7.2 迁移结论（已讨论）

1. **市场溯源 category（review 4 类）**：4 类轴是「投影轴」，不能动（P2 已定）；但「轴 + 自由」已由 P0 的 `custom` 槽兜住——即现状已是「固定 4 轴 + 自由槽」，与错误分类同构，**不用大改**。若再讨论，只讨论「4 轴内是否允许更细自由归因」（当前 custom 已覆盖）。
2. **工具 category**：category 兼任了两个职责，要拆开——
   - **权限边界**（谁能碰哪些工具/数据）→ 必须固定，保留。
   - **候选池边界**（agent 运行时用哪个工具）→ 现状是「业务场景 category 硬绑一个全集」，可改为「能力维度 + 检索」（工具带能力描述，agent 按需选）。
   - 注意：LangChain `create_react_agent` 本身已是「agent 自选用哪个工具」，category 只是候选池边界；真正问题是「边界按业务场景划，而非按能力划」。
   - **C11 进度与阶段 3（2026-11-29 更新）**：阶段 1（能力标签元数据）、阶段 2（`get_tools` 按能力筛选 + 8 个 worker 静态声明）、阶段 3（权限硬门禁 policy gate）均已落地，设计/实施记录见 `2026-11-29-c11-tool-capability-tags-spec.md` §8/§9。阶段 3 采用「category ∩ capabilities」候选池 + `AGENT_TOOL_POLICY` 精确工具名白名单，flag 默认关、开启后默认拒绝。**仍未做**：跨 category 重复 register 的消除（与安全门禁无关，单独排期）；做之前不要继续削 category 或删 register。

