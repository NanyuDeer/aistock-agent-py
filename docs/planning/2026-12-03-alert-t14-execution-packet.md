# T14 · alert D1 接入执行包

> 状态：🚧 进行中（T14 已确认按方案 C 提报，待平台评审 AlertCard 契约和回放切片）

## 目标和边界

- `packet_id: ALERT-D1-01`，负责人李俊良，探查基线 `3549283b`，档位 1 档-B。
- `objective`：同一份冻结证据可用于异动归因、影子对照和离线回放。某路证据缺失时保留其余可核结果，硬截止到达时返回有明确原因的降级结果。
- `contracts_consumed`：平台证据账本与已持久化父判断。 `contracts_produced`：拟采用规范 §5.6、§13 指定的 `AlertCard`，影子外层使用 `ShadowComparisonEnvelope`。§5.9.3 把 alert 的切片列在 `AttributionArtifact` 行下，请平台确认该行仅描述回放输入，或给出最终契约选型。当前代码库有 `AttributionArtifact`，未找到可导入的 `AlertCard`。
- 依赖平台 P0/P1/P1.1/P2/P2.1/P3；`AlertCard` 契约待平台确认，D2 还需明确对应评分器。worker 范围仅处理自己的 adapter、状态构造分支和切片读取。
- `allowed_files`（候选，评审后确认）：`src/aistock_agent/agents/workers/alert.py`、`src/aistock_agent/agents/workers/alert.manifest.yaml`、`src/aistock_agent/iterate/adapters.py`、`src/aistock_agent/iterate/replay_runner.py`、`src/aistock_agent/iterate/replay_layer.py`、`tests/unit/test_alert_d1.py`。共享回放文件仅改 alert 条目并经平台联审。
- `forbidden_paths`：`src/aistock_agent/research/`、`src/aistock_agent/graph/`、其他 worker、平台共享规范和工作台。若通用配置、类型契约或路由入参需要新增字段，先提对应平台变更。

## 当前调用和待确认的身份

- `alert.run` 是 Graph 注册入口，也承接个股溯源触发。非流式入口并行调用资讯、盘口、图谱，已有 Master 速览与详情逐侧异常降级。写入点包括按日缓存、scheduler 报告和 stock_trace 报告。stock_trace 分支已明确跳过按日缓存。
- `alert.stream` 服务于 `/briefing/alert`。描述性 SSE 和心跳独立发出，速览先发，之后合并详情并缓存、落库。异常或客户端断开时会取消并回收后台任务。当前两条入口均未见覆盖全部异步阶段的统一硬截止。
- 交互路由只传股票、周期等信息；个股溯源路由额外传 `trace_id` 和 `report_date`。这些字段不能证明事件 ID、事件版本或 PIT 截止时间。请确认哪些触发场景可提供权威事件 ID 和版本。无绑定事件的交互请求保留旧输出，影子记录缺失原因。不得把 symbol、请求 trace ID 或当前日期拼成权威事件 ID。
- 已绑定事件拟按规范使用 `alert:<event_id>:<analysis_version>`。父判断是可选的 `event:<id>`，经 `resolve_persisted_parents` 校验后由 `select_relation` 给出 `explain`。声明了父来源但无法读到合规判断时显式标 `parent_missing`。
- 基线证据：使用 h5-agent-venv 跑 alert 的 SSE、prompt、reasoning、非流式与 stock_trace 触发相关 7 个测试文件，共 **42 passed**。这是旧链回归基线。D1 的新增失败测试、影子和隔离回放仍待实施。

## 回放切片提案 · 方案 C

T14 确认采用 `stock_trace` 权威事件快照与旧 `alert` 当次工具返回相结合的方案。待平台批准字段和生产者，暂记 `slice_field: UNSPECIFIED`，拟用 `window_before.alert_context`。

1. **有权威事件的运行**：选用同一事件、同一触发修订且满足时间边界的冻结 `stock_trace` 快照，固定事件身份、版本和截止时间。快照提供已留存的事件事实，旧 `alert` 当次实际使用的工具返回作为独立记录。两臂使用同一份已冻结输入，不以快照内容冒充某次工具响应。
2. **没有权威事件的交互请求**：按该次已归档的请求上下文和真实工具返回回放，保留 symbol、cycle 和可验证的时间边界，事件 ID 和版本留空。该分支可验证兼容性和降级，是否纳入正式 D2 归因样本由平台确认。
3. **历史运行缺失输入**：缺失字段或无法验证时间的记录显式标注，按对应分支降级。不补入当前行情、缓存或事后检索结果。回放以工具名和调用参数匹配冻结返回，未命中的调用保持缺失。

| 内容 | 来源及时间边界 |
|---|---|
| symbol、cycle、report_date、as_of、data_cutoff、event_id、trigger_revision、analysis_version、snapshot_id | 请求上下文和可选的事件快照绑定。保存明确时区，要求 `data_cutoff <= as_of`。身份绑定和输入来源缺失分别记录，无可验证截止时间时证据不足。 |
| trigger、transmission、exposure、repricing | 平台认可的事件链或个股异动快照，附来源 ID 和可见时间。只保留截止前可见环节，允许明确缺环。 |
| 资讯与电报 | `search_cls_news`、`tavily_finance_search` 在该次运行使用的冻结结果。保留查询参数、来源 URL、证据 ID、发布时间及获取时间。截止后或发布时间不可验证的资讯不得充当截至该时点的归因证据。 |
| 行情与资金 | `get_quote`、`get_capital_flow` 的冻结结果。保留证券、交易时点和数据时间，不混入触发后行情或未完成 bar。 |
| 概念与关系 | `get_concepts`、`get_graph_by_concept` 的冻结结果及版本，保留来源与可见时间。关系可用来提出传导假设，主因仍须有对应证据。 |
| 可选父判断 | 从持久化记录冻结读到的规范判断 ID 和 relation 所需字段。缺失按契约降级。 |

拟注册 `agent_id=alert`，回放入口 `alert.run`，构造带 symbol、cycle、report_date 及冻结上下文的 state。工具命中只读切片，未命中返回显式缺失。覆盖 Tavily 的独立调用路径、Node API 直连以及在 worker 模块中已绑定的导入，关闭写库、生产缓存和影子归档。用 spy 检查 Node 和 Tavily 均无出网调用。只有 adapter、state 分支和切片隔离全部通过，才登记 `REPLAY_READY_AGENTS`。D1 空案例预期为 `no_cases`；真实产片方式随平台批准的字段落定。

## 开发和验收

1. 首个失败测试 `tests/unit/test_alert_d1.py::test_alert_shadow_excludes_unanchored_primary_cause`。给定一个有证据的观察和一个无证据的主因，断言影子工件保留可核观察、拒绝无引用主因并标明降级，旧响应仍保持既有结构。当前入口不产出该影子工件，测试预期在工件断言处失败。
2. 在批准后的共享契约上接 manifest、`ATTRIBUTION_MODE` 与影子归档。沿 SSE 和非流式入口检查写者，只让经校验的判断进入候选工件。默认 off。影子模式保留原缓存、响应和持久化字段。
3. 用同一个运行截止时间约束候选计算和等待。单路失败保留其余有效证据，后台任务在截止、异常或断开时回收。分别测正常、partial、insufficient、timeout、断开和 off 模式兼容，覆盖速览成功但详情失败。
4. D1 证据包括定向回归、无网络回放测试、影子归档测试和门控空案例输出。D2 证据包括至少 3 个真实冻结案例、人工 GT 签核、生产影子观察、服务器评测台双栏和 `flag_gate` exit 0。D3 需要全量灰度与回滚演练。D4 在确认旧 Graph、SSE、scheduler、个股溯源触发及缓存消费均已迁移后，按稳定期要求另提删除 PR。
5. 回滚仅恢复 alert 的 rollout。共享 `ATTRIBUTION_MODE` 若已被其他 worker 使用，使用平台支持的 alert 单 worker override，避免回滚影响其他 worker。

## 平台评审所需决定

1. 确认 `AlertCard` 是否为 alert 和 insight 共用的正式契约，补齐可导入的契约类型，并明确 alert 的归因评分使用哪个评分器。
2. 批准方案 C 的 `alert_context` 字段、生产者和时间边界，确认事件快照绑定规则、各入口记录工具返回的位置，以及无权威事件的案例能否作为正式 D2 样本。批准前保留 `slice_field: UNSPECIFIED`。
