# 批处理链路清单（自动生成）

> 本文件由 `python scripts/batch_flows.py render` 生成，**不要手改**。
> 真源：`docs/architecture/batch-flows.yaml`；更新时间：2026-12-01

## 1. Cron 任务

| job id | cron | 入口 | workers | flow | 条件 |
|---|---|---|---|---|---|
| event_scrape_daily | `45 8 * * 0-4` | `_run_event_scrape_job` | event_scrape | morning | - |
| morning_briefing | `50 8 * * 0-4` | `_run_morning_task` | morning | morning | - |
| broadcast_chain | `0 9 * * 0-4` | `_run_broadcast_task` | morning, wind_leader, hot_burst, trend_score, broadcast | morning | - |
| event_scrape_non_trading | `30 8,12,18,22 * * *` | `_run_non_trading_event_scrape_job` | event_scrape | pre_market | - |
| impact_sectors_precompute | `0 7 * * *` | `run_impact_sectors_precompute` | impact_sectors | pre_market | - |
| calendar_seed_import | `30 7 * * 0-4` | `_run_calendar_seed_import` | calendar_seed | pre_market | - |
| calendar_scrape | `40 7 * * 0-4` | `_run_calendar_scrape` | calendar_scrape | pre_market | - |
| expectation_diff_morning | `0 8 * * 0-4` | `_run_expectation_diff` | expectation_diff | pre_market | - |
| event_scrape_intraday | `0 10-14 * * 0-4` | `_run_event_scrape_job` | event_scrape | midday | - |
| midday_briefing | `5 12 * * 0-4` | `_run_midday_task` | midday | midday | - |
| midday_broadcast | `15 12 * * 0-4` | `_run_midday_broadcast_task` | midday_broadcast | midday | - |
| intraday_snapshot | `25 12 * * mon-fri` | `_run_intraday_snapshot_task` | intraday_snapshot | midday | - |
| rhythm_master_midday | `30 12 * * 0-4` | `_run_rhythm_master_midday` | rhythm_master | midday | - |
| expectation_diff_intraday | `30 11,13 * * 0-4` | `_run_expectation_diff` | expectation_diff | afternoon | - |
| intraday_snapshot_tail | `25 14 * * mon-fri` | `_run_intraday_snapshot_tail_task` | intraday_snapshot | afternoon | - |
| rhythm_master_tail | `30 14 * * mon-fri` | `_run_rhythm_master_tail` | rhythm_master | afternoon | - |
| event_scrape_close | `5 15 * * 0-4` | `_run_event_scrape_job` | event_scrape | evening_event | - |
| review_quick | `30 15 * * 0-4` | `_publish_review_quick_event` | review_quick_event | evening_event | quick_snapshot_enabled=true |
| review_full | `30 18 * * 0-4` | `_publish_review_full_event` | review_full_event | evening_event | quick_snapshot_enabled=true |
| evening_chain | `30 15 * * 0-4` | `_run_evening_chain_task` | review, snapshot, iterate, brief, broadcast | evening_legacy | quick_snapshot_enabled=false |
| sentiment_temp | `0 17 * * 0-4` | `_run_sentiment_temp_task` | sentiment | offline | - |
| prediction_validate | `0 16 * * 0-4` | `_run_prediction_validate_task` | prediction_validator | offline | - |
| prediction_stats | `5 16 * * 0-4` | `_run_prediction_stats_task` | prediction_stats | offline | - |
| attribution_feedback | `10 16 * * 0-4` | `_run_attribution_feedback_task` | attribution_feedback | offline | - |
| rhythm_master_after_close | `30 17 * * mon-fri` | `_run_rhythm_master_after_close` | rhythm_master | offline | - |
| sector_wind_prediction | `30 19 * * 0-4` | `_run_sector_wind_prediction_task` | sector_prediction | evening_event | - |
| rhythm_master_morning | `0 9 * * 0-4` | `_run_rhythm_master_morning` | rhythm_master | morning | - |
| iterate_case_build | `30 16 * * 0-4` | `_run_iterate_build_task` | iterate | offline | iterate_enabled=true |
| iterate_daily | `0 17 * * 0-4` | `_run_iterate_daily_task` | iterate | offline | iterate_enabled=true |
| method_learning | `0 18 * * 0` | `_run_method_learning_task` | iterate | offline | iterate_enabled=true |

## 2. EventBus 通道

| channel | producer | consumers | group | next |
|---|---|---|---|---|
| `review_quick` | review_quick (cron) | ReviewQuickConsumer | evening_chain | snapshot, review_done |
| `review_full` | review_full (cron) | ReviewFullConsumer | evening_chain | snapshot, review_done |
| `review_done` | ReviewQuickConsumer / ReviewFullConsumer | PredictionConsumer, SectorTraceConsumer | prediction_chain / sector_chain | prediction, sector_trace |
| `snapshot` | ReviewQuickConsumer / ReviewFullConsumer | SnapshotConsumer | evening_chain | broadcast_quick, iterate |
| `iterate` | SnapshotConsumer | IterateConsumer | evening_chain | broadcast_evening |
| `broadcast` | SnapshotConsumer (quick) / IterateConsumer (evening) | BroadcastConsumer | evening_chain | - |

## 3. 手动 Trigger

| route | entry | workers |
|---|---|---|
| `GET /briefing/morning` | `morning_briefing` | supervisor_graph |
| `POST /briefing/morning/trigger` | `trigger_morning_briefing` | morning |
| `POST /briefing/event/trigger` | `trigger_event_briefing` | event |
| `POST /briefing/event-scrape/trigger` | `trigger_event_scrape` | event_scrape |
| `POST /briefing/rhythm-master/trigger` | `trigger_rhythm_master` | rhythm_master |
| `POST /briefing/review/trigger` | `trigger_review_briefing` | review |
| `POST /briefing/broadcast/trigger` | `trigger_broadcast_chain` | morning, wind_leader, hot_burst, trend_score, broadcast |
| `POST /briefing/broadcast/only` | `trigger_broadcast_only` | broadcast |
| `POST /briefing/wind-leader/trigger` | `trigger_wind_leader` | wind_leader |
| `POST /briefing/trend-score/trigger` | `trigger_trend_score` | trend_score |
| `POST /trace/stock/trigger` | `trigger_stock_trace` | stock_trace |
| `GET /briefing/alert` | `alert_briefing` | alert |
| `POST /admin/trigger/review_quick` | `trigger_review_quick` | review_quick_event |
| `POST /admin/trigger/review_full` | `trigger_review_full` | review_full_event |
| `POST /admin/trigger/evening_chain` | `trigger_evening_chain` | review, snapshot, iterate, brief, broadcast |
| `POST /admin/trigger/midday` | `trigger_midday` | midday |

## 4. 链路图

### 盘前准备链

07:00 影响板块预计算 → 07:30 种子 → 07:40 抓取 → 08:00 预期差；08:30 非交易日抓取独立

```mermaid
flowchart LR
  n_impact_sectors["07:00 影响板块预计算"]
  n_calendar_seed["07:30 日历种子"]
  n_calendar_scrape["07:40 日历抓取"]
  n_expectation_diff["08:00 预期差首判"]
  n_non_trading_scrape["08:30 非交易日抓取"]
  n_calendar_seed --> n_calendar_scrape
  n_calendar_scrape --> n_expectation_diff
```

### 早间链

08:45 事件抓取 → 08:50 晨报 → 09:00 播报串行链

```mermaid
flowchart LR
  n_event_scrape["08:45 事件抓取"]
  n_morning["08:50 晨报"]
  n_rhythm_morning["09:00 盘前节奏"]
  n_wind_leader["风口龙头"]
  n_hot_burst["机构调研"]
  n_trend_score["趋势评分"]
  n_broadcast["09:00 播报"]
  n_event_scrape --> n_morning
  n_morning --> n_wind_leader
  n_wind_leader --> n_hot_burst
  n_hot_burst --> n_trend_score
  n_trend_score --> n_broadcast
  n_morning --> n_rhythm_morning
```

### 午间链

12:00 事件增量 → 12:05 午报 → 12:15 播报；12:25 快照 → 12:30 节奏

```mermaid
flowchart LR
  n_event_scrape_intraday["10:00-14:00 事件增量"]
  n_midday["12:05 午报"]
  n_midday_broadcast["12:15 午报播报"]
  n_snapshot_midday["12:25 快照"]
  n_rhythm_midday["12:30 午间节奏"]
  n_event_scrape_intraday --> n_midday
  n_midday --> n_midday_broadcast
  n_snapshot_midday --> n_rhythm_midday
```

### 午后链

11:30/13:00 预期差补判；14:25 快照 → 14:30 尾盘节奏

```mermaid
flowchart LR
  n_expectation_intraday["11:30/13:00 预期差"]
  n_snapshot_tail["14:25 快照"]
  n_rhythm_tail["14:30 尾盘节奏"]
  n_snapshot_tail --> n_rhythm_tail
```

### 晚间链（事件驱动，生产）

quick 与 full 两条子链；review_done 分叉到 prediction 与 sector_trace

```mermaid
flowchart LR
  n_review_quick["15:30 复盘 quick"]
  n_snapshot_quick["15:35 快照 quick"]
  n_broadcast_quick["quick 播报"]
  n_review_full["18:30 复盘 full"]
  n_snapshot_full["18:35 快照 full"]
  n_iterate["迭代"]
  n_broadcast_evening["晚报播报"]
  n_review_done["review_done"]
  n_prediction["大盘预判"]
  n_sector_trace["板块溯源"]
  n_sector_prediction["板块预判"]
  n_sector_wind["19:30 全量板块预判"]
  n_review_quick --> n_snapshot_quick
  n_snapshot_quick --> n_broadcast_quick
  n_review_full --> n_snapshot_full
  n_snapshot_full --> n_iterate
  n_iterate --> n_broadcast_evening
  n_review_quick --> n_review_done
  n_review_full --> n_review_done
  n_review_done --> n_prediction
  n_review_done --> n_sector_trace
  n_sector_trace --> n_sector_prediction
  n_sector_prediction --> n_sector_wind
```

### 自选股洞察（波动率阈值事件驱动）

触发源在 app-api（个股波动率/异动阈值命中），Python 侧只消费 Redis Stream；当前只跑 fast lane，deep lane 为目标未接线

```mermaid
flowchart LR
  n_node_threshold["app-api 波动率阈值命中"]
  n_insight_stream["Redis Stream watchlist-insight.jobs"]
  n_insight_consumer["InsightConsumer"]
  n_insight_worker["InsightWorker.analyze"]
  n_insight_fast["fast lane（确定性候选 + 1 次 LLM + 规则兜底）"]
  n_insight_result["write_result → Node 校验/发布卡片"]
  n_insight_retry["快照未就绪 → 不 ack / reclaim"]
  n_insight_dlq["DLQ（超过 max_attempts）"]
  n_node_threshold --> n_insight_stream
  n_insight_stream --> n_insight_consumer
  n_insight_consumer --> n_insight_worker
  n_insight_worker --> n_insight_fast
  n_insight_fast --> n_insight_result
  n_insight_worker --> n_insight_retry
  n_insight_retry --> n_insight_consumer
  n_insight_consumer --> n_insight_dlq
```

### EventBus 事件驱动链

异步边界：channel → consumer → next channel；worker 内部细节见 review / snapshot / iterate / broadcast

```mermaid
flowchart LR
  n_scrape_close["15:05 事件抓取"]
  n_review_quick["review_quick 事件"]
  n_c_review_quick["ReviewQuickConsumer"]
  n_review_full["review_full 事件"]
  n_c_review_full["ReviewFullConsumer"]
  n_snapshot["snapshot 事件"]
  n_c_snapshot["SnapshotConsumer"]
  n_iterate["iterate 事件"]
  n_c_iterate["IterateConsumer"]
  n_broadcast["broadcast 事件"]
  n_c_broadcast["BroadcastConsumer"]
  n_review_done["review_done 事件"]
  n_c_prediction["PredictionConsumer"]
  n_c_sector_trace["SectorTraceConsumer"]
  n_sector_prediction["板块预判级联"]
  n_scrape_close --> n_review_quick
  n_scrape_close --> n_review_full
  n_review_quick --> n_c_review_quick
  n_review_full --> n_c_review_full
  n_c_review_quick --> n_snapshot
  n_c_review_full --> n_snapshot
  n_snapshot --> n_c_snapshot
  n_c_snapshot --> n_broadcast
  n_c_snapshot --> n_iterate
  n_iterate --> n_c_iterate
  n_c_iterate --> n_broadcast
  n_broadcast --> n_c_broadcast
  n_c_review_quick --> n_review_done
  n_c_review_full --> n_review_done
  n_review_done --> n_c_prediction
  n_review_done --> n_c_sector_trace
  n_c_sector_trace --> n_sector_prediction
```

### 晚间链（旧串行，仅在 quick_snapshot_enabled=false）

旧链保留回滚；与事件驱动链互斥

```mermaid
flowchart LR
  n_review["15:30 复盘"]
  n_snapshot["15:35 快照"]
  n_iterate_legacy["15:40 迭代"]
  n_brief["brief 聚合"]
  n_broadcast_legacy["播报"]
  n_review --> n_snapshot
  n_snapshot --> n_iterate_legacy
  n_iterate_legacy --> n_brief
  n_brief --> n_broadcast_legacy
```

### 收盘后离线链

验证/统计/反馈/情绪/节奏/迭代；多数相互独立，只标真实先后关系

```mermaid
flowchart LR
  n_sentiment["17:00 情绪温度"]
  n_validate["16:00 预判验证"]
  n_stats["16:05 命中率统计"]
  n_attribution["16:10 归因弱反馈"]
  n_iterate_case["16:30 产片"]
  n_iterate_daily["17:00 迭代"]
  n_rhythm_close["17:30 收盘定档"]
  n_method_learning["周日 18:00 方法学习"]
  n_validate --> n_stats
  n_stats --> n_attribution
  n_iterate_case --> n_iterate_daily
```

## 5. 后续演进

### C. 只图化复杂链（后续变更）

- 状态：`planned`
- 范围：evening_event, morning
- 做法：先把晚间事件链和早间播报串行链抽成 LangGraph 子图（每个 worker 一个 node， 事件/时间作为条件边），由现有 cron/EventBus 触发子图； 简单 cron（快照、情绪、验证、节奏）继续保持普通函数。
- 前置：
  - 方案 A 的 YAML/Mermaid 在 CI 中稳定运行，代码与清单不漂移
  - 明确子图的 run_id、幂等键、超时与回滚语义
  - 保留“旧链只读 + flag 回滚”能力，按 D1–D4 验收
- 风险：
  - 图与函数两套运行时并存，边界不清会重新变乱
  - EventBus 的 retry/DLQ 语义不能简单搬进图
