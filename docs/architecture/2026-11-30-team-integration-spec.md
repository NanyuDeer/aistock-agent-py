# 团队接入规范（当前架构 · 原代码升级版）

> 日期：2026-11-30  
> 状态：现行规范；替代 `aistock-agent-py/docs/brain-v4/team-integration-spec.md` 作为团队接入依据  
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
| 3 | 每 worker 两个 flag：`<profile>_research_enabled` / `<profile>_research_shadow`，默认 false |
| 4 | 规范单列“触发与编排”章节 |
| 5 | 编排方案 A：job 在 graph 外；graph 只做交互/单 job 内有状态流程 |
| 6 | 完成定义 D1–D4 四档 |
| 7 | PR 模板 + 轻量 CI + D2/D3 人工门禁 |
| 8 | 迁移顺序：review → morning → event（评估）→ 其他按需；只登记 manifest，不强制全接 |
| 9 | MorningBody 无有效情景时输出显式“无有效情景” Scenario |
| 10 | morning 只满足“结论可追溯”一项，**不接研究内核**；只做契约/provenance/单写者/投影 |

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
| 黄区 | `projection/`、`memory/`、`tools/`、`domain/`、`common/`、`prompts/shared` | capability owner 主改 | 平台联审 + 受影响 profile 回放 |
| 绿区 | `agents/workers/<name>.py`、`prompts/workers/<name>.py`、该 worker tests、manifest | 功能 owner 自主 | 本功能契约、测试、降级、影子通过 |

> `research/` 新增的 `kernel/` 子包属于红区；功能 owner 不得在 kernel 中塞 profile 专用逻辑。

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

- 保留 0–3 档位，默认低档。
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

---

## 6. Flag 规范（决定 3）

### 6.1 命名

| flag | 作用 | 默认 |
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
flags:
  enabled: morning_judgment_enabled
  shadow: morning_judgment_shadow
research_kernel: none      # morning 只回顾隔夜大盘/亚太，不接研究内核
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

- `id/owner/entry/status/triggers/contracts/flags` 必填。
- `entry` 必须指向真实可调用对象。
- `flags.enabled` 与 `flags.shadow` 默认 false。
- `research_kernel` 只能是 `none | a2 | full`。
- `status=active` 时旧链必须只读；`status=retired` 时旧链文件必须可删除。
- 同一输出出口最多一个 active owner，最多一个 shadow owner。

---

## 8. 影子归档与双栏评测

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
- 双栏 HTML 只读 archive，不直接读生产库。
- 旧链删除后 archive 保留，`baseline` 字段改为“当前生产版本”。

---

## 9. 完成定义 D1–D4（决定 6）

| 阶段 | 必须满足 | 证据 |
|---|---|---|
| **D1 接入完成** | 契约、provenance、单写者、正常/partial/insufficient/timeout 测试、flag 默认 false | 测试输出、contract diff |
| **D2 影子通过** | ≥3 个冻结案例、影子归档、双栏对比、`flag_gate` exit 0 | archive 路径、gate 证据文件、HTML |
| **D3 正式 owner** | 灰度 100%、旧链只读、回滚演练 | 灰度记录、回滚日志 |
| **D4 旧链删除** | 稳定 N 个交易日、无调用方、cron/路由/adapter/测试删除 | 删除 PR、调用方搜索为空 |

**禁止把 D1 当 D3**：代码合并、测试绿、flag 关，只能算 D1。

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
- 旧链调用方与删除条件。
- token/延迟变化。
- 改动范围自查（是否越红区）。

### 10.2 轻量 CI 规则

1. 改动 worker 必须有 manifest。
2. manifest 字段齐全，entry 可导入。
3. flag 默认 false；新增 flag 必须在 manifest 声明。
4. 改动文件必须在绿区；红区改动必须有平台 packet 标记。
5. `research/` 不得 import `projection/`。
6. 不新增无消费者的 reducer/state 字段。
7. 新 flag 必须有对应测试；影子 flag 必须有 archive 写入测试或说明。

### 10.3 人工门禁

- 红区改动：平台 owner + 失败案例/失败测试。
- D2：影子归档 + 双栏 + flag_gate。
- D3：回滚演练 + 旧链只读确认。

---

## 11. 迁移顺序与深度 profile 白名单（决定 8）

```text
review（样板，已完成 D1）
  → morning（当前，只接契约/投影，不接研究）
  → event（先评估，不承诺时间）
  → 其他 worker（只登记 manifest，不强制接研究内核）
```

### 11.1 必须接研究内核

- **review**：已完成（唯一全链 profile）。
- **event**：评估后决定是否抽共享传导链；不强行接 review 全链。
- **morning**：**接 T1，不接 T2**。只做证据账本、歧义识别、1 轮定向补搜、轻量充分性与单写者，不做 debate / local revision / collaboration / 全量 gap loop。

> runner 现在有 review（T2）和 morning（T1）两个消费者；T1 用于验证“轻量研究”是否可复用，不把 morning 变成第二个 review。

### 11.2 只接契约/投影，不接研究

- midday、broadcast、rhythm_master、sector_trace、stock_trace、midday_broadcast。
- morning 已升到 T1（见 §12），不再属于本类。

### 11.3 不需要接

- general/chat、alert、hot_burst、trend_score、wind_leader、sector、stock、iterate。

### 11.4 候选深度 profile（待评估）

- **prediction foresight**：不是新 agent，是现有 prediction 的 `prediction_foresight_enabled` 模式；需要判断“趋势 vs 暂时”，有跨期检索和证据需求，是 runner 第二消费者的首选候选。接入前先补证据契约与评估门，不直接复制 review 全链。
- prediction 接入前必须补的三件事：
  1. **历史预判检索**：读取同 target 过去 N 条 `PredictionResult`（含到期 hit/miss），不能只靠聚合画像。
  2. **父子关系**：给 `PredictionResult` 增加 `parent_prediction_ids` + `relation`（confirm/weaken/revise/reverse），表达“上次说 X，这次改成 Y”。
  3. **证据账本**：`evidence_ids` 已有，但需并入 `EvidenceLedger` 做 PIT/provenance，确保引用可回放。
- 其他：暂不纳入本期。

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

---

## 13. 现有 worker 映射

| worker | 触发 | 形态 | 研究内核 | 迁移状态 | 负责人 |
|---|---|---|---|---|---|
| review | cron / review_done / trigger | 研究链 + 单写者 + long_form | 全链（A2+gate+debate+revision+writer） | D1 完成；D2 待生产影子 | 王昌泽 |
| morning | cron 08:50 / interactive | ReAct + dual_layer | **T1**：evidence → ambiguity → targeted search → sufficiency-lite → writer；不接 T2 | 未开始 | 尹辰 |
| event | interactive / cron | 5 步流水线 + 自研 C+ | 自研，不共享 | 待评估 | 徐思云 |
| midday | cron 12:05 | ReAct | 无 | 只登记 manifest | 尹辰 |
| midday_broadcast | cron 12:15 | 单次 LLM | 无 | 只登记 manifest | 尹辰 |
| broadcast | cron / EventBus | 单次 LLM | 无 | 只登记 manifest | 尹辰 |
| rhythm_master | cron 4 时点 | 代码 + 结构化 LLM | 无 | 只登记 manifest | 王昌泽 |
| alert | interactive | 多 ReAct | 无 | 不需要 | 李俊良 |
| hot_burst | interactive / cron | ReAct | 无 | 不需要 | 吴涵晶 |
| trend_score | interactive / cron | ReAct | 无 | 不需要 | 尹辰 |
| wind_leader | interactive / cron | ReAct | 无 | 不需要 | 尹辰 |
| sector | interactive | ReAct | 无 | 不需要 | 尹辰 |
| stock | interactive | ReAct | 无 | 不需要 | 高婧雯 |
| sector_trace | EventBus | 单次结构化 LLM | 无 | 只登记 manifest | 尹辰 |
| stock_trace | EventBus | 结构化 LLM | 无 | 只登记 manifest | 李俊良 |
| iterate | cron / EventBus | 纯代码 | 无 | 只登记 manifest | 尹辰 |
| prediction（大盘） | review_done | ReAct / 单次 | 候选：foresight 模式可能需要 A2 研究 + 证据账本；待评估 | 未开始 | 尹辰 |
| prediction（板块） | sector_trace 后级联 | 单次 | 无 | 已接线；补 confidence 门 | 尹辰 |

> 负责人表以 [`2026-11-30-worker-ownership.md`](2026-11-30-worker-ownership.md) 为准；本表只保留 worker 迁移状态。

---

## 14. 模板附录

### 14.1 Worker Manifest 模板

见 §7.2。

### 14.2 PR 检查清单

```markdown
- [ ] manifest 已更新，owner/entry/status/triggers/contracts/flags 完整
- [ ] 影响 profile 已列出
- [ ] 新 flag 默认 false，依赖已声明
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

## 15. 当前状态

- review：D1 完成，P0/P0.1 已合并前就绪；D2 需要在生产开 `review_research_shadow` 观察至少 3 个交易日。P2 已加 `review_facts_context_enabled`（默认 false），研究阶段可注入前一交易日 FACT 账本。
- morning：**接 T1，不接 T2**；T1 5 阶段已合并（PR #194），`morning_t1_shadow` 默认 false；P2 已加 `morning_t1_facts_enabled`（默认 false）读取 L3 facts。影子观察 3 个交易日后定预算。
- prediction：**两条独立链**——大盘 prediction 只读 review；板块 prediction 只读 sector_trace（confidence 门 high/medium）。L4 父子关系已由 P0 的 `PredictionResult.lineage` 落地（见 §17.1），不再新增重复字段。
- event：自研 C+，不共享研究内核；**P2 评估结论：暂不接入**，等 morning/review 影子稳定后由徐思云重新评估（见 §17.2）。
- 其他 worker：保持 legacy，只补 manifest。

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
8. **review shadow 生产验证**：待生产验证；需要 `REVIEW_RESEARCH_SHADOW=true`、`REVIEW_SHADOW_FULL_REPORT=true`、`REVIEW_ON_DEMAND_SEARCH=false`；查 18:30 归档与双栏页（见 §17.4）。
9. **投影边界纳入 CI**：`brief_evening` 不携带 lineage。**已完成**（`tests/unit/test_brief_evening_projection.py` 在 CI 全量 pytest 中执行）。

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
- review shadow 归档可回读、双栏对比无异常；
- event 的 manifest/契约稳定，且有明确的“检索缺口”场景（例如事件原因未知、来源冲突）。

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
2. 18:30 后检查 `docs/agent-outputs/runs/<date>/review/*.json` 的 `shadow_status`、baseline/candidate 双栏与 token 记账。
3. 注意：`review_facts_context_enabled` 默认 false；如需观察 L3 facts，额外开启并确认研究上下文包含 `[长期事实账本 <prev>]`。

**投影边界：**

- `tests/unit/test_brief_evening_projection.py::test_brief_evening_has_no_lineage` 已在 CI 全量 pytest 中执行；任何把 lineage 带进 broadcast content 的改动会被该测试拦下。
