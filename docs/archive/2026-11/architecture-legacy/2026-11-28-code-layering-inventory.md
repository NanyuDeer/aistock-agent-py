# 现状代码 → 六层归属盘点

> 日期：2026-11-28
> 状态：**历史快照（2026-11-28）**。目录已完成六层迁移；现行结构与接线状态以 `docs/架构清单/` 和 `docs/智慧大脑-完整架构图.html` 为准。
> 性质：**现状分层地图**，不是拆目录方案。目的：把现有所有代码文件映射到六层（总纲 §7.10.2），让「六层边界」真正落到代码上，作为后续「拆 services/ 大杂烩」「重构目录」的依据。**本盘点只做映射，不移动任何文件。**
> 六层：1 交互与运行时 / 2 编排 / 3 工具与集成 / 4 记忆与知识 / 5 模型 / 6 离线调优；「横切」= 跨层公共设施。

---

## 一、层 3 工具与集成（取数/搜索/实体解析/确定性读取）

职责：agent 作用于世界的手段，返回带 provenance。载体：`tools/` + `services/` 数据访问类。

**tools/（14 个，全部层 3）**：
- `registry.py`（工具注册中心）、`base.py`（工具基类）
- `stock_tools.py`（个股行情/资金/盈利预测）、`sector_tools.py`（板块/龙头/趋势）
- `news_tools.py`（新闻/电报）、`search_tools.py`（tavily 搜索）
- `market_tools.py`（全球市场）、`trend_tools.py`（趋势）、`graph_tools.py`（概念图谱）
- `monitor_tools.py`（监控/提醒历史）、`performance_tools.py`（业绩报告）
- `hot_burst_tools.py`（热门爆发）、`industry_vector_search.py`（产业向量检索）

**services/ 数据访问类（→ 层 3）**：
- `data_client.py`、`http_client.py`、`tavily.py`、`search_providers.py`、`search_service.py`
- `name_resolver.py`、`sector_resolver.py`、`sector_aliases_store.py`、`stock_basic_index.py`
- `k_band_table.py`、`trace_loader.py`、`entity_recall.py`

## 二、层 4 记忆与知识（短期状态 + 长期记忆 + 缓存）

职责：短期状态（会话内）+ 长期六类记忆 + RAG/缓存。载体：`state/` + `memory/` + `services/` 缓存类。

- **短期状态**：`state/schema.py`（AgentState）、`state/chat_schema.py`
- **长期记忆**：`memory/checkpointer.py`、`memory/session_store.py`、`memory/preferences.py`（六类记忆待补 FACT/CASE）
- **缓存类（services/ → 层 4）**：`cache.py`、`redis_pool.py`、`report_cache.py`、`search_cache.py`

## 三、层 5 模型

- `services/llm.py`（quick_think / deep_think 双模型工厂，按任务复杂度路由）

## 四、层 6 离线调优（验证/错误分类/方法候选/回放 A/B）

职责：到期验证、错误分类、方法候选、回放 A/B、方法晋级（不属运行时五层）。

- **iterate/（全部层 6）**：`scheduler.py`、`case_builder.py`、`case_pipeline.py`、`case_scanner.py`、`case_sourcers.py`、`replay_runner.py`、`replay_layer.py`、`evaluator.py`（归因评分侧）、`variant_engine.py`、`run_case.py`、`regression_golden.py`、`reporter.py`、`calibration.py`、`ground_truth.py`、`gt_validator.py`、`adapters.py`
- **research/verification/**（层 6）：`error_tags.py`、`error_retrieval.py`、`verification_score.py`、`memory_kinds.py`
- **research/methods/**（层 2 方法选择 + 层 6 方法评测）：`method_selector.py`（层 2，静态路由）、`evaluator.py`（层 6，方法 A/B 评测）
- **services/ 验证类（→ 层 6）**：`prediction_validator.py`、`prediction_stats.py`、`condition_met_judge.py`、`iterate_analyzer.py`

## 五、层 2 编排（意图路由 + worker + 研究内核 + 业务逻辑）

职责：规划、选工具、竞争假设、回改、充分性、议事、单写裁决。载体：`graph/supervisor` + `agents/workers` + `research/` 节点 + `services/` 业务逻辑 + `skills/` + `prompts/`。

**入口/路由**：
- `agents/supervisor/`（意图路由）、`graph/`（图编排）、`agents/workers/`（11 个 worker：morning/review/event/stock/sector/wind_leader/hot_burst/broadcast/midday/alert/rhythm_master 等）

**research/ 研究内核节点（层 2，除层 4/6 标注外）**：
- `debate_gate.py`（反证）、`judgment_writer.py`（单写者）、`risk_override.py`（风险覆盖）、`problem_definer.py`（问题定义）
- `collaboration/`（协作分档位）、`controller/`（回改/充分性/停止，import 桥接）、`analyst_kernel.py`（bridge）
- （层 4：`contracts/` 状态契约；层 6：`verification/`、`methods/evaluator.py`）

**services/ 业务编排（→ 层 2，这是大杂烩的主体，约 70 个）**：

- 事件（event_*，17）：`event_analysis_pipeline` / `event_bus` / `event_calendar` / `event_conduction` / `event_consumers` / `event_graph_resolver` / `event_node_mapping` / `event_origin` / `event_persister` / `event_scope_resolver` / `event_scoring` / `event_scoring_llm` / `event_scrape_sources` / `event_scraper` / `event_store` / `event_timeline` / `event_calendar`
- 前瞻事件（3）：`forward_event_llm` / `forward_event_sources` / `forward_events`
- 节奏（rhythm_*，10）：`rhythm_engine` / `rhythm_delta` / `rhythm_delta_narrative` / `rhythm_dense_band` / `rhythm_intraday` / `rhythm_position_ledger` / `rhythm_rebuilt_evidence` / `rhythm_rebuilt_synthesis` / `rhythm_rebuilt_validate` / `rhythm_verification`
- 预测（4，validator/stats 归层 6）：`prediction_service` / `prediction_horizon_policy` / `prediction_invalidation` / `prediction_targets`
- 板块（5）：`sector_scope` / `sector_tagging` / `sector_target` / `sector_trace_snapshot` / `sector_wind_prediction`
- 个股（4）：`stock_event_detector` / `stock_info_prediction` / `stock_trace_client` / `stock_trace_validator`
- 洞察（4）：`insight_candidate` / `insight_client` / `insight_report` / `insight_validator`
- 溯源/归因/研判（13）：`attribution_chain` / `attribution_feedback` / `market_trace_snapshot` / `snapshot_builder` / `causal_graph` / `phenomenon_discovery` / `mainline_engine` / `trend_reversal` / `sentiment_temp` / `macro_shock` / `impact_sectors_precompute` / `gi_admittance` / `global_importance_evaluation`
- 输出/持久化/辅助（12）：`dual_layer` / `briefing` / `candidate_generation` / `morning_forecast_extractor` / `morning_persister` / `midday_persister` / `midday_sectors` / `event_persister` / `qa_briefing` / `reasoning_stream` / `anomaly_detection` / `data_guard` / `target_profile` / `chat_task_manager`

## 六、层 1 交互与运行时（流式/会话/护栏/投影）

- `agents/general/`（chat 链路）、`api/`（HTTP 接入）、前端 + ws（流式输出，在 aistock-app-api/前端）
- 投影逻辑（同一判断 → 长文/卡片/语音/通知）散在各 worker 与 `briefing`，未独立成层（gap-inventory 待讨论项）

## 七、横切基础设施（跨层公共设施）

- `observability/`（追踪/计费）、`services/token_usage.py`（token 采集）
- `services/key_pool.py`（多 key 池）、`services/mail_sender.py`（邮件）、`services/archiver.py`（归档）
- `services/scheduler.py` + `task_runner.py` + `task_store.py`（定时任务基础设施）
- `services/user_facing_copy.py`（文案）、`services/iterate_mail.py`（迭代邮件通知）
- `schemas/`（数据契约）、`trace/`（溯源）、`utils/`（工具函数）

---

## 八、盘点结论（六层边界稳定还需要什么）

1. **services/ 大杂烩已拆清**：约 70 个业务编排（层 2）+ 12 数据访问（层 3）+ 4 缓存（层 4）+ 1 模型（层 5）+ 4 验证（层 6）+ 约 8 横切。逻辑归属清晰，物理目录待后续拆。
2. **真正「缺一层」的是投影**：北极星 §3.6 要「同一判断投影不同形态」，但投影逻辑现在散在 worker/briefing，六层里归「层 1 交互」，但没有独立载体（gap-inventory 待讨论项 12 之外的新增观察）。
3. **层 4 记忆最薄**：短期状态（AgentState）有，长期六类记忆只有 `memory_kinds.py` 常量，FACT/CASE 未落地。
4. **层 6 离线调优「有函数没接电」**：iterate 回放评分在跑，但错误标签→方法候选→A/B 后半段无人调用（对应 gap-inventory 差距 4）。

> 本盘点与总纲 §7.10.2（六层职责边界）、§7.11（目录结构）、`gap-inventory.md`（待讨论清单）配套。六层边界以总纲 §7.10.2 为准，本文件是「现状代码落在哪一层」的事实地图。
