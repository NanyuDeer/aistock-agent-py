# A3 执行 Spec：预见 agent 跨期溯源（读过去 N 天溯源 → 趋势 vs 暂时）

> 日期：2026-11-28
> 状态：**已定稿，待另开会话执行**
> 依据：北极星 north-star §2.5/§3.7（长远眼光 + 预见 agent 自由发挥）+ gap-inventory A3
> 前置：A2/A1 已执行；目录迁移已完成（prediction 在 `domain/prediction/`，数据访问在 `tools/data/data_client.py`）

---

## 0. 最终目标（北极星原话）

> §2.5「当天溯源后，读过去 N 天的溯源结果（历史 attribution 序列），判断今天的驱动是新的、持续的、还是消退的；判断当前现象是趋势性（拐点/持续）还是暂时性（会回归）；给出未来会回归 xx / 会持续 / 需要再观望的判断。」

最终目标：预见 agent 在 ReAct 循环里能「读过去 N 天大盘溯源摘要」，对比今天的主因与历史主因，产出「趋势 vs 暂时 + 回归/观望」的判断，落到 PredictionResult 的 `evolution_narrative` 与 `phase`（不新增字段）。

## 1. 现状（已探查确认）

- 预见 agent（`domain/prediction/prediction_service.py::_run_foresight_agent`）用 advisor 工具组能搜新闻/政策，但**无「读历史大盘溯源」通道**。
- 数据基础现成：
  - `tools/data/data_client.py::list_analysis_reports("review", date)` 能读某天 review 报告；
  - review 报告含 `market_trace.trace`（历史溯源原始 dict），`attribution_feedback.py` 已有 `_driver_type_for_date(date)` 雏形（读某天 driver）+ `window_dates(end, window)`（窗口日期）；
- 缺口：没有一个「给预见 agent 用的、返回过去 N 天溯源结构化摘要」的公开工具。

## 2. 改造方案（核心，参照主流 FinHEAR / META）

新增一个「读历史溯源摘要」工具，让预见 agent 在 ReAct 循环里**按需调用**（不是预塞 prompt 文本）：

```
read_historical_market_traces(window=N)
  → 返回过去 N 天，每天一条结构化摘要：
     {date, driver_type, driver_summary, direction(bullish/bearish/neutral), magnitude}
  → 预见 agent 对比「今天主因 vs 历史主因」→ 判断新/持续/消退 → 趋势 vs 暂时
```

**为什么用「工具」而非 FinHEAR 的「独立 Historical Trend Agent」或 META 的「向量相似检索」**：
- 北极星 §3.7 要「让大模型自由发挥，多轮 ReAct 自由选工具」——工具让 agent 自己决定何时读历史，最贴合；
- FinHEAR 的独立 Agent 是「多 agent 分工」，对应 aistock 的协作分档位（P3），非 A3 范畴；
- META 的向量相似检索解决「相似情境」，但北极星 §2.5 要的是「过去 N 天顺序对比」，不需相似度检索，顺序读即可。

## 3. 关键决策（已定）

1. **接入方式**：新增工具 `read_historical_market_traces`，返回过去 N 天结构化溯源摘要（复用 `list_analysis_reports` + `market_trace.trace`，driver 提取复用 `attribution_feedback` 的口径）。挂到 advisor 工具组（预见 agent 用）。
2. **窗口 N**：默认 5，进 config（如 `regime_perspective_window=5`）。
3. **趋势 vs 暂时**：**LLM 判断**（资深分析师核心判断），只把窗口 N 参数化；结论落到 `evolution_narrative` + `phase`（building/peaking/decaying/returning 已有语义），不新增固定字段。

## 4. 验收标准

1. 预见 agent 工具组（advisor）含 `read_historical_market_traces`，flag（如 `prediction_foresight_enabled` 已有，或新增）开启时按需调用。
2. 工具返回过去 N 天结构化摘要（每天 driver_type / driver_summary / direction / magnitude），数据来自归档 review 报告，不臆造。
3. 预见 agent 输出含「趋势 vs 暂时 + 回归/观望」判断，落在 evolution_narrative / phase。
4. 零回归：flag 关闭时预见 agent 行为与改造前一致，测试全绿。

## 5. 风险与回滚

- 历史报告缺失（某天无 review）→ 工具返回空/降级，预见 agent 仍能凭当天溯源 + 搜索产出，不阻断。
- 摘要口径漂移（driver_type 提取不一致）→ 复用 `attribution_feedback` 已稳定的 `_driver_type_for_date` 口径，不另写一套。
- 回滚：flag 关掉即回改造前。

## 6. 不动的部分

- 预见 agent 的 ReAct 骨架（`_run_foresight_agent`）+ advisor 工具组其余工具。
- review 溯源本身、attribution_feedback 弱反馈逻辑。
- PredictionResult 的 schema（趋势判断落现有字段，不新增）。
