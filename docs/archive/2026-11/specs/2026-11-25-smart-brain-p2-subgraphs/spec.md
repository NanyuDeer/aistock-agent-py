# 智慧大脑 P2：研究层 R3/R4/R6 与跨子图依赖

> 状态：待组长批准（未开始实现）
> 日期：2026-11-25
> 上游文档：`docs/智慧大脑-系统结构设计图.html`（R3/R4/R6 子图定义）、`docs/智慧大脑-架构与研判契约.md` §7.1/§9
> 前序：P1（`trend_research` / `wind_research` / `insight_research`）已验收

## 1. 目标

把研究层剩余三个子图按 P1 同一契约接入主图，并打通设计图要求的只读跨子图依赖：

```text
START → market_perception
  → trend_research      （R1，P1 已有）
  → event_research      （R3，新增）
  → wind_research       （R2，P1 已有；新增读取 R3 事件 claim）
  → fundamental_research（R4，新增）
  → insight_research    （R5，P1 已有；新增读取 R1/R2/R3/R4 claims）
  → rhythm_research     （R6，新增；读取 R1/R5 claims 作为研判前提）
  → judgment_writer → briefing_writer → END
```

**顺序说明**：设计图横向编号是 R1→R6，但 `wind_research` 需要读 R3 的事件热度 claim，主图是串行执行，所以 R3 必须排在 R2 之前。这是依赖顺序，不是编号顺序。

## 2. 范围

### In

- 新增 `nodes/event.py`：事件热度 + 传导板块 + 存活度，产 event claim 与 sector 传导 claim。
- 新增 `nodes/fundamental.py`：业绩报告 + 盈利预测 + 机构调研，产 fundamental claim（仅个股主体）。
- 新增 `nodes/rhythm.py`：恐贪指数 + 上游 claims，产仓位建议 market claim。
- 修改 `nodes/wind.py`：只读 R3 产出的 sector claim，命中同一板块时并入证据链。
- 修改 `nodes/research.py`（insight）：读 R1/R2/R3/R4 的 claims 与 R2 板块涨跌幅，喂给既有 `classify_primary_cause`。
- 修改 `builder.py` 注册顺序。
- 新增 `tools/registry_brain.py`：声明式工具带清单（15+ 工具，按子图分组）+ 单测；**不改变 P1 运行时取数方式**。
- 单元测试 + 集成测试 + 文档/changelog。

### Out

- 不接 LLM、不写新提示词、不改既有业务算法（`classify_primary_cause`、`rhythm_engine` 的常量与映射原样复用）。
- 不改 app-api `/internal/*` 契约、不加 DB 列、不改前端。
- 不做七出口分发、不做 scheduler 定时触发、不做同 run 工具 memo（P3/后续）。
- 不做事件三库历史迁移。
- 不自动 commit。

## 3. 硬约束（继承 P1）

1. 取数只发生在 `*_perception`；`*_research` 只读 state 的 evidence/claims。
2. 子图只写白名单通道：`evidence/claims/conflicts/method_prior/render_targets/trace/cost`。
3. `JudgmentClaim.invalidated_by` 必须非空。
4. `JudgmentKind` 只能用 market/sector/stock/event/fundamental/sentiment（无 trend）。
5. 任一数据源空/异常只降级留痕，不抛异常、不阻塞 judgment 链。
6. 跨子图只读按 `produced_by` / evidence_id 前缀过滤，禁止按下标取。
7. 中文注释，解释「为什么」；禁止 `any`，用 `unknown`/`object`。

## 4. 子图设计

### 4.1 R3 `event_research`（`nodes/event.py`）

**数据源（`event_perception`）**

| 方法 | 端点 | 用途 |
|---|---|---|
| `_load_event_entities(date_from, date_to)` | `GET /internal/event-entities?dateFrom=&dateTo=` | 统一事件主记录（event_id/title/event_status/impact_sectors/publish_time） |
| `_load_calendar_events(date_from, date_to)` | `GET /internal/calendar/events`（复用 `node_api.get_calendar_events`） | 前瞻事件日历（含 high 重要度） |
| `_load_event_vitality(event_id)` | `GET /internal/event-vitality/{eventId}` | 存活度（只取前 2 条，控制请求数） |

- 时间窗：`as_of ± 3` 个自然日。
- 事件实体按 `publish_time` 倒序取前 5 条；日历只看 `importance=="high"`，最多 3 条。
- 证据 id：
  - `ev_event_{YYYYMMDD}_{rank}`（kind=event）
  - `ev_event_vitality_{YYYYMMDD}_{rank}`（kind=event）
  - `ev_calendar_{YYYYMMDD}_{rank}`（kind=event）
- `method_prior["event_perception"] = {"event_count", "high_importance_count", "impact_sectors"}`。

**研究（`event_research`）**

- 读 `ev_event_` / `ev_calendar_` / `ev_event_vitality_` 前缀证据；全无 → degraded `no_event_evidence`。
- 输出：
  - `clm_event_{YYYYMMDD}`（kind=event）：事件热度条数、高重要度条数、主线事件标题、影响板块、存活度状态。
  - 若 `impact_sectors` 非空，追加 `clm_event_transmission_{YYYYMMDD}`（kind=sector）："{板块} 为事件 {title} 的传导板块（按事件实体映射）"。
- 置信度：event claim 基线 0.55；存在 `status=="alive"` 的存活度证据 +0.03（上限 0.60）。传导 claim 0.50。
- 失效条件：
  - event claim：`["次日无新增高重要度事件且事件存活度转为 expired"]`
  - 传导 claim：`["{板块} 次日相对上证指数超额收益转负"]`

### 4.2 R4 `fundamental_research`（`nodes/fundamental.py`）

**数据源（`fundamental_perception`）**

| 方法 | 端点 | 用途 |
|---|---|---|
| `_load_performance_reports(code)` | `GET /internal/performance-report/{code}` | 正式报告/业绩快报最近 6 期 |
| `_load_profit_forecast(code)` | `GET /internal/forecast/{code}` | 同花顺盈利预测（中文键：`摘要`、`业绩预测详表_详细指标预测`） |
| `_load_hot_burst(hours=72)` | `GET /internal/institution-research?hours=72&min_resonance_count=0&limit=100` | 机构调研共振（按 `symbol` 过滤当前标的） |

- 主体类型：`classify_target(subject)` 仅 `"stock"` 时取数；指数/板块 → degraded `unsupported_subject`（无对应逐标的端点，禁止拿指数代码冒充个股）。
- 证据 id：
  - `ev_fund_report_{code}_{YYYYMMDD}`（kind=fundamental）
  - `ev_fund_forecast_{code}_{YYYYMMDD}`（kind=fundamental）
  - `ev_fund_institution_{code}_{YYYYMMDD}`（kind=fundamental）
- 元→亿元统一 `/1e8`；预测摘要截断 80 字。
- `method_prior["fundamental_perception"] = {"has_report", "has_forecast", "has_institution"}`。

**研究（`fundamental_research`）**

- 读 `ev_fund_` 前缀证据；全无 → degraded `no_fundamental_evidence`。
- 输出 `clm_fundamental_{code}_{YYYYMMDD}`（kind=fundamental）：归母净利润/营收（最近一期）、机构盈利预测摘要、机构调研共振等级与关键词。
- 置信度：0.55；三类证据齐全 0.58。
- 失效条件：`["下一期定期报告归母净利润同比转负"]`；有机构证据时追加 `["机构调研共振等级跌出 2 源"]`。

### 4.3 R6 `rhythm_research`（`nodes/rhythm.py`）

**数据源（`rhythm_perception`）**

| 方法 | 端点 | 用途 |
|---|---|---|
| `_load_fear_greed()` | `GET /internal/fear-greed`（复用 `node_api.get_fear_greed`） | index/label/indicators/history |

- `index` 非数值 → degraded `fear_greed_unavailable`。
- 证据 `ev_rhythm_fg_{YYYYMMDD}`（kind=market，subject="恐贪指数"）。
- `method_prior["rhythm_perception"] = {"fear_greed": index, "label": label}`。

**研究（`rhythm_research`）**

- 前提（**本轮 claims 口径**）：优先 `produced_by=="insight_research"` 的 claim；没有则退 `produced_by=="trend_research"`；两者都无 → degraded `no_premise_claim`，不产仓位 claim。
- 档位复用 `services/rhythm_engine.py` 既有确定性常量：
  - `level_from_score(index)` → `level`
  - `POSITION_BANDS[level]["text"]` → 仓位建议文本
  - **不新增阈值、不改权重、不调用 LLM。**
- 输出 `clm_rhythm_{YYYYMMDD}`（kind=market）：恐贪读数、档位、仓位建议、前提 claim_id 与前提摘要。
- 置信度 0.55。
- 失效条件：`["恐贪指数次日反向穿越 80/20 分位", "前提研判被次日走势证伪"]`。
- `method_prior["rhythm_research"] = {"level", "position", "premise_claim_id"}`。

### 4.4 跨子图依赖

| 下游 | 读取 | 具体动作 |
|---|---|---|
| `wind_research` | `produced_by=="event_research"` 且 `kind=="sector"` 的 claim | 若其 `subject` 等于风口首位板块：把该 claim 的 evidence_ids 并入 wind claim，statement 追加「事件催化」，置信度 0.60→0.63（上限 0.65），trace 记 `event_claims_used` |
| `insight_research` | R2 板块证据 + R1/R3/R4 claims | `sector_pct` 取 `ev_wind_` sector 证据的 value，传入既有 `classify_primary_cause`；event/fundamental claim 的 evidence_ids 并入归因 claim；statement 追加板块/事件/基本面上下文；置信度基线 0.62，有事件或基本面加成 +0.02（上限 0.66） |
| `rhythm_research` | `insight_research` / `trend_research` claim | 见 4.3，前提只读，不重新取数 |

**降级语义**：上游无 claim 时，下游按自身规则降级留痕，**禁止**自己重新取数伪造上游结论。

### 4.5 工具带注册表（`tools/registry_brain.py`）

- 纯声明，不接管运行时：
  - `TOOL_BAND: dict[str, tuple[str, ...]]`，键为六个子图名，值为该子图允许使用的既有工具名（引用 `tools/registry.py` 已注册的工具，不新建工具）。
  - `tools_for(name)`、`all_tool_names()`。
- 单测断言：唯一工具数 ≥ 15；六个子图分组齐全且非空；键集合等于 `registered_subgraphs()`。
- 说明：本轮只解决「清单唯一」，重复调用统计与同 run memo 留到后续。

## 5. 降级矩阵

| 场景 | 行为 |
|---|---|
| 事件实体与日历都空 | `event_perception` degraded，不产 claim，trace 记 `event_sources_empty` |
| 存活度单条失败 | 跳过该条，不阻塞事件 claim |
| 非个股主体 | `fundamental_perception` degraded `unsupported_subject` |
| 业绩/预测/调研全空 | `fundamental_perception` degraded `fundamental_sources_empty` |
| 恐贪镜像空字段 | `rhythm_perception` degraded `fear_greed_unavailable` |
| 无上游前提 claim | `rhythm_research` degraded `no_premise_claim` |
| 任何取数抛异常 | 复用 `node_api` 的 None 语义，按空数据降级，不向上抛 |

## 6. 文件清单

**新增**

- `aistock-agent-py/src/aistock_agent/graph/brain/nodes/event.py`
- `aistock-agent-py/src/aistock_agent/graph/brain/nodes/fundamental.py`
- `aistock-agent-py/src/aistock_agent/graph/brain/nodes/rhythm.py`
- `aistock-agent-py/src/aistock_agent/tools/registry_brain.py`
- `aistock-agent-py/tests/unit/test_brain_event.py`
- `aistock-agent-py/tests/unit/test_brain_fundamental.py`
- `aistock-agent-py/tests/unit/test_brain_rhythm.py`
- `aistock-agent-py/tests/unit/test_brain_cross_subgraph.py`
- `aistock-agent-py/tests/unit/test_registry_brain.py`

**修改**

- `aistock-agent-py/src/aistock_agent/graph/brain/builder.py`（导入 + 注册顺序，6 个子图）
- `aistock-agent-py/src/aistock_agent/graph/brain/nodes/wind.py`（读 event sector claim）
- `aistock-agent-py/src/aistock_agent/graph/brain/nodes/research.py`（读 R1-R4 claims / 板块涨跌幅）
- `aistock-agent-py/tests/integration/test_brain_graph.py`（顺序断言 6 项；fixture 补 event/fundamental/rhythm 取数断网；新增 P2 fixture 全链路用例）
- `aistock-agent-py/AGENTS.md`（brain 段补 P2 口径）
- `aistock-agent-py/CHANGELOG.md`
- `aistock-agent-py/changelog-pending.md`
- `%USERPROFILE%\.trae-cn\memory\projects\-d-aistock--p2-1ca0538bf29a43a6aa03\project_memory.md`（P2 决策）

## 7. TDD 任务顺序（红→绿）

1. **event**：`test_brain_event.py` 四条用例先红 → 实现 `nodes/event.py` 转绿。
2. **fundamental**：`test_brain_fundamental.py` 四条先红 → 实现 `nodes/fundamental.py`。
3. **rhythm**：`test_brain_rhythm.py` 四条先红 → 实现 `nodes/rhythm.py`。
4. **跨子图**：`test_brain_cross_subgraph.py` 三条（wind 事件催化、insight 板块/事件/基本面上下文、上游缺失不伪造）先红 → 改 `wind.py` / `research.py`。
5. **注册表**：`test_registry_brain.py` 先红 → `tools/registry_brain.py`。
6. **主图**：改 `builder.py` 注册顺序；更新集成测试顺序断言与断网 fixture；加 P2 全链路用例。
7. 文档与 changelog。

## 8. 验证命令（完成前必须全部有输出）

```powershell
# 定向
.\.venv\Scripts\python.exe -m pytest tests/unit/test_brain_event.py tests/unit/test_brain_fundamental.py tests/unit/test_brain_rhythm.py tests/unit/test_brain_cross_subgraph.py tests/unit/test_registry_brain.py tests/integration/test_brain_graph.py -q

# 全量（约 7 分钟）
.\.venv\Scripts\python.exe -m pytest tests/ -q

# 静态
.\.venv\Scripts\python.exe -m ruff check src tests
.\.venv\Scripts\python.exe -m mypy src

# 评测基线
.\.venv\Scripts\python.exe scripts\eval_brain.py
```

通过标准：全量 0 failed（P2 前基线 5184 passed / 5 skipped，新增用例后总数上升）；ruff 0；mypy 0；eval accuracy=1.0 且退出码 0。

## 9. 验收标准

- 主图注册顺序为 `trend → event → wind → fundamental → insight → rhythm`，顺序断言通过。
- 六个子图在数据齐备时各产至少一条 claim；数据缺失时只 degraded，不抛异常。
- 跨子图读取全部按 `produced_by` / evidence_id 前缀，`event` 热度能进入 wind claim，R1-R4 上下文能进入 insight claim，rhythm 前提来自本轮 claim。
- 所有 claim 的 `invalidated_by` 非空；`claim_id` 带子图前缀 + 日期 + 标的。
- `TOOL_BAND` 唯一工具数 ≥ 15 且覆盖六个子图。
- 全量 pytest / ruff / mypy / eval 全绿；未 commit。

## 10. 后续扩展注意事项（写给下一轮）

1. **顺序即依赖**：`register_subgraph` 顺序 = 执行顺序；新子图读谁，就排在谁后面。出现环依赖时不要硬塞，拆成两轮或显式改主图边。
2. **只读通道**：跨子图只读 `evidence/claims`，按 `produced_by` / 前缀过滤；禁止直连别的子图函数或数据库。
3. **新通道**：要加状态通道必须同时改 `state.py` 与 `builder._SUBGRAPH_OUTPUT_KEYS`；否则会被白名单静默丢弃。
4. **幂等 id**：`claim_id`/`evidence_id` 必须「子图前缀 + 日期 + 标的」；reducer 保留先到条目，重复 id 不同内容会被静默忽略。
5. **降级不补数**：上游缺失时下游只 degraded，禁止自己再取一份，否则破坏「一次取数、全图共用」。
6. **测试三件套**：注册顺序断言 + 全链路断网 fixture + 跨子图读取单测。
