# B6 阶段 3 Spec：方法卡硬约束字段驱动节点（打通）

> 日期：2026-11-29
> 状态：**已定稿，待另开会话执行**
> 依据：`2026-11-29-b6-method-card-drive-spec.md` 阶段 3
> 前置：阶段 1、2 已执行（schema + 示范卡 + check 函数 + stop_check 就绪）

---

## 0. 目标

实现「换卡 = 改 YAML，节点行为跟着变」：让方法卡的硬约束字段（结构化声明）**驱动**已有的 `debate_gate`（反证）/ `validate`（事实校验）和阶段 2 的 `stop_check`，消灭「YAML 说一套、代码做一套」的脱节。

## 1. 现状（已探查）

- `debate_gate` 是写死的：调 LLM 找反证，输出 `counter_evidence_ids` + confidence，**不读方法卡的 `falsification_conditions`**。
- `validate_trace_against_snapshot` 是写死的确定性规则，**不读方法卡的 `evidence_requirements`**。
- `stop_check`（阶段 2）读方法卡 `stop_conditions`，是唯一「读卡」的节点。

## 2. 方案

### 2.1 方法卡解释器（新增 `research/methods/card_interpreter.py`）

读方法卡硬约束字段的 CheckDecl → 按 `check` 类型分派到 `checks.py` 的检查函数，返回检查清单结果。**是「稳定引擎」，check 类型是「人写的算子库」**。

### 2.2 三个节点改为「读卡驱动」

| 节点 | 现在 | 打通后 |
|---|---|---|
| `debate_gate` | 写死调 LLM 找反证 | 读 `falsification_conditions` → 对声明的 check（如 time_order/evidence_weight）执行确定性检查，LLM 只补「语义反证」 |
| `validate_trace_against_snapshot` | 写死规则 | 读 `evidence_requirements` → 追加声明式检查（evidence_traceable 等），写死规则保留为「兜底」 |
| `stop_check` | 已读卡（阶段 2） | 保持不变 |

### 2.3 「换卡 = 改 YAML，节点行为跟着变」的验证路径

改示范卡 `falsification_conditions` 的 `expect`/`field`（如把阈值、字段换掉）→ 节点读新声明 → 检查行为跟着变。flag（`method_card_drive_enabled`）控制，默认关、零回归。

## 3. 关键决策（已定）

1. **写死规则保留为「兜底」**：方法卡声明是「增量检查」，节点原有写死规则不删（防止卡缺失/写错时放水）。
2. **只下沉「能写死」的纪律**：反证/证据/停止下沉；「找语义反证」仍是 LLM（临场判断不框死，锚定原话 §1.2）。
3. 迭代边界：改参数（YAML）自动生效；加新 check 类型写代码。

## 4. 验收标准

1. 改示范卡 `falsification_conditions` 的字段/期望 → `debate_gate` 检查行为跟着变（有测试证明）。
2. 改 `evidence_requirements` → `validate` 追加声明式检查跟着变。
3. 卡缺失/写错时，写死兜底规则仍生效（不因卡问题放水）。
4. flag 关闭零回归，全量测试绿。

## 5. 风险与回滚

- 双轨（写死 + 声明）重复检查风险：声明检查与写死规则有重叠，需去重/标注，避免同一项查两遍。
- 回滚：flag 关掉即回写死链路。

## 6. 不动的部分

- 方法卡 schema（阶段 1）、check 函数（阶段 2）。
- 北极星临场决策（搜索/回改）仍留 ReAct，不下沉。
