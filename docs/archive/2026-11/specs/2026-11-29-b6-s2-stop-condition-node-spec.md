# B6 阶段 2 Spec：stop_conditions 检查节点（补缺）

> 日期：2026-11-29
> 状态：**已定稿，待另开会话执行**
> 依据：`2026-11-29-b6-method-card-drive-spec.md` 阶段 2
> 前置：阶段 1 已执行（schema + 2 张示范卡就绪）

---

## 0. 目标

给方法卡的 `stop_conditions`（现在「证据不足降级」是句空话、无代码检查）补一个**确定性检查节点**（禁 LLM），并实现阶段 1 声明的第一批 4 个 check 类型检查函数。

## 1. 现状（已探查）

- 方法卡 `stop_conditions` 字段是自然语言（「证据不足以确认时降级为 hypothesis/insufficient」），无对应检查节点。
- `validate_trace_against_snapshot` 已有一堆写死的确定性规则（候选数 4~5、category 超集、证据 id 不臆造、节点 evidence_ids 非空），但**不含「证据不足必须降级」这条**。
- check 类型（阶段 1 声明的 4 个）尚无检查函数实现。

## 2. 方案

### 2.1 实现 check 类型检查函数（新增 `research/methods/checks.py`）

每个 check 类型一个确定性函数，签名 `check_<type>(trace, snapshot, field, expect) -> CheckResult`，CheckResult 含 `passed: bool` + `detail: str`：

| 函数 | 确定性逻辑 |
|---|---|
| `check_evidence_traceable` | 每条候选至少 1 条 supporting 证据，且 id 在快照/检索表内 |
| `check_time_order` | primary_chain 里触发节点的时间早于现象时间 |
| `check_evidence_weight` | 反证（counter）条数不强于支持（supporting）条数 |
| `check_evidence_sufficiency` | 若 attribution_status=confirmed 但证据条数 < 阈值，则必须降级（非 confirmed） |

### 2.2 新增 stop_check 节点（`research/stop_check.py`，禁 LLM）

读方法卡 `stop_conditions` 的 CheckDecl → 调对应 check 函数 → 检查「证据不足是否真降级了」。**纯规则校验，不调 LLM**，失败时给出确定性报错/降级提示。

### 2.3 接线到 review 增强链

在 `_enhance_trace_v4_inner` 里，judgment_writer 之后、risk_override 之前（或 validate 之后）插入 `stop_check`，flag（如 `method_card_drive_enabled`）控制，默认关、零回归。

## 3. 关键决策（已定）

1. stop_check **禁 LLM**（对齐 `condition_met_judge` 的确定性纪律）。
2. check 函数是「人写的算子库」，本阶段只实现第一批 4 个，不自动生成新类型。

## 4. 验收标准

1. 4 个 check 函数确定性可测（单测覆盖通过/失败/边界）。
2. `stop_check` 能对「证据不足却 confirmed」的情况报错/降级提示。
3. flag 关闭时 review 增强链与阶段 1 后完全一致，零回归。
4. 全量测试零回归。

## 5. 风险与回滚

- check 函数误判风险：阈值进 config（如 `evidence_sufficiency_min_sources`），可调。
- 回滚：flag 关掉即回。

## 6. 不动的部分

- `debate_gate` / `validate` 现有逻辑（阶段 3 才让它们读方法卡）。
- 方法卡 YAML 格式（阶段 1 已定）。
