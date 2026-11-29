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
| morning | **不接 runner**：契约 adapter → 单写者 → briefing projection | morning 只回顾隔夜大盘/亚太，不做发现式检索，不需要 research/gate/debate |

> morning 只复用 `research/contracts` 与 `projection`，不调用 `run_research_profile`。

### 4.5 迁移步骤

1. 新建 `research/kernel/runner.py`（只抽 review 需要的通用顺序/flag/账本/预算）。
2. review 先作为第一个 profile 接入，行为保持不变。
3. morning 不接 runner；**prediction foresight 是更可能的第二消费者**（待评估），event 次之。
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
- **morning**：**不接**。morning 只回顾隔夜大盘与亚太市场，不做发现式检索/多轮补证，只接契约/provenance/单写者/投影。

> 当前 runner 只有 review 一个消费者；“通用性”要等 event 或未来新的深度 profile 再验证，不能为了验证给 morning 硬塞研究。

### 11.2 只接契约/投影，不接研究

- morning（只做 `BriefingEnvelope` + 单写者 + dual_layer 投影）。
- midday、broadcast、rhythm_master、sector_trace、stock_trace、midday_broadcast。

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

## 12. morning 决策结果（已定：不接研究内核）

### 12.1 决策依据

morning 的定位是**回顾隔夜大盘与亚太股市**，不是发现新信息。四个判断：

1. 是否需要发现快照之外的新信息？**否**，盘前数据/隔夜市场已固定。
2. 是否需要多轮补证？**否**，没有“先广搜再定向补”的场景。
3. 是否需要结论可追溯到 evidence_id？**是**。
4. 能否接受额外 30–90 秒与 token 成本？**不需要为此付费**。

结论：**只接第 3 项**，即契约/provenance/单写者/投影，不接 `run_research_loop`、不接 sufficiency gate、不接 debate/council。

### 12.2 morning 接入路径

| 阶段 | 内容 | 用户可见 |
|---|---|---|
| M0 | manifest + RunArchive + 旧输出归档 | 不变 |
| M1 | `MorningBody` / `BriefingEnvelope` 契约 adapter + 单写者 | 不变（影子） |
| M2 | `BriefingEnvelope → dual_layer / podcast_brief` 投影，影子对比 | 不变 |
| M3 | `morning_judgment_enabled=true` 灰度 | 新输出 |

**不做：**
- 不跑 A2 研究循环；
- 不建 morning 证据账本（只引用现有快照/事件源 id）；
- 不跑 debate/council；
- 不需要 `morning_research_*` flag。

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

| worker | 触发 | 形态 | 研究内核 | 迁移状态 |
|---|---|---|---|---|
| review | cron / review_done / trigger | 研究链 + 单写者 + long_form | 全链（A2+gate+debate+revision+writer） | D1 完成；D2 待生产影子 |
| morning | cron 08:50 / interactive | ReAct + dual_layer | 不接；只做契约/provenance/单写者/投影 | 未开始 |
| event | interactive / cron | 5 步流水线 + 自研 C+ | 自研，不共享 | 待评估 |
| midday | cron 12:05 | ReAct | 无 | 只登记 manifest |
| midday_broadcast | cron 12:15 | 单次 LLM | 无 | 只登记 manifest |
| broadcast | cron / EventBus | 单次 LLM | 无 | 只登记 manifest |
| rhythm_master | cron 4 时点 | 代码 + 结构化 LLM | 无 | 只登记 manifest |
| alert | interactive | 多 ReAct | 无 | 不需要 |
| hot_burst | interactive / cron | ReAct | 无 | 不需要 |
| trend_score | interactive / cron | ReAct | 无 | 不需要 |
| wind_leader | interactive / cron | ReAct | 无 | 不需要 |
| sector | interactive | ReAct | 无 | 不需要 |
| stock | interactive | ReAct | 无 | 不需要 |
| sector_trace | EventBus | 单次结构化 LLM | 无 | 只登记 manifest |
| stock_trace | EventBus | 结构化 LLM | 无 | 只登记 manifest |
| iterate | cron / EventBus | 纯代码 | 无 | 只登记 manifest |
| prediction | review_done | ReAct / 单次 | **候选**：foresight 模式可能需要 A2 研究 + 证据账本；待评估 | 未开始 |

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

## 15. 当前状态与下一步

- review：D1 完成，P0/P0.1 已合并前就绪；D2 需要在生产开 `review_research_shadow` 观察至少 3 个交易日。
- morning：**不接研究内核**；按 §12 只做契约/单写者/投影（M0–M3）。
- prediction：foresight 模式是 runner 第二消费者候选；先补历史预判检索、父子关系、证据账本，再单独详细设计，不插到 review 前面。
- event：自研 C+，不共享研究内核；等 review 验证后再评估。
- 其他 worker：保持 legacy，只补 manifest。

### 15.1 执行顺序（确认后按此顺序派子代理）

| 顺序 | 包 | 目标 | 完成标志 |
|---|---|---|---|
| 1 | P1-1 review runner 回迁 | 新建 `research/kernel/runner.py`，review 作为第一个 profile 接入 | 行为不变；278 个相关测试全绿；flag 全关输出一致 |
| 2 | P1-2 review S0 影子 | 生产开 `review_research_shadow=true` | 3 个交易日 `review_research_shadow` / `review_shadow_tokens` / 输出基线一致 |
| 3 | P1-3 morning 契约/投影 | M0 manifest/archive → M1 BriefingEnvelope 单写者 → M2 dual_layer 投影影子 | 影子归档可对比；不接研究 |
| 4 | P1-4 团队落地物 | review/morning manifest、RunArchive schema、PR 检查清单、轻量 CI 规则 | manifest 校验通过；PR 模板可用 |
| 5 | P1-5 prediction foresight 设计 | 历史预判检索、`parent_prediction_ids` + `relation`、EvidenceLedger | 设计文档 + 失败测试，不直接上线 |
| 6 | P1-6 event 评估 | 判断 C+ 是否抽共享传导链 | 评估结论，不强行接 |

> prediction 的详细讨论放在 review 稳定之后；morning 不接研究，不能作为 runner 的第二消费者。

### 15.2 部署与灰度

- 代码：本地分支 → PR → merge main；服务器 `git pull` 后 `pm2 restart`。
- 不建议长期让生产直接跟踪 feature 分支；临时验证可以，但必须记录分支、commit、env 和回滚方式。
- D2 分两种，不能混：
  - **review D2**：`REVIEW_RESEARCH_SHADOW=true`，`REVIEW_ON_DEMAND_SEARCH=false`，其余研究 flag false；观察 `review_research_shadow`、`review_shadow_tokens`、`review_tokens`。
  - **morning D2**：只有 morning M1/M2 代码合并后才存在；`MORNING_JUDGMENT_SHADOW=true`；观察 `morning_judgment_shadow` 与 RunArchive。
- 当前 morning 还没有新链路代码，直接开 morning shadow 不会产生新链路日志；必须先完成 P1-3。
- 回滚：关对应 shadow/enabled flag；保留 archive 和 ledger 供复盘。
