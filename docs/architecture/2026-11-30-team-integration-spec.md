# 团队接入规范（当前架构 · 原代码升级版）

> 日期：2026-11-30  
> 状态：现行规范；替代 `aistock-agent-py/docs/archive/2026-11/brain-v4/team-integration-spec.md` 作为团队接入依据  
> 路线：**不新建 brain_v4 新架构；在原链基础上渐进修改**（2026-12-02 确认）
> 适用范围：`aistock-agent-py`（详细）、`aistock-app-api`（边界）、App/Web（只写消费边界）  
> 基线：`feat/p0-review-research-loop` 已完成 review 研究闭环与 P0.1 硬化；所有研究 flag 默认关闭

## 1. 目标与边界

### 1.1 目标

让各功能负责人在**不重写现有 worker**的前提下，把功能逐步对齐到当前架构：

1. 深度分析走共享 `research/` 内核，而不是每个 worker 各写一套研究逻辑。
2. 每条结论可追溯到证据账本与冻结快照。
3. 每个 profile 只有一个单写者，投影层只渲染、不新增结论。
4. 新行为默认关闭，可影子、可灰度、可回滚。
5. 公共层改动有边界，功能负责人只改自己的绿区。

### 1.2 非目标

- 不恢复 `brain_v4/` 的 feature 目录重写、9 席位默认议会、`registry.lock` 生成器。
- 不要求 16 个 worker 全部接入研究内核。
- 不把 APScheduler、EventBus 塞进 LangGraph。
- 不在首期建设 app-api 影子数据库与在线评测服务。
- 不为了“架构统一”强行让 morning 跑 debate/council。

### 1.3 本次已确认的八个决定

| # | 决定 |
|---|---|
| 1 | 规范范围：agent-py 详细；app-api 只写边界；App/Web 只写消费 |
| 2 | 红区只 `research/` + `graph/`；`projection/`、`memory/` 归黄区 |
| 3 | 禁止逐 worker 布尔开关：统一 capability 枚举 + `AGENT_OVERRIDES_JSON` + `ALL_AGENT_ROLLOUT`（§6.3），manifest 为唯一真源 |
| 4 | 规范单列“触发与编排”章节 |
| 5 | 编排方案 A：job 在 graph 外；graph 只做交互/单 job 内有状态流程 |
| 6 | 完成定义 D1–D4 四档 |
| 7 | PR 模板 + 轻量 CI + D2/D3 人工门禁 |
| 8 | 迁移顺序：review → morning → event（评估）→ 其他按需；只登记 manifest，不强制全接 |
| 9 | MorningBody 无有效情景时输出显式“无有效情景” Scenario |
| 10 | morning 接 T1 轻量研究内核（证据账本/歧义/1 轮定向补搜/轻量充分性，见 §12），不接 T2 全链；契约/provenance/单写者/投影不变 |

---

## 2. 四层运行时模型

```text
1. 交互编排：supervisor + graph/builder
   用户消息 → 意图路由 → 10 个交互 agent → END

2. 触发编排：APScheduler + EventBus + trigger API
   cron / review_done / 手动请求 → 调 worker.run

3. worker 内部编排：research/kernel/runner.py
   研究 → 门禁 → 可选反证/回改/协作 → 单写者 → 风险 → 投影

4. 离线闭环：iterate/ + verification/ + iterate/scheduler.py
   到期验证、产片、回放、门控、方法学习
```

### 2.1 编排边界（决定 5）

| 组件 | 位置 | 是否进 LangGraph | 规则 |
|---|---|---|---|
| 调度引擎 | `common/scheduler.py` | ❌ | APScheduler 负责 cron、misfire、心跳；不进图 |
| 定时任务注册 | `domain/jobs.py`、`iterate/scheduler.py` | 🔶 | job 是普通 async 函数；复杂 job 可在内部调用小图 |
| 事件驱动 | `domain/event/event_consumers.py` | 🔶 | EventBus 负责投递/重试/DLQ；消费者收到事件后调 worker/graph |
| 手动触发 | `/trigger/*` API | ✅ | API 只做参数校验与调用，不承载研究逻辑 |
| 交互路由 | `agents/supervisor/node.py`、`graph/builder.py` | ✅ | 只做意图路由；不跑批处理深度链 |

**硬规则：**
- 不在 graph 内创建 APScheduler 定时器。
- worker 只能被 cron、EventBus、trigger API 三类入口调用；禁止 worker 之间直接 `await other_worker.run()`。
- 研究链优先用 `research/kernel/runner.py`（普通异步函数），只有需要中断恢复/人工审批/复杂分支时才图化。

---

## 3. 仓库与所有权

| 仓库 | 负责 | 禁止 |
|---|---|---|
| `aistock-agent-py` | worker、研究内核、契约、投影、离线验证 | 直接写正式数据库；在 worker 里复制 app-api 数据服务 |
| `aistock-app-api` | 权威数据、快照、内部接口、briefingEnvelope 出口、调度触发 | 执行 LLM 研究循环；在 API 层重新生成结论 |
| App/Web | 消费既有 `briefingEnvelope` / judgment 投影 | 前端拼接多份报告形成新结论；影子数据进入正式页面 |

### 3.1 红黄绿（决定 2）

| 区域 | 目录 | 修改权限 | 合并门禁 |
|---|---|---|---|
| 红区 | `research/`、`graph/` | 平台 owner 主改 | 平台 owner + 跨层契约 review + 回放 |
| 黄区 | `projection/`、`memory/`、`tools/`、`domain/`、`common/`、`schemas/`、`prompts/shared` | capability owner 主改 | 平台联审 + 受影响 profile 回放 |
| 绿区 | `agents/workers/<name>.py`、`prompts/workers/<name>.py`、该 worker tests、manifest | 功能 owner 自主 | 本功能契约、测试、降级、影子通过 |

> `research/` 新增的 `kernel/` 子包属于红区；功能 owner 不得在 kernel 中塞 profile 专用逻辑。

#### 3.1.1 组长专属文件（其他人只读）

| 类别 | 文件 | 规则 |
|---|---|---|
| 规则 / 门禁 | `AGENTS.md`、`.trae/rules/**`、`.trae/hooks*`、CI 配置、`scripts/brain_v4/pre_commit_guard.py` | 只有组长/平台 owner 改 |
| 规范 / 状态 | `docs/00-文档地图.md`、`2026-11-30-team-integration-spec.md`、`worker-integration-entry.md`、`integration-status.md`、`2026-11-30-worker-ownership.md`、`audit/**`、`2026-11-30-linkage-design.md`、`2026-12-01-影子报告对比统一结构方案.md` | 平台统一维护；worker 只提自己那一行的变更建议 |
| 架构图 / 工作台 | `docs/架构清单/**`、`docs/智慧大脑-完整架构图.html`、`docs/项目工作台.html`、`scripts/render_docs.py`、`docs/architecture/*.html` | 生成物/入口，只有平台 owner 重跑或修改 |
| 红区 | `research/**`、`graph/**` | 按红区规则，平台 owner 主改；其他人先提 Packet |

**文档同步责任**：改契约、接线、状态、flag 时，必须同步 `integration-status.md` / `00-文档地图.md` / 工作台；不能以「用户没让我改文档」为由跳过。机器门禁见 `scripts/brain_v4/pre_commit_guard.py` 与 CI。

---

## 4. 通用研究内核与 runner（决定 6）

### 4.1 现状

- 通用零件已在 `research/`：`on_demand_search`、`EvidenceLedger`、`SearchBudget`、`TokenMeter`、`controller/sufficiency`、`problem_definer`、`method_selector`、`stop_check`、`contracts`。
- review 专用节点：`debate_gate`、`local_revision`、`judgment_writer`、`collaboration`、`review_sufficiency`。
- 问题：review 的编排写死在 `review.py` 的 `_generate_trace_entry_inner` / `_enhance_trace_v4_inner`，其他 worker 无法复用。

### 4.2 目标结构

```text
research/kernel/
  runner.py        # 通用装配器：按 stage 顺序执行、flag 跳过、账本/预算/回滚
  stages.py        # Stage Protocol（需要时）
  context.py       # RunContext（需要时）
```

**kernel 只放通用 runner/协议/上下文，不搬现有模块。** `debate_gate`、`judgment_writer`、`on_demand_search` 继续留在 `research/` 原位。

### 4.3 Runner 接口

```python
async def run_research_profile(
    spec: ProfileSpec,
    context: RunContext,
) -> JudgmentArtifact: ...
```

`ProfileSpec` 声明：

- `research`：prompt、工具、预算
- `gate`：可选充分性门
- `debate` / `revision` / `collaboration`：可选，只有存在竞争候选时启用
- `writer`：单写者
- `risk`：可选确定性风险覆盖
- `projection`：可选投影

**Runner 负责：** 顺序、flag 跳过、账本、预算、超时、失败回滚、日志。  
**Profile 负责：** prompt、工具、schema、adapter、writer、校验。

### 4.4 profile 清单

| profile | stages | 说明 |
|---|---|---|
| review | research → sufficiency → debate → revision → collaboration → writer → risk → long_form | 已有候选/因果链，保留全链 |
| morning | **T1**：evidence → ambiguity → targeted search → sufficiency-lite → writer；不接 debate/revision/collaboration | 只对高影响/冲突事件做 1 轮定向补搜，不做无界发现 |

> morning 复用 `research/kernel` 的 Stage 协议与 `research/contracts`，但不接 review 全链；具体 stage 实现在 morning 绿区。

### 4.5 迁移步骤

1. 新建 `research/kernel/runner.py`（只抽 review 需要的通用顺序/flag/账本/预算）。
2. review 先作为第一个 profile 接入，行为保持不变。
3. morning 接 T1 runner（轻量 stage）；**prediction foresight 是更可能的第二消费者**（待评估），event 次之。
4. review 回迁完成、测试全绿后，才考虑 event。

---

## 5. 契约、provenance、单写者

### 5.1 复用现有契约

| 用途 | 契约 | 位置 |
|---|---|---|
| review 研判 | `MarketTraceResult`；后续映射 `V4Judgment` | `schemas/market_trace.py`、`research/contracts/judgment.py` |
| 早/午/晚简报 | `BriefingEnvelope` + `MorningBody` / `MiddayBody` / `EveningBody` + `Scenario` | `research/contracts/briefing.py` |
| 证据 | `EvidenceItem` / `EvidenceLedger` | `research/contracts/evidence.py`、`research/on_demand_search.py` |
| 假设/因果 | `Hypothesis` / `CausalEdge` | `research/contracts/research.py` |

### 5.2 provenance 硬规则

1. 每条结论引用的 `evidence_id` 必须存在于本 run 账本；账本外引用一律剔除。
2. Evidence 必须带 `event_time`、`published_at`、`fetched_at`、`as_of`、来源、质量。
3. `as_of` / `data_cutoff` 不得读取系统当前时间替代。
4. 投影层只能读 `JudgmentArtifact` / `BriefingEnvelope`，不能新增 claim、不能二次解读 `MarketTraceResult`。
5. 不保存原始 chain-of-thought；只保存结构化理由、证据引用、异议、裁决。
6. run 必须记录 `run_id`、`profile`、`snapshot_id`、`as_of`、`data_cutoff`、config/model/prompt/method 版本。

### 5.3 单写者与 reducer

- 每个 profile 只有一个 writer stage；并行分析师只能追加 submission/objection/belief update，不得写最终 judgment。
- 只有存在并行写入时才使用 reducer；morning 无并行，不需要 reducer。
- 现有 `AgentState.judgment_layer` 单写 reducer 保留；不新增无消费者的 reducer 通道。

### 5.4 议会/红队

- 保留协作档位 0–3，默认低档。
- 只在“高冲突、高影响、且存在竞争候选”时启用；review 的 collaboration tier 2/3 继续 opt-in。
- morning 不接；event 以后可接轻量 red team。
- 不恢复 9 席位默认议会。

### 5.5 跨功能联动（2026-11-30，L1+L2）

- 联动是**时间有序的判断 DAG**，不是合并报告；每个 profile 仍保留单写者。
- **两条独立链**：
  - 大盘链：`review_full → 大盘 prediction`；大盘预见只读大盘溯源，不读 `sector_trace`。
  - 板块链：`review_full → sector_trace → 板块 prediction`；板块预见只读板块溯源，不读大盘预见。
- 两条链互不消费；`sector_trace` 的置信度只门控板块预见，不影响大盘预见。
- 每个 `Judgment` / `BriefingEnvelope` 必须写 `parent_judgment_ids` 与 `relation`（`confirm / weaken / revise / reverse / explain / verify / carry_forward`）；冲突写 `ContradictionEvent`。
- 统一 `ConfidenceLevel = high | medium | low`：review 沿用 `MarketTraceResult.confidence`；`SectorChainResult` 新增确定性 `confidence`；`PredictionResult` 记录父判断与 confidence。
- 下游只读 `as_of <= 自己 data_cutoff` 的上游 artifact；父判断缺失时显式降级。
- 详细依赖边见 `D:/aistock/docs/superpowers/specs/2026-11-30-architecture-audit.md` §5A（同 HTML 版）。

### 5.6 输出契约矩阵（1 档起必须选型）

> 根治“每个 worker 各写一套 display_report dict”。1 档起必须从下表选一个契约；没有合适类型时先开平台 Packet 新增契约，不得自造字段。

**统一外层字段（所有 1 档契约必须含）**：
`artifact_id`、`profile`、`as_of`、`data_cutoff`、`run_id`、`status`（`ok | partial | insufficient`）、`confidence`（`high | medium | low`）、`evidence_ids`、`render_targets`、`schema_version`。

| 契约 | 适用 worker | 必填核心字段 | shadow `content_type` | 投影目标 |
|---|---|---|---|---|
| `BriefingEnvelope` + `Morning/Midday/EveningBody` | morning、midday、evening | headline、summary、body、scenarios、invalidators、`parent_judgment_ids` | `briefing_v1` | app / web / podcast |
| `MarketTraceResult` + `ReviewArtifact` | review | trace、markdown、snapshot、sectors、evidence refs | `markdown` | long_form |
| `AttributionArtifact` | sector_trace、stock_trace | target、primary_cause、confidence、evidence_quotes、source_level | `json` | card / report |
| `RankingArtifact` | wind_leader、hot_burst、trend_score | items[rank, symbol/name, score, change, reason, source, as_of]、method/match_source | `json` | list / card |
| `ScoreCard` | rhythm_master、trend_score | stage、level、score、branches、evidence、invalidators | `json` | card |
| `AlertCard` | alert、insight | event_id、primary_cause、confidence、evidence_quotes、status（provisional/confirmed）、parent | `json` | card / notification |
| `DualLayerScript` | broadcast、midday_broadcast | display_report、podcast_brief、audio_path | `dual_layer` | app / audio |
| `PredictionResult` | prediction（大盘/板块） | target、horizons、confidence、parent_judgment_ids、relation | `json` | card |
| `ReportArtifact` | stock、sector、event | title、summary、sections、evidence_ids | `markdown` | app / web |
| `IterateReport` | iterate（0 档） | date、status、summary、suggestions | 不要求 | 内部报告 |
| `ChatAnswer` | general/chat（0 档） | answer、citations | 不要求 | chat |

**规则**：
1. 1 档-A/B 必须声明契约类型；禁止直接返回裸 `display_report` dict。
2. 契约类型不够用时，先提平台 Packet 新增，不允许在 feature 里临时加字段。
3. 投影层只读契约，不新增 claim；同一契约可投多形态（长文/卡片/播报）。
4. 旧 worker 先用 adapter 包装现有输出（参考 `morning_briefing.py`），不改主逻辑。
5. 外部 `report_id`（app-api `agent_analysis_reports.id`）不等于 `artifact_id`；两者都要保留。
6. `DualLayerScript` 最小字段：`artifact_id`、`report_date`、`display_report`、`podcast_brief`、`audio_path`、`parent_judgment_ids`、`status`；投影型不新增 judgment。
7. `RankingArtifact` 最小字段：`items[].rank/symbol/name/score/change/reason/source/as_of`、`method`、`match_source`；`judgment_id` 按 §5.7 产出。
8. `BriefingEnvelope` 的 `profile` 值固定为 `briefing_morning | briefing_midday | briefing_evening`；血缘聚合用 `judgment_profile`（`morning | midday | evening`）。

### 5.7 parent / judgment ID 方案

> 根治“morning 只有影子 briefing_id、review 只有 trace_id、下游无法引用”的问题。所有 1 档以上 profile 必须产出稳定的 `judgment_id` 并持久化。

| profile | `judgment_id` | artifact / briefing id | parent | 默认 relation |
|---|---|---|---|---|
| morning | `morning:<date>` | `briefing_morning:<date>` | 前晚 `review:<date-1>` / prediction | `carry_forward` |
| midday | `midday:<date>` | `briefing_midday:<date>` | `morning:<date>` | `confirm / weaken / revise / reverse` |
| evening | `evening:<date>` | `briefing_evening:<date>` | `review:<date>` | `explain / verify` |
| review | `review:<date>`（沿用现有 trace_id） | `review_artifact:<date>` | morning / midday / event | `verify / reverse` |
| event | `event:<event_id>`（app 权威 ID；缺省 `evt_<md5>`） | `report_event:<event_id>` | 可选 review / sector_trace；无强制父 | `explain` |
| prediction（大盘） | `prediction:<date>:market` | — | `review:<date>` | `confirm / weaken / revise / reverse` |
| prediction（板块） | `prediction:<date>:sector:<code>` | — | `sector_trace:<date>:<code>` | `confirm / weaken / revise` |
| sector_trace | `sector_trace:<date>:<sector>` | — | `review:<date>` | `explain` |
| wind_leader | `wind_leader:<date>` | `ranking_wind_leader:<date>` | 可选 sector/event | `explain / carry_forward` |
| hot_burst | `hot_burst:<date>` | `ranking_hot_burst:<date>` | 可选 sector/event | `explain` |
| trend_score | `trend_score:<date>` | `scorecard_trend:<date>` | 可选 sector/review | `explain / verify` |
| stock | `stock:<date>:<symbol>` | `report_stock:<date>:<symbol>` | 可选 sector_trace | `explain` |
| sector | `sector:<date>:<sector_code>` | `report_sector:<date>:<code>` | 可选 review | `explain` |
| insight（fast/deep） | `insight:<event_id>:<analysis_version>` | — | 可选 `event:<id>` / `sector_trace:<...>` | fast 先 `provisional`；deep 用 `revise` / `confirm` |
| alert | `alert:<event_id>:<analysis_version>` | — | 可选 `event:<id>` | `explain` |
| broadcast / midday_broadcast | 不新增 judgment（投影） | `DualLayerScript:<date>:<slot>` | `evening:<date>` / `midday:<date>` | `explain` |

**规则**：
1. **确定性**：定时 profile 用 `<profile>:<date>`；同一 date 重跑覆盖同一 ID。手工重跑用 `<profile>:<date>:manual:<seq>`。
2. **持久化**：writer 必须把 `judgment_id` 写进 artifact / report；只在内存里不算。
3. **只引用已存在 ID**：下游只能引用上游已落库的 `judgment_id`；缺失时标 `parent_missing`，降级 `partial/insufficient`，**禁止伪造**。
4. **必填 parent**：midday、evening 必须带 `parent_judgment_ids`；其他 profile 有上游时也必须写。
5. **relation**：有 parent 就必须写 `relation`，取值为 `confirm / weaken / revise / reverse / explain / verify / carry_forward`。
6. **review 兼容**：现有 `trace_id="review:<date>"` 直接提升为 `judgment_id`，加性字段，不破坏旧缓存。
7. **morning 兼容**：`briefing_id` 目前只在影子 adapter，必须新增正式 `judgment_id="morning:<date>"` 并落库；midday 引用 `morning:<date>`，不引用影子 ID。
8. **insight 两阶段**：fast 与 deep 共享同一个 `judgment_id`，deep 写 `revision_of` 或 `parent_judgment_ids`，不新增第二份并列结论。
9. **parent_missing 表示**：不要往 `parent_judgment_ids` 里写 `"parent_missing"` 字符串；写 `parent_status: parent_missing` + 空列表，并在 `status` 下降级。
10. **relation 选择（确定性，禁止 LLM）**：
    - 上游不存在 → `parent_status=parent_missing`；
    - 方向一致、无数值修正 → `confirm`；
    - 置信度下降/条件增加 → `weaken`；
    - 主因或幅度修正 → `revise`；
    - 方向反转 → `reverse`；
    - 只解释上游 → `explain`；
    - 只做验证 → `verify`；
    - 跨期继承 → `carry_forward`。
    - **统一实现**：`research/relation_selector.py:select_relation`；worker 不得自写 relation 规则。
11. **ID 产出方**：morning/midday 由 briefing writer 产出；evening 由 `build_and_persist_brief` 的 evening writer 产出（`projection/briefing.py:attach_evening_lineage` + `agents/workers/evening_briefing.py` 映射 `BriefingEnvelope(EveningBody)`）；review 由 review worker 产出；prediction 由 prediction service 产出；sector_trace/stock_trace 由 trace writer 产出；wind_leader/stock/sector/trend/hot_burst 由各自 adapter 产出。broadcast 只投影，不新增 judgment。其中 wind_leader 已在生产落库 content 副本中加性写入 `judgment_id=wind_leader:<date>`、`artifact_id=ranking_wind_leader:<date>` 与可选父（无父 `parent_status=ok` + `relation=None`，不伪造 `parent_missing`），实现见 §5.8。
12. **morning 的 prediction 父是必需项**：`review:<prev>` 与 `prediction:<prev>:market` 都算上游；任一缺失/不可读 → `parent_status=parent_missing`，不得省略或伪造。prediction 当前无写入方时如实标缺失，写入方上线后自动恢复。
13. **judgment_id 与 artifact_id 分离**：`briefing_id` 是 artifact id（`briefing_<profile>:<date>`、`DualLayerScript:<date>:<slot>`），`judgment_id` 固定 `<profile>:<date>`；两个字段都要写，下游按 `judgment_id` 聚合血缘。
14. **无结构化父快照时**：用 `select_relation(intent=..., parent_available=True)` 表达「父已落库但只有 ID」；禁止构造空 `JudgmentSnapshot` 占位来绕过校验。
15. **PIT/血缘断言不可删**：测试失败先判定是代码缺陷还是测试漂移；禁止删除或弱化 PIT、`captured_at<=as_of`、`parent_status`、退化保护类断言来让测试转绿。
16. **报告存在 ≠ judgment 已落库**：`resolve_persisted_parents` 必须从落库报告内读出与规范一致的 `judgment_id` 才可引用；报告存在但 ID 缺失/不匹配一律按 `parent_missing` 处理（即使 0 个父）。morning 生产落库报告必须写 `judgment_id="morning:<date>"` + `artifact_id="briefing_morning:<date>"`；ID 只写入落库副本，不得污染缓存/影子用的内存报告。

### 5.8 Worker 血缘接入通用作业规范

> 通用规范，不针对某个 worker。用户只需一句「按规范 §5.8 给 `<worker>` 接血缘」，执行方必须按本节自行探查并完成，不得要求用户再写长 prompt。
>
> 短指令示例：「按规范 §5.8 给 evening 接血缘 + 契约：落库写 ID、父接 resolver、补测试。」

**适用对象**：任何要写 `judgment_id` / 引用上游判断的 worker、brief writer、projection writer。投影型（broadcast、dual-layer）不新增 judgment，但必须消费父 ID。
**不适用**：只改文案、纯展示字段、0 档 iterate/chat。

**执行顺序**

1. **找全落库写者（单写者原则）**：同一 profile 可能有多条持久化路径（主链、QA/回放、事件触发）。只改主路径会被另一条路径覆盖掉 ID。先查：
   - `rg "persist_.*_report|save_analysis_report|/internal/analysis-reports" src/aistock_agent`
   - `rg "build_and_persist_brief|build_brief\(" src/aistock_agent`
   - 同一 content 的多个 writer 必须复用同一个私有 helper，不得各写一套。
2. **按 §5.7 表确定 ID**：`judgment_id`、`artifact_id`、必填父、默认 relation；禁止自造命名。
3. **写落库副本**：`judgment_id=<profile>:<date>` + `artifact_id=<约定>`；用副本写入（参考 `morning._attach_persist_ids`），不得修改缓存/影子/测试基线使用的内存对象。
4. **父判断统一走 resolver**：`research/lineage.py:resolve_persisted_parents`；禁止硬编码父 ID，禁止把「报告存在」当已落库。父必填 profile 缺失 → `parent_status=parent_missing` + 空列表 + `relation=None`。
5. **relation 统一走 selector**：`research/relation_selector.py:select_relation`，按 §5.7 规则 10 选 intent；禁止 LLM 决策或 worker 自写规则。
6. **检查下游消费者**：改完写者后查 `rg "<profile>|brief_<profile>|judgment_id|parent_status" src/aistock_agent`，确认下游读的是新字段；投影层只消费、不产 judgment。
7. **TDD + 文档**：先写失败测试，至少覆盖：
   - 落库 content 能被 `extract_judgment_id` 读到规范 ID；
   - 上游已落库 → 父 ID + `parent_status=ok` + relation；
   - 上游报告存在但 ID 缺失/不匹配 → `parent_missing` + 空列表；
   - 上游读取异常 → 不抛异常、`parent_missing`；
   - 非目标分支回归（例如只改 evening 时 morning brief 不变）。
   同步更新 §5.7 规则 11、`integration-status.md`、`CHANGELOG.md` / `changelog-pending.md`。
8. **回放就绪（D1 强制，§5.9）**：在 `iterate/adapters.py` 登记该 agent、在
   `replay_runner._build_state` 加分支、补齐 `window_before` 切片字段；用
   `flag_gate --agent <id>` 自测，必须不再返回 `replay_unsupported`。
   **只写落库 ID 不做回放，D2 永远 fail-closed。**

**探查锚点（只给位置，不预设结论）**

| 要查什么 | 位置/命令 |
|---|---|
| ID 提取与父解析 | `src/aistock_agent/research/lineage.py` |
| relation 规则 | `src/aistock_agent/research/relation_selector.py` |
| 参考实现（写副本） | `agents/workers/morning.py:_attach_persist_ids` |
| 参考实现（父必填） | `agents/workers/midday.py:_resolve_* / _attach_midday_judgment` |
| 持久化写者 | `domain/briefing/*_persister.py`、`projection/briefing.py`、`projection/qa_briefing.py` |
| 影子/缓存基线 | `research/contracts/shadow.py`、`ShadowComparisonEnvelope`、`cache.get/set_cached_briefing` |
| 下游消费者 | `agents/workers/broadcast_dual_layer.py`、`research/flag_gate*`、`iterate/adapters.py` |

**完成定义（DoD）**

- 生产落库 content 可被 `extract_judgment_id` 读到规范 ID；
- 下游 resolver/consumer 能按 ID 引用，缺失路径显式 `parent_missing`；
- 目标测试 + `pytest tests/unit -q` 0 failed；`ruff check`、`mypy` 干净；
- 汇报必须区分「单测跑通」与「生产 D2 跑通」：没有生产证据一律写「未核实」。

**禁止**

- 只在内存/影子 adapter 写 ID，不写生产落库；
- 伪造父 ID，或把 `"parent_missing"` 字符串写进 `parent_judgment_ids`；
- 删除/弱化 PIT、`parent_status`、血缘断言；
- 在 `main` 直接 commit（用独立 worktree/分支）。

### 5.8.1 接线状态快照（2026-12-01）

> 口径：**接线** = 代码里已有写者/消费者；**单测** = 有自动化断言并通过；**生产 D2** = 有真实生产 run + 影子观察。没有生产证据的一律写「未核实」，禁止把单测通过写成「生产跑通」。
>
> 本表记录代码接线，不替代 `integration-status.md` 的档位/D2 详情；两者冲突时以本表为准并同步修正状态文档。

| profile | 写者 / 接线位置 | 落库 judgment_id | 父判断 | 单测 | 生产 D2 |
|---|---|---|---|---|---|
| morning | `agents/workers/morning.py`（`_attach_persist_ids`） | ✅ `morning:<date>` + `briefing_morning:<date>` | review ✅ resolver；prediction ✅ 读 prediction_records 并校验 `lineage.judgment_id` | ✅ | ❌ 合同影子 1 日；T1 0 次 |
| midday | `agents/workers/midday.py` + `projection/midday.py` | ✅ `midday:<date>`（`midday_judgment.lineage`） | morning ✅ resolver | ✅ | ❌ D2 未过；回放 ✅（§5.9，D1；PR #227）；生产影子 off |
| evening | `projection/briefing.py:attach_evening_lineage`；`agents/workers/evening_briefing.py:build_evening_envelope`（#223 已合并） | ✅ `evening:<date>` + `briefing_evening:<date>` | review ✅ resolver | ✅ 定向 9 passed（2 文件） | ❌ 生产影子 off |
| review | `agents/workers/review.py` | ✅ `review:<date>`（`trace.lineage` + content 顶层镜像） | morning/midday ✅ resolver | ✅ | ❌ 2 案例（需 ≥3）+ GT 无签核；无 flag_gate |
| prediction（大盘） | `domain/prediction/prediction_service.py:attach_prediction_lineage` → `save_prediction` | ✅ `prediction:<date>:market` 写入 prediction 记录；不写 analysis-report | ✅ 引用前校验已加载 review artifact 的 `lineage.judgment_id`；缺失标 `parent_missing` | ✅ | ❌ 未接 D2 |
| prediction（板块） | 同上 | ✅ `prediction:<date>:sector:<name>` 写入 prediction 记录 | ✅ 读 sector_trace 落库 `judgment_ids`，只引用真实存在的板块 ID；缺失标 `parent_missing` | ✅ | ❌ |
| sector_trace | `agents/workers/sector_trace.py:_attach_sector_trace_lineage` | ✅ `judgment_ids: {板块: sector_trace:<date>:<板块>}`（一天多板块，无单顶层 ID）；✅ `AttributionArtifact`（T08） | ✅ review resolver + `select_relation(explain)`；缺失 `parent_missing` | ✅ 影子/provenance 定向测试 | ❌ D2 |
| wind_leader | `agents/workers/wind_leader.py:_attach_wind_leader_lineage`（#221 已合并） | ✅ `wind_leader:<date>` + `ranking_wind_leader:<date>` | ⚠️ 可选父；默认空 + ok；生产无 specs 注入（实际恒无父） | ✅ 8 passed（`test_wind_leader_lineage.py`） | ❌ 生产影子 off |
| hot_burst | `agents/workers/hot_burst.py` | ❌ | ❌ | 无血缘断言 | ❌ |
| trend_score | `agents/workers/trend_score.py` | ❌ | ❌ | 持久化测试，无血缘断言 | ❌ |
| stock | `agents/workers/stock.py` | ❌ | ❌ | 无接线性测试 | ❌ |
| sector | `agents/workers/sector.py`（`sector_report_artifact.py`） | ✅ `sector:<date>:<code>`（run-scoped `ReportArtifact`，交互无落库） | —（无上游不伪造 parent_missing） | ✅ T07 契约/影子/回放测试 | ❌ D2 |
| insight（fast/deep） | fast lane 有；deep 未接线 | ❌ 无 `insight:<id>` judgment | ❌ | fast 测试；deep 无 | ❌ |
| alert | `agents/workers/alert.py` | ❌ | ❌ | 推理/预览测试，无血缘断言 | ❌ |
| broadcast | 投影，不产 judgment；`broadcast_dual_layer.py` 读 brief 顶层 `evening:<date>` | —（投影） | ✅ 代码已可引用；旧 brief 无 ID 时 `parent_missing` | ✅ adapter | ❌ D2 未过；回放 ✅（§5.9，D1；PR #227） |
| midday_broadcast | `agents/workers/midday_broadcast.py`（`midday_broadcast_dual_layer.py`） | —（投影，不新增 judgment）；✅ `DualLayerScript:<date>:mid`（T06） | ✅ 读午报 `midday_judgment.lineage` 的 `midday:<date>`，缺失 `parent_missing` | ✅ T06 契约/影子/回放测试 | ❌ D2 |
| rhythm_master | `agents/workers/rhythm_master.py` | ❌ | ❌ | 引擎测试，无血缘断言 | ❌ |
| event | `agents/workers/event.py` | ❌ 未接研究内核 | ❌ | 事件测试 | ❌ |

> 2026-12-02 复核：13 个血缘相关测试文件合计 **84 passed**；上表 D2 列仍无生产 run/影子证据。
>
> 2026-12-02 生产核查（HEAD `148ea64c`，01:25 重启）：review 影子已观察 2 个交易日（11-30、12-01，7 run，1 个 candidate invalid；12-01 15:32 的 `SEARCH_02_02` 中基协新规被误判 peripheral，已加基金监管境内标记 + 回归测试，待下一轮影子复验）；morning 合同影子 1 日，T1 影子 0 次；midday/evening/broadcast/wind_leader 影子开关为 off；`data/cases/review` 2 个案例（需 ≥3）+ 2 份 GT（无签核字段）；`data/flag_gates` 不存在。12-01 及以前的生产报告由旧代码生成：morning/brief_evening/wind_leader/sector_trace 无规范 ID，midday/review 的父含 `briefing_morning:`（非规范 `morning:`）；重启后待下一轮观察。

**当前已知缺口（按优先级）**

1. **evening 的悬空声明**：`research/profiles.py:briefing_evening` 仍是 2 档 research profile 声明，但当前按 `research_kernel: none` 的 1 档-A adapter 实现；升级研究内核需另开 Packet。
2. **其余 1 档 worker 无 judgment writer**：hot_burst / trend_score / stock / sector / insight / alert / rhythm_master / midday_broadcast / event 仍只产旧链内容，按 §5.8 接入，不要只补 adapter 不写落库。
3. **prediction 仍不写 analysis-report**：prediction 只在 `prediction_records` 留 lineage；morning 已改读 records，但其他按 analysis-report 读取 prediction 的消费方（若有）需单独接。
4. **生产 D2 全部未核实**：上表所有 ✅ 仅代表代码接线 + 单测；生产 shadow 观察、切片回放、人工 GT 均未完成。

> 维护规则：每次 worker 接入或合并后更新本表；新增行必须同时写「写者位置 / ID / 父 / 证据」；生产 D2 没有 run 证据不得改 ✅。

### 5.9 回放就绪（D1 强制 · worker owner 职责）

> **2026-12-02 补**：此前 §5.8 只写血缘、§18.4 又把「D2 门控适配」整体列为平台前置，
> 导致功能 owner 合理地认为回放不属于自己，实际结果是：5 个已接新链的 worker 里
> **3 个无法回放**（morning / midday / broadcast_evening），D2 全部卡住。
> 同日晚 PR #227 已补齐三件套并从 `REPLAY_READY_AGENTS` 放行，D1 回放门槛已过；
> D2 仍受切片 producer（`global_markets` / `morning_report` / `intraday_sectors` / `brief_evening`）与案例/GT 限制。
> 自本节起口径唯一：**共享回放机制归平台，单个 agent 的回放归该 worker 的 owner，且必须在 D1 内完成。**

#### 5.9.1 为什么 D1 就要做回放

`flag_gate` 只接受 `REPLAY_READY_AGENTS` 内的 agent，未登记直接 `replay_unsupported:<agent>` fail-closed
（`iterate/flag_gate.py`）。因此：

- 没有回放 → 没有 D2 证据 → 不能开影子/灰度 → 新链永远停在「代码已合并、flag 关」；
- 回放不是「测试辅助」，而是 **D2 的唯一取证通道**。

#### 5.9.2 回放三件套（缺一不可）

| # | 件 | 位置 | 验收 |
|---|---|---|---|
| 1 | adapter | `iterate/adapters.py` 的 `ITERABLE_AGENTS[<agent_id>]`（`module_path` / `run_entry` / `data_deps` / `ground_truth_kind`） | `flag_gate --agent <id>` 能通过 argparse choices |
| 2 | state 构造 | `iterate/replay_runner.py::_build_state` 有该 agent 分支 | 不再落入 event 的 `messages` 兜底形状 |
| 3 | 切片读取 | `iterate/replay_layer.py` 的隔离/读取 + `window_before` 必需字段 | 回放全程不触网、不写库、不读生产缓存 |

登记进 `REPLAY_READY_AGENTS` 必须三件同时满足；**只加集合不加分支 = 伪造 gate 证据，禁止**。

adapter 还必须声明 `case_sources`（D2 产片源，见 `iterate/case_sourcers.py`）；`case_sources=()` 时
owner 需用 `scripts/build_iterate_cases.py` / `build_case` 手工产片，并在 Packet 里写明产片方式。

#### 5.9.3 切片最小字段（按输出契约）

| 输出契约 | agent | `window_before` 必需字段 | 状态 |
|---|---|---|---|
| `MarketTraceResult` | review | `market_snapshot`（完整 `MarketTraceSnapshot`）、`cls_telegraph`、`global_markets` | 已接线 |
| `RankingArtifact` | wind_leader | `market_snapshot`（榜单由 `/internal/wind-leaders` 切片提供） | 已接线 |
| `AttributionArtifact` | sector_trace | `cls_telegraph`、`market_snapshot` | 已接线 |
| `BriefingEnvelope(MorningBody)` | morning | `market_snapshot`、`cls_telegraph`、`global_markets`（事件库缺失须显式降级；global producer 待定） | 已接线（D1；`global_markets` producer 待定） |
| `BriefingEnvelope(MiddayBody)` | midday | `market_snapshot`、`morning_report`、`intraday_sectors`（后两者 producer 待定） | 已接线（D1；reader 按类型+日期命中，字段缺失 None） |
| `BriefingEnvelope(EveningBody)` / `DualLayerScript` | evening / broadcast_evening / midday_broadcast | evening/broadcast：`market_snapshot`、`brief_evening`；midday_broadcast：`market_snapshot`、`midday_report`（与 `get_analysis_report("midday")` 对齐；producer 待定） | 已接线（D1；`brief_evening` / `midday_report` producer 待定） |
| `RankingArtifact` | hot_burst / trend_score | 榜单条目快照（`items` + `as_of`） | 待定义 |
| `AttributionArtifact` | alert / stock_trace | 事件链（触发→传导→暴露→重定价）+ 快照 + 电报 | 待定义 |
| `ScoreCard` | rhythm_master | 前一日节奏卡 + 当日快照 | 待定义 |
| `ReportArtifact` | event_analyst | `market_snapshot` + `cls_telegraph` + `industry_graph` + `meta.trade_date` | 已批准（2026-12-02，`PREREQ-EVENT-CONTRACT`） |
| `ReportArtifact` | stock / sector | 快照 + 电报（另需 `industry_graph`） | 待定义 |

> 「待定义」不等于可以跳过：owner 在 Packet 里写 `slice_field: UNSPECIFIED`，先提交最小切片契约提案
> （字段名 + 数据来源 + 时间边界），由平台 owner 批准后再实现。**不得用实时数据 / 生产缓存兜底回放。**
>
> 2026-12-02 波次 1：morning / midday / broadcast_evening 的 reader 已接线，三者可进入 D1；
> 切片字段的 producer 仍未落地，D2 前必须先补 producer 与案例/GT，不能把「已接线」写成「D2 已通过」。

#### 5.9.4 归属与防冲突

- **平台 owner（尹辰）**：`replay_runner.py` 的调度骨架、`replay_layer.py` 的通用隔离、`flag_gate` 与评分器、
  `REPLAY_READY_AGENTS` 的集合结构。
- **功能 owner**：自己 agent 的 adapter 条目、`_build_state` 分支、`data_deps` 与切片字段、3 个冻结案例 + GT。
- 同一 PR 只能新增自己 agent 的分支/条目；禁止重排集合、禁止改别人的分支。
- `iterate/` 下的共享文件属黄区（§3.1），改动需平台联审；同一周多人要改时，按「一人一 PR、一次只加一个 agent」串行合并。

#### 5.9.5 D1 / D2 判定口径（补强）

| 阶段 | 新增判据 |
|---|---|
| D1 | `python -m aistock_agent.iterate.flag_gate gate --agent <id> --flag <flag> --case-ids <占位>` 不再返回 `replay_unsupported`（返回 `no_cases` 即视为回放已就绪） |
| D2 | 该 agent 已登记 `REPLAY_READY_AGENTS`；3 个冻结案例 + 人工签核 GT；`flag_gate` exit 0；两臂不同时为 0 |

#### 5.9.6 验收命令（owner 自测）

```bash
# 1) 回放链路（尚无案例时应为 no_cases，不得是 replay_unsupported）
python -m aistock_agent.iterate.flag_gate gate \
  --agent <agent_id> --flag <flag_name> --case-ids <占位>

# 2) 真实门控（≥3 案例）
python -m aistock_agent.iterate.flag_gate gate \
  --agent <agent_id> --flag <flag_name> \
  --case-ids case_a,case_b,case_c --data-dir data
# exit 0 = 可开；exit 1 = 存在退化案例；exit 2 = fail-closed
# 证据写入 data/flag_gates/<flag>_<timestamp>.json
```

#### 5.9.7 禁止

- 把 agent 加进 `REPLAY_READY_AGENTS` 但没有 `_build_state` 分支或切片读取；
- 回放期触网、写库、读生产缓存，或用当日实时数据补齐切片；
- 案例为空 / GT 无签核时声称 D2 通过；
- 删除或弱化 `replay_unsupported` fail-closed 与 PIT 断言。

#### 5.9.8 回放隔离探查清单（所有 worker owner 必做）

> 2026-12-02 补：回放不是「只加 adapter + `_build_state` 分支」。以下清单来自 review / wind_leader /
> morning / midday / broadcast_evening 的实测缺口；每个 worker owner 在 D1 内逐项核对，漏一项就是
> 「能跑但触网 / 写库 / 读生产缓存」的伪回放。

1. **按真实读路径探查，不按 `data_deps` 猜**：
   `rg "_get_dict|_request\\(|_post_request|httpx|RedisPool|get_cached_|set_cached_" src/aistock_agent/agents/workers/<worker>.py`。
2. **直连 httpx 的读方法必须显式登记**：绕过 `NodeApiClient.get/get_list` 的方法（如 `get_intraday_sectors`
   走 `_get_dict`）必须进 `_SERVICE_ISOLATION_TARGETS`，不得以「经 get 间接隔离」列入豁免名单。
3. **from-import 绑定名要单独 patch**：worker 顶层 `from ... import get_cached_briefing / archive_morning /
   write_run_archive` 时，patch 源模块拦不到；必须把 `aistock_agent.agents.workers.<worker>.<name>` 登记进
   缓存读隔离 / 副作用 no-op 清单。
4. **缓存键含「当前日期」的读一律隔离**：如 `get_cached_briefing` 用 `shanghai_today()` 拼 key，回放历史
   案例会读成「今天」的缓存 → 必须返回 `None`，不得读生产缓存。
5. **归档 / 影子写入一律 no-op**：`archive_*`、`write_run_archive` 在回放中不得写 `docs/agent-outputs/**`；
   只保留返回给 evaluator 的 `final_response` / `structured`。
6. **切片字段缺失 = `UNSPECIFIED` + 平台批准**：字段名、数据来源、时间边界写进 Packet；代码只实现
   「字段存在则读、缺失返回 `None`」的 fail-closed 读取，不得用实时数据 / 生产缓存兜底。
7. **验收必须证明无网络**：对 `NodeApiClient._request` 建 spy，回放调用后 `assert_not_called`；不能只断言
   返回值为 `None`。

---

## 6. Flag 规范（决定 3）

### 6.1 存量命名（只读，不再新增）

> **16 个 worker 全部接入后 env 会爆炸，新增行为一律走 §6.3 capability 枚举。**
> 下表只用于识别历史 flag，不得按此模式继续加开关。

| 存量 flag | 作用 | 默认 |
|---|---|---|
| `<profile>_research_enabled` | 正式启用研究链 | false |
| `<profile>_research_shadow` | 只跑研究/账本，输出走旧链 | false |
| `<profile>_judgment_enabled` | 不接研究、只启用契约/单写者/投影时使用 | false |
| `<profile>_judgment_shadow` | 契约/投影影子对比 | false |

示例：`morning_judgment_enabled`、`morning_judgment_shadow`。morning 不接研究，因此不使用 `morning_research_*`。

### 6.2 规则

1. 默认必须 `False`；新增行为不得默认改变生产输出。
2. 一个 flag 只控制一个可归因行为；禁止“一个 flag 同时改 prompt、工具、预算”。
3. flag 只在 worker/profile 边界读取；`research/` 内部不直接读 `settings`。
4. manifest 声明 flag 依赖；例如 sufficiency gate 依赖 A2 开启。
5. 禁止 master flag 一开、子 flag 静默失效；用 `_EnhancementPlan` 式显式 stage plan。
6. 开正式 flag 前必须有影子归档 + `flag_gate` exit 0。
7. 回滚只关 flag，不回滚代码。
8. shadow flag 只控制影子数据生产（研究是否跑、candidate 是否生成），与展示层解耦；统一评测台（§8.6）合并展示所有 worker 影子，不改变任何 shadow flag 的语义；禁止因展示层合并而删除、合并或关闭 shadow flag。

### 6.3 Flag 收敛规则（避免 16 个 worker × N 个布尔）

禁止给每个 worker 的每个能力都加一个布尔；16 个 worker 接入后 env 会爆炸。按下面收敛：

1. **manifest 是唯一真源**：每个 worker 在 `manifest.yaml` 声明 `capabilities`、`rollout`、`status` 与契约；档位（0/1/1B/2/3/4）记录在 §11.0 与 `integration-status.md`，不写进 manifest（`WorkerManifest` 无 `tier` 字段且 `extra=forbid`，写了会校验失败）。代码读 manifest，不读逐 worker 布尔。
2. **capability 级枚举，而不是 worker 级布尔**：
   - `RESEARCH_KERNEL_MODE=off|shadow|active`（2/3 档 worker）
   - `BRIEFING_CONTRACT_MODE=off|shadow|active`（morning/midday/evening）
   - `INTERACTIVE_ANALYSIS_MODE=off|shadow|active`（stock/sector/wind_leader/trend_score/hot_burst）
   - `ATTRIBUTION_MODE=off|shadow|active`（alert/stock_trace/sector_trace）
   - `INSIGHT_MODE=fast|fast_shadow_deep|full`（自选股洞察）
   - `METHOD_CARD_MODE=off|inject|drive|ab`
   - `LINEAGE_MODE=off|write|enforce`
   - `SHADOW_ARCHIVE_MODE=off|on`
3. **例外只允许一个覆盖入口**：`AGENT_OVERRIDES_JSON='{"midday":"shadow"}'`；默认 `{}`。没有例外就不写 env。
4. **全局 kill switch**：`ALL_AGENT_ROLLOUT=off` 优先级最高，用于一键回滚；不需要逐个关 worker。
5. **flag 生命周期**：新增 flag 必须有 owner、默认值、D4 删除日期；D4 后必须删除布尔，不能永久保留。
6. **config 与 flag 分离**：阈值、预算、轮次属于 config（如 `*_token_budget`、`*_max_rounds`），不是 rollout flag；不要把“调参”混进“开关”。
7. **CI 门禁**：新增 worker 级布尔必须说明为什么 capability 枚举不够；否则拒绝。新增 flag 必须同时更新 manifest 与本节的枚举表。

---

## 7. Worker Manifest

### 7.1 位置

每个 worker 一个文件：

```text
src/aistock_agent/agents/workers/<name>.manifest.yaml
```

避免 16 人改同一个中央 registry。

### 7.2 模板

```yaml
id: morning
owner: morning-team
entry: aistock_agent.agents.workers.morning:run
status: legacy            # legacy | shadow | active | retired
triggers:
  - type: cron
    job: run_morning_job
  - type: interactive
    intent: morning
contracts:
  input: morning_snapshot   # 现有快照，后续契约化
  output: BriefingEnvelope.v1
  profile: briefing_morning  # 可选；与 judgment_profile 不同名时显式声明
capabilities:
  briefing_contract: BRIEFING_CONTRACT_MODE
  research_kernel: RESEARCH_KERNEL_MODE
rollout:
  mode_flag: BRIEFING_CONTRACT_MODE
  override_key: morning
flags: {}                  # 仅例外；禁止 worker 级布尔（见 §6.3）
research_kernel: t1        # none | t1 | a2 | full
depends_on:
  - research.contracts
  - projection.briefing
legacy:
  adapter: legacy_morning
  callers: [scheduler_morning, interactive_morning]
  delete_when: D4
degradation:
  research_failure: legacy
  contract_invalid: insufficient
```

### 7.3 校验规则

- `id/owner/entry/status/triggers/contracts/capabilities` 必填；`flags` 可选，默认空。
- `entry` 必须指向真实可调用对象。
- `flags` 只允许例外；若出现 worker 级布尔，必须在 `depends_on` 或注释里说明为什么 capability 枚举不够。
- `capabilities` 的值必须是 §6.3 的枚举名，不允许写 `true/false`。
- `research_kernel` 只能是 `none | t1 | a2 | full`。
- `contracts.profile` 与 `judgment_profile` 可不同名；下游按 `judgment_profile` 聚合血缘。
- `status=active` 时旧链必须只读；`status=retired` 时旧链文件必须可删除。
- `status` 表达输出归属而非进度：D1（代码合并、flag 关）仍为 `legacy`，影子开启后改 `shadow`，正式 owner 才改 `active`。
- `rollout.override_key` 必须等于 worker 调用 `resolve_capability(settings, <profile>, ...)` 时传入的 profile，否则 `AGENT_OVERRIDES_JSON` 静默失效。
- 同一输出出口最多一个 active owner，最多一个 shadow owner。

---

## 8. 影子归档与统一评测台

### 8.1 用途

影子 = 新链路后台跑，用户看不到；归档 = 保存 baseline/candidate、证据、指标，供对比和回滚。

架构升级期：旧链 vs 新链。  
迁移完成后：当前生产 vs 候选版本（champion/challenger），用于模型/prompt/方法变更。

### 8.2 存储

```text
docs/agent-outputs/runs/<date>/<profile>/<run_id>.json
```

### 8.3 字段

```json
{
  "run_id": "...",
  "profile": "morning",
  "role": "shadow",
  "as_of": "...",
  "data_cutoff": "...",
  "snapshot_id": "...",
  "flags": {"morning_judgment_shadow": true},
  "baseline": {
    "variant": "legacy_morning",
    "output": {},
    "metrics": {"tokens": 0, "latency_ms": 0}
  },
  "candidate": {
    "variant": "morning_contract_v1",
    "output": {},
    "evidence_ledger": {},
    "metrics": {"tokens": 0, "latency_ms": 0}
  },
  "comparison": {
    "changed": true,
    "notes": []
  }
}
```

### 8.4 规则

- 影子数据不得进入正式页面/正式 API。
- 影子研究使用独立 `TokenMeter`，不得挤占 baseline 预算。
- 统一报告对比评测台（§8.5–§8.6）是唯一生产展示入口，只读 archive，不直接读生产库；单 agent 单页 HTML 仅作调试，不作为验收证据。
- 旧链删除后 archive 保留，`baseline` 字段改为“当前生产版本”。

### 8.5 工作台与评测台的运行位置（2026-12-02 跨会话约定）

生产真源在华为云服务器，本地 `docs/` 只是工作副本；`docs/agent-outputs/runs/` 是 gitignore 的生产归档，本地默认没有。

| 场景 | 位置 / 命令 | 说明 |
|---|---|---|
| 服务器静态服务 | `cd /home/aistock/aistock-agent-py/docs && python3 -m http.server 8899 --bind 127.0.0.1` | 已运行则跳过；用 `ss -ltnp` 确认 8899 端口 |
| 成员统一入口 | `ssh -L 8899:127.0.0.1:8899 aistock@121.37.46.229` → `http://127.0.0.1:8899/项目工作台.html` | 所有成员统一用这一条；页面读服务器 `docs/`，评测台永远是服务器最新生成 |
| 本地需要评测台 | 直接打开 `http://127.0.0.1:8899/统一报告对比评测台.html` | 生产证据以服务器 8899 页面或服务器归档为准 |
| Langfuse | `ssh -L 3020:127.0.0.1:3020 aistock@121.37.46.229` → `http://127.0.0.1:3020` | 只绑服务器内网 |

硬规则：

- 所有成员统一通过 8899 隧道访问；**不要在本地另起静态端口作为团队入口**。
- `统一报告对比评测台.html` 是生成物（gitignore），不得用本地文件覆盖服务器生成物。
- 服务器 8899 不可用时先查进程/端口，修复后继续用 8899；不要用本地静态页面替代生产工作台。

### 8.6 评测台数据链路（落库即刷新）与 flag 解耦

> 2026-12-02 起，review 不再每次双跑单独产一份 HTML；所有出报告 worker 的影子统一进一个评测台，单点 HTML 降级为调试工具。

**生成机制**：

```text
worker 影子归档 → write_run_archive(...) 写 docs/agent-outputs/runs/<date>/<profile>/<run_id>.json
                → 写成功后自动调 shadow_console.refresh_shadow_console()
                → 扫描 runs 目录 → 重生成 docs/统一报告对比评测台.html
```

- 幂等：重复扫描结果一致（除生成时间戳）；刷新失败只告警，绝不阻断归档/主报告链路。
- `file://` 打开时 JS 不能扫本地目录，所以必须是服务端预生成的静态 HTML（“打开即最新快照”）。
- 生产入口见 §8.5；本地 runs 为空时 0 卡，不能当生产证据。

**外层统一、内层分类**：

| 层 | 规则 |
|---|---|
| 外层 | 所有影子必须写 `ShadowComparisonEnvelope`（`extra=forbid`），字段见 `research/contracts/shadow.py` |
| 内层 | `content_type` 四类：`briefing_v1` / `markdown` / `dual_layer` / `json`；评测台按类型分派渲染 |
| 新 agent | 只声明自己的 `content_type`，不改评测台渲染逻辑；`slot` 仅简报类填 `pre/mid/post`，其余 `null` |

**与 flag 的关系**：评测台只消费 archive，不生产影子。`review_research_shadow` / `review_shadow_full_report` 等 shadow flag 仍是数据生产开关——前者控制研究循环是否跑，后者控制是否生成完整 candidate 并写入 RunArchive；删除或合并它们会导致评测台对应侧无内容（见 §6.2 规则 8）。A2 正式开关（如 `review_on_demand_search`）与影子互斥，开启后输出即正式结论，不再产 baseline/candidate 对比。

**单 agent 单页**：`scripts/render_review_shadow.py` 等仍可保留为调试工具，但 D2 验收只认统一评测台。

---

## 9. 完成定义 D1–D4（决定 6）

| 阶段 | 必须满足 | 证据 |
|---|---|---|
| **D1 接入完成** | 契约、provenance、单写者、正常/partial/insufficient/timeout 测试、flag 默认 false | 测试输出、contract diff |
| **D2 影子通过** | ≥3 个冻结案例（GT 人工签核）、影子归档、统一评测台可见（§8.6）、`flag_gate` exit 0；**该 agent 回放三件套已齐（§5.9）**；两臂同为 0 分 / insufficient 不算通过 | archive 路径、gate 证据文件、签核记录、评测台证据 |
| **D3 正式 owner** | 灰度 100%、旧链只读、回滚演练 | 灰度记录、回滚日志 |
| **D4 旧链删除** | 稳定 N 个交易日、无调用方、cron/路由/adapter/测试删除 | 删除 PR、调用方搜索为空 |

**禁止把 D1 当 D3**：代码合并、测试绿、flag 关，只能算 D1。

### 9.1 分档验收（接入档位 0–4）

> 档位定义见 §11.0。D1–D4 是通用门槛，不同档位的最小证据如下。

| 档位 | D1 接入完成 | D2 影子通过 | D3 正式 owner | D4 旧链删除 |
|---|---|---|---|---|
| 0 档 | manifest 可导入、零行为变化 | 不要求 | 不要求 | manifest 保留 |
| 1 档 | 契约/provenance/单写者/投影/降级测试 + **回放三件套（§5.9）** | ≥3 冻结案例 + 影子归档 + 统一评测台（§8.6）+ `flag_gate` | 灰度 100% + 回滚演练 | 旧链只读 N 个交易日后删除 |
| 1 档-B | 1 档 + 证据锚定/并行降级/硬截止测试 | 同 1 档 | 同 1 档 | 同 1 档 |
| 2 档 | 1 档 + 账本/歧义/1 轮补搜/充分性/超时测试 | ≥3 案例 + 影子归档 + 统一评测台 + gate | 灰度 + 旧链只读 | 删除旧链 |
| 3 档 | 2 档 + 多轮/门禁/回改/协作/风险测试 | 统一评测台全文 + gate + 回放 | 灰度 + 回滚 | 删除旧链 |
| 4 档 | fast 回归 + deep 影子 + 两阶段写一致性 + parent/relation 测试 | fast 生产观察 + deep 统一评测台 + gate | fast 100% + deep 灰度 | 删除旧 fast/deep 分支 |

**D2 门控适配器（平台前置）**：`flag_gate` 需要按输出类型提供评分器，否则 Worker Packet 只能标 `BLOCKED-ON-PLATFORM`，不得伪造 `exit 0`。

| 输出类型 | 评分器 | 无适配器时 |
|---|---|---|
| `RankingArtifact` | top-k 命中率 / NDCG@k（确定性） | archive-only 对比 top-k 变化，仍不够则 BLOCKED |
| `BriefingEnvelope` | 关键字段 diff（headline/scenarios/invalidators/parent） | 固定 fixture 字段 diff |
| `DualLayerScript` | display_report/podcast_brief 字段 diff | 固定 fixture 字段 diff |
| `ReportArtifact`（event / stock / sector） | event：归因评分文本**优先取 `structured.report_text`**（缺失回退 `final_response`，避免拿 150 字播报摘要当长文评分导致假退化）；sector：summary/sections 关键词覆盖 | 固定 fixture 断言 |
| `AttributionArtifact` | primary_cause / confidence / source 一致性 | 固定 fixture 断言 |
| `MarketTraceResult` | 现有 review 评分器 | 已有 |

**1 档-A 的 timeout 语义**：不接硬截止；`timeout` 指上游数据/LLM 异常 → 回退旧链输出 + candidate `status=insufficient`。硬截止只属于 1 档-B / 2 档以上。

---

## 10. PR 材料与门禁（决定 7）

### 10.1 PR 必备

- manifest diff 与 owner。
- 影响 profile 列表。
- flag 名称、默认值、依赖。
- 契约/provenance 变化及兼容策略。
- 正常/partial/insufficient/timeout 测试。
- 影子或 `flag_gate` 证据（开正式 flag 时）。
- 回滚方法（关哪个 flag）。
- **服务器上线操作（组长执行）**：必须写清需要改哪个服务器 env 文件、加哪些变量/取值、重启哪条 PM2 进程、怎么验证统一评测台出卡；模板见 §10.4。
- 旧链调用方与删除条件。
- token/延迟变化。
- 改动范围自查（是否越红区）。

### 10.2 轻量 CI 规则

1. 改动 worker 必须有 manifest。
2. manifest 字段齐全，entry 可导入。
3. 开关默认 off/false；新增行为必须走 manifest 的 `capabilities` + §6.3 枚举，新增 worker 级布尔需 CI 说明理由。
4. 改动文件必须在绿区；红区改动必须有平台 packet 标记。
5. `research/` 不得 import `projection/`。
6. 不新增无消费者的 reducer/state 字段。
7. 新开关必须有对应测试；影子模式必须有 archive 写入测试或说明。
8. **回放一致性（§5.9）**：`REPLAY_READY_AGENTS ⊆ iterable_agent_ids()`；每个 ready agent 必须在
   `_build_state` 有非兜底分支；adapter 已登记但未 ready 的 agent 必须出现在 `integration-status.md`
   的「回放就绪」行，否则 CI 失败。禁止只改集合不改分支。

### 10.3 人工门禁

- 红区改动：平台 owner + 失败案例/失败测试。
- D2：影子归档 + 统一评测台可见 + flag_gate。
- D3：回滚演练 + 旧链只读确认。

### 10.4 合并后服务器上线（组长执行）

> **2026-12-02 补**：代码合并 ≠ 评测台可见。midday / evening / wind_leader / broadcast 已接新链，
> 但服务器 `.env.production` 没打开对应开关，统一评测台一直没有它们的影子卡片。
> 自本节起，**每个接入 PR 必须附带「服务器上线操作」；合并后由组长在服务器执行并回填证据。**

**标准步骤**：

1. 服务器拉代码：`cd /home/aistock/aistock-agent-py && git pull`。
2. 编辑服务器 `/home/aistock/aistock-agent-py/.env.production`，按 manifest 的 `capabilities` + §6.3 枚举打开开关；**先 `shadow`，不要直接 `active`**。
3. 只想开单个 worker 时，用 `AGENT_OVERRIDES_JSON` 覆盖，避免同一枚举下的其他 worker 一起开：
   `AGENT_OVERRIDES_JSON='{"midday":"shadow"}'`。
4. 重启并固化环境：`pm2 restart aistock-agent --update-env && pm2 save --force`。
   - 必须带 `--update-env`：PM2 保存的旧环境（含空值变量）优先级高于 `.env.production`，不带会读到旧值。
5. 验证：
   - 日志出现该 worker 的 shadow 记录（如 `morning_judgment_shadow`、`briefing_contract_shadow`、`wind_leader_shadow`）；
   - `docs/agent-outputs/runs/<date>/<feature>/*.json` 出现新文件；
   - 8899 统一评测台出现对应 feature 卡片（§8.6）。
6. 回填证据：PR 或任务表记录「开关名 / 取值 / 重启时间 / 首条影子归档路径 / 评测台截图或字节数」。

**已接 worker 开关对照**：

| worker | 开关（`.env.production`） | 影子取值 | 说明 |
|---|---|---|---|
| review | `REVIEW_RESEARCH_SHADOW` + `REVIEW_SHADOW_FULL_REPORT` | `true` + `true` | 存量布尔；只开前者不产评测台 candidate |
| morning | `MORNING_JUDGMENT_SHADOW` + `MORNING_T1_SHADOW` | `true` + `true` | 两个影子独立，可分别开 |
| midday / evening / broadcast | `BRIEFING_CONTRACT_MODE` | `shadow` | 共用一个枚举；只开单个用 `AGENT_OVERRIDES_JSON` |
| wind_leader | `INTERACTIVE_ANALYSIS_MODE` | `shadow` | 只影响 interactive 分析类 worker |
| 后续 1 档 worker | 按 manifest `capabilities`：`INTERACTIVE_ANALYSIS_MODE` / `ATTRIBUTION_MODE` / `LINEAGE_MODE` / `SHADOW_ARCHIVE_MODE` | `shadow` / `on` | 以 manifest 为准，不新增 worker 布尔 |

**回滚**：从 `.env.production` 删除或改回 `off`/`false` → `pm2 restart aistock-agent --update-env && pm2 save --force`；不需要回滚代码。

**验证失败排查顺序**：开关拼写 → 是否带 `--update-env` → manifest `capabilities` 名是否一致 → 该 worker 当天是否已有触发（cron/事件）→ 归档目录权限。

---

## 11. 迁移顺序与深度 profile 白名单（决定 8）

```text
review（3 档样板，D1 完成）
  → morning（2 档轻量研究，T1 影子已实现）
  → event（2 档候选，先评估）
  → 其他 worker（按 §11.0 档位：0 档 / 1 档）
```

### 11.0 改造档位矩阵（深度 × 速度，2026-12-01 修订）

> 先按“深度 × 速度”评估，再选接入包；**0–4 档不是线性升级，4 档不是比 3 档更高级**。

**速度轴**

| 级别 | 定义 | 典型 |
|---|---|---|
| S0 实时 | 首屏/卡片 <3s | 异动提醒、自选股洞察首屏、chat 轻问答 |
| S1 交互 | 3–15s | 个股/板块/风口/趋势/机构调研、chat 深问 |
| S2 定时窗口 | 必须在固定时点前完成 | 晨报 08:58、午报 12:15、晚报、节奏 |
| S3 后台 | 分钟到十分钟，无用户等待 | review full、sector_trace、stock_trace、iterate |

**深度轴**

| 级别 | 定义 | 典型 |
|---|---|---|
| D0 确定性 | 无 LLM 或仅格式化 | iterate、节奏证据、板块批量预判 |
| D1 单次生成 | 一次 LLM/一次 ReAct，无账本 | 个股、板块、风口、趋势、机构调研、午报、播报 |
| D2 受约束归因 | 结构化输出 + 校验 + 规则兜底 + 证据锚定，不主动多轮检索 | 异动提醒、stock_trace、sector_trace、自选股洞察 fast |
| D3 轻研究 | 账本 + 歧义 + 1 轮定向补搜 + 轻量充分性 | 晨报、event（升级后）、预见 lite |
| D4 深研究 | 多轮 + 门禁 + 回改 + 协作 + 跨模块 | review、预见 full |

**每个 worker 的评估与档位**

| worker | 触发/界面 | 速度 | 深度 | 建议档位 | 理由 / 必接 |
|---|---|---|---|---|---|
| general/chat | 交互 | S1 | D1 | 0 档 | 无报告产出；deep 分支直接调 1 档 worker |
| stock | 交互 | S1 | D1 | 1 档 | 行情+基本面+新闻，需 provenance |
| sector | 交互 | S1 | D1 | 1 档 | 龙头/资金，需 provenance |
| wind_leader | 交互/定时 | S1–S2 | D1 | 1 档 | 榜单+匹配来源，需 provenance |
| trend_score | 交互/定时 | S1–S2 | D1 | 1 档 | 评分+维度，需 provenance |
| hot_burst | 交互/定时 | S1–S2 | D1 | 1 档 | 机构调研数据，需 provenance |
| alert | 交互 SSE | S0 | D2 | **1 档-B** | 3 子 agent 并行 + master；需证据锚定、并行降级、硬截止；不接多轮 |
| midday | 定时 12:05 | S2 | D1 | 1 档 | 单次 ReAct + 晨报上下文；可升 2 档 |
| midday_broadcast | 定时 12:15 | S2 | D1 | 1 档 | 单次对话生成，只投影 |
| broadcast | 定时/事件 | S2 | D1 | 1 档 | 单次对话生成，只投影 |
| rhythm_master | 定时 4 时点 | S2 | D0–D1 | 1 档 | 确定性证据 + 结构化 LLM |
| sector_trace | 事件 | S3 | D2 | **1 档-B** | 结构化归因 + 校验；可升 2 档加事件补证 |
| stock_trace | 事件 | S3 | D2 | **1 档-B** | 结构化归因 + 校验；可升 2 档加新闻补证 |
| prediction（板块） | 事件级联 | S2–S3 | D1–D2 | 1 档 | 单次预判 + confidence 门 |
| morning | 定时 08:50 | S2 | D3 | **2 档** | T1 账本+1 轮补搜+轻量充分性；08:58 硬截止 |
| event | 交互/定时 | S1–S2 | D2–D3 | **1 档-A 底座（本轮）→ 2 档候选** | 5 段流水线 + 传导/历史工具；本轮只接契约/血缘/影子/flag，2 档升级需账本+PIT（§17.2） |
| prediction（大盘/foresight） | review_done | S2–S3 | D3–D4 | **2 档候选→3 档** | 需历史预判+跨期检索+账本 |
| review | 定时 15:30/18:30 | S2–S3 | D4 | **3 档** | 多轮+门禁+回改+协作+跨模块 |
| insight（自选股洞察） | 事件/卡片 | S0 + S3 | D2 + D3 | **4 档** | fast 先出 provisional，deep 后修 |
| iterate | 定时/事件 | S3 | D0 | 0 档 | 纯代码+LLM 分析，无首屏 |
| sector_wind_prediction batch | 定时 19:30 | S3 | D0–D1 | 0 档 | 批量预判，后台 |
| global_importance_evaluation | 后台 | S3 | D1 | 0 档 | 单次评估，供事件链消费 |

**接入包**

| 包 | 适用 | 必接 | 可选 | 禁止 |
|---|---|---|---|---|
| **0 档：只登记** | S3/D0，后台无报告 | manifest | 输出契约化 | 研究 |
| **1 档：契约/投影** | S0–S2 / D0–D1 | 契约、provenance、单写者、投影只读、flag、影子归档、显式降级 | 账本只记录、lineage | 多轮研究、debate |
| **1 档-B：实时归因** | S0–S1 / D2 | 1 档 + 证据锚定 + 并行降级 + 硬截止 | 账本只记录 | 多轮检索、debate |
| **2 档：轻研究** | S2 / D3 | 1 档 + 账本 + 歧义 + 1 轮补搜 + 轻量充分性 + 独立 meter | lineage | debate/revision/collab |
| **3 档：深研究** | S2–S3 / D4 | 2 档 + 多轮 + 门禁 + 回改 + 协作 + 统一评测台全文 + runbook | 跨期检索、facts | 默认 9 席位 |
| **4 档：快+深** | S0/D2 + S3/D3 | 1 档-B + 2/3 档双 lane + 两阶段写 + parent/relation | deep 复用 2/3 档 | 两个 writer、两份结论 |

> 4 档是“实时 + 深研”组合包，不是比 3 档更高的等级；review 是 3 档，alert 是 1 档-B，二者不可互相替代。

**研究内核复用方式（2026-12-02 补）**：2/3 档共用同一套 `research/` 组件，按 profile 参数（轮次、工具组、预算、输出契约）接入；**禁止复制 review 的 stage 代码或 prompt**。1 档不得为“对齐 review”私自接 debate/revision/collaboration；如确有深度需求，按 §11.2 升 2 档 Packet 立项。review 能力的 A/B/C 分层与复用边界见 §11.6。

### 11.1 必须接研究内核（2 档 / 3 档）

- **review**：3 档（D4，T2 全链），D1 完成，D2 未核实（仓库内无生产影子 run 证据）。
- **morning**：2 档（D3，T1 轻量），不接 3 档/T2 全链；只做证据账本、歧义识别、1 轮定向补搜、轻量充分性与单写者。
- **event**：2 档候选（D2–D3）；评估后决定是否抽共享传导链，不强行接 3 档全链。
- **prediction foresight**：2 档候选→3 档；先补历史预判检索、父子关系、证据账本。

> runner 现在有 review（T2/3 档）和 morning（T1/2 档）两个消费者；T1 用于验证“轻量研究”是否可复用，不把 morning 变成第二个 review。

### 11.2 默认 1 档：契约/投影（含 1 档-B）

- **1 档-A（单次生成）**：stock、sector、wind_leader、trend_score、hot_burst、midday、midday_broadcast、broadcast、rhythm_master、prediction（板块）。
- **1 档-B（实时归因）**：alert、sector_trace、stock_trace。
- 这些默认 1 档；如果负责人要接研究内核，按 2 档 Packet 立项（账本 + 1 轮定向补搜 + 轻量充分性 + 单写者），不得直接跳 3 档。
- morning 已升到 2 档（见 §12），不再属于本类。

### 11.3 4 档：快 + 深双档（自选股洞察模式）

适用：既要求首屏快、又需要在高价值事件上做深度研究的场景（自选股洞察、个股异动解读）。

**两条 lane：**
- **fast lane**：冻结上下文 + 确定性候选 + 1 次 LLM 受约束选择 + 规则兜底；目标 3–5s；输出 `status=provisional`；不启用无界搜索。
- **deep lane**：复用 2 档或 3 档 runner；目标 60–120s；输出 `confirm` / `revise`。

**确定性路由（禁止用 LLM 决定要不要 deep）：**
- 无缓存 / 快照未就绪；
- 异动严重度高；
- 用户追问“为什么”；
- fast 置信度低或证据不足；
- 定时后台补跑。

**两阶段写同一 artifact：**
- fast 先写 `status=provisional`；
- deep 后写 `parent_judgment_ids` + `relation`（confirm / revise）；
- 只能有一个 writer；不得新增第二份并列结论。

**UI：**
- fast 卡片标注“初步，分析中”；
- deep 回来后原地更新；
- 不得同时展示两个互相矛盾的结论。

**flag（capability 枚举，不新增 worker 布尔）：**
- `INSIGHT_MODE=fast_shadow_deep` 先影子，`full` 再灰度；单 worker 例外走 `AGENT_OVERRIDES_JSON`；
- fast / deep 使用独立 TokenMeter 与独立 deadline，deep 不得阻塞 fast 首屏。

### 11.4 不需要接（0 档）

- general/chat、iterate、sector_wind_prediction batch、global_importance_evaluation。
- 0 档只留给**无报告产出、纯后台**的 worker；alert、stock、sector、wind_leader、trend_score、hot_burst 都是用户可见输出，已升到 1 档。

### 11.5 候选深度 profile（待评估）

- **prediction foresight**：不是新 agent，是现有 prediction 的 `prediction_foresight_enabled` 模式；需要判断“趋势 vs 暂时”，有跨期检索和证据需求，是 runner 第二消费者的首选候选。接入前先补证据契约与评估门，不直接复制 review 全链。
- prediction 接入前必须补的三件事：
  1. **历史预判检索**：读取同 target 过去 N 条 `PredictionResult`（含到期 hit/miss），不能只靠聚合画像。
  2. **父子关系**：给 `PredictionResult` 增加 `parent_prediction_ids` + `relation`（confirm/weaken/revise/reverse），表达“上次说 X，这次改成 Y”。
  3. **证据账本**：`evidence_ids` 已有，但需并入 `EvidenceLedger` 做 PIT/provenance，确保引用可回放。
- 其他：暂不纳入本期。

### 11.6 review 能力分层清单（复用边界）

> review 是 3 档样板，但“样板”不等于“所有能力都要复制”。按下面三层判断；C 类当前不推广，**但不是永久禁止**，后期可以按条件下沉。

#### A 平台公共层（1 档以上必接，直接复用）

| 能力 | 代码位置 | 接入方式 |
|---|---|---|
| 输出契约 + provenance | `research/contracts/**` | 按 §5.6 选型，adapter 包装 |
| 单写者 | `research/judgment_writer.py` | profile 只写一次判断 |
| 影子信封 | `research/contracts/shadow.py` + `common/run_archive.py` | 统一 `ShadowComparisonEnvelope` |
| 血缘 / relation | `research/lineage.py` + `research/relation_selector.py` | `resolve_persisted_parents` + `select_relation` |
| 回放三件套 | `iterate/adapters.py` + `replay_runner._build_state` + 切片 | D1 必交（§5.9） |
| D2 门控 | `iterate/flag_gate.py` + 评分器 | 按输出类型选评分器（§9.1） |
| 统一评测台 | `common/shadow_console.py` | 落库自动刷新，零接入成本（§8.6） |

#### B 研究内核层（按档位接，不按 review 复制）

| 档位 | 必接组件 | 禁止 |
|---|---|---|
| 2 档（T1） | 证据账本、歧义识别、1 轮定向补搜、轻量充分性、单写者、独立 meter/截止 | 多轮、debate、revision、collaboration |
| 3 档（T2） | 2 档 + 多轮、门禁、回改、协作、风险覆盖、统一评测台全文 | 默认 9 席位议会 |

接入方式：复用 `research/kernel/runner.py` + `research/profiles.py` 的 profile 参数；新 profile 的数字（轮次/步数/超时/token/工具组）必须显式声明，禁止退回模块默认值。

#### C profile 专属层（当前不推广，保留后续推广可能）

| 能力 | 当前归属 | 推广前置条件（满足任一才评估） |
|---|---|---|
| `market_trace` 方法卡与归因 prompt | `prompts/methods/market_trace.yaml` + `review.py` | 该 worker 有同构的“候选×阶段链”结论结构，且方法卡完成参数化 |
| debate / revision / collaboration 的 profile 专属参数 | `research/debate_gate.py`、`local_revision.py`、`collaboration/**` | 先抽成与 `MarketTraceResult` 解耦的通用接口，再按 2/3 档 Packet 立项 |
| review 的长文叙事投影（C13） | `projection/long_form.py` | 下游有同构叙事需求，且投影层只读契约已稳定 |

> **不写死**：C 类不是“永不推广”。后期若要推广，必须先完成“参数化 + 契约化 + 真实 run 验证”，并按对应档位 Packet 立项；禁止直接把 review 的 stage/prompt 复制到其他 worker。可下沉的通用件（如方法卡加载器、stage plan 解析）按平台 Packet 抽到 `research/` 后，其他 worker 才能复用。

---

## 12. morning 决策结果（2026-11-30 修订：接 T1，不接 T2）

### 12.1 决策依据

morning 的定位是**回顾隔夜大盘与亚太股市**，不是发现新信息；但它已经有 ReAct 搜索，缺的是证据账本、多源核验、可证伪情景与显式不足。四个判断：

1. 是否需要发现快照之外的新信息？**不需要无界发现**，盘前数据/隔夜市场已固定。
2. 是否需要多轮补证？**需要但不做全量**：只对 3–5 个高影响/证据冲突事件做 1 轮定向补搜。
3. 是否需要结论可追溯到 evidence_id？**是**。
4. 能否接受额外 30–90 秒与 token 成本？**可以，但必须硬截止**。

结论：morning 接 **T1**：证据账本 → 歧义识别 → 定向补搜 → 轻量充分性 → 单写者；不接 debate / local revision / collaboration / 全量 gap loop（T2）。

### 12.2 morning 接入路径

| 阶段 | 内容 | 用户可见 |
|---|---|---|
| M0 | manifest + RunArchive + 旧输出归档 | 不变 |
| M1 | `MorningBody` / `BriefingEnvelope` 契约 adapter + 单写者 | 不变（影子） |
| M2 | T1 研究影子：evidence → ambiguity → targeted search → sufficiency-lite → writer | 已实现（影子，flag 默认 false） |
| M3 | `morning_judgment_shadow=true` 双栏对比 | 不变 |
| M4 | `morning_judgment_enabled=true` 灰度 | 新输出 |

T1 影子的开关与硬截止（均默认零行为变化）：

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `morning_t1_shadow` | `false` | 开启后旧链照常产出用户可见晨报，T1 后台跑 5 阶段并把候选写入 RunArchive |
| `morning_t1_token_budget` | `0` | T1 独立 TokenMeter 预算；0 = 只观测不设硬限 |
| `morning_t1_deadline` | `"08:58"` | 硬截止（Asia/Shanghai，HH:MM）；非法值回退 08:58，超时回退确定性适配器 |
| `morning_t1_max_searches` | `5` | 定向补搜最多覆盖的歧义事件数 |
| `morning_t1_facts_enabled` | `false` | 证据阶段读取前一交易日 FACT 账本（L3）；只进账本，不直接进播报 |

**不做：**
- 不接 T2 全链（debate / local revision / collaboration / 全量 gap loop）；
- 不把 morning 变成第二个 review；
- 08:58 硬截止，超时回退旧链；
- 独立 TokenMeter，不挤占 baseline；
- 预算待定，参考 review 的真实 token/耗时分布。

### 12.3 MorningBody 规则

- 无有效情景时，输出显式 Scenario：
  ```json
  {
    "label": "无有效情景",
    "trigger_conditions": ["盘前数据不足，无法形成可证伪判断"],
    "expected_path": "不交易，等待盘中确认",
    "invalidator": "出现新的盘前事件或数据"
  }
  ```
- 不允许空 scenarios / 空 invalidators。
- 投影层只能把 `BriefingEnvelope` 映射到现有 dual_layer / podcast_brief，不新增结论。

### 12.6 review / morning 接入踩坑（2026-12 实测）

1. **观测不能打断业务**：`_MeterCallback` 未继承 `BaseCallbackHandler` 导致 review 全量降级（`441c921f`）。callback/meter 必须继承 LangChain base，并补“异常不影响主链”测试。
2. **影子链独立预算**：影子 `TokenMeter` 不得挤占 baseline（`e41663f5`）；`budget=0` 只记账不设限。
3. **PIT 按供应商声明能力**：Tavily 的 `end_date + filter_by_published_date` 会 100% 400（`e41663f5`）；缺失 `published_at` 的证据不入账或标 `low`。
4. **read_source 不占检索预算**：批量读全文耗尽轮次（`d2831cf8`）；限制每轮条数，搜索按国内/海外分流。
5. **影子证据不得泄漏 baseline**：review 影子账本只进 `evidence_ledger`，不进 artifact/markdown（`review.py:2824-2826`）；baseline 输出逐字不变。
6. **降级必须显式**：morning 无有效情景补 `insufficient_evidence`（`e048e9f0`）；review degraded 仍推进降级晚报，不能静默成功。
7. **所有返回路径都要覆盖**：morning 缓存命中 + 全新生成两处都要归档/影子（`morning.py:581/680`）；测试两者都跑。
8. **flag 一次只控制一个行为**：`morning_judgment_shadow` 与 `morning_t1_shadow` 分开；禁止 master flag 一开、子 flag 静默失效。
9. **硬截止 + 超时回退**：morning T1 08:58、review 180s；每档必须有 deadline，超时回退旧链。
10. **单写者 + 血缘**：跨模块必须写 `parent_judgment_ids` + `relation`（`5101200a`、`2e676a72`、`d08997a2`）；投影层不带血缘。
11. **ok 状态需持久化二次确认**：review 还会 DB 读回可追溯报告（`event_consumers.py:198-210`）；不能只看内存 status。
12. **双入口一致**：review `run` vs `run_review`、morning 图节点 vs cron；manifest 必须列全入口，测试覆盖双入口。

---

## 13. 现有 worker 映射

| worker | 触发 | 形态 | 档位 | 输出契约 | 负责人 |
|---|---|---|---|---|---|
| review | cron / review_done / trigger | 研究链 + 单写者 + long_form | **3 档**（全链） | `MarketTraceResult` + `ReviewArtifact` | 王昌泽 |
| morning | cron 08:50 / interactive | ReAct + dual_layer | **2 档**（T1 轻量） | `BriefingEnvelope`（MorningBody） | 尹辰 |
| event | interactive / cron | 5 步流水线 + 自研 C+ | **2 档候选** | `ReportArtifact`（5 段传导） | 徐思云 |
| midday | cron 12:05 | ReAct | **1 档-A**（可升 2 档） | `BriefingEnvelope`（MiddayBody） | 尹辰 |
| midday_broadcast | cron 12:15 | 单次 LLM | **1 档-A** | `DualLayerScript` | 尹辰 |
| broadcast | cron / EventBus | 单次 LLM | **1 档-A**（可升 2 档） | `DualLayerScript` | 尹辰 |
| rhythm_master | cron 4 时点 | 代码 + 结构化 LLM | **1 档-A** | `ScoreCard` | 王昌泽 |
| alert | interactive | 多 ReAct（3 子 agent 并行） | **1 档-B** | `AlertCard` | 李俊良 |
| hot_burst | interactive / cron | ReAct | **1 档-A** | `RankingArtifact` | 吴涵晶 |
| trend_score | interactive / cron | ReAct | **1 档-A** | `RankingArtifact` | 尹辰 |
| wind_leader | interactive / cron | ReAct | **1 档-A** | `RankingArtifact` | 尹辰 |
| sector | interactive | ReAct | **1 档-A** | `ReportArtifact` | 尹辰 |
| stock | interactive | ReAct | **1 档-A** | `ReportArtifact` | 高婧雯 |
| sector_trace | EventBus | 单次结构化 LLM | **1 档-B** | `AttributionArtifact` | 尹辰 |
| stock_trace | EventBus | 结构化 LLM | **1 档-B** | `AttributionArtifact` | 李俊良 |
| iterate | cron / EventBus | 纯代码 | **0 档** | `IterateReport` | 尹辰 |
| prediction（大盘） | review_done | ReAct / 单次 | **2→3 档候选** | `PredictionResult` | 尹辰 |
| prediction（板块） | sector_trace 后级联 | 单次 | **1 档-A** | `PredictionResult` | 尹辰 |
| insight（自选股洞察） | Redis 事件 / 卡片 | 确定性候选 + 结构化 LLM + 规则兜底 | **4 档** | `AlertCard`（fast + deep） | 李俊良 |
| general/chat | interactive | ReAct + chat 子图 | **0 档** | `ChatAnswer` | - |

> 负责人表以 [`2026-11-30-worker-ownership.md`](2026-11-30-worker-ownership.md) 为准。
> 本表只保留 worker 映射、档位与输出契约；**迁移状态见 [integration-status.md](./integration-status.md)**，不在规范正文记录。

---

## 14. 模板附录

### 14.1 Worker Manifest 模板

见 §7.2。

### 14.2 PR 检查清单

```markdown
- [ ] manifest 已更新，owner/entry/status/triggers/contracts/capabilities 完整
- [ ] 影响 profile 已列出
- [ ] 新增行为走 capability 枚举（§6.3）；未新增 worker 级布尔，例外已说明
- [ ] 契约变化有兼容策略
- [ ] 正常/partial/insufficient/timeout 测试通过
- [ ] 开正式 flag 时有影子归档 + flag_gate 证据
- [ ] 回滚方法明确（关哪个 flag）
- [ ] 旧链调用方与删除条件已写
- [ ] token/延迟变化已记录
- [ ] 改动未越红区；越红区时有平台 packet
```

### 14.3 RunArchive 字段

见 §8.3。

### 14.4 CI 校验规则

见 §10.2。

### 14.5 轻量 Execution Packet 模板

```yaml
packet_id: <PROFILE>-<NN>
objective: <一个可评审行为>
owner: <owner>
prerequisite_commit: <sha>
allowed_files:
  - <green zone files>
forbidden_paths:
  - src/aistock_agent/research/
  - src/aistock_agent/graph/
contracts_consumed: []
contracts_produced: []
failing_test: <test path::name>
implementation_steps:
  - ...
verification:
  - <command>
completion_evidence:
  - <test output / archive path / gate path>
```

---

## 15. 状态与执行记录

本规范只定义接入规则与流程，**不记录实时状态**。各 worker 的档位、接线状态、flag 开关、离线闭环验证情况统一记录在：

[integration-status.md](./integration-status.md)

> 状态文档可更新；本规范只在流程/规则变化时更新。

---

## 16. 执行顺序 P0–P2（2026-12-01）

> 本顺序是团队接入的现行排期；具体 packet 由平台 owner 维护，但顺序与门禁以本节为准。

### P0 稳定与落地

1. **主仓稳定**：等并行会话停止 push/merge，拉最新 main，确认无未合并冲突。
2. **LINEAGE-01 packet**：共享 lineage 契约 → artifact 字段 + sector confidence → 板块 confidence 门 → morning/midday lineage → review/prediction lineage → 投影边界守护。
3. **稳定文档合回主仓**：`docs/new-chain-docs` @ `e37ea20c` rebase/cherry-pick；spec §12 morning T1、§5.5 两条链。
4. **飞书 Base 负责人更新**：sector→尹辰、prediction→尹辰、insight_worker→李俊良、个股情报/详情/业绩→高婧雯、即时通知→林晓研；陈菲待定。
5. **全员 manifest PR**：每个 worker owner 只改绿区，零行为变化。

### P1 双链对比

6. **morning T1 packet**：5 stages、08:58 硬截止、独立 TokenMeter、flag 默认 false。**已完成（PR #194，2026-12-01 合并）。**
7. **morning 影子 3 个交易日**：待生产观察；开启方式与检查项见 §17.4。预算对比后再定。
8. **review shadow 生产验证**：待生产验证；需要 `REVIEW_RESEARCH_SHADOW=true`、`REVIEW_SHADOW_FULL_REPORT=true`、`REVIEW_ON_DEMAND_SEARCH=false`；查 18:30 归档与统一评测台（见 §17.4）。
9. **投影边界纳入 CI**：`brief_evening` 的 content 顶层按 §5.7 携带血缘（judgment/artifact ID、父、relation），item 级不得携带 lineage。**已完成**（`tests/unit/test_brief_evening_projection.py` + `tests/unit/test_evening_lineage.py` 在 CI 全量 pytest 中执行）。

### P2 后续联动

10. **L3 facts 读取**：`list_facts(day)` 已接入 morning T1 证据账本（`morning_t1_facts_enabled`）与 review 研究上下文（`review_facts_context_enabled`），均默认 false；`list_facts_by_source` 保持按需查询，不默认注入。
11. **L4 prediction 父子**：**已完成**（P0 `PredictionResult.lineage`，见 §17.1）；不再新增重复字段。
12. **event 评估**：**已完成评估，结论为暂不接入**，见 §17.2。
13. **陈菲安排**：**已确认承接个股详情页前端实现**（与产品 owner 高婧雯配合），见 §17.3。

### 门禁

- 进入 P1 前：P0 的 LINEAGE-01 测试全绿、docs 已合回、Base 负责人唯一。
- 进入 P2 前：morning 影子 ≥3 交易日、review shadow 可回读、投影边界测试在 CI。

---

## 17. P2 收口与 P1 运维清单（2026-12-01）

### 17.1 L4 prediction 父子（确认已落地）

P0 已在 `PredictionResult` 增加 `lineage: JudgmentLineage | None`，由
`domain/prediction/prediction_service.py::attach_prediction_lineage` 统一写入：

| 链 | judgment_id | parent_judgment_ids | relation |
|---|---|---|---|
| 大盘 prediction | `prediction:<date>:market` | `review:<date>` | `carry_forward` |
| 板块 prediction | `prediction:<date>:sector:<板块>` | `sector_trace:<date>:<板块>` | `explain` |

证据：`attach_prediction_lineage`（大盘调用点 `prediction_service.py:1302`，板块调用点 `:2066`）+ `tests/unit/test_review_prediction_lineage.py`。
P2 不再新增 `parent_prediction_ids` 等重复字段，避免两套父子口径。

### 17.2 event 评估结论（2026-12-01）

**结论：event 保持自研 C+ 流水线，暂不接入共享研究内核（T1/T2）。**

理由：
1. event 的输入是已经结构化的事件链（触发 → 传导 → 暴露 → 重定价），不是开放式新闻检索；研究内核的 A2 检索/充分性主要解决“证据缺口”，对 event 的边际收益低。
2. event 已有自己的证据与传导校验；接入研究内核会引入第二套 evidence_id / 账本口径，增加跨链核对成本。
3. 当前 morning/review 影子尚未完成生产观察，先不扩大接入面。

重新评估触发条件（全部满足后由徐思云出评估报告）：
- morning 影子 ≥3 交易日且 `shadow_status=ok` 占比可接受；
- review shadow 归档可回读、统一评测台对比无异常；
- event 的 manifest/契约稳定，且有明确的“检索缺口”场景（例如事件原因未知、来源冲突）。

**2026-12-02 裁决**：event 本轮接 **1 档-A 底座**（manifest / `ReportArtifact` / `judgment_id` / 血缘 / 影子 / flag 收敛）；**2 档研究内核维持“暂不接”**，待上述三条重评条件满足后再评估。

### 17.3 陈菲安排（已确认）

- 陈菲承接**个股详情页前端实现**（`aistock-app-frontend` 的 `favorites/pages/detail.vue` 及详情页相关组件），与产品 owner 高婧雯配合。
- 不新增 agent-py worker 归属；`stock` worker 仍归高婧雯，个股情报/个股详情页产品边界不变。
- 飞书 Base 的人事字段需人工同步一次（仓库文档已更新，工具无飞书写权限）。

### 17.4 P1 影子观察与生产验证（运维操作，不在仓库内自动执行）

**morning T1 影子（≥3 个交易日）：**

1. 生产环境变量：
   - `MORNING_T1_SHADOW=true`
   - `MORNING_T1_FACTS_ENABLED=true`（可选，观察 L3 facts 的增益）
2. 每个交易日 08:50 后检查：
   - `docs/agent-outputs/runs/<date>/morning/*.json`
   - `shadow_status`（ok/timeout/failed）、`tokens.total_tokens`、`candidate.variant`（`morning_t1` / `morning_contract_v1`）
   - `evidence.items` 数量与 `ambiguities`/`sufficiency` 是否合理
3. 对比维度：旧链用户输出是否逐字未变；T1 候选的耗时/token；证据不足是否显式；情景是否绑定 evidence_id。
4. 3 个交易日后再定 `MORNING_T1_TOKEN_BUDGET`，并决定是否进入 M4 灰度。

**review shadow 生产验证：**

1. 环境变量：`REVIEW_RESEARCH_SHADOW=true`、`REVIEW_SHADOW_FULL_REPORT=true`、`REVIEW_ON_DEMAND_SEARCH=false`。
2. 18:30 后检查 `docs/agent-outputs/runs/<date>/review/*.json` 的 `shadow_status`、baseline/candidate 统一评测台对比与 token 记账。
3. 注意：`review_facts_context_enabled` 默认 false；如需观察 L3 facts，额外开启并确认研究上下文包含 `[长期事实账本 <prev>]`。

**投影边界：**

- `tests/unit/test_brief_evening_projection.py::test_brief_evening_has_no_lineage` 已在 CI 全量 pytest 中执行；它锁死 **item 级**不携带 lineage（content 顶层血缘由 §5.7 规定），任何把 lineage 混进 item 或播报正文的改动会被该测试拦下。

---

## 18. 通用接入模式（2026-12-01 根治版）

> morning / review 各自用“局部补丁”解决过的问题，统一收敛到这里。新 worker 直接复用，不再各写一套。

### 18.1 六条通用模式

1. **Manifest + capability flag resolver**
   - 每个 worker 一个 `manifest.yaml`；tier/capabilities/status 写 manifest。
   - 代码只读 capability 枚举（§6.3），不读逐 worker 布尔；例外走 `AGENT_OVERRIDES_JSON`。
2. **Contract adapter**
   - 1 档起先用 adapter 把现有输出包成 §5.6 的契约，不改 worker 主逻辑。
   - 参考样板：`morning_briefing.py`（dict → `BriefingEnvelope`）、review 的 long_form 投影。
3. **ID / lineage 持久化**
   - writer 必须产出并落库 §5.7 的 `judgment_id`；下游只引用已存在 ID。
   - 有 parent 必须写 `parent_judgment_ids` + `relation`；缺失标 `parent_missing`，禁止伪造。
4. **Shadow envelope 统一**
   - 所有影子归档写 `ShadowComparisonEnvelope`（外层强约束 + `content_type`），用 `write_run_archive`。
   - 旧 payload 先做兼容层；新 worker 不再写 `baseline.output/candidate.output` 裸结构。
5. **D2 案例固定**
   - adapter 单测夹具：`tests/fixtures/d2/<profile>/`，只校验契约/降级，**不能直接喂给 `flag_gate`**。
   - `flag_gate` 案例：必须是 iterate 切片格式（`cases/<agent>/<case>.json` + `ground_truths/`），用 `--data-dir` 指定根目录。
   - 每个 1 档以上 profile 至少 3 个冻结案例；GT 必须人工签核，机器猜的/低置信 GT 不得用于放行。
   - `flag_gate` 只跑固定案例；案例为空 fail-closed。
6. **返回路径 / 观测 / PIT / 降级**
   - 缓存命中 + 全新生成 + 手工 trigger 三条路径都要归档/影子。
   - callback/meter 异常不得打断业务；影子独立 TokenMeter；PIT 按供应商声明能力；`ok/partial/insufficient/timeout` 显式。

### 18.2 新 worker 最小接入清单

- [ ] manifest（capabilities/rollout/triggers/contracts/status）
- [ ] 契约类型（§5.6）与 adapter
- [ ] `judgment_id` / `parent_judgment_ids` / `relation`（§5.7）
- [ ] 正常 / partial / insufficient / timeout / 降级测试
- [ ] 缓存命中 + 全新生成 + trigger 三路径归档
- [ ] 影子归档（`ShadowComparisonEnvelope` + `content_type`）
- [ ] **回放就绪三件套**（adapter / `_build_state` / 切片字段，§5.9）；`flag_gate --agent <id>` 不返回 `replay_unsupported`
- [ ] 3 个 D2 冻结案例 + `flag_gate` 证据
- [ ] 回滚方法（关哪个枚举/override）
- [ ] 旧链调用方与删除条件
- [ ] 更新 `integration-status.md`

### 18.3 禁止事项

- 禁止裸 `display_report` dict 直接当契约；
- 禁止为每个 worker 新增一个布尔 flag；
- 禁止两个 writer 写同一 artifact，或同时产出两份并列结论；
- 禁止伪造 `parent_judgment_ids` / `market_trace_judgment_id`；
- 禁止影子证据进入 baseline artifact / 正式页面；
- 禁止“先上图/先接图”再补契约和 ID；
- 禁止在主工作区切分支并行开发：每个 worker 会话必须用独立 worktree（`.worktrees/<name>`），共享文档（`integration-status.md`、`00-文档地图.md`、`CHANGELOG.md`）由平台统一合并，worker 只改自己那一行；
- 禁止为让测试转绿而删除 PIT / 血缘 / 退化保护断言（见 §5.7 规则 15）。

### 18.4 平台前置 Packet（worker 接入前必须完成）

| 前置 | 内容 | 未完成时 |
|---|---|---|
| P0 capability resolver + manifest loader | `Settings.*_mode` 枚举、`AGENT_OVERRIDES_JSON`、`ALL_AGENT_ROLLOUT`、manifest 加载与校验 | Worker Packet 标 `BLOCKED-ON-PLATFORM` |
| P1 契约补齐 | `RankingArtifact`、`DualLayerScript`；`BriefingEnvelope` 外层 `artifact_id/judgment_id/parent_status`；父判断统一走 `research/lineage.py:resolve_persisted_parents` | 对应 worker 只能先做 adapter，不能算 D1 |
| P2 D2 门控适配 | **共享部分**（`flag_gate` 调度骨架、评分器、`replay_layer` 通用隔离、`REPLAY_READY_AGENTS` 集合结构）由平台提供；**单 agent 部分**（adapter 条目 + `replay_runner._build_state` 分支 + 该 agent 切片字段）由 worker owner 在 D1 内完成（§5.9）。评分器未就绪时可先补回放，但 D2 仍标 `BLOCKED-ON-PLATFORM` | Worker Packet 标 `BLOCKED-ON-PLATFORM`，不得伪造 gate 证据 |
| P3 关系选择器 | `research/relation_selector.py:select_relation`：按 §5.7 规则 10 确定性推导 `relation` | Packet 可写 `relation=UNSPECIFIED`，但不得自行挑值 |

**门控退化保护**：两臂输出都是 insufficient / 空（典型原因：该 agent 的回放切片未接通）时，`flag_gate` 必须 fail-closed，不得因 `0 == 0` 给出“可开”结论。

**midday / broadcast 回放切片契约（reader 已接，producer 待补）**：切片 `window_before` 至少提供 `morning_report`（晨报分析报告）、`intraday_sectors`（盘中板块）、`brief_evening`（晚报 brief 工件）三个冻结字段；PR #227 已接入 reader 并放行 `REPLAY_READY_AGENTS`，字段缺失时返回 `None` 走离线降级，不得用实时数据代跑；producer 与案例/GT 仍待补。

新 worker 的 Packet 必须显式写出依赖的前置 Packet；前置未合并时，只允许做只读调研或 adapter 草稿。
