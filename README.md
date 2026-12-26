# AI Stock Agent Service

> LangGraph 多 Agent 智能体服务（Python），负责意图识别、Agent 编排和深度推理。
> Node.js 后端（aistock-app-api）作为数据层和 HTTP 接入层，Python 服务专注推理。

## 快速开始

```bash
# 创建虚拟环境
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate

# 安装依赖
pip install -e ".[dev]"

# 复制环境变量
cp .env.example .env
# 编辑 .env 填入实际配置

# 启动开发服务
uvicorn aistock_agent.main:app --reload --port 8080

# 运行测试
pytest tests/ -v

# 晨报定时测试（生成落盘到 docs/agent-outputs/morning/）
# Windows PowerShell
$env:PYTHONPATH = "src"; python scripts/run_morning_test.py

# 风口分析定时测试（生成落盘到 docs/agent-outputs/wind_leader/）
$env:PYTHONPATH = "src"; python scripts/run_wind_leader_test.py

# 播报生成测试（双人对话 + Node.js TTS 语音）
$env:PYTHONPATH = "src"; python scripts/run_broadcast_test.py

# 晨报缓存提取（从 Redis 提取到 docs/agent-outputs/morning/，不重新生成）
$env:PYTHONPATH = "src"; python scripts/extract_morning_cache.py
$env:PYTHONPATH = "src"; python scripts/extract_morning_cache.py --date 2026-07-09

# condition_met 误点亮回滚预案（运维入口；默认 dry-run，只列清单/SQL，不写库、不自动执行）
# 仅用于"判定口径 bug 导致 condition_met 误点亮"的清理：DB 级只删 verification[c{i}].condition_met，
# 不删 result；须由运维在服务器 psql 执行（先修根因，否则下一轮扫描会再次点亮）
$env:PYTHONPATH = "src"; python scripts/rollback_condition_met.py --date 2026-09-17
$env:PYTHONPATH = "src"; python scripts/rollback_condition_met.py --prediction-id 123 --condition-index 0 --sql-out rollback.sql

# 代码检查
ruff check src/
mypy src/
```

## 技术栈

- 框架: FastAPI + uvicorn
- Agent 编排: LangGraph + LangChain
- LLM: langchain-openai（支持 DeepSeek/OpenAI）
- 缓存: Redis（会话持久化 + 晨报缓存）
- 境外数据: yfinance（美股/亚太/大宗/汇率）
- 全网搜索: 多供应商 failover（Tavily 主源 → Doubao → AnySearch 兜底，链路顺序固定，`SEARCH_ENABLED_PROVIDERS` 只控制启停不控制顺序）
- 抖音视频转写: requests + ffmpeg-python（硅基流动 SenseVoice；FFmpeg/FFprobe 为宿主二进制依赖）
- 洞察报告章节构建: 纯模板 JSON blocks（`domain/insight/insight_report.py`，无 LLM/无字体依赖；六类 block 供前端按类型渲染，六阶段因果链为纵向时间轴）
- 配置: pydantic-settings

> **全网搜索削峰现状（2026-08-18，如实记录）**：需求侧 TTL 缓存尚未上线，当前容量仅由
> **provider 惰性注册**（未配置 key 的 provider 不注册，避免空转）与**请求级 budget fail-fast**
> （`SEARCH_BUDGET_SECONDS`，默认 10s 整链预算）承担。**不要误以为已削峰**——多供应商 failover
> 只缓解单源限流，高峰期容量仍取决于各源 key 配额与预算上限；TTL 缓存为后续可选增强。

## 架构

### 当前架构（2026-11-30，先读这一节）

本服务已从「单层 worker 集合」升级为**六层 + 投影层**：

```text
gateway/        HTTP / WS / SSE 接入，只做鉴权、参数校验、转发
graph/          交互编排：supervisor + 交互 agent，只做意图路由与对话
agents/         worker 实现（16 个），每个 worker 自带 manifest
research/       研究内核：on_demand_search / EvidenceLedger / kernel runner / 契约
memory/         状态、缓存、事实账本
observability/  日志、指标、追踪
projection/     投影层：只读 JudgmentArtifact / BriefingEnvelope，只渲染不新增结论
```

运行时四层：

1. **交互编排**：`supervisor + graph/builder`，用户消息 → 意图路由 → 交互 agent → END。
2. **触发编排**：`common/scheduler.py` + EventBus + `/trigger/*`，cron / review_done / 手动请求 → `worker.run`。
3. **worker 内部编排**：`research/kernel/runner.py`，研究 → 门禁 → 可选反证/回改/协作 → 单写者 → 风险 → 投影。
4. **离线闭环**：`iterate/` + `verification/` + `iterate/scheduler.py`，到期验证、产片、回放、门控、方法学习。

新链路入口：

- 研究 runner：`src/aistock_agent/research/kernel/runner.py`
- 影子归档：`src/aistock_agent/common/run_archive.py` → `docs/agent-outputs/runs/<date>/<profile>/<run_id>.json`
- review 双栏页：`scripts/render_review_shadow.py`
- worker manifest：`src/aistock_agent/agents/workers/<name>.manifest.yaml`

必读文档：

- `docs/architecture/worker-integration-entry.md`：开发 agent 的最小接入阅读路径与 Packet 清单。
- `docs/architecture/2026-11-30-team-integration-spec.md`：接入规范、红黄绿、flag、档位、契约/ID、D1–D4。
- `docs/architecture/integration-status.md`：各 worker 当前档位、接线状态与未跑通清单。
- `docs/architecture/2026-11-30-worker-ownership.md`：worker / 功能负责人表与统一作业包。
- `docs/architecture/audit/2026-11-30-architecture-audit.md`：架构审计与优先路线。

> 以下「服务边界 / Graph 拓扑 / 播报链路 / 复盘流水线」保留为**历史交互拓扑与业务链路说明**；其中 `services/*` 路径已迁移（如数据客户端 `tools/data/data_client.py`、事件抓取 `domain/event/event_scraper.py`、节奏 `domain/rhythm/rhythm_engine.py`、洞察报告 `domain/insight/insight_report.py`）。**架构事实以本节和代码为准。**

### 服务边界

```
┌─────────────────────────────────────────┐
│  Node.js Express API（数据层）           │
│  · A股数据Service（Tencent/Sina/THS）   │
│  · /api/agent/* → 反代到 Python 服务     │
│  · /internal/* → Python 专用数据接口     │
└──────────────┬──────────────────────────┘
               │ HTTP + SSE
┌──────────────▼──────────────────────────┐
│  Python FastAPI Agent 服务（推理层）     │
│  · LangGraph 图编排                      │
│  · 通过 /internal/* 回调 Node.js 拿数据  │
│  · yfinance：境外指数/大宗/汇率           │
│  · 全网搜索：Tavily + Doubao/AnySearch    │
│    多供应商 failover 兜底                 │
└─────────────────────────────────────────┘
```

**原则：Python 服务不拥有数据，只拥有推理。A 股实时数据留 Node.js。**

### Graph 拓扑

```mermaid
graph TB
    subgraph 用户流程["用户流程（API/SSE 触发）"]
        S[START] --> SUP[supervisor<br/>quick_think<br/>意图路由]
        SUP -->|morning| M[morning_agent<br/>deep_think]
        SUP -->|stock| ST[stock_analyst<br/>deep_think]
        SUP -->|sector| SE[sector_analyst<br/>deep_think]
        SUP -->|event| EV[event_analyst<br/>deep_think<br/>v3模块化]
        SUP -->|wind_leader| WL[wind_leader_agent<br/>deep_think]
        SUP -->|hot_burst| HB[hot_burst_agent<br/>deep_think]
        SUP -->|alert| AL[alert_agent<br/>deep_think]
        SUP -->|broadcast| BC[broadcast_agent<br/>deep_think]
        SUP -->|trend_score| TS[trend_score_agent<br/>deep_think]
        SUP -->|general| GE[general_agent<br/>quick_think]

        M --> E1[END]
        ST --> E1
        SE --> E1
        EV --> E1
        WL --> E1
        HB --> E1
        AL --> E1
        BC --> E1
        GE --> E1
    end

    subgraph 用户对话路由["用户对话路由（trigger_source=user）"]
        SUP2["intent 未匹配 specialist"] --> GE2[general_agent<br/>quick_think 兜底]
    end

    subgraph 晨报链路["晨报链路（08:50 定时触发）"]
        T1["⏰ 08:50"] --> M2[morning_agent<br/>缓存+归档+写DB]
        M2 -->|major_events| EV2[event_analyst<br/>并行 fire-and-forget]
    end

    subgraph 播报链路["播报链路（09:00 定时触发）"]
        T2["⏰ 09:00"] --> M3[morning_agent<br/>命中缓存]
        M3 --> WL2[wind_leader_agent<br/>写DB+双层输出]
        WL2 --> HB2[hot_burst_agent<br/>写DB]
        HB2 --> BC2[broadcast_agent<br/>读DB→双人语音播报]
    end

    subgraph 复盘流水线["复盘流水线（15:30/15:35/15:40 定时触发）"]
        T3["⏰ 15:30"] --> RV[review_agent<br/>deep_think<br/>缓存+归档+写DB]
        T4["⏰ 15:35"] --> SB[快照生成器<br/>代码+LLM 4维评估]
        T5["⏰ 15:40"] --> IA[iterate_agent<br/>三时段阈值判断+偏差分析]
    end

    M2 -.->|晨报文件| SB
    RV -.->|复盘文件| SB
    SB -->|snapshot| IA
    IA -.->|优化建议<br/>人工审核| M2

    style BC2 fill:#e8d5f5,stroke:#6f42c1
    style GE2 fill:#fff3cd,stroke:#856404
    style EV2 fill:#d1ecf1,stroke:#0c5460
    style SB fill:#d1ecf1,stroke:#0c5460
    style RV fill:#d4edda,stroke:#155724
    style M2 fill:#d4edda,stroke:#155724
```

> **架构说明**：
> - **用户流程**：supervisor 意图路由后分发到各 Agent，各 Agent 独立返回 END
> - **用户对话路由**：用户对话（`trigger_source="user"`）中未匹配 specialist 意图时由 general_agent（quick_think）兜底；深度推理由 ChatAgent 子图（qa_router → escalate/skill_executor → synth_answer）承担
> - **晨报链路**：08:50 定时触发 morning_agent → 提取 major_events → 并行 fire-and-forget 触发 event_analyst
> - **播报链路**：09:00 串行执行 morning→wind_leader→hot_burst→broadcast，各 Agent 写 DB，broadcast 从 DB 读取报告生成双人语音播报（9:10 前端可见）
> - **复盘流水线**：15:30 review→15:35 snapshot→15:40 iterate，通过文件 I/O 传递数据，间隔 5 分钟顺序执行

### 双模型策略

| 用途 | 模型 | 原因 |
|------|------|------|
| 意图分类/路由 | quick_think（gpt-4o-mini） | 低延迟，成本低 |
| 深度分析/晨报/事件/播报 | deep_think（gpt-4o） | 推理质量优先 |

### 播报Agent（核心特色）

播报Agent是AI Stock的核心特色功能，负责将多个Agent的分析结果汇总并生成双人对话播报：

- **输入**：晨报Agent + 风口Agent + 机构调研Agent的分析结果
  - scheduler 链路：从数据库 `agent_analysis_reports` 表读取（`report_date` 匹配当天），**优先读取 `podcast_brief`（150-200字播报摘要），降级读取 `display_report`（兼容旧数据，截取前500字）**
  - 实时请求：从 `state.analysis_reports` 读取（数据库未命中时降级）
- **输出**：双人对话文本 + Node.js 生成的语音播客（MP3格式）
- **模型**：deep_think（对话式播报生成）
- **语音引擎**：由 Node.js 封装火山引擎播客 API，Python 仅调用内部接口
- **发音人**：黑猫侦探社咪仔系列（男：`zh_male_dayixiansheng_v2_saturn_bigtts`，女：`zh_female_mizaitongxue_v2_saturn_bigtts`）
- **音频输出**：Node.js 写入 `AGENT_AUDIO_DIR`，并回写公开的 `audio_path`
- **双层输出消费**：通过 `utils/report_parser.py` 的 `extract_podcast_brief` / `extract_display_report` 函数读取双层结构内容，兼容 schema_version 1.0（单层 text）和 2.0（双层 display_report + podcast_brief）
- **测试**：`scripts\run_broadcast_test.bat` 或 `$env:PYTHONPATH = "src"; python scripts/run_broadcast_test.py`

### 用户对话（ChatAgent 子图承担）

用户自然语言对话（`trigger_source="user"`）由 **ChatAgent 子图**承担，不再走独立智能投顾 Agent：

- **入口**：ws.py / routes.py 构造 `QuestionState` → `qa_router` 意图拆解 → 闸门 0/0.5/1/2/3 短路（report_lookup / 行情问答 / 对比 / 多意图）→ 未命中时 escalate 升级到 specialist worker（stock/sector/hot_burst，图外切换）或 skill_executor 组合技能 → `synth_answer` 统一出口
- **深度推理**：deep 分支直调 worker.run()，结果回流 state 经 synth_answer 加工，WS/SSE 透传 ReAct 事件
- **detail 详见**：AGENTS.md「CHAT QA」系列段落（D1-D42 / P1-P5）
- **模型**：quick_think（路由）+ deep_think（深度推理）

### 报告双层输出（schema_version 2.0）

所有 Agent 持久化到数据库的 `content` 字段采用双层结构。

**为什么要做双层输出？（两个核心原因）**

1. **前端展示需要**：前端页面需要"概要 + 完整报告内容"两层数据。`display_report.summary` 用于列表页/卡片快速浏览，`display_report.details` 用于详情页完整展示。单层 text 无法支撑结构化展示。
2. **省 token（核心动机）**：双人播报语音生成费用较高，不能把完整长报告（500-1500字）喂给播报模型。`podcast_brief` 作为 broadcast_agent 的原材料，只输入 150-200 字的摘要，大幅降低 token 消耗。如果喂整个报告，token 成本会高数倍且播报模型容易跑偏。

双层结构定义如下：

```python
content = {
    "display_report": {
        "summary": "结论一句话（20字以内）",
        "details": "完整分析内容（500-1500字）",
        "stocks": ["股票代码"],   # 可选
        "risks": ["风险提示"]      # 可选
    },
    "podcast_brief": "150-200字的播报摘要，只含主题、事实、判断、风险",
    "schema_version": "2.0"
}
```

**消费方**：
- `broadcast_agent`：读取 `podcast_brief`（通过 `extract_podcast_brief`），汇总生成双人对话；`podcast_brief` 缺失时降级读取 `display_report`（通过 `extract_display_report`，截取前 500 字）

**兼容性**：`utils/report_parser.py` 自动兼容 1.0 单层 `{"text": "..."}` 和 2.0 双层结构，旧报告无需迁移。

**LLM 输出要求**：Agent 提示词中须明确要求 LLM 在最终回复中输出 JSON 格式的双层内容。`parse_dual_layer_response` 函数会解析 JSON，解析失败时降级为单层（display_report.details = 原文本）。

**已改造 Agent**：wind_leader、broadcast
**待改造 Agent**：morning、hot_burst、alert

### 机构调研热门股Agent

机构调研热门股Agent基于四信号源共振模型，自动检测机构调研热门股：

- **工具**：`get_hot_burst`（实时共振检测）、`get_hot_burst_history`（历史记录查询）
- **数据源**：Node.js `/internal/institution-research*` 接口
- **模型**：deep_think（ReAct 模式）
- **输出**：写入 `state.analysis_reports["hot_burst"]`，供播报Agent读取
- **路由**：intent=`hot_burst` → `hot_burst_agent`
- **降级文本**：`"机构调研热门股分析暂时不可用，请稍后重试"`

### 趋势股评分Agent（trend_score）

- **工具**：`get_trend_score`（评分概览）、`get_trend_score_detail`（展开详情含K线/概念板块/龙头股加成/新闻）、`get_trend_top_stocks`（Top排行）
- **模型**：deep_think（ReAct 模式）
- **输出**：写入 `state.analysis_reports["trend_score"]`，scheduler 触发时写 DB（双层输出 display_report + podcast_brief）
- **路由**：intent=`trend_score` → `trend_score_agent`（scheduler 触发；用户对话深度推理由 ChatAgent 子图承担）
- **降级文本**：`"趋势股评分分析暂时不可用，请稍后重试"`

### 定时调度

`common/scheduler.py` 基于 APScheduler `AsyncIOScheduler` 集成，交易日自动执行（非交易日通过 `utils/date.is_trading_day()` 自动跳过）。调度器在 `main.py` lifespan 中启动/关闭，与 RedisPool / HttpClientPool 同生命周期。

| 时间 | 任务 | job_id | 说明 |
|------|------|--------|------|
| 08:50 | 晨报生成 | `morning_briefing` | 双层输出（display_report + podcast_brief + schema_version）；写 Redis 缓存（JSON）+ 落盘到 `docs/agent-outputs/morning/` + 持久化到 Node.js `/internal/analysis-reports`（公共报告 user_id=null）；完成后自动识别重磅市场事件并推送（±1.5% 对称阈值，最多 2 条，fire-and-forget 调用 `/internal/push/market-event`）；事件来源读统一事件库（report_type=event_scrape，读库优先、缺库降级自主检索，2026-08-12 起） |
| 09:00 | 节奏大师盘前 | `rhythm_master_morning` | 当日节奏 morning 档（事件驱动增量，主档位沿用 16:05 收盘基准结论） |
| 09:00 | 播报链路 | `broadcast_chain` | 串行执行 morning→wind_leader→hot_burst→broadcast，报告写DB + 双人语音播报（9:10前端可见） |
| 12:30 | 节奏大师午间 | `rhythm_master_midday` | 当日节奏 midday 档（事件驱动增量，主档位沿用收盘基准） |
| 15:30 | 复盘生成 | `review_report` | 收盘后 5 步归因分析，写 Redis 缓存 + 归档到 `docs/agent-outputs/review/` + 写数据库（证据源读统一事件库优先、缺库降级直采，2026-08-12 起） |
| 15:35 | 快照生成 | `snapshot_build` | 晨报 × 复盘 4 维度偏差评估，归档到 `docs/agent-outputs/snapshots/` |
| 15:40 | 迭代分析 | `iterate_analysis` | 一次触发评晨报/午报/晚报三份简报（晨报沿用既有快照；午报 `midday` / 晚报 `brief_evening` 读库成品现算，同一套四维阈值判据）+ 按需偏差分析与优化建议，输出 `by_slot` + `cross_slot`，未就绪时段标 `not_ready`（不给 0 分）；归档到 `docs/agent-outputs/iterate/` |
| 16:05 | 节奏大师收盘基准 | `rhythm_master_after_close` | 收盘基准档：生成次日节奏基准（事件驱动；错峰晚于 sentiment_temp 15:45） |
| 16:10 | 溯源弱反馈观测 | `attribution_feedback` | 聚合链上溯源信号 × 预判验证结果 → 建议降权/提级/观望 → 上报审计表（`attribution_feedback_signals`）。**默认 `observe`：只落建议、不改写溯源判定与预判、不应用权重**；`ATTRIBUTION_FEEDBACK_MODE=off` 可关闭（不读不写） |

> **事件传导分析（event conduction）**：2026-08-12 起触发归属统一事件抓取中台——`event_scrape_daily`/`event_scrape_intraday` 入库且有**新增**重大事件（`added>0`，非合并后总数 persisted）时，由中台 fire-and-forget 触发 `run_event_analysis_pipeline`（Task 5，Event Conduction → Global Importance 全链路；final review 修复：全去重批次不再重复触发，只传新增子集；传导失败重试 1 次——`error` 非空或异常时重试，两次失败放弃并记 error 级日志不抛，H7，2026-08-13；中台触发即写当日防双跑标记 `conduction_triggered:{date}`，TTL 6h）；晨报定时任务与手动晨报入口仅在"（当日事件库为空 或 无当日传导报告）且未被中台标记"时降级兜底触发（I4 放宽，2026-08-13，防中台抓取全失败时传导静默缺失、同时避免与中台双跑）。**双层个股过滤（2026-08-25）**：采集层 `event_scope=STOCK` 粗筛（规则识别，不依赖 LLM）→ 传导层 Call1 事件传导价值判断精判（`is_stock_only=true` 且 `transmission_needed=false` 的纯个股事件在 Call1 后立即终止，不执行图谱查询/Call2-5，不落库、不进 GI、不进传导前端；字段缺失默认放行）。
>
> **外围资讯标记与传导收口（2026-10-16）**：`event_scope`（主体层级）由 `{STOCK, UNKNOWN}` 扩为 `{STOCK, MARKET, UNKNOWN}`（`STOCK > MARKET > UNKNOWN` 单一裁决，只在 `normalize_event` 一处写入），并新增正交字段 `event_origin`（地域：`domestic/peripheral/unknown`，单一真源 `derive_event_origin`）；**「外围资讯」= `event_scope == "MARKET"` 且 `event_origin == "peripheral"`**。外围资讯在传导入口即被跳过（不进 event_agent/GI，日志 `EVENT_CONDUCTION_FILTER reason="peripheral_event"`），但**完整保留在事件库**（路由而非删除，写路径不变），并经大盘归因链 `root.peripheral_events` 纯持久化通道透出（供后续外围传导分析）。**已知边界**：晨报兜底重放与手动触发两条旁路当前未做外围门控（列入下批待办）。

复盘流水线（review → snapshot → iterate）三个任务间隔 5 分钟顺序执行，通过文件 I/O 传递数据：复盘 agent 生成复盘报告文件 → 快照生成器读取晨报 + 复盘文件生成快照 JSON → 迭代 agent **一次评三时段简报**（晨报沿用既有 snapshot + rolling_stats 判阈值；午报 `midday` / 晚报 `brief_evening` 从 `agent_analysis_reports` 读成品，复盘基准优先用快照里的复盘归档文本，缺失再读 DB 复盘；同一套板块匹配 + 四维阈值判据，输出 `by_slot` + `cross_slot`，未就绪时段标 `not_ready` 且不给 0 分评分卡）。每个任务独立 try/except，前一步失败不阻塞后一步（后一步检测到文件缺失会降级）。开发/测试环境可设 `SCHEDULER_ENABLED=false` 关闭调度。

### 统一事件抓取中台（2026-08-12）

统一事件抓取中台收敛"多源事件采集 → 规则评分 → LLM 精评 → 归一化 → 筛选 → 入库 → 传导触发"全链路，为晨报、大盘溯源、stock_trace 提供统一事件库（`report_type=event_scrape`）证据源。Phase-2（2026-08-13）起规则评分后接 LLM 精评：quick 粗筛 + deep 精评，content_hash 缓存 24h，开关 `EVENT_SCORING_LLM_ENABLED` 默认关闭（灰度开启）。

**架构分层**：

| 层 | 模块 | 职责 |
|----|------|------|
| 采集层 | `services/event_scrape_sources.py` | 直调 Node.js `/internal/*` 复用既有爬虫管线（财联社电报/最新、东财、同花顺、外盘、**金十快讯**）；Tavily 全网检索 Python 侧直连；**不新增 @tool 注册**；L3 前瞻（2026-08-30）：前瞻查询走 `/internal/calendar/events` 事件日历（含 earnings-density）。**金十（2026-10-16 新增）**：直接 HTTP 快讯采集，**fail-safe**（失败即返回 `[]`、不抛不重试）、**仅当日**（调用点当日门控）、**逐条日期过滤**（条目 `time` 过上海日期、非当日即丢）；只取资讯文本、**不采其行情数值** |
| 规则评分层 | `services/event_scoring.py` | **单一真源**：`apply_source_score(raw, *, source, origin=None)` 全源分发——`global_markets`→方向恒 `neutral`（行情事实无多空语义）；`eastmoney`→`_apply_eastmoney_ai_impact`（原采集层内联块已搬入）；其余→`apply_rule_score(raw, *, source, origin=None)`（cls/ths/tavily）：强词 5 分过阈 / 弱词 3 分不过阈 / 语境词降权防误判；已有有效 impact_score 不覆盖。**`origin == "peripheral"` 时跳过 A 股强/弱词表、方向恒 `neutral`**（2026-10-16 口径纠偏，修正「加息→利好」式误标） |
| LLM 精评层 | `domain/event/event_scoring_llm.py` | Phase-2：`score_events_llm` 入口（开关 `EVENT_SCORING_LLM_ENABLED` 默认关闭）→ 候选门槛 ≥3 送 quick_think 批量粗筛（`_quick_filter`，batch 20）→ deep_think 逐条精评（`_deep_score`，direction 校验 + 分数截断 [1,5]）→ `apply_llm_scores` 按 content_hash 合并覆盖规则分；`event_score:{content_hash}` Redis 缓存 TTL 24h；全链降级不阻断抓取 |
| 归一化层 | `domain/event/event_store.py` + `services/stock_event_detector.py` | 统一 `EventRecord` 模型（收敛旧两套 SourceRecord）；`content_hash = sha1(title|url)` 精确去重 + **近似去重**（归一化标题 SequenceMatcher >0.9：同源由 `_is_near_duplicate` 吸收，异源由 `_is_cross_source_absorbable` 吸收，后者附**数字序列一致**与**股票代码不冲突**两道守卫，2026-11-06 起不再要求「至少一侧 peripheral」——修正 cls/jin10 同题国内新闻重复入库）；`source_level` A/B/C/D 分级；`normalize_event` 调用 **`resolve_event_scope`**（主体层级单一裁决 `STOCK > MARKET > UNKNOWN`，内部复用 `detect_stock_event` 的 STOCK/UNKNOWN 二值）并同 pass 调 **`derive_event_origin`**（地域判定），二者均为纯函数、零 LLM。新增纯函数模块 `services/event_origin.py`（`derive_event_origin`/`is_peripheral`/`OVERSEAS_MACRO_KEYWORDS`）与 `services/event_scope_resolver.py`（`classify_event_scope`/`resolve_event_scope`） |
| 筛选层 | `domain/event/event_store.py` | `impact_score >= MAJOR_IMPACT_THRESHOLD` 判重大事件 |
| 入库层 | `domain/event/event_store.py::save_event_scrape` | 幂等 upsert（content_hash 去重），返回 `{persisted, deduped, added, added_events}`（`added`=本批真正新增数，供传导守卫；final review 修复） |
| 传导层 | `domain/event/event_scraper.py` | 入库有**新增**重大事件（`added>0`）时 fire-and-forget 触发 `run_event_analysis_pipeline`（Event Conduction → Global Importance 全链路），只传新增子集；传导失败重试 1 次（`error` 非空或异常时重试，仍失败记 error 日志不抛，H7，2026-08-13） |

> **物化前批内去重（2026-11-06）**：`scrape_full_daily` / `scrape_intraday` 在 `_materialize_events` **之前**调用 `event_store.dedupe_batch_events`。Event Entity 的 canonical key 由「日期 + 归一化标题」生成，同题转载若措辞不同会各自物化成一条实体并各自触发传导（事件时间线出现重复卡片），入库阶段再吸收已无法回收实体；跨批（当日已入库事件）去重仍由 `save_event_scrape` 的 near_pool 承担。

**调度时间窗**（APScheduler，Asia/Shanghai）：

| job_id | cron | 说明 |
|--------|------|------|
| `event_scrape_daily` | `45 8 * * 1-5` | 08:45 盘前档，full_daily 全量抓取（2026-08-13 起由 07:30 调整，紧邻晨报 08:50） |
| `event_scrape_intraday` | `0 10-14 * * 1-5` | 10:00-14:00 每小时（含 12:00 午间档），intraday 增量抓取（2026-08-13 恢复 12:00） |
| `event_scrape_close` | `5 15 * * 1-5` | 15:05 收盘汇总档，full_daily 全天事件补抓（复盘/播报消费，H5，2026-08-13） |
| `event_scrape_non_trading` | `30 8,12,18,22 * * *` | **非交易日**档（2026-10-14）：08:30/12:00/18:00/22:00 触发，intraday 增量抓取；反向守卫（交易日跳过、非交易日执行），并传 `allow_latest_fallback=False` 禁用跨日 `/internal/news/latest` 兜底，避免上一交易日消息被重新入库 |

> 上表前三行为交易日 Job，受 cron 周几 + `is_trading_day` 双重守卫（非交易日 `event_scrape_skipped_non_trading_day` 跳过）；第四行为非交易日专档，反向守卫（交易日 `non_trading_event_scrape_skipped_trading_day` 跳过）。二者互斥、互不干扰。

**事件模型（EventRecord）**：`event_id`（`{score_date}-{content_hash[:16]}`）、`title`、`summary`、`url`、`impact_score`、`direction`、`involved_keywords`、`source`、`source_level`（A/B/C/D）、`content_hash`、`scrape_at`、`score_date`、`payload`、`symbol`、`stock_name`、`industry`、`event_scope`（**STOCK/MARKET/UNKNOWN**，2026-10-16 扩值）、`event_scope_source`（规则标识：eastmoney_rule/company_event_rule/**market_rule**/unknown）、`event_scope_confidence`（置信度 0.0~1.0）、**`event_origin`（`domestic`/`peripheral`/`unknown`）+ `event_origin_source` + `event_origin_confidence`（2026-10-16 新增三键）**。其中 `symbol/stock_name/industry` 仅记录不参与个股判定；`event_scope` 历史数据缺失默认 UNKNOWN（未知不拦截）；新增三键一律 `NotRequired`，**读侧「有键读键、无键按 `derive_event_origin` 重算」**（`load_event_scrape` 逐字段重建，**不回落空串**，存量行可被重判）。

**接口清单**：

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/agent/briefing/event-scrape/trigger` | 手动触发抓取（需 X-Internal-Token；body `{"scrape_mode":"full_daily"}`；返回信封 `{"success": true, "data": {"scrape_mode","persisted","deduped","added","error"}}`，失败 `{"success": false, "message": ...}`；日志出现 `event_scrape_full_daily` / `event_scrape_done`） |
| GET | `/api/agent/event/scrape-list` | 按日期读取当日抓取事件列表（`date=YYYY-MM-DD` 必填） |
| GET | `/api/agent/event/scrape-by-symbol/:symbol` | 按标的读取当日抓取事件（stock_trace 证据源，`date` 必填） |

**下游消费与降级**：

- 晨报：`load_event_scrape(report_date)` 读库优先（日志 `morning_event_store_loaded`），缺库降级自主检索（不再直接触发 event_analyst）
- 大盘溯源：`_normalize_event_store_facts` 读库优先（日志 `review_event_store_used`），缺库/空/读失败降级 telegraph/latest 直采；来源证据写 `origin`（外围→`peripheral`），复盘校验「外围证据仅可支撑 `global_risk_liquidity` / `market_positioning_liquidity`，违规整份降级」；归因链 `load_chain_warehouse_events` 默认剔除外围（children 匹配池），另由 `load_chain_peripheral_events` 供 root 的 `peripheral_events` 通道
- stock_trace（Node 侧）：`loadEventStoreEvidence` → Python `GET /api/agent/event/scrape-by-symbol/:symbol?date=当日`（`AGENT_PY_URL || PYTHON_AGENT_URL` + X-Internal-Token），空/失败降级原采集

### 目录结构

**现行六层（2026-11-30）**：

```
src/aistock_agent/
├── gateway/          # HTTP/WS/SSE 接入
├── graph/            # 交互编排（supervisor + 交互 agent）
├── agents/           # supervisor / general / workers（16 个 worker + manifest）
├── research/         # 研究内核（kernel/、on_demand_search、契约）
├── memory/           # state / cache / facts
├── observability/    # 日志 / 指标 / 回调
├── projection/       # 投影层（只读 JudgmentArtifact / BriefingEnvelope）
├── domain/           # 业务域（event / prediction / attribution / rhythm / stock / insight / briefing）
├── tools/            # 工具（data/、search、stock、sector...）
├── common/           # scheduler、run_archive、archiver、http_client
├── consumers/        # Redis Stream 消费者（insight / stock_trace）
├── api/              # REST 路由
├── schemas/          # Pydantic / TypedDict
├── prompts/          # 提示词（supervisor / workers / general / chat）
├── iterate/          # 离线闭环
├── verification/     # 验证
└── config.py / constants.py / main.py
```

> 以下为 **2026-07-08 历史树**，仅用于追旧路径；`services/*` 已迁移到 `domain/*`、`tools/*`、`memory/*`、`common/*`、`consumers/*`。找文件请用上面的现行六层或直接 glob。

```
src/aistock_agent/
├── main.py              # FastAPI 入口（lifespan 管理 RedisPool + HttpClientPool + Scheduler）
├── config.py            # pydantic-settings 配置（多模型/连接池/LangSmith/CORS/调度）
├── constants.py         # SSE 事件类型 / intent 集合 / 错误码 / TOOL_LABELS
├── data/                # 静态数据文件
│   ├── sector_aliases.json  # 板块别名字典（人工维护，快照生成器第一级匹配用）
│   └── sector_aliases_learned.json  # 运行时学到的别名（gitignore，读取时合并、仓库优先）
├── state/
│   └── schema.py        # AgentState TypedDict
├── schemas/             # 数据模型（Pydantic 对外交互 + TypedDict 内部结构）
│   ├── chat.py          # ChatRequest / ChatResponse
│   ├── sse.py           # SSEEvent
│   ├── agents.py        # 各 Agent 输入/输出 schema
│   └── snapshot.py      # 快照数据模型（11 TypedDict：SnapshotData / RollingStatsData / ManifestData 等）
├── memory/              # 持久化记忆模块（Phase 4）
│   ├── checkpointer.py  # LangGraph checkpointer 工厂（MemorySaver 默认）
│   ├── session_store.py # 会话历史读写
│   ├── preferences.py   # 用户偏好/自选股记忆
│   └── facts.py         # 长期事实账本（FACT）：FactEntry + quality 确定性派生 + 只读查询
├── utils/               # 通用工具（Phase 4）
│   ├── sse.py           # LangGraph 事件 → SSE 事件映射（支持 filter_type 双流分流）
│   ├── parser.py        # LLM 输出解析（parse_intent）
│   ├── message.py       # 消息提取工具
│   ├── report_parser.py # 双层报告解析（兼容 schema_version 1.0/2.0，extract_podcast_brief/extract_display_report/parse_dual_layer_response）
│   ├── output_parser.py # _parse_json + transform_to_frontend（事件 Agent v3 前端对齐）+ extract_major_events
│   └── date.py          # 日期/交易日工具 + 交易时段判断（is_trading_time / trading_session_status 5 状态）
├── errors/              # 异常体系（Phase 4）
│   └── exceptions.py    # AgentError / DataUnavailableError / LLMTimeoutError / ToolExecutionError / RouteError
├── graph/
│   ├── builder.py       # StateGraph 构建 + compile()（哨兵模式挂载 checkpointer）
│   └── routers/
│       └── intent_router.py  # route_by_intent（从 edges.py 迁入）
├── agents/              # 物理分层：supervisor/ + general/ + workers/（Phase 4）
│   ├── supervisor/
│   │   └── node.py      # 意图分类（quick_think）
│   ├── general/
│   │   └── node.py      # 兜底对话（quick_think）
│   └── workers/
│       ├── morning.py   # 晨报（ReAct + 双层输出 + Redis 缓存 + 持久化 + 文件归档）
│       ├── stock.py     # 个股分析
│       ├── sector.py    # 板块分析
│       ├── event.py     # 事件传导链（v3：Redis 缓存 + 双层输出解析 + 完整 analysis_reports 持久化 + event_id 隔离）
│       ├── hot_burst.py # 机构调研热门股（ReAct + 写入 analysis_reports）
│       ├── wind_leader.py # 长线风口龙头（定时触发 + 文件归档 + 双层输出）
│       ├── broadcast.py # 播报生成（deep_think + Node.js 双人播客 + 消费 podcast_brief）
│       ├── trend_score.py # 趋势股评分（ReAct + 4维度评分解读 + 文件归档 + 双层输出）
│       ├── alert.py     # 异动提醒（deep_think + 三步框架 + cycle 短中长线分类）
│       ├── review.py    # 复盘归因（ReAct + Redis 缓存 + 文件归档，scheduler 触发）
│       ├── rhythm_master.py # 节奏大师（三时点事件驱动，节奏状态报告，scheduler 触发）
│       └── iterate.py   # 迭代分析（非 ReAct，pipeline + LLM，只读，scheduler 触发）
├── tools/
│   ├── base.py               # safe_tool_call 装饰器 + BaseToolMixin + DEGRADED_MESSAGE
│   ├── registry.py           # 工具注册中心：get_tools(category) / get_all_tools()（新增）
│   ├── stock_tools.py        # get_quote, get_capital_flow, get_profit_forecast
│   ├── sector_tools.py       # get_leader_stocks, get_wind_leaders
│   ├── news_tools.py         # search_cls_news, get_news_fulltext, get_cls_news
│   ├── market_tools.py       # get_global_markets（yfinance 境外行情，回归纯 yfinance）
│   ├── search_tools.py       # tavily_finance_search（Tavily 全网搜索，从 market_tools 拆出）
│   ├── monitor_tools.py      # get_stock_monitor, get_alert_history（Phase 5）
│   ├── tenx_tools.py         # get_tenx_score, get_tenx_top_stocks（Phase 5）
│   ├── trend_tools.py        # get_trend_score, get_trend_score_detail, get_trend_top_stocks
│   ├── graph_tools.py        # get_concepts, get_graph_by_concept（Phase 5）
│   ├── industry_vector_search.py  # match_industry_by_keywords（pgvector 语义匹配，event 工具集）
│   ├── hot_burst_tools.py    # get_hot_burst, get_hot_burst_history（Phase 5）
│   └── review_tools.py       # get_market_summary, get_sector_performance（复盘流水线，review category）
├── prompts/             # 分层对应 agents 目录（Phase 4）
│   ├── supervisor/routing.py
│   ├── general/system.py
│   ├── workers/{morning,stock,sector,event,hot_burst,wind_leader,broadcast,ai_advisor,trend_score,alert,review,iterate,insight,rhythm_master}.py
│   └── chat/reasoning.py # 节点推理提示词模板（qa_router/skill_executor/synth_answer/escalate，P3-fix）
├── services/
│   ├── data_client.py   # httpx → Node.js /internal/* API（get / get_list / post）
│   ├── stock_event_detector.py  # 个股事件检测器（event_store.normalize_event 调用；STOCK/UNKNOWN 二值判定，规则可注入股票名称索引）
│   ├── sector_tagging.py        # 板块标签（板块消息 → 关联个股）：别名词典纯规则打标 + 个股板块名归一（stock_trace sector_news 证据源）
│   ├── stock_basic_index.py     # 股票名称索引（GET /internal/stocks/basic 拉取全量 A 股名称，最长匹配优先；接口失败降级空索引，不阻塞抓取）
│   ├── event_origin.py          # 事件地域判定纯函数（derive_event_origin / is_peripheral / OVERSEAS_MACRO_KEYWORDS，单一真源、零 LLM）
│   ├── event_scope_resolver.py  # event_scope 单一裁决（resolve_event_scope，STOCK > MARKET > UNKNOWN；复用 detect_stock_event）
│   ├── redis_pool.py    # Redis 连接池单例（lifespan 管理）
│   ├── http_client.py   # httpx AsyncClient 连接池单例（lifespan 管理）
│   ├── cache.py         # 晨报缓存服务（基于 RedisPool，存储双层 JSON）
│   ├── morning_persister.py  # 晨报持久化服务（→ Node.js /internal/analysis-reports，公共报告）
│   ├── event_persister.py    # 事件持久化服务（→ Node.js /internal/analysis-reports，event_id 隔离 + 完整 analysis_reports）
│   ├── llm.py           # 双模型工厂（quick_think / deep_think + 可观测性回调）
│   ├── tavily.py        # Tavily 客户端封装层（Key 轮换，供 search_tools 调用）
│   ├── snapshot_builder.py  # 快照生成器 service（复盘流水线，文件I/O+MA+manifest+板块匹配+LLM 4维评估+语义匹配）
│   ├── data_guard.py    # 空数据预检（ensure_data_available + DataCheck，规范13，scheduler触发时预检Node.js数据源）
│   ├── insight_candidate.py  # 洞察候选抽取（证据包多来源 + 时效分层 _time_factor / extract_candidates_from_evidence）
│   ├── insight_validator.py  # 洞察归因校验（一期正文锚定 + 二期证据包锚定 validate_attribution_from_evidence + 置信度封顶 confidence_cap_for_evidence）
│   ├── rhythm_engine.py      # 节奏大师引擎（三时点节奏生成：morning/midday/after_close）
│   ├── event_calendar.py     # 事件日历客户端（L1 交割日规则 + 前瞻查询 → /internal/calendar/events）
│   ├── search_cache.py       # 搜索缓存（TTL 削峰，供节奏大师等重复检索复用）
│   ├── rhythm_verification.py # 节奏验证（回放隔离 + 校验，`RHYTHM_VERIFICATION_ENABLED` 开关）
│   └── scheduler.py     # APScheduler 定时调度（lifespan 管理，交易日 08:50/09:00/12:30/15:30/15:35/15:40/16:05）
├── workers/             # 独立消费者（非 LangGraph 图内节点）
│   ├── insight_worker.py    # 自选股洞察归因 worker（证据包路径 / 单篇正文路径双分支）
│   └── insight_consumer.py  # Redis Stream 消费端（watchlist-insight.jobs → 归因 → 回写）
├── observability/       # 可观测性包（Phase 5）
│   ├── logging.py       # structlog JSON 日志配置（setup_logging / get_logger）
│   ├── metrics.py       # MetricsCollector 线程安全计数器（token/call/error）
│   └── callback.py      # LangChain 回调（TokenUsage / AgentTrace，零侵入业务逻辑）
└── api/
    ├── routes.py        # REST 接口 + 健康检查（/health、/health/ready）
    ├── deps.py          # 依赖注入（verify_internal_token / build_initial_state）
    ├── ws.py            # WebSocket 流式接口
    └── middleware.py    # HTTP 中间件（request_id 注入、访问日志、CORS）（Phase 5）
```

### 输出归档

- 晨报 Agent 的 `run()` 在生成后**自动归档**到 `docs/agent-outputs/morning/YYYY-MM-DD-HHMM-briefing.md`（归档内容为双层报告 `display_report.details` 的 Markdown 文本，供 snapshot_builder 读取）
- 晨报输出为双层结构：`display_report`（summary/details/stocks/risks）+ `podcast_brief`（150～200字播报摘要）+ `schema_version`；Redis 缓存存储完整双层 JSON，读取侧兼容旧 schema 1.0 纯文本
- 晨报同时持久化到 Node.js `/internal/analysis-reports`（公共报告，`report_type=morning`、`user_id=null`，前端公开接口可读取）
- 使用 `python scripts/run_morning_test.py` 可直接生成并落盘，文件头包含生成时间、耗时、交易日、缓存命中等元数据
- 晨报 Redis 缓存提取归档到 `docs/agent-outputs/morning/YYYY-MM-DD-briefing.md`
- 使用 `python scripts/extract_morning_cache.py` 从 Redis 缓存提取已生成的晨报（不触发 LLM 重新生成），支持 `--date YYYY-MM-DD` 指定日期，默认提取所有缓存报告
- 复盘报告归档到 `docs/agent-outputs/review/YYYY-MM-DD-HHMM-review.md`（scheduler 15:30 触发，自动归档）
- 长期事实账本（FACT）在 `REVIEW_FACT_LEDGER_ENABLED=true` 时归档到 `docs/agent-outputs/facts/YYYY-MM-DD.jsonl`（append-only，按 fact_id 幂等），由 `memory/facts.py` 的 `list_facts(date)` / `list_facts_by_source(source_id)` 只读复用
- C9 provenance：`SourceRecord` 增加加性 `quality` 字段（high/medium/low/None，旧缓存缺省 None 兼容），快照构建时按 `source_level + captured_at 距 snapshot.captured_at 新鲜度` 确定性标注；A2 检索证据登记表同步标注，全程不调 LLM
- 播客音频由 Node.js 写入 `AGENT_AUDIO_DIR`，报告仅保存公开的 `audio_path`
- 快照 JSON 归档到 `docs/agent-outputs/snapshots/YYYY-MM-DD.json`（scheduler 15:35 触发，含 4 维度偏差评估）
- 迭代分析报告归档到 `docs/agent-outputs/iterate/YYYY-MM-DD.json`（scheduler 15:40 触发，JSON 格式；含 `by_slot` 三时段 + `cross_slot` 跨时段对比）
- 滚动统计归档到 `docs/agent-outputs/rolling_stats.json`（快照生成器维护，MA5/MA10/MA20）
- 历史记录清单归档到 `docs/agent-outputs/manifest.json`（快照生成器维护，每日追加一条记录）

## API 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| WS | `/ws/chat` | 对话 WebSocket 流式（astream_events v2，8 种事件：intermediate/llm_start/text/tool_start/tool_end/reasoning/done/error；reasoning = 节点推理过程流式，P3-fix） |
| POST | `/api/agent/chat/message` | 对话消息（非流式，@deprecated） |
| POST | `/api/agent/chat/stream/messages` | 对话文本流（SSE，LLM 文本 + DONE） |
| POST | `/api/agent/chat/stream/updates` | 对话工具流（SSE，AGENT_SWITCH + TOOL 事件 + DONE） |
| GET | `/api/agent/briefing/morning` | 晨报（SSE 流式，graph 转发，支持 Redis 缓存） |
| GET | `/api/agent/briefing/alert` | 异动提醒（SSE 流式，symbol + cycle 参数） |
| POST | `/api/agent/briefing/morning/trigger` | 手动触发晨报生成（需 X-Internal-Token） |
| POST | `/api/agent/briefing/event/trigger` | 手动触发事件传导分析（需 X-Internal-Token） |
| POST | `/api/agent/briefing/event-scrape/trigger` | 手动触发统一事件抓取（事件抓取中台；body `{"scrape_mode":"full_daily"}`，需 X-Internal-Token） |
| GET | `/api/agent/event/scrape-list` | 按日期读取当日抓取事件列表（事件抓取中台；date=YYYY-MM-DD 必填，非法返回 400） |
| GET | `/api/agent/event/scrape-by-symbol/:symbol` | 按标的读取当日抓取事件（stock_trace 证据源；date=YYYY-MM-DD 必填，非法返回 400） |
| POST | `/api/agent/briefing/review/trigger` | 手动触发复盘溯源生成（需 X-Internal-Token） |
| POST | `/api/agent/briefing/broadcast/trigger` | 手动触发完整播报链路：morning→wind_leader→hot_burst→trend_score→broadcast（需 X-Internal-Token） |
| POST | `/api/agent/briefing/broadcast/only` | 仅重新生成双人播报（不重跑报告，需 X-Internal-Token） |
| POST | `/api/agent/briefing/wind-leader/trigger` | 手动触发风口龙头 Agent 报告生成（需 X-Internal-Token，数据为空时自动 refresh 补数据） |
| POST | `/api/agent/briefing/trend-score/trigger` | 手动触发趋势股评分 Agent 报告生成（需 X-Internal-Token） |
| POST | `/api/agent/insight-report/sections` | 构建完整洞察报告章节（app-api 组装报告数据 → 纯模板构建，无 LLM；需 X-Internal-Token；返回 `{header, sections:[{heading, blocks}]}`，由 app-api 分块推 SSE） |
| GET | `/api/agent/skills` | 已注册工具列表 |
| GET | `/health` | Liveness 健康检查（始终 200，不检查依赖，K8s livenessProbe 用） |
| GET | `/health/ready` | Readiness 健康检查（检查 Redis/Node.js/LLM 连通性，失败返回 503 + degraded） |

Node.js 侧将 `/api/agent/*` 的请求反代到 Python 服务对应路径。

### Node.js 配合接口

Python 服务通过以下接口获取 A 股数据（需携带 `X-Internal-Token`）：

| 接口 | 数据源 | 说明 |
|------|--------|------|
| `GET /internal/quote/:symbol` | 腾讯行情 | 个股实时行情 |
| `GET /internal/flow/:symbol` | 新浪+Tushare | 资金流向 |
| `GET /internal/leader/:tagCode` | Tushare | 板块龙头 |
| `GET /internal/news/search/:symbol` | 财联社 | 个股新闻 |
| `GET /internal/news/latest` | 财联社 | 最新快讯（晨报用） |
| `GET /internal/news/fulltext/:id` | 财联社 | 新闻全文 |
| `GET /internal/forecast/:symbol` | 同花顺 | 盈利预测 |
| `GET /internal/wind-leaders` | 风口算法 | 风口龙头数据（Phase 5） |
| `GET /internal/monitor/:symbol` | 异动引擎 | 个股异动数据（Phase 5） |
| `GET /internal/monitor/alerts` | 异动引擎 | 预警历史（Phase 5） |
| `GET /internal/tenx/score/:symbol` | 十倍股评分 | 评分详情（Phase 5） |
| `GET /internal/tenx/top` | 十倍股评分 | 排行列表（Phase 5） |
| `GET /internal/trend/score/:symbol` | 趋势股评分 | 评分详情（4维度） |
| `GET /internal/trend/score/:symbol/detail` | 趋势股评分 | 评分展开详情（含K线、新闻等） |
| `GET /internal/trend/top` | 趋势股评分 | 排行列表 |
| `GET /internal/graph/concepts` | 知识图谱 | 产业链概念列表（Phase 5） |
| `GET /internal/graph/:concept` | 知识图谱 | 产业链图谱数据（Phase 5） |
| `GET /internal/institution-research` | 机构调研 | 共振检测结果（Phase 5） |
| `GET /internal/institution-research/history` | 机构调研 | 历史记录（Phase 5） |
| `GET /internal/insight/events?openid=&symbol=&limit=` | 洞察模块 | 自选股洞察列表（阶段 2.1 读层：涨停雷达/价格异动归因，openid 归属过滤、symbol 可选、limit 默认 50 上限 100） |
| `GET /internal/insight/events/:eventId?openid=` | 洞察模块 | 自选股洞察详情（阶段 2.1 读层：事件 + 归因结果 + 证据包；openid 归属校验无归属 404） |
| `GET /internal/insight/events/:eventId/context` | 洞察模块 | 归因上下文（事件 + LEFT JOIN 来源 + 最新证据包 evidence_package，insight_worker 消费） |
| `PATCH /internal/insight/jobs/:jobId` | 洞察模块 | 任务状态回报（insight_consumer 调用，失败 increment_attempt） |
| `POST /internal/insight/results/external` | 洞察模块 | 归因结果回写（(event_id, analysis_version) upsert，Node 侧 isSubstantiveChange 决定 pushCreated/pushUpdated） |
| `GET /internal/stock-trace/events?openid=&symbol=&limit=` | 异动溯源模块 | 个股异动溯源列表（阶段 2.2 读层：价格异动/涨停雷达归因，复用 listUserEvents；openid 必填、symbol 可选——为空返回该用户全部异动溯源、limit 默认 50 上限 100） |
| `POST /internal/briefing/generate-audio` | 火山引擎/Azure TTS | 根据 broadcast 报告生成音频并写回 audio_path |
| `POST /internal/push/market-event` | 微信+飞书推送 | 市场事件重磅推送（Python morning_agent 触发，fire-and-forget） |
| `GET /internal/calendar/events` | market_calendar_events | 事件日历查询（L1 交割日规则 + 前瞻，rhythm_master 用） |
| `POST /internal/calendar/events` | market_calendar_events | 事件日历写入（幂等 upsert） |
| `GET /internal/calendar/earnings-density` | market_calendar_events | 业绩披露密度（rhythm_master 择时用） |
| `GET /internal/fear-greed` | 聚合指标 | 恐惧贪婪指数（rhythm_master 情绪维度） |
| `GET /internal/health` | - | 轻量健康探针（供 Python `/health/ready` 探测，Phase 5） |

## 开发规范

### State-first 原则
- 所有数据通过 AgentState 流转，禁止节点间隐式传递
- 新增状态字段必须修改 `state/schema.py`

### 新增 Tool 流程
1. 在 `tools/` 对应文件中定义 `@tool` + `@safe_tool_call` 装饰的 async 函数
2. 参数必须定义类型注解和 docstring（供 LLM 理解工具用途）
3. 通过 `tools/data/data_client.py` 的 `NodeApiClient` 调用 Node.js `/internal/*` 接口
4. 在定义该 tool 的文件底部调用 `register("category", tool)` 自注册（无需编辑 registry.py）
5. 默认 `expose=True`，自动出现在 `GET /api/agent/skills`；如需隐藏，加 `expose=False`
6. 必须编写 mock 测试（正常 + 异常降级，`tests/unit/` 目录）

### 新增 Agent 流程
1. 在 `agents/workers/` 新增文件，实现 `async def run(state: AgentState) -> dict`
2. 在 `graph/builder.py` 注册节点
3. 在 `graph/routers/intent_router.py` 添加路由条件（如果需要新 intent）
4. 在该 agent 使用的 tool 文件底部调用 `register("category", tool)` 注册到对应 category（如已有工具复用现有 category，无需新增）
5. agent 内通过 `from aistock_agent.tools.registry import get_tools` + `get_tools("<category>")` 获取工具集，禁止手动 import + 拼接工具列表
6. 在 `model/llm.py` 绑定对应的工具集（quick_think / deep_think）

> **例外：定时触发型 Agent**：review / iterate agent 不经过 supervisor 路由，不注册到 `graph/builder.py`，而是由 `common/scheduler.py` 的 `_run_review_task` / `_run_iterate_task` 直接调用 `agent.run(state)`。详见 `AGENT_STANDARDS.md` 规范 3。

### 提示词管理
- 统一存放 `prompts/` 目录
- 日期等动态内容用占位符（如 `{{DATE}}`），运行时替换
- 不在代码中硬编码长提示词

### 错误处理
- Tool 失败时返回降级文本（如"数据暂不可用"），不抛异常中断图执行
- Agent 节点必须 try-catch 包裹

### 缓存规范
- 晨报结果缓存 Redis TTL=2小时，存储双层 JSON（display_report + podcast_brief + schema_version）
- 缓存 key 格式：`briefing:morning:YYYY-MM-DD`
- 读取侧兼容旧纯文本缓存（schema_version="1.0" 自动包装为双层）

### 可观测性
- 日志：`observability.logging.setup_logging()` 在应用启动前配置 structlog JSON 输出（timestamp/level/event，支持 contextvars request_id）
- 指标：`MetricsCollector` 线程安全计数器，通过 `get_metrics()` 获取 token 用量、调用次数、错误率
- 回调：`TokenUsageCallback` / `AgentTraceCallback` 挂载在 ChatOpenAI 实例上（LLM 级，on_llm_*），自动统计 token 和追踪 agent 步骤；`compile_graph()` 默认自动挂载同名回调到图级（on_chain_*），无需调用方显式传入
- LangSmith：`LANGSMITH_ENABLED=true` 时自动启用 LangChain 追踪（默认关闭，仅调试用）
- **硬约束**：可观测性通过 callback/middleware 解耦，agent 节点和工具函数零侵入（禁止在业务逻辑中直接调用 structlog）

### 关键约束
- 禁止在 Python 重复实现 A 股数据获取逻辑
- LLM 调用失败时返回降级文本，不重试
- yfinance 仅用于境外市场数据（美股/亚太/大宗/汇率）
- 晨报 Agent 必须通过 Redis 缓存，同一天不重复调用 deep_think

## 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `NODE_API_BASE_URL` | Node.js 后端地址 | `http://localhost:3000` |
| `OPENAI_API_KEY` | OpenAI API 密钥 | - |
| `OPENAI_BASE_URL` | OpenAI API 基础 URL | `https://api.openai.com/v1` |
| `QUICK_THINK_MODEL` | 快速模型名称 | `gpt-4o-mini` |
| `DEEP_THINK_MODEL` | 深度模型名称 | `gpt-4o` |
| `QUICK_THINK_TEMPERATURE` | 快速模型 temperature | `0.1` |
| `QUICK_THINK_MAX_TOKENS` | 快速模型 max_tokens | `2000` |
| `DEEP_THINK_TEMPERATURE` | 深度模型 temperature | `0.3` |
| `DEEP_THINK_MAX_TOKENS` | 深度模型 max_tokens | `4000` |
| `REDIS_URL` | Redis 连接地址 | `redis://localhost:6379/1` |
| `REDIS_MAX_CONNECTIONS` | Redis 连接池最大连接数 | `10` |
| `HTTP_TIMEOUT_SECONDS` | httpx 请求超时（秒） | `10.0` |
| `PREDICTION_CONF_CAP_SHORT` | A3 置信钳制：short 桶上限档（high=不钳制；short 恒启用） | `high` |
| `PREDICTION_CONF_CAP_MID` | A3 置信钳制：mid 桶上限档（仅当 `!= high` 时启用 mid 桶；long 桶不启用） | `high` |
| `TAVILY_API_KEY` | Tavily 搜索 API 密钥（单 key 兼容） | - |
| `TAVILY_API_KEYS` | Tavily 搜索 API 密钥池（逗号分隔，优先于单 key） | - |
| `DOUBAO_API_KEY` | Doubao 兜底搜索 API 密钥（单 key 兼容） | - |
| `DOUBAO_API_KEYS` | Doubao 兜底搜索 API 密钥池（逗号分隔） | - |
| `ANYSEARCH_API_KEY` | AnySearch 兜底搜索 API 密钥（单 key 兼容） | - |
| `ANYSEARCH_API_KEYS` | AnySearch 兜底搜索 API 密钥池（逗号分隔） | - |
| `SEARCH_ENABLED_PROVIDERS` | 启用的搜索 provider 集合（逗号分隔；只控制启停不控制顺序，链路固定 tavily→doubao→anysearch；空=默认 `tavily,doubao,anysearch`；未配 key 的 provider 惰性不注册） | 空（=默认全部） |
| `SEARCH_BUDGET_SECONDS` | 整链 fail-fast 总预算（秒），全部 provider 共用 | `10.0` |
| `INTERNAL_API_TOKEN` | 内网鉴权 Token | `change-me-in-production` |
| `CORS_ORIGINS` | CORS 允许的源列表（逗号分隔或 JSON 数组） | `*` |
| `HEALTH_CHECK_LLM` | `/health/ready` 是否探测 LLM 连通性（默认跳过避免消耗 token） | `false` |
| `LOG_LEVEL` | structlog 日志级别（DEBUG/INFO/WARNING/ERROR） | `INFO` |
| `LANGSMITH_ENABLED` | LangSmith 追踪开关 | `false` |
| `LANGSMITH_API_KEY` | LangSmith API 密钥 | - |
| `LANGSMITH_PROJECT` | LangSmith 项目名 | `aistock-agent` |
| `SCHEDULER_ENABLED` | 定时调度开关（关闭后 lifespan 不启动调度器） | `true` |
| `SCHEDULER_TIMEZONE` | 调度时区 | `Asia/Shanghai` |
| `SCHEDULER_MORNING_CRON` | 晨报生成 cron（工作日 08:50） | `50 8 * * 1-5` |
| `SCHEDULER_REVIEW_CRON` | 复盘生成 cron（工作日 15:30） | `30 15 * * 1-5` |
| `SCHEDULER_SNAPSHOT_CRON` | 快照生成 cron（工作日 15:35） | `35 15 * * 1-5` |
| `SCHEDULER_ITERATE_CRON` | 迭代分析 cron（工作日 15:40） | `40 15 * * 1-5` |
| `SCHEDULER_RHYTHM_MORNING_CRON` | 节奏大师盘前档 cron（工作日 09:00） | `0 9 * * 0-4` |
| `SCHEDULER_RHYTHM_MIDDAY_CRON` | 节奏大师午间档 cron（工作日 12:30） | `30 12 * * 0-4` |
| `SCHEDULER_RHYTHM_AFTER_CLOSE_CRON` | 节奏大师收盘基准 cron（周一至周五 16:05；周五收盘生成下周一预告，design-debate F2） | `5 16 * * 1-5` |
| `RHYTHM_VERIFICATION_ENABLED` | 节奏验证开关（回放隔离 + 校验） | `false` |
| `ATTRIBUTION_FEEDBACK_MODE` | 溯源弱反馈运行模式（`observe`=只落审计建议 / `off`=关闭；`apply` 未实现） | `observe` |
| `ATTRIBUTION_FEEDBACK_WINDOW` | 溯源弱反馈观察窗口（交易日） | `60` |
| `ATTRIBUTION_FEEDBACK_MIN_SAMPLES` / `_LOW_THRESHOLD` / `_HIGH_THRESHOLD` | 最小样本守卫 / 建议降权阈值 / 建议提级阈值 | `10` / `0.35` / `0.65` |
| `ATTRIBUTION_FEEDBACK_UNIT` | 聚合单元 key（`relation` / `relation_sector` / `sector` / `driver_type` / `driver_type_sector`） | `relation` |
| `SCHEDULER_ATTRIBUTION_FEEDBACK_CRON` | 溯源弱反馈观测 cron（工作日 16:10，晚于 16:00 到期验证与 16:05 统计） | `10 16 * * 0-4` |
| `EVENT_SCORING_LLM_ENABLED` | 事件抓取中台 LLM 精评总开关（Phase-2，默认关闭灰度开启；开启后规则评分候选 ≥3 送 quick 粗筛 + deep 精评） | `false` |
| `REVIEW_FACT_LEDGER_ENABLED` | review run 结束把 A2 evidence_ledger 落到长期事实账本（FACT）；关闭时主链路零改动 | `false` |
| `FACT_QUALITY_FRESH_HOURS` | quality 派生：captured_at 距 as_of 不超过该小时数视为新鲜 | `24` |
| `FACT_QUALITY_STALE_HOURS` | quality 派生：超过该小时数视为过期（须 ≥ fresh） | `72` |
| `JIN10_ENABLED` | 金十快讯源采集开关（外围资讯源，2026-10-16；fail-safe、仅当日、逐条日期过滤） | `true` |
| `JIN10_FLASH_URL` | 金十快讯接口地址（外部接口，默认值见代码常量） | - |
| `JIN10_APP_ID` | 金十客户端标识（外部标识，**非凭据**；值不入公开面） | - |
| `JIN10_VERSION` | 金十客户端版本标识 | `1.0.0` |
| `MARKET_EVENT_UP_THRESHOLD` | 市场事件上涨阈值（%） | `1.5` |
| `MARKET_EVENT_DOWN_THRESHOLD` | 市场事件下跌阈值（%） | `-1.5` |
| `MARKET_EVENT_MAX_PUSHES` | 每次晨报最多推送条数 | `2` |
| `DOUYIN_API_KEY` | 抖音视频转写（硅基流动 SenseVoice）API 密钥 | - |
| `FFMPEG_BINARY` | 显式指定 ffmpeg 路径（默认走 PATH 查找） | - |
| `FFPROBE_BINARY` | 显式指定 ffprobe 路径（默认走 PATH 查找） | - |

## Vibecoding 工作流

本项目使用 aistock-workflow rules 规范 AI 辅助开发流程。在 Trae IDE 中开发时，AI 自动执行 9 步流程：上下文加载→需求确认→编码→跨端同步检查→验证→文档维护→用户验收→技能缺口记录→修改记录。

详见：[aistock-workflow 规则](../.trae/rules/aistock-workflow.md)

## 部署

```bash
# Docker 构建
docker build -t aistock-agent .

# 运行
docker run -p 8080:8080 --env-file .env aistock-agent
```

## 相关项目

- [aistock-app-api](../aistock-app-api) — Node.js 后端（数据层 + HTTP 接入）
- [aistock-app-frontend](../aistock-app-frontend) — App 前端

## 迭代 Agent 自动闭环

- 模块：`src/aistock_agent/iterate/`（adapters/case_sourcers/case_pipeline/case_builder/ground_truth/replay_layer/variant_engine/evaluator/reporter/scheduler）
- 机制：历史切片（T 窗口固化）→ 数据约束标准答案（方向/板块确定性 + 驱动 LLM 仅基于切片语料，杜绝后验泄漏）→ 变体实验（目标区域补丁 + 沙盒分支）→ 归因相似度评分（方向 0.2/要素 0.5/板块 0.3，重归一化）+ iterated.json 去重
- 部署：服务器 worktree 沙盒 `/home/aistock/iterate-sandbox`（experiment-iterate 分支），主目录 master 只 pull 不 push
- 触发：交易日 16:30 产片 + 17:00 消费/报告（`ITERATE_ENABLED=true`）或 `python -m aistock_agent.iterate.run_case <agent_id> <case_id>`
- 产片源（`iterate/case_sourcers.py` 注册表，清单封闭）：`market_close_snapshot`（review 收盘快照）；`event_store_scan`（event_analyst 主源，逐日读事件库 `load_event_scrape` + `is_major_event` 过滤，2026-08-14 四期 Task 1）+ `telegraph_keyword_scan`（后备，30 天电报关键词重大事件）
- GT 消费（四期 Task 3，2026-08-14）：`generate_data_constrained_gt` 读 `case.meta.direction_hint`（事件库事件方向）注入 `source_notes` + 驱动语料增强（`gt_version` 2）；GT `direction` 仍为快照市场方向，不被事件方向覆盖（evaluator 计分语义不变）
- 接入新 agent：在 `iterate/adapters.py` 注册一条 `IterableAgentAdapter`（二期起须同时声明非空 `case_sources` 产片源，Task 1，2026-08-14）即可
