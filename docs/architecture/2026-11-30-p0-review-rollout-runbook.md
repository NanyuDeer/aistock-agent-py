# P0-RK-07 灰度验收 Runbook：review 研究闭环

> packet：P0-RK-07
> 适用分支：`feat/p0-review-research-loop`
> 代码提交：P0-RK-01 .. P0-RK-06；P0.1 硬化：`29021f07`（gate/shadow 安全）、`a61ee52d`（projection narrative-only）
> 执行目录：`D:\aistock\aistock-agent-py`（下文命令均在该目录执行）
> 性质：文档 only。所有 `<...>` 均为待填证据占位符，禁止用估算值或“应该没问题”代替真实输出。

## 1. 前置条件

1. **运行环境就绪**：`aistock-agent-py` 已部署，Node internal API、Redis、LLM key 均可用；以一次真实 `review` run 成功、`review_tokens` 正常落日志为准。
2. **冻结案例 ≥ 3 个**：位于 `data/cases/review/<case_id>.json`，且 `ground_truth_ref`（gt_id，如 `gt_<case_id>`）对应的 `data/ground_truths/<gt_id>.json` 可读；产片命令见 §4。
3. **基线 flag 全 false**：部署环境中的以下变量必须为 `false`（或未设置，等价默认 false），不得凭仓库默认值假设线上配置：
   `REVIEW_ON_DEMAND_SEARCH`、`REVIEW_SUFFICIENCY_GATE_ENABLED`、`REVIEW_V4_ENHANCEMENT`、`REVIEW_LOCAL_REVISION`、`REVIEW_COLLABORATION_ENABLED`、`REVIEW_FACT_LEDGER_ENABLED`、`REVIEW_RESEARCH_SHADOW`、`PROJECTION_LAYER_ENABLED`、`METHOD_CARD_DRIVE_ENABLED`（最后一项默认 false；若线上为 true，S0 也会进入确定性 stop_check，虽不改 trace，但观察口径需先对齐）。
4. **下游可观测**：`review_done` / `prediction_done` 当日有成功记录；16:00 `prediction_validate` 正常，具备回滚后对照基线。
5. **先门控后开 flag**：任何阶段开启前，对应 flag 的 `flag_gate` 必须已跑完且退出码为 `0`（见 §4）。

## 2. 生产 flag 矩阵（默认 vs 阶段）

| 环境变量 | Settings 字段 | 默认 | 首次开启 | 作用与备注 |
|---|---|---:|---|---|
| `REVIEW_RESEARCH_SHADOW` | `review_research_shadow` | false | **S0** | 影子研究：只跑研究循环、落账本/日志，输出仍走基础单次链 |
| `REVIEW_FACT_LEDGER_ENABLED` | `review_fact_ledger_enabled` | false | S0（可选，仅审计） | 长期事实账本；不改变 review 输出，仅追加审计数据 |
| `REVIEW_ON_DEMAND_SEARCH` | `review_on_demand_search` | false | **S1** | A2 完整链路：研究小结 + 证据账本参与汇总裁决 |
| `REVIEW_SUFFICIENCY_GATE_ENABLED` | `review_sufficiency_gate_enabled` | false | **S2** | 充分性门 + 定向补证；依赖 A2=true |
| `REVIEW_V4_ENHANCEMENT` | `review_v4_enhancement` | false | **S3** | 反证（debate gate）+ 单写者裁决 |
| `REVIEW_LOCAL_REVISION` | `review_local_revision` | false | **S4** | 反证触发的局部回改与回滚留痕 |
| `REVIEW_COLLABORATION_ENABLED` | `review_collaboration_enabled` | false | S6（P0 不启用） | 协作升档，最后评估；P0 内不得开启 |
| `PROJECTION_LAYER_ENABLED` | `projection_layer_enabled` | false | 不单列阶段 | P0.1 起 projection-only 为 narrative-only（不裁决）；如开跟随 S3 并做等价验证 |
| `METHOD_CARD_DRIVE_ENABLED` | `method_card_drive_enabled` | false | 不单列阶段 | 方法卡硬约束；非本 P0 范围，但为 false 才能保证 S0 不进入 stop_check 路径 |

## 3. 阶段序列 S0-S6

**纪律**：S1-S4 采用累积开启（上一阶段保持 true）；每次只新增一个 flag，至少观察 **3 个交易日**且 `flag_gate` 退出码为 `0` 才进入下一阶段。S5 为全链路复核，S6 仅评估、P0 不启用。**例外**：S1 开启 A2 时 `REVIEW_RESEARCH_SHADOW` 退役为 false（A2 优先，影子分支会被跳过），其余阶段保持上一阶段 true。

### S0 · 影子观察（只读研究，不改输出）

- **目的**：证明研究循环可在生产跑通、账本与日志可用，同时 `review` 用户可见输出与基线一致。
- **环境变更**：`REVIEW_RESEARCH_SHADOW=true`；`REVIEW_ON_DEMAND_SEARCH=false`；`REVIEW_SUFFICIENCY_GATE_ENABLED=false`；`REVIEW_V4_ENHANCEMENT=false`；`REVIEW_LOCAL_REVISION=false`；`REVIEW_COLLABORATION_ENABLED=false`；可选仅审计 `REVIEW_FACT_LEDGER_ENABLED=true`。
- **观察**：`review_research_shadow` 的 `searches` / `citable_sources`；`review_shadow_tokens`（影子研究使用独立 meter，不占用 base `review_generate` 预算）；`review_tokens` 与单 run 延迟；确认不出现 `review_on_demand_search_applied`（A2 必须仍为 false）；抽检 `review_done` 输出/归档与基线一致（证据：`<baseline_diff_or_hash>`）。
- **回滚**：`REVIEW_RESEARCH_SHADOW=false`。

### S1 · A2 完整研究链路

- **目的**：让研究小结与证据账本真正参与汇总裁决，验证引用合法、归因不退化。
- **环境变更**：`REVIEW_RESEARCH_SHADOW=false`；`REVIEW_ON_DEMAND_SEARCH=true`；`REVIEW_SUFFICIENCY_GATE_ENABLED=false`；`REVIEW_V4_ENHANCEMENT=false`；`REVIEW_LOCAL_REVISION=false`。
- **观察**：`review_on_demand_search_applied`（`searches` / `citable_sources` / `attribution_status`）、`review_on_demand_search_no_search`、`review_on_demand_research_failed`；`review_tokens` 的 `research` / `synthesis` 阶段；引用来源数与人工抽检结论。
- **回滚**：`REVIEW_ON_DEMAND_SEARCH=false`（`REVIEW_RESEARCH_SHADOW` 保持 false，回到基础链）。

### S2 · 充分性门 + 定向补证

- **目的**：分析中发现缺口时，按缺口定向检索并重新裁决；验证补证轮次受控（≤ 2 轮）。
- **环境变更**（在 S1 基础上）：`REVIEW_ON_DEMAND_SEARCH=true`；`REVIEW_SUFFICIENCY_GATE_ENABLED=true`。
- **观察**：`review_sufficiency_gaps`（`passed` / `high_materiality`）、`review_gap_search_round`（`round` / `passed` / `high_materiality`）、`review_gap_search_done`（`rounds` / `passed`）、`review_gap_search_failed`、`review_sufficiency_gate_skipped`（insufficient / 无 live 候选时跳过）、`review_sufficiency_unsupported_checks`（当前 review 适配器未真正评估 magnitude/invalidator，已过滤并计数）；补证后 trace 是否真正改变（引用数、归因状态、`unresolved_questions`）；补证 token 与延迟增量。
- **回滚**：`REVIEW_SUFFICIENCY_GATE_ENABLED=false`。

### S3 · V4 增强（反证 + 单写者）

- **目的**：开启主动反证与单写者裁决，验证反证可追溯、确定性校验不被绕过。
- **环境变更**（在 S2 基础上）：`REVIEW_V4_ENHANCEMENT=true`。
- **观察**：`debate_gate_counter_evidence`（`counter_ids` / `main_hypothesis` / `note`）、`review_v4_enhancement_validation_failed`、`review_v4_enhancement_failed`、`judgment_writer_adjudication_rejected`（含 status/primary/alternative/candidate_statuses）、`review_tokens` 的 `enhance` 阶段；反证后置信度/候选状态是否合理。
- **回滚**：`REVIEW_V4_ENHANCEMENT=false`。

### S4 · 局部回改

- **目的**：反证命中后只改受影响候选，验证改口留痕、校验失败可回滚、预算生效。
- **环境变更**（在 S3 基础上）：`REVIEW_LOCAL_REVISION=true`；`REVIEW_LOCAL_REVISION_MAX_PER_RUN=4`。
- **观察**：`review_local_revision_done`（`applied` / `rolled_back` / `skipped`）、`review_local_revision_applied`、`review_local_revision_rolled_back`、`review_local_revision_rejected`、`review_local_revision_failed`；振荡（`oscillation`）与单 run 回改次数是否触达预算。
- **回滚**：`REVIEW_LOCAL_REVISION=false`。

### S5 · 组合全链路复核

- **目的**：显式确认 A2 + 充分性门 + V4 增强 + 局部回改同时开启时，全链 token、延迟、质量与稳定性可控。
- **环境变更**：`REVIEW_RESEARCH_SHADOW=false`；`REVIEW_ON_DEMAND_SEARCH=true`；`REVIEW_SUFFICIENCY_GATE_ENABLED=true`；`REVIEW_V4_ENHANCEMENT=true`；`REVIEW_LOCAL_REVISION=true`；`REVIEW_COLLABORATION_ENABLED=false`。
- **观察**：S1-S4 全部事件与指标；重点看跨阶段放大效应（`searches`、补证轮次、回改次数、`review_tokens.total_tokens` P50/P95、端到端延迟）。
- **回滚**：先关最后新增/最可疑的 flag；无法定位时四项全关，再按已验证阶段逐项恢复（见 §6 表）。

### S6 · 协作升档（仅评估，P0 不启用）

- **目的**：评估协作层成本与收益；P0 不纳入上线范围，需单独审批并先完成 E17 探查。
- **环境变更（仅获批后）**：`REVIEW_COLLABORATION_ENABLED=true`。
- **观察**：`review_collaboration_escalated`（档位/冲突分）、`review_collaboration_failed`、token 与延迟增量、档位 2/3 触发频次。
- **回滚**：`REVIEW_COLLABORATION_ENABLED=false`。

## 4. 命令

```text
# 1) 产片（review 历史回补；日期按目标交易日替换）
.venv/Scripts/python.exe scripts/build_iterate_cases.py --agent review --date YYYY-MM-DD

# 2) 列出现有 review case（短命令）
.venv/Scripts/python.exe -c "from aistock_agent.iterate.case_builder import list_cases, get_data_dir; print(get_data_dir()); print('\n'.join(list_cases('review')))"

# 3) 逐 flag 两臂门控（同一批冻结案例；四个 flag 都要各跑一次）
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_on_demand_search --case-ids <case_id_1>,<case_id_2>,<case_id_3>

# ⚠️ sufficiency gate 依赖 A2：必须先让父进程 REVIEW_ON_DEMAND_SEARCH=true，否则两臂完全相同 → false pass
$env:REVIEW_ON_DEMAND_SEARCH="true"
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_sufficiency_gate_enabled --case-ids <case_id_1>,<case_id_2>,<case_id_3>

# V4 增强可在 A2=true 下验证完整链
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_v4_enhancement --case-ids <case_id_1>,<case_id_2>,<case_id_3>

# ⚠️ A1 回改依赖反证：必须让父进程 REVIEW_V4_ENHANCEMENT=true，否则可能因无 counter evidence 而“无效果 pass”
$env:REVIEW_V4_ENHANCEMENT="true"
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_local_revision --case-ids <case_id_1>,<case_id_2>,<case_id_3>
```

**退出码语义（fail-closed）**：

| 退出码 | 含义 | 处置 |
|---:|---|---|
| 0 | 可开：开启后逐案例与均值不劣于基线 | 允许进入对应阶段观察 |
| 1 | 退化：存在退化案例 | 不开启；先归因，禁止带病灰度 |
| 2 | 未跑成：无案例、案例/标准答案读不到、回放超时/失败、flag 名非法等 | 不等于“没退化”；必须修复后重跑 |

门控证据自动写入 `data/flag_gates/<flag>_<timestamp>.json`。`--eps` 默认 `0.0`；如因 LLM 抖动放宽，必须在本 runbook 记录 `<eps>` 与理由，不得静默放宽。

## 5. 观察指标

### 5.1 行为

- `attribution_status` 分布：`confirmed` / `hypothesis` / `insufficient` / `not_applicable` 的占比变化（对照基线 `<baseline_distribution>`）。
- `unresolved_questions`：单 run 数量与典型问题类型；研究闭环应使问题可被回答或明确标注原因。
- 证据引用数：`citable_sources`、`counter_evidence_ids` 数、trace 中实际被引用的来源数。
- 补证质量：`review_gap_search_round` 的 `round` / `passed` / `high_materiality`，以及 `review_gap_search_done` 的 `rounds` / `passed`。

### 5.2 成本

- `review_tokens` 的 `total_tokens` 与 `phases`（重点 `research` / `synthesis` / `enhance`），按 run 统计 P50/P95。
- 单 run 检索次数（`searches`）与定向补证轮数。
- 端到端延迟 P50/P95（对照基线 `<baseline_latency>`）。

### 5.3 稳定性

- `review_v4_enhancement_failed`
- `review_v4_enhancement_validation_failed`
- `review_local_revision_failed`
- `review_local_revision_rolled_back`（回滚是保护机制，但持续升高需排查）
- `review_gap_search_failed`
- `review_on_demand_research_failed`
- `review_collaboration_failed`
- `review_fact_ledger_persist_failed`

### 5.4 下游

- `review_done` 发布与状态：`review_done_published`、`review_full_done` / `review_quick_done` 的 `review_status`（`ok` / `degraded`）。
- `prediction_done` 的 `status` 分布。
- 16:00 验证：`scheduler_prediction_validate_done` / `scheduler_prediction_validate_failed`，确认到期验证仍正常。

### 5.5 关键日志事件

`review_research_shadow`、`review_on_demand_search_applied`、`review_sufficiency_gaps`、`review_gap_search_round`、`review_gap_search_done`、`review_gap_search_failed`、`debate_gate_counter_evidence`、`review_local_revision_applied`、`review_local_revision_rolled_back`、`review_v4_enhancement_validation_failed`。
辅助事件：`review_v4_enhancement_failed`、`review_local_revision_failed`、`review_on_demand_search_no_search`、`review_on_demand_research_failed`、`review_collaboration_escalated`、`review_collaboration_failed`、`review_fact_ledger_persisted`、`review_fact_ledger_persist_failed`。

## 6. 回滚

**原则**：flag 翻转即回滚；不删除审计数据。回滚后必须确认 `review_done` 与 `prediction_done` 仍正常，次日 review 产出仍可读回。

| 阶段 | 回滚环境变量 | 备注 |
|---|---|---|
| S0 | `REVIEW_RESEARCH_SHADOW=false` | 可选保留 `REVIEW_FACT_LEDGER_ENABLED=true` 仅供审计 |
| S1 | `REVIEW_ON_DEMAND_SEARCH=false` | 回到基础单次链 |
| S2 | `REVIEW_SUFFICIENCY_GATE_ENABLED=false` | A2 可保持开启 |
| S3 | `REVIEW_V4_ENHANCEMENT=false` | 关闭反证与单写者增强 |
| S4 | `REVIEW_LOCAL_REVISION=false` | 关闭局部回改 |
| S5 | 先关故障 flag；无法定位则四项全关 | 定位后按已验证阶段逐项恢复 |
| S6 | `REVIEW_COLLABORATION_ENABLED=false` | P0 不应出现 |

**回滚后检查**：

1. 环境变量已生效（按部署方式热加载或重启，记录方式 `<reload_method>`）。
2. `review_done_published` 出现，`review_status` 无异常升高；`prediction_done` 的 `status` 正常。
3. 16:00 `scheduler_prediction_validate_done` 正常，`scheduler_prediction_validate_failed` 未新增。
4. **保留** `data/flag_gates/*.json`、`docs/agent-outputs/facts/YYYY-MM-DD.jsonl`、review 归档与相关日志，供复盘。
5. 影子账本仅用于审计，**不得**在 S0 期间把 `REVIEW_V4_ENHANCEMENT` / `REVIEW_LOCAL_REVISION` 打开，避免 shadow ledger 进入反证或回改。

## 7. 验收 / P0 退出标准

1. 至少 **3 个**冻结案例，四个 flag 的 `flag_gate` 全部退出码 `0`，证据路径齐全。
2. 影子模式（S0）至少观察 **3 个交易日**，用户可见输出与基线一致（证据：`<baseline_diff_or_hash>`）。
3. `review_v4_enhancement_failed` / `review_v4_enhancement_validation_failed` 等失败计数相对基线 `<baseline_count>` 的增幅不超过约定阈值 `<agreed_threshold>`。
4. `review_tokens` 与端到端延迟的 P50/P95 已记录（`<token_p50>`、`<token_p95>`、`<latency_p50>`、`<latency_p95>`）。
5. 真实 run 至少展示一次「发现缺口 → 定向搜索 → 重新裁决」的链路证据；若观察期内确实未出现高重要性缺口，需给出可复核的原因与日志（如 `review_sufficiency_gaps.passed=true`、`high_materiality=0`）。
6. 完成一次回滚演练，`review_done` / `prediction_done` 均正常。

## 8. 范围边界（明确不做）

- **不开启协作**：`REVIEW_COLLABORATION_ENABLED` 在 P0 保持 false；S6 只评估，需另行审批。
- **不接 morning / event**：P0 只覆盖 `review`；`prediction_foresight_enabled`、`event_v4_enhancement` 不在本 runbook。
- **不做投影消费**：projection card / 通知不在 P0；`PROJECTION_LAYER_ENABLED` 默认不开。
- **影子账本只审计**：`review_research_shadow` 产出的 ledger 不进入反证、局部回改或用户可见结论；S0 内相关增强 flag 必须保持 false。

## 9. 证据模板（YAML）

```yaml
runbook_path: docs/superpowers/specs/2026-11-30-p0-review-rollout-runbook.md
branch: feat/p0-review-research-loop
code_commits: [P0-RK-01, P0-RK-02, P0-RK-03, P0-RK-04, P0-RK-05, P0-RK-06]
cases:
  - case_id: <case_id>
    path: data/cases/review/<case_id>.json
    ground_truth_ref: <ground_truth_ref>
gates:
  - flag: review_on_demand_search
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<flag>_<timestamp>.json
  - flag: review_sufficiency_gate_enabled
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<flag>_<timestamp>.json
  - flag: review_v4_enhancement
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<flag>_<timestamp>.json
  - flag: review_local_revision
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<flag>_<timestamp>.json
observations:
  shadow_days: <n>
  baseline_diff_or_hash: <value>
  attribution_status_distribution: <value>
  unresolved_questions: <value>
  evidence_citation_count: <value>
  gap_rounds_passed: <value>
  searches: <value>
  token_p50_p95: [<p50>, <p95>]
  latency_p50_p95: [<p50>, <p95>]
  degraded_events:
    review_v4_enhancement_failed: <count>
    review_v4_enhancement_validation_failed: <count>
    review_local_revision_failed: <count>
    review_gap_search_failed: <count>
    review_collaboration_failed: <count>
  downstream:
    review_done: <status_distribution>
    prediction_done: <status_distribution>
    prediction_validate_1600: <ok|failed>
rollback_rehearsal:
  stage: <S0-S6>
  env_changed: <FLAG=false>
  review_done_ok: <true|false>
  prediction_done_ok: <true|false>
  evidence_path: <log_or_archive_path>
known_limitations: []
unresolved_questions: []
```
