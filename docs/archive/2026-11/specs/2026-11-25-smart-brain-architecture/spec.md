# Spec：按「智慧大脑」目标架构改造现有系统（第一期：P0 契约 + P1 样板链）

- 日期：2026-11-25
- 状态：待评审
- 设计真源：`docs/智慧大脑-架构与研判契约.md`（v0.6）、`docs/智慧大脑-系统结构设计图.html`
- 涉及仓库：`aistock-agent-py`（主）、`aistock-app-api`（账本与只读接口）、前端两仓本期不动

---

## 0. 决策摘要

**结论：不重写现有 supervisor 图，另起一条可独立编译的「brain」主图与账本，先跑通一条样板链，再横向迁移。**

四条关键判断：

1. **不能往 `AgentState` 上加通道。** `services/task_runner.py` 的模块注释已记录实测：LangGraph 节点返回 `AgentState` 未声明的键会被**静默丢弃**（`stream_mode="updates"` 与终态里都不存在，无告警），这正是它当年放弃"把 agent 套进图"的原因。因此新主图必须使用**独立的 `BrainState`**，把 8 条通道全部显式声明，而不是复用 `AgentState`。
2. **账本不要从零建。** `services/prediction_service.py` + `prediction_validator.py` + `prediction_stats.py` + `prediction_records` 表已经实现了「写结论 → `verify_at = due + 3 交易日` → 到期回填 hit/miss → 按版本分桶统计」，与设计文档 §3.3 的研判账本、§8.2 的验证校准高度同构。第一期把它**升级为 judgment ledger**，而不是新造第二套账本。
3. **样板链只做一条：数据平台 → 洞见 → 研判 → 播报。** 对应设计文档 §7.2「组长先行」。洞见是本设计文档点名的试金石（`primary_cause` 上游注入），且首页播报已统一 `briefing.v1` 信封，是现成的第一个出口，不必等前端改造。
4. **工具层不推倒重来，只加一层统一信封。** `tools/registry.py` 已有 40+ 个 LangChain `BaseTool` 和按 category 自注册机制；缺的是 `{data, provenance, error}` 统一返回体与「领域分组」这一层视图，加装饰器与映射表即可，不删旧工具、不改旧调用方。

---

## 1. 现状盘点（代码证据）

### 1.1 编排层

| 事实 | 位置 |
|---|---|
| 拓扑固定为 `START → supervisor → route_by_intent → 单个 agent → END` | `graph/builder.py#L31-L65` |
| 节点由 `GRAPH_AGENTS` 批量注册，节点名与 `spec.node_name` 逐字绑定 | `graph/builder.py#L41-L53` |
| 路由是**单跳**：一次 run 只进一个意图节点 | `graph/routers/intent_router.py` |
| 15 个 agent 一处声明：10 个带 intents 进图，5 个仅调度（review / rhythm_master / midday / midday_broadcast / iterate） | `agents/registry.py#L84-L144` |
| 定时任务**不套图**，直调 `spec.run(state)`，外壳负责重试与执行记录 | `services/task_runner.py` 模块注释 |

### 1.2 状态层

`state/schema.py` 的 `AgentState` 是扁平 15 字段 TypedDict，**只有 `messages` 挂了 reducer**（`add_messages`）。没有 evidence / claims / conflicts / judgment / verification / method_prior / render_targets / trace 任何一条通道。

### 1.3 工具层

`tools/registry.py` 提供 `register(category, tool, expose)`，category 维度是**agent 名**（morning / stock / event …），不是设计文档的 7 个领域组（行情 / 板块 / 事件 / 基本面 / 情绪 / 记忆 / 出口）。工具返回体不统一，没有 `provenance` 信封。

### 1.4 研判与验证层

| 已有 | 位置 | 与目标的对应 |
|---|---|---|
| `PredictionResult` 契约（含 `evidence_ids` / `risks[].invalidation` / `confidence`） | `schemas/prediction.py` | 近似 judgment，但缺 `judgment_id` / `subject` / `render` / `modules` / `conflicts` |
| 到期验证：`verify_at`、`due + 3 交易日`、hit/miss 回填、`methodology_version` 分桶 | `services/prediction_validator.py` | 正是 `verifier` 节点 |
| 命中率统计与校准度 | `services/prediction_stats.py` | 正是 `calibrator` 的输入 |
| 失效条件判定（数值锚、均线锚、事件锚） | `services/condition_met_judge.py`、`prediction_invalidation.py` | 正是 `invalidators` 的执行器 |
| 交易日历 | `utils/date.py#add_trading_days` | `verify_at` 计算 |

### 1.5 数据与出口层

- app-api 已具备 18 个业务模块（`agent / calendar / causal / event-entities / fear-greed / insight / market / monitor / prediction / push / quote / stock-selection / stock-trace / user / chat / crawler / profile-mining / auth`），数据 owner 边界清晰。
- `GET /api/agent/briefing/:slot/:date` 与 `core/routes/briefingEnvelope.ts` 已落地 `briefing.v1` 信封。
- 首页四宫格与个股页仍由前端调用 3~6 个接口自行拼结论——这是 P3 才处理的出口，本期不动。

---

## 2. 差距矩阵

| # | 维度 | 现状 | 目标 | 第一期是否处理 |
|---|---|---|---|---|
| 1 | 编排 | 单跳意图路由 | `run_orchestrator` 档位 / 预算 / 并行扇出 | ✅ 新建 brain 主图，与旧图并存 |
| 2 | 状态 | 扁平字段，仅 messages 有 reducer | 8 条通道 + 显式 reducer | ✅ 新建 `BrainState` |
| 3 | 能力形态 | worker = 取数+LLM+落库的黑盒 async 函数 | 6 个可独立编译的研究子图 | ✅ 只做 `insight_research` 一个子图 |
| 4 | 工具 | 按 agent 名分组，返回体各异 | 按领域分组，统一 provenance 信封 | ✅ 加信封装饰器 + 领域映射，不改旧工具 |
| 5 | 研判 | 无统一 judgment，前端拼装 | 多方→反方→冲突→落账 | ✅ 4 个研判节点（确定性版） |
| 6 | 账本 | `prediction_records`（预测专用） | 全站唯一 judgment ledger | ✅ 升级为 judgment ledger，双写过渡 |
| 7 | 验证校准 | 有验证，无回灌 | `verifier` 回填 + `calibrator` 回灌先验 | ⚠️ 验证复用；回灌列 P2 |
| 8 | 出口 | 前端各调各的接口 | 一份研判多处渲染 | ✅ 只接播报出口（`briefing_writer`） |

---

## 3. 实施路径对比

### 路径 A：按文档 P0→P3 全量重建

新建完整主图 + 6 个子图 + 账本 + 全部出口切换，一次性替换 supervisor。

- 优点：一次到位，架构最干净。
- 缺点：15 个 agent 全要重写；`AgentState` 静默丢弃键的坑会在联调期集中爆发；无灰度对照，正确性无法证明。**不推荐。**

### 路径 B：契约先行 + 单链条样板（推荐）

P0 契约与账本 → P1 一条 4 节点样板链（市场 → 洞见 → 研判 → 播报）→ 离线对比评测 → 再横向迁移。

- 优点：新链独立编译、独立测试、独立入口，**不碰 supervisor 图**；旧链路零风险；每一步都有可验证产物；样板链稳定后其余模块按同一契约复制。
- 缺点：一段时间内两套编排并存，需要约定「谁可以写账本」。

### 路径 C：只做契约与账本

只落 `judgment.py` 与 ledger，编排不动。

- 优点：风险最低。
- 缺点：拿不到设计文档的核心收益（互相影响、单一研判），只是加了一层 schema。**只能作为路径 B 的第一步，不能单独成方案。**

**选型：路径 B。**

---

## 4. 第一期范围（P0 + P1）

### 4.1 一句话

跑通一条 `market_perception → insight_research → (bull → bear → conflict_resolver → judgment_writer) → briefing_writer` 的独立 LangGraph，产出**一条落账的 judgment**，并能渲染成现有 `briefing.v1` 信封。

### 4.2 新增文件（agent-py）

| 文件 | 职责 |
|---|---|
| `schemas/judgment.py` | `Evidence` / `Claim` / `Judgment` / `JudgmentRender` / `VerifiedResult` Pydantic v2 契约，`extra="forbid"` |
| `graph/brain/__init__.py` | 包导出 |
| `graph/brain/state.py` | `BrainState` + 5 个 reducer |
| `graph/brain/orchestrator.py` | `run_orchestrator`：档位、预算、超时、`partial` 降级 |
| `graph/brain/builder.py` | `build_brain_graph()` / `compile_brain_graph()` |
| `graph/brain/nodes/perception.py` | `market_perception`：一次取数写 evidence |
| `graph/brain/nodes/research.py` | `insight_research`：读 evidence 投影，写 claims |
| `graph/brain/nodes/debate.py` | `bull_advocate` / `bear_advocate` |
| `graph/brain/nodes/resolve.py` | `conflict_resolver` / `judgment_writer` |
| `graph/brain/nodes/render.py` | `briefing_writer` |
| `services/judgment_ledger.py` | 账本读写（双写 `prediction_records`，新列向后兼容） |
| `tools/provenance.py` | `{data, provenance, error}` 统一信封装饰器 |
| `api/routes.py`（增量） | `POST /api/agent/brain/run`（灰度入口，默认关闭） |

### 4.3 契约要点

```python
Evidence: evidence_id, kind, subject, claim, source, source_type,
          published_at, fetched_at, quality, weight
Claim:    claim_id, subject, kind, statement, evidence_ids,
          confidence, invalidated_by, produced_by
Judgment: judgment_id, subject, horizon, as_of, direction, confidence,
          thesis, evidence, counter_evidence, conflicts, invalidators,
          verify_at, verified_result, modules, render
```

硬约束（写进 `model_validator`，必须有测试）：

1. `judgment_id` 必须匹配 `^jdg_\d{8}_[a-z0-9_]+$`。
2. `confidence >= 0.7` 时，`evidence` 中 `source` 去重后必须 ≥ 2，否则自动降到 0.69 并记 `conflicts`。
3. `counter_evidence` 允许空数组，但字段必须显式存在（禁止 `None`）。
4. `verify_at == add_trading_days(due, 3)`。
5. `render` 的 7 个 key 必须全部存在（布尔），缺 key 视为契约违约。

### 4.4 状态通道与 reducer

| channel | reducer | 语义 |
|---|---|---|
| `evidence` | `append_dedupe(key="evidence_id")` | 去重追加，不覆盖 |
| `claims` | `append_dedupe(key="claim_id")` | 追加；`invalidated_by` 只增不改 |
| `conflicts` | `append` | 保留分歧，不合并 |
| `judgment` | `latest_committed` | 仅保留最新一次 committed |
| `verification` | `append` | 按 `judgment_id` 关联 |
| `method_prior` | `latest_by_version` | 按版本保留最新（本期只读） |
| `render_targets` | `set_union` | 并集 |
| `trace` / `cost` | `append` | 按节点聚合 |

节点只读 `projection(subject, sector, time_window)` 或上次 run 的 delta，不读全量 state。

### 4.5 节点实现原则

**第一期全部用确定性薄包装，不写新提示词、不改业务算法。**

- `market_perception`：调现有 `skills/market_snapshot.py`、`stock_trace_lookup.py`，把返回值包成 `Evidence`。
- `insight_research`：调现有 `services/insight_report.py` / `insight_client.py` 与 `stock_trace` 链路，把主因归因结果包成 `Claim`；额外读取 `market_perception` 写入的市场基调 evidence，**注入 `primary_cause` 的归因上下文**（这是本期的核心验证点）。
- `bull_advocate` / `bear_advocate`：对同一组 claims 做规则化正反陈述（先不接 LLM，保证可测试）。
- `conflict_resolver`：按 claim 的 `kind` 与 `produced_by` 检出互斥方向，写 `conflicts` 并降档置信度。
- `judgment_writer`：组装 `Judgment`，校验硬约束，写账本。
- `briefing_writer`：把 `Judgment` 渲染成 `briefing.v1` 信封字段（复用 `utils/brief_contract.py` 与 app-api `briefingEnvelope.ts` 的口径）。

### 4.6 账本方案

**升级而非新建：**

1. `prediction_records` 增加可空列：`judgment_id`、`subject_type`、`subject_code`、`render_targets(jsonb)`、`modules(jsonb)`、`conflicts(jsonb)`。
2. 新写入先写新列，同时保留旧列，旧读取路径不受影响。
3. `judgment_ledger.py` 提供 `write_judgment()` / `read_judgment()` / `list_due()`，内部优先读新列、回退旧列。
4. `prediction_validator` 增加一条 judgment 分支：到期按 `judgment_id` 回填 `verified_result`。
5. 迁移脚本 dry-run 优先，`--execute` 才落库。

### 4.7 非目标（第一期明确不做）

- 不改 `graph/builder.py`、不改 `AgentState`、不删任何 worker。
- 不改前端任何页面与接口调用。
- 不做另外 5 个研究子图（趋势 / 风口 / 事件 / 基本面 / 节奏）。
- 不做 `calibrator` / `method_evolver` 的自动回灌。
- 不做推送出口、不做个股页 / 事件页 / 选股页出口。
- 不做真实 LLM 多空辩论（先用确定性规则，评测通过后再换 LLM）。

---

## 5. 实施步骤

| 步骤 | 内容 | 产物 / 验证 |
|---|---|---|
| S1 | 写 `schemas/judgment.py` + 契约测试（先红后绿） | 5 条硬约束各有 1 个失败用例 + 1 个通过用例 |
| S2 | 写 `BrainState` + 5 个 reducer + 单测 | append 去重、conflicts 不合并、render_targets 并集 |
| S3 | 写 `tools/provenance.py` + 领域映射表，包 3 个现有工具 | 3 个工具返回体形状一致 |
| S4 | 写 `judgment_ledger.py` + 迁移脚本（dry-run） | 写入/读取/列到期三件套单测 |
| S5 | 写 `insight_research` 子图（可独立编译） | 子图编译测试 + 一条 fixture 回放 |
| S6 | 写 `builder.py` 主图 + `run_orchestrator`（档位/超时/partial） | 端到端跑通一条 fixture，产出 1 条 judgment |
| S7 | 写 `judgment_writer` + `briefing_writer` | judgment 能渲染成 briefing.v1 且字段齐全 |
| S8 | 加 `POST /api/agent/brain/run`（默认关闭） | 手动调用返回 judgment_id |
| S9 | 建 20~30 题评测集 + 对比脚本（新链 vs 旧 `stock_trace` 主因） | 输出对比表，主因一致/提升率 |
| S10 | 更新 AGENTS.md / changelog-pending.md | 文档检查清单 |

---

## 6. 测试与验收

### 6.1 必须有的测试

- 契约层：5 条硬约束的拒绝/降档用例。
- reducer 层：append 去重、冲突保留、并集语义。
- 子图层：`insight_research` 可独立 `compile()` 并 `ainvoke`。
- 主图层：`compile_brain_graph()` 成功；`run_orchestrator` 在预算耗尽时返回 `partial` 而不是抛异常。
- 端到端：一条 fixture 输入 → 1 条 judgment 落账 → 渲染成 `briefing.v1`。
- 回归：`pytest tests/unit` 全绿；旧 supervisor 图相关测试不受影响。

### 6.2 验收标准

1. 同一标的同一天，brain 链产出且只产出 1 条 committed judgment，`judgment_id` 唯一。
2. 该 judgment 含非空 `evidence`、显式 `counter_evidence`、至少 1 条 `invalidators`、`verify_at = due + 3 交易日`。
3. 该 judgment 能渲染出 `briefing.v1`，字段与现有信封一致，`direction / confidence / thesis` 三处一致。
4. 洞见主因能区分「大盘带的 / 板块带的 / 个股自己的事」三类归因（评测集人工判定）。
5. 旧链路 `POST /api/agent/chat` 与所有现有测试无回归。

---

## 7. 风险与应对

| 风险 | 应对 |
|---|---|
| 两套编排并存导致口径分裂 | 明确「第一期只有 `judgment_ledger.write_judgment()` 可写账本」，旧链路只读；旧链路写账本列为 P2 |
| 复用 `prediction_records` 引入预测语义污染 | 新列全部可空 + 双写；`read_judgment()` 只认 `judgment_id` 非空的记录 |
| reducer 写错导致证据被覆盖 | reducer 单测先红后绿；`append_dedupe` 对同 id 不同内容记 `conflicts` 而非覆盖 |
| 确定性版多空辩论过于简单 | 本期定位为「契约与链路验证」，不追求结论质量；LLM 版列 P2 并挂评测集 |
| 评测集主观 | 固定 20~30 题、时间截面冻结、双人盲评 |

---

## 8. 后续阶段（不在本期）

- **P2 横向接入**：趋势 / 风口 / 事件 / 基本面 / 节奏 5 个子图按同一契约迁移；工具扩到 15+；`calibrator` / `method_evolver` 回灌先验；LLM 版多空辩论。
- **P3 出口切换**：首页四宫格、个股研判卡、事件页、选股页切 judgment 渲染；推送只推变化；旧接口转只读兜底，观察两周后下线。
