# T15 stock_trace D1 接入执行包

> 状态：🚧 部分完成（D1 代码及真实任务本地回放已验证；待生产影子验证与 D2）

## 已完成

- ✅ 2026-12-05 核对 agent-py 主线 `0f42fcea`。`StockTraceConsumer` 从正式异步任务接收权威事件 ID、触发修订和分析版本，调用 `StockTraceWorker.analyze`。worker 读取对应 enriched 快照并做结构校验，consumer 完成正式结果写回、任务状态和 ACK。
- ✅ 2026-12-05 核对接入缺口。主线有 `StockTraceResult`、事件绑定快照以及结果验证器，T15 所需的 manifest、统一归因工件、影子归档和专属回放入口尚未齐备。现有个人工作区另有知识图谱实验及未提交改动，T15 在干净主线上独立开展。
- ✅ 2026-12-06 更新基线到 `56b1c91a`。对比上一基线，stock_trace worker、消费者、校验器、归因契约和回放相关代码无变更。
- ✅ 2026-12-06 复现旧链证据时间边界。构造三条发生于触发前、采集于触发后的公告，仅变更首次可见时间。现有 `_snapshot_at_trigger` 保留明确在触发前可见和可见时间缺失的两条，排除明确在触发后可见的一条。探针输出 `PIT probe retained: known_before, unknown_visibility`。
- ✅ 2026-12-06 个股溯源主线定向回归。运行 `python -m pytest -q -p no:cacheprovider tests/unit/test_stock_trace.py tests/unit/test_stock_trace_failure_detail.py tests/test_stock_trace_validator.py tests/unit/test_stock_trace_trigger_contract.py tests/integration/test_stock_trace_trigger.py`，输出 `49 passed in 9.67s`。

- ✅ 2026-12-07 完成 worker 影子归因、按任务身份原子去重、评测台归档、专用离线回放和本地归档产片。定向 pytest 输出 `122 passed in 11.97s`，Ruff 全库通过，mypy 输出 `Success: no issues found in 400 source files`。
- ✅ 2026-12-07 核对空案例门禁输出 `no_cases`，退出码为 2。全量单测首次在原工作区运行报告 `6047 passed, 1 skipped, 7 failed`，七项失败分别涉及沙箱文件写入和子进程 Git 配置，使用本次代码在临时副本重跑七项通过。文档检查仍有原工作区已有的 10 项问题。

- ✅ 2026-12-08 使用一条已完成的生产任务重建冻结输入并在本机回放。旧链为假设，T15 因关键材料未通过触发时点校验输出 `insufficient`。两路回放与归档一致，统一评测台本地双栏可见，重复处理仅保留一个归档。该样本验证时间边界与降级，生产影子与 D2 人工签核仍待验收。

## 未完成

### 目标与范围

`packet_id: STOCK-TRACE-D1-01`。负责人李俊良，档位 1 档-B，基线 `56b1c91a`。以一个正式 Stock Trace job 验证，同一个事件和触发修订能从冻结快照生成可追溯的统一归因工件，并用该快照离线重放候选构造。继续由现有 consumer 管理正式结果与 ACK。

- `allowed_files` 候选：`src/aistock_agent/agents/workers/stock_trace.py`、`src/aistock_agent/agents/workers/stock_trace.manifest.yaml`、同目录 `stock_trace_attribution.py`、`stock_trace_shadow.py` 和 `stock_trace_replay.py`、`tests/unit/test_stock_trace_d1.py`、`scripts/build_stock_trace_replay_case.py`。
- 联审范围：若需在 worker 与现有写入边界间传递影子状态，只做加性改动并单独核查 `src/aistock_agent/consumers/stock_trace_consumer.py`；共享回放仅增 stock_trace 在 `iterate/adapters.py`、`iterate/replay_runner.py`、`iterate/replay_layer.py` 和就绪白名单中的条目。
- `forbidden_paths`：平台研究内核、其他 worker、生产配置、用户推送及前端，个人知识图谱实验不纳入此执行包。工作台和共享规范由平台更新。无需新增第三方依赖。
- 手工产片使用 `python scripts/build_stock_trace_replay_case.py --archive <本地归档 JSON> --data-dir <案例目录>`，输入是 `stock_trace` 双栏影子归档。
- 依赖既有 manifest/rollout、`AttributionArtifact`、`ShadowComparisonEnvelope`、Stock Trace 冻结快照 API 和结果验证器。

### 方案与切片提案

1. **在原 worker 接入影子。** 声明 `ATTRIBUTION_MODE`，默认 off。shadow 下用既有结果和该次实际快照构造一份 `AttributionArtifact` 对照候选并归档。不另调一次模型。候选不得修订旧链输出或影响正式写回。正式工件继续由现有 consumer 写入，影子只走归档写入点，重复 job 不生成第二份同版本影子。
2. **证据与降级。** 主因取已校验的主链候选，并从被冻结快照中核对证据 ID、原文、来源级别、时间窗及截止前可见性。只有行情触发或时点不明的内容时按 `insufficient` 降级。已确认且证据成立映射 `ok`，有证据但仍是待验证假设映射 `partial`。保持一个影子工件，候选超时或归档失败独立留痕。建议 T15 影子总硬截止沿用已验证的 60 秒预算，默认不改变正式 worker 的调用期限。
3. **身份和血缘。** `event_id + trigger_revision + analysis_version` 识别一次逻辑归因，`snapshot_id` 固定本次输入。影子工件用稳定 ID 标识该次结果。缺少已持久化父判断时保留真实状态，不从同股同日或相似事件臆造 parent；正式落库字段变更先明确写者及消费方。
4. **冻结切片。** `slice_field: window_before.stock_trace_context`，承载该次实际使用的 `StockTraceSnapshot`、权威三元组、快照 ID、`data_cutoff=trigger_event.triggered_at`、当次已校验的分析结果，以及冻结的旧链对照。事件链使用既有六阶段结构，触发、传导、暴露、重定价均保持原来源引用。电报或新闻若已经作为实际输入随 source records 入档则原样复用，缺失就走显式降级。archive 可留实际输入，回放归因阶段只读经时点筛选的证据。
5. **无副作用回放。** 复用现有确定性校验重跑候选构造，冻结时的已校验分析结果用于输入，旧报告取冻结对照。回放不得访问网络、模型、生产缓存或落库，也不得写影子。完成 adapter、state 和切片读取，并通过隔离测试后才能登记回放就绪。D2 评分和案例签核单独验收。

### 功能负责人确认

- ✅ 2026-12-07 李俊良在 T15 对话中逐项确认以下七项功能口径。
  1. 离线回放使用同一次任务的冻结快照、已校验结果和旧链输出，重跑证据筛选、主因校验和归因工件生成。
  2. 证据截止为异动触发时点。只有能证明在截止时已经可见的材料才可支持主因。
  3. 冻结任务身份、当次实际快照、当次已校验结果和旧链对照。快照保留证据及其时间信息，切片记录证据截止。
  4. 校验后缺乏主因证据时生成 `insufficient` 工件，写明缺失的证据。
  5. 事件 ID、触发修订号与分析版本共同决定稳定工件 ID。快照 ID 单独记录。同一任务身份出现快照冲突时留痕、跳过本次处理并保留原归档。
  6. 影子默认关闭，开启时独立计时 60 秒。正式结果写回、任务状态和 ACK 走现有路径。影子超时与归档失败各自留痕。
  7. 功能侧提案使用 `window_before.stock_trace_context`。切片缺字段或任务身份不匹配时停止该案例并记录原因。

### 待人工签核

- ✅ 2026-12-07 李俊良在 T15 对话中确认已获平台授权。按已确认的字段、接线、稳定工件 ID 和证据不足表达进入 D1 实现。
- **生产和 D2**待用真实正式任务核对双栏归档与回放。至少三份不同权威事件的冻结案例需要人工签核 GT，并通过门禁。


### 首个失败测试及验收

- `tests/unit/test_stock_trace_d1.py::test_stock_trace_shadow_excludes_post_cutoff_primary_evidence`：给定发生在截止前、首次可见时间却晚于截止的来源，影子应拒绝把它用作主因证据，返回不足状态或保留其他可核验结果。兼容断言为既有消费者仍按原契约写回。
- 再验正常与部分证据、错 revision/snapshot、重复任务、影子异常和超时、off 默认行为，以及冻结回放没有副作用。运行定向 pytest、Ruff 和 mypy。空案例门控应返回 `no_cases`。
- D2 要求至少三份不同事件的冻结案例、人工审核 GT、生产影子及双栏和 `flag_gate` 通过。合并前征求平台对共享回放、工件 ID 和状态表的联审。
- 回滚将 stock_trace 的 capability override 设为 off，避免影响同属归因能力的其他 worker。旧链调用方包括 Redis Consumer 及既有触发设施。旧链删除须满足团队 D4 条件。
