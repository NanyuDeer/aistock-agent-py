# P0 执行 Spec：review.py 增强（竞争假设 + 反证 + 单写者）

> 日期：2026-11-28
> 状态：已完成（2026-11-28 已实现并测试通过；另追加 risk_override + 投影层三字段到 judgment_writer）
> 总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`（先读这个）
> 前置要求：执行前必须先读总纲文档第 7 章（与 V4 的关系及合并路径）和第 7.8 节（现有 worker 三类模式）

---

## 0. 给执行者的启动说明

如果你是在新会话里接到这个 spec，请按以下顺序读文件：

1. **先读总纲**：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`——理解整体架构定位和合并路径
2. **再读本 spec**：理解 P0 具体要改什么
3. **参考 V4 经验**：`aistock-agent-py/docs/brain-v4/packets/` 里的 P27（按需搜索）和 P28（研判叙事）——这些是 V4 已解决的同类问题
4. **参考 V4 设计**：`aistock-agent-py/docs/brain-v4/smart-brain-v4-design.md`——contracts/controller/deliberation 的完整设计
5. **北极星目标**：`aistock-agent-py/docs/brain-v4/north-star.md`——产品目标和 AI 工作纪律

**关键约束**：
- 不在 brain_v4 文件夹里做任何改动（已冻结）
- 不复制 brain_v4 代码，用 import 引用
- 不动其他 10 个 worker
- feature flag 控制，旧链路继续跑
- 先写单元测试在本地验证，再到服务器跑 live run
- 改动 1 采用「方案 A」：**4 个 category 字符串保持不变**，只放宽约束（不强迫填满 + 加 custom 槽）

---

## 1. 目标

在 review.py 上验证"V4 设计资产 + 现有 worker 链路"能不能融合。review.py 已有 V4 基因（候选解释+六因子+事实冻结+校验），只缺三块：

1. 候选解释是 4 个固定类别，且 LLM 被强制"每类各填一条"，不是动态生成的竞争假设
2. 没有主动找反证的机制（有字段没机制）
3. LLM 直接输出完整结果，没有单写者裁决

P0 补这三块，用 feature flag 控制开关。

**改动 1 的范围定案（方案 A）**：
- 4 个 category 的字符串**不变**（下游 briefing / 前端 / 复盘 / attribution_feedback 都依赖它们）
- 只做三件事：① 不强迫填满 4 类；② 加一个 `custom` 槽给"4 类之外的具体原因"；③ 放宽校验
- **不做**：独立的自由假设字段、投影层、四链多标签加权评分（0.42/0.31/…）——那些是 P2，现在做是过度设计
- "残差/不强行解释"的出口已存在：`attribution_status` 的 `insufficient`/`not_applicable` + `unresolved_questions`，P0 保留并确保 debate_gate / judgment_writer 不得把 insufficient 强行改成 confirmed

---

## 2. 现有代码结构（改动前必读，行号已按 2026-11-28 实况核对）

### 2.1 review.py 关键代码位置

```
review.py:72   REQUIRED_CANDIDATE_CATEGORIES（4 个固定类别，set）
review.py:170  _build_trace_llm（构造 LLM 实例）
review.py:192  _generate_trace_with_retry（单次推理 + 解析失败重试）
review.py:243  _generate_validated_trace（生成 + 校验 + 重试一次）
review.py:592  validate_trace_against_snapshot（校验证据引用/归因/选链/六阶段/候选类别）
review.py:615  categories = {candidate.category ...}  ← 候选类别硬校验
review.py:617  len(trace.candidates) != 4           ← 硬约束：恰好 4 条
review.py:618  categories != REQUIRED_CANDIDATE_CATEGORIES  ← 硬约束：精确等于 4 类
review.py:619  {candidate.id ...} != categories      ← 硬约束：id == category
review.py:740  _OVERSEAS_MACRO_ALLOWED_CATEGORIES（外围证据可支撑的类别白名单，frozenset）
review.py:749  _validate_origin_consumption（origin 消费规则）
review.py:855  render_market_trace_markdown（渲染）
review.py:1167 run()（LangGraph/HTTP 入口；LLM 调用在 1318）
review.py:1387 run_review()（scheduler 定时入口；LLM 调用在 1540）
```

### 2.2 market_trace.py 关键 schema

```
market_trace.py:112  CandidateExplanation（category Literal 在 114-119，已有 counter_evidence_ids）
market_trace.py:200  MarketTraceResult（已有 attribution_status + confidence；extra="forbid"）
```

注意：`CandidateExplanation.category` 是 `Literal[4 个固定值]`，`MarketTraceResult` 是 `extra="forbid"`——LLM 输出第 5 个 category 会被 `model_validate_json` 直接拒绝。

### 2.3 现有链路

```
run / run_review
  -> build_market_trace_snapshot（冻结事实）
  -> _generate_validated_trace（单次 LLM 推理 + 校验 + 重试一次）
  -> render_market_trace_markdown（渲染）
  -> archive + cache + persist
```

---

## 3. 改动清单

### 改动 1：候选假设增强（方案 A）——改 review.py + market_trace.py + prompt

**现状**：
- `REQUIRED_CANDIDATE_CATEGORIES`（review.py:72）写死 4 类；prompt 写"按四个固定 category 各给一条候选"，导致 LLM 被迫把 4 类全填满（停在表面），且真正在 4 类之外的具体原因（如"量化踩踏"）被塞进大类、verdict 丢特异性。
- `category` 是 `Literal[4 值]`（market_trace.py:114-119），校验硬性要求 `len==4` 且 categories 精确等于 4 类（review.py:615-621）。

**改法（4 类保留，不改类别名）**：

1. **不强迫填满**（改 prompt）："4 类各给一条" → "4 类作为检查清单各过一遍，但只对真正相关的类别给完整链；无关类别 verdict 写'不适用'、status 用 rejected 或 insufficient、chain=null"。
2. **加 custom 槽**（改 prompt + schema）：允许第 5 条候选 `category="custom"`，给真正在 4 类之外的具体原因一个出口，verdict 写具体原因（如"某量化基金盘中被强平引发流动性踩踏"）。
3. **schema**：`CandidateExplanation.category` 的 Literal 加 `"custom"`（4 值 → 5 值）。`CandidateExplanation` 其他字段（含 counter_evidence_ids）不动。
4. **校验放宽**（改 review.py:615-621）：
   - `len(trace.candidates) != 4` → 改为 `len < 4 or len > 5`（允许 4 或 5 条）
   - `categories != REQUIRED_CANDIDATE_CATEGORIES` → 改为要求 `REQUIRED_CANDIDATE_CATEGORIES <= categories <= REQUIRED_CANDIDATE_CATEGORIES | {"custom"}`（4 类必含，custom 可选且最多 1 条）
   - `id == category` 约束不变（custom 的 id 也是 "custom"）
5. **不强行解释（残差出口保留）**：`attribution_status` 的 `insufficient`/`not_applicable` + `unresolved_questions` 已是"无法解释"的出口，保留；debate_gate / judgment_writer 不得把 insufficient 强行改成 confirmed。

**不改**：
- 4 个 category 的字符串本身（下游 briefing/前端/复盘/attribution_feedback 依赖它们）
- `_OVERSEAS_MACRO_ALLOWED_CATEGORIES`（custom 不加入白名单——保守：外围证据不能支撑 custom 候选）

### 改动 2：debate_gate 节点（新增）

**现状**：`_generate_validated_trace` 生成结果后直接渲染+归档，没有反证挑战。

**改法**：在 `_generate_validated_trace` 后、`render_market_trace_markdown` 前，加一个 `debate_gate` 步骤：

```python
async def debate_gate(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm,
    gap_search_tool=None,  # 可选：从 brain_v4 import
) -> MarketTraceResult:
    """对主假设主动找反证，返回增强后的 trace。"""
    # 1. 取 trace 里 status=supported 的候选作为主假设
    # 2. 让 LLM 找 1-2 条反证（"什么证据能推翻这个假设？"）
    # 3. 如果有 gap_search_tool，按关键词搜索补充证据
    # 4. 把反证写入对应候选的 counter_evidence_ids
    # 5. 如果反证足够强，降低 confidence 或调整 attribution_status
    # 6. 返回增强后的 trace（不替换原 trace，是增强）
    # ⚠️ 不得把 insufficient 强行改成 confirmed
```

**参考**：brain_v4 的 `deliberation/` 模块（import 引用，不复制）

**feature flag**：`REVIEW_V4_ENHANCEMENT=true` 时执行 debate_gate，false 时跳过

### 改动 3：judgment_writer（新增）

**现状**：LLM 直接输出完整 MarketTraceResult（含结论+情景+六因子链）。

**改法**：在 debate_gate 后加一个 `judgment_writer` 步骤：

```python
async def judgment_writer(
    trace: MarketTraceResult,  # debate_gate 增强后的
    snapshot: MarketTraceSnapshot,
    llm,
) -> MarketTraceResult:
    """单写者裁决：汇总主假设+反证，生成最终判断。"""
    # 1. 读取所有候选假设+反证
    # 2. 让 LLM 做最终裁决：哪个假设最被证据支持？
    # 3. 生成 attribution_summary（叙事性结论，不是模板句）
    # 4. 保留多时间周期/多链判断（不强行合并）
    # 5. 返回带最终判断的 trace
    # ⚠️ 证据不足时保持 insufficient，不得硬造结论
```

**参考**：brain_v4 的 P28（judgment narrative 从 analyst claim 组合，不是模板句）

**feature flag**：`REVIEW_V4_ENHANCEMENT=true` 时执行 judgment_writer，false 时跳过

### 改动 4：feature flag（新增）

在 `config.py` 的 `Settings` 里加：

```python
REVIEW_V4_ENHANCEMENT: bool = False  # 默认 false，灰度时切 true
```

**注意：有两处入口，都要插 flag**：
- `run()`（review.py:1167，LangGraph/HTTP 入口，LLM 调用在 1318）
- `run_review()`（review.py:1387，scheduler 定时入口，LLM 调用在 1540）

```python
if settings.REVIEW_V4_ENHANCEMENT:
    trace = await _generate_validated_trace(llm, messages, snapshot)
    trace = await debate_gate(trace, snapshot, llm, gap_search_tool=gap_search)
    trace = await judgment_writer(trace, snapshot, llm)
else:
    trace = await _generate_validated_trace(llm, messages, snapshot)  # 旧链路
```

### 改动 5：gap_search 工具接入（可选，P0 可不做）

如果 P0 要接按需搜索：
- 从 `brain_v4/tools/tool_map.py` 的 `news_search` ToolSpec import（不复制代码；注意：brain_v4 **没有** `tools/gap_search.py` 这个文件，按需搜索能力是 tool_map 里的 `news_search`）
- 或直接用现有 `tavily_finance_search`（chat.py 已在用）
- gap_search 结果写入 snapshot 的证据列表（append-only）

**P0 可以先不接 gap_search**，只做改动 1-4。gap_search 放 P1。

---

## 4. 不动的部分

- 其他 10 个 worker（morning/stock/sector/event/wind_leader/hot_burst/broadcast/alert/iterate/rhythm_master）
- brain_v4 文件夹（冻结，只 import 不修改）
- supervisor 意图路由
- 双层输出 schema（display_report + podcast_brief）
- 4 个 category 的字符串本身（下游依赖）
- scheduler 时间窗
- event_scrape 中台
- iterate sandbox
- app-api（P0 阶段不需要改 app-api，briefingEnvelope 加字段放 P1）

---

## 5. 验证方式

### 5.1 单元测试（本地，mock 数据）

1. 测试不强迫填满：给 mock snapshot，验证 LLM 可以只给 1-2 个类别完整链、其余"不适用"
2. 测试 custom 槽：验证能提出第 5 个 `category="custom"` 候选
3. 测试校验放宽：4 条（无 custom）和 5 条（含 1 条 custom）都能通过；6 条或缺 4 类之一被拒绝
4. 测试 debate_gate：给 mock trace，验证反证被写入 counter_evidence_ids，且 insufficient 不被改成 confirmed
5. 测试 judgment_writer：给 mock trace+反证，验证最终判断和 attribution_summary
6. 测试 feature flag：false 时走旧链路，true 时走新链路
7. 旧链路测试全部通过（回归）

参考 V4 packets 的验证格式：红态（实现前测试失败）-> 绿态（实现后测试通过）

### 5.2 Live run（服务器，真实数据）

1. `REVIEW_V4_ENHANCEMENT=false` 跑一次旧链路（基线）
2. `REVIEW_V4_ENHANCEMENT=true` 跑一次新链路（增强）
3. 对比两次结果：
   - 新链路是否不再"4 类全填满"（无关类别是否"不适用"）？
   - 新链路是否在 4 类之外提出了具体原因（custom）？
   - 新链路的反证是否被写入 counter_evidence_ids？
   - 新链路的 attribution_summary 是否比旧链路结论更有依据？
   - 新链路是否没有把 insufficient 强行改成 confirmed？
   - 新链路的延迟是否可接受？

### 5.3 成功标准

- 旧链路测试全部通过（零回归）
- 新链路不再强迫填满 4 类（无关类别写"不适用"）
- 新链路能在 4 类之外提出具体原因（custom 槽非空时 verdict 有具体原因）
- 新链路能主动找反证（counter_evidence_ids 非空）
- 新链路有 attribution_summary（不是模板句）
- 新链路不强行解释（insufficient 不被覆盖成 confirmed）
- 新链路延迟不超过旧链路的 2 倍

---

## 6. 文件清单

| 文件 | 改动类型 | 说明 |
|------|---------|------|
| `src/aistock_agent/agents/workers/review.py` | 修改 | 改动 1（校验放宽 615-621）、改动 2、改动 3、改动 4（两处入口） |
| `src/aistock_agent/prompts/workers/review.py` | 修改 | 改动 1（不强迫填满 + custom 槽的 prompt 指令） |
| `src/aistock_agent/schemas/market_trace.py` | 修改 | 改动 1（category Literal 加 "custom"） |
| `src/aistock_agent/config.py` | 修改 | 改动 4（加 REVIEW_V4_ENHANCEMENT flag） |
| `src/aistock_agent/research/` | 新增目录 | debate_gate.py + judgment_writer.py（新建） |
| `tests/unit/test_review_debate_gate.py` | 新增 | 单元测试 |
| `tests/unit/test_review_judgment_writer.py` | 新增 | 单元测试 |
| `tests/unit/test_review_feature_flag.py` | 新增 | feature flag 测试 |
| `tests/unit/test_review_candidates.py` | 新增 | 改动 1 校验放宽 + custom 槽测试 |

**不动的文件**：brain_v4 文件夹所有文件、其他 worker、app-api、前端

---

## 7. 从 brain_v4 import 的模块

P0 阶段可以从 brain_v4 import 的（不复制，直接引用）：

- `brain_v4.deliberation`（参考反证挑战的逻辑；目录下有 judge.py / beliefs.py / convergence.py 等）
- `brain_v4.contracts.judgment`（参考 V4Judgment 的 narrative 设计）
- `brain_v4.tools.tool_map`（`news_search` ToolSpec；如果 P0 要接按需搜索）

**注意**：
- brain_v4 **没有** `tools/gap_search.py`，按需搜索能力在 `tools/tool_map.py` 里以 `news_search` ToolSpec 形式存在（P27 成果）
- import 时只引用不修改 brain_v4 的代码。如果需要改 brain_v4 的代码才能用，说明 P0 范围需要调整，先停下来讨论

---

## 8. 风险与回滚

### 风险
1. debate_gate/judgment_writer 增加 LLM 调用次数，token 成本和延迟翻倍——参考 V4 P12（token 预算真实计数）和 P28（合成超预算根治）
2. custom 候选可能产生不合理内容——需要 prompt 约束 + 校验（custom 最多 1 条）
3. judgment_writer 可能覆盖 debate_gate 的反证——单写者只裁决不删反证
4. 不强迫填满可能让 LLM 偷懒（少写链）——prompt 明确"相关类别必须给完整链"，校验保证至少 1 条 supported/weak 有链

### 回滚
- `REVIEW_V4_ENHANCEMENT=false` 立即回到旧链路
- debate_gate.py / judgment_writer.py 删除即回滚
- review.py 的改动是 if-else 分支，删除 else 分支外的代码即回滚
- category Literal 加 "custom" 是加性改动，删除即回滚
- 不涉及数据库迁移
