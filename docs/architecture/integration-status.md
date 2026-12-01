# 接入状态（2026-12-01）

> 本文件只记录状态；**规范见 [team-integration-spec.md](./team-integration-spec.md)**。
> 状态变化时更新本文件，不改规范正文。
>
> 平台前置 P0–P3 已完成并合入 `main`：P0 manifest loader / capability resolver、P1 RankingArtifact /
> DualLayerScript 契约、P2 D2 门控适配器、P3 relation selector。下文描述当前 `main` 状态。

## 1. worker 档位与接线状态

| worker | 档位 | 接线状态 | 缺什么 / 证据 |
|---|---|---|---|
| review | 3 档 | D1 完成；研究链 + 影子；manifest / flag 依赖 / judgment_id 血缘 / 影子信封已补齐（REVIEW-01~04，本地未提交） | D2 未观察（需服务器产 3 个冻结案例 + 人工 GT + 生产 `review_research_shadow` ≥3 交易日） |
| morning | 2 档 | **T1 已在 `origin/main` 实现（#194）；当前分支未合入**；当前分支只有 `morning_judgment_shadow` 契约影子 | 合入 T1 或切到含 T1 的分支；D2 未观察 |
| event | 2 档候选 | 自研 C+，未接研究内核 | 待评估是否接账本/PIT |
| prediction（大盘） | 2→3 档候选 | 未接 | 历史预判检索、父子关系、账本 |
| prediction（板块） | 1 档-A | 已接线级联 | confidence 门、统一契约/影子 |
| midday | 1 档-A | **D1 完成**：`BriefingEnvelope(MiddayBody)` + `ShadowComparisonEnvelope(content_type=briefing_v1, slot=mid)` 影子已接，`BRIEFING_CONTRACT_MODE` 默认 off；`midday_judgment.lineage` 提供父判断（缺失标 `parent_missing`）；旧链输出/落库不变 | D2：3 个冻结案例已落 `tests/fixtures/d2/midday/`；还需生产 shadow ≥3 交易日 + `flag_gate` 回放证据 |
| broadcast（evening 分支） | 1 档-A | **D1 完成**：`DualLayerScript` + `ShadowComparisonEnvelope(content_type=dual_layer, slot=post)` 影子已接，默认 off；`brief.v1` 缺失/degraded → `insufficient`，音频应有缺失 → `partial`；父 `evening:<date>` 仅引用 brief 工件显式落库值，否则 `parent_missing` | D2：3 个冻结案例已落 `tests/fixtures/d2/broadcast_evening/`；还需生产 shadow ≥3 交易日 + `flag_gate` 回放证据；`evening:<date>` writer 仍未实现（brief 聚合器不落 judgment_id） |
| midday_broadcast / rhythm_master | 1 档 | 未接统一契约/影子；`midday` / `broadcast_evening` 已登记 D2 门控 adapter（P2） | 契约、provenance、影子归档；冻结案例 |
| wind_leader | 1 档-A | **D1 完成（未提交）**：`RankingArtifact` + `ShadowComparisonEnvelope` 影子已接，`interactive_analysis_mode` 默认 off；旧链输出/落库不变 | D2：3 个冻结案例 + 生产 shadow ≥3 交易日 + `flag_gate` 证据；回放层需补 `/internal/wind-leaders` 切片读取 |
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
| 判断血缘 L1/L2 | 代码已提交 | 端到端回放核对 |
| `ShadowComparisonEnvelope` | 契约已接 | morning T1 仍用旧 `baseline.output/candidate.output`，缺 `content_type` |
| Langfuse | 代码 + compose 已接，默认关 | 生产开关与数据未核实 |
| `flag_gate` | CLI 已接；支持 capability 枚举（off/shadow/active）与 ranking/briefing/dual-layer 确定性评分（P2） | 未进调度；`wind_leader`/`midday`/`broadcast_evening` 仍需 worker 冻结案例 |
| relation selector | 已实现（`research/relation_selector.py`，P3）：按 §5.7 规则 10 确定性推导 relation | 待 worker 在产出 artifact 时调用；当前多数 worker 仍写固定 relation / 未写 |
| lineage resolver | 已实现（`research/lineage.py`，P1.1）：只引用已落库上游，缺失/异常标 `parent_missing`；review/midday 已接入，`BriefingEnvelope` 补 `artifact_id/judgment_id/parent_status` | morning 仍硬编码 review/prediction 父 ID，待接入 |
| insight deep lane | 未接线 | 只有 fast lane |
| alert / stock / sector / wind / trend / hot_burst 契约/provenance | 未接线 | 1 档 Packet |
| midday / broadcast 研究内核 | 未接线 | 2 档 Packet |
| event 研究内核 | 未接线 | 2 档候选评估 |
| general_verification 卡 | 文件存在 | 无 agent 静态路由 |
