# T14 生产调用方透传权威事件

> 状态：🚧 进行中（已确认按事件点选，双仓实现待联审与部署验证）

## 已完成

- ✅ 2026-12-05 已核对 app-api 的 `StockInfoPushService` 和 `StockTraceTriggerService`。现有个股情报推送只持有 `symbol` 和基于情报判断 ID 的 `stock-info:<id>`，该调用链没有权威异动事件身份。
- ✅ 2026-12-05 已核对 app-api 的 `StockTraceJobService.publishPending`。正式异动任务在出站记录和 Redis 消息中持有 `event_id`、`trigger_revision`、`analysis_version`。异动任务在等待快照超时后仍可能推送，所以收到任务不能作为已有快照的证明。
- ✅ 2026-12-05 已核对快照读取。现有 `analysis-context` 按同一事件和触发修订取最新 enriched 快照，另有按 `snapshot_id` 精确读取的接口。取样应固定当次实际选中的快照，重试继续复用同一个 ID。

## 未完成

### 目标与验收

使用真实异动任务的权威身份生成可供 D2 签核的 alert 新旧双栏归档。先支持平台授权的**按事件点选**，每次显式选择真实事件、修订和分析版本，只对具备对应 enriched 快照的当前事件运行。至少准备三个不同事件并保留实际触发时点。是否自动随全部价格异动触发由后续独立评审决定。

### 建议接线

1. **app-api · 选择与透传。** 内部鉴权入口 `POST /internal/stock-trace/alert-shadow` 接收所选 `event_id`、`trigger_revision`、`analysis_version` 和 `snapshot_id`。把固定的快照与正式 Stock Trace job 联查，从触发快照读取 symbol。只有查到匹配的 enriched 快照才转发到 agent-py 的 `POST /api/agent/trace/stock/alert-shadow`。
2. **agent-py · 影子执行。** 专用入口复用 alert 现有分析与归档代码，根据 `ATTRIBUTION_MODE=shadow` 受控执行。按精确快照 ID 取回后再次核验事件、修订和 symbol，以触发时点作证据截止。仅产出可追溯的新旧对照归档，不写用户报告、不更新应用缓存、不发用户通知。保留 60 秒预算和证据不足的降级规则。用户名下既有 alert 交互和个股情报推送继续走原入口。
3. **幂等与隔离。** 幂等键是 `event_id + trigger_revision + analysis_version`。通过现有 Redis 连接池串行执行并固定快照 ID；重复请求若已有完整归档，直接返回同一运行 ID。使用不同快照重试时结构化跳过。正式异动任务的 ACK、重试和处理状态与点选分开。
4. **时间约束。** 首版只受理触发后 15 分钟内且 enriched 快照已就绪的事件。此窗口限制真实取样时间，证据截止仍是权威触发时点。两臂使用当次实际记录的输入，已有历史事件只用留存归档做离线回放。证据不可核验的运行只用于降级观察。

### 先失败的测试与验证

- app-api 测试精确匹配时透传 job 三元组与快照 ID。返回 409 或无快照时不触发。纯 `stock-info:<id>` 请求不携带权威绑定。重复触发复用同一状态及快照。
- agent-py 测试错 symbol、错修订或快照不一致时拒绝。影子关闭时不取数、不调用模型。影子开启的一个真实身份夹具可产出双栏，断言写用户报告、缓存和通知均未调用。
- 平台联调验证一次受控运行的归档包含事件、触发版本、快照 ID 和真实采集时间，评测台可查看。验收材料需保留日志、归档和测试输出。

### 依赖和开发范围

依赖已合入的 D1 可选 `alert_event` 接口和 Stock Trace 只读快照接口。app-api 改动限于 stock-trace 的内部入口、选取/转发和其测试，agent-py 改动限于 alert 专用影子入口、归档、测试和必要的加性请求契约。涉及内部 API、持久化幂等和平台开关，按跨仓规范经人工评审后分仓开发。工作区现有 app-api 改动单独保留。
