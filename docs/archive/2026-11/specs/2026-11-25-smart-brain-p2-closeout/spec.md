# 智慧大脑 P2 收尾：统一工具网关（方案 B）

> 状态：已获组长批准，实施中
> 日期：2026-11-25
> 上游文档：`docs/智慧大脑-系统结构设计图.html`（GM 记忆 / GX 工具横切设施）
> 前序：P2 三研究子图（R3/R4/R6）已验收（未提交）

## 1. 目标

落实设计图「数据只取一次」原则，解决两个已确认的实际问题：

1. **agent-py 同 run 重复取数**：主图串行执行六研究子图，同一份报价 / K 线 / 日历区间可能被多个子图各拉一次，既浪费上游配额，也让"重复抓取"无法量化。
2. **app-api 缓存穿透放大**：报价、K 线、盈利预测在缓存 miss 或并发请求时各自直打上游（腾讯 / Tushare / 同花顺），同一 key 在毫秒级内可能打 N 次。

方案 B（统一网关 + 单飞）通过"在唯一取数入口集中治理"解决，不改变任何业务算法与 `/internal/*` 契约。

## 2. 范围

### In

- agent-py 新增 `services/tool_gateway.py`：run 级 GET memo + 调用统计 + 路径白名单。
- `NodeApiClient._request` 接入网关（无 run scope 时直通，不影响既有调用方）。
- `run_orchestrator` 用 `open_run_scope(run_id)` 包住图执行；`BrainRunResult` 新增 `tool_stats`。
- `event_perception` 从事件子图提升到主图（`market_perception` 之后），事件子图只保留 `event_research`。
- app-api 新增 `shared/utils/SingleFlight.ts`，接入 `TencentQuoteService.getQuote`、`TushareKlineService.getKLine/getIndexKLine`、`ThsService.getProfitForecast`。
- 新增单测（**本轮不执行 pytest**，按组长要求）。

### Out

- 不改 `/internal/*` 既有契约（只允许加性新增）、不加 DB 列、不改前端。
- 不改业务算法、不接 LLM、不新增阈值。
- 不做跨进程 / 跨 run 缓存（memo 生命周期 = 一个 run；single-flight 生命周期 = 一个在途请求）。
- 不覆盖用户画像、持仓、写接口。
- 不自动 commit。

## 3. 设计

### 3.1 agent-py：`ToolGateway`（run 级 memo）

```
ContextVar[_RunScope | None]
_RunScope: run_id, memo: dict[str, object], stats: {total, unique, duplicates, failures}
open_run_scope(run_id) -> contextmanager，yield scope，退出时 reset ContextVar
memoized_get(path, loader) -> object | None
```

规则：

- **只包 GET**：唯一挂载点是 `NodeApiClient._request`；`post/patch/put/delete` 不经过网关。
- **路径白名单**（前缀匹配）：`/internal/quote/`、`/internal/index/`、`/internal/trend/`、`/internal/wind-leaders`、`/internal/event`、`/internal/calendar/`、`/internal/performance-report/`、`/internal/forecast/`、`/internal/fear-greed`。白名单外直通不缓存（用户画像 / 持仓 / 报告 / 预测写读一律直通）。
- **key = path 原文**（query 已在 path 内，天然区分区间参数）。
- **失败也缓存**：loader 返回 None 时同样写入 memo，避免同一 run 内对同一失败路径反复重试放大超时；统计里记 `failures`。
- **无 scope 直通**：非 brain run（旧链、单测、脚本）行为完全不变。
- **统计出口**：`scope.snapshot()` → `{"total", "unique", "duplicates", "failures"}`，写入 `BrainRunResult.tool_stats`；超时/图异常也返回已发生的统计。

为什么这样避免方案 B 的缺点（本轮要回答的问题）：

| 方案 B 的常见缺点 | 本设计的规避 |
|---|---|
| 缓存陈旧 → 结论错 | 生命周期只有一次 run（秒级），run 结束即销毁，不存在跨 run 陈旧 |
| 写接口被缓存 → 数据不一致 | 只包 GET 且用白名单，写接口与用户态数据一律直通 |
| key 设计失控 | key 就是完整 path（含 query），不手拼；不引入第二套参数序列化 |
| 失败被缓存 → 掩盖故障 | 失败只在本 run 内复用，不落任何持久层；同时计 `failures`，日志可查 |
| 不可观测 | `tool_stats` 随 run 结果返回，重复率可量化 |

### 3.2 agent-py：`event_perception` 提升到主图

P2 现状：`event_perception` 在事件子图内部，只有 event 子图能用到它产出的 evidence。提升后：

```
START → market_perception → event_perception → trend_research → event_research
      → wind_research → fundamental_research → insight_research → rhythm_research
      → judgment_writer → briefing_writer → END
```

- `event_perception` 写 `evidence / trace / render_targets`，后续所有子图通过 `_SUBGRAPH_INPUT_KEYS`（含 evidence）读到。
- `event_research` 子图变成 `START → event_research → END`，只读 evidence，不再取数。
- 子图输出白名单不变，event 子图仍只回传白名单通道。

### 3.3 app-api：`SingleFlight`

```ts
class SingleFlight {
  run<T>(key: string, loader: () => Promise<T>): Promise<T>
  stats(): { coalesced: number; inflight: number }
}
```

- 每个 service 持有自己的实例（key 不做跨域拼接，零碰撞）。
- 成功/失败都在 `finally` 中清理 in-flight，**不缓存结果**（真正的缓存仍由 CacheService 负责）。
- 第二个并发调用者直接复用同一个 Promise，`coalesced + 1`；不传 AbortSignal（避免一个调用方取消拖垮其他调用方）。

接入点与 key：

| 服务 | 方法 | key |
|---|---|---|
| `TencentQuoteService` | `getQuote(symbol, level)` | `quote:{symbol}:{level}` |
| `TushareKlineService` | `getKLine(options)` | `kline:{symbol}:{klt}:{fqt}:{limit}:{startDate}:{endDate}` |
| `TushareKlineService` | `getIndexKLine(tsCode, limit)` | `index-kline:{tsCode}:{limit}` |
| `ThsService` | `getProfitForecast(symbol)` | `forecast:{symbol}` |

`getCachedQuote` 本身不动：缓存命中路径不进入 single-flight，miss 时才落到 `getQuote`；这保证"有缓存时不产生额外开销"。

## 4. 测试清单（只写不跑）

- `tests/unit/test_tool_gateway.py`：无 scope 直通；同 path 第二次命中 memo；白名单外不缓存；失败也 memo 且计 failures；scope 退出后不残留。
- `tests/unit/test_brain_orchestrator_tool_stats.py`：`BrainRunResult.tool_stats` 默认空 dict；run 结束返回统计键。
- `src/shared/utils/__tests__/singleFlight.spec.ts`：并发同 key 只执行一次 loader；失败后清理可重试；stats 计数。
- 既有集成测试 `tests/integration/test_brain_graph.py` 需保持断网（新增主图节点不新增外部源）。

## 5. 验证方式

按组长要求**不跑 pytest**：`ruff check src tests` + `mypy src` + `scripts/eval_brain.py`。

## 6. 风险与回滚

- 风险：白名单漏了某个取数路径 → 该路径不 memo，行为等价于现状（只是没省流量），无正确性风险。
- 风险：single-flight 把两个不同调用方的异常合并 → 两者拿到同一个 reject，语义与各自直调一致。
- 回滚：删除 `tool_gateway` 挂载一行即恢复直通；single-flight 逐个接入点可单独摘除。
