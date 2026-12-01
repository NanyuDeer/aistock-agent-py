# P2 执行 Spec：扩展到其他深度 profile + 错误分类 + 弱反馈升级

> 日期：2026-11-28
> 状态：已完成（2026-11-28 落地 + 测试通过；改动1 morning 不做 debate_gate，改动5/6 已实现）
> 总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`（第 7.9 节 P2）
> 前置：P0（review debate_gate/judgment_writer）+ P1（方法库 + method_selector）已完成

---

## 0. 给执行者的启动说明

先读：总纲第 7.8 节（worker 三类模式）、第 7.9 节 P2、P0/P1 spec。

关键约束：
- feature flag 各自独立：`MORNING_V4_ENHANCEMENT` / `EVENT_V4_ENHANCEMENT`，互不影响
- brain_v4 只 import 不修改
- 每个改动先写单元测试（红态→绿态→live run）

---

## 1. 目标

1. morning（A 类 ReAct）加 debate_gate + 方法卡，升级为 A+ 类
2. event（C 类多步模块化）加反证/单写者，升级为 C+ 类
3. iterate 扩展错误分类（对齐十类方向）
4. attribution_feedback 从 observe 升级为 method_selector 输入

---

## 2. 现有代码结构（改动前必读，已核对）

### 2.1 morning.py（A 类，826 行）

- `create_react_agent(llm, tools)`，LLM 自主搜索（morning.py:267-269）
- 产出双层输出（display_report + podcast_brief）
- **没有** debate_gate / judgment_writer / 方法卡
- 缓存/归档/持久化已中心化

### 2.2 event.py（C 类，994 行）

5 个独立 LLM 调用（event.py:756-866）：
```
Call 1 _analyze_understanding (flash, no tools)        → 事件理解
Call 2 _analyze_transmission  (deep, ReAct + tools)    → 传导路径
Call 3 _analyze_history       (flash, ReAct + tools)   → 历史复盘
Call 4 _analyze_investment    (flash, no tools)        → 投资建议
Call 5 _generate_podcast      (flash, no tools)        → 播报摘要
```
- 每步不同模型/工具/prompt，结构最接近 V4 多节点图
- **缺**：反证、回改、单写者
- 已有 `_constrain_transmission_for_downstream`（event.py:636）收敛到图谱事实边界

### 2.3 iterate/evaluator.py（573 行）

现有评分：
- `evaluate_attribution`：方向 0.2 / 驱动 0.5 / 板块 0.3 三维（方向/驱动/板块）
- `evaluate_verification`：预判验证评分（hit_rate / direction / condition_met）
- **没有**错误分类十类

### 2.4 brain_v4/verification/error_tags.py（86 行，已有 7 个错误标签）

`classify_error()` 已实现：`direction_wrong` / `cause_wrong` / `overconfidence` / `time_leakage` / `shallow_evidence` / `unsupported_edge` / `insufficient_missed`。

总纲 2.1 列的十类是：direction / timing / magnitude / cause / overconfidence / missed_variable / regime_mismatch / bad_method / bad_revision / data_leakage。brain_v4 的 7 标签与十类**不完全对齐**（缺 timing/magnitude/missed_variable/regime_mismatch/bad_method/bad_revision，多了 shallow_evidence/unsupported_edge/insufficient_missed）。P2 需先定对齐口径，不直接照搬。

### 2.5 attribution_feedback.py（623 行，完整 observe 模式）

- `suggest()`（attribution_feedback.py:222）：命中率 → downgrade / upgrade / hold
- `run_attribution_feedback()`：聚合 → 建议 → 落审计表（app-api `attribution_feedback_signals`）
- 现状 mode 只有 observe/off，**不真正应用权重**（应用层留待真实样本后立项）
- 已能回读复盘报告的 driver_type（`_driver_type_for_date`，attribution_feedback.py:365）

---

## 3. 改动清单

### 改动 1：morning **不做** debate_gate（判定不适用）

经对照 V4 设计与 morning 实际代码，**判定 morning 不适合 debate_gate/judgment_writer**：
- morning 输出是长文简报（summary/details/stocks/risks），没有"主假设 + 竞争假设"的结构，debate_gate 无从下手；
- morning 是"盘前总览"，不是"归因"任务；
- morning 的"深度"靠 **方法卡（macro_overview）+ 按需搜索**（P1 已做）体现，不是反证/单写者。

**本改动删除**，`MORNING_V4_ENHANCEMENT` flag 不建。

### 改动 2：event 加传导链反证/单写者（C → C+）

event 是"传导链分析"，反证对象是**传导链**（"这条传导是否被其他因素抵消"），不是 review 的"候选类别"，debate_gate 需适配：
- `debate_gate`：对 Call 2 的传导链找反证（复用 research/debate_gate.py，但输入是传导链而非 candidates）
- `judgment_writer`：汇总 5 步 + 反证，单写最终 investment 结论

feature flag：`EVENT_V4_ENHANCEMENT`（默认 false）。

**注意**：event 是秒级对话入口，加两步会显著增加延迟，必须做延迟评估；若不可接受，只对"重大事件"（impact_score 高）加增强，普通事件走旧链路。

### 改动 3：iterate 接入错误标签（吸收 V4 §10.2）

- 把 brain_v4 `verification/error_tags.py` 的 `classify_error` 接入 iterate 的 `evaluate_attribution`，让评分产出"错在哪一类"
- **先落地 3 个核心标签**：direction_wrong / cause_wrong / overconfidence（可直接从现有评分派生：direction_score==0 → direction_wrong；drivers_score 低 → cause_wrong；高置信 miss → overconfidence）
- 十类对齐口径（magnitude/timing/missing_driver/…）**先讨论再扩展**，不照搬
- 目标：iterate 的 gap_analysis 从"分数"升级为"错在哪类"，variant_engine 据此生成更有针对性的变体

### 改动 4：attribution_feedback observe → method_selector 输入

- 现状：建议只落审计表，不回馈
- 改动：把 attribution_feedback 的 downgrade/upgrade 建议作为 method_selector 的输入（打通数据流）
- 谨慎：P2 只做**打通数据流**（method_selector 能读到信号），自动降权留 P4

### 改动 5：risk_override（保守风险覆盖）+ 投影层显式化（已完成 ✅）

**risk_override**：已实现 `research/risk_override.py`（确定性只降不升，主假设有反证或未解问题时高置信降 medium），已接入 review 的 `_enhance_trace_v4`。

**投影层显式化**：已实现 `MarketTraceResult` 加 scenarios / invalidation_conditions / observation_items 三字段，judgment_writer 产出。app-api `briefingEnvelope.ts` 加字段待 app-api owner（总纲 7.13）。

### 改动 6：review 跨期溯源 + 预见性观点（老师 2026-11-28 新提）

**目标**：把现有 prediction（预判）agent 改造成「预见 agent」——做老师说的"长远眼光/预见未来"，用**多轮 ReAct + 自由选工具**让大模型自由发挥，与 review（溯源）配合（north-star §3.7）。

**现状定位问题（已探查 prediction 代码）**：
- `prompts/workers/prediction.py` 里明确写"**禁止调用工具**、禁止补充外部事实"——现在的 prediction 是**单次 LLM 推理**，被框死在"推演某个已确认主因的影响持续多久"。
- 而老师要的"长远眼光"恰恰是**多轮 ReAct + 按需搜索**（历史溯源、政策、产业数据），让分析师自由探索——这正是北极星 1.1 的核心诉求。

**改造方向**：

1. **从单次推理 → 多轮 ReAct**：给 prediction 挂上工具（按需搜索历史 review、政策、新闻、产业数据），用 LangChain `create_react_agent`（参考 V4 analyst kernel）。
2. **从"持续性推演" → "长远眼光分析"**：综合各方面因素，判断"趋势 vs 暂时 + 回归/观望 + 三情景"，复用 PredictionResult 已有的 horizon（短/中/长）、phase（building/peaking/decaying/returning）、evolution_narrative、risks+invalidation、metric_projection 结构。
3. **与 review 配合**：review 产出"今天为什么这样"（溯源）→ 预见 agent 基于溯源结果 + 自由搜索 → 产出"未来会怎样"（预见）。两个 agent 通过共享的溯源结果/快照串联。
4. **不填固定字段**：预见 agent 的判断由 LLM 自由发挥，不硬套 `trend_vs_transient` 这类确定性字段（那是填表，不是资深分析师的自由探索）。

**目标形态（已对照网页大模型产出，见 `2026-11-28-regime-perspective-reference.md`）**：

网页大模型的"长远眼光分析"5 部分，映射到预见 agent 的产出（复用 PredictionResult 结构）：

1. **趋势 vs 暂时定性** → 复用 `prediction_status`（confirmed/hypothesis）+ horizons[].phase（building/peaking/decaying/returning）表达，不新增确定性字段
2. **跨期对比** → 预见 agent 多轮 ReAct 时自由搜索历史 review，自己找"结构性不同"
3. **双边对冲 + 裁决** → 复用 risks[]（factor + invalidation）+ evolution_narrative 表达，裁决由 LLM 在叙事里完成
4. **带阈值观察项** → 复用 `metric_projection`（可量化预期）+ risks[].indicator/threshold
5. **三情景含触发条件+结果** → 复用 `conditions[]`（条件→情景，已含 anchor 验证锚点）

**注意**：这是"深度分析能力"，不只 review，未来 morning/event 也可用。P2 先落 review + 大盘预见。

---

## 4. 不动的部分

- review（P0 已增强）、其他轻量 profile（hot_burst/alert/broadcast/rhythm_master）
- brain_v4 文件夹（冻结）
- 双层输出 schema
- scheduler 时间窗
- app-api（P2 可考虑 briefingEnvelope 投影层适配，但非必须，建议放 P2 末尾或 P3）

---

## 5. 验证方式

1. morning debate_gate：feature flag true/false 双链对比，反证是否出现
2. event 增强：延迟是否可接受（重大事件 + 普通事件分档）
3. iterate 错误分类：冻结案例回放，错误标签是否命中
4. attribution_feedback：method_selector 能读到 downgrade 信号

成功标准：每个增强都有 feature flag，false 走旧链路零回归；true 的新链路产出可审计的反证/分类，且延迟可控。

---

## 6. 文件清单

| 文件 | 改动类型 | 说明 |
|------|---------|------|
| `src/aistock_agent/agents/workers/morning.py` | 修改 | 加 debate_gate + 方法卡注入 + flag |
| `src/aistock_agent/agents/workers/event.py` | 修改 | 加 debate_gate + judgment_writer + flag |
| `src/aistock_agent/research/debate_gate.py` | 复用/扩展 | 适配 morning/event（非 candidate 结构） |
| `src/aistock_agent/research/judgment_writer.py` | 复用/扩展 | 适配 event |
| `src/aistock_agent/iterate/evaluator.py` | 修改 | 扩展错误分类 |
| `src/aistock_agent/research/verification/`（或并入 iterate） | 新增 | 统一错误标签模块 |
| `src/aistock_agent/research/methods/method_selector.py` | 修改 | 读 attribution_feedback 信号 |
| `src/aistock_agent/config.py` | 修改 | 加 MORNING_V4_ENHANCEMENT / EVENT_V4_ENHANCEMENT |
| 对应 tests | 新增 | 各改动单元测试 |

**不动的文件**：brain_v4、其他轻量 worker、app-api（暂）

---

## 7. 风险与回滚

### 风险
1. event 加两步后延迟不可接受 → 重大事件才增强，普通事件走旧链路
2. morning 输出是长文，debate_gate 适配困难 → 若 P2 卡住，morning 的 debate_gate 延后，只上方法卡
3. 错误分类十类对齐口径没定 → 先讨论对齐，不照搬 brain_v4 7 标签
4. attribution_feedback 自动降权过激 → P2 只打通数据流，不自动降权

### 回滚
- 各 worker 用 feature flag，false 即回滚
- 错误分类是加性字段，删除即回滚
- method_selector 读信号是只读，无副作用
