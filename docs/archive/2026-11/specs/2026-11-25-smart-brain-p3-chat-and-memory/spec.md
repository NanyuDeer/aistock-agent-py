# 智慧大脑 P3 前置设计：运行归档 + 对话接账本 + 记忆/治理层（M1-M6）映射

> 状态：设计稿，待组长确认
> 日期：2026-11-25
> 上游：`docs/智慧大脑-系统结构设计图.html`（G11 对话子图 / U5·E4 只读账本 / M1-M6）、`docs/智慧大脑-架构与研判契约.md` §9
> 前序：P1/P2 已落地（主图六研究子图 + 工具网关），P3 契约原定义为「出口切换」

## 1. 结论先行

1. **对话没有漏设计**：设计图 G11 定义了 `qa_router → skill → synth`，实现里 `graph/chat_builder.py` 已存在且带 checkpointer。缺的是两条边——**对话读 judgment/evidence 账本**、**对话产生新结论回写账本**。
2. **不需要换 LangChain**：模型调用与 ReAct 已在用 LangChain（`general_fallback` 内部是 `create_react_agent`），编排在用 LangGraph。对话的复杂度在「工具边界 + 账本引用 + 降级」，不在框架。
3. **两张图不合并**：brain 是批量定稿图，chat 是请求驱动图；合并会让超时、重试、checkpointer 语义互相污染。共享节点、工具带、账本，不共享主图骨架。
4. **数据必须跨时间可读**：当前只有 `Judgment` 落账（结论 + 被引用证据 + conflicts），**全量 evidence、claims、method_prior、trace 在 run 结束后即丢失**。分析师无法回看"当时看到了什么、为什么排除了别的证据"。因此持久化必须排在对话之前。

## 2. 对话与主图的目标关系

```text
                    ┌────────────── 共享 ──────────────┐
页面/定时 ─→ O1 ─→ brain 主图（感知→研究→研判→表达） ─→ M3 研判账本
                                                            ↑ 读 / 写
用户提问 ─→ chat 图：qa_router ─┬─→ ledger 分支（读 M3，按需下钻 run archive）
                               ├─→ skill_executor（复用工具带 GX）
                               ├─→ escalate / general_fallback（ReAct，限步数）
                               └─→ synth_answer（强制引用 judgment_id / evidence_id）
```

关键约束：

- chat 不直连底层数据接口，只调用工具带里的任务级工具；
- 回答「已有结论」必须走账本，不允许重新推理出第二套口径；
- chat 产生的新结论必须回写 M3（或 pending 候选），不能只存在于会话里。

## 3. 运行归档：M1/M2 持久化（新增，P3.1）

### 3.1 现状缺口

| 数据 | 现在是否持久化 | 说明 |
|---|---|---|
| judgment（结论/方向/置信度/失效条件） | ✅ | `prediction_records`，`source_type="judgment"` |
| 被 judgment 引用的 evidence | ✅ | 在 `judgment.evidence` 内（`min_length=1`） |
| 未被引用的 evidence | ❌ | run 结束销毁，无法回答"为什么排除了它" |
| claims（六个研究子图的全部论点） | ❌ | 仅存在于 `BrainState` |
| method_prior / trace / tool_stats | ❌ | run 结束销毁，无法复盘降级与取数成本 |
| conflicts / counter_evidence | ⚠️ 部分 | conflicts 在 judgment 内；反证仅保留入选条目 |

### 3.2 归档内容（一次 run 一条）

```json
{
  "run_id": "run_2026-11-25_000001_ab12cd34",
  "as_of": "2026-11-25",
  "subject": "上证指数",
  "subject_code": "000001",
  "mode": "full",
  "judgment_id": "jdg_20261125_000001",
  "schema_version": "brain_run.v1",
  "payload": {
    "evidence": [],
    "claims": [],
    "conflicts": [],
    "method_prior": {},
    "trace": [],
    "tool_stats": {}
  }
}
```

不持久化：`memo`（进程内优化，run 结束即丢）、原始 HTTP 响应。

### 3.3 存储选型

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| A. 复用 `analysis_reports`（`report_type="brain_run"`） | 零迁移 | 唯一键是 `(report_type, report_date)`，同日同标的多 run 互相覆盖；会污染公共报告列表 | ❌ |
| B. 新增 `brain_run_archives` 表 | 按 run/主体/日期检索自然；不干扰报告与账本 | 需要 1 次 migration | ✅ 推荐 |
| C. 对象存储 + DB 索引 | 适合超大 payload | 多一套读写与生命周期管理 | 暂缓 |

表结构（app-api）：

```sql
CREATE TABLE brain_run_archives (
  run_id         TEXT PRIMARY KEY,
  as_of          DATE NOT NULL,
  subject        TEXT NOT NULL,
  subject_code   TEXT NOT NULL,
  mode           TEXT NOT NULL,
  judgment_id    TEXT,
  schema_version TEXT NOT NULL,
  payload        JSONB NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_brain_run_subject_date ON brain_run_archives (subject_code, as_of DESC);
CREATE INDEX idx_brain_run_judgment ON brain_run_archives (judgment_id);
```

接口（只加性新增，不改既有 `/internal/*`）：

- `POST /internal/brain-runs`：按 `run_id` 幂等 upsert；
- `GET /internal/brain-runs/{run_id}`：单次 run 全量；
- `GET /internal/brain-runs?subject_code=&from=&to=&limit=`：时间序列（分析师跨时间对比）；
- `GET /internal/brain-runs?judgment_id=`：从结论下钻到全量证据。

### 3.4 写入时机与失败语义

- 顺序：`judgment_writer → briefing_writer → 研判落账 → run 归档`（归档晚于落账，保证 `judgment_id` 可引用）；
- 归档失败**不改 `partial`**（结论已落账且可渲染），但必须追加 `errors=["archive_failed: ..."]` 并告警，重试 1 次；
- 重跑生成新 `run_id`（已有 8 位随机后缀），不覆盖历史 run；
- 体积：单 run payload 预计 100KB~1MB（JSONB TOAST 自动压缩）；超过 30 天的归档转冷存不在本期。

### 3.5 读取口径

- chat `ledger` 分支：先读 M3（`judgment_from_record`），需要"当时还看到了什么"时按 `judgment_id` 下钻 run archive；
- 复盘/归因：按 `subject_code + 日期区间` 读 run 序列，比较同一标的不同时间的判断与证据变化；
- M6 治理：按 `run_id` 聚合 `tool_stats` 与 `trace` 降级原因，做按版本归因。

## 4. 对话侧三处改动（P3.2）

### 4.1 `qa_router` 增加 `ledger` 分支

命中条件（规则优先，模型兜底）：问句含「为什么 / 依据 / 上次 / 之前 / 结论 / 验证」，且主体能解析到已有 judgment。命中则读 M3 + 按需下钻 archive；未命中再落 `skill_executor`。

### 4.2 `synth_answer` 强制引用

- 输出结构增加 `citations[]`（`judgment_id` / `evidence_id`）；
- 无引用时显式输出「无账本依据」，禁止把工具原始数据包装成结论；
- 流式接口只透传文本，`citations` 走结构化 trailer，不改既有 SSE 事件名。

### 4.3 新结论回写

- 可验证判断 → `judgment_ledger.write_judgment`；
- 不确定结论 → `status=pending` 候选，等校准/人工确认，不直接进出口。

## 5. 工具边界（6-8 个任务级工具）

| 工具 | 作用 | 底层 |
|---|---|---|
| `query_judgment` | 按主体/日期读研判账本 | `/internal/predictions?source_type=judgment` |
| `query_evidence` | 按 judgment_id 取证据链与 run 归档 | M3 投影 + `/internal/brain-runs` |
| `get_quote` | 实时/收盘行情 | `/internal/quote/*` |
| `get_kline` | 指数/个股 K 线 | `/internal/index|quote/*/kline` |
| `get_fundamental` | 业绩报告 / 盈利预测 | `/internal/performance-report|forecast/*` |
| `get_event_context` | 事件 + 日历 + 存活度 | `/internal/event-*`、`/internal/calendar/events` |
| `get_sector_context` | 风口板块 / 产业链 | `/internal/wind-leaders`、M5 KG |
| `write_judgment` | 回写新结论（最高权限，需确认） | `judgment_ledger` |

`qa_router` 规则路由为主；只有开放问句才进 `general_fallback`（ReAct），限制最大步数（建议 4）与超时。

## 6. M1-M6 与当前图的关系

| 记忆层 | 设计职责 | 当前实现 | 覆盖期 |
|---|---|---|---|
| M1 证据账本 | 全图共享 evidence/claims/conflicts 增量账本 | `BrainState` 通道 + reducer；仅 run 内 | P1/P2 部分；P3.1 补持久化 |
| M2 论点与冲突图 | claim→evidence 引用、反证失效、跨模块联动 | claim 带 `evidence_ids`/`invalidated_by`；`conflicts` 通道；无持久化图 | P1/P2 部分；P3.1 补归档 |
| M3 研判账本 | 全站唯一结论源，版本/验证/重放 | `judgment_ledger` 零迁移复用 `prediction_records` | P1 已落地 |
| M4 方法与失败模式库 | 阈值/提示词/工具版本化，校准回灌 | `method_prior`（run 内）+ `TOOL_BAND` 声明；无版本库 | P3.4 |
| M5 知识图谱 & 向量库 | 实体/产业链 + 研报语义检索 | app-api `IndustryKGService`、`industry_embeddings`；agent-py `industry_vector_search`；brain 未接 | 基础设施有；P3.3 接入 |
| M6 治理指标 | 按模块/版本统计准确率、时延、成本 | `scripts/eval_brain.py`（24 题）+ 预测统计；无按版本归因 | P3.4（依赖 P3.1 归档） |

结论：P1/P2 只做了 M1/M2/M3 的运行期形态；持久化（P3.1）是 M6 与对话下钻的前置。

## 7. M5：知识图谱 vs RAG

| 维度 | 知识图谱（KG） | RAG（向量检索） |
|---|---|---|
| 数据形态 | 结构化实体/关系：行业→产业链→成分股 | 非结构化文本：研报、公告、新闻 |
| 回答什么 | 「谁属于谁」「传导路径怎么走」 | 「有没有提到」「原文怎么说」 |
| 典型接入点 | 感知/研究前段：实体链接、事件→板块→个股 | 研究后段/追问：补证据、写理由、找原文 |
| 输出确定性 | 确定、可复现、可审计 | 概率召回，必须带引用 |
| 现有实现 | `IndustryKGService`、`/internal/industry/graph`、`/internal/industry/{name}/chain` | `industry_embeddings` + pgvector、`tools/industry_vector_search.py` |
| 禁止用法 | 不要拿 KG 硬答开放问句 | 不要用 RAG 代替 KG 做归属/成分判断 |

接入建议：

1. 先出统一工具 `get_sector_context`（KG 优先，miss 再走板块名解析），R3/R4 只调它；
2. RAG 只用于解释/佐证，产出必须带 `source_id + 原文片段`，入 evidence 标 `source_type="doc_rag"`；
3. KG 与 RAG 的返回都进 M1 evidence，不直接写 claim。

## 8. 排期

| 阶段 | 内容 | 前置 | 交付判据 |
|---|---|---|---|
| **P3.1 运行归档** | `brain_run_archives` 表 + 三个只读接口；orchestrator 落账后归档 | 无 | 按主体+日期能读回历史 run 的全量 evidence/claims/trace |
| **P3.2 对话接账本** | `qa_router` ledger 分支 + `synth_answer` 强制引用 + 新结论回写 | P3.1 | 问「上次为什么看多」能引用 judgment_id 并下钻证据 |
| **P3.3 M5 接入** | `get_sector_context`（KG 优先）+ RAG 证据化 | P3.1 | R3 传导板块可追溯到 KG 路径；RAG 证据带原文引用 |
| **P3.4 M4/M6** | 方法版本库 + 治理看板（按版本归因） | P3.1 | 准确率可按子图版本归因；失败样本可回灌 |

排序理由：持久化是对话下钻与治理归因的前置；没有跨时间可读的证据/论点，`ledger` 分支只能读到结论，M6 也无法按版本归因。

## 9. 非目标

- 不把 chat 图并入 brain 主图；
- 不引入 LangChain `AgentExecutor` 作为对话主干；
- P3.1/P3.2 不改前端、不改既有 `/internal/*` 契约（只加性新增）；
- 不做归档冷热分层与对象存储（>30 天转冷存留后续）；
- 不自动 commit。

## 10. 验证

- P3.1：归档幂等（同 run_id 重复写不产生第二行）、按主体+日期区间读回、归档失败不改 partial 但 errors 有记录；
- P3.2：`qa_router` 路由单测（ledger 命中/未命中）、`synth_answer` 引用强制、回写幂等；
- P3.3：KG 命中传导路径断言 + RAG 无结果降级断言；
- 全链路：`scripts/eval_brain.py` 保持 accuracy=1.0；对话侧新增评测集后再纳入 CI。

## 11. P4：向「分析大师」演进

### 11.1 核心判断

大师 ≠ 更大的模型。可复现的「大师能力」是四样东西：

1. **可复用的分析框架**（症状 → 候选原因 → 验证路径）；
2. **跨粒度联动**（market / sector / stock 不是三条独立逻辑）；
3. **案例经验**（相似历史情境下，什么判断成立、什么不成立）；
4. **从错误里更新框架**（校准回灌，而不是重训模型）。

四者都落在「记忆 + 校准」上，不落在微调上——微调不可审计、不可回滚、无法解释"为什么这次改了看法"。

### 11.2 联动推理（P4.1，可先做）

用收益分解把「市场/板块/个股」拆开，而不是让模型凭感觉解释：

```text
r_stock ≈ α + β_m · r_market + β_s · r_sector + ε
```

- β 用 60 日滚动回归估计（三套 K 线已有）；
- 当日残差 ε 显著 → 个股 α，进入候选原因验证；
- ε 不显著 → 只是跟随大盘，**禁止编故事**。

症状 → 候选原因 → 验证数据：

| 症状 | 候选原因 | 验证数据 |
|---|---|---|
| 市场跌、个股不跌 | 独立催化 / 低 β 防御 / 资金抱团 | 事件库、β 值、主力资金流 |
| 无外部冲击但市场差 | 流动性收缩 / 情绪转弱 / 权重拖累 / 跌破关键位 | 成交额、恐贪指数、板块涨跌家数、技术位 |
| 板块强、个股弱 | 个股基本面掉队 / 板块内排名靠后 | 财报、个股在板块内涨幅排名 |

规则先给 3-5 个候选，再逐条验伪；LLM 只负责把已验证的候选写成连贯解释，不负责"想原因"。

### 11.3 案例记忆（P4.2）

- 状态向量：趋势、波动、情绪、板块集中度、事件密度、涨跌家数；
- 检索 top-K 相似历史交易日，带当日 judgment + T+3 验证结果，注入 `case_prior`（"相似情境下这类判断的历史命中率"）；
- **案例归纳（找共同点）**：对 top-K 相似案例做「对照差分」——把结果成立与不成立的案例分组，取两组间差异最显著的特征组合（如"缩量 + 高情绪 + 无事件 → 3 日内回撤概率高"），产出带支持样本数的候选模式。共同点必须由特征差分 + 支持度得出，不允许 LLM 自由总结；候选模式先进 M4 候选池，经校准确认后才生效；
- **待定 P4.2b（本轮只登记，不排期）**：案例归纳作为归档落地后的读侧分析器，不进入主图。输入 = P3.1 `brain_run_archives` 的状态特征 + M3 验证结果（标签）；输出 =「成立组 vs 不成立组」的差异特征 + 支持样本数，写 M4 候选池。不改 graph、不改出口；等归档积累到冷启动门槛后再启动；
- **冷启动**：依赖 P3.1 归档积累 ≥30 个交易日；不足时显式降级为"无历史经验"，绝不编造。

### 11.4 方法版本库（P4.3）

`method_version` 表：适用场景、规则/阈值、提示词版本、来源错误样本、生效区间、回滚指针。

- 研究节点只读「当前生效版本」；
- 校准节点只写新版本；
- 一线节点禁止改先验（对应 M4「研究子图只读」）。

### 11.5 校准闭环（P4.4）

| 节点 | 作用 |
|---|---|
| C1 冲突裁决 | 消费 `conflicts` 通道，判定该冲突是否改变结论 |
| C2 错误样本 | 到期验证失败 → 分类为 数据错 / 框架错 / 阈值错 / 时机错 |
| C3 方法演化 | 基于错误样本 + 案例归纳的候选模式生成方法变更 → 人工确认 → 新版本 |

验收指标：同类型错误重复率下降、命中率提升、置信度校准误差（Brier）下降。

### 11.6 连贯研判（P4.5）

每条 judgment 增加：

- `prev_judgment_id`：同标的上一条研判；
- `relation`：延续 / 修正 / 反转；
- `reason`：为什么变或不变。

出口可以展示「上次错在哪、这次改了什么」，这就是"连贯"的可验证形态。

### 11.7 依赖与顺序

```text
P3.1 归档 ──→ P4.2 案例记忆（需 ≥30 交易日数据）
     │
     ├──→ P4.1 联动推理（纯规则，可先做）
     ├──→ P4.3 方法版本库（骨架）
     ├──→ P4.4 C2 错误样本 ──→ C3 方法演化（需人工确认）
     └──→ P4.5 连贯研判
```

### 11.8 不做什么

- 不微调模型来"记住经验"；
- 不让 LLM 在无证据时产出结论；
- 不用投票平均合并多空观点；
- 数据不足时不假装有经验（显式降级优于编造）。
