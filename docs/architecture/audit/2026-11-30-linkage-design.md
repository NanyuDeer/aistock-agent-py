# 跨功能联动与 morning T1 设计（2026-11-30）

> 状态：已确认的设计；与 `2026-11-30-architecture-audit.md` §5A 配套。
> 说明：本文件是稳定副本。`aistock-agent-py` 仓库正被另一会话并行修改，repo 内文档可能被覆盖；以本文件 + 架构审计 md/html 为准。

## 1. 两条独立链（已确认）

```text
大盘链：review_full → 大盘 prediction
板块链：review_full → sector_trace → 板块 prediction
```

- **大盘预见只读大盘溯源**，不读 `sector_trace`。
- **板块预见只读板块溯源**，不读大盘预见。
- 两条链互不消费；`sector_trace` 的置信度只门控板块预见。

当前代码方向已经正确：`PredictionConsumer`（大盘）与 `SectorTraceConsumer`（板块）是两个独立消费组，均消费 `review_done`（`domain/event/event_consumers.py:476-546`）。缺口是 `SectorTraceConsumer` 内级联 `predict_sector` 没有置信度门。

## 2. morning 接 T1（已确认，不接 T2）

morning 已有 ReAct 搜索，缺证据账本、多源核验、可证伪情景、显式不足。T1 只做 5 个 stage：

1. `MorningEvidenceStage`：隔夜外盘 / 新闻 / 昨日 review → EvidenceLedger（source_level、event_time、published_at、fetched_at）。
2. `MorningAmbiguityStage`：确定性挑出 3–5 个“影响大但证据不足/来源冲突”的事件。
3. `MorningTargetedSearchStage`：只对这些事件补搜（1 轮，独立 TokenMeter）。
4. `MorningSufficiencyLiteStage`：每个关键事件至少 1 个独立来源 + 时间戳；不足显式“证据不足”。
5. `MorningWriterStage`：单写者产出 `BriefingEnvelope`，scenario 必须绑 `evidence_ids` + invalidator。

不做：debate / local revision / collaboration / 全量 gap loop（这些是 review 的 T2）。
约束：08:58 硬截止；超时回退旧链；flag 默认 false；预算待定，参考 review 的真实 token/耗时分布（review 目前 `search_budget_seconds=10.0`、`review_token_budget=0`）。

## 3. 统一 Confidence

- 共享类型：`ConfidenceLevel = high | medium | low`。
- review：沿用 `MarketTraceResult.confidence`（已有 high/medium/low）。
- sector_trace：`SectorChainResult` 新增 `confidence`，由确定性规则派生：
  - `high`：`attribution_status=sufficient` + `missing_evidence` 为空 + ≥2 个独立来源 URL；
  - `medium`：`sufficient` + 1 个来源 URL；
  - `low`：`insufficient` 或 `missing_evidence` 非空。
- 板块 prediction：只在 `confidence in {high, medium}` 时级联；`low` 跳过并记 `sector_prediction_skipped_low_confidence`。
- 门控 flag 默认 `false`，影子观察后再开；不使用 LLM 自报 confidence 代替确定性派生。
- 大盘 prediction：记录父 review 的 `confidence` 与 `parent_judgment_ids`；默认不因 low 拒绝执行（gate 可选，默认关）。

## 4. L1+L2 最小落地

1. **L1 父子关系**：morning 产出稳定 `judgment_id`；midday 写 morning；review 写 morning+midday；大盘 prediction 写 review；板块 prediction 写 sector_trace。
2. **L2 relation**：`confirm / weaken / revise / reverse / explain / verify / carry_forward`；冲突写 `ContradictionEvent`。
3. **Confidence**：共享类型 + `SectorChainResult.confidence` 派生 + 板块 prediction 门控。
4. 暂缓：facts 读取（L3）、prediction 父子（L4）、broadcast 改造（L5）。

## 5. 依赖边（按现有调度）

| 时间 | 产出 | 读谁 | 关系 |
|---|---|---|---|
| 前晚 18:30 后 | 大盘链：review_full → 大盘 prediction；板块链：review_full → sector_trace → 板块 prediction | — | 次日 morning 的父判断 |
| 08:50 | morning envelope | 前晚 review_full + 大盘/板块 prediction、隔夜事件 | 盘前情景 |
| 09:00 | broadcast morning | morning | 只投影 |
| 12:05 | midday judgment | morning（必须 parent ids）、盘中数据 | confirm / weaken / revise / reverse |
| 12:15 | midday broadcast | midday | 只投影 |
| 15:30 | review_quick | morning + midday + 当日事件 | 初步验证/反驳 |
| 18:30 | review_full | review_quick + event/sector/stock trace | 权威归因 |
| 18:30 后 | 板块链：sector_trace → 板块 prediction | review_full | 板块级 |
| 18:30 后 | 大盘链：大盘 prediction | review_full | 大盘级 |
| 晚间 | broadcast evening | `brief_evening`（review 的投影） | 只投影 |
| 次日 08:50 | morning | 前晚 review_full + 两条 prediction | 闭环 |

## 6. broadcast evening：投影层只给内容，不带血缘

- `brief_evening` 是**投影**：只包含播报需要的内容（归因结论 / 板块变化 / 市场快照），不携带 `judgment_id / parent_judgment_ids / relation` 等审计元数据。
- **血缘属于 artifact 与 RunArchive**：review / midday / prediction 的 lineage 写在 artifact 和 RunArchive 里；广播输入保持干净。
- 如果要从某次播报回溯到源判断，用 RunArchive 的 `run_id + report_date` 关联，或在持久化 brief 的 **metadata sidecar** 写 `source_judgment_id`；**不要写进 broadcast 读的 content**。
- 长期方向：`BriefingEnvelope → BroadcastProjection（投影层）→ broadcast`。不是让 broadcast 直接读 `BriefingEnvelope`；envelope 是结构化判断，投影层负责把它变成口播稿。
- `confidence` 如果要展示给用户，可以作为投影字段保留；否则留在 artifact。

## 7. 现状缺口（代码事实）

- `parent_judgment_ids` 已在 `Judgment` / `BriefingEnvelope` 声明，但全仓无人写入；`briefing_midday` 校验要求非空（`research/contracts/briefing.py:81-85`）。
- `build_midday_judgment` 不写 `parent_judgment_ids`（`projection/midday.py:67-123`）。
- `PredictionResult` 没有 `parent_prediction_ids` 字段。
- `SectorChainResult` 没有 `confidence` 字段（`schemas/sector_trace.py:24-34`）。
- `SectorTraceConsumer` 级联 `predict_sector` 没有置信度门（`domain/event/event_consumers.py:754-755`）。
- `memory/facts.py` 有 `list_facts` / `list_facts_by_source` 读 API，但没有 worker 消费。

## 8. 执行顺序 P0–P2（2026-12-01）

### P0 稳定与落地

1. 主仓稳定：等并行会话停止 push/merge，拉最新 main，确认无未合并冲突。
2. 执行 `LINEAGE-01` packet：共享 lineage 契约 → artifact 字段 + sector confidence → 板块 confidence 门 → morning/midday lineage → review/prediction lineage → 投影边界守护。
3. 稳定文档合回主仓：`docs/new-chain-docs` @ `e37ea20c` rebase/cherry-pick；spec §12 morning T1、§5.5 两条链。
4. 飞书 Base 负责人更新：sector→尹辰、prediction→尹辰、insight_worker→李俊良、个股情报/详情/业绩→高婧雯、即时通知→林晓研；陈菲待定。
5. 全员 manifest PR：每个 worker owner 只改绿区，零行为变化。

### P1 双链对比

6. morning T1 packet：5 stages、08:58 硬截止、独立 TokenMeter、flag 默认 false。
7. morning 影子 3 个交易日，与旧链对比；预算对比后再定。
8. review shadow 生产验证：最新 main + `REVIEW_RESEARCH_SHADOW=true`、`REVIEW_SHADOW_FULL_REPORT=true`、`REVIEW_ON_DEMAND_SEARCH=false`；查 18:30 归档与双栏页。
9. 投影边界纳入 CI：`brief_evening` 不携带 lineage。

### P2 后续联动

10. L3 facts 读取：`list_facts(day)` / `list_facts_by_source` 接入 morning/review。
11. L4 prediction 父子：`PredictionResult` 补 `parent_judgment_ids` + `relation`。
12. event 评估：review/morning 稳定后再评估共享传导链。
13. 陈菲安排：个股详情页前端实现或其他 worker。

### 门禁

- 进入 P1 前：P0 的 LINEAGE-01 测试全绿、docs 已合回、Base 负责人唯一。
- 进入 P2 前：morning 影子 ≥3 交易日、review shadow 可回读、投影边界测试在 CI。
