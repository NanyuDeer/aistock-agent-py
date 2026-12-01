# C8 执行 Spec：状态层单写规则（judgment_layer 单写者坐实 + 受控解锁）

> 日期：2026-11-29
> 状态：**阶段 1+2 已完成并提交（a21aeb5d / 7450c0ba）；阶段 3 已评估，判定「现状已够用、本轮不落地」（见 §8）**
> 依据：北极星 §3.4 单写者 + §3.2 回改 + gap-inventory C8
> 前置：A1 回改已执行（`revision_events` 留痕就绪）；P0 `judgment_writer` 已就绪

---

## 0. 依据区分（原话 vs 工程判据）

**务必区分**：北极星 north-star.md 里，只有 §1 是「用户原话」（带 `>` 引用块），§2/§3/§4/§5/§6 是推导的「目标思考方式 / 工程判据 / 方向记录」，**不是原话**。

- **原话**（§1.2）：「每个节点之间也会相互调整结论……想着想着突然感觉前面梳理好的地方不符合逻辑了或者不太对，**又返回去调整**」→ 这是「回改」的原话。
- **工程判据**（§3.4 单写者，**非原话**）：「最终判断由统一的单写者生成，不是每个分析师各自写最终结论」。
- **工程判据**（§3.2 回改，**非原话**）：「定位并解锁受影响的上游假设，而不是整篇重写」。

C8 的核心是「单写者」（§3.4，工程判据），它服务于「资深分析师」这个原话目标，但**本身不是原话**。落地时不许把它当「最高判据」去压制其它方案，只作「架构必须满足」的工程要求。

## 1. 现状（已探查）

- `memory/state/schema.py` 的 AgentState 是**平铺 TypedDict**，`judgment_layer` 注释写「仅 judgment_writer 可写」，但**没有 reducer / 校验强制**——谁后到谁覆盖，不报冲突。
- 「单写者」在**流程层**已做（`judgment_writer` 是唯一产出 judgment 的节点），但**状态层**没落地。
- A1 已做 `revision_events`（RevisionEvent 留痕），是回改解锁的现成凭证。

## 2. 方案：judgment_layer 单写 reducer（授权写 + 受控解锁）

### 2.1 核心 reducer

```python
def judgment_single_writer(existing: dict | None, new: dict) -> dict:
    """judgment_layer 单写规则（工程判据 §3.4，非原话）。

    - 第一次写（existing 空）→ 返回 new
    - 受控解锁（new 带 _revision_event，即 A1 回改）→ 合并 + 追加 revision 记录
    - 非授权重复覆盖 → 抛 conflict（谁后到谁覆盖的隐患从机制上杜绝）
    """
    if not existing:
        return new
    revision = new.get("_revision_event")
    if revision is not None:
        merged = dict(existing)
        merged["data"] = new.get("data", existing.get("data"))
        merged["_revision_events"] = existing.get("_revision_events", []) + [revision]
        return merged
    raise ValueError("judgment_layer 单写冲突：重复覆盖需带 _revision_event 解锁")
```

### 2.2 受控解锁的凭证

复用 A1 的 `RevisionEvent`（改口前后 / 触发证据 / 振荡标记 / 受影响下游）。回改要改 judgment 时，写 `_revision_event` 才能解锁——这样「单写」和「回改」咬合，不是「写死」。

### 2.3 状态字段改造

```python
judgment_layer: NotRequired[Annotated[dict[str, object] | None, judgment_single_writer]]
```

`fact_layer` / `hypothesis_layer` 保持「可写」现状（它们是累积性质，不强制单写）。

## 3. 关键决策（已定）

1. **范围选 A**：只做单写规则；公共/私有分离（scratch 下沉）留后。阶段 3 已按「探查后判断是否值得做」评估，结论是不落地（§8）。
2. **落地用 reducer**：LangGraph 原生机制，写冲突即抛错。
3. **解锁凭证复用 RevisionEvent**：不新造白名单节点，回改带 RevisionEvent 才能解锁 judgment。

## 4. 分阶段实现（每阶段 TDD + 全量回归 + commit）

- **阶段 1 · 单写 reducer**：`judgment_single_writer` 落地，judgment_layer 挂 reducer；第一次写允许、非授权重复写抛 conflict。测试覆盖「首写 / 重复写冲突 / 空写」。
- **阶段 2 · 受控解锁**：回改写 `_revision_event` 解锁，合并 + 追加 revision 记录；对接 A1 `revision_events`。测试覆盖「带凭证解锁 / 无凭证拒绝 / 多次回改累积」。
- **阶段 3（2026-11-29 已评估）**：fact/hypothesis 写权限约束、公共/私有分离——探查后判定「现状已够用，无需落地」，证据、主流做法与将来触发条件见 §8。本轮无代码变更。

## 5. 验收标准

1. judgment_layer 非授权重复写抛 conflict（有测试）。
2. 回改带 `_revision_event` 能解锁并累积 revision 记录（有测试）。
3. judgment_writer 正常写不受影响；flag 关闭零回归。
4. 全量测试零回归。

## 6. 风险与回滚

- 误伤现有写入：先排查谁在写 judgment_layer（探查阶段确认只有 judgment_writer + 可能的回改），避免 reducer 上线即报错。
- 回滚：reducer 逻辑 + 字段 Annotated 改动，git 回退即可；不影响 flag 行为。

## 7. 不动的部分

- `judgment_writer` 节点逻辑、A1 回改控制器。
- `fact_layer` / `hypothesis_layer` 写权限（阶段 3 已评估：全仓零写入者，暂不约束，见 §8）。
- 公共/私有分离（阶段 3 已评估：worker scratch 未污染公共 AgentState，暂不拆，见 §8）。

---

## 8. 阶段 3 评估与决定（2026-11-29）

### 8.1 结论

**现状已够用，本轮不落地代码。** 不新增 fact/hypothesis 写权限 reducer，不拆 worker 私有 scratch，不做 schema 分层重构。理由不是「留后」，而是探查证据不满足「值得做」的条件；硬做只会增加无行为收益的抽象。

### 8.2 探查证据（file:line 已核实）

1. **fact_layer / hypothesis_layer（以及 judgment_layer）全仓零生产写入**：只在 `memory/state/schema.py` 声明与注释（第 177-186 行），src/tests 无任何节点写它们。没有写入者，写权限约束没有保护对象；阶段 1/2 的 judgment reducer 目前也处于运行时惰性（生产无 `judgment_layer` 写入键）。
2. **worker 不原地改 state（含嵌套）**：`agents/workers/*.py` 中 `state[...] =` / `state.update(` / `state.setdefault(` / `state.pop(` / `state["analysis_reports"][...] = ...` 均为 0 处；`analysis_reports` 的写入全部是 `{**state.get(...), ...}` 展开新 dict。`state.update` 只出现在 `agents/task_runner.py:122`（构造初始 state）；`domain/jobs.py:324-327/560` 是调用方新建 state 后做键赋值，不是对传入 state 的原地改。对 state 内 dict 的别名仅两处且只读（`event.py:839`、`broadcast.py:206`）。
3. **scratch 是节点局部变量**：各 worker 的 `run()` 返回 dict 只含公共产物（`final_response`、`analysis_reports`、`evidence_ledger`、`revision_events` 等）与少量直调消费键（`broadcast.audio_path` / `alert.report_id` / `review.sectors` 等）；中间推理、工具轨迹留在函数局部变量，没有写进 AgentState。
4. **图路径与直调路径的边界已存在**：交互图 `StateGraph(AgentState)` 会静默丢弃未声明返回键（`agents/task_runner.py:21-28` 实测记录；`tests/unit/test_task_runner.py:60-81` 锁定的是「直调外壳原样保留未声明键」，图丢弃行为见实测记录）；定时任务走直调，未声明键由 scheduler/routes 显式消费，不经图。即「公共 state」与「worker 出参」已事实分离，只是靠「图丢弃 + 直调约定」，不是显式 schema。
5. **`analysis_reports` 是公共报告袋，不是 scratch**：event/morning 等大块产物被事件传导、投影层、播报消费；当前单 worker / 单任务写入，没有并发覆盖。
6. **`registry.AgentSpec.writes` 只是文档字段**：全仓无 `.writes` 运行时读取/校验；现状也没有需要拦截的并发写同一 key。
7. **守卫注记**：禁止把 `state` 内的 report 袋赋给局部别名后原地修改（`reports = state["analysis_reports"]; reports[...] = ...`）。当前 `event.py:1067/1074-1082` 改的是局部新造的 dict，安全但脆弱；后续若改成别名写法即构成公共状态污染。

### 8.3 主流做法（检索要点，未逐条核对原文）

- LangGraph 支持多 schema：`StateGraph(state, input=..., output=...)`，可把私有 channel 放进内部 schema，不暴露为图输入/输出（[Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)）。
- 父子图 schema 不同时，在节点内调用 subgraph，并用 wrapper 映射输入/输出；子图私有键不出现在父 state（[Subgraphs](https://docs.langchain.com/oss/python/langgraph/use-subgraphs)）。
- 未声明 key 官方要求节点返回已声明字段；社区实测与 aistock 一致：unknown key 被静默忽略，原地修改丢失（[RightTech](https://www.righttechengineering.com/resources/agentic-ai/state-nodes-edges)）。
- CrewAI / AutoGen 默认共享一份 memory / 以消息为中心，并非一律「私有 scratch dataclass」（[Zylos](https://zylos.ai/research/2026-03-09-multi-agent-memory-architectures-shared-isolated-hierarchical/)）。aistock「公共 state 放公共产物 + 节点局部变量做 scratch」与主流相符。

### 8.4 将来触发条件（满足任一再做）

1. 首个 worker 开始写 `fact_layer` / `hypothesis_layer`（届时再定「谁可写、是否需要单写/版本化」）。
2. 同一 run 内 ≥2 个节点写 `analysis_reports` 的同一个 key（出现并发覆盖）。
3. 直调路径开始复用同一个 state 对象连跑多次任务，或出现任何原地写 state。
4. 协作档位 2/3 真实开启，需要并行分析师的私有 scratch / 工具轨迹隔离。

### 8.5 若将来要做，最小方案（本轮不实现）

- `fact_layer` / `hypothesis_layer`：按写者白名单加 reducer 或校验（参考 `judgment_single_writer`），不做无对象的三层重构。
- 图边界：用 LangGraph `StateGraph(state, input=..., output=...)` 显式区分「公共输入/公共输出」，worker 私有 scratch 保持节点局部变量或子图私有 schema，不复制进父 state。
- `registry.AgentSpec.writes`：升级为运行时校验（在 task_runner / graph 出口检查返回键），替代「图静默丢弃 + 人工约定」。

### 8.6 验收

- 本轮为**文档决定，无代码变更**：不新增 reducer / dataclass / 测试；C8 阶段 1+2 的 16 项测试与分层守卫保持通过即可。
- 阶段 3 的落地条件写入 gap-inventory（2026-11-28）第 6 节 C 类第 8 项，触发时另开 spec。
