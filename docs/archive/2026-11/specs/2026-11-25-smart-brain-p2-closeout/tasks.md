# P2 收尾任务清单（方案 B）

> 约束：本轮不跑 pytest；不自动 commit。

1. **agent-py 网关**
   - 新增 `services/tool_gateway.py`（ContextVar scope、memo、stats、白名单）。
   - `data_client.NodeApiClient._request` 接入 `memoized_get`。
2. **agent-py 编排**
   - `orchestrator.run_orchestrator` 用 `open_run_scope(run_id)` 包住 `ainvoke`。
   - `BrainRunResult` 新增 `tool_stats: dict[str, int]`（默认空）。
3. **agent-py 主图**
   - `event_perception` 提到主图（market_perception 之后）。
   - 事件子图只保留 `event_research`。
4. **app-api 单飞**
   - 新增 `shared/utils/SingleFlight.ts`。
   - 接入 `TencentQuoteService.getQuote`、`TushareKlineService.getKLine/getIndexKLine`、`ThsService.getProfitForecast`。
5. **单测（只写不跑）**
   - `tests/unit/test_tool_gateway.py`
   - `src/shared/utils/__tests__/singleFlight.spec.ts`
6. **验证**
   - `ruff check src tests`
   - `mypy src`
   - `scripts/eval_brain.py`
7. **文档**
   - agent-py `AGENTS.md`（网关 + 主图节点顺序）
   - app-api `AGENTS.md` / 模块 AGENTS（single-flight 约定）
   - `CHANGELOG.md`、`changelog-pending.md`、`project_memory.md`
