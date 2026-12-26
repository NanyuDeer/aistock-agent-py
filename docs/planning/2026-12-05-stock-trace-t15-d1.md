# T15 stock_trace D1 接入执行包

> 状态：🚧 部分完成（D1 已合并，生产影子已跑通，D2 本地门禁通过，待合并部署和生产复核）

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

### D1 人工确认记录

- ✅ 2026-12-07 李俊良在 T15 对话中确认已获平台授权。按已确认的字段、接线、稳定工件 ID 和证据不足表达进入 D1 实现。
- 生产归档、签核和门禁结果见下方 D2 验收进度。


### 首个失败测试及验收

- `tests/unit/test_stock_trace_d1.py::test_stock_trace_shadow_excludes_post_cutoff_primary_evidence`：给定发生在截止前、首次可见时间却晚于截止的来源，影子应拒绝把它用作主因证据，返回不足状态或保留其他可核验结果。兼容断言为既有消费者仍按原契约写回。
- 再验正常与部分证据、错 revision/snapshot、重复任务、影子异常和超时、off 默认行为，以及冻结回放没有副作用。运行定向 pytest、Ruff 和 mypy。空案例门控应返回 `no_cases`。
- D2 要求至少三份不同事件的冻结案例、人工审核 GT、生产影子及双栏和 `flag_gate` 通过。合并前征求平台对共享回放、工件 ID 和状态表的联审。
- 回滚将 stock_trace 的 capability override 设为 off，避免影响同属归因能力的其他 worker。旧链调用方包括 Redis Consumer 及既有触发设施。旧链删除须满足团队 D4 条件。

## D2 验收进度

> 状态：🚧 进行中（2026-12-26，三例签核及本地门禁已通过，待生产复核）

### 已完成

- ✅ D1 [PR #256](https://github.com/NanyuDeer/aistock-agent-py/pull/256) 已合并。12 月 25 日在生产评测台核对了 31 份 `stock_trace` 双栏归档。下列三个不同事件均已冻结并由功能负责人签核。
- ✅ 12 月 26 日在主线 `114d8ea1` 上复跑 [PR #279](https://github.com/NanyuDeer/aistock-agent-py/pull/279) 的 D2 候选。海正生材按盘中指数行情时间取证，保留科创板整体走弱的假设，五条证据与签核一致。果麦文化和源杰科技均判为证据不足，主因证据列表为空。

| 生产事件 | 签核预期 | 旧链得分 | D2 候选得分 |
|---|---|---:|---:|
| 海正生材 688203 | partial | 1 | 1 |
| 果麦文化 301052 | insufficient | 1 | 1 |
| 源杰科技 688498 | insufficient | 0 | 1 |

- ✅ 12 月 26 日 15:43 本地 `flag_gate` 使用 `attribution_mode` 的 off 和 shadow 两臂运行，退出码 0，`safe_to_enable=true`，旧链均分 0.666667，候选均分 1.0，无退化案例。原始归档、签核及门禁输出保存在本地验收目录。
- ✅ 12 月 26 日核对生产正式链路。切换后 184 条已完成任务均有有效报告，3 条写回失败进入死信队列。登录 H5 后确认海正生材和北鼎股份的列表与异动详情可读。

### 待完成

- PR #279 的 CI 已通过，待平台联审、合并和部署。部署后核对首条自然任务的 v2 影子归档、正式写回和评测台双栏，补齐至少 3 个交易日的生产影子证据。上述三例来自同一交易日。

### 前期准备记录

> 2026-12-09 的准备记录，最新进度见上方。

- ✅ 确认 D1 PR #256 已合并，合并提交 `1d42cc1d`。D2 本地分支基于 `ceb3ca91`。
- ✅ 历史真实样本的本地切片可供评审时间边界。因缺少签核 GT 文件，`flag_gate` 以 `case_unavailable` 退出，退出码 2。该记录只证明本地回放与缺 GT 的拒绝行为。
- 准备门禁联审。现有 `stock_trace` 走通用归因评分，人工签核已检查。建议由该 profile 独立检查至少三个不同权威事件、任务与快照绑定、证据引用及触发时点，同时保留对两臂全零分的拦截。由功能负责人和平台确认如何评分预期为 `insufficient` 的案例。
- 生产负责人只开启 `stock_trace` 影子后，核对第一条正式任务的运行标识、快照、归档以及 8899 双栏。2026-12-11 10:08（北京时间）只读核验确认，生产隧道和 8899 可访问，12 月 8 至 11 日没有 stock_trace 归档，评测台也无该项。PR #256 合并后 53 条分析任务处于 published、0 条 completed，最近完成于 11 月 27 日 15:14。Redis stock-trace-workers 组 lag 为 491、pending 为 0、死信流长度为 0。应先核对消费进程和 Redis 配置，再用首条新任务验证影子。SSH 命令认证未通过，部署版本及实际影子开关仍未核实。
- 从生产影子选择至少三个不同事件。优先覆盖证据充分、仅能支持假设、以及晚到证据导致降级。人工签核每例的预期状态、可接受主因和证据 ID，再跑两路门禁并留存结果。

### 只恢复新任务

- 已完成一条历史任务的单次归因试跑。用户随后决定暂停历史补跑。常驻消费者配置和生产影子核验见本节末尾及上方验收进度。
- 切换前核对发布端 Redis DB 9、生产版本、现有消费者开关和现有队列。记录切换时点和 Stream 尾部消息 ID。在 DB 9 以该精确 ID 创建新消费组，保留原组及其进度。现有消费者在组不存在时会以 `0` 创建组，因此必须先创建并核对新组，再开启消费者。
- 将常驻消费者配置为发布端 Redis URL 和新组。切换期间将 `STOCK_TRACE_DLQ_RETENTION_SECONDS` 设为 `0`，保留现有死信。历史任务保持原状态。暂停期间暂停历史任务手动重投。该恢复口径按 Redis 入队位置生效。若旧异动在切换后重新入队，仍需首次触发时点过滤。
- 验收新任务的完成状态、正式结果和 8899 影子归档。出现异常先关闭消费者，保留新旧消费组进度与队列记录。
- ✅ 2026-12-15 20:56（北京时间）核验恢复切换。生产常驻消费者启用并接入 DB 9 的 stock-trace-workers-live-20261215，切换位置 1797318303977-0。新组有 1 个活跃消费者、0 条待确认消息。旧组仍有 566 条积压，消费位置未移动。切换后尚无新分析任务入队，首条新任务的正式写回与影子双栏待验。
