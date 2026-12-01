# A1 执行 Spec：review 局部回改（反证 → 回改 → 裁决）

> 日期：2026-11-28
> 状态：**已定稿（决策 1/2/3/4 已定）；2026-11-28 已按 TDD 执行完毕**（执行记录见 §7）
> 依据：北极星 north-star §1.2/§3.2（局部回改）+ 总纲 §7.10（研究循环）+ gap-inventory A1
> 前置：A2 已执行（review 已有研究循环 `_run_review_research` + 证据账本 + flag `review_on_demand_search`）

---

## 0. 最终目标（北极星原话）

> §1.2「在分析过程中，每个节点之间也会相互调整结论，因为按照人类的思维模式，就是想着想着突然感觉前面梳理好的地方不符合逻辑了或者不太对，又返回去调整。」
> §3.2「后面发现矛盾时，能定位并解锁受影响的上游假设，而不是整篇重写；保留不受影响的证据和判断；记录修订前后的内容、原因和触发证据。」

最终目标：review 在反证发现矛盾时，能「**定位受影响的候选解释 → 局部回改（改陈述/调置信，不是整篇重写）→ 重新校验 → 裁决**」，并留痕（改口前后 + 原因 + 触发证据）。

## 1. 现状（已探查确认）

- A2 后 review 流程：`研究循环（_run_review_research）→ 汇总裁决（_generate_validated_trace）→ _enhance_trace_v4（debate_gate → [协作] → judgment_writer → risk_override）`。
- **debate_gate（P0）已反证但只记不回改**：它产出 `counter_evidence_ids + counter_note + 下调 confidence`，但「不动候选结构与选链」——反证只是被记下来，**没有触发「改结论」**。
- **回改控制器已实体化但无调用**：`research/controller/revision.py` 的 `revise()` 能力完整（动作 add_evidence/reweight/revise/split/merge/reject、单假设 ≤2 次回改、A→B→A 振荡检测、`impacted_refs` 局部影响分析），`research/controller/impact.py` 有因果影响遍历，但 `agents/` 下**无人调用**。
- 数据结构 gap：`revise()` 的输入是 V4 契约 `Hypothesis + CausalEdge(graph) + Contradiction`，而 review 产出是 `CandidateExplanation + primary_chain`，**两者尚未映射**。

## 2. 改造方案（核心）

在 `_enhance_trace_v4` 里，`debate_gate`（反证）和 `judgment_writer`（裁决）之间插入「**回改**」环节：

```
debate_gate（反证，已做）
   ↓
【A1 新增】局部回改：反证 → 矛盾 → revise() → 只改受影响的候选 → 重新校验
   ↓
judgment_writer（裁决，已做）→ risk_override
```

回改流程：
1. debate_gate 产出 `counter_evidence_ids + counter_note` → 构造成 `Contradiction`（矛盾）。
2. 把受影响候选映射成 `Hypothesis`，主因链映射成 `CausalEdge[]`（graph）。
3. 调 `revise()` → `RevisionDecision`（revise/reweight/add_evidence/reject）。
4. 只把决策作用回「受影响的那条候选/链节点」，其余不动（局部回改，非整篇重写）。
5. 重新跑 `validate_trace_against_snapshot` 校验。
6. 落 `RevisionEvent` 留痕（改口前后 + 原因 + 触发证据）。

## 3. 关键决策（需用户拍板，含推荐值）

### 决策 1：回改落点

- **推荐：debate_gate 之后、judgment_writer 之前**（「反证 → 回改 → 裁决」）。这是北极星 §3.3「找反证」和 §3.4「单写者裁决」之间的天然缺口，也是「想着想着回头改」的位置。

### 决策 2：数据映射（V4 契约 vs 直接改 MarketTraceResult）

| 方向 | 做法 | 评价 |
|---|---|---|
| A 复用 V4 契约（推荐） | CandidateExplanation ↔ Hypothesis、primary_chain ↔ CausalEdge 映射后调 `revise()` | 复用已实体化的振荡检测/局部影响/预算，不重复造轮子 |
| B 直接改 MarketTraceResult | 新建轻量回改逻辑，直接对 candidates 做版本化 | 少一层映射，但重复造 V4 已有能力 |

**已定 A（复用 V4 契约）**。依据（对齐北极星 §3.2 + 业界主流）：
- 北极星 §3.2 要「保留不受影响 + 记录修订前后」→ 必须版本化，不能就地覆盖。
- 业界主流 LLM-MapRepair 的 Version Control + Edge Impact Score、ReHarness 的「修订扎根原始经历」，与 V4 `RevisionEvent + impacted_refs + Contradiction.suggested_statement` 同构——V4 就是这些能力的现成实现，不重复造轮子。
- 方向 B（就地改 MarketTraceResult）违反「记录修订前后」，且会重复造 `revise()` 已有能力。
- 唯一代价是「CandidateExplanation ↔ Hypothesis」映射层，但这层映射就是「留痕」本身需要的数据结构。

**硬约束（对齐 ReHarness + 北极星 §3.1）**：回改的新陈述（`suggested_statement`）必须来自反证证据，不得由 LLM 凭空编造——反证只能来自冻结快照 sources 或证据账本（A2 的 EvidenceLedger）。

### 决策 3：矛盾来源

- **推荐：debate_gate 的 `counter_evidence_ids + counter_note`** 作为矛盾来源（`Contradiction.observed_pattern`/`reason`）。
- 只有当 `counter_evidence_ids` 非空（确实有反证）才触发回改；空则不回改。

### 决策 4：动作范围 + 预算

- **复用 V4 契约**：动作 revise/reweight/add_evidence/reject；单假设回改 ≤2 次、run 级 ≤4 次；A→B→A 标 `oscillation=unstable`。
- 回改**只解锁下游**（`impacted_refs`），上游/无关候选不动。

## 4. 验收标准

1. feature flag（如 `review_local_revision`，默认 false）开启时，debate_gate 发现反证后触发局部回改，只改受影响的候选/链节点。
2. 留痕：`RevisionEvent` 记录改口前后（from_statement/to_statement）+ 原因 + 触发证据。
3. 振荡保护：同一假设 A→B→A 标 unstable，不无限改。
4. 预算：单假设 ≤2 次、run ≤4 次，超限 reject。
5. 零回归：flag 关闭时流程与 A2 后完全一致，测试全绿。

## 5. 风险与回滚

- 映射层出错（CandidateExplanation ↔ Hypothesis 字段对不上）→ 执行时先探查字段对照，映射不上的字段用空/默认值降级。
- 回改破坏 schema 语义 → 回改后必跑 `validate_trace_against_snapshot`。
- 回滚：flag 关掉即回 A2 后链路。

## 6. 不动的部分

- A2 的研究循环 + 证据账本 + 汇总裁决。
- debate_gate / judgment_writer / risk_override（P0 已做）。
- 回改控制器（revision/impact）本身不改，只接线。

---

## 7. 执行记录（2026-11-28，TDD）

### 7.1 落地位置

| 文件 | 内容 |
|---|---|
| `src/aistock_agent/research/local_revision.py`（新增） | `candidate_to_hypothesis` / `chain_to_edges` / `build_contradiction` / `apply_local_revision`：确定性映射 + 回改执行 + 回滚 + 留痕 |
| `src/aistock_agent/agents/workers/review.py` | `_enhance_trace_v4` 在 debate_gate 与 judgment_writer 之间插入回改（flag 控制），新增 `extra_sources` / `revision_sink` 参数；run/run_review 回传并落库留痕 |
| `src/aistock_agent/config.py` | `review_local_revision: bool = False`（+ `review_local_revision_max_per_run: int = 4`） |
| `src/aistock_agent/schemas/market_trace.py` | `ReviewArtifact.local_revisions`（加性可选，旧缓存兼容） |
| `src/aistock_agent/memory/state/schema.py` | `AgentState.revision_events` |
| `tests/unit/test_review_local_revision.py`（新增） | 21 条：映射层、矛盾构造、回改主流程、局部性、留痕、预算、振荡、回滚、接入顺序、端到端落库 |

### 7.2 执行中定下的关键判断（spec 未写死）

1. **因果边必须从「假设 ref」起连**：`impact.py` 以假设 ref 为根做下游遍历，若边只连
   `候选:阶段 → 候选:阶段`，根不可达 → `impacted_*` 恒为空，局部影响分析形同虚设。
   故第一条边是 `{id}:v{n} → {id}:structural_root`，之后逐阶段向下。
2. **主因被降级 → 必须同时翻状态**：校验规定 `confirmed` 的 primary 必须指向 `supported`
   候选、`hypothesis` 不得含 supported 且 primary 必为 null。所以回改主因时：
   候选 status→weak、primary_chain_id→None、attribution_status→hypothesis、置信降一档。
   若降级后仍存在别的 supported 候选（review 里少见），校验必不通过 → **回滚本次回改**
   （回改是加分项，不能让一次改口把整份增强搞丢），并记 rollback 计数。
3. **不重写链节点 claim**：`CausalNode` 没有版本化字段，改它等于无痕重写（违反 §3.2
   「记录修订前后」）。所以「受影响的下游」以 `RevisionDecision.impacted_claim_ids`
   记入留痕，标明哪些下游已被解锁、需要重推；重推交给裁决/下一轮，不在这里硬编。
4. **新陈述不用 LLM**：`build_contradiction` 是纯确定性拼接（原陈述 + 触发证据标题 +
   固定降级措辞），触发证据必须能在 `snapshot.sources ∪ 检索登记表` 里解析到。
   这是「不得凭空编造」最硬的实现方式，也顺带让回改可回放。
5. **校验器注入**：`apply_local_revision(validate=...)` 由 review 传入
   `validate_trace_against_snapshot`；研究层不反向 import agents 层（默认兜底才延迟导入）。

### 7.3 层次与顺序

- flag 依赖：A1 位于 P0 增强内部，需 **`review_v4_enhancement` + `review_local_revision`
  同时开启**才生效（只开 A1 不生效，属预期）。
- 顺序：`debate_gate → [局部回改] → 协作（可选）→ judgment_writer → risk_override → 校验`。
  回改放在协作之前，让协作看到「已被反证修正过」的候选与置信度。
- 留痕双份：`RevisionEvent`（正式契约：action/target_refs/触发证据/原因/case_version/
  created_at=snapshot.captured_at）+ `RevisionDecision`（改口前后/振荡/受影响下游），
  成对写入 `ReviewArtifact.local_revisions` 与 `AgentState.revision_events`。

### 7.4 验证输出

- 新增 21 条测试全绿：含「其余候选一字不改」（局部性）、「A→B→A 标 unstable」、
  「单假设第 3 次被 reject」、「run 级 ≤4 超出跳过」、「回改破坏校验则回滚」、
  「flag 关闭时回改函数不被调用（零回归）」、「端到端 state + artifact 都留痕」。
- 全量单测 **4886 passed, 1 skipped**；review 集成 53 passed。

### 7.5 已知边界（未做，如实记录）

- **链节点不重写**（见 7.2-3）：回改目前改的是候选的陈述/状态/选链/置信，链节点 claim
  原样保留。真正做到「重推下游 claim」需要 `CausalNode` 版本化或另开重写节点——属下一步。
- **回改素材上限**：只把 `counter_evidence_ids` 当矛盾源；若未来要让 A2 检索账本直接
  触发回改（而不是先被裁决引用进 counter），需要 debate_gate 认识登记表（当前不动 P0）。
- **振荡只能事后标记**：A→B→A 由历史决策判定并标 `oscillation=True`，不阻断流程；
  真正的「停手」靠单假设 ≤2 / run ≤4 的预算。

### 7.6 补完两条遗留（2026-11-28 夜，用户决策 A + A）

依据（查过原文）：LLM-MapRepair（ACL 2026）——冲突检测 → 错误定位 → **版本控制（保留原始
观测与推理）** → 只修被定位的那几处 → 回到检测；核心是 targeted / low-impact correction，
且每次改动都能回溯到原始观测。这正对应北极星 §3.2「解锁受影响的下游假设 + 保留不受影响
的证据和判断 + 记录修订前后的内容」。

#### ① 下游重推：LLM 定点重写（原「未做」第 1 条）

- 范围：只重写 `decision.impacted_claim_ids` 里**属于本候选、且非冻结阶段**的节点。
  `observable_result` 被显式排除——它描述的是收盘现象（事实），回改改的是解释，
  重写它等于把事实改成结论。
- 约束：`evidence_ids` 一律不动（不引入新事实）；模型多给的阶段丢弃、少给的保留原文；
  单条 claim 截断到 120 字；无证据可依就不改。
- 失败语义：LLM 异常/输出不合法 → 保留原 claim 并标 `deferred`，**回改本身照常生效**。
- 版本控制：留痕条目新增 `claims: {status, before, after, affected}`，与
  `event` / `decision` 并列写入 `ReviewArtifact.local_revisions` / `AgentState.revision_events`。
- 重写后再跑一次 `validate_trace_against_snapshot`；不通过则整体回滚（候选 + claim）。

#### ② 检索账本直接触发回改（原「未做」第 2 条）

- `debate_gate(..., extra_sources=)`：反证 id 的合法集合 = `snapshot.sources ∪ 检索登记表`，
  prompt 里同时给出发布时间与 origin。理由（主流做法）：检索证据与快照证据同属**一个证据
  命名空间**，按 provenance 过滤，而不是按来源类型各开一套——否则「分析中搜到的反证」
  永远进不了账。
- 零回归细节：没有登记表时 review 仍用旧的 `debate_gate(trace, snapshot, llm)` 调用形态
  （既有 monkeypatch 无需改动）。
- **反证不受地域限制**：`_validate_origin_consumption` 不再把 `counter_evidence_ids` 当作
  「支撑」来查（2026-10-15 规则的初衷是支撑）。否则 Tavily 外媒稿（多判 peripheral）
  永远无法反证 `domestic_macro_policy` 主因，第二条缺口只修一半。支撑/链节点的护栏不变。
  `REVIEW_PROMPT` 与校验重试提示同步改口径。

#### 验证

- `tests/unit/test_review_local_revision.py` 扩到 **32 条**：定点重写（阶段/证据/顺序不变）、
  改前改后留痕、越界阶段丢弃、超长截断、失败 deferred、无 llm 不重写、登记表反证触发回改、
  counter 豁免地域（且支撑仍被拦）。
- 全量单测 + review 集成 **4946 passed, 1 skipped**。

#### 仍未做（新的边界，继续如实记录）

- 重写只处理「已生效的回改」；被回滚/被预算拒绝的候选不会重写（没钱没理由）。
- claim 重写不校验「新 claim 是否仍被原 evidence 支持」——目前只保证不引入新证据 id 与
  长度上限。要更硬需要 claim→evidence 的 entailment 校验（成本高，留作评估项）。

### 7.7 对齐北极星原话的第三轮修正（2026-11-28 深夜）

用户指出三处「可能和原话不太匹配」，逐条复核后确认成立：

| 上一版做法 | 北极星原话 | 为什么不算对齐 |
|---|---|---|
| 回改陈述 = 原句 + 证据标题 + 固定后缀 | §1.2「拿到问题的答案，从而继续分析或**矫正思路**」 | 只记录了矛盾，没有产生新的理解——拼接不是矫正 |
| LLM 不可用/失败 → 原话保留、无标记 | §1.2「突然感觉前面梳理好的地方**不符合逻辑**」 | 报告会呈现「主因已降级、下游仍旧笃定」的虚假自洽 |
| claim 硬截断 120 字 | §1.2 要的是分析深度 | 会把一句推理拦腰砍断 |

#### 改法（主流依据：FinGround ACL2026 / ClaimCheck 的 verify-then-ground）

1. **陈述由模型真改写**：`draft_revision` 一次调用同时产出
   `revised_statement`（≤60 字）+ 受影响阶段的 `claims`（≤80 字/条）。
   为什么一次：陈述与下游话术必须同源，否则改完还是各说各话；也省一次调用。
2. **落地校验用规则，语义才用模型**：所有新出现的**数字 / 日期**必须在
   「触发证据 + 原陈述」里找得到（`_ungrounded_tokens`），否则：
   - 陈述 → 整条弃用，退回确定性拼接版本，`statement_status=fallback_ungrounded`；
   - claim → 只拒这一条（`claims.rejected[stage]` 记原因），其余照改（`partial`）。
3. **不再硬截断**：`_clip_claim` 在句读（。！？；，）处截断，上限放宽到 200 字；
   找不到合适句读就**保留原文**而不是砍一半。
4. **重写全失败要可见**：一条都没改成就给受影响阶段加〔待重推〕前缀
   （`observable_result` 除外，它是冻结事实），`claims.status=deferred`。
5. **回滚也要留痕**：`state` 里新增 `rollback` 条目（候选 / 原因 / 阶段），
   回答「这条反证为什么没改成结论」，不再只躺在日志里。

#### 顺手修掉的既有问题（改造前就在）

| 文件 | 问题 | 处理 |
|---|---|---|
| `iterate/evaluator.py` | 迁移遗留：本地重复定义 `VerificationScore` 遮蔽了新契约的 import，导致 `isinstance(score, VerificationScore)` 恒假（验证分支永远不进） | 删除本地重复类；对新契约用冗余别名显式转引（run_case / variant_engine 仍从本模块导入） |
| `tests/integration/test_midday_smoke.py` | `from aistock_agent.domain import jobs` 被写进模块 docstring 里 → `jobs` 未定义（F821），该冒烟一旦真跑必挂 | 把 import 移出 docstring；清掉未使用导入 |
| `tests/unit/test_review_debate_gate.py` | 未使用变量 `main_id`（F841） | 删除 |
| `tests/integration/test_morning_agent.py` | 日期回退逻辑已迁到 `utils.date.resolve_report_date`，测试仍在 patch 早已不存在的 `morning.shanghai_today`（且 `create=True`）→ 断言靠"今天恰好不是 2026-07-23"侥幸成立，属假绿 | 改为 patch `aistock_agent.utils.date.shanghai_today` |
| `tests/unit/test_news_tools_time.py`（本轮新增） | **我自己写的**：patch 了 `node_api` 单例的实例属性 `get`，teardown 会留下同名实例属性永久遮蔽类方法 → 跑「单测+集成」时 `test_historical_phenomena` 全挂（Node close-snapshot returned None） | 改为 patch 类方法 `type(node_api).get`（与历史污染事故的修法一致） |
| `tests/unit/test_sentiment_temp_date_param.py` | **同款历史遗留**：3 处 `monkeypatch.setattr(node_api, "get", ...)`（实例级）→ 只要它先跑，后面所有走快照构建的集成测试都拿到 `None`。二分定位到它（单跑它 + 历史现象必红） | 改为 patch 类方法，fake_get 补 `self` |
| 本次触碰的 19 个文件 | I001 import 排序 | 全部清零（`review.py` 的老 I001 一并修掉） |

仓库级仍有 **195 处 I001 + 41 处 F401**（在本次未触碰的 worker 文件里），属纯格式化历史
遗留，建议单独一个 lint 提交一次清完——没有混进本次改动，避免语义 diff 被格式噪音淹没。

#### 验证

- `test_review_local_revision.py` 扩到 **40 条**，新增覆盖：LLM 真改写陈述、编造数字的陈述
  退回确定性版本、有据数字的陈述保留、编造数字的 claim 被单条拒绝、超长 claim 句读截断、
  无句读保留原文、无 LLM 时打〔待重推〕、回滚留痕。
- 既有问题修复后：`test_iterate_*` + `test_midday_smoke` + `test_review_debate_gate` **61 passed**。
- 全量单测 + 集成：见交付说明。
- 顺带收获：跑全量集成时暴露了**跨测试污染**（实例级 patch `node_api.get` 永久遮蔽类方法），
  二分定位到 `test_sentiment_temp_date_param.py`（历史遗留）+ 我新写的那条，均已改为类级 patch。
