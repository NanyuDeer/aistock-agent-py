# P2 任务清单：研究层 R3/R4/R6 与跨子图依赖

> 对应 spec：`docs/superpowers/specs/2026-11-25-smart-brain-p2-subgraphs/spec.md`
> 执行范围仅 `d:\aistock\aistock-agent-py`；测试统一用 `.\.venv\Scripts\python.exe`。

## Task 1：R3 事件子图（RED → GREEN）

- [x] 新建 `tests/unit/test_brain_event.py`，四条用例先跑红：
  - `test_event_perception_builds_evidence`：patch `event._load_event_entities` / `_load_calendar_events` / `_load_event_vitality`，断言 evidence 前缀、条数、存活度只取前 2 条。
  - `test_event_perception_degrades_when_sources_empty`：两个列表源都返回 None → trace degraded、无 evidence。
  - `test_event_research_claim_and_transmission`：构造 event evidence + impact_sectors → `clm_event_*` 与 `clm_event_transmission_*`，`invalidated_by` 非空。
  - `test_event_research_degrades_without_evidence`：空 state → degraded `no_event_evidence`。
- [x] 新建 `src/aistock_agent/graph/brain/nodes/event.py`，按 spec 4.1 实现 `event_perception`、`event_research`、`build_event_research_subgraph`。
- [x] 定向测试转绿。

## Task 2：R4 基本面子图（RED → GREEN）

- [x] 新建 `tests/unit/test_brain_fundamental.py`：
  - `test_fundamental_perception_non_stock_degrades`：subject="上证指数" → degraded `unsupported_subject`。
  - `test_fundamental_perception_collects_three_sources`：个股 + 三源齐全 → 三条 `ev_fund_*` 证据（元→亿元换算正确）。
  - `test_fundamental_research_claim`：claim kind=fundamental、statement 含归母净利润与机构等级、`invalidated_by` 非空。
  - `test_fundamental_research_degrades_without_evidence`。
- [x] 新建 `src/aistock_agent/graph/brain/nodes/fundamental.py`，按 spec 4.2 实现。
- [x] 定向测试转绿。

## Task 3：R6 节奏子图（RED → GREEN）

- [x] 新建 `tests/unit/test_brain_rhythm.py`：
  - `test_rhythm_perception_degrades_without_fear_greed`。
  - `test_rhythm_perception_evidence`：index=72 → `ev_rhythm_fg_*`，claim 值/单位正确。
  - `test_rhythm_research_uses_premise_claim`：构造 insight claim → `clm_rhythm_*`，statement 含仓位建议与前提 claim_id。
  - `test_rhythm_research_degrades_without_premise`：只有恐贪证据、无上游 claim → degraded `no_premise_claim`。
- [x] 新建 `src/aistock_agent/graph/brain/nodes/rhythm.py`，按 spec 4.3 实现，复用 `rhythm_engine.level_from_score` 与 `POSITION_BANDS`。
- [x] 定向测试转绿。

## Task 4：跨子图依赖（RED → GREEN）

- [x] 新建 `tests/unit/test_brain_cross_subgraph.py`：
  - `test_wind_research_reads_event_sector_claim`：event sector claim 与风口首位同板块 → wind claim 并入其 evidence_id，confidence 0.63，trace `event_claims_used=1`。
  - `test_insight_research_uses_upstream_claims`：market evidence + wind sector 证据（偏离 ≥1 百分点）+ event/fundamental claim → 主因归为 `sector`，evidence_ids 含上游 id，statement 含事件/基本面上下文。
  - `test_insight_research_does_not_fabricate_upstream`：无上游 claim 时行为与 P1 一致（仍产归因 claim，不新增假证据）。
- [x] 修改 `nodes/wind.py`：在 `wind_research` 末尾读取 `produced_by=="event_research" and kind=="sector"`，同板块并入。
- [x] 修改 `nodes/research.py`：`insight_research` 读取 R1-R4 claims 与 `ev_wind_` 板块证据，`sector_pct` 传入既有 `classify_primary_cause`。
- [x] 定向测试转绿；确认 P1 的 `test_brain_nodes.py` 等既有用例不回归。

## Task 5：工具带注册表（RED → GREEN）

- [x] 新建 `tests/unit/test_registry_brain.py`：唯一工具数 ≥ 15；六个子图分组齐全非空；键集合等于 `registered_subgraphs()`（此断言在 Task 6 后生效）。
- [x] 新建 `src/aistock_agent/tools/registry_brain.py`：`TOOL_BAND` + `tools_for` + `all_tool_names`，纯声明，不改运行时取数。
- [x] 测试转绿。

## Task 6：主图注册与集成测试

- [x] 修改 `builder.py`：导入三个新子图；注册顺序改为 `trend → event → wind → fundamental → insight → rhythm`。
- [x] 修改 `tests/integration/test_brain_graph.py`：
  - `_disable_external_sources` 增加 event/fundamental/rhythm 的取数函数 monkeypatch（禁止触网）。
  - 顺序断言改为六项。
  - 新增 `test_full_chain_with_p2_fixtures`：event + rhythm 给 fixture、fundamental 因指数主体降级；断言 claims 含 `event_research`/`rhythm_research`，judgment 仍合法、brief 正常。
- [x] 定向集成测试转绿。

## Task 7：全量验证

- [x] `.\.venv\Scripts\python.exe -m pytest tests/ -q`（超时 600000）→ 5204 passed / 5 skipped
- [x] `.\.venv\Scripts\python.exe -m ruff check src tests` → All checks passed
- [x] `.\.venv\Scripts\python.exe -m mypy src` → 299 files, no issues
- [x] `.\.venv\Scripts\python.exe scripts\eval_brain.py` → total=24 / accuracy=1.0，退出码 0
- [x] 记录输出：通过数、ruff/mypy 结果、eval accuracy 与退出码。

## Task 8：文档与修改记录

- [x] `aistock-agent-py/AGENTS.md` brain 段：P2 六子图顺序、R3/R4/R6 口径、跨子图依赖、工具带声明。
- [x] `aistock-agent-py/CHANGELOG.md` 追加 P2 条目。
- [x] `aistock-agent-py/changelog-pending.md` 追加本次修改文件清单。
- [x] `%USERPROFILE%\.trae-cn\memory\projects\-d-aistock--p2-1ca0538bf29a43a6aa03\project_memory.md` 追加 P2 决策（节奏前提取本轮 claims、注册表声明式、顺序依赖）。
- [x] 汇报变更清单与验证证据，等待验收；不 commit。
