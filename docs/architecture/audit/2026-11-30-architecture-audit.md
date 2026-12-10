# aistock Python 推理层 · 架构现状审计（2026-11-30）

> **定位：项目总纲 / 架构现状审计（14 章）**。基线提交 `4127b596`；后续代码变化以 `integration-status.md` + `docs/架构清单/` 为准。
> **2026-12-10**：D1 接入状态已更新到 `integration-status.md`；本文保持 11-30 基线，不逐 worker 改写。
>
> 探查对象：`D:/aistock/aistock-agent-py`（Python 推理层，`src/aistock_agent/`，69,135 行 `.py`）
> 基线提交：`4127b596 feat(tools): C11 阶段3 工具权限硬门禁（默认关、fail-closed）`
> 探查方式：只读。读背景文档 + 逐文件阅读 + 全仓符号 grep + 运行分层适应度测试（只运行，不改代码）。
> 路径约定：下文 `path:line` 均相对 `aistock-agent-py/src/aistock_agent/`；背景文档路径相对仓库根。
> 事实纪律：本文只写「代码里能搜到/能读到」的证据；无法从代码与仓库配置确认的，统一标注「未核实」。
>
> **2026-12-02 复核（当前 main `148ea64c`）**：本审计是基线 `4127b596` 的快照；基线后 main 已有 94 个提交、`src/` 120 个文件变化（+9786/−1627）。与本文直接相关的后基线变化：morning T1 已接研究内核（`morning.manifest.yaml` 的 `research_kernel: t1`；`morning.py:27-31,773`；`morning_t1.py:920`）；prediction / sector_trace 已补 judgment lineage 写者（`prediction_service.py:1248`、`sector_trace.py:406`）。正文 14 章未重写，后基线状态以 `integration-status.md` 与 `docs/架构清单/` 为准。
>
> 生产核查（2026-12-02，SSH `aistock@121.37.46.229`）：`review_research_shadow` / `review_shadow_full_report` / `morning_judgment_shadow` / `morning_t1_shadow` / `langfuse_enabled` = true；review 影子 2 日 7 run（1 invalid，已定位 `SEARCH_02_02` 中基协新规误判并加境内标记，待复验），morning 合同影子 1 日、T1 0 次；`data/flag_gates` 不存在；`prediction_records` verified 837。12-01 及以前报告由旧代码生成，存量多无规范 ID（12-02 01:25 重启后待下一轮）。

**背景文档（已读）**

- `docs/archive/2026-11/architecture-legacy/2026-11-28-research-kernel-architecture-design.md`（历史设计，brain_v4 新架构已放弃）
- `docs/brain-v4/north-star.md`（§1 用户原话 / §2–§6 推导）
- `docs/archive/2026-11/architecture-legacy/2026-11-28-next-phase-gap-inventory.md`（历史差距清单）
- 辅助：`docs/archive/2026-11/architecture-legacy/2026-11-28-code-layering-inventory.md`、`docs/archive/2026-11/brain-v4/README.md`

---

## 0. 结论摘要（先看这 10 条）

1. **（基线口径）研究内核只接在 `review` 一个 worker 上。** 16 个 worker 文件中，只有 `agents/workers/review.py:45-68` import 了 `research.*`；`event` 的「反证 + 单写者」是自研同形实现（`agents/workers/event.py:520-563`），不是共享内核；`prediction` 走独立 ReAct，不接内核。**2026-12-02 复核：morning T1 已接**（`morning.manifest.yaml` 的 `research_kernel: t1`；`morning.py:27-31,773`；`morning_t1.py:920`），当前研究内核消费者为 review 3 档 full（`review.manifest.yaml` 已改 `full`）+ morning T1。
2. **supervisor 图里没有研究循环，也没有 review。** `graph/builder.py:41-63` 只挂 supervisor + 10 个交互节点，`supervisor → agent → END` 一步结束；`review` 的 `intents=()`（`agents/registry.py:119-122`），只能被调度器/事件/API 直调。所谓「主链路」不是 LangGraph 图，而是 `review.py` 内的 async 函数流水线。
3. **研究内核在默认配置下是「全暗」的。** `review_v4_enhancement / review_on_demand_search / review_local_revision / review_collaboration_enabled / projection_layer_enabled / method_card_drive_enabled` 默认全 `False`（`config.py:508-615`）；仓库内生产配置（`.env.production`、`agent.env.production`、`deploy/ecosystem.config.json`）也未设置这些变量。默认运行时 review 仍是「一次 LLM 生成完整 JSON + 确定性校验」。生产 `.env.production` 另开 `REVIEW_RESEARCH_SHADOW / REVIEW_SHADOW_FULL_REPORT / MORNING_JUDGMENT_SHADOW / MORNING_T1_SHADOW=true`，但上述增强变量仍未设置。
4. **flag 不是彼此独立的。** A1 回改、P3 协作、C13 投影、`stop_check`、`risk_override` 全部写在 `_enhance_trace_v4_inner` 内（`review.py:633-711`），而该函数只在 `review_v4_enhancement=True` 时被调用（`review.py:1816`、`2059`）。即：只开 `review_local_revision` 或 `review_collaboration_enabled` 没有任何效果。
5. **目标架构的「充分性审查」和「问题定义」两环没有接线。** 截至基线，`research/controller/sufficiency.py:86 evaluate_sufficiency`、`research/controller/stop_policy.py:50 evaluate_stop`、`research/problem_definer.py:27 define_problem` 全仓零生产调用（仅定义/测试）。2026-12-02 复核：`evaluate_sufficiency` 已接到 review 充分性门（`review.py:1061-1071`，需 `review_on_demand_search ∧ review_sufficiency_gate_enabled`，默认 false）；`evaluate_stop` / `define_problem` 仍零生产调用。
6. **「单写者」实际只写叙事字段，不裁决候选/主链。** `research/judgment_writer.py:20-25` 是薄兼容入口，真正实现在 `projection/long_form.py:77-166`；它只回写 `attribution_summary / scenarios / invalidation_conditions / observation_items`，候选、`primary_chain_id` 仍来自基础 LLM 输出。
7. **投影三形态只落地了 long_form 和 card。** `card`/`notification` 投影器已注册（`projection/registry.py:36-38`）；2026-12-02 复核 `card` 已接 review `_render_review_card`（`review.py:2755-2762`，写入 `display_report.card`），`notification` 仍零生产调用。`projection_layer_enabled` 只是「judgment_writer 包装 vs 直接 projector」的开关，两条路径最终都走 `render_long_form_narrative`。
8. **预见 agent 的触发链是通的，但默认没开。** `review_done → PredictionConsumer → predict_from_trace → run_predict`（`domain/event/event_consumers.py:476-522`、`prediction_service.py:1238`）；`prediction_foresight_enabled=True` 时走 `create_react_agent` + `advisor` 工具组（含跨期溯源工具 `read_historical_market_traces`），否则单次 LLM。该 flag 默认 `False`。
9. **离线闭环「到期验证」在跑，「方法学习」半通。** `prediction_validate` 16:00 生产在跑（`domain/jobs.py:1219`、`verification/prediction_validator.py:1023`）；2026-12-02 生产核查 `prediction_records`: verified 837 / pending 390 / skipped 12。error_axes → draft 候选 → 离线 A/B → `ab_passed` 已实现且可由 iterate 周 job 触发（`iterate/scheduler.py:56-66`、`iterate/method_learning.py:647-736`），但被 `iterate_enabled`/`method_learning_enabled` 双 flag 关住，且晋级只落盘、改生产卡仍是人工 YAML。
10. **六层边界「大体成立」，但 fitness test 看不见 L2→L1。** `tests/unit/test_architecture_layering.py` 3 项全过（实测 `3 passed in 7.78s`），但 `FORBIDDEN` 没有给 L2 配任何禁止项（`test_architecture_layering.py:53-60`），所以 `research → projection`（L2→L1）与「单写者住在 L1」都不会失败。

---

## 1. 运行时全景：触发面、路由、执行、事件

### 1.1 四条触发面（并存，不走同一张图）

| 触发面 | 入口 | 证据 | 说明 |
|---|---|---|---|
| HTTP Chat / 报告触发 | `api/routes.py` | `/chat/*` 走 `compile_chat_graph()`（`api/routes.py:54-61`）；`/trigger/review*` 直接调 worker（`api/routes.py:930-975`、`1801-1844`） | Chat 有独立 chat 子图；报告触发绕过 supervisor |
| 定时调度 | `domain/jobs.py:1100 register_all_jobs` | 30+ job；`quick_snapshot_enabled` 决定 review 事件链或旧串行链（`domain/jobs.py:1267-1302`） | 调度引擎在 `common/scheduler.py`，业务任务在 `domain/jobs.py` |
| 事件消费 | `domain/event/event_consumers.py:927-949` | 7 个消费者：review_quick/review_full/snapshot/iterate/broadcast/prediction/sector_trace | 只在 `quick_snapshot_enabled=True` 时启动（`main.py:96-118`） |
| Node 侧 Stream（个股溯源/洞察） | `main.py:124-175` | `STOCK_TRACE_CONSUMER_ENABLED`、`INSIGHT_CONSUMER_ENABLED` | 独立 Redis db，不走 EventBus |

### 1.2 supervisor 图拓扑（不是「大一统图」）

`graph/builder.py:31-65`：

```
START → supervisor（quick_think 意图分类）
      → 条件路由（agents/registry.py 的 intents）
      → 10 个交互节点之一 → END
```

交互节点（`agents/registry.py:84-117`）：`general_agent / morning_agent / stock_analyst / sector_analyst / event_analyst / wind_leader_agent / broadcast_agent / hot_burst_agent / alert_agent / trend_score_agent`。
仅调度、不进图的（`intents=()`，`agents/registry.py:118-138`）：`review / rhythm_master / midday / midday_broadcast / iterate`。
`supervisor` 本身只做 LLM 意图分类，不调工具（`agents/supervisor/node.py:19-50`）。

**关键事实：`review` 不在 supervisor 图里；用户问「复盘」命中 `general` 兜底**，这是有测试锁死的历史行为（`agents/registry.py:36-43`）。因此「supervisor 路由 → 研究循环」在代码里不存在同一条链。

### 1.3 调度任务的两种执行方式

- `scheduler_task_runner_enabled=False`（默认）→ `domain/jobs.py:66-95` 按名懒加载 worker 并**直调 `run(state)`**；不经过 LangGraph，也不落任务执行记录。
- `True` → `agents/task_runner.py:156-200` 的 `run_agent_task`：直调 + 执行记录 + 传输层重试。
- `task_runner` 明确解释了「为什么不把 agent 套进图」：图会静默丢弃 `AgentState` 未声明的返回键（`agents/task_runner.py:16-38`）。
- 生产仓库配置未设置 `SCHEDULER_TASK_RUNNER_ENABLED` → 默认直调，**没有调度执行记录/重试**（`config.py:185-187`、`domain/jobs.py:52-63`）。

### 1.4 EventBus 晚间链（生产由 pm2 置 `QUICK_SNAPSHOT_ENABLED=true`）

```
15:30 review_quick ─┐
18:30 review_full  ─┴→ ReviewQuick/FullConsumer → run_review(quick/full)
                                          ├→ status=ok → publish review_done
                                          │     ├→ PredictionConsumer → predict_from_trace
                                          │     └→ SectorTraceConsumer → 板块溯源 + 级联板块预判
                                          └→ publish snapshot → Iterate → Broadcast
```

证据：发布 job `domain/jobs.py:772-821`；消费者 `event_consumers.py:177-290`；`review_done` 发布 `event_consumers.py:156-167`；7 消费者注册 `event_consumers.py:927-949`；消费者启动依赖 `quick_snapshot_enabled`（`main.py:96-118`）。
生产开启证据：`deploy/ecosystem.config.json:5,23` 与根目录 `agent.env.production:61-62` 均显式 `QUICK_SNAPSHOT_ENABLED=true`（`.env.production` 本身没写，需 pm2 env 补齐——这点容易被漏）。
`event_id` 幂等：`review_quick_{date}` / `review_full_{date}`；`review_done` 用 `review_done_{date}_{trace_id}`（`event_consumers.py:156-167`），quick 与 full 各发一次，下游按 `source_id=review:{date}` upsert。

---

## 2. 16 个 worker：功能定位、入口、推理形态、工具、研究内核

> 文件数 16（`agents/workers/*.py`，不含 `__init__.py`）；其中 14 个在 `agents/registry.py` 注册，`sector_trace` / `stock_trace` 由事件消费者/迭代器直接调用，不在 registry。

### 2.1 总表

| # | worker | 入口（文件:行） | 功能 | 推理形态 | 工具组 | 研究内核 | 投影 | flag |
|---|---|---|---|---|---|---|---|---|
| 1 | alert | `alert.py:496`（run）/ `:314`（stream） | 异动归因（3 子 Agent + Master） | 多 ReAct：`alert.py:92`、`:138` | `alert_news/alert_risk/alert_graph`（`:507-519`） | 无 | `reasoning_stream`（`:30`） | 无 |
| 2 | broadcast | `broadcast.py:191` | 晚间双人播报 + TTS | 单次 `llm.ainvoke`（`:279-283`） | 无 | 无 | 无 | 无 |
| 3 | event | `event.py:803` | 事件传导 5 步流水线 | 固定多步；Call2/3 ReAct `:437` | `event` 组 caps quote/news/relation（`:46-49`、`:436`） | **自研**反证 `:520`、单写者 `:540` | `projection.event.build_event_judgment`（`:28`、`:1088`） | `event_v4_enhancement`（`:1005`） |
| 4 | hot_burst | `hot_burst.py:132` | 机构调研热门股 | ReAct `:161` | `get_hot_burst_history`（`:160`） | 无 | 无 | 无 |
| 5 | iterate | `iterate.py:23` | 迭代偏差分析 | 纯代码，委托 `verification/iterate_analyzer.analyze`（`:32`） | 无 | 无 | 无 | `iterate_enabled`（job 层） |
| 6 | midday_broadcast | `midday_broadcast.py:110` | 午报双人播报 + TTS | 单次 LLM `:99-105` | 无 | 无 | 无 | 无 |
| 7 | midday | `midday.py:222` | 盘中报 | ReAct `:188`（quick） | `morning` 组（`:187`） | 无 | `projection.midday.build_midday_judgment`（`:28-31`、`:45-62`） | 无 |
| 8 | morning | `morning.py:882` | 晨报 + 重大涨跌推送 | ReAct `:116`，降级重试 `:104-127` | `morning` 组 caps news/quote（`:115`） | T1（2026-12-02 复核：`morning_t1.py`；基线时无） | `projection.dual_layer`（`:49-51`、`:127`、`:918`） | 无 |
| 9 | review | `review.py:1650`（run）/ `:1906`（run_review） | 收盘溯源归因（最完整） | 单次 LLM `:250` + 可选研究循环 `:412` + 增强链 `:633` | 研究阶段白名单 `tavily/cls news`（`:328-332`、`:386`） | **全部**（见 §3） | `long_form`（`:696-700`） | 8 个（见 §9） |
| 10 | rhythm_master | `rhythm_master.py:1509` | 节奏大师三/四时点档位卡 | 代码流水 + 结构化单次 `:1072` | 无 | 无 | 无 | `rhythm_mainline_enabled`、`rhythm_delta_enabled` |
| 11 | sector_trace | `sector_trace.py:285`（run_sector_trace）/ `:422`（run） | 主因板块事件层溯源 | 单次 + 解析重试一次 `:252-267` | 快照内部 Tavily（注释 `:304-305`） | 无 | 无 | 无 |
| 12 | sector | `sector.py:23` | 板块龙头 + 资金 | ReAct `:38` | `sector` caps quote/indicator（`:20`、`:37`） | 无 | 无 | 无 |
| 13 | stock | `stock.py:23` | 个股行情/资金/预测/新闻 | ReAct `:32` | `stock` caps quote/fundamental/news（`:20`、`:31`） | 无 | 无 | 无 |
| 14 | stock_trace | `stock_trace.py:237`（`StockTraceWorker.analyze`） | 个股异动溯源 | 结构化单次 + 一次纠错 `:247-253` | 无 | 无 | 无 | 无（配置项 `stock_trace_structured_output_method`） |
| 15 | trend_score | `trend_score.py:39` | 趋势评分 | ReAct `:54` | `trend_score` caps indicator（`:36`、`:53`） | 无 | 无 | 无 |
| 16 | wind_leader | `wind_leader.py:47` | 风口龙头 | ReAct `:67` | `wind_leader` caps quote（`:36`、`:66`） | 无 | 无 | 无 |
| — | prediction | `domain/prediction/prediction_service.py:743 run_predict` / `:1238 predict_from_trace` | 影响持续性 / 预见 | ReAct `:724` 或单次 `:833` | `advisor` 组 `:697`、`:723` | 无（独立实现） | 无 | `prediction_foresight_enabled`、`foresight_search_gate_enabled` |

### 2.2 重点 worker 细读

#### review（唯一走研究内核的 worker）

```
run(state) / run_review(...)
  ├─ 缓存命中校验（run 才有；`review.py:1673-1750`）
  ├─ build_market_trace_snapshot 冻结事实（`:1752-1780`）
  ├─ 现象 no_phenomenon/insufficient_data → 直接产降级 trace（`:1782-1799`）
  ├─ _generate_trace_entry（TokenMeter 外壳 `:427-438`）
  │    ├─ flag review_on_demand_search=False → 单次 ainvoke（`:483-485`）
  │    └─ True → _run_review_research（`:367-424`）→ run_research_loop
  │         → 研究小结 + EvidenceLedger → 汇总裁决（`:504-519`）
  ├─ flag review_v4_enhancement=True → _enhance_trace_v4（`:608-711`）
  │    ├─ debate_gate（`:660-666`）
  │    ├─ review_local_revision → apply_local_revision（`:667-693`）
  │    ├─ review_collaboration_enabled → _maybe_collaborate（`:694-695`）
  │    ├─ projection_layer_enabled → LongFormProjector.apply（`:696-698`）
  │    │   否则 judgment_writer（`:699-700`，内部仍走 projection.long_form）
  │    ├─ method_card_drive_enabled → stop_check（`:703-704`，只日志）
  │    ├─ risk_override（`:705`）
  │    └─ validate_trace_against_snapshot 复校（`:706-708`）
  ├─ 渲染 Markdown + ReviewArtifact（`:1840-1851`；run_review `:2081-2093`）
  ├─ archive → cache → DB（scheduler/manual 才写）（`:1853-1876`）
  ├─ 写库成功才补发 review_done（`:1877-1880`；helper `:1622-1642`）
  └─ 返回 evidence_ledger / revision_events（`:1887-1898`）
```

`run_review`（quick/full 事件入口）与 `run` 的差异：**增强调用没带 `extra_sources` / `revision_sink`**（`review.py:2059-2060` vs `run` 的 `1817-1823`）。后果：事件驱动路径里 `debate_gate` 无法引用 A2 检索证据（`SEARCH_*`），局部回改也无法留痕到 artifact。这是一处真实的两入口不一致（详见 §11）。

#### morning

- 入口 `morning.py:468`；ReAct `:87`；工具 `get_tools("morning", capabilities=("news","quote"))`（`:62`、`:86`）。
- 投影：`build_dual_layer_report`（`:98`）、缓存命中 `ensure_dual_layer`（`:504`）。
- 无 `research.*` import；没有证据账本、没有反证/单写者。P1 路线图写的「morning 加 gap_search」在代码中体现为 ReAct 自带 tavily，而不是 `research/on_demand_search` 的账本化检索。
- 调度：`scheduler_morning_cron = "50 8 * * 0-4"`（`config.py:199`）。

#### event

- 5 段固定流水线：Understanding（`:908`）→ Transmission（`:988`）→ History（`:998`）→ Investment（`:1025`）→ Podcast（`:1035`）。
- Call2/Call3 用 ReAct（`:437`），工具组 `event`（`:46-49`）。
- `event_v4_enhancement=True` 时插入 Call 2.5 反证（`:1005-1008`，实现 `:520-537`）与 Call 4' 单写者裁决（`:1009-1014`，实现 `:540-563`）；失败回退旧 Call4（`:1015-1022`）。
- 这套是 **event 自研**，不 import `research/`；因此「共享研究内核」在 event 上没有复用。

#### prediction（预见 agent）

详见 §5。

---

## 3. 研究内核 `research/`：逐节点输入/输出、接线、flag

### 3.1 节点总表

| 节点 | 文件:行 | 输入 → 输出 | 真实接线 | 控制 flag | 状态 |
|---|---|---|---|---|---|
| problem_definer | `research/problem_definer.py:27` | worker 名 → `ProblemDefinition` | **无生产调用** | 无 | 骨架 |
| method_selector | `research/methods/method_selector.py:45` | worker 名 → method_id | review 经 `method_prompt` / `_drive_method_card` 使用（`review.py:343-345`、`:359-364`）；method_learning 反查（`method_learning.py:745`） | `method_card_injection_enabled` / `method_card_drive_enabled` | 已接但仅 review |
| method_prompt | `research/methods/method_prompt.py:168` | method_id → prompt 小节 | `review.py:345`（研究 + 基础 prompt 注入 `:415`、`:462`） | `method_card_injection_enabled`（`method_prompt.py:159-165`） | 已接 |
| on_demand_search | `research/on_demand_search.py:801` | snapshot → (memo, EvidenceLedger) | `review._run_review_research`（`review.py:412-424`） | `review_on_demand_search`（`review.py:483`） | 已接 review |
| debate_gate | `research/debate_gate.py:71` | trace + snapshot → trace（补反证/降置信） | `review.py:660-666` | `review_v4_enhancement`（外层） | 已接 review |
| local_revision | `research/local_revision.py:566` | trace + snapshot → `LocalRevisionOutcome` | `review.py:669-682` | `review_local_revision` + **外层 master** | 已接但需双 flag |
| collaboration/router | `research/collaboration/router.py:93` | trace/snapshot/confidence → tier 0-3 | `review._maybe_collaborate`（`:583-592`） | `review_collaboration_enabled` + master | 已接但需双 flag |
| collaboration/executor | `research/collaboration/executor.py:213` | tier 2/3 → spawn 分析师 → 单写收敛 | `review.py:602` | 同上 | 已接但需双 flag |
| analyst_kernel | `research/analyst_kernel.py:581/756` | profile + task + model → `AnalystResult` | 仅 `collaboration/executor.py:123`（异步版） | 无独立 flag | 仅协作使用 |
| judgment_writer | `research/judgment_writer.py:20` | trace + snapshot + llm → trace | `review.py:700` | 在 master 内 | 兼容入口 → projection |
| risk_override | `research/risk_override.py:17` | trace → trace（只降置信） | `review.py:705` | 在 master 内 | 已接 review |
| stop_check | `research/stop_check.py:54` | trace + card → `StopCheckReport` | `review.py:704`（**返回值被丢弃，只落日志**） | `method_card_drive_enabled` + master | 半接 |
| token_meter | `research/token_meter.py:96` | LLM payload → 阶段用量/预算异常 | review 生成/增强各建一个（`:432`、`:617`）；研究循环用 `meter_config`（`on_demand_search.py:863`）；debate/long_form 用 `meter_kwargs` | `review_token_budget`（默认 0 = 只记账） | 已接 review |
| profiles | `research/profiles.py:39-163` | profile 名 → `RunProfile` | `analyst_kernel.py:39/584`、`collaboration/executor.py:116` | 无 | 仅协作使用 |
| sufficiency | `research/controller/sufficiency.py:86` | 假设/证据/边 → `SufficiencyReport` | **无生产调用** | 无 | 骨架 |
| stop_policy | `research/controller/stop_policy.py:50` | ledger + budget → `StopDecision` | **无生产调用** | 无 | 骨架 |
| revision/impact | `research/controller/revision.py:189`、`impact.py:43` | 假设/边 → 决策/影响集 | 仅 `local_revision.py:43-47` 使用 | 随 local_revision | 已接（间接） |
| contracts | `research/contracts/*` | 契约类型 | local_revision/analyst/verifier 使用一部分；deliberation 契约无消费者 | 无 | 部分使用 |

### 3.2 各节点细读

**debate_gate（反证）**
- 跳过条件：`attribution_status` 非 `confirmed/hypothesis` 直接返回（`debate_gate.py:91-92`）。
- 主假设：`primary_chain_id` → 首个 `supported`（`:61-68`）。
- B6 声明式反证：`card` 非空时先跑 `falsification_conditions`，失败即确定性降置信（`:101-119`）。
- LLM 反证：只允许引用 `snapshot.sources ∪ extra_sources` 的 id（`:121-157`），写回 `counter_evidence_ids` 并按等级只降不升（`:158-171`）。
- 失败降级返回原 trace（`:148-150`）。

**judgment_writer（单写者）**
- 兼容入口 `research/judgment_writer.py:20-25` → `projection/long_form.py:159-166 render_long_form_narrative`。
- 实际写入字段：`attribution_summary`（截 40 字）、`scenarios`、`invalidation_conditions`、`observation_items`（`long_form.py:120-134`、`:137-156`）。
- **不写候选、不选主链**。因此它是「叙事单写者」，不是 north-star §3.4 意义上的「最终判断单写者」。

**risk_override（保守覆盖）**
- 只处理 `confirmed/hypothesis` 且当前 `high`（`risk_override.py:25-28`）。
- 主假设有反证或存在 `unresolved_questions` → `high→medium`（`:30-35`）。无 LLM。

**on_demand_search（A2 研究循环 + 证据账本）**
- 预算常量：搜索 ≤3、轮次 = 搜索+1、单次 ≤5 条、条目 300 字、条目文本 2400 字（`on_demand_search.py:65-78`）。
- 严格 PIT：请求层 `end_date=as_of + filter_by_published_date`（`review.py:392-398`），结果层再按 `published_at` 精确到时刻复核；无发布时间一律不入账（`on_demand_search.py:16-22`、`:383-455`）。
- 账本 append-only：`EvidenceLedger.record`（`:383-455`）、`to_state`（`:457-459`）、`to_source_records`（`:461+`，`SEARCH_{seq:02d}_{idx:02d}`）。
- 工具包装：`wrap_evidence_tool`（`:603`）强制预算/去重/截断；`build_read_source_tool`（`:657`）提供「压缩后按需取全文」。
- 循环：`create_agent` + `WrapUpNudgeMiddleware` + `ModelCallLimitMiddleware(exit_behavior="end")`（`:845-852`）；被硬切后补一次无工具小结（`:883-886`）。
- 结果只作为「研究小结 + 账本」进入汇总裁决输入，不改写冻结快照的 `sources`（模块 docstring `:24-31`）。

**local_revision（A1 局部回改）**
- 只处理「有可追溯反证」且状态 `supported/weak` 的候选（`local_revision.py:605-612`）。
- 每条候选：构造 Hypothesis/CausalEdge → 算 `impacted_refs` → LLM 起草新陈述（`:639-647`）→ `revise()` 决策（`:655`）。
- `revise_hypothesis` 才改结构；改完立刻校验，失败回滚（`:669-701`）。
- 单假设 ≤2 次由 controller 管；run 级预算 `review_local_revision_max_per_run=4`（`config.py:534`）。
- 留痕 `RevisionEvent`（`:706-714`）。
- **反向依赖**：`_default_validate` 在函数内 import `agents.workers.review`（`local_revision.py:556-563`），研究层依赖 agents 层，是刻意避开循环依赖的工程妥协，但确实是跨层耦合。

**collaboration（P3 分档位）**
- 轻量 profile 恒 0：`LIGHT_PROFILES = chat/alert/hot_burst/broadcast/rhythm/rhythm_master/general`（`router.py:22-24`）。
- 路由顺序：轻量→0；`impact=high && confidence=high`→3；`conflict_score >= 阈值`→2；否则→1（`router.py:93-119`）。
- 默认阈值 1.0（只有「并列 supported」才升 2，`config.py:578`）。
- tier 2/3：`spawn_analysts` 用 `run_analyst_async`，每个分析师 4 步、12k token、90s（`executor.py:29-32`、`:101-138`）；然后 `converge_with_analysts` 单写收敛（`:141-210`、`:213-242`）。
- 收敛输出 summary + 三字段；分析师意见「参考不是证据」（prompt `:48-73`）。
- 注意：`converge_with_analysts` 的 `llm.ainvoke` **没有** `meter_kwargs()`（`executor.py:183-189`），协作收敛的 token 不进 review 的 TokenMeter；分析师内核用自己的 budget callback（`analyst_kernel.py:117-160`）。

**token_meter（北极星 §3.8）**
- `extract_usage` 三形态兼容；拿不到记 `unknown_calls`，不虚报 0（`token_meter.py:54-92`、`:133-145`）。
- 硬上限 1.2 倍，超限抛 `TokenBudgetExceededError`（`:147-156`）。
- `phase_scope` / `meter_kwargs` 无 meter 时 no-op（`:206-224`）。
- review 两处 meter：生成（`:432`）、增强（`:617`）；`review_token_budget=0` 默认只观测。
- 研究循环的 `ModelCallLimitMiddleware` 也按轮次硬终止（`on_demand_search.py:849-850`）。
- 未覆盖：协作收敛（上面）、预见 agent（`prediction_service.py:724-734` 没有 recursion/token 限制）。

**profiles**
- 8 档定义（`profiles.py:39-163`），但只有 `market_trace` 被 `collaboration/executor.py:29` 使用；`alert_hot/briefing_*/intraday/on_demand_deep/verify` 无生产消费者。
- `ledger_namespace`（`:174-180`）无生产调用。

---

## 4. 运行时主链路：目标五段 vs 代码实际

目标（§7.10）：`supervisor → 研究循环（problem_definer → method_selector → worker → 充分性 → 回改）→ 议事循环（分档位）→ 单写者 → 投影`。

| 链路段 | review | morning | event | prediction（非 worker 文件） | 其他 13 个 worker |
|---|---|---|---|---|---|
| supervisor 路由 | ❌ 不在图（`intents=()`） | ✅ 进图 | ✅ 进图 | ❌ 事件消费者 | 部分进图/仅调度 |
| problem_definer | ❌ 未调用 | ❌ | ❌ | ❌ | ❌ |
| method_selector | ✅（仅两 flag 开时） | ❌ | ❌ | ❌ | ❌ |
| 按需研究循环 + 账本 | ✅ `review_on_demand_search` | ❌（ReAct 自带搜索，无账本） | ❌（ReAct 自带搜索，无账本） | ✅ ReAct（无账本） | ❌ |
| 反证 | ✅ `debate_gate`（master flag） | ❌ | ✅ 自研 `_analyze_transmission_counter` | ❌ | ❌ |
| 充分性审查 | ❌ `evaluate_sufficiency` 零调用 | ❌ | ❌ | ❌ | ❌ |
| 局部回改 | ✅ `local_revision`（master+flag） | ❌ | ❌ | ❌ | ❌ |
| 议事分档位 | ✅ 档位 2/3（master+flag） | ❌ | ❌ | ❌ | ❌ |
| 单写者 | ✅ 仅叙事字段（master） | ❌ | ✅ 自研 Call4'（`event_v4_enhancement`） | ❌ | ❌ |
| 风险覆盖 | ✅ `risk_override`（master） | ❌ | ❌ | ❌ | ❌ |
| 投影 | ✅ long_form（flag） | ✅ dual_layer（非 registry） | ✅ `Judgment`（非 registry） | ❌ | ❌ |
| 到期验证 | ✅（独立 16:00） | — | — | ✅ `prediction_validate` | — |

**结论**：完整走通「研究循环→议事→单写者→投影」的只有 `review`，且需要 `review_v4_enhancement=True`（再加 A2/A1/P3/C13 各自 flag）。默认配置下没有任何 worker 走完整链。

---

## 5. 预见 agent（review_done → prediction）

### 5.1 触发链（已接）

```
scheduler 15:30/18:30
  → jobs._publish_review_quick_event / _publish_review_full_event（jobs.py:772-821）
  → ReviewQuickConsumer / ReviewFullConsumer（event_consumers.py:177-290）
  → run_review(quick|full)（review.py:1906）
  → status=ok 且 DB 可读回 → publish_review_done（event_consumers.py:156-167、:216、:272）
  → PredictionConsumer.handle（event_consumers.py:476-522）
  → predict_from_trace(trace_id, report_date)（prediction_service.py:1238-1308）
  → run_predict(trace, snapshot)（:743）
```

补充：`review.run()` 旧串行路径在写库成功后也会补发 `review_done`（`review.py:1877-1880`、helper `:1622-1642`）；无默认 bus 时只 warning（`:1633-1636`）。

### 5.2 run_predict 的两条执行路径

| 条件 | 路径 | 证据 |
|---|---|---|
| `prediction_foresight_enabled=False`（默认） | 单次 `llm.ainvoke`，用 `PREDICTION_PROMPT` | `prediction_service.py:805-810`、`:832-843` |
| `True` 且 gate 条件满足 | `_run_foresight_agent` → `create_react_agent(llm, get_tools("advisor"))` | `:712-740`、`:826-828` |
| `True` 且 gate 开启但现象不重大 | 仍单次，但复用 `PREDICTION_FORESIGHT_PROMPT` | `:814-826`、`:829-843` |

D15 量级门槛：`_is_major_phenomenon` 读 `snapshot.phenomenon_discovery.primary.severity >= foresight_search_gate_min_severity`（`:703-709`），仅当 `foresight_search_gate_enabled=True` 时生效（`:814-817`）。

### 5.3 工具组与跨期溯源

`_FORESIGHT_TOOL_GROUP = "advisor"`（`prediction_service.py:697`）。`advisor` 组实际注册：

- `get_hot_burst` / `get_hot_burst_history`（`tools/hot_burst_tools.py:159-160`）
- `get_global_markets`（`tools/market_tools.py:110`）
- `get_cls_news` / `search_cls_news`（`tools/news_tools.py:189-190`）
- `tavily_finance_search`（`tools/search_tools.py:92`）
- `get_leader_stocks`（`tools/sector_tools.py:171`）
- `get_quote` / `get_capital_flow` / `get_profit_forecast`（`tools/stock_tools.py:104-106`）
- **`read_historical_market_traces`**（`tools/trace_tools.py:106-130`，`expose=False`，注册 `:132-137`）

跨期溯源的数据通道：
- 工具实现 `read_historical_market_traces` 通过 `_loader_impl` 读历史（`trace_tools.py:57-60`）；
- 组合根在 `main.py:78-85` 注入 `domain.attribution.historical_trace_summary.load_trace_history`；
- 摘要来源：`node_api.list_analysis_reports("review", date)` 的 `content.market_trace.trace`（`historical_trace_summary.py:9-18`、`:47-52`）；
- 默认窗口 `regime_perspective_window=5`，上下限 1–20（`config.py:552`、`trace_tools.py:37-38`、`:63-72`）；
- 缺口显式披露 `missing_dates`（`trace_tools.py:96-100`）。

### 5.4 「趋势 vs 暂时」的落地方式

- prompt：`PREDICTION_FORESIGHT_PROMPT` 明确要求趋势/暂时、回归/持续/观望、双边对冲、三情景（`prompts/workers/prediction.py:109-162`）。
- **不新增固定字段**：用 `prediction_status + horizons[].phase` 表达定性，三情景复用 `conditions[]`，双边对冲复用 `risks[] + evolution_narrative`（`prompts/workers/prediction.py:107-108`）。
- schema：`PredictionResult` 含 `horizons/omitted_horizons/evolution_narrative/risks/conditions`（`schemas/prediction.py:155-197`）。

### 5.5 风险与限制

- 预见 ReAct **没有** `ModelCallLimitMiddleware`/token 预算/recursion_limit（`prediction_service.py:724-734`），多轮搜索存在成本失控风险；这与 north-star §3.8 的「每 run 硬上限」不一致。
- 搜索结果**不进证据账本**（没有 `EvidenceLedger`），不可回放、不可审计。review 的 A2 账本能力没有复用到预见 agent。
- 生产默认 `prediction_foresight_enabled=False`（`config.py:547`），所以当前生产实际走单次推理；除非服务器额外 env 覆盖（未核实）。
- `PredictionConsumer` 只在事件消费者启动时存在，而消费者依赖 `quick_snapshot_enabled`（`main.py:96-118`）；生产由 `deploy/ecosystem.config.json:23` 开启（仓库配置），服务器实际环境未核实。

---

## 5A. 跨功能联动：时间有序的判断 DAG（2026-11-30 设计）

> 目标：把**大盘链**与**板块链**分开，各自按报告生成时间排序；联动 = 引用 + 关系 + 反证，不是合并报告。

### 5A.1 原则

1. 每个 profile 一个单写者，产出带 `judgment_id / profile / trade_date / as_of / data_cutoff / parent_judgment_ids / relation / evidence_ids` 的 `Judgment` 或 `BriefingEnvelope`。
2. 下游只读 `as_of <= 自己 data_cutoff` 的上游 artifact；父判断缺失时显式降级，不静默跳过。
3. 联动只加「引用 + 关系 + 矛盾记录」，不把多份报告拼成一份；投影层只渲染，不解释。
4. 报告生成时间不同 → 依赖必须按 DAG 排，不能所有 worker 互读原始报告。

### 5A.2 两条独立链（2026-11-30 修正）

```text
大盘链：review_full → 大盘 prediction
板块链：review_full → sector_trace → 板块 prediction
```

- **大盘预见只读大盘溯源**，不读 `sector_trace`。
- **板块预见只读板块溯源**，不读大盘预见。
- 两条链互不消费；`sector_trace` 的置信度只门控板块预见。

### 5A.3 依赖边（按现有调度）

| 时间 | 产出 | 读谁 | 关系 |
|---|---|---|---|
| 前晚 18:30 后 | 大盘链：review_full → 大盘 prediction；板块链：review_full → sector_trace → 板块 prediction | — | 次日 morning 的父判断（两条链都读） |
| 08:50 | morning envelope | 前晚 review_full + 大盘/板块 prediction、隔夜事件 | 盘前情景 |
| 09:00 | broadcast morning | morning | 只投影，不新增因果 |
| 12:05 | midday judgment | morning（必须 parent ids）、盘中数据 | confirm / weaken / revise / reverse |
| 12:15 | midday broadcast | midday | 只投影 |
| 15:30 | review_quick | morning + midday + 当日事件 | 初步验证/反驳盘前、盘中假设 |
| 18:30 | review_full | review_quick + event/sector/stock trace | 权威归因，写 parent ids |
| 18:30 后（板块链） | sector_trace | review_full | 板块级溯源 |
| 18:30 后（板块链） | 板块 prediction | sector_trace（confidence 门） | 板块预见只读板块溯源 |
| 18:30 后（大盘链） | 大盘 prediction | review_full | 大盘预见只读大盘溯源 |
| 晚间 | broadcast evening | `brief_evening`（review 的投影） | 只投影 |
| 次日 08:50 | morning | 前晚 review_full + 两条 prediction | 闭环 |

> **当前代码**：`PredictionConsumer`（大盘）与 `SectorTraceConsumer`（板块）本来就是两个独立消费组，链路方向已经正确（`event_consumers.py:476-546`）；缺的是 `SectorTraceConsumer` 内级联 `predict_sector` 没有 confidence 门。

### 5A.4 统一 Confidence

- 定义共享 `ConfidenceLevel = high | medium | low`，避免每个 schema 各写一份；review 沿用 `MarketTraceResult.confidence`。
- `SectorChainResult` 新增 `confidence: ConfidenceLevel`，由**确定性规则**派生：
  - `high`：`attribution_status=sufficient` + `missing_evidence` 为空 + ≥2 个独立来源 URL；
  - `medium`：`sufficient` + 1 个来源 URL；
  - `low`：`insufficient` 或 `missing_evidence` 非空。
- **板块 prediction 只在 `confidence in {high, medium}` 时级联**；`low` 跳过并记 `sector_prediction_skipped_low_confidence`。
- 门控 flag 默认 `false`，先影子观察再开；不使用 LLM 自报 confidence 代替确定性派生。
- 大盘 prediction 记录父 review 的 `confidence` 与 `parent_judgment_ids`，但默认不因 low 拒绝执行（gate 可选，默认关）。

### 5A.5 最小落地（L1+L2）

1. **L1 父子关系**：morning 产出稳定 `judgment_id`；midday 写 morning 的 id；review 写 morning+midday 的 id；大盘 prediction 写 review；板块 prediction 写 sector_trace。
2. **L2 关系语义**：midday/review/prediction 对父判断逐条标 `confirm / weaken / revise / reverse / explain / verify / carry_forward`；冲突写 `ContradictionEvent`。
3. **Confidence**：加共享类型 + `SectorChainResult.confidence` 派生 + 板块 prediction 门控（flag 默认 false）。
4. 暂不做 L3（facts 读取）、L4（prediction 父子）、L5（broadcast 改造）。

### 5A.5 现状缺口（以代码为准）

- `parent_judgment_ids` 已在 `Judgment` / `BriefingEnvelope` 声明，但全仓无人写入；`briefing_midday` 校验要求它非空（`research/contracts/briefing.py:81-85`）。
- `build_midday_judgment` 不写 `parent_judgment_ids`（`projection/midday.py:67-123`）。
- `PredictionResult` 没有 `parent_prediction_ids` 字段。
- `memory/facts.py` 有 `list_facts` / `list_facts_by_source` 读 API，但没有 worker 消费。
- `broadcast` 读 `brief_evening`（`agents/workers/broadcast.py:216`），`brief_evening` 由 `projection/briefing.py` 从 review 报告投影生成；不是原始 trace。

---

## 6. 投影层 `projection/`

### 6.1 source / view 契约

- `ProjectionSource`：`projection/contract.py:88-179`。字段：`trace + snapshot + extra_sources`；派生只读属性 `trade_date / card_title / notification_prefix / status / confidence / summary / primary_cause / counter_evidence / sources / next_steps / scenarios / invalidation_conditions`。
- `build_projection_source`：`contract.py:182-193`。
- `EvidenceRef`：`contract.py:23-?`（source_id/provider/title/url）。
- `JudgmentView` Protocol：`projection/base.py:19-48`；`Projector`（只读 render）`:51-56`；`TraceProjector`（可回写 apply）`:59-60`。
- **没有 `ProjectionView` 类型**；view 侧是 `JudgmentView` Protocol。

### 6.2 三形态

| 形态 | 实现 | 入口 | 输出 | 生产接线 |
|---|---|---|---|---|
| long_form | `projection/long_form.py:179-193` | `render` / `apply` | `str` / `MarketTraceResult` | ✅ review（`:696-698`）；但默认走兼容入口 `judgment_writer`（`:700`），最终同一实现 |
| card | `projection/card.py:17-44` | `render` | `str`（模板，≤3 条反证/下一步/来源） | ❌ 无生产调用（仅 tests） |
| notification | `projection/notification.py:16-36` | `render` | `str`（≤5 行） | ❌ 无生产调用（仅 tests） |

注册：`projection/registry.py:36-38`；取用：`get_projector`（`:25-33`）。全仓 `get_projector` 只有 `review.py:697` 一处。

### 6.3 其他投影/输出模块

- `projection/dual_layer.py`：morning 的双层输出（display_report + podcast_brief），`morning.py:40-45`、`:98`、`:504`；`domain/briefing/morning_persister.py:42` 用 `is_degraded_report`。
- `projection/midday.py`：`build_midday_judgment`（`:67`），`midday.py:28-31`、`:45-62` 使用；返回 `Judgment`。
- `projection/event.py`：`build_event_judgment`（`:55`），`event.py:28`、`:1088` 使用。
- `projection/judgment.py`：`Judgment` dataclass（`:43-77`），满足 `JudgmentView`，可被 card/notification 直接渲染。
- `projection/briefing.py`：`build_brief` / `build_and_persist_brief`（`:280-351`），从 DB 报告聚合 `brief.v1`；被 API（`api/routes.py:39`）、`domain/jobs.py:31`、`event_consumers.py:55` 使用。
- `projection/qa_briefing.py`：隔离 QA 的 Brief→Broadcast→Audio 编排（`:22`），`api/routes.py:40-43` 使用。
- `projection/reasoning_stream.py`：alert/graph 的推理流式文本（`:23`），`alert.py:30`、`graph/nodes/_reasoning.py:11` 使用。

### 6.4 投影层结论

- 「同一判断 → 多形态」只完成了 long_form；card/notification 是「有实现、有注册、无调用」。
- `projection_layer_enabled` 默认 False；开与关的差别只是调用路径（`projector.apply` vs `judgment_writer`），二者最终都走 `render_long_form_narrative`（`long_form.py:159-166`、`:188`），行为等价（C13 设计如此）。
- `projection/briefing.py` 实际在做「读 DB 报告并组装 brief」的编排/读模型工作，放在 L1 投影目录里偏「编排」，是边界模糊点（见 §10）。

---

## 7. 离线闭环 `iterate/ + verification/ + research/methods`

### 7.1 到期验证（生产现役）

- 入口：`verification/prediction_validator.py:1023 run_once()`；`backfill_no_data()` 在 pending 扫描前回补（`:1028`）。
- 调度：`domain/jobs.py:1026 _run_prediction_validate_task` → `run_once`（`:1031-1034`）；job 注册 `jobs.py:1219`；cron 16:00（`config.py:257`）。
- 统计出口：`_run_prediction_stats_task`（`jobs.py:1040`、注册 `:1229`），16:05（`config.py:259`）。
- 结果写回 Node `save_prediction`（`prediction_service.py:1299`），`source_type=market_trace`、`source_id=review:{date}`。
- `source_type=judgment` 被 16:00 验证环显式跳过（`prediction_validator.py:1059-1063`），走校准链路——意味着 V4 `judgment` 目前没有接这个验证门。

### 7.2 错误标签 / 方向轴

两层：

| 层 | 文件:行 | 产出 | 消费者 |
|---|---|---|---|
| 旧标签 | `verification/error_tags.py:18`、`:40` | `ErrorTag` 7 类（direction/cause/overconfidence/time_leakage/shallow/unsupported/insufficient_missed） | `verifier.py:101`（但 verifier 本身无生产调用） |
| 新方向轴 | `research/verification/error_tags.py:43`、`:87`、`:111` | `ErrorTag` + `ErrorAxis` | `iterate/evaluator.py:195-218` → `ScoreDetail.error_tags/error_axes`（`:365-389`） |

`ScoreDetail` 落盘：`iterate/run_case.py:458-475`（基线轮）、`variant_engine.py:573`；方法学习回读 `method_learning.py:110-118`。

### 7.3 方法学习闭环

```
iterate 日 job（16:30 产片 / 17:00 消费）
  → run_case → evaluate_attribution → ScoreDetail(error_axes)
  → experiments/*.json
  → 周 job method_learning（周日晚 18:00，仅 iterate_enabled + method_learning_enabled）
  → aggregate_error_axes（窗口 7 天、同轴 ≥3 次）
  → candidate_from_error_axes → draft MethodCandidate
  → run_method_ab（固定案例集，旧卡臂注入 vs 新卡臂注入）
  → compare_method_ab → promote_after_ab → ab_passed / draft
  → 落盘 data/method_candidates/...（不写生产 YAML）
```

证据：
- job 注册：`iterate/scheduler.py:28-76`（16:30/17:00；周 job 在 `:56-66`，仅 flag 开时注册）。
- 日任务：`_run_iterate_build_task`（`:79`）、`_run_iterate_daily_task`（`:148-182`）。
- 方法学习入口：`iterate/method_learning.py:647-736`；aggregate `:130-?`；候选 `:250`；A/B `run_method_ab` `:470-531`；`promote_after_ab` `:522`。
- A/B 判据：`research/methods/evaluator.py:122-170`（逐案例容差内不劣 + 均值不劣）。
- 晋级只落盘：`method_learning.py:616-635`（`candidate.json`/`ab_comparison.json`），注释明确「生产方法卡由人工修改」。
- AI 诊断：`method_learning_diagnosis_enabled` 默认 True（`config.py:608`），但只在 `method_learning_enabled=True` 时跑。

### 7.4 flag 灰度门控

- `iterate/flag_gate.py`：CLI `python -m aistock_agent.iterate.flag_gate gate ...`（`:11-17`），核心 `run_flag_gate`（`:187`），退出码 0/1/2（`:316-343`）。
- 判据复用 `compare_method_ab`；fail-closed（无案例/卡缺失/超时都不给「可开」）。
- **仅 CLI**，没有调度/CI 调用方；B5 的「开 flag 前先跑门控」目前是人工步骤。

### 7.5 方法卡现状

- 实际只有 2 张：`prompts/methods/market_trace.yaml`、`prompts/methods/general_verification.yaml`。
- 静态路由只有 1 条：`review → market_trace`（`research/methods/method_selector.py:28-30`）。
- `method_prompt.method_section_for` 默认关（`method_prompt.py:159-183`）。
- `method_card_drive_enabled=True` 时：
  - `evidence_requirements` 在 `validate_trace_against_snapshot` 里强制，失败重试一次（`review.py:1193-1206`、`:305-321`）；
  - `falsification_conditions` 在 `debate_gate` 里强制降置信（`debate_gate.py:101-119`）；
  - `stop_conditions` 在 `stop_check` 里检查，但 **review 丢弃返回值**（`review.py:704`），只落 warning 日志（`stop_check.py:82-87`）。
- 所以三张硬约束中，`evidence_requirements` 真正阻断/重试；`falsification_conditions` 只降置信；`stop_conditions` 只有日志。

### 7.6 离线闭环断点

| 断点 | 证据 | 影响 |
|---|---|---|
| `iterate_enabled=False` 默认 | `config.py:213-215` | 产片/消费 job 不注册 |
| `method_learning_enabled=False` 默认 | `config.py:590` | 周 job 不注册 |
| A/B 案例集手工钉死且默认空 | `config.py:597`、`method_learning.py:490-491` | 空则 `no_ab_cases`，不产 `ab_passed` |
| 晋级只落盘 | `method_learning.py:616-635` | 生产方法卡升级仍是人工 |
| `error_retrieval.retrieve_method_candidates` 无生产调用 | `research/verification/error_retrieval.py:169`（仅测试） | 口径 5 的 RAG 双路检索未接 |
| `verify_judgment / Verifier / VerificationRecord` 无生产调用 | `verification/verifier.py:76`、`:139`；仅 `research/verification/__init__.py:29-36` re-export | V4 judgment 结果验证未接 |
| `evaluate_method_card` 仅测试 | `research/methods/evaluator.py:75` | 方法卡结构完整性未进门禁 |
| `memory_kinds` 无消费者 | `research/verification/memory_kinds.py:14-49` | 六类记忆状态表无运行时用途 |

---

## 8. 记忆层 `memory/`

### 8.1 AgentState（短期状态）

- 定义：`memory/state/schema.py:130`（`TypedDict`）。
- 对话：`messages: Annotated[..., add_messages]`（`:149`）。
- 路由/基础：`intent/symbol/tag_code/analysis_reports/...`（`:150-174`）。
- 研究三层：`fact_layer`（`:182`）、`hypothesis_layer`（`:183`）、`judgment_layer`（`:184-186`，挂 `judgment_single_writer` reducer）。
- 证据账本：`evidence_ledger`（`:191`）；回改留痕：`revision_events`（`:194`）。
- 单写 reducer：`judgment_single_writer`（`:81-127`）；`_revision_event` 受控解锁，字段集镜像 A1 `RevisionEvent`（`:37-75`）。
- **落地状态**：`fact_layer` / `hypothesis_layer` / `judgment_layer` 全仓无写入者（grep 只在 schema 定义）；`evidence_ledger` / `revision_events` 由 review 返回（`review.py:1895-1897`），但**没有下游读取者**（grep 仅 state 定义 + review 写入）。
- `chat_schema.py`（`memory/state/chat_schema.py`）为 chat 子图状态。

### 8.2 facts 长期账本（FACT）

- `FactEntry`：`memory/facts.py:57-80`（fact_id/source_id/provider/source_level/occurred_at/captured_at/quality/content/query）。
- `derive_quality`：`:83-124`（primary/market_data/reporting × fresh/stale/expired，确定性）。
- `facts_from_evidence_ledger`：`:158-?`。
- 存储：`common/archiver.py:35 FACT_OUTPUT_DIR=docs/agent-outputs/facts`；写 `:177-197`（`{date}.jsonl`，append + fact_id 幂等）；读 `:229-232 read_fact_records`。
- 写路径：`review.py:529-565 _persist_fact_ledger`，flag `review_fact_ledger_enabled`（`config.py:521`），调用 `review.py:1883`（run）与 `:2151`（run_review）。
- 读路径：`memory/facts.py:280 list_facts` / `:297 list_facts_by_source` **生产零调用**（仅测试）。
- 结论：FACT 是「只写不读」的 append-only 账本；`memory_kinds` 却仍把 FACT 标为 `planned`（`research/verification/memory_kinds.py:17-24`），口径自相矛盾。

### 8.3 其他记忆设施

| 模块 | 用途 | 调用方 |
|---|---|---|
| `memory/checkpointer.py:125 get_checkpointer` | LangGraph 检查点（memory/sqlite/redis） | `graph/builder.py:15/91`、`graph/chat_builder.py:19/125`、`api/routes.py:34/468` |
| `memory/session_store.py:19/29` | Redis 会话消息 | **生产零调用**（仅 tests） |
| `memory/preferences.py:19/33` | 用户自选股缓存 | **生产零调用**（仅 tests） |
| `memory/cache/cache.py` | briefing/review/forecast 缓存 | morning/midday/review/prediction/skills 多处 |
| `memory/cache/report_cache.py` | 进程内报告缓存 | `api/routes.py:1504/1519`、`hot_burst.py:195`、`alert.py:302` |
| `memory/cache/search_cache.py` | 搜索缓存（有界 TTL） | `domain/jobs.py:354`、`forward_event_sources.py:15`、`event_scraper.py:32` |
| `memory/cache/redis_pool.py` | Redis 连接池 | `main.py:50/216`、`api/deps.py`、`api/routes.py` 等 |
| `memory/__init__.py` | 无导出 | — |

### 8.4 六类记忆落地状态（以代码为准）

| 类别 | 载体 | 状态 |
|---|---|---|
| FACT | `memory/facts.py` + `common/archiver.py` + review 写路径 | 有实现、写入需 flag、读取无消费者 → **半落地** |
| CLAIM | `AgentState.hypothesis_layer`（`:183`） | 只有字段，无写入/读取 → **未落地** |
| JUDGMENT | `AgentState.judgment_layer` reducer（`:184-186`）+ `ReviewArtifact.trace` | 无写入者；运行时判断只存在于 artifact → **未落地为记忆** |
| CASE | `iterate/case_builder.py`、`data/cases/` | 已落地（方法学习回放用） |
| METHOD | `prompts/methods/*.yaml` + `method_selector` | 已落地 2 张、1 条路由 |
| GOV | 无 | **未落地** |

`research/verification/memory_kinds.py:14-24` 的官方状态表把 CASE/METHOD 标 `landed`，FACT/CLAIM/JUDGMENT/GOV 标 `planned`；其中 FACT 与代码不符，已在上表纠正。

---

## 9. Feature flag 全貌

### 9.1 全部布尔 flag（`config.py`，共 33 个）

| 分组 | flag（行号） | 默认 | 控制什么 | 仓库生产配置 |
|---|---|---|---|---|
| 接入/运行时 | `stock_trace_consumer_enabled`（71） | True | 主进程内启动个股溯源消费者 | 显式 true（`deploy/ecosystem.config.json:22`） |
| | `insight_consumer_enabled`（95） | True | 自选股洞察消费者 | 显式 true（`:21`） |
| | `health_check_llm`（155） | False | /health/ready 是否探 LLM | 未设置 |
| | `chat_graph_enabled`（159） | False | 旧 chat 图回滚闸门 | 未设置；**路由已不读该字段**（`api/routes.py:58-59`）→ 事实失效 |
| | `tool_policy_gate_enabled`（165） | False | 工具×agent 硬门禁 | 未设置 |
| | `langsmith_enabled`（168） | False | LangSmith 追踪 | 显式 false（`.env.production:56`） |
| | `scheduler_task_runner_enabled`（187） | False | 调度任务走统一执行外壳 | 未设置 → 直调 |
| | `scheduler_enabled`（198） | True | 是否启动 APScheduler | 显式 true |
| | `quick_snapshot_enabled`（392） | False | review 事件驱动链（quick/full） | 显式 true（ecosystem `:23`、agent.env `:62`） |
| | `event_bus_pel_reclaim_enabled`（382） | True | EventBus PEL 回收 | 未设置（默认开） |
| 研究内核 | `review_v4_enhancement`（508） | False | review 增强链总闸（debate/回改/协作/投影/stop/risk） | 未设置 |
| | `review_on_demand_search`（516） | False | review 研究循环 + 证据账本 | 未设置 |
| | `review_fact_ledger_enabled`（521） | False | 证据账本落长期 FACT | 未设置 |
| | `review_local_revision`（532） | False | 局部回改 | 未设置 |
| | `prediction_foresight_enabled`（547） | False | prediction 改预见 agent（ReAct） | 未设置 |
| | `foresight_search_gate_enabled`（557） | False | 仅重大事件才 ReAct | 未设置 |
| | `review_collaboration_enabled`（575） | False | review 协作分档位 | 未设置 |
| | `event_v4_enhancement`（568） | False | event 传导链反证 + 单写者 | 未设置 |
| | `projection_layer_enabled`（583） | False | review 走 projector 而非兼容入口 | 未设置（两条路径等价） |
| | `method_learning_enabled`（590） | False | 方法学习周 job | 未设置 |
| | `method_card_injection_enabled`（601） | False | 方法卡渲染进 prompt | 未设置 |
| | `method_card_drive_enabled`（615） | False | 方法卡硬约束驱动检查 | 未设置 |
| | `method_learning_diagnosis_enabled`（608） | True | 方法学习 AI 诊断 | 未设置（但总闸关，实际不跑） |
| 离线 | `iterate_enabled`（215） | False | iterate 产片/消费 job | 未设置 |
| | `iterate_calibration_required`（231） | False | judge 校准闸门 | 未设置 |
| | `condition_met_event_llm_enabled`（280） | False | 条件成立判定的事件类 LLM | 未设置 |
| 节奏/事件 | `rhythm_verification_enabled`（310） | False | 节奏分支验证 job | 未设置 |
| | `rhythm_delta_enabled`（319） | False | 跨日变更归因 | 未设置 |
| | `rhythm_mainline_enabled`（321） | True | 节奏主线/仓位文案 | 未设置（默认开） |
| | `event_entity_enabled`（325） | True | 新闻→重大事件实体物化 | 未设置（默认开） |
| | `impact_sectors_precompute_enabled`（329） | True | 未来事件影响板块预计算 | 未设置（默认开） |
| | `event_scoring_llm_enabled`（359） | False | 事件抓取 LLM 评分 | 未设置 |
| | `gi_incremental_enabled`（364） | False | GI 盘中增量 | 未设置 |
| | `gi_admittance_enabled`（370） | True | GI 准入过滤 | 未设置（默认开） |
| | `gi_admittance_llm_enabled`（371） | True | GI 外部催化 LLM | 未设置（默认开） |

> 「仓库生产配置」列只反映仓库内 `deploy/ecosystem.config.json`、`agent.env.production`、`.env.production`；**服务器上是否有额外 pm2/env 覆盖未核实**。

### 9.2 关键非布尔参数

| 参数（行号） | 默认 | 含义 |
|---|---|---|
| `review_local_revision_max_per_run`（534） | 4 | run 级回改预算 |
| `review_token_budget`（539） | 0 | 0 = 只记账不设限；>0 按 1.2 倍硬上限 |
| `review_collaboration_conflict_threshold`（578） | 1.0 | 只有并列 supported 才升档 2 |
| `fact_quality_fresh_hours/stale_hours`（524-525） | 24/72 | FACT 质量派生 |
| `regime_perspective_window`（552） | 5 | 预见 agent 跨期窗口 |
| `foresight_search_gate_min_severity`（560） | high | 搜索门槛严重度 |
| `method_learning_window_days`（592） | 7 | 错误轴聚合窗口 |
| `method_learning_min_axis_hits`（594） | 3 | 同轴触发阈值 |
| `method_learning_ab_case_ids`（597） | [] | A/B 固定案例集；空则 fail-closed |
| `method_card_evidence_sufficiency_min_sources`（618） | 2 | confirmed 最少来源数 |

### 9.3 flag 依赖层级（容易踩）

```
review_v4_enhancement  ← 总闸
  ├─ debate_gate
  ├─ review_local_revision
  ├─ review_collaboration_enabled
  ├─ projection_layer_enabled（否则 judgment_writer，等价）
  ├─ method_card_drive_enabled → stop_check（只日志）
  └─ risk_override

review_on_demand_search   ← 独立（在增强链之前）
review_fact_ledger_enabled ← 独立（run 结束）
method_card_injection_enabled / method_card_drive_enabled ← 独立（基础生成也生效）
iterate_enabled → method_learning_enabled ← 离线独立
prediction_foresight_enabled → foresight_search_gate_enabled ← 预见独立
```

证据：`_enhance_trace_v4_inner` 整体（`review.py:633-711`）+ 调用点 `review.py:1816`、`:2059`；A2 在 `:483`；C7 在 `:1883`/`:2151`；方法卡注入 `:345`/`:462`，驱动 `:357-364`。

---

## 10. 六层归属核对（对照总纲 §7.11）

### 10.1 实际目录 → 六层

| 层 | §7.11 声明 | 实际目录/文件 | 结论 |
|---|---|---|---|
| L1 交互与运行时 | `agents/general`、`api`、`consumers`、`projection` | 同名目录均存在；`projection/__init__.py` 为空 | 成立 |
| L2 编排 | `agents/supervisor`、`agents/workers`、`agents/registry`+`task_runner`、`graph`、`research`、`domain`、`skills`、`prompts` | 均存在；`agents/registry.py`、`agents/task_runner.py` 是文件不是目录 | 成立（表述差异） |
| L3 工具与集成 | `tools/`（含 `data/data_client`、`data/tavily`、`data_guard`、`registry`） | `tools/` 下有 `data/`、`data_guard.py`、`policy.py`、`trace_tools.py` 等 | 成立 |
| L4 记忆与知识 | `memory/`（`state`、`cache`、`facts`、`checkpointer`、`session_store`、`preferences`） | 全部存在；`memory/__init__.py` 无导出 | 成立 |
| L5 模型 | `model/`（`llm`、`token_usage`） | `model/llm.py`、`model/token_usage.py` | 成立 |
| L6 离线调优 | `iterate/`、`verification/`、`research/methods` | 均存在；`research/verification/` 也在 `research/` 包内 | 成立但 L6 代码嵌在 L2 包里 |
| 横切 | `common/`、`schemas/`、`trace/`、`utils/`、`observability/`、`errors/`、`constants/`、`data/` | `constants.py` 是模块不是目录；其余存在 | 部分表述差异 |

> `data_guard` 已核实位于 `tools/data_guard.py`；`model/token_usage.py` 存在，但 review 使用的是自建 `research/token_meter.py`，两套计量未统一。

### 10.1b 六层逐层清单（按实际目录，不是按文档名）

**总图（调用方向自上而下；L6 离线反向消费 L2–L5）**

```
┌─ L1 交互与运行时 ────────────────────────────────────────────────┐
│ api/（HTTP/WS/trigger）  agents/general（chat 双模式）            │
│ consumers/（个股溯源/自选洞察）  projection/（long_form/card/...）│
└───────────────┬───────────────────────────────▲─────────────────┘
                │ HTTP 意图 / trigger / event     │ 投影输出
┌───────────────▼───────────────────────────────┴─────────────────┐
│ L2 编排                                                           │
│  supervisor/graph  |  16 workers  |  research/  |  domain/        │
│  skills/ prompts/                                                 │
└──────┬──────────────────┬──────────────────┬────────────────────┘
       │ 工具调用          │ 状态/缓存         │ LLM
┌──────▼──────┐    ┌──────▼──────┐    ┌──────▼──────┐
│ L3 tools    │    │ L4 memory   │    │ L5 model    │
│ 取数/搜索/  │    │ state/cache │    │ llm/token   │
│ 计算/policy │    │ facts/ckpt  │    │ usage       │
└─────────────┘    └─────────────┘    └─────────────┘
       ▲                   ▲                   ▲
       └───────────────┬───┴───────────────────┘
┌──────────────────────▼──────────────────────────────────────────┐
│ L6 离线调优：iterate/  verification/  research/verification/     │
│               research/methods/evaluator                        │
│ 反向消费 L2 的 worker/评测、L3 的取数、L4 的案例/标准答案         │
└─────────────────────────────────────────────────────────────────┘
```

**L1 交互与运行时**

- `api/routes.py`：HTTP 入口、`/trigger/*`、`/briefing/*`；`_select_graph` 恒走 chat 图（`:54-61`）。
- `api/ws.py`：SSE/WS 流式；`api/middleware.py`、`api/deps.py`、`api/chat_task_manager.py`、`api/tasks.py`。
- `agents/general/node.py` / `chat.py`：chat 双模式；科普单次（`chat.py:37-46`）、缺口 ReAct（`:49-60`）。
- `consumers/stock_trace_consumer.py`、`insight_consumer.py`、`insight_worker.py`：Node Stream 消费者。
- `projection/`：`contract.py`（ProjectionSource）、`base.py`（JudgmentView/Projector）、`long_form.py`、`card.py`、`notification.py`、`registry.py`、`dual_layer.py`、`midday.py`、`event.py`、`judgment.py`、`briefing.py`、`qa_briefing.py`、`reasoning_stream.py`。
- 状态：long_form 已接 review；card/notification 仅测试；briefing 是读模型；`projection_layer_enabled` 默认关且被 master 包住。

**L2 编排**

- 入口/路由：`agents/supervisor/node.py`、`graph/builder.py`、`graph/chat_builder.py`、`graph/routers/intent_router.py`、`graph/nodes/{qa_router,synth_answer,escalate,skill_executor,general_fallback}.py`、`agents/registry.py`、`agents/task_runner.py`。
- workers：16 个文件（见 §2）；`review` 是唯一接研究内核的。
- research：`debate_gate.py`、`judgment_writer.py`、`risk_override.py`、`on_demand_search.py`、`local_revision.py`、`stop_check.py`、`problem_definer.py`、`profiles.py`、`analyst_kernel.py`、`token_meter.py`、`collaboration/`、`controller/`、`contracts/`、`methods/`。
- domain：`jobs.py`、`target_profile.py`、`attribution/`（market trace/snapshot/feedback/global importance/impact sectors）、`briefing/`、`event/`（event_bus/consumers/conduction/persister/scraper/store/scoring）、`insight/`、`market/`、`prediction/`（prediction_service/targets/horizon policy）、`rhythm/`、`sector/`、`stock/`。
- skills：24 个技能文件（`skills/*.py`），被 chat 子图/qa_router 使用。
- prompts：`prompts/workers/`、`prompts/supervisor/`、`prompts/methods/`（2 张 YAML）。
- 状态：研究节点里 `problem_definer`/`sufficiency`/`stop_policy` 零调用；A1/P3/C13 被 master 包住；domain 的 `event_consumers` 直接 import worker。

**L3 工具与集成**

- `tools/stock_tools.py`、`sector_tools.py`、`news_tools.py`、`search_tools.py`、`market_tools.py`、`trend_tools.py`、`graph_tools.py`、`performance_tools.py`、`hot_burst_tools.py`、`monitor_tools.py`、`industry_vector_search.py`。
- `tools/data/`：`data_client.py`（Node internal API）、`tavily.py`、`search_service.py`、`search_providers.py`、`k_band_table.py`、`sector_resolver.py`、`stock_basic_index.py` 等。
- `tools/policy.py`（agent×工具白名单）、`tools/registry.py`（category/capability 注册）、`tools/trace_tools.py`（历史溯源工具，provider 注入）、`tools/data_guard.py`。
- 状态：工具层依赖注入做得较干净；`trace_tools` 通过 `set_historical_trace_provider` 避免 import domain（`main.py:78-85`）。

**L4 记忆与知识**

- `memory/state/schema.py`（AgentState）、`memory/state/chat_schema.py`（QuestionState）。
- `memory/cache/cache.py`、`report_cache.py`、`search_cache.py`、`redis_pool.py`。
- `memory/facts.py`（FACT 账本）、`memory/checkpointer.py`、`memory/session_store.py`、`memory/preferences.py`。
- 状态：checkpointer 已接图；cache 广泛使用；facts 只写不读；session_store/preferences 零调用；AgentState 三层研究字段无写入者。

**L5 模型**

- `model/llm.py`（quick/deep 工厂、`with_chat_structured_output`）、`model/token_usage.py`。
- 状态：干净；但 review 使用 `research/token_meter.py`，与 `model/token_usage.py` 未统一。

**L6 离线调优**

- `iterate/`：`scheduler.py`、`case_builder.py`、`case_pipeline.py`、`case_scanner.py`、`case_sourcers.py`、`replay_runner.py`、`replay_layer.py`、`evaluator.py`、`variant_engine.py`、`run_case.py`、`regression_golden.py`、`reporter.py`、`calibration.py`、`ground_truth.py`、`gt_validator.py`、`adapters.py`、`method_learning.py`、`method_learning_cli.py`、`flag_gate.py`、`candidates.py`。
- `verification/`：`prediction_validator.py`、`prediction_stats.py`、`condition_met_judge.py`、`iterate_analyzer.py`、`error_tags.py`、`verifier.py`。
- `research/verification/`：`error_tags.py`、`error_retrieval.py`、`verification_score.py`、`memory_kinds.py`。
- `research/methods/evaluator.py`（方法 A/B 评测）。
- 状态：到期验证现役；iterate/方法学习默认关；flag_gate 仅 CLI；adapters 有 stale services 路径。

**跨层接口（实际调用）**

| 接口 | 方向 | 载体 | 证据 |
|---|---|---|---|
| HTTP / trigger | L1 → L2 | `api/routes.py` → `run_review` / worker.run | `routes.py:947、1814` |
| 事件消费 | L1 → L2 | `event_consumers` → `run_review` / iterate / broadcast | `event_consumers.py:187、249、418、472` |
| 工具调用 | L2 → L3 | worker `get_tools` / research `get_tools` | `morning.py:86`、`review.py:386` |
| 状态/缓存 | L2 → L4 | AgentState / cache / facts | `memory/state/schema.py:130`、`review.py:33-34` |
| LLM | L2 → L5 | `get_quick_think` / `get_deep_think` | `model/llm.py`、`review.py:36` |
| 离线回放 | L6 → L2/L3/L4/L5 | `replay_runner` / `replay_layer` / `adapters` | `iterate/adapters.py:49-158` |
| 投影输出 | L2 → L1 | `projection.*` / `build_brief` | `review.py:696-700`、`projection/briefing.py:280` |

### 10.2 分层适应度测试（实际运行）

`tests/unit/test_architecture_layering.py`：

- LAYER 映射 `:29-50`；
- FORBIDDEN `:53-60`：L3/L4 不得依赖 L1/L2；L5 不得依赖 1/2/3/4/6；X 不得依赖 1/2；**L1/L2/L6 没有禁止项**；
- BASELINE 为空（`:65`）；
- 运行结果：`3 passed in 7.78s`（本次实测）。

**盲点**：
1. **L2 没有禁止依赖 L1**，所以 `research/judgment_writer.py:10 → projection/long_form.py`（L2→L1）不会被测出；`projection/long_form.py:18-19 → research`（L1→L2）反而是允许方向，形成逻辑双向耦合。
2. **单写者住在 L1**：`projection/long_form.py` 承担了 §7.10.2 明确归 L2 的「单写者裁决」职责。
3. **`research/verification/` 在 `research` 包下**，但逻辑层是 L6；LAYER 按顶层包把整个 `research` 标 L2，统计上会错层。
4. `LAYER` 仍保留 `brain_v4: FROZEN`（`:49`），目录已删，属残留。

### 10.3 具体放错层 / 跨层耦合（代码证据）

| 位置 | 依赖 | 问题 | 证据 |
|---|---|---|---|
| `research/judgment_writer.py` | → `projection.long_form` | L2→L1 反向依赖；单写者实体在 L1 | `research/judgment_writer.py:10-14` |
| `projection/long_form.py` | → `research.parse_llm_json` / `research.token_meter` | L1→L2；与上一行构成双向 | `projection/long_form.py:18-19` |
| `research/local_revision.py` | → `agents.workers.review.validate_trace_against_snapshot`（函数内） | 研究层依赖 worker 层；为避循环的妥协 | `local_revision.py:556-563` |
| `domain/attribution/attribution_chain.py` | → `agents.workers.sector_trace.judge_sector_driver_relation` | 业务域依赖具体 worker 实现，应下沉为共享函数 | `attribution_chain.py:8-9` |
| `domain/event/event_consumers.py` | → `agents.workers.broadcast` | 编排消费者直接 import worker | `event_consumers.py:25` |
| `iterate/adapters.py` | `workflow_files="src/aistock_agent/services/prediction_service.py"` | **指向已删除的 services/ 路径**（3 处） | `iterate/adapters.py:90`、`:125`、`:147` |
| `common/intraday_snapshot_archive.py` | → `tools.data.data_client` | 横切设施依赖工具层（规则允许，但方向偏） | `intraday_snapshot_archive.py:24` |
| `projection/briefing.py` | → `tools.data.data_client` + 读 DB 报告 | 投影层承担读模型/编排 | `projection/briefing.py:8`、`:280-351` |
| `memory/state/schema.py` | 镜像 `RevisionEvent` 字段 | L4 不 import L2，用结构镜像 + 测试锁字段；可接受但脆弱 | `memory/state/schema.py:37-75` |
| `research/verification/` | 物理在 `research/`，逻辑 L6 | 包层级与逻辑层级不一致 | `research/verification/*` |
| `tests/unit/test_architecture_layering.py` | `brain_v4: FROZEN` | 已删目录残留 | `:49` |

---

## 11. 「总纲写的 vs 代码实际」不一致清单

| # | 总纲/文档说法 | 代码实际 | 证据 |
|---|---|---|---|
| 1 | §7.10 主链路「supervisor → 研究循环 → 议事 → 单写者 → 投影」 | supervisor 图不含研究循环；review 不在图；研究链在 review 函数内 | `graph/builder.py:41-63`、`registry.py:119-122`、`review.py:608-711` |
| 2 | §7.10.2 单写者属层 2 编排 | 单写者实体在 `projection/long_form.py`（层 1） | `long_form.py:77-166`、`research/judgment_writer.py:10-25` |
| 3 | §7.10 研究循环含「充分性审查」 | `evaluate_sufficiency` 零生产调用 | `research/controller/sufficiency.py:86` |
| 4 | §7.10 研究循环第一环「问题定义」 | `define_problem` 零生产调用 | `research/problem_definer.py:27` |
| 5 | §7.9 P1「5 张方法卡 + review→market_trace、morning→macro_overview」 | 实际 2 张卡；静态路由只有 review；macro_overview 已删 | `prompts/methods/`（2 个 yaml）、`method_selector.py:27-30` |
| 6 | §7.9 P2「morning 加 gap_search」 | morning 未接 `on_demand_search`；只有 ReAct 自带 tavily | `morning.py:86-87`；`research/on_demand_search.py` 无 morning 调用 |
| 7 | §7.9 P2「event 用 debate_gate 适配传导链」 | event 自研 `_analyze_transmission_counter` / `_write_investment_judgment`，不 import research | `event.py:520-563`、`:1005-1014` |
| 8 | §7.10「轻量 profile 只走 evidence→判断→投影三步」 | 轻量 worker 仍是 ReAct；card/notification 无调用 | `alert.py:92`、`projection/card.py`、`notification.py` |
| 9 | §7.11 `constants/` 目录 | 实际 `constants.py` 模块 | 目录列表 |
| 10 | §7.11 `research/` 是层 2 | `research/verification/` 是层 6 代码 | 目录 + `code-layering-inventory §四` |
| 11 | `code-layering-inventory.md`（2026-11-28）仍写 `services/`、`state/`、11 个 worker | 迁移后已无 `services/`、`state/`；16 个 worker 文件 | inventory `:11`、`:21`、`:31`、`:52`、`:59`；实际目录 |
| 12 | `review.py` 模块 docstring「不再使用 ReAct 模式或工具调用」 | A2 已加 `run_research_loop`（ReAct） | `review.py:9-10` vs `:412-424` |
| 13 | `event_consumers.py` 的 `PredictionConsumer` 是「预测消费者」 | 只在 `quick_snapshot_enabled` 时启动；旧串行链无 bus 时只 warning | `main.py:96-118`、`review.py:1633-1636` |
| 14 | `domain/jobs.py` 注释「走 services/task_runner.py」 | 实际 `agents/task_runner.py` | `jobs.py:73` vs `agents/task_runner.py` |
| 15 | `iterate/adapters.py` 的 workflow_files 指向 `services/prediction_service.py` | 文件已迁到 `domain/prediction/prediction_service.py` | `adapters.py:90/125/147` |
| 16 | `memory_kinds` 说 FACT=planned | `memory/facts.py` 已实现且 review 可写 | `memory_kinds.py:17-24`、`review.py:529-565` |
| 17 | `review.run` 与 `run_review` 应同链 | `run_review` 增强调用缺 `extra_sources`/`revision_sink` | `review.py:1817-1823` vs `:2059-2060` |
| 18 | `projection_layer_enabled` 是独立「投影层」开关 | 开/关最终同一实现；且被 master flag 包住 | `review.py:696-700`、`long_form.py:159-166` |
| 19 | `profiles` 8 档服务所有 profile | 仅 `market_trace` 被协作使用；其余无消费者 | `profiles.py:39-163`、`executor.py:29/116` |
| 20 | `chat_graph_enabled` 是 chat 子图回滚闸门 | 路由已不读该字段（注释承认保留作回滚） | `config.py:157-159`、`api/routes.py:54-61` |
| 21 | north-star §3.4 单写者「最终判断由统一单写者生成」 | 单写者只写叙事字段，候选/主链仍是基础 LLM 输出 | `long_form.py:120-156`、`review.py:700` |
| 22 | north-star §3.8 ReAct 每 run 硬上限 | 预见 agent 无 recursion/token 限制 | `prediction_service.py:724-734` |

---

## 12. 「有骨架没接线 / 有函数没人调 / flag 默认关未启用」

### 12.1 有函数没人调（生产零调用，grep 证实）

| 符号 | 定义 | 证据 |
|---|---|---|
| `define_problem` | `research/problem_definer.py:27` | 全仓仅定义 |
| `evaluate_sufficiency` | `research/controller/sufficiency.py:86` | 仅 `research/controller/__init__.py:33` re-export |
| `evaluate_stop` | `research/controller/stop_policy.py:50` | 仅 `__init__.py:28` re-export |
| `ledger_namespace` | `research/profiles.py:174` | 仅定义 |
| `run_analyst`（同步版） | `research/analyst_kernel.py:581` | 只有异步版被 `executor.py:123` 用 |
| `CardProjector` / `NotificationProjector` | `projection/card.py:17`、`notification.py:16` | `get_projector` 生产只取 long_form |
| `list_facts` / `list_facts_by_source` | `memory/facts.py:280/297` | 仅测试 |
| `save_session` / `load_session` | `memory/session_store.py:19/29` | 仅测试 |
| `get_user_favorites` / `set_user_favorites` | `memory/preferences.py:19/33` | 仅测试 |
| `memory_status` / `landed_memory_kinds` / `planned_memory_kinds` | `research/verification/memory_kinds.py:37/42/47` | 仅测试 |
| `verify_judgment` / `Verifier` / `VerificationRecord` | `verification/verifier.py:76/139/34` | 仅 `research/verification/__init__.py:29-36` re-export |
| `retrieve_method_candidates` / `filter_applicable` | `research/verification/error_retrieval.py:169/261` | 仅导出/测试；`generate_diagnosis`（`:226`）被 method_learning 用 |
| `evaluate_method_card` | `research/methods/evaluator.py:75` | 仅测试 |
| `candidate_from_error_tags` | `research/methods/evaluator.py:210` | 仅测试（生产用 `candidate_from_error_axes` `:243`） |
| `run_flag_gate` | `iterate/flag_gate.py:187` | 仅 CLI |
| `pending_promotions` | `iterate/method_learning.py:764` | 仅 CLI `method_learning_cli.py:223` |
| `regression_golden.gate_case_variant` | `iterate/regression_golden.py` | 被 `run_case.py:24` 使用（已接，不算） |

### 12.2 有骨架没接线（状态字段/契约/通道）

| 骨架 | 现状 | 证据 |
|---|---|---|
| `AgentState.fact_layer` | 无写入/读取 | `memory/state/schema.py:182` |
| `AgentState.hypothesis_layer` | 无写入/读取 | `:183` |
| `AgentState.judgment_layer` + reducer | reducer 已实现，无写入者 | `:81-127`、`:184-186` |
| `AgentState.evidence_ledger` | review 写回，无下游读 | `review.py:1895`；grep 无消费者 |
| `AgentState.revision_events` | review 写回，无下游读 | `review.py:1897` |
| `research/contracts/deliberation.py`（CaseFile/CouncilDecision/...） | 定义齐全，协作层未使用（executor 用自定义 JSON 收敛） | `contracts/__init__.py:30-44`、`executor.py:48-73` |
| `research/contracts/judgment.V4Judgment` | 仅 verifier 引用；verifier 无生产调用 | `verification/verifier.py:19` |
| `observability/token_usage`（模型层） | review 有自建 TokenMeter；二者未统一 | `research/token_meter.py`、`model/token_usage.py` |
| `projection` card/notification | 已实现未接线 | 见 §12.1 |
| `method_card_drive` 的 `stop_conditions` | 调用 `stop_check` 但丢弃结果 | `review.py:704`、`stop_check.py:82-87` |
| `review_collaboration` 档位 2/3 | 已实现，需 master + 开关；默认不跑 | `review.py:694`、`executor.py:213` |
| `profiles` 8 档 | 仅 1 档被用 | `profiles.py:39-163` |

### 12.3 flag 默认关未启用（按影响排序）

**研究内核（全部默认关）**
- `review_v4_enhancement=False` → 反证/回改/协作/单写者/风险覆盖全部不跑（`config.py:508`）。
- `review_on_demand_search=False` → 无按需搜索、无证据账本（`config.py:516`）。
- `review_fact_ledger_enabled=False` → FACT 不落盘（`config.py:521`）。
- `review_local_revision=False`（且被 master 包住）（`config.py:532`）。
- `review_collaboration_enabled=False`（且被 master 包住）（`config.py:575`）。
- `projection_layer_enabled=False`（且被 master 包住；等价路径）（`config.py:583`）。
- `method_card_drive_enabled=False` → 硬约束声明不检查（`config.py:615`）。
- `method_card_injection_enabled=False` → 方法卡不进 prompt（`config.py:601`）。
- `event_v4_enhancement=False` → event 仍是 5 步（`config.py:568`）。
- `prediction_foresight_enabled=False` → 预见 agent 不跑 ReAct（`config.py:547`）。
- `foresight_search_gate_enabled=False` → 开预见后无条件 ReAct（`config.py:557`）。

**离线**
- `iterate_enabled=False` → 产片/消费 job 不注册（`config.py:215`）。
- `method_learning_enabled=False` → 周 job 不注册（`config.py:590`）。
- `iterate_calibration_required=False` → judge 无校准闸门（`config.py:231`）。

**运行时**
- `scheduler_task_runner_enabled=False` → 调度无执行记录/重试（`config.py:187`）。
- `tool_policy_gate_enabled=False` → 工具门禁不生效（`config.py:165`）。
- `chat_graph_enabled=False` 且已失效（`config.py:159`、`api/routes.py:58-59`）。

**已开（默认 True，且仓库生产未覆盖）**
- `scheduler_enabled=True`、`quick_snapshot_enabled`（仓库生产显式 true）、`stock_trace_consumer_enabled=True`、`insight_consumer_enabled=True`、`rhythm_mainline_enabled=True`、`event_entity_enabled=True`、`impact_sectors_precompute_enabled=True`、`gi_admittance_enabled=True`、`gi_admittance_llm_enabled=True`、`event_bus_pel_reclaim_enabled=True`、`method_learning_diagnosis_enabled=True`（总闸关，实际不跑）。

### 12.4 运行结果层的「暗链」

- 默认/仓库生产配置下，**review 只跑「冻结快照 → 单次 LLM → 校验 → 渲染 → 归档/缓存/DB」**；`attribution_summary` 由基础 prompt 生成，`scenarios/invalidation/observation` 为空（基础 prompt 未要求，schema 默认为空数组：`schemas/market_trace.py:223-228`）。
- `review_done` 仍会发（若事件链开），prediction 仍会跑（单次），但**不含 ReAct、无跨期工具、无证据账本**。
- 离线只有 `prediction_validate` 在跑；`iterate` 不产片、不消费、不学习方法。
- 这就是「架构已落地、行为未启用」的现状。

---

## 13. 未核实事项（不猜）

1. **服务器实际环境变量**：仓库内 `.env.production` 没写 `QUICK_SNAPSHOT_ENABLED`/研究 flag；`deploy/ecosystem.config.json` 写了 `QUICK_SNAPSHOT_ENABLED=true`。服务器 pm2 是否叠加了 `REVIEW_V4_ENHANCEMENT` 等 flag，未核实（无法从代码/仓库确认）。
2. **生产 LLM 实际 token 用量**：`review_token_budget=0` 只记账；线上 `review_tokens` 日志的实际数值未采样，未核实。
3. **`review_done` quick/full 双触发**：quick 与 full 各发一次 `review_done`（不同 trace_id），`predict_from_trace` 按 `source_id=review:{date}` upsert；是否会产生两次 LLM 预判（第二次覆盖第一次）未实测，未核实。
4. **event 增强延迟**：`config.py:566-567` 注释明确说「上线前必须做延迟评估，当前未实现分档」；event 是秒级对话入口，`event_v4_enhancement=True` 的真实 P95 延迟未核实。
5. **`projection_layer_enabled` 逐字节等价**：C13 测试应覆盖；本次只读代码确认两条路径同一实现，未跑等价性回归。
6. **app-api 侧触发**：`aistock-app-api` 的 `review_trigger_handler` / `morning_trigger_handler` 是否已按 §7.13 加 flag 双链，未在本次 Python 层探查中核实。
7. **`iterate/adapters.py` 的 `workflow_files` 失效影响**：该字段被 variant_engine 读取用于生成变体补丁；指向不存在文件时是报错还是静默跳过，未核实。

---

## 14. 最需要做什么：先把 review 变成第一条真正跑通的深度链

### 14.1 判断（一句话）

> **现在最需要的不是把研究内核铺到 16 个 worker，而是把 review 这一条唯一已接全部节点的深度链补齐成真正的闭环，并按 shadow → gate → enable 的顺序让它跑起来。**

理由（对照北极星）：

1. north-star §2.2 明确「不是全部功能都需要资深分析」。chat/alert/hot_burst/broadcast/rhythm 本就不该跑研究内核；把它们全接上只会复制半成品。
2. review 是「市场追因」的核心出口，也是唯一已经 import 全部研究节点的 worker（§3）。它跑不通，共享内核就没有被验证过；它跑通了，才有资格抽给 morning/event。
3. 当前即使把 flag 全开，review 仍然缺两环：**充分性门 → 定向补证**（`evaluate_sufficiency` 零调用）与**真·单写者裁决**（只写叙事字段）。所以「先开 flag」只会得到更贵但不更深的分析。
4. flag 层级陷阱（子 flag 被 master 包住）意味着现在打开 `review_local_revision` / `review_collaboration_enabled` / `projection_layer_enabled` 是**无效操作**；必须先把门控语义修对。

### 14.2 六个问题 → 解法与优先级

| # | 问题 | 判断 | 最小动作 | 验收 |
|---|---|---|---|---|
| 1 | 研究内核只接 review | **一半是设计**（轻量不该接），一半是缺口（morning/event） | 写一张 profile 矩阵：review=全链、morning=A2 研究（不做 debate）、event=C+ 自研（标注 profile-local）、chat/alert/hot_burst/broadcast/rhythm=不接。不要接 16 个 | 矩阵进文档/代码常量；每个 profile 的 flag 与预期行为一致 |
| 2 | supervisor 图不含 review | **设计如此**（review 是批处理，不是对话） | 不改代码。文档明确「两张拓扑」：交互图（supervisor/chat）与批处理链（scheduler/event → review）。需要对话触发就走 `/trigger/review*` 或 chat escalate | 架构图/README 不再暗示「单一大图」；监控按两条链分别看 |
| 3 | 研究 flag 全关 | 方向对（零回归），但缺启用路径 | shadow → gate → enable：先让 A2 只产账本/日志不改输出，用 `iterate/flag_gate.py` 对比；再开 A2 完整；最后 enhancement | 每一步都有 flag_gate 证据；线上无退化 |
| 4 | flag 层级陷阱 | 真实缺陷 | 把 `_enhance_trace_v4` 的调用条件从「master」改为「master 或任一子 flag」；进入后每个节点只检查自己的 flag；加启动校验：子 flag 开而 master 关时显式 warn/error | 单开 A1/P3/C13 各自有效；测试矩阵锁死组合 |
| 5 | 缺充分性审查；单写者名不副实 | **最核心的差距** | ① 研究后加 `evaluate_sufficiency` 门；有高 materiality 缺口且预算未尽 → 定向补证（≤2 轮）；② 单写者扩权：返回 primary/alternative/status/confidence + narrative，真正裁决；projection 只渲染 | 冻结案例上出现「缺口→补证→改判」；单写者能改主链；insufficient 保留 |
| 6 | 投影只 long_form；离线半通 | 真实缺口，但优先级低于 5 | 投影先定消费者：notification→推送、card→App 卡片；没有消费者就保持 library，不宣称三形态。离线先修 `iterate/adapters.py` 的 services 死路径，再 shadow 跑 iterate；方法学习等错误轴样本够了再开 | 每种形态都有真实消费端；iterate 影子产出 case/experiment；方法学习不空跑 |

**优先级排序**：`5 > 3/4 > 1 > 6 > 2`。5 是「像资深分析师」的核心；3/4 决定它能不能真的跑；1 是范围问题；6 是后续完善；2 主要是文档与监控口径。

### 14.3 P0 / P1 / P2 路线（只列动作，不改代码）

**P0：让 review 闭环可运行（必须先做）**

> 执行包（每个含失败测试、允许文件、实现步骤、验证命令、完成证据）：`docs/superpowers/plans/2026-11-30-p0-review-research-loop-packets.md`

1. **修两入口不一致**：`run_review` 调 `_enhance_trace_v4` 时补 `extra_sources=search_sources`、`revision_sink=revision_sink`（`review.py:2059-2060`）；加一条测试断言两入口的增强参数一致。
2. **建「研究 → 充分性 → 定向补证」**：
   - 复用 `research/local_revision.py:87-163` 的 `candidate_to_hypothesis` / `chain_to_edges`，把 `MarketTraceResult + EvidenceLedger` 转成 `Hypothesis / EvidenceItem / CausalEdge`；
   - 调 `research/controller/sufficiency.py:86 evaluate_sufficiency`；
   - 有高 materiality 缺口且 `SearchBudget` 未尽 → 用 gap 的关键词再跑一轮**窄检索**（只补缺口，不重跑整轮），账本追加；最多 2 轮；
   - 仍不足 → 维持/降级 `hypothesis/insufficient`，把缺口写进 `unresolved_questions`。
3. **真·单写者**：
   - 把裁决逻辑从 `projection/long_form.py` 移回 `research/judgment_writer.py`（或新建 `research/adjudicator.py`）；
   - 单写者输出 `primary_chain_id / alternative_chain_id / attribution_status / confidence / attribution_summary / scenarios / invalidation_conditions / observation_items`；候选必须来自现有 id，不得造证据；
   - `projection/long_form.py` 只做 `JudgmentView → 文本` 的纯渲染（不再调 LLM、不再写 trace）；`judgment_writer` 保留兼容入口。
4. **修 flag 门控**：见 14.2 #4；加组合测试（master off + 子 flag on 时应有明确行为，而不是静默无效）。
5. **灰度**：
   - 先 `review_research_shadow`（若需要，新增一个只写账本/日志、不改输出的影子开关）；
   - 用 `iterate/flag_gate.py` 在冻结案例上跑 `review_on_demand_search` off/on、`review_v4_enhancement` off/on；
   - 顺序：A2 shadow → A2 full → sufficiency → enhancement（debate）→ local_revision → 单写者扩权 → collaboration 最后。

**P1：把「深度」按 profile 扩展，不搞全覆盖**

1. **morning 接 A2**：复用 review 的 `run_research_loop` + 工具白名单 + 账本，但**不做 debate_gate**（§7.9 P2 已判定总览类不需要竞争假设）；方法卡先给 `macro_overview` 或明确不加。
2. **event 保持 C+**：把 `_analyze_transmission_counter` / `_write_investment_judgment` 标注为 profile-local，不冒充共享内核；如果将来第二个 profile 需要，再抽 `research/chain_adjudication.py`。event 是秒级入口，不要加更多 LLM 步。
3. **方法卡从 2 张扩到 3–5 张，但每张必须带 eval_cases**：没有 eval_cases 的卡只是 prompt，不进入方法学习。
4. **投影先定消费者**：notification 接现有推送路径（微信/飞书），card 接 App 卡片接口；没有消费端的形态保持 library，不改架构图宣称「已落地」。
5. **离线**：
   - 修 `iterate/adapters.py:90/125/147` 的 `services/` 死路径；
   - `iterate_enabled=true` 先 shadow 产片 + 回放，积累 experiment；
   - `method_learning_enabled` 等错误轴聚簇达到阈值再开；
   - 区分 attribution 循环（review/event/sector_trace）与 verification 循环（prediction/sector_prediction/stock_prediction）——目前方法学习的 `select_method` 只映射 review，prediction 的验证结果进不了方法候选。

**P2：分层与记忆收尾**

1. 单写者归位（见 P0-3）后，给 `tests/unit/test_architecture_layering.py` 的 `FORBIDDEN` 加 `"L2": {"L1"}`，把 `research → projection` 变成可失败断言。
2. `research/verification/` 要么迁到 `verification/`，要么在 LAYER 映射里单独标 L6；不要让「research 包 = L2」的规则掩盖 L6 代码。
3. `memory/facts.py` 的读路径接一个真实消费者（review/morning 的 `read_facts` 工具或上下文注入），否则 FACT 只是磁盘日志。
4. 统一 token 计量：`model/token_usage.py` 与 `research/token_meter.py` 选一个作为唯一账本；预见 agent 补 recursion/token 上限。
5. 清理残留：`chat_graph_enabled`（已失效）、`domain/jobs.py:73` 的 `services/task_runner.py` 注释、`review.py:9-10` 的「不再使用 ReAct」docstring。

### 14.4 目标形态（review 最小闭环）

```
冻结快照
  → A2 研究循环（ReAct + 账本，预算内）
  → 汇总裁决（候选/证据/链，不写最终主因）
  → 充分性门（evaluate_sufficiency）
       ├─ 有缺口且预算未尽 → 定向补证（≤2 轮）→ 回到裁决
       └─ 无缺口/预算尽 → 继续
  → debate_gate（反证）
  → local_revision（只改受影响候选，可回滚）
  → 单写者裁决（主因/备选/状态/置信 + 叙事）
  → risk_override（只降不升）
  → 投影（long_form；card/notification 有消费者再接）
  → 归档/缓存/DB → review_done
  → 16:00 到期验证（离线）
```

### 14.5 明确不做什么

- **不**为了「用上研究内核」而给 16 个 worker 全接 debate/单写者；轻量 profile 接上是负收益。
- **不**一次性把所有 flag 打开；没有 shadow/gate 证据的开启等于线上赌博。
- **不**在没有消费者时继续扩投影形态（card/notification 目前是库，不是产品）。
- **不**让方法学习自动改生产方法卡；晋级只到 `ab_passed` 是刻意设计，保留人工复核。
- **不**把 review 塞进 supervisor 图来「看起来统一」；批处理链和对话图分开是正确架构，应该改文档而不是改代码。

---

## 附录 A：关键文件/行号索引

| 主题 | 文件 | 关键行 |
|---|---|---|
| supervisor 图 | `graph/builder.py` | 31-65 |
| agent 注册 | `agents/registry.py` | 84-139 |
| supervisor 节点 | `agents/supervisor/node.py` | 19-50 |
| 调度任务执行 | `agents/task_runner.py` | 16-38、156-200 |
| 调度注册 | `domain/jobs.py` | 1100-1438 |
| 晚间事件发布 | `domain/jobs.py` | 772-821 |
| EventBus 消费者 | `domain/event/event_consumers.py` | 156-167、177-290、476-522、927-949 |
| review 主入口 | `agents/workers/review.py` | 1650、1906 |
| review 研究循环 | `agents/workers/review.py` | 367-424、483-526 |
| review 增强链 | `agents/workers/review.py` | 608-711 |
| debate_gate | `research/debate_gate.py` | 71-172 |
| judgment_writer | `research/judgment_writer.py` / `projection/long_form.py` | 20-25 / 77-193 |
| risk_override | `research/risk_override.py` | 17-35 |
| local_revision | `research/local_revision.py` | 566-733 |
| stop_check | `research/stop_check.py` | 54-88 |
| on_demand_search | `research/on_demand_search.py` | 65-78、354-455、801-894 |
| collaboration | `research/collaboration/router.py` / `executor.py` | 93-119 / 101-242 |
| token_meter | `research/token_meter.py` | 96-165、206-224 |
| profiles | `research/profiles.py` | 39-163 |
| controller | `research/controller/sufficiency.py` / `stop_policy.py` | 86 / 50 |
| 方法卡 | `research/methods/method_selector.py` / `prompts/methods/*.yaml` | 28-30 / 两张 |
| prediction | `domain/prediction/prediction_service.py` | 697、703-709、712-740、743-843、1238-1308 |
| 跨期工具 | `tools/trace_tools.py` | 57-72、106-137 |
| 历史摘要 | `domain/attribution/historical_trace_summary.py` | 1-52 |
| 投影契约 | `projection/contract.py` / `base.py` / `registry.py` | 88-193 / 16-60 / 36-38 |
| 投影三形态 | `projection/long_form.py` / `card.py` / `notification.py` | 77-193 / 17-44 / 16-36 |
| briefing | `projection/briefing.py` | 280-351 |
| AgentState | `memory/state/schema.py` | 81-127、130-196 |
| facts | `memory/facts.py` / `common/archiver.py` | 57-166、280-297 / 35、177-197、229-232 |
| 六类记忆 | `research/verification/memory_kinds.py` | 14-49 |
| 到期验证 | `verification/prediction_validator.py` | 1023-1080 |
| 错误标签 | `verification/error_tags.py` / `research/verification/error_tags.py` | 18-77 / 43-111 |
| 方法学习 | `iterate/method_learning.py` | 470-531、647-736 |
| iterate 调度 | `iterate/scheduler.py` | 28-76、148-207 |
| flag 门控 | `iterate/flag_gate.py` | 11-17、187 |
| 分层测试 | `tests/unit/test_architecture_layering.py` | 29-60、130-157 |
| 配置 | `config.py` | 159-198、505-618 |

## 附录 B：本次运行过的验证命令

```bash
cd D:/aistock/aistock-agent-py
.venv/Scripts/python.exe -m pytest tests/unit/test_architecture_layering.py -q --no-header -p no:cacheprovider
# 结果：3 passed in 7.78s
```

> 除上述只读测试外，未运行服务、未改任何代码、未写数据库。
