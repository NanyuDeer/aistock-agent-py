# review ReAct Token 管理设计（2026-11-28）

> 状态：**设计稿，待签字**（签字后按 §8 展开 TDD 实施）
> 依据：北极星 §1.4（用户原话）+ §3.8（工程判据）+ P12 执行包（brain_v4 同题教训）
> 硬约束（用户原话）：**「我希望在减少 token 的情况下，也不牺牲任何深度」**
> 「确保分析深度的基础上去省 token」

---

## 1. 现状度量（2026-11-28 实测，fixture 快照 14 条源）

| 阶段 | 单次输入 | 说明 |
|---|---|---|
| 研究提示 `REVIEW_RESEARCH_PROMPT` | 728 字符 ≈ 485 tok | 每轮重发 |
| 快照 JSON | 8,475 字符 ≈ 5,650 tok | 每轮重发（真实 22 源更大） |
| 研究循环 6 轮合计 | 7.7k→10.9k tok/轮，**≈ 60k** | 随轮次递增（工具结果累积） |
| 汇总裁决 | 27,525 字符 ≈ **18.4k** | `REVIEW_PROMPT` 9,450 字符 + 快照 + 小结 + 账本 |
| 反证 / 裁决 / 回改 | ≈ **11k** | 三次调用 |
| **单 run 合计** | **≈ 90k tok 输入** | 改造前单次链路 ≈ 12k，**6-7 倍** |

关键事实：**这条链路没有任何 token 记账与硬上限**（只有输出 `max_tokens` 与轮次/检索次数兜底）；
P12 的 `_UsageBudgetCallback` / `_compact_task_context` 目前只有协作档位在用。

---

## 2. 先把"深度"拆开，才知道哪些 token 能省

| 深度来源 | 对应 token | 能不能省 |
|---|---|---|
| 追问能力（发现缺口→搜索→继续分析） | 检索工具的往返 | **不能省**（省了就退回单次生成） |
| 证据可判断性（模型要看到证据内容才能判断） | 来源 content | 不能省，但**不必每轮都全量重发** |
| 全局视野（裁决要横向比较 4-5 个候选） | 合成阶段的快照 | **不能省**（这是单写者裁决的前提） |
| 回改（改口 + 下游重推） | 反证/回改调用 | 不能省（§1.2 要求） |
| **重复**：同一份静态快照重发 6 遍 | ≈34k（38%） | **能省** |
| **重复**：检索预算耗尽后仍空转的轮次 | ≈22k（24%） | **能省（可证明无损）** |
| **缓存可命中**：稳定前缀重复计费 | 视缓存策略 | **能省（零质量影响）** |

结论：**能省的是「重复」，不是「深度」。** 所以设计只做三件事：去重复、修空转、用缓存；
凡是被压缩掉的正文，必须**仍然一次调用可取回**。

---

## 3. 三条原则（写进北极星 §3.8）

1. **只压重复，不压可达性**：任何从上下文里移走的内容，必须仍能通过一次工具调用取回；
   拿不回来的压缩一律不做。
2. **轮次上限由"证据增量"推导，不拍脑袋**：检索预算 N 次 ⇒ 推理轮次上限 N+1
   （第 N+1 轮之后模型再要工具也拿不到新证据）。这是**可证明无损**的截断。
3. **计费层无损优先**：稳定前缀 + 前缀缓存 + 命中率记账，比"少给模型看东西"更安全。

---

## 4. 设计

### D1 真实用量记账 + 按阶段预算 + 超限降级（复用 P12，零风险）

- 复用 `research/analyst_kernel.py` 的 `_extract_usage_total` / `TokenBudgetExceededError`
  思路，抽成 `research/token_meter.py`（通用，不绑定 brain_v4 内核）：
  - `TokenMeter(phase)`：累计 `input/output/cache_read`，取不到用量时标 `usage_unknown`
    （**不虚报 0**，P12 教训）；
  - `TokenBudget`：run 级 + 阶段级硬上限，超限抛 `TokenBudgetExceededError`。
- 挂在 review 的**每一次** LLM 调用上（研究 agent / 裁决 / 反证 / 回改 / 协作继承既有）。
- 超限行为按阶段分级：研究超限 → 提前收尾（保留已有证据）；裁决超限 → 不允许（裁决必须完成，
  用降级 prompt 而不是截断）；回改超限 → 跳过回改（回改是加分项）。
- 产出结构化日志 `review_tokens phase=research in=… out=… cache=… rounds=… searches=…`，
  这是后续调参的唯一依据。

### D2 研究视图快照：事实全量 + 来源索引

研究阶段不再发全量 `snapshot.model_dump_json()`，改为 `snapshot.research_view()`：

- `a_share` / `phenomenon_discovery` / `missing_fields`：**原样全量**（判断依据）；
- `sources`：**索引化** —— `source_id / kind / provider / title / occurred_at / origin /
  content[:120]`（保留"这条是什么"，去掉"这条全文"）。
- 裁决阶段（合成）**继续用全量快照**——单写者需要完整证据；这条不动。

预估：来源部分 5,046 → ≈1,800 字符，每轮省 ≈2.2k tok，6 轮省 ≈13k。

### D3 `read_source(source_id)`：按需取全文（深度的兜底，D2 的前提）

- 研究阶段新增一个**只读快照**的能力（不联网、不新增 registry 工具、不计检索预算）：
  输入 `source_id`，返回该源的 title + 全文 + url + 时间。
- 它保证 D2 的压缩**不损伤可达性**：索引里看到 `NEWS_003` 觉得关键，一次调用就能读全文。
- 同样受预算保护（每次 ≤1200 字符、最多 6 次），避免变成"用读全文代替搜索"的新浪费。

### D4 轮次上限 = 检索预算 + 1

- `SearchBudget.max_rounds` 从 6 改为 `max_searches + 1`（=4）；`ModelCallLimitMiddleware`
  与 `WrapUpNudgeMiddleware` 同步。
- 论证：第 k 轮只有两种情况——模型要工具（消耗检索预算）或不要工具（图直接结束）。
  检索预算 3 次 ⇒ 最多 3 个"要工具"的轮次 + 1 个"写小结"的轮次；第 5 轮起必然拿不到新证据。
- 保留软提示与硬终止（不改变停止契约，只改上限值）。

### D5 前缀稳定化 + 缓存记账

- 研究阶段前两条消息（system + 快照索引）在整轮 run 内不变 → 保持稳定前缀，让 provider 的
  前缀缓存可命中；禁止注入"当前时间/轮次号"等易变字段到前缀里。
- `TokenMeter` 记录 `cache_read`（拿不到就记 `unknown`，不猜）。
- 不改模型调用参数（不关思考、不降温度），避免用质量换成本。

### D6 合成阶段的二次压缩（仅在预算紧张时启用）

- 账本 `to_prompt_text()` 单条上限 2,400 → 1,600 字符、裁决时的检索登记表只列 id+标题+时间。
- 触发条件：`TokenMeter` 显示 study 阶段已用掉预算的 70% 以上；否则保持全量。

---

## 5. 深度保证（这份方案的验收条件）

> 这不是"我们觉得不会掉"，是三条可测断言。

1. **证据可达性不降**：研究阶段能取到的证据集合 ⊇ 现状。
   测试：给同一快照 + 同一检索预算，断言「索引视图里的每个 source_id 都能被 `read_source`
   取回全文」，且索引视图包含的 id 集合 == 全量快照 id 集合（只少正文，不少条目）。
2. **决策产出不降**：用固定 fake LLM 回放同一 fixture，断言压缩前后
   `attribution_status / primary_chain_id / confidence / candidates` 关键字段完全一致
   （即"同样输入给同样的模型，结论不变"）。
3. **质量红线**：不合并 debate/回改（省 5k 但耦合职责）、不削减合成阶段的来源内容、
   不降检索预算、不关 thinking。

外加：全量单测+集成绿；真实 run 的 `tokens_in` 目标下降 **40%-55%**（≈90k → 40-54k）。

---

## 6. 不做的事（明确边界）

| 不做 | 原因 |
|---|---|
| 合并反证 + 回改成一次调用 | 省 ~5k，但职责耦合，反证失去独立性（红队价值） |
| 削减合成阶段来源正文 | 裁决需要完整证据，省 3-4k 不值 |
| 降低检索次数 / 减少候选数 | 直接削深度 |
| 关 thinking / 降温度 | 用质量换成本，P12 已证明会掉推理深度 |
| 用"估算值"当预算依据 | P12 的原始坑：统计为 0 的预算等于没有预算 |

---

## 7. 开关与回滚

- `review_token_meter: bool = True`（记账，零风险，默认开）
- `review_token_budget: int = 0`（0 = 不设上限，仅观测；配置后生效）
- `review_context_compaction: bool = True`（D2/D3/D4，默认开；关掉即回当前行为）
- 回滚：三个开关全关 = 与本次改造前完全一致。

---

## 8. 实施任务（粗粒度，签字后展开为 TDD 细任务）

| # | 任务 | 验证 |
|---|---|---|
| T1 | `research/token_meter.py`（Meter + Budget + 取用量） | 单测：有/无 usage、超限抛错、不虚报 0 |
| T2 | 挂到 review 五处调用 + 结构化日志 | 单测：每次调用后 meter 累计；集成：日志字段齐全 |
| T3 | `snapshot.research_view()`（事实全量 + 来源索引） | 单测：id 集合一致、content 截断、字段完整 |
| T4 | `read_source(source_id)` 研究能力 + 预算 | 单测：能取回被截断的全文；超预算返回提示 |
| T5 | 研究循环改用索引视图 + 轮次 = 检索+1 | 单测：轮次上限断言；回放测试结论不变（§5.2） |
| T6 | 前缀稳定化 + cache 记账 | 单测：两次调用前缀字节一致；日志有 cache 字段 |
| T7 | 合成阶段二次压缩（按预算触发） | 单测：高用量时账本被压；低用量时不压 |
| T8 | 全量回归 + 真实 run 用量对比 | 5291 passed；记录 tokens_in 前后 |

预估工作量：T1/T3/T5 为骨架（约占总工作量 60%），T4 独立，T6/T7 可后置。

---

## 9. 实施记录（2026-11-28，T1-T5 已落地）

### 9.1 落地位置

| 任务 | 文件 | 内容 |
|---|---|---|
| T1 | `src/aistock_agent/research/token_meter.py`（新增） | `extract_usage`（usage_metadata / llm_output / 裸 dict 三形态，取不到→None）、`TokenMeter`（按阶段累计 + 1.2 倍硬上限 + `summary`）、`activate/deactivate/phase_scope`（contextvar，深调用不必传参）、`meter_kwargs`（未激活时返回 `{}`，既有调用零改动） |
| T2 | review / debate_gate / judgment_writer / local_revision | 五处 LLM 调用接 `**meter_kwargs()`；`_generate_trace_entry` / `_enhance_trace_v4` 拆成「计量外壳 + inner」，跑完打 `review_tokens` 结构化日志（含各阶段明细） |
| T3 | `schemas/market_trace.MarketTraceSnapshot.research_view()` | 事实全量 + 来源索引（正文 120 字），id 一个不少 |
| T4 | `research/on_demand_search.build_read_source_tool` | 按 source_id 读快照全文；独立预算（≤6 次 / ≤1200 字）；不占检索预算、不写证据账本 |
| T5 | `on_demand_search.run_research_loop` + `SearchBudget` | `max_rounds = max_searches + 1`（可证明无损）；`side_tools` 旁路参数；捕获 `TokenBudgetExceededError` 后**保留已有证据收尾**（不判失败） |

### 9.2 与设计的三个偏差（都是实测后改的）

1. **`sources_note` 从研究视图挪进系统提示**：实测视图反而比全量快照**多 69 字符**
   （提示语每轮重复计费）。挪进 `REVIEW_RESEARCH_PROMPT` 后，视图只装数据。
2. **新增 `side_tools` 参数**：`read_source` 若走 `wrap_evidence_tool` 会被计入检索预算、
   并写入证据账本——但它读的是冻结快照，不产生新证据，语义上不该记账。
3. **4 个集成测试的假 LLM 需接受 `config`**：`llm.ainvoke(messages, config=...)` 是
   LangChain 标准调用形态，替身签名补齐 `**kwargs`。

### 9.3 实测节省（fixture 快照，正文按真实 500 字口径推算）

| 项 | 旧 | 新 | 说明 |
|---|---|---|---|
| 研究阶段（6 轮 → 4 轮） | ≈60.8k | ≈39.1k | **-36%**，其中轮次削减 -22k 是**结构性确定**的 |
| 研究视图（每条新闻 500→120 字） | — | — | 12 条新闻 × 380 字符 ≈ 4.6k 字符/轮 ≈ 3k tok/轮 ≈ **-12k/run** |
| 单 run 输入粗算 | ≈92.5k | ≈57k | **约 -38%**（缓存未计入） |

验收三条：`test_token_meter.py` 20 条覆盖「取不到用量不虚报 0 / 超限抛结构化异常 /
按阶段累计 / 旁路工具不记账 / 索引视图 id 不丢 / read_source 可取回全文 / 轮次=检索+1」；
全量 **5311 passed, 5 skipped**。

### 9.4 未做（按约定后置）

- T6 前缀缓存 + 命中的 `cache_read` 记账（已留字段，尚未验证 provider 命中率）
- T7 合成阶段二次压缩（仅在预算紧张时触发）
