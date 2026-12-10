# 接入状态（2026-12-10 更新）

> 本文件只记录状态；**规范见 [团队接入规范](2026-11-30-team-integration-spec.md)**。
> 状态变化时更新本文件，不改规范正文。
>
> **2026-12-10：15/16 worker D1 完成（iterate 为 0 档，只登记 manifest）；当前进入 D2。D2 未通过前不得标“生产跑通”。**
> §1.1 生产实况仍是 2026-12-02 02:40 的快照；12-10 的 D1 状态以 §1 为准，D2 生产证据待服务器复核。
>
> 平台前置 P0–P3 与 P1.1/P2.1 已完成并合入 `main`：P0 manifest loader / capability resolver、P1 契约、
> P1.1 lineage resolver、P2 D2 门控适配器、P2.1 门控退化保护与回放接线、P3 relation selector。

## 1. worker 档位与接线状态

| worker | 档位 | 接线状态 | 缺什么 / 证据 |
|---|---|---|---|
| review | 3 档 | D1 完成（已合入 `main`）；manifest / flag 依赖 / judgment_id 血缘 / 影子信封已补齐（REVIEW-01~04）；父判断已接统一 lineage resolver；relation 改由 `select_relation(intent="verify")` 推导 | D2 未通过：生产影子已观察 2 个交易日（11-30、12-01，7 个 run，1 个 candidate invalid）；`data/cases/review` 已有 2 个案例（需 ≥3）+ 2 份 GT（无签核字段）；`data/flag_gates` 不存在 |
| morning | 2 档 | D1 完成：T1 已合入 `main`；两个影子 flag 独立，两条影子均走 `ShadowComparisonEnvelope`；父判断改接 `research/lineage`；按 §5.7 规则 12，review + prediction 均为必需父，prediction 不可读即 `parent_missing`（不是缺陷）；落库副本代码写 `judgment_id="morning:<date>"` + `artifact_id="briefing_morning:<date>"`，下游按 ID 校验（规则 16）；生产存量 12-01 报告无 `judgment_id`，12-02 01:25 重启后待下一轮 | D2 未通过：12-01 生产合同影子 1 次；`morning_t1_shadow=true` 但 T1 影子 0 次（12-02 01:25 重启后待下一轮）；回放三件套已齐（§5.9，D1；`flag_gate --case-ids ""` → `no_cases`），但 `global_markets` producer 待定；prediction writer 已上线（#226），morning 从 prediction_records 校验 `lineage.judgment_id` |
| event | 1 档-A 底座（2026-12-02 裁决；2 档暂不接） | **D1 完成**（#232 EVENT-D1-01）：manifest / `ReportArtifact` 契约 / 影子 / 回放三件套 / 测试已接；自研 C+；2 档暂不接 | D2 未通过：3 冻结案例 + GT 签核 + `flag_gate` + 生产 shadow；2 档待 §17.2 重评条件满足 |
| forecast（预见，原 prediction 大盘；**独立 agent，不占 16 worker 名单**） | 2→3 档候选 | 2026-12-02 归属王昌泽；lineage 已写：`prediction:<date>:market` 写入 prediction 记录，review 父经 resolver + `select_relation`（#226）；生产 62 条，最新 12-01 有 judgment_id/父 review，更早记录无 lineage；**先重新设计并评审，评审通过后再接新链 D1（当前不接）** | 重设计方案 + 评审（设计已出：`docs/superpowers/specs/2026-12-04-forecast-worker-redesign-design.md`，待评审）；历史预判检索、证据账本、研究内核；生产记录无 `parent_status`。**2026-12-04 生产核查：12-02/03/04 连续 3 个交易日 `status=skipped`、`skip_reason=attribution_status=not_applicable`** —— 大盘预见实际已停止产出（最后一次 pending 为 12-01）；`prediction_service.py:773` 的 gate 只放行 `attribution_status ∈ {confirmed, hypothesis}`，而上游 review 报告（v2.0）不含该字段，推导口径待 review owner 复核 |
| prediction（板块） | 1 档-A | 已接线级联；lineage 已写：`prediction:<date>:sector:<name>`，父读 sector_trace 落库 `judgment_ids`（#226）；生产 896 条，最新 12-01 有 judgment_id/父 sector_trace | confidence 门、统一契约/影子、冻结案例；生产记录无 `parent_status`；sector_trace 存量无 `judgment_ids`，父 ID 来源待下一轮复核 |
| midday | 1 档-A | **D1 完成**：`BriefingEnvelope(MiddayBody)` + 影子已接，`BRIEFING_CONTRACT_MODE` 默认 off；父判断走 `resolve_persisted_parents`，父存在时 `relation` 由 `select_relation(intent=carry_forward)` 推导，缺失 `parent_status=parent_missing` + 空列表 + `relation=None`；旧链输出/落库不变 | **D2 未通过**：回放已接线（§5.9，D1；`flag_gate --case-ids ""` → `no_cases`），但 `morning_report` / `intraday_sectors` producer 待定；生产 `BRIEFING_CONTRACT_MODE=off`，影子 0 次；存量 12-01 报告父为 `briefing_morning:`（非规范 `morning:`）；仍需 3 个 iterate 格式案例（人工 GT）+ 生产 shadow ≥3 交易日 |
| broadcast（evening 分支） | 1 档-A | **D1 完成**：`DualLayerScript`（`artifact_id=DualLayerScript:<date>:post`）+ 影子已接，默认 off；`brief.v1` 缺失/degraded → `insufficient`，音频应有缺失 → `partial`；父 `evening:<date>` 仅引用 brief 工件显式落库值，父存在时 `relation` 由 `select_relation(intent=explain)` 推导，否则 `parent_missing`；manual/interactive 有 `report_date` 时同样归档，缺失时显式告警 `broadcast_shadow_skipped` | D2：回放已接线（§5.9，D1；`flag_gate --case-ids ""` → `no_cases`），但 `brief_evening` producer 待定；生产 `BRIEFING_CONTRACT_MODE=off`，影子 0 次；需 3 个 iterate 格式案例 + 生产 shadow；`tests/fixtures/d2/broadcast_evening/` 只是 adapter 夹具，不能当 gate 案例；`evening:<date>` writer 已实现（2026-12-01）：`projection/briefing.py:attach_evening_lineage` 写 `judgment_id`/`artifact_id` + review 父 resolver，主链 `build_and_persist_brief` 与 QA 链 `run_qa_brief_chain` 共用；父缺失 → `parent_missing` + 空列表 + brief `degraded=true`；生产存量 `brief_evening` 无 `judgment_id` |
| evening（brief_evening 投影） | 1 档-A | **D1 完成**（2026-12-01）：无独立 LLM worker，`build_brief` 聚合 review 报告 → `agents/workers/evening_briefing.py:build_evening_envelope` 映射 `BriefingEnvelope(EveningBody)`；`brief_evening` 落库 content 顶层写 `judgment_id=evening:<date>` / `artifact_id=briefing_evening:<date>` / `parent_judgment_ids=[review:<date>]`（父 resolver）/ `relation=explain`；影子 `ShadowComparisonEnvelope(feature_id=evening, slot=post, content_type=briefing_v1)` 由 `BRIEFING_CONTRACT_MODE` 控制（默认 off），主链与 QA 链共用同一 helper；`research_kernel: none` | D2 未通过：生产 `BRIEFING_CONTRACT_MODE=off`，影子 0 次；需 3 个 iterate 格式案例 + 生产 shadow ≥3 交易日；回放切片 `evening_brief` 字段未定义前 `flag_gate` fail-closed；生产存量 `brief_evening` 无 `judgment_id` |
| midday_broadcast | 1 档 | **D1 完成**（T06）：`DualLayerScript` + 影子 + 回放三件套（adapter / `_build_state` / `midday_report` 切片）；`BRIEFING_CONTRACT_MODE` 默认 off | 3 个冻结案例 + GT 签核 + `flag_gate` + 生产影子；`midday_report` producer 待补 |
| rhythm_master | 1 档 | **D1 完成**（T11）：取数接缝 `rhythm_source` + `REPLAY_READY_AGENTS` 登记 + `evaluate_position` 确定性评分器 + 研判段三分法日志（#230/#238/#239，生产 `bd50b770`）。**D2（2026-12-04 执行）**：7 个冻结案例（`rhythm_shadow_archive_scan`）✅；3 份 GT 人工签核 （`reviewer=王昌泽`、`confidence=high`、`d2_blockers=[]`）✅，其中 12-07 after_close **人工否决模型 1 档→0**（basis 12-04 收盘 -1.24%、广度 0.08、stage=ebb、certainty=low）；`flag_gate` **safe_to_enable=true**（old=new=0.7381，三案 0.7143/1.0/0.5），证据 `data/flag_gates/rhythm_master_judgment_shadow_20261204_205111_819332.json` ✅ | **仅差生产影子满 3 个交易日**（已观察 12-03、12-04）。注：`synthesis_available=false` 是设计（无 high 锚点时 `launch_outlook` 为空数组），不是故障；`market_thermal` 在 after_close/morning 为 null 属预期（该两档不读盘中快照） |
| wind_leader | 1 档-A | **D1 完成**（已合入 `main`）：`RankingArtifact` + 影子已接，`interactive_analysis_mode` 默认 off；`_build_state` 与 `/internal/wind-leaders` 切片读取已接线（P2.1）；落库副本代码写 `judgment_id=wind_leader:<date>` / `artifact_id=ranking_wind_leader:<date>` 与可选父（无父 `ok` + `relation=None`，§5.8）；生产 `INTERACTIVE_ANALYSIS_MODE=off`，影子 0 次；存量 12-01 报告无 `judgment_id` | D2：3 个 iterate 格式案例 + 生产 shadow；gate 可直接评 `structured.items` |
| stock / sector / hot_burst | 1 档 | **stock D1 完成 + D2 产片源已接**（#240/T18，D2 产片源 #243）：`ReportArtifact` + 影子 + 回放三件套（adapter / `_build_state` / `stock_snapshot` 切片 fail-closed）+ 契约/降级测试；`INTERACTIVE_ANALYSIS_MODE` 默认 off。**sector D1 完成**（#233/T07）：`ReportArtifact` + 影子 + 回放三件套 + `evaluate_report`；**hot_burst D1 完成**（#231）：`RankingArtifact` + 影子 + 回放三件套 | 三者均进入 D2：各 3 个冻结案例 + GT 签核 + `flag_gate` + 生产 shadow；stock 需服务器侧产 3 案例（`stock_snapshot` 产片源已就绪），sector/hot_burst 需补案例与 GT；本地不伪造证据 |
| trend_score | 1 档 | **D1 完成**（T19，2026-12-03 林晓研）：`RankingArtifact`（`judgment_id=trend_score:<date>` / `artifact_id=scorecard_trend:<date>`，§5.7）+ 落库副本血缘（§5.8）+ 影子 `ShadowComparisonEnvelope(feature_id=trend_score)`，`INTERACTIVE_ANALYSIS_MODE` 默认 off；回放三件套已接（adapter / `_build_state` / `/internal/trend/top` 切片读取，fail-closed 不回退实时）；切片契约提案 `window_before.trend_ranking`（字段名+来源+scoreDate 时间边界，见 `trend_score_ranking.py` docstring，**待平台 owner 批准 §5.9.3 待定义行**） | D2：切片 producer 待批准后产 3 个冻结案例 + GT 签核 + 生产 shadow ≥3 日；`flag_gate --agent trend_score --flag interactive_analysis_mode` 已不再返回 `replay_unsupported`（现返回 `case_unavailable`，占位 case 未产） |
| alert / stock_trace / sector_trace | 1 档-B | **sector_trace D1 完成**（#233/T08）：`AttributionArtifact` 契约/provenance + 影子；**alert D1 完成**（#241：影子/冻结快照/离线回放/硬截止）+ **D2 评分器已合入**（#242）；**stock_trace D1 完成**（#256/T15：`AttributionArtifact` + 影子归因 + 冻结回放 + manifest）；`ATTRIBUTION_MODE` 默认 off；生产存量 12-01 报告仍无 `judgment_ids`，待下一轮复核 | 三者均进入 D2：3 个冻结案例 + GT 签核 + `flag_gate` + 生产 shadow ≥3 日；sector_trace 需补 `judgment_ids` 生产复核；alert 需把 D2 评分器接到签核案例 |
| insight（自选股洞察） | 4 档 | fast lane 已有；deep lane 未接线 | deep lane + 两阶段写 + parent/relation |
| iterate | 0 档 | `iterate_enabled=false`；**manifest 已登记**（T09，零行为变化） | 无需研究内核；行为开关仍由 `iterate_enabled` 控制 |
| general/chat、sector_wind_prediction、global_importance | 0 档 | legacy；未登记 manifest（general 在 `AGENT_REGISTRY`，后两者为 domain 服务） | 0 档不要求研究内核；如需接入先补 manifest |

### 1.1 生产实况（2026-12-02 01:40 CST，SSH `aistock@121.37.46.229`）

> 代码 HEAD `148ea64c`，2026-12-02 01:24 拉取，pm2 `aistock-agent` 01:25 重启。12-01 及以前的报告由旧代码生成，不能代表当前 HEAD 的落库行为。

| 项目 | 生产实况 | 证据 |
|---|---|---|
| 进程/调度 | `aistock-agent` online；`scheduler_started` 注册 27 个 job（含 `prediction_validate`） | `pm2 status`；`/home/aistock/logs/aistock-agent-out.log` |
| 关键 flag | `review_research_shadow=true`、`review_shadow_full_report=true`、`morning_judgment_shadow=true`、`morning_t1_shadow=true`、`langfuse_enabled=true`、`quick_snapshot_enabled=true`；`briefing_contract_mode=off`、`interactive_analysis_mode=off`、`iterate_enabled=false`、`method_learning_enabled=false`、`projection_layer_enabled=false`、`prediction_foresight_enabled=false`、`event_v4_enhancement=false` | `APP_ENV=production .venv/bin/python` 读取 Settings |
| review 影子 | 2026-11-30 5 个 run、2026-12-01 2 个 run；12-01 15:32 一个 candidate `invalid`（`SEARCH_02_02` 中基协新规被误判 peripheral；已加境内标记 + 回归测试，待下一轮影子复验）；无 `data/flag_gates` | `docs/agent-outputs/runs/**`；日志 `review_shadow_full_report_failed` |
| morning 影子 | 12-01 合同影子 1 次（`morning_contract_v1`，父 `review:2026-11-30` + `prediction:2026-11-30:market`）；T1 影子 0 次（日志无 `morning_t1_shadow`；12-02 01:25 重启后待下一轮） | `docs/agent-outputs/runs/2026-12-01/morning/...`；日志无 `morning_t1_shadow` |
| 其他 worker 影子 | midday/evening/broadcast/wind_leader 生产未开：`BRIEFING_CONTRACT_MODE=off` / `INTERACTIVE_ANALYSIS_MODE=off` | Settings |
| 冻结案例/GT | `data/cases/review` 2 个案例；`data/ground_truths` 2 份 review GT；GT 文件只有 `attribution/case_id/confidence/gt_id/gt_version`，无签核字段；D2 需 ≥3 案例 | `ls` + JSON keys |
| 评测台 | 服务器 `docs/统一报告对比评测台.html` 540,252 bytes（2026-12-01 21:16）；服务器 8899 静态服务，成员统一 `ssh -L 8899:127.0.0.1:8899 aistock@121.37.46.229` 后访问 `http://127.0.0.1:8899/统一报告对比评测台.html` | `ls -lh`；规范 §8.5 |
| Langfuse | 生产开启，health OK，ClickHouse `traces=23`，API 可见 2026-12-01 `review` trace | curl + docker exec |
| 预测到期验证 | `prediction_records`: verified 837 / pending 390 / skipped 12 | PostgreSQL |
| 市场洞见生成 | 12-04 生产核查：`market_insight_daily` 24 行（11-03~12-04），每日 18:2x 生成；但 **12-01~12-04 每天 `degraded=["purge"]`** —— `margin_purge_daily` 最新只到 12-03，当日出清未在研判前落库（时序/失败待查） | PostgreSQL |
| 生产落库 ID | morning 12-01 无 `judgment_id`；midday 有 `midday:2026-12-01` 但父为 `briefing_morning:2026-12-01`；review 有 `review:2026-12-01`，父含 `briefing_morning` + `midday`；brief_evening/wind_leader/sector_trace 存量无规范 ID；prediction market 62 条/sector 896 条，最新 12-01 有 lineage，但无 `parent_status` | PostgreSQL `agent_analysis_reports` / `prediction_records` |

## 2. 方法卡与离线闭环

- **方法卡接线**：`review` 已接 prompt 注入（`method_card_injection_enabled=false`）与硬约束驱动（`method_card_drive_enabled=false`）；其他 worker 无静态路由，`select_method` 只映射 `review → market_trace`。
- **卡文件**：`src/aistock_agent/prompts/methods/market_trace.yaml`、`general_verification.yaml`；后者暂无 agent 路由。
- **method_learning**：错误轴聚合 → draft 候选 → 离线 A/B → `ab_passed`（仅可提交人工复核）；不自动写生产卡。
- **开关**：`ITERATE_ENABLED`、`METHOD_LEARNING_ENABLED`、`METHOD_CARD_INJECTION_ENABLED`、`METHOD_CARD_DRIVE_ENABLED` 默认全 false；`method_learning` 周 job 需前两者同时开启。
- **fail-closed**：`METHOD_LEARNING_AB_CASE_IDS` 为空时不跑 A/B、不产出 `ab_passed`。
- **当前验证**：2026-12-02 复核，方法卡/方法学习/iterate 相关 24 个测试文件 **341 passed**（含 `tests/integration/test_iterate_agent.py`、`test_iterate_loop.py`）；血缘相关 13 个测试文件 **84 passed**。
- **生产运行**：生产 Settings `iterate_enabled=false`、`method_learning_enabled=false`；无 `data/method_candidates/`；`iterate` 报告来自晚间链，不是 iterate scheduler 产物。

## 3. 接了链但未跑通 / 未验证

| 项目 | 状态 | 缺什么 |
|---|---|---|
| review 影子 D2 | 已接，生产已开 | 已观察 2 个交易日（11-30、12-01，7 run，1 invalid）；缺 1 个案例、GT 签核、`flag_gate` |
| morning T1 影子 D2 | 已接，生产已开 | 12-01 合同影子 1 次；T1 影子 0 次（12-02 01:25 重启后待下一轮） |
| 回放就绪（D2 前置，规范 §5.9） | **D1 已接**：review ✅ / wind_leader ✅ / trend_score ✅ / morning ✅ / midday ✅ / broadcast_evening ✅ / midday_broadcast ✅ / event ✅ / alert ✅ / hot_burst ✅ / sector ✅ / sector_trace ✅ / stock ✅ / stock_trace ✅（`flag_gate --case-ids ""` 均返回 `no_cases`） | D2 仍需案例/GT 与切片 producer：morning `global_markets`、midday `morning_report` / `intraday_sectors`、broadcast `brief_evening`、trend_score `trend_ranking`（切片契约提案待平台 owner 批准，§5.9.3）；review/wind_leader/stock 等只需补案例/服务器产片 |
| 方法卡注入/驱动 | 已接，生产 false | 打开 flag + 影子验证 |
| method_learning | 已接，生产 false，无 `data/method_candidates` | 固定 `METHOD_LEARNING_AB_CASE_IDS` + 生产证据 |
| iterate 日常 | 生产 false，job 未注册 | `ITERATE_ENABLED=true` + 产物 |
| 判断血缘 L1/L2 | morning / midday / evening / review / wind_leader / sector_trace / prediction（大盘/板块）代码已写规范 ID；prediction 写 prediction 记录（非 analysis-report）；生产存量：morning/brief_evening/wind_leader/sector_trace 无规范 ID；midday/review 有 judgment_id 但父为 `briefing_morning:`；prediction 最新有 lineage 无 `parent_status` | 端到端回放核对；生产 shadow 仅 review 2 日、morning 合同 1 日（见 §1.1） |
| `ShadowComparisonEnvelope` | 契约已接：morning（含 T1）、midday、evening、review、broadcast 均已用统一信封；生产实际只开 review/morning，midday/evening/broadcast/wind_leader 因开关 off 未开 | 其余 worker 影子未接 |
| Langfuse | 生产已开启 | health OK；ClickHouse `traces=23`；API 可见 2026-12-01 `review` trace |
| `flag_gate` | CLI 已接；支持 capability 枚举与 ranking/briefing/dual-layer 评分（P2）；P2.1 增加退化证据保护（两臂全 0 → fail-closed）与 replay readiness（未接线 agent 直接 `replay_unsupported`）；通用透传 worker `structured`（wind_leader 已回传 `RankingArtifact.items`） | 未进调度；morning/midday/broadcast_evening 回放已接线（§5.9，D1）；生产无 `data/flag_gates`；三家都需 iterate 格式案例 |
| relation selector | 已实现（`research/relation_selector.py`，P3）：按 §5.7 规则 10 确定性推导 relation | morning/midday/evening/review/wind_leader/prediction（大盘/板块）已调用；生产 review/morning 影子已开，midday/evening/broadcast/wind 影子 off |
| lineage resolver | 已实现（`research/lineage.py`，P1.1）：只引用已落库上游，且必须校验报告内 `judgment_id` 与规范 ID 一致（规则 16），缺失/不匹配/异常一律 `parent_missing`；morning/review/midday/evening/wind_leader/sector_trace 已接入；prediction 读 prediction_records 的 `lineage.judgment_id`，板块 prediction 读 sector_trace 落库 `judgment_ids`；`BriefingEnvelope` 补 `artifact_id/judgment_id/parent_status` | prediction 不写 analysis-report（morning 已改读 records）；其余 1 档 worker 仍无 judgment writer；生产存量见 §1.1 |
| insight deep lane | 未接线 | 只有 fast lane |
| N06 消费侧（即时通知/组件库/恐贪，T20） | 2026-12-03 审计：**影子数据不进正式页面成立（构造性）**——agent-py 影子只写本地归档 JSON（`write_run_archive`），不落库、不出接口；app-api 全仓无 shadow 消费；前端 `shadow` 命中均为 CSS `box-shadow`；恐贪指数由 app-api `modules/fear-greed` 自算，与新链工件无耦合 | 消费侧未来接新链工件（active 档）时需按 §5 契约读取并复核展示边界；即时通知/组件库暂无新链数据源可接 |
| alert / sector / hot_burst / stock_trace 契约/provenance | **D1 均已接**（alert #241、sector #233、hot_burst #231、stock_trace #256）；sector 的 provenance 尚未落生产；alert/stock_trace 的 D2 评分/门控仍需签核案例 | D2：3 案例 + GT 签核 + `flag_gate` + 生产 shadow |
| midday / broadcast 研究内核 | 未接线 | 2 档 Packet |
| event 研究内核 | 未接线 | 2 档候选评估 |
| general_verification 卡 | 文件存在 | 无 agent 静态路由 |
