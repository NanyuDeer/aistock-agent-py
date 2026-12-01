# C11 执行 Spec：工具按能力维度组织（能力标签 + 按能力筛选）

> 日期：2026-11-29
> 状态：**阶段 1 + 阶段 2 + 阶段 3（权限硬门禁）均已落地；flag 默认关**
> 依据：六层原则 4「工具标准化」（业界主流，**非北极星原话**）+ gap-inventory C11/§7.2
> 前置：无硬依赖；目录迁移已完成（工具在 `tools/`，注册在 `tools/registry.py`）

---

## 0. 依据说明（原话 vs 推导）

**C11 的依据是六层原则 4「工具标准化」**——工具独立可演化、同一工具可被多 agent 调用、不跟编排绑死。这是**业界主流架构原则，不是用户原话**。北极星原话里没有直接说「工具按能力组织」。落地时只作工程优化，不牵扯原话判据。

## 1. 现状（已探查）

- `register(category, tool)` 按**业务场景**分组（morning/stock/event/sector/wind_leader/alert/general/advisor…）。
- 同一工具重复注册：`get_quote` → stock+event+alert；`tavily_finance_search` → morning+event+alert_news+advisor。
- `advisor` category 是「手动收集的通用工具组」，人肉拼、非按能力归类。
- 无真正权限检查；权限靠「每个 worker 只 `get_tools(自己category)`」隐式实现。

## 2. 方案：能力标签（受控词汇）+ 按能力筛选，权限保留

### 2.1 能力标签（受控词汇，简单能力类）

工具注册时附加 `capabilities: list[str]`，用简单受控词汇（决策 1 选 A）：

```
取行情（quote） / 搜新闻（news） / 算指标（indicator） / 查关系（relation）
```

（具体标签集执行阶段 1 时按现有工具实际能力归并，控制在 4~6 个，不追求结构化三要素。）

### 2.2 agent 静态声明能力（决策 2 选 A）

每个 worker 声明「我需要的能力标签」，`get_tools(capabilities=[...])` 按标签精确匹配筛选——**不是语义检索**（20~30 工具，语义检索 overkill，见主流结论）。

### 2.3 权限边界保留

`category`（或未来权限层）继续做「谁能碰哪些工具」的边界；能力标签只做「候选池」。二者职责分离（gap-inventory §7.2）。

## 3. 关键决策（已定）

1. 能力标签用**简单能力类**（取行情/搜新闻/算指标/查关系），不用 `{domain,action,entity}` 三要素。
2. agent **静态声明**能力，不用动态语义检索。
3. **分三阶段**：先加标签元数据 → 再改筛选 → 最后（可选）碰权限。

## 4. 分阶段实现（每阶段 TDD + 全量回归 + commit）

- **阶段 1 · 加能力标签**：`register()` 增加 `capabilities` 参数（默认空、向后兼容），给现有工具补标签；**不改 `get_tools` 行为**，零风险。测试：标签能读、旧调用不破。
- **阶段 2 · 按能力筛选**：`get_tools(capabilities=[...])` 按标签筛选；worker 声明能力，替代重复 `register`（同一工具注册一次、声明多个能力）。测试：按标签取到正确工具集、重复注册消除。
- **阶段 3 · 权限层**：引入真正的权限硬门禁（policy gate），能力标签做候选池。**设计已定，实施中（见 §9）**。

## 5. 验收标准

1. 每个工具有能力标签，旧 `register(category, tool)` 调用零破坏（阶段 1）。
2. `get_tools(capabilities=[...])` 能按标签精确筛到正确工具（阶段 2）。
3. 同一工具不再重复 `register` 多 category（阶段 2 收尾）。
4. flag/旧链路零回归，全量测试绿。

## 6. 风险与回滚

- 标签误分类：阶段 1 只加元数据、不改行为，标签错了不影响运行；执行时对照工具 docstring 归类。
- `get_tools` 改筛选（阶段 2）影响各 worker 工具集：逐个 worker 对照「旧 category 全集 vs 新能力筛选结果」一致才切。
- 回滚：阶段 1 纯加字段可 git 回退；阶段 2 保留旧 `get_tools(category)` 兼容入口。

## 7. 不动的部分

- 各工具实现、worker 调用逻辑（阶段 1 完全不改行为）。
- 权限检查（阶段 3 才做，本轮不碰）。
- 语义检索（明确不上，工具少 overkill）。

---

## 8. 执行记录（2026-11-29）

**落地口径（执行时确认）**：4~6 个粗标签无法同时满足「逐 worker 新旧工具集严格相等」
与「消除重复 register」（精确还原现有 14 个 category 需约 16~18 个细标签），三者取二。
本轮选择 **粗标签 + 集合严格相等**：

- 能力词表 6 个：`quote` / `news` / `indicator` / `relation` / `fundamental` / `monitor`。
- worker 同时声明 `category` 与 `capabilities`，`get_tools` 取交集；逐 worker 新旧集合严格相等。
- **跨 category 重复 register 本轮保留**，留到阶段 3 权限层一起消除；worker 不因此少拿工具。

**阶段 1**：`register(..., capabilities=...)` + `get_tool_capabilities()`，25 个工具全部打标签；
非法标签/标签漂移抛 `ValueError`；`get_tools` 行为未变。

**阶段 2**：`get_tools(category=None, capabilities=None)` 新增能力筛选（None 保持旧行为、
非法标签报错、显式空序列 fail-closed）；8 个 worker 声明 `TOOL_CAPABILITIES` 并切换：
morning / midday / stock / event / sector / alert（资讯/风控/图谱三个子 agent）/
wind_leader / trend_score。`general`、`advisor` 及 review/prediction 的研究路径本轮不动。

**守护测试**：`tests/unit/test_worker_tool_capabilities.py` 用「旧 category 全集字面量」
逐 worker 对照 12 组（含 general/advisor 覆盖校验），集合相等才通过。

**阶段 3（未做）**：真正权限硬门禁（policy gate）+ 消除重复 register，能力标签作候选池。

---

## 9. 阶段 3 · 权限硬门禁（policy gate）

> 状态：**设计已定，实施中**（本小节取代 §8 末尾「阶段 3 未做」的口径）。
> 依据：gap-inventory §7.2「权限层」；本轮只做执行前授权检查。

### 9.1 目标与非目标
**目标**：工具执行前做「agent × 工具」精确授权检查；未授权即拒绝（原工具不执行、ReAct 继续、
返回固定拒绝文本）。覆盖全部工具执行路径（9.3 A~E），不依赖 agent 框架是否支持 middleware。
**不做**：OAuth/token（已有 `X-Internal-Token`）、参数级校验、LLM 软评分授权、删除重复 register、`create_react_agent→create_agent` 迁移、V4 权限表。

### 9.2 权限模型
- **精确工具名授权**，不用能力类授权：能力标签只做候选池；能力类授权会把未来新增
  工具自动纳入授权，违反默认拒绝。
- `tools/policy.py::AGENT_TOOL_POLICY: dict[str, frozenset[str]]` 声明允许集合。
- `agent is None`（无上下文）/ agent 未声明 / 工具未列出 → **拒绝**（fail-closed）。
- 拒绝语义：返回 `TOOL_POLICY_DENIED` 固定文本（不抛异常，图继续），原函数不执行，
  structlog 记 `tool_policy_denied`（agent/tool）。
- 上下文：`tool_policy_scope(agent_name)` 用 `contextvars.ContextVar`（默认 None），
  `with` 包住 agent 执行入口。

**权限表**（精确工具名）：
```text
morning_agent        get_cls_news, get_global_markets, tavily_finance_search
midday_agent         同 morning_agent
stock_analyst        get_quote, get_capital_flow, get_profit_forecast, search_cls_news, get_performance_report
event_analyst        search_cls_news, get_news_fulltext, get_quote, tavily_finance_search, match_industry_by_keywords, get_industry_chain
sector_analyst       get_capital_flow, get_leader_stocks, get_wind_leaders, predict_sector_trend
alert_news           search_cls_news, tavily_finance_search
alert_risk           get_quote, get_capital_flow
alert_graph          get_concepts, get_graph_by_concept
wind_leader_agent    get_wind_leaders
trend_score_agent    get_trend_score, get_trend_score_detail, get_trend_top_stocks
review_agent         tavily_finance_search, search_cls_news, get_cls_news, read_source
prediction_foresight get_hot_burst, get_hot_burst_history, get_cls_news, search_cls_news, read_historical_market_traces, get_leader_stocks, tavily_finance_search, get_global_markets, get_quote, get_capital_flow, get_profit_forecast
general_agent        get_quote, get_performance_report, get_latest_performance_reports, tavily_finance_search
hot_burst_agent      get_hot_burst_history
chat_skill_executor  get_quote, get_capital_flow, search_cls_news, get_leader_stocks, get_global_markets, tavily_finance_search, match_industry_by_keywords
```

### 9.3 生效点与覆盖面
拦截点：`tools/base.py::safe_tool_call` 统一 wrapper 执行前查策略，拒绝即 return；
flag 关时完全跳过检查（工具对象/行为零变化）。

| 路径 | 执行入口 | 上下文设置 |
|------|---------|-----------|
| A 多 worker | `get_tools` + `create_react_agent` | 各 `agent.ainvoke/astream` 外包 `with tool_policy_scope(...)` |
| B 直 import | general/node、general/chat、hot_burst | 同上 |
| C advisor | prediction_service、review | 同上 |
| D skill 直调 | `skills/*.py` 的 `tool.ainvoke` | skill 执行入口包 `with` |
| E V4 | analyst_kernel / on_demand_search | 本轮不设 scope → flag 开即 fail-closed |

- `read_source` 特例：review 动态工具在 `_read` 内显式查 `review_agent.read_source`。
- V4 未授权 = 已知限制：flag 开且未设 scope → 全拒绝（安全侧），本轮不补表。

### 9.4 flag、零回归与回滚
`config.py` 新增 `tool_policy_gate_enabled: bool = False`，默认关即旧行为。scratch 已验：
两种框架 contextvar 均可穿透；allow/deny 各只触发 1 次 on_tool_start/on_tool_end，deny 时
原函数未执行。回滚：flag 关即回旧；`policy.py` 为新增文件 + wrapper 小改受 flag 保护，可 git revert。

### 9.5 测试清单
1. 策略表快照（键/值漂移即失败）。
2. 默认拒绝：无上下文 / 未声明 agent / 未列工具。
3. allow：执行原函数并返回真实值；deny：返回拒绝文本且原函数未执行（spy）。
4. 回调：allow/deny 各恰 1 次 on_tool_start/on_tool_end。
5. flag 关：跳过检查、未授权调用照常执行（零回归）。
6. 上下文穿透 + watch 覆盖表：`with` 内两框架 ainvoke 后工具看到正确 agent；A~E 入口均有 scope。

### 9.6 风险
- contextvar 未设置 → 全员拒绝（fail-closed 代价），由 9.5-6 覆盖表守护。
- 策略表漂移 / 未来新增工具 → 默认拒绝，需显式加白名单（9.5-1 快照守护，属预期）。

### 9.7 实施记录（2026-11-29）
- 新增 `src/aistock_agent/tools/policy.py`（策略表、`tool_policy_scope`、`enforce_tool_policy`、
  函数名→工具名别名）；`safe_tool_call` 执行前检查；`config.tool_policy_gate_enabled`
  默认 False；14 处 agent 执行入口设 scope；`read_source` 与 `wrap_evidence_tool`
  两个动态通道显式检查。
- 测试：新增 `tests/unit/test_tool_policy.py`（33 例：策略快照、默认拒绝、allow/deny、
  原函数不执行、flag 默认/关闭、scope 复位、真实 `create_react_agent` 上下文穿透、
  `read_source`/`wrap_evidence_tool` 特例、A~E 入口 scope 字符串守卫）。
- 回归：全量 `pytest -q`（flag 默认关）= **5739 passed / 5 skipped / 1 failed**；
  唯一失败为既有 D14 `test_score_detail_carries_error_axes`（`iterate/evaluator.py`，与 C11 无关）。
  ruff 全绿；mypy（policy/base）0 error。
- 未做（仍留后）：删除跨 category 重复 register（与门禁无关，单独排期）；OAuth/token、
  参数级校验、LLM 软评分、V4 权限表、`create_react_agent→create_agent` 迁移。
- 回滚：`TOOL_POLICY_GATE_ENABLED=false` 即回旧行为；代码可整体 revert。
