# T15 stock_trace D1 接入执行包

> 状态：🚧 部分完成（已核对最新主线和正式入口；下一步为人工评审影子边界与冻结切片）

## 已完成

- ✅ 2026-12-05 核对 agent-py 主线 `0f42fcea`。`StockTraceConsumer` 从正式异步任务接收权威事件 ID、触发修订和分析版本，调用 `StockTraceWorker.analyze`。worker 读取对应 enriched 快照并做结构校验，consumer 完成正式结果写回、任务状态和 ACK。
- ✅ 2026-12-05 核对接入缺口。主线有 `StockTraceResult`、事件绑定快照以及结果验证器，T15 所需的 manifest、统一归因工件、影子归档和专属回放入口尚未齐备。现有个人工作区另有知识图谱实验及未提交改动，T15 在干净主线上独立开展。
- ✅ 2026-12-06 更新基线到 `56b1c91a`。对比上一基线，stock_trace worker、消费者、校验器、归因契约和回放相关代码无变更。
- ✅ 2026-12-06 复现旧链证据时间边界。构造三条发生于触发前、采集于触发后的公告，仅变更首次可见时间。现有 `_snapshot_at_trigger` 保留明确在触发前可见和可见时间缺失的两条，排除明确在触发后可见的一条。探针输出 `PIT probe retained: known_before, unknown_visibility`。
- ✅ 2026-12-06 个股溯源主线定向回归。运行 `python -m pytest -q -p no:cacheprovider tests/unit/test_stock_trace.py tests/unit/test_stock_trace_failure_detail.py tests/test_stock_trace_validator.py tests/unit/test_stock_trace_trigger_contract.py tests/integration/test_stock_trace_trigger.py`，输出 `49 passed in 9.67s`。

## 未完成

### 目标与范围

`packet_id: STOCK-TRACE-D1-01`。负责人李俊良，档位 1 档-B，基线 `56b1c91a`。以一个正式 Stock Trace job 验证，同一个事件和触发修订能从冻结快照生成可追溯的统一归因工件，并用该快照离线重放候选构造。继续由现有 consumer 管理正式结果与 ACK。

- `allowed_files` 候选：`src/aistock_agent/agents/workers/stock_trace.py`、`src/aistock_agent/agents/workers/stock_trace.manifest.yaml`、同目录 `stock_trace_attribution.py` 和 `stock_trace_replay.py`、`tests/unit/test_stock_trace_d1.py`、`scripts/build_stock_trace_replay_case.py`。
- 联审范围：若需在 worker 与现有写入边界间传递影子状态，只做加性改动并单独核查 `src/aistock_agent/consumers/stock_trace_consumer.py`；共享回放仅增 stock_trace 在 `iterate/adapters.py`、`iterate/replay_runner.py`、`iterate/replay_layer.py` 和就绪白名单中的条目。
- `forbidden_paths`：平台研究内核、其他 worker、生产配置、用户推送及前端，个人知识图谱实验不纳入此执行包。工作台和共享规范由平台更新。无需新增第三方依赖。
- 依赖既有 manifest/rollout、`AttributionArtifact`、`ShadowComparisonEnvelope`、Stock Trace 冻结快照 API 和结果验证器。

### 方案与切片提案

1. **在原 worker 接入影子。** 声明 `ATTRIBUTION_MODE`，默认 off。shadow 下用既有结果和该次实际快照构造一份 `AttributionArtifact` 对照候选并归档。不另调一次模型。候选不得修订旧链输出或影响正式写回。正式工件继续由现有 consumer 写入，影子只走归档写入点，重复 job 不生成第二份同版本影子。
2. **证据与降级。** 主因取已校验的主链候选，并从被冻结快照中核对证据 ID、原文、来源级别、时间窗及截止前可见性。只有行情触发或时点不明的内容时按 `insufficient` 降级。已确认且证据成立映射 `ok`，有证据但仍是待验证假设映射 `partial`。保持一个影子工件，候选超时或归档失败独立留痕。建议 T15 影子总硬截止沿用已验证的 60 秒预算，默认不改变正式 worker 的调用期限。
3. **身份和血缘。** `event_id + trigger_revision + analysis_version` 识别一次逻辑归因，`snapshot_id` 固定本次输入。影子工件用稳定 ID 标识该次结果。缺少已持久化父判断时保留真实状态，不从同股同日或相似事件臆造 parent；正式落库字段变更先明确写者及消费方。
4. **冻结切片。** `slice_field: UNSPECIFIED`。建议批准 `window_before.stock_trace_context`，承载该次实际使用的 `StockTraceSnapshot`、权威三元组、快照 ID、`data_cutoff=trigger_event.triggered_at`、实际交给构造或校验的模型提案或结果，以及冻结的旧链对照。事件链使用既有六阶段结构，触发、传导、暴露、重定价均保持原来源引用。电报或新闻若已经作为实际输入随 source records 入档则原样复用，缺失就走显式降级。archive 可留实际输入，回放归因阶段只读经时点筛选的证据。
5. **无副作用回放。** 复用现有确定性校验重跑候选构造，冻结时的模型提案用于输入，旧报告取冻结对照。回放不得访问网络、模型、生产缓存或落库，也不得写影子。完成 adapter、state 和切片读取，并通过隔离测试后才能登记回放就绪。D2 评分和案例签核单独验收。

### 待人工签核

- **功能负责人**确认复用当次已校验结果和实际输入，影子 60 秒从独立候选处理开始计时。正式结果写回、任务状态和 ACK 继续走现行路径。
- **平台 owner**确认规范 §5.9.3 待定义的 `window_before.stock_trace_context`、三个共享回放入口及回放白名单。拟在影子边界交叉校验任务、快照外层和内嵌触发事件的事件 ID 与修订号，并核对结果里的事件 ID、快照 ID、分析版本。输入缺关键字段或标识不一致时跳过候选并留痕。
- **平台 owner**确认稳定工件 ID 及证据不足时的表达。拟以事件 ID、触发修订、分析版本生成 ID，快照 ID 单独记录血缘。`AttributionArtifact.primary_cause` 要求非空，需要裁决使用明确的“证据不足”状态文案，还是保留降级记录并省略候选工件。首次可见时间缺失且无其他可靠的时点证明时，不得作为影子主因证据。
- **生产和 D2**的生产影子运行、归档评测台验收和案例 GT 人工签核单独留证。

### 首个失败测试及验收

- `tests/unit/test_stock_trace_d1.py::test_stock_trace_shadow_excludes_post_cutoff_primary_evidence`：给定发生在截止前、首次可见时间却晚于截止的来源，影子应拒绝把它用作主因证据，返回不足状态或保留其他可核验结果。兼容断言为既有消费者仍按原契约写回。
- 再验正常与部分证据、错 revision/snapshot、重复任务、影子异常和超时、off 默认行为，以及冻结回放没有副作用。运行定向 pytest、Ruff 和 mypy。空案例门控应返回 `no_cases`。
- D2 要求至少三份不同事件的冻结案例、人工审核 GT、生产影子及双栏和 `flag_gate` 通过。合并前征求平台对共享回放、工件 ID 和状态表的联审。
- 回滚将 stock_trace 的 capability override 设为 off，避免影响同属归因能力的其他 worker。旧链调用方包括 Redis Consumer 及既有触发设施。旧链删除须满足团队 D4 条件。
