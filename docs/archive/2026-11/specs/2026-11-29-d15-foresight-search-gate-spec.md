# D15 执行 Spec：预见 agent 搜索触发加量级门槛（重大事件才搜）

> 日期：2026-11-29
> 状态：**已执行（2026-11-29）**——`foresight_search_gate_enabled` 默认 false 零回归；详见
> `aistock-agent-py/changelog-pending.md`
> 依据：北极星 §1.4（token 管理，**原话**：减少 token 不牺牲深度）+ gap-inventory D15（口径 2）
> 前置：A3 预见 agent 已执行（`_run_foresight_agent` 就绪）

---

## 0. 依据说明

D15 对齐的是 §1.4「ReAct 的 token 管理」——这是**用户原话**（带 `>` 引用块）：「希望在减少 token 的情况下，也不牺牲任何深度」。口径 2「重大事件才搜」是 token 管理的落地：非重大事件不搜（省 token），重大事件才搜（保留深度）。

## 1. 现状（已探查）

- `_run_foresight_agent`（`domain/prediction/prediction_service.py` 699 行）**无条件**用 `advisor` 工具组（搜索/新闻/行情/板块/个股资金），LLM 在 ReAct 里自由按需搜索。
- `run_predict` 门禁 `attribution_status ∈ {confirmed, hypothesis}`，之后进 ReAct。
- snapshot 有 `phenomenon_discovery.primary.severity`（`low/medium/high`）可判定「事件量级」；config 已有 `market_event_up_threshold=1.5` / `market_event_down_threshold=-1.5`。

## 2. 方案：重大事件才走 ReAct 搜索，普通行情走单次推理

```
run_predict
 ├─ 判定「当日是否有重大事件」（量级门槛，见决策 1）
 ├─ 重大事件 → _run_foresight_agent（ReAct + 搜索，现状）
 └─ 非重大事件 → 单次推理（不注入搜索，省 token，产出不变）
```

## 3. 关键决策（已定，推荐值）

1. **量级判定标准**：`phenomenon_discovery.primary.severity == "high"`（现象严重度高，snapshot 已算好，比涨跌幅更语义化）；阈值进 config 可调。
2. **非重大事件行为**：降级为**单次推理**（`get_deep_think().ainvoke` 直接出 PredictionResult，不搜索）；不搞「轻量搜索」（省 token 是目的，半吊子搜索省不了多少）。
3. **feature flag**：`foresight_search_gate_enabled`（默认 false，关闭走现状无条件搜索，零回归）。
4. **不牺牲深度**：重大事件时搜索行为与现状完全一致，不降深度（对齐 §1.4）。

## 4. 验收标准

1. severity=high 时走 ReAct 搜索（行为与现状一致）。
2. severity∈{low,medium} 或 no_phenomenon 时走单次推理、不搜索。
3. flag 关闭零回归（无条件搜索，与现状一致）。
4. 全量测试零回归。

## 5. 风险与回滚

- 量级误判（该搜的没搜）：severity 由 snapshot 确定性给出，阈值进 config 可调（如改判 medium 也搜）。
- 单次推理产出退化：单次推理复用 `_build_prediction_input` 同输入，只省「搜索」，判断语义不变。
- 回滚：flag 关掉即回无条件搜索。

## 6. 不动的部分

- `_run_foresight_agent` 的 ReAct 骨架、advisor 工具组。
- `_build_prediction_input`、PredictionResult schema。
- 重大事件路径的搜索行为（不降深度）。
