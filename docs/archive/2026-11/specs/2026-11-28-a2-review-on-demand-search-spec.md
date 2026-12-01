# A2 执行 Spec：review 按需搜索（单次生成 → 研究循环 + 证据账本）

> 日期：2026-11-28
> 状态：**已定稿（决策 1 = B 全 ReAct；决策 2/3/4 取推荐值）；2026-11-28 已按 TDD 执行完毕**（执行记录见 §7）
> 依据：北极星 north-star §1.1/§3.1（按需搜索 + 证据账本）+ 总纲 §7.10（研究循环）+ gap-inventory A2
> 前置：目录迁移已完成（review 在 `agents/workers/review.py`，搜索工具在 advisor 组）

---

## 0. 目标（北极星原话）

> §1.1「如果是一个资深分析师，他确实会提前收集好新闻，但如果在分析过程中，发现还有需要找的资料，或者需要确认的信息，会根据自己的需要去网上搜索相应的关键词，拿到问题的答案，从而继续分析或矫正思路。」

现状 review 是「单次 `llm.ainvoke` 一口气生成完整 MarketTraceResult」，**分析过程中没有「搜索」这个动作**，只能靠预置 snapshot。本 spec 把「按需搜索」接进 review，实现「发现缺口 → 搜索 → 继续分析或矫正思路」。

## 1. 现状（已探查确认）

- `review.py::_generate_validated_trace`：`llm.ainvoke(messages)` 单次生成完整 MarketTraceResult，失败重试一次。
- review **无任何工具**（`create_react_agent` 计数 = 0），是唯一没有搜索能力的深度 worker。
- 搜索工具已存在于 `advisor` 工具组（tavily_finance_search / search_cls_news / get_cls_news）。
- 现有 `_enhance_trace_v4`（debate_gate → judgment_writer → risk_override）是「生成后增强」，非「生成中迭代」。
- 证据账本**不存在**——北极星 §3.1 要求的「检索结果进证据账本 append-only」目前无载体。

## 2. 改造方案（核心）

把 review 的「单次生成」改成「研究循环」，最小形态：

```
快照 → 立假设 → 【搜索补证】→ 反证 → 单写者裁决
              ↑          ↓
              └── 发现缺口就再搜（预算内）
```

本 spec **只做「搜索补证」这一环**，不碰「反证/裁决」（P0 已做 debate_gate/judgment_writer）。

## 3. 关键决策（需用户拍板，含推荐值）

### 决策 1：搜索接入方式（三选一）

| 方案 | 做法 | 优点 | 缺点 |
|---|---|---|---|
| A 预搜索 | 生成前先 ReAct 搜索补证据，再单次生成 | 改动最小，现有 prompt/校验复用 | 搜索与生成分离，非「分析中搜索」 |
| B 全 ReAct（推荐） | 彻底改成多轮 ReAct，LLM 边搜边构建结论 | 完全符合北极星「分析过程中搜索」 | 改动大，复杂 JSON 分步构建对 LLM 要求高 |
| C 两段式 | 生成初稿 → 识别缺口 → 搜索 → 带证据修正 | 折中，符合「搜索后矫正思路」 | 中等改动，「修正」沾边 A1 回改 |

**已定 B（全 ReAct）**：北极星 §1.1 原话就是「分析过程中」搜索。把 review 的「单次生成复杂 JSON」改成「多轮逐步构建」：`立假设 → 逐轮搜索+补证（预算内）→ 汇总裁决`，这正是总纲 §7.10 研究循环的目标形态。实现要点：
- 用 `create_react_agent` + `advisor` 工具组替换 `llm.ainvoke`；
- 「汇总裁决」节点兜底：循环结束后仍产出完整 MarketTraceResult（schema 不变），复用现有 `validate_trace_against_snapshot`；
- 证据账本在循环中 append-only，供汇总裁决引用。

### 决策 2：证据账本放哪

- **推荐：本次 run 内短账本**（AgentState 加 `evidence_ledger` 字段，append-only，存 query/结果/来源/时间）。
- 不做跨 run 持久化（那是层 4 记忆 FACT 的事，留到 gap-inventory C7 讨论）。
- 时间边界：搜索结果带 `published_at`，晚于 `as_of` 的不得入账（北极星 §3.1）。

### 决策 3：预算与停止条件（防无限循环，Reflection 教训）

- **推荐**：搜索 ≤ 3 次 / run，总轮次 ≤ 6，去重（同 query 不重复搜），条数上限 + 截断。
- 停止：预算耗尽 或 LLM 判定证据充分（sufficiency）→ 进入裁决。

### 决策 4：搜索工具组

- **推荐**：复用 `advisor` 工具组（已含 tavily/news，不新增工具、不改 registry）。
- 工具结果必须带 provenance（来源/时间），否则证据账本无意义（对应 gap-inventory C9）。

## 4. 验收标准

1. review 在 feature flag（如 `review_on_demand_search`，默认 false）开启时，能按需搜索并把结果写进 `evidence_ledger`（append-only）。
2. 证据账本可审计：每条含 query / 结果摘要 / 来源 / 时间。
3. 预算内不无限循环（搜索 ≤3、总轮次 ≤6）。
4. 时间边界：晚于 as_of 的搜索结果不入账。
5. 零回归：flag 关闭时走旧链路（单次 ainvoke），测试全绿。

## 5. 风险与回滚

- 复杂 JSON 分步构建不稳 → 方案 B 需「汇总裁决」节点兜底（最终仍产出完整 MarketTraceResult）。
- 搜索污染证据（编造/越界）→ 证据账本 + provenance + 时间边界三道护栏。
- 回滚：flag 关掉即回旧链路。

## 6. 不动的部分

- `debate_gate` / `judgment_writer` / `risk_override`（P0 已做，本 spec 不动）。
- A1 回改（发现矛盾 → 局部改上游假设）——**下一步 spec**，依赖本 spec 拆出的循环结构。
- brain_v4（已实体化，不再引用）、工具 registry（复用 advisor 组）。

---

## 7. 执行记录（2026-11-28，TDD；§7.5 为同日两轮加固）

### 7.1 落地位置

| 文件 | 内容 |
|---|---|
| `src/aistock_agent/research/on_demand_search.py`（新增） | `EvidenceEntry` / `EvidenceLedger`（append-only、去重、严格 PIT 时间边界、截断）、`SearchBudget`（搜索 ≤3、轮次 ≤6）、`wrap_evidence_tool`（预算+去重+入账三护栏）、`WrapUpNudgeMiddleware`（软提示收尾）、`run_research_loop`（create_agent + ModelCallLimit 硬终止 + 兜底小结） |
| `src/aistock_agent/agents/workers/review.py` | `_run_review_research`（研究阶段）、`_generate_trace_entry`（两入口共用的分支点：flag off 单次链路 / flag on 研究+汇总裁决）、`run`/`run_review` 改用它 |
| `src/aistock_agent/config.py` | `review_on_demand_search: bool = False` |
| `src/aistock_agent/prompts/workers/review.py` | `REVIEW_RESEARCH_PROMPT`（研究阶段，只产研究小结）、`REVIEW_SYNTHESIS_MEMO_TEMPLATE`（汇总裁决输入） |
| `src/aistock_agent/memory/state/schema.py` | `AgentState.evidence_ledger`（NotRequired） |
| `tests/unit/test_review_on_demand_search.py`（新增） | 19 条：flag 默认值、账本、预算、研究循环（含真实 ReAct 图端到端）、review 分支、run() 回传 |

### 7.2 执行中定下的两个边界（原 spec 未写死）

1. **检索结果不改写冻结快照 sources**：`MarketTraceResult.evidence_ids` 只能引用
   `snapshot.sources` 的 key（`validate_trace_against_snapshot` 硬约束）。若把搜索结果
   塞进 sources，等于让搜索污染事实源、破坏「冻结事实 + 可回放」。故检索以「研究小结
   + 账本」进入汇总裁决的推理输入（影响主因/置信度/未解问题/论证），但**不作为
   source_id 被引用**。要让检索证据可被引用，需要先定「source 注册契约」→ 留给下一步。
2. **研究阶段只用 advisor 组里的检索/资讯工具**（`tavily_finance_search` /
   `search_cls_news` / `get_cls_news`），不含 `get_quote`/`get_capital_flow` 等行情工具：
   行情事实已冻结在快照里，实时再查会拿到与冻结事实不一致的数字。未新增工具、未改
   registry。

### 7.3 两轮已知限制（已于同日加固，见 §7.5）

初版的两条限制如实记录如下（保留原文，便于对照「当时为什么不够」）：

- **时间边界是启发式**：搜索 provider 契约（`_Hit`）不带 `published_date`，工具返回
  的又是格式化文本，只能从标题/正文正则抽日期（ISO / 中文 / 斜杠三种写法）。抽到日期
  且晚于 `as_of`（= `snapshot.captured_at` 的上海自然日）的结果会被剔除并计入
  `excluded_future`；**抽不到日期的结果无法判定，按「无发布时间」入账**
  （`sources[].published_at = null`，审计可见）。要硬保证，得让 provider 透传
  `published_date`——属搜索层改造，不在本 spec 范围。
- **轮次上限靠 `recursion_limit`（2*6+1）**：LangGraph 抛 `GraphRecursionError` 时
  捕获并用「已产出的最后一段 AI 文本」交给汇总裁决，不整份降级。

### 7.4 验证输出

- 新增测试 19 条全绿（含真实 `create_react_agent` 图跑通「模型 → 包装工具 → 入账」）。
- review 相关单测 + 分层测试 116 条全绿；`tests/integration/test_review_agent.py` 49 条全绿。
- **全量单测 4831 passed, 1 skipped**（flag 关闭路径零回归）。
- `ruff check` 新文件全绿（`review.py` 的 I001 import 排序为改造前既有问题，未顺手改以免
  产生无关 diff）。

### 7.5 同日加固：两条限制的修复（2026-11-28 晚）

用户决定：**先搜主流方案再改，以北极星原话为原则**。两个口径由用户拍板：
① 时间边界取**严格 PIT**（无发布时间即不入账）；② 轮次收尾取 **A+B 组合**（软提示 + 框架硬终止）。

#### 限制 1（时间边界）—— 从「猜正文日期」改为「请求层带 as-of 上界 + 结果自带发布时间」

主流依据：Tavily 官方 API（`published_date` / `start_date` / `end_date` /
`filter_by_published_date`）、HINDCAST（把模型钉在 t0，只允许读 t0 前发布的帖子）、
DatedGPT（训练数据按年切死防前视偏差）、Hermes BackSearch（`as_of` 只返回该日期前
被爬取的文档）。核心共识：**时间边界必须是请求层的硬约束，不是事后的启发式**。

落地：

| 层 | 改动 |
|---|---|
| `tools/data/search_service.py` | `_Hit` 加 `published_at: datetime \| None`；`SearchProvider` 协议与 `search_query` 支持 `end_date` / `filter_by_published_date`（**只在明确要求时下推**，既有调用逐字不变） |
| `tools/data/tavily.py` | 新增 `_parse_published_date`（ISO 8601 / RFC 2822）；provider 在要求时发 `include_published_date` + `end_date` + `filter_by_published_date`；`TavilyService.search` 结果每条带 `published_at`（ISO 字符串，JSON 安全） |
| `tools/data/search_providers.py` | doubao / anysearch 接受但忽略窗口参数（无发布时间 → 其 hits 严格 PIT 下不入账，不会静默泄漏） |
| `tools/search_tools.py` | 新增**非工具**能力函数 `search_finance_news(...)`（结构化检索，as-of 窗口下推）；`tavily_finance_search` 改为它的文本外壳，输出带 `[发布时间]` 前缀 |
| `research/on_demand_search.py` | 严格 PIT 入账：`published_at is None` → `excluded_undated`；`published_at > as_of` → `excluded_future`（精确到时刻）；空结果时把「剔除原因」写进 summary/note，避免被误读成「没搜到」 |
| `review.py::_run_review_research` | Tavily 通道注入 `end_date=as_of 上海自然日` + `filter_by_published_date=True` |

**顺带修掉的真问题**：`tavily-python` 的 `days` 默认 3 且只对 `topic=news` 生效，
即「从**今天**往前 3 天」。补跑/回放历史日期（如 11-28 补跑 7-17 复盘）时拿回的
全是 as_of 之后的新闻——现在由 `end_date` 校正上界。

#### 限制 2（轮次收尾）—— 从「异常兜底」改为「软提示 + 框架硬终止 + 兜底小结」

主流依据：`langchain.agents.create_agent` 的中间件（`ModelCallLimitMiddleware`
`exit_behavior="end"`：到点跳 END 并注入提示，不抛异常）、LangGraph `RemainingSteps`
（官方 how-to「达到递归限制前返回状态」）。

落地（A+B 组合，用户确认）：

1. **软提示** `WrapUpNudgeMiddleware`（`AgentMiddleware.before_model`）：接近上限时
   注入一次「请立刻输出研究小结，不要再调用任何工具」（幂等，只注入一次）；
2. **硬终止** `ModelCallLimitMiddleware(run_limit=max_rounds, exit_behavior="end")`：
   到点由框架正常结束，不依赖模型是否听劝；
3. **兜底小结** `_fallback_memo`：被切断且没有小结时，再跑一次**不绑工具**的调用，
   用账本换回 300 字小结；
4. `recursion_limit` 退为最后保险，且**修正了它的口径**：挂中间件后一回合占 3 个
   超步（hook 节点 + 模型 + 工具），原 `2*rounds+1` 实测会在第 4 轮就抛
   `GraphRecursionError`、抢在中间件之前切断、软提示根本来不及生效 →
   改为 `3*rounds+4`。

#### 验证

- `tests/unit/test_search_published_at.py`（新增 5 条）：窗口参数透传、
  `published_date` 解析（ISO/RFC2822/纯日期）、默认调用逐字不变、工具文本带时间；
- `tests/unit/test_review_on_demand_search.py` 扩到 **27 条**：严格 PIT（无日期剔除、
  同日收盘后剔除、财联社 `[time]` 契约解析）、中间件装配、软提示幂等、
  **真实图停止契约**（3 轮循环 + 兜底 = 4 次模型调用，证明不是被 recursion_limit 掐断）；
- 搜索层全量（contract/metrics/providers/service/tools/cache/tavily）37 条全绿；
- review 相关 + 架构分层 + 集成 201 条全绿。

### 7.6 第二轮加固：把「仍留着的 4 条」也修掉（2026-11-28 夜）

用户要求：**先搜主流方案再改，以北极星原话为原则**。四条限制逐条查了业界做法后全部落地：

#### ① 只标到「天」的时间 → 按当日结束取 knowledge time

依据：PIT/双时间戳（valid time vs knowledge time）体系——精度不足时只能取该粒度的
**上界**，否则等于假装"当天 00:00 就拿得到"（thequant.space PIT 架构指南、hikmah 的
look-ahead 清单、DatedGPT）。

改动：`on_demand_search.extract_published_at` 的纯日期分支 → 当日 `23:59:59`（上海）。
后果（已写进测试）：as_of 落在当天的检索会丢掉这类结果——这正是"无法证明早于 as_of"。
`news_tools.normalize_news_time` 同口径。

#### ② 备用 provider 无发布时间 → 能力感知路由，而不是静默全丢

依据：capability-aware routing（不具备某能力的后端不参与该约束的请求）。

改动：`SearchProvider.supports_publish_time`（Tavily=True，doubao/anysearch=False 并注明
"未核实到字段"）；`search_query` 在带 as-of 窗口时跳过不具备能力的 provider，并把
`(provider, "skipped_no_publish_time_capability")` 写进 `provider_errors`——
不再"打一次调用换一份不可用证据"，也不让 failover 假装成功。不带窗口时顺序行为不变。

#### ③ 财联社时间靠解析自有文本 → 时间在源头归一

查证：`aistock-api` 的 `NewsController` 里既有 10 位 epoch 也有毫秒写法（`'时间': item.time`
原样透出），下游按文本猜必然脆。

改动：`news_tools.normalize_news_time`（epoch 秒/毫秒、ISO、`YYYY-MM-DD HH:MM[:SS]`、
斜杠分隔、纯日期→当日结束；缺年份返回 None 不猜）+ `news_items()`（结构化项带
`published_at`）+ 新增**非工具**结构化入口 `search_stock_news` / `latest_news`；
`_format_news_list` 改为复用 `news_items`（展示格式不变）。研究阶段三个工具全部走
结构化通道（`structured_searches` 从 query 字符串改为接收工具入参 `**kwargs`）。

#### ④ 检索证据不能当 source_id 引用 → 证据登记表（Citation Attribution）

依据：Citation Attribution 模式（agentpatternscatalog）——检索时发**稳定 source-id**、
维护 per-run registry，生成时模型只能引用 registry 里的 id，校验按 registry 核对，
"模型只能选、不能造"；RAG 引用三层（溯源/主张支持/呈现）要求引用必须能解析回原文。

改动：

| 位置 | 内容 |
|---|---|
| `research/on_demand_search.py` | `to_source_records()`：入账证据 → `SourceRecord`，ID `SEARCH_{检索序号}_{结果序号}`（同 run 内确定、可回放）；`to_prompt_registry()`：给裁决的"可引用清单" |
| origin 判定 | **复用** `domain.event.event_origin.derive_event_origin`（单一真源），把检索通道登记进 `_MIXED_SOURCES`（搜索引擎天然混合境内/海外，必须按内容重判）；**失败关闭**：只有判定 domestic 才给 domestic，unknown→peripheral |
| `validate_trace_against_snapshot(..., extra_sources=)` | 引用合法性 = `snapshot.sources ∪ 登记表`，两侧都没有 → 拒绝；触发证据校验与 origin 约束都改用合并视图 |
| `render_market_trace_markdown(..., extra_sources=)` | 证据清单能解析 `SEARCH_*`（"引用了却显示不出来"＝装饰性引用） |
| `ReviewArtifact.search_sources` | 加性可选字段：登记表随工件落库/缓存，回放与缓存命中可还原引用；**冻结快照不被改写** |
| `run()` 缓存命中路径 | 校验/渲染/重建工件都带上 `artifact.search_sources`，否则引用检索证据的缓存会被误判非法而弃用 |
| 汇总裁决模板 | 增加【检索证据登记表】段落 + 规则：可引用登记表里的 `SEARCH_*`，但**不能**当作 `observable_result` 的事实 ID，也不得自拟 ID |

#### 验证

- `tests/unit/test_news_tools_time.py`（新增 11 条）：epoch 秒/毫秒、ISO、空格/斜杠、
  纯日期→当日结束、缺年份→None、结构化项、node_api 通道；
- `tests/unit/test_search_published_at.py` 扩到 7 条：能力路由跳过 + 无窗口顺序不变；
- `tests/unit/test_review_on_demand_search.py` 扩到 **34 条**：只到天→当日结束、
  登记表 ID 稳定 + origin 失败关闭、登记后引用通过 / 不登记即判非法、
  外围证据不得支撑境内政策、渲染可解析 `SEARCH_*`、缓存命中仍可解析；
- 全量单测 **4862+ 全绿**（含 1 skipped）。
