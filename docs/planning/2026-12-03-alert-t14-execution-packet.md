# T14 · alert D1 接入执行包

> 状态：🚧 进行中（T14 已按方案 C 实现影子与离线回放，待代码联审）

## 目标和边界

- `packet_id: ALERT-D1-01`，负责人李俊良，探查基线 `3549283b`，档位 1 档-B。
- `objective`：同一份冻结证据可用于异动归因、影子对照和离线回放。某路证据缺失时保留其余可核结果，硬截止到达时返回有明确原因的降级结果。
- `contracts_consumed`：平台证据账本与已持久化父判断。 `contracts_produced`：采用规范 §5.6、§13 指定的 `AlertCard`，以已确认的本地契约实现 `research/contracts/alert.py` 为准。继承 `ArtifactEnvelope`，工件完整度用 `status`，判断阶段用 `judgment_status`，父判断状态用 `parent_status`。影子外层使用 `ShadowComparisonEnvelope`。
- 依赖平台 P0/P1/P1.1/P2/P2.1/P3；共享契约实现待平台联审和合入。§5.9.3 把 alert 的切片列在 `AttributionArtifact` 行下，D2 需明确 `AlertCard` 如何进入归因评分。worker 范围仅处理自己的 adapter、状态构造分支和切片读取。
- `allowed_files`：`src/aistock_agent/agents/workers/alert.py`、`src/aistock_agent/agents/workers/alert.manifest.yaml`、`src/aistock_agent/agents/workers/alert_deadline.py`、`src/aistock_agent/agents/workers/alert_input.py`、`src/aistock_agent/agents/workers/alert_replay.py`、`src/aistock_agent/agents/workers/alert_shadow.py`、`scripts/build_alert_replay_case.py`、`tests/unit/test_alert_d1.py`、`tests/unit/test_alert_deadline.py`、`tests/unit/test_alert_card_contract.py`。
- 平台联审路径：`src/aistock_agent/research/contracts/alert.py`、`src/aistock_agent/research/contracts/__init__.py`、`src/aistock_agent/api/routes.py`、`src/aistock_agent/memory/state/schema.py`、`src/aistock_agent/schemas/stock_trace.py`、`src/aistock_agent/iterate/adapters.py`、`src/aistock_agent/iterate/replay_runner.py`、`src/aistock_agent/iterate/replay_layer.py`、`src/aistock_agent/iterate/flag_gate.py`。回放共享文件只调整 alert 条目和评分缺失保护。
- `forbidden_paths`：`src/aistock_agent/research/`、`src/aistock_agent/graph/`、其他 worker、平台共享规范和工作台。若通用配置、类型契约或路由入参需要新增字段，先提对应平台变更。

## 当前调用和待确认的身份

- `alert.run` 是 Graph 注册入口，也承接个股溯源触发。非流式入口并行调用资讯、盘口、图谱，已有 Master 速览与详情逐侧异常降级。写入点包括按日缓存、scheduler 报告和 stock_trace 报告。stock_trace 分支已明确跳过按日缓存。
- `alert.stream` 服务于 `/briefing/alert`。描述性 SSE 和心跳独立发出，速览先发，之后合并详情并缓存、落库。异常或客户端断开时会取消并回收后台任务。当前两条入口均未见覆盖全部异步阶段的统一硬截止。
- 交互路由只传股票、周期等信息；个股溯源路由额外传 `trace_id` 和 `report_date`。这些字段不能证明事件 ID、事件版本或 PIT 截止时间。请确认哪些触发场景可提供权威事件 ID 和版本。无绑定事件的交互请求保留旧输出，影子记录缺失原因。不得把 symbol、请求 trace ID 或当前日期拼成权威事件 ID。
- 已绑定事件拟按规范使用 `alert:<event_id>:<analysis_version>`。父判断是可选的 `event:<id>`，经 `resolve_persisted_parents` 校验后由 `select_relation` 给出 `explain`。声明了父来源但无法读到合规判断时显式标 `parent_missing`。
- 基线证据：使用 h5-agent-venv 跑 alert 的 SSE、prompt、reasoning、非流式与 stock_trace 触发相关 7 个测试文件，共 **42 passed**。这是旧链回归基线。D1 的新增失败测试、影子和隔离回放仍待实施。

## 回放切片提案 · 方案 C

T14 确认采用 `stock_trace` 权威事件快照与旧 `alert` 当次工具返回相结合的方案。代码评审中的切片字段为 `window_before.alert_context`。

1. **有权威事件的运行**：以该事件对应触发修订的权威触发时点作为证据截止时间。选用同一事件、同一触发修订的冻结 `stock_trace` 快照，只纳入能证明在截止时点已可见的证据。旧 `alert` 当次实际使用的工具返回独立冻结，两臂共用同一份切片，不以快照内容冒充工具响应。
2. **没有权威事件的交互请求**：以本次分析启动时显式记录的时间作为证据截止时间。回放复用该时间、请求上下文和真实工具返回，事件 ID 和版本留空。该分支可验证兼容性和降级，是否纳入正式 D2 归因样本由平台确认。
3. **证据晚于截止时间或可见时间无法验证**：显式记录原因，从可用于确认主因的证据中排除。其余证据不足以确认时按契约降级。历史输入缺失时按缺失处理，不补入当前行情、缓存或事后检索结果。回放以工具名和调用参数匹配冻结返回，未命中的调用保持缺失。

### 最小输入与降级（T14 已确认）

- **归因回放必需**：`symbol`、有明确时区的 `data_cutoff`、实际留存且来源和可见时间可核验的证据。有权威事件时还必须按 `event_id` 和 `trigger_revision` 绑定该次事件快照。缺少可信截止时间、所需的事件绑定或可核验证据时，该案例只用于验证降级。
- **按调用冻结**：资讯、电报、行情、资金和图谱按旧链实际调用保存。未调用、调用失败和历史输入未留存分别记录。缺一路仍使用剩余合格证据，无法支持主因时输出 `status=insufficient`。
- **采集与归档位置**：两个 alert 入口从共同子 agent 的真实工具消息录入 `tool_name`、参数、返回值和结果状态。影子归档记录输入、通过时间校验的证据及未经校验的模型提案。内部调用可用加性的 `alert_event` 字段传入权威事件 ID、触发修订和分析版本，影子只读已有的对应 `stock_trace` 快照。旧的仅传股票代码、周期和 trace ID 的调用仍按无事件规则处理。

| 内容 | 来源及时间边界 |
|---|---|
| symbol、cycle、report_date、as_of、data_cutoff、event_id、trigger_revision、analysis_version、snapshot_id | 请求上下文和可选的事件快照绑定。保存明确时区，要求 `data_cutoff <= as_of`。身份绑定和输入来源缺失分别记录，无可验证截止时间时证据不足。 |
| trigger、transmission、exposure、repricing | 平台认可的事件链或个股异动快照，附来源 ID 和可见时间。只保留截止前可见环节，允许明确缺环。 |
| 资讯与电报 | `search_cls_news`、`tavily_finance_search` 在该次运行使用的冻结结果。保留查询参数、来源 URL、证据 ID、发布时间及获取时间。截止后或发布时间不可验证的资讯不得充当截至该时点的归因证据。 |
| 行情与资金 | `get_quote`、`get_capital_flow` 的冻结结果。保留证券、交易时点和数据时间，不混入触发后行情或未完成 bar。 |
| 概念与关系 | `get_concepts`、`get_graph_by_concept` 的冻结结果及版本，保留来源与可见时间。关系可用来提出传导假设，主因仍须有对应证据。 |
| 可选父判断 | 从持久化记录冻结读到的规范判断 ID 和 relation 所需字段。缺失按契约降级。 |

回放注册 `agent_id=alert`，专用入口为 `alert_replay.replay`。基线读取冻结旧报告。候选从原始冻结输入重跑证据时点过滤、提案校验与卡片降级，模型提案本身随运行归档冻结。回放不调用线上模型和数据工具、不读生产缓存、不落库、不写影子。用 `python scripts/build_alert_replay_case.py --archive <本地影子归档> --data-dir <切片目录>` 产片，产片前会验证冻结输入能复现归档的候选。D1 空案例应返回 `no_cases`，D2 在专用评分器接入前返回 `scorer_unsupported:alert_card`。

## 开发和验收

1. 首个失败测试 `tests/unit/test_alert_d1.py::test_alert_shadow_excludes_unanchored_primary_cause`。给定一个有证据的观察和一个无证据的主因，断言影子工件保留可核观察、拒绝无引用主因并标明降级，旧响应仍保持既有结构。当前入口不产出该影子工件，测试预期在工件断言处失败。
2. 在批准后的共享契约上接 manifest、`ATTRIBUTION_MODE` 与影子归档。沿 SSE 和非流式入口检查写者，只让经校验的判断进入候选工件。默认 off。影子模式保留原缓存、响应和持久化字段。
3. 新链候选从开始执行起共用 60 秒总硬截止。各并行子任务、速览和详情共用剩余预算。SSE 首屏目标仍是 3 秒内显示分析状态，速览完成即推送。截止时停止等待并取消未完成的候选任务。已有速览保留，能支持主因的可核验部分结果标 `partial`，剩余证据无法支持主因时标 `insufficient` 并留空主因。两种降级都记录超时原因。D1 影子模式只约束候选，旧链继续按现有方式返回。分别测正常、partial、insufficient、timeout、断开和 off 模式兼容，覆盖速览成功但详情失败。
4. D1 证据包括定向回归、无网络回放测试、影子归档测试和门控空案例输出。D2 证据包括至少 3 个真实冻结案例、人工 GT 签核、生产影子观察、服务器评测台双栏和 `flag_gate` exit 0。D3 需要全量灰度与回滚演练。D4 在确认旧 Graph、SSE、scheduler、个股溯源触发及缓存消费均已迁移后，按稳定期要求另提删除 PR。
5. 回滚仅恢复 alert 的 rollout。共享 `ATTRIBUTION_MODE` 若已被其他 worker 使用，使用平台支持的 alert 单 worker override，避免回滚影响其他 worker。

## 平台评审所需决定

1. D1：联审并合入已有的 `AlertCard` 实现。T14 已确认数据类型和状态字段。
2. D1：联审已实现的 `alert_context`、冻结产片、快照绑定和只读回放。现有仅有 trace ID 的调用不会自行绑定权威事件。
3. D2：明确 `AlertCard` 对应的评分器或适配方式，并确认无权威事件的案例能否作为正式 D2 样本。

T14 已确认 SSE 与非流式的新链候选均使用 60 秒总硬截止。该预算比个股情报推送转发的 90 秒调用方超时短 30 秒。候选硬截止从执行启动计时，证据截止仍按回放切片规则确定。
