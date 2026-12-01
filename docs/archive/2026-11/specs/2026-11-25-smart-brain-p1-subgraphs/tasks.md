# Tasks：P1 补齐 trend_research + wind_research

> 依赖 spec：同目录 `spec.md`。TDD：先写失败测试，再实现；每步跑定向测试。
> 工作目录：`d:\aistock\aistock-agent-py`；venv：`.\.venv\Scripts\python.exe`。

## [x] Task 1 — trend 感知/研究契约测试（RED）

- 文件：`tests/unit/test_brain_nodes.py`
- 追加 fixtures：`TREND_SCORE`、`KLINE_ROWS`（20 条，含 open/high/low/close/trade_date）
- 追加用例：
  1. `test_trend_perception_index_builds_level_evidence`
  2. `test_trend_perception_stock_uses_trend_score_and_kline`
  3. `test_trend_perception_degrades_on_empty`
  4. `test_trend_research_builds_claim_with_support`
  5. `test_trend_research_degrades_without_evidence`
- 运行：`python -m pytest tests/unit/test_brain_nodes.py -k trend -v` → 全红（模块不存在）
- 完成：失败原因是 `ModuleNotFoundError`/缺函数，不是断言写错。

## [x] Task 2 — 实现 `nodes/trend.py`（GREEN）

- 新增 `src/aistock_agent/graph/brain/nodes/trend.py`
- 函数：`_load_trend_score`、`_load_index_rows`、`_load_stock_rows`、`_as_float`、`_compact`、`_tech_indicators`、`_ohlc_summary`、`trend_perception`、`trend_research`、`build_trend_research_subgraph`
- 严格按 spec D1：指数分支只取指数 K 线；个股分支先判断 subject 非指数名 + code 为 6 位；证据 id 前缀 `ev_trend_`；claim 必须带非空 `invalidated_by`
- 运行：`python -m pytest tests/unit/test_brain_nodes.py -k trend -v` → 全绿

## [x] Task 3 — wind 感知/研究契约测试（RED）

- 文件：`tests/unit/test_brain_nodes.py`
- 追加 fixture：`WIND_DATA`（含 `cycle="none"` 干扰项、2 个有效板块 + 龙头）
- 追加用例：
  1. `test_wind_perception_maps_sectors_and_leaders`
  2. `test_wind_perception_degrades_on_empty`
  3. `test_wind_research_builds_sector_and_leader_claims`
  4. `test_wind_research_degrades_without_sector_evidence`
- 运行：`python -m pytest tests/unit/test_brain_nodes.py -k wind -v` → 全红

## [x] Task 4 — 实现 `nodes/wind.py`（GREEN）

- 新增 `src/aistock_agent/graph/brain/nodes/wind.py`
- 函数：`_load_wind_leaders`、`_extract_sectors`、`wind_perception`、`wind_research`、`build_wind_research_subgraph`
- 严格按 spec D2：`cycle=="none"` 过滤；板块/龙头证据 id 前缀；两块 claim + 非空 `invalidated_by`
- 运行：`python -m pytest tests/unit/test_brain_nodes.py -k wind -v` → 全绿

## [x] Task 5 — bull 基线顺序无关（RED→GREEN）

- 测试：`test_bull_researcher_prefers_insight_claim_over_array_order` + `test_bull_researcher_degrades_without_insight_claim`
  - claims=[trend claim(produced_by="trend_research"), insight claim] → bull 基线必须来自 insight claim
- 实现：`debate.bull_researcher` 由 `claims[0]` 改为显式 `produced_by=="insight_research"`；无 insight claim → degraded `no_insight_claim`
- 追加：`test_bear_researcher_stays_within_base_kind` + 反证同 kind 约束（跨 kind 单位不可比）
- 运行：`python -m pytest tests/unit/test_brain_nodes.py -k "bull or bear or debate" -v` → 全绿

## [x] Task 6 — 主图挂载与全链路（RED→GREEN）

- `builder.py`：import 两个工厂，按 `trend_research → wind_research → insight_research` 注册
- `tests/integration/test_brain_graph.py`：
  - autouse fixture 桩掉 `trend._load_*` / `wind._load_wind_leaders`（默认空，禁止真实网络）
  - `test_default_subgraph_is_registered` 断言 3 子图且顺序正确
  - 全链路用例覆盖桩数据：judgment 非空、thesis 仍为 insight 多空结论、evidence 含 `ev_trend_level_*` 与 `ev_wind_*`、brief 合法
  - trace 唯一性列表补 4 个新节点
- 运行：`python -m pytest tests/integration/test_brain_graph.py -v` → 全绿

## [x] Task 7 — 文档与修改记录

- `AGENTS.md`：brain 拓扑改为 `trend_research → wind_research → insight_research`，补趋势/风口降级口径
- `CHANGELOG.md`：追加「2026-11-25 P1 三研究子图」
- `changelog-pending.md`：追加本次文件清单与测试结果
- 不新建其他文档。

## [x] Task 8 — 全量验证

```bash
.\.venv\Scripts\python.exe -m pytest tests/
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m mypy src
.\.venv\Scripts\python.exe scripts/eval_brain.py
```

- 通过标准：全量 ≥5182 passed / ≤5 skipped；ruff/mypy 0 错误；eval 退出码 0。
- 结果贴到验收回复；不 commit，等用户指令。
