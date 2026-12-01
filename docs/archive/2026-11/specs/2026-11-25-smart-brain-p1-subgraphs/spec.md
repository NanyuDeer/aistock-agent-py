# 智慧大脑 P1 对齐：补齐 trend_research + wind_research 两个研究子图

> 状态：**待批准**（2026-11-25）。
> 上位依据：`docs/智慧大脑-系统结构设计图.html` L273「第一阶段：3 个研究子图」；
> 设计图 R1 `trend_research`、R2 `wind_research` 节点定义（L812-825、L1063-1160）。
> 范围仓库：仅 `aistock-agent-py`。不改 app-api `/internal/*` 契约、不加 DB 列、不改前端、不提交。

## 1. 背景与目标

设计图第一阶段要求「evidence / claim / judgment 三张契约 + **3 个研究子图** + 1 个播报出口」。
当前 P1 只注册了 `insight_research` 一个研究子图，与设计图差 2 个。

| # | 目标 | 验收 |
|---|------|------|
| G1 | 新增 `trend_research` 子图：趋势评分 + 支撑/压力 | 个股走 `/internal/trend/score/{code}` + 20 日 K 线；指数走 20 日指数 K 线（**禁止**把 `000001` 当平安银行取个股评分）；产出 `produced_by="trend_research"` 的 claim |
| G2 | 新增 `wind_research` 子图：风口板块 + 龙头 | 读 `/internal/wind-leaders?limit=8`，产出板块 claim + 龙头 claim，均带 evidence_ids |
| G3 | 主图按设计编号顺序挂载 | `registered_subgraphs()` 顺序为 `trend_research → wind_research → insight_research`；judgment 结论仍以 insight 为多空基线 |
| G4 | 失败一律降级留痕 | 任一数据源为空/异常：trace `status="degraded"` + 明确 error，不抛异常、不伪造证据、不影响 insight 样板链 |

## 2. 非目标

- 不做 R3 event / R4 fundamental / R6 rhythm（P2）。
- 不做跨子图只读依赖（trend 读 wind claims、wind 读 event claims、insight 读 R1/R2 claims）——设计图标为 C 段/P2。
- 不改 `market_perception`、`judgment_writer`、`briefing_writer`、账本、validator。
- 不写新提示词、不接 LLM、不新增业务评分算法。
- 不新增 HTTP 路由、不改 app-api 返回结构。

## 3. 关键事实（决策依据）

1. `JudgmentKind` 只有 `market/sector/stock/event/fundamental/sentiment`，**没有 trend**；趋势证据/claim 必须用 `stock`（个股）或 `market`（指数）。
2. `JudgmentClaim.invalidated_by` 必须非空（`_need_invalidator`）。
3. `judgment_writer` 的 thesis/direction 只取 `produced_by="bull_researcher"/"bear_researcher"` 的 claim；新 claim 不会改方向，但 `bull_researcher` 当前取 `claims[0]`，新子图排在其前面会把多空基线换成趋势结论 → 必须修（D4）。
4. `bear_researcher` 已按 value 升序选反证；新增证据只影响「未被 insight 引用」的候选池，属预期行为（P1 收尾包已明确）。
5. `builder._SUBGRAPH_OUTPUT_KEYS` 白名单：子图只能回写 evidence/claims/conflicts/method_prior/render_targets/trace/cost。
6. 数据入口：`node_api.get_index_kline(code, days)`、`get_stock_kline(code, days)`、`get("/internal/trend/score/{code}")`、`get("/internal/wind-leaders?limit=N")`；信封用 `tools/provenance.ok_envelope` / `envelope_to_evidence`。
7. `prediction_targets.classify_target(subject)`：中文指数名 → `index`；6 位裸码 → `stock`。因此指数判定必须用 `subject`（中文名），不能用 `subject_code`（`000001` 会被判个股）。

## 4. 设计决策

### D1 文件 `graph/brain/nodes/trend.py`（新增）

模块级可 monkeypatch 的数据函数：

```python
async def _load_trend_score(symbol: str) -> dict[str, object] | None
async def _load_index_rows(code: str, days: int = 20) -> list[dict[str, object]] | None
async def _load_stock_rows(code: str, days: int = 20) -> list[dict[str, object]] | None
```

`trend_perception(state)` 三分支：

| 条件 | 行为 |
|------|------|
| `classify_target(subject) == "index"` | 取 20 日指数 K 线；空 → degraded `index_kline_empty`；否则产 1 条 `kind="market"` 证据 `ev_trend_level_{code}_{yyyymmdd}`，claim 含「近20日支撑 X / 压力 Y / 现价 Z / MA5 / MA20」 |
| `classify_target(subject_code) == "stock"` | 取趋势评分 + 20 日个股 K 线；两者皆空 → degraded `trend_source_empty`；否则产 `ev_trend_score_{code}_{yyyymmdd}`（`kind="stock"`，value=score）+ 可选 `ev_trend_level_...` |
| 其它 | degraded `unsupported_subject` |

- 纯计算辅助 `_ohlc_summary(rows)`：`close=rows[-1].close`，`ma5/ma20` 为收盘均值（样本不足按现有样本，同 `condition_met_judge` 口径），`low=min(low or close)`，`high=max(high or close)`。仅确定性计算，不新增评分/阈值体系。
- 技术面指标从趋势评分 `dimensions` 中 `name=="技术面"` 的 `detail.indicators` 读取（ma60Position/ma60Trend/maxDrawdown/isNewHigh250），缺失即忽略。
- 证据统一 `quality="medium"`，`source`：`internal:index_kline` / `internal:trend_score` / `internal:quote`，`published_at` 取最新 `trade_date`。

`trend_research(state)`（纯函数，只读 evidence）：

- 取 `evidence_id` 以 `ev_trend_` 开头的证据；为空 → degraded `no_trend_evidence`。
- 方向：有 K 线 → `close>=ma20 and ma5>=ma20` 看多；`close<ma20 and ma5<ma20` 看空；否则中性。无 K 线 → 评分标签映射：`S/A` 看多、`B/C` 中性、`D` 看空。
- 产 1 条 claim：`claim_id=clm_trend_{code}_{yyyymmdd}`，kind 与分支一致（stock/market），statement 含方向、评分/标签（个股）、支撑/压力，`evidence_ids` 为上述全部证据 id，`confidence=0.60`（个股，有评分）/`0.55`（指数）。
- `invalidated_by`：有支撑位 → `["收盘跌破近20日支撑位 {support:.2f}"]`；否则个股 `["趋势评分降至 D 级"]`、指数 `["收盘跌破近5日低点"]`。保证非空。
- `method_prior={"trend_research": {"direction", "support", "resistance"}}`（只写自己命名空间）。
- `render_targets`：个股 `["stock_page"]`，指数 `["home"]`。
- `build_trend_research_subgraph()`：`START → trend_perception → trend_research → END`。

### D2 文件 `graph/brain/nodes/wind.py`（新增）

```python
async def _load_wind_leaders(limit: int = 8) -> dict[str, object] | None
```

`wind_perception(state)`：

- 数据为空 → degraded `wind_leaders_unavailable`；`hot_sectors` 过滤 `cycle=="none"`、name 空，最多 8 条；过滤后为空 → degraded `wind_leaders_empty`。
- 每板块 1 条 `kind="sector"` 证据 `ev_wind_{yyyymmdd}_{rank}`：subject=板块名，value=`today_change`，unit="%"，claim 含今日涨幅、cycle、龙头、freq20。
- `leading_stock` 非空时追加 1 条 `kind="stock"` 证据 `ev_wind_leader_{yyyymmdd}_{rank}`：subject=龙头，value=0.0，claim=`"{leader} 是 {板块} 的龙头股"`。
- `source="internal:wind_leaders"`，`source_type="sector_data"`，`published_at` 取 `update_time`（缺失回退 `as_of`）。

`wind_research(state)`（纯函数，只读 evidence）：

- 取 `evidence_id` 以 `ev_wind_` 且不以 `ev_wind_leader_` 开头的 `kind="sector"` 证据；为空 → degraded `no_sector_evidence`。
- 板块 claim：`clm_wind_{yyyymmdd}`，subject=首位板块，statement=`"风口：{板块} 今日 {value:+.2f}%，龙头 {leader}；共 {n} 个板块入选风口榜"`，`evidence_ids`=全部板块证据 id + 首位龙头证据 id（若有），confidence=0.60，invalidated_by=`["{板块} 次日跌出风口榜且成交额萎缩 30%"]`。
- 龙头 claim（有龙头证据时）：`clm_wind_leader_{yyyymmdd}`，kind="stock"，subject=首位龙头，evidence_ids=[龙头证据, 首位板块证据]，confidence=0.55，invalidated_by=`["{龙头} 次日跌幅超过 {板块} 3 个百分点"]`。
- `method_prior={"wind_research": {"top_sector", "sector_count", "top_pct"}}`；`render_targets=["home", "stock_page"]`。
- `build_wind_research_subgraph()`：`START → wind_perception → wind_research → END`。

### D3 文件 `graph/brain/builder.py`（修改）

```python
from aistock_agent.graph.brain.nodes.trend import build_trend_research_subgraph
from aistock_agent.graph.brain.nodes.wind import build_wind_research_subgraph
...
register_subgraph("trend_research", build_trend_research_subgraph)
register_subgraph("wind_research", build_wind_research_subgraph)
register_subgraph("insight_research", build_insight_research_subgraph)
```

顺序 = 设计图 R1 → R2 → R5，串行执行。`market_perception` 与出口不动。

### D4 文件 `graph/brain/nodes/debate.py`（修改一行）

`bull_researcher` 的多空基线由 `claims[0]` 改为显式取 `produced_by=="insight_research"`：
trend/wind 排在 insight 之前后，`claims[0]` 会变成趋势 claim，若不修，judgment thesis 会从「大盘归因」漂移成「趋势点评」。
无 claims → 保持 `no_claims` degraded；有 claims 但无 insight claim → degraded `no_insight_claim`。

### D5 文件 `graph/brain/nodes/debate.py`（反证同类约束，实现中发现）

trend/wind 证据单位不同（%/价格/评分）。原「全量 value 升序」会把风口龙头的 `0.0` 选成反证，
statement 变成「反向风险：某龙头股是板块龙头」。
空方候选限定为与 base claim 同 `kind` 的证据；同 kind 为空才退回全量。
既有「未引用优先 + value 升序 + evidence_id 次键」不变。

### D6 取数边界

- 所有 `node_api` 调用只出现在 `trend_perception` / `wind_perception`（感知节点），研究节点 `*_research` 只读 `evidence`，不重复取数。
- P1 不把这两类数据塞进 `market_perception`：该节点是样板链固定入口且只面向指数；指数个股语义混在一起会引入 `000001` 归属错误。P2 工具带 + 同 run memo 落地后再考虑上收为共享感知。

### D7 降级口径

- 任一数据源空/异常 → 该节点 trace `degraded` + 明确 error；不抛异常、不产伪证据。
- trend 与 wind 互不阻塞；即使两者都降级，insight 样板链仍可产出 judgment（既有降级语义不变）。

## 5. 文件清单

| 文件 | 改动 |
|------|------|
| `src/aistock_agent/graph/brain/nodes/trend.py` | 新增：感知 + 研究 + 子图工厂 |
| `src/aistock_agent/graph/brain/nodes/wind.py` | 新增：感知 + 研究 + 子图工厂 |
| `src/aistock_agent/graph/brain/builder.py` | import 2 个工厂；按 trend→wind→insight 注册 |
| `src/aistock_agent/graph/brain/nodes/debate.py` | bull 基线显式取 insight claim；反证限定同 kind |
| `tests/unit/test_brain_nodes.py` | 新增 trend/wind 感知+研究、bull 顺序无关、bear 同类约束、注册断言（约 12 条） |
| `tests/integration/test_brain_graph.py` | autouse 数据桩（禁止真实网络）；注册断言；trace 唯一性；全链路证据/结论断言 |
| `AGENTS.md` | brain 拓扑改为 3 子图 + 新增节点口径 |
| `CHANGELOG.md` / `changelog-pending.md` | 变更记录 |

## 6. 测试矩阵

| 用例 | 断言 |
|------|------|
| trend 指数感知 | 1 条 market 证据；claim 含「支撑/压力/MA5/MA20」；无个股评分调用 |
| trend 个股感知 | score+level 两条证据；value=82.0；kind=stock |
| trend 感知空数据 | degraded，无 evidence |
| trend 研究 | produced_by=trend_research；statement 含标签与支撑；invalidated_by 非空 |
| trend 研究无证据 | degraded `no_trend_evidence` |
| wind 感知 | cycle=none 被过滤；板块+龙头证据 id 稳定；空数据 degraded |
| wind 研究 | 两块 claim 均 produced_by=wind_research；龙头 claim 引用龙头证据 |
| wind 研究无板块证据 | degraded `no_sector_evidence` |
| bull 顺序无关 | claims=[trend, insight] 时基线仍为 insight claim |
| bear 同类约束 | 不同 kind 的更强负值证据不得被选为反证 |
| 主图注册 | 3 个子图均注册且顺序为 trend→wind→insight |
| 全链路 | judgment 非空、thesis 仍为 insight 结论、evidence 含 trend/wind 证据、brief 合法 |

## 7. 验证命令（在 `d:\aistock\aistock-agent-py`）

```bash
.\.venv\Scripts\python.exe -m pytest tests/unit/test_brain_nodes.py tests/integration/test_brain_graph.py -v
.\.venv\Scripts\python.exe -m pytest tests/
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m mypy src
.\.venv\Scripts\python.exe scripts/eval_brain.py
```

基线：全量 `5172 passed / 5 skipped`；mypy 0 错误；eval_brain accuracy=1.0、退出码 0。
新增用例后全量数量应 ≥ 5182。

## 8. 风险与处置

| 风险 | 处置 |
|------|------|
| `000001` 被当成平安银行取趋势评分 | 指数判定用 `subject` 中文名；指数分支只走指数 K 线，永不调个股评分 |
| 新子图排在 insight 前导致 thesis 漂移 | D4 bull 显式取 insight claim + 单测 |
| 反证选取被新证据改变 | 全链路数据桩用正涨幅风口 + 正点位趋势证据；单测固定断言 |
| e2e 真实网络导致超时/抖动 | 集成测试 autouse fixture 全量桩掉 4 个 loader |
| 证据膨胀影响出口 | brief 只取前 3 条证据，既有逻辑不变 |

## 9. 审批

请批准本 spec 与 `tasks.md`。批准后按 tasks 顺序 TDD 实现；不自动 commit，等你说提交再走 `git-workflow.md`。
