# 跨功能联动与 morning T1 设计（2026-11-30）

> 状态：已确认的设计；与 `audit/2026-11-30-architecture-audit.md` §5A 配套。
> 说明：#225 更新版；当前以本文件 + 架构审计 md/html 为准。旧的 `audit/2026-11-30-linkage-design.md` 已归档到 `docs/archive/2026-11/architecture-legacy/`。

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

## 6. broadcast evening：为什么保留 `brief_evening`

- `brief_evening` 不是原始报告，是 `projection/briefing.py` 从 review 的 `market_trace.trace` + snapshot 投影出的三条 brief，带 evidence URL。
- 直接让 broadcast 读 review 的 `JudgmentArtifact`：能拿到结构化 claim/confidence/parent/relation，但 broadcast 需要自己做选择与格式化，容易变成第二个投影路径，甚至重新解释结论。
- **已落地（2026-12-01，#223）**：保留 `brief_evening` 作为播报输入，落库 content 顶层携带 `judgment_id="evening:<date>"` / `artifact_id="briefing_evening:<date>"` / `parent_judgment_ids` / `relation` / `evidence_ids`；item 级不带血缘。broadcast 仍读一个投影，同时血缘可审计。

## 7. 现状缺口（代码事实）

- `parent_judgment_ids` 已由 morning / midday / evening / review / wind_leader 写入；`briefing_midday` 校验要求非空（`research/contracts/briefing.py`）。
- `build_midday_judgment` 已写 `parent_judgment_ids`（`projection/midday.py`），由 `resolve_persisted_parents` 判定后传入。
- `PredictionResult` 没有 `parent_prediction_ids` 字段；prediction 用 `parent_judgment_ids`。大盘父改为校验已加载 review artifact 的 `lineage.judgment_id`；板块父改为读 sector_trace 落库 `judgment_ids`，缺失标 `parent_missing`。
- `sector_trace` 已写 `judgment_ids: {板块: sector_trace:<date>:<板块>}` + review 父（`agents/workers/sector_trace.py:_attach_sector_trace_lineage`）。
- `SectorChainResult` 已有 `confidence`（`schemas/sector_trace.py`，`derive_sector_confidence`）。
- `SectorTraceConsumer` 级联 `predict_sector` 的置信度门仍需复核。
- `memory/facts.py` 的 `list_facts_by_source` 已被 review 跨期回查消费（#224，默认关）。
