# 接入状态（2026-12-01）

> 本文件只记录状态；**规范见 [team-integration-spec.md](./team-integration-spec.md)**。
> 状态变化时更新本文件，不改规范正文。
>
> 平台前置 P0–P3 与 P1.1/P2.1 已完成并合入 `main`：P0 manifest loader / capability resolver、P1 契约、
> P1.1 lineage resolver、P2 D2 门控适配器、P2.1 门控退化保护与回放接线、P3 relation selector。

## 1. worker 档位与接线状态

| worker | 档位 | 接线状态 | 缺什么 / 证据 |
|---|---|---|---|
| review | 3 档 | D1 完成（已合入 `main`）；manifest / flag 依赖 / judgment_id 血缘 / 影子信封已补齐（REVIEW-01~04）；父判断已接统一 lineage resolver；relation 改由 `select_relation(intent="verify")` 推导 | D2 **BLOCKED**：无 `data/cases/review` 切片，需服务器产 3 个 iterate 案例 + 人工签核 GT + 生产 `review_research_shadow` ≥3 交易日 |
| morning | 2 档 | D1 完成：T1 已合入 `main`；两个影子 flag 独立，两条影子均走 `ShadowComparisonEnvelope`；父判断改接 `research/lineage`；按 §5.7 规则 12，review + prediction 均为必需父，prediction 不可读即 `parent_missing`（不是缺陷）；生产报告已落 `judgment_id="morning:<date>"` + `artifact_id="briefing_morning:<date>"`，下游按 ID 校验（规则 16） | D2 未观察；prediction 报告当前无写入方，父判断恒 `parent_missing`，待 prediction writer 上线 |
| event | 2 档候选 | 自研 C+，未接研究内核 | 待评估是否接账本/PIT |
| prediction（大盘） | 2→3 档候选 | 未接 | 历史预判检索、父子关系、账本 |
| prediction（板块） | 1 档-A | 已接线级联 | confidence 门、统一契约/影子 |
| midday | 1 档-A | **D1 完成**：`BriefingEnvelope(MiddayBody)` + 影子已接，`BRIEFING_CONTRACT_MODE` 默认 off；父判断走 `resolve_persisted_parents`，父存在时 `relation` 由 `select_relation(intent=carry_forward)` 推导，缺失 `parent_status=parent_missing` + 空列表 + `relation=None`；旧链输出/落库不变 | **D2 回放 BLOCKED**：`replay_runner` 无 `midday` 分支，切片 `window_before` 无 `morning_report` / `intraday_sectors` 字段，iterate 无 midday case source——不伪造 state/切片读取，P2.1 对未接线 agent fail-closed（`replay_unsupported`）；仍需 3 个 iterate 格式案例（人工 GT）+ 生产 shadow ≥3 交易日 |
| broadcast（evening 分支） | 1 档-A | **D1 完成**：`DualLayerScript`（`artifact_id=DualLayerScript:<date>:post`）+ 影子已接，默认 off；`brief.v1` 缺失/degraded → `insufficient`，音频应有缺失 → `partial`；父 `evening:<date>` 仅引用 brief 工件显式落库值，父存在时 `relation` 由 `select_relation(intent=explain)` 推导，否则 `parent_missing`；manual/interactive 有 `report_date` 时同样归档，缺失时显式告警 `broadcast_shadow_skipped` | D2：`flag_gate` 回放未接线（fail-closed）；需 3 个 iterate 格式案例 + 生产 shadow；`tests/fixtures/d2/broadcast_evening/` 只是 adapter 夹具，不能当 gate 案例；`evening:<date>` writer 已实现（2026-12-01）：`projection/briefing.py:attach_evening_lineage` 写 `judgment_id`/`artifact_id` + review 父 resolver，主链 `build_and_persist_brief` 与 QA 链 `run_qa_brief_chain` 共用；父缺失 → `parent_missing` + 空列表 + brief `degraded=true`；生产落库未核实 |
| evening（brief_evening 投影） | 1 档-A | **D1 完成**（2026-12-01）：无独立 LLM worker，`build_brief` 聚合 review 报告 → `agents/workers/evening_briefing.py:build_evening_envelope` 映射 `BriefingEnvelope(EveningBody)`；`brief_evening` 落库 content 顶层写 `judgment_id=evening:<date>` / `artifact_id=briefing_evening:<date>` / `parent_judgment_ids=[review:<date>]`（父 resolver）/ `relation=explain`；影子 `ShadowComparisonEnvelope(feature_id=evening, slot=post, content_type=briefing_v1)` 由 `BRIEFING_CONTRACT_MODE` 控制（默认 off），主链与 QA 链共用同一 helper；`research_kernel: none` | D2 未观察：需 3 个 iterate 格式案例 + 生产 shadow ≥3 交易日；回放切片 `evening_brief` 字段未定义前 `flag_gate` fail-closed；生产落库未核实 |
| midday_broadcast / rhythm_master | 1 档 | 未接统一契约/影子；`midday` / `broadcast_evening` 已登记 D2 门控 adapter（P2） | 契约、provenance、影子归档；冻结案例 |
| wind_leader | 1 档-A | **D1 完成**（已合入 `main`）：`RankingArtifact` + 影子已接，`interactive_analysis_mode` 默认 off；`_build_state` 与 `/internal/wind-leaders` 切片读取已接线（P2.1）；生产落库 content 副本已写 `judgment_id=wind_leader:<date>` / `artifact_id=ranking_wind_leader:<date>` 与可选父（无父 `ok` + `relation=None`，§5.8） | D2：3 个 iterate 格式案例 + 生产 shadow；gate 可直接评 `structured.items` |
| stock / sector / trend_score / hot_burst | 1 档 | 未接统一契约 | 契约、provenance、影子归档；冻结案例 |
| alert / stock_trace / sector_trace | 1 档-B | 结构化归因代码在 | 未接统一契约/影子；需证据锚定、并行降级、硬截止 |
| insight（自选股洞察） | 4 档 | fast lane 已有；deep lane 未接线 | deep lane + 两阶段写 + parent/relation |
| iterate | 0 档 | `iterate_enabled=false` | 只登记 manifest |
| general/chat、sector_wind_prediction、global_importance | 0 档 | legacy | 只登记 manifest |

## 2. 方法卡与离线闭环

- **方法卡接线**：`review` 已接 prompt 注入（`method_card_injection_enabled=false`）与硬约束驱动（`method_card_drive_enabled=false`）；其他 worker 无静态路由，`select_method` 只映射 `review → market_trace`。
- **卡文件**：`src/aistock_agent/prompts/methods/market_trace.yaml`、`general_verification.yaml`；后者暂无 agent 路由。
- **method_learning**：错误轴聚合 → draft 候选 → 离线 A/B → `ab_passed`（仅可提交人工复核）；不自动写生产卡。
- **开关**：`ITERATE_ENABLED`、`METHOD_LEARNING_ENABLED`、`METHOD_CARD_INJECTION_ENABLED`、`METHOD_CARD_DRIVE_ENABLED` 默认全 false；`method_learning` 周 job 需前两者同时开启。
- **fail-closed**：`METHOD_LEARNING_AB_CASE_IDS` 为空时不跑 A/B、不产出 `ab_passed`。
- **当前验证**：方法卡/方法学习/iterate 相关 targeted 单测 **99 passed**（2026-12-01 修正 confidence 轴为 D14 agent 自报口径）。
- **生产运行**：本地无 `data/method_candidates/` 或 iterate 产物；生产 `.env` / pm2 是否开启**未核实**。

## 3. 接了链但未跑通 / 未验证

| 项目 | 状态 | 缺什么 |
|---|---|---|
| review 影子 D2 | 已接，默认关 | 生产 ≥3 交易日观察 |
| morning T1 影子 D2 | 已接，默认关 | 生产 ≥3 交易日观察 |
| 方法卡注入/驱动 | 已接，默认关 | 打开 flag + 影子验证 |
| method_learning | 已接，默认关 | 固定 `METHOD_LEARNING_AB_CASE_IDS` + 生产证据 |
| iterate 日常 | 已接，默认关 | `ITERATE_ENABLED=true` + 产物 |
| 判断血缘 L1/L2 | morning / midday / evening / review / wind_leader 已在生产落库写规范 ID；prediction 写入 prediction 记录（非 analysis-report） | 端到端回放核对；prediction 与 sector_trace 父链有缺口（见 §5.8.1） |
| `ShadowComparisonEnvelope` | 契约已接：morning（含 T1）、midday、evening、review、broadcast 均已用统一信封 | 其余 worker 影子未接 |
| Langfuse | 代码 + compose 已接，默认关 | 生产开关与数据未核实 |
| `flag_gate` | CLI 已接；支持 capability 枚举与 ranking/briefing/dual-layer 评分（P2）；P2.1 增加退化证据保护（两臂全 0 → fail-closed）与 replay readiness（未接线 agent 直接 `replay_unsupported`）；通用透传 worker `structured`（wind_leader 已回传 `RankingArtifact.items`） | 未进调度；midday/broadcast 回放未接线；三家都需 iterate 格式案例 |
| relation selector | 已实现（`research/relation_selector.py`，P3）：按 §5.7 规则 10 确定性推导 relation | morning/midday/evening/review/wind_leader 已调用；prediction 仍硬编码父与 relation |
| lineage resolver | 已实现（`research/lineage.py`，P1.1）：只引用已落库上游，且必须校验报告内 `judgment_id` 与规范 ID 一致（规则 16），缺失/不匹配/异常一律 `parent_missing`；morning/review/midday/evening/wind_leader 已接入；prediction 读 prediction_records 的 `lineage.judgment_id`，板块 prediction 读 sector_trace 落库 `judgment_ids`；`BriefingEnvelope` 补 `artifact_id/judgment_id/parent_status` | prediction 不写 analysis-report（morning 已改读 records）；其余 worker 仍无 judgment writer |
| insight deep lane | 未接线 | 只有 fast lane |
| alert / stock / sector / trend / hot_burst 契约/provenance | 未接线 | 1 档 Packet（wind_leader 已接，见上表） |
| midday / broadcast 研究内核 | 未接线 | 2 档 Packet |
| event 研究内核 | 未接线 | 2 档候选评估 |
| general_verification 卡 | 文件存在 | 无 agent 静态路由 |
