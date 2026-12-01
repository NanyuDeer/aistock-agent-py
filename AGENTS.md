# AGENTS.md - aistock-agent-py

> 本文档是 AI Agent 的入口地图，开发时 AI 必读。
>
> **新增 Agent / Tool 时必读**：[AGENT_STANDARDS.md](./AGENT_STANDARDS.md) — 覆盖 8 个核心
> 开发规范（State-first / Tool / Agent / 提示词 / 错误处理 / 双模型 / 缓存 / 测试）+ 4 个补充
> 规范（可观测性 / API / 配置 / 代码风格）+ 目录结构与常用命令速查。本文件不重复其内容，
> 仅保留入口地图、目录结构速览与异常降级规范。

## 开发智能体行为规范（跨工具通用，最高优先）

> 本规范约束所有开发智能体（Trae Work / WorkBuddy / Codex 等），工具配置各异，但以本文件为唯一事实源。完整规划见本仓库 `docs/planning/2026-12-01-架构可观测与开发规范规划.md`。

### 流程铁律（spec-driven：先画图再动手）

1. **spec 触发门槛**：大任务（新页面/跨模块/跨仓库/新功能/改契约）写完整 spec（目标+阶段+验收+依赖+红线）→ 人审 → 拆 plan → 逐 phase 执行；中任务（新组件/接口/单模块重构/涉及≥3文件或跨层）写轻量 spec（目标+验收+影响面）→ 人审；小任务（改文案/配置/单文件 bug）免 spec，做完说明。判定：≥3 文件 或 跨层 或 改契约/flag → 至少按中任务。
2. **spec 必须人审**：中/大任务的 spec 写完须人工 review 通过后才能进入 plan/编码。禁止跳过 spec 直接编码；禁止「分析完直接给最容易实现的改动」。
3. **一次只改一个维度**：prompt / 工具集 / 预算 / 循环策略 / 契约 分开改，一次一个可归因维度。

### 改动影响矩阵（牵一发同步动哪里）

按变更类型的必查项：
- 改契约 → contracts + registry.lock 重生成 + TS 类型 + 消费端 + 回放 fixture + 版本号
- 改数据源 → data_client + 上游 app-api 接口 + 降级 + 缓存 key + 时间口径
- 改 flag → config + 回放是否受影响 + 灰度 + env.example
- 改接口/路由 → app-api internal/public + data_client + 前端 api 模块 + 本文件接口表
- 改前端组件 → 组件库优先 + 两端(app-frontend/frontend)是否同步 + Design Token
- 改 DB 迁移 → 脚本 + owner 权限 + 回滚 + 两侧读写
- 移动文件/改层归属 → import 路径 + 分层适应度测试 + 目录树 + 红区守卫

### 强制人审清单

以下改动必须人工 review 后才能合并：认证鉴权(JWT/登录) / DB 迁移·改表·删数据 / 红区契约 / 删除类改动 / 生产配置(.env.production·pm2·deploy) / 支付·PII·隐私 / 跨仓库契约变更。

### 验证与完成

- 每个 phase 结束先跑验证再进入下一个；声称「完成/通过/修复」前必须贴真实命令输出或 CI 绿，禁止「我这边通过」。
- 禁止删除/跳过/放宽测试来变绿。小任务用 git diff 作证；中/大任务跑 tsc/pytest/lint。

### 机器门禁 vs 提示词

- 机器硬卡（绕不过）：红区无 packet 拒绝、lint/type/test 必过、secret 扫描、禁 `git add .`、PR 必贴验证输出、`verify_change_scope` 超 allowlist 拒绝。
- 提示词规范（靠人审，不硬卡）：spec 流程、优先级、大白话总结、遇阻决策；不能机器卡的靠模板+检查清单兜底。

### 优先级与遇阻

- 优先级：P0 阻断故障 > P1 证据/正确性 > P2 体验 > P3 技术债；一个 PR 只做一件事。
- 遇阻：停下 + 报告 + 给选项；禁止自行降级/绕过/反复硬跑同一失败；拿不到证据标「未核实」。

### 依赖规则

新增第三方依赖需人批准 + 锁版本 + 记录用途；优先用已有；不引不审计的包。

### 分支与合并

feature 分支开发；合并前 CI 绿 + 至少 1 人 review；敏感改动走「强制人审清单」。

### 收尾总结五段式

每次任务收尾用大白话 + 打比方讲清：做了什么 / 为什么 / 影响哪层 / 打个比方 / 待你确认的。

### 反模式（禁止）

- 禁止猜：拿不到代码/数据证据就标「未核实」，不编造。
- 禁止降级目标：实现与目标冲突时改架构，不改目标。
- 禁止堆砌字段行话而不解释；必须让人看得懂在做什么。

## 项目概述

AiStock Agent 推理服务，基于 Python FastAPI + LangGraph，负责多 Agent 编排和深度推理。Node.js 后端（aistock-app-api）负责数据层和 HTTP 接入，本服务专注推理。

## 产品最终目标（先于架构）

**让系统像一个资深分析师那样思考**：提前收集新闻与数据，分析过程中发现缺口时主动搜索关键词、拿到答案，再继续分析或矫正思路。检索是贯穿分析的可迭代动作。

- 权威全文与 AI 工作纪律：`docs/brain-v4/north-star.md`
- 改代码前先核实真实行为（探针 / 测试 / 日志 / 真实 run），禁止用「架构上应该是这样」当事实
- 现有架构若阻碍目标行为，改架构；不得把目标降级成架构能做到的样子

## 产品功能 → Agent 映射

| 产品功能 | Agent 文件 | 模型 | 优先级 |
|---------|-----------|------|--------|
| 意图路由 | agents/supervisor/node.py | quick_think | P0 |
| 早点听/晨报 | agents/workers/morning.py | deep_think | P0 |
| 个股分析 | agents/workers/stock.py | deep_think | P0 |
| 板块分析 | agents/workers/sector.py | deep_think | P0 |
| 事件传导链 | agents/workers/event.py | deep_think | P0 |
| 长线风口/风口龙头 | workers/wind_leader.py | deep_think | P0（报告区分短线/长线风口） |
| 异动提醒/持仓监控 | workers/alert.py | deep_think | P1 |
| 节奏大师 | agents/workers/rhythm_master.py | deep_think | P1 |
| 个股异动溯源 | agents/workers/stock_trace.py | deep_think | P0 |
| 机构调研热门股 | workers/hot_burst.py | deep_think | P1 |
| 播报生成 | workers/broadcast.py | deep_think | P0（核心特色） |
| 交易复盘/大盘溯源 | workers/review.py | deep_think | P2 |
| 统一事件抓取中台 | domain/event/event_scraper.py（非 LLM Agent，pipeline：采集→规则评分→LLM 精评→归一化→筛选→入库→传导；Phase-2 LLM 精评 2026-08-13，默认关闭灰度开启；Phase-3 事件传导过滤 2026-08-25：event_scope=STOCK 事件跳过事件传导，不执行 event_agent，UNKNOWN 放行；Phase-4 纯个股事件过滤 2026-08-25：Call1 事件传导价值判断 is_stock_only/transmission_needed，纯个股事件在 Agent 内立即终止（不执行图谱查询/Call2-5、不落库、不进 GI、不进传导前端），字段缺失默认放行；L3 前瞻 2026-08-30：采集层前瞻查询走 `/internal/calendar/events` 事件日历，含 earnings-density；**Phase-5 外围资讯标记 2026-10-16**：采集层新增金十快讯源（fail-safe、仅当日、逐条日期过滤）；`event_scope` 由 STOCK/UNKNOWN 扩为 STOCK/MARKET/UNKNOWN（单一裁决 `resolve_event_scope`），新增 `event_origin` 三键（单一真源 `derive_event_origin`）；评分口径收敛到 `event_scoring`（`apply_source_score`，peripheral 恒 neutral）；外围资讯（MARKET+peripheral）在 `_trigger_conduction` 跳过事件传导/GI（reason=peripheral_event），但保留在事件库；大盘归因链 root 增 `peripheral_events` 通道、children 匹配池则剔除外围。**已知边界**：晨报兜底重放与手动触发两条旁路未做外围门控，列入下批待办） | 无（代码管线） | P0（中台底座） |
| 十倍股评分 | workers/tenx.py（Phase 5+） | deep_think | P2 |
| 趋势股评分 | workers/trend_score.py | deep_think | P2 |
| 业绩预测 | workers/forecast.py（Phase 5+） | quick_think | 后续 |
| 兜底对话 | agents/general/node.py | quick_think | P0 |

> **命名澄清（2026-08-02 大盘溯源改进）**：`review_agent` 实际承担大盘溯源归因职责（输出 `MarketTraceResult` 4 候选 × 6 阶段链），前端"大盘溯源"页面读它的报告。晚报用的是 `broadcast_agent`，不要混淆。
>
> 各功能的历史演进（节奏大师三时点/仓位封顶/Event Entity/事件去重/链式溯源/条件点亮等批次记录）已下沉到 `docs/history/agent-py-历史变更记录.md`。

## 核心架构

### Graph 拓扑

```
START → supervisor(quick_think, 意图路由)
  ├── intent="morning"       → morning_agent（deep_think）
  ├── intent="stock"         → stock_analyst（deep_think）
  ├── intent="sector"        → sector_analyst（deep_think）
  ├── intent="event"         → event_analyst（deep_think, v3模块化）
  ├── intent="wind_leader"   → wind_leader_agent（deep_think）
  ├── intent="hot_burst"     → hot_burst_agent（deep_think）
  ├── intent="alert"         → alert_agent（deep_think）
  ├── intent="broadcast"     → broadcast_agent（deep_think）
  ├── intent="trend_score"   → trend_score_agent（deep_think）
  ├── intent="general"       → general_agent（quick_think）
  └── [user触发, 未匹配 specialist intent] → general_agent（quick_think 兜底）
        │
        ▼
       END

定时链路（APScheduler, 非LangGraph图内边）：
  07:00 impact_sectors_precompute（未来事件影响板块预计算，2026-09-24：calendar + scheduled/upcoming + impact_sectors 列为空的事件，`semantic_match_industries`（KG 行业向量，阈值 0.7）对 title+summary 匹配 Top3 写回 POST /internal/event-entities；宏观事件无可靠行业保持 [] 不 LLM 强猜；排在 app-api Calendar 物化 cron（06:40）之后，时间线 impactSectors 兜底数据源）
  08:45 event_scrape_daily（盘前全量，2026-08-13 起由 07:30 调整，紧邻晨报）+ 10:00-14:00 每小时 event_scrape_intraday（含 12:00 午间档，2026-08-13 恢复）+ 15:05 event_scrape_close（收盘全天汇总，复盘/播报消费）（统一事件抓取中台，入库有新增（added>0）后触发事件传导，Task 5；早间刷新档与盘前档合并，2026-08-13）
  08:30/12:00/18:00/22:00 event_scrape_non_trading（**非交易日**档，2026-10-14：cron `30 8,12,18,22 * * *`；反向守卫——交易日跳过（`non_trading_event_scrape_skipped_trading_day`）、非交易日执行 `run_event_scrape("intraday", allow_latest_fallback=False)`，禁用跨日 `/internal/news/latest` 兜底防上一交易日消息重入；交易日 Job 守卫与行为完全不变，二者互斥）
  08:50 morning_agent（读事件库优先、缺库自主检索；（事件库为空 或 无当日传导报告）且未被中台标记时降级兜底触发传导，I4/H7，2026-08-12 起）
  09:00 morning(缓存)→wind_leader→hot_burst→trend_score→broadcast（串行，写DB+双人语音播报, 9:10前端可见）
  12:05 midday_briefing（盘中报「上午盘面回顾+午后前瞻」仅大盘：晨报结论+新闻+外盘+搜索组装式，quick_think（H4），get_tools("morning")（H6），report_type="midday" 存档不推送（H1），_midday_llm_semaphore=Semaphore(1) 调盘中自身 AI 段（H3，2026-08-24）；午后前瞻输出 opportunities 关键词（4-5 个 ≤8字）+ risks 短词（schema 2.1）
  12:15 midday_broadcast（午报双人播报音频：读已落库 midday → deep_think 生成 host+analyst 对话 → app-api /internal/midday/generate-audio 合成 MP3 → audio_path 回填同一份 midday 报告 content.audio_path，方案 A 不产独立广播报告、不混入 morning/broadcast_morning，2026-08-24）
  15:30 review_quick（quick 快照链路，不发 review_done）→ 15:35 snapshot_builder → 15:40 iterate_agent（复盘流水线, 文件I/O传递）；事件驱动 quick 链路 snapshot(quick) 完成后直接触发 broadcast（晚间双人播报，brief_evening 只聚合 review 报告不依赖 iterate，2026-08-16 修复）
  16:05 rhythm_master_after_close（收盘基准：生成次日节奏基准，事件驱动；早于 sentiment_temp 17:00，故当日温度次日才进入序列；cron 周一至周五 `5 16 * * 1-5`，周五收盘生成下周一预告——design-debate F2 修复原 0-4 空窗导致的"周一 after_close 缺失"）
  16:10 attribution_feedback（溯源弱反馈观测层，Task 7.1 / spec §13.3：聚合链上溯源信号 × 预判验证结果 → 建议降权/提级/观望 → 上报审计表；**默认 `attribution_feedback_mode=observe`，只落建议、不改写溯源判定与预判、不应用权重**；`off` 可运维关闭；置于 16:00 prediction_validate 与 16:05 prediction_stats 之后。**背离报告（2026-09-18 补）**：`scripts/attribution_feedback.py` 输出第二段「溯源背离报告」（`divergence_entries` 口径 + `render_divergence_report`）——只列样本充分且命中率越阈值的单元（降权侧优先 → 背离强度 → 样本量 → unit_key），观望/样本不足只计数；含样本数与板块抽样，**只读审计产物，不改变溯源权重**；看"某板块"维度条目用 `--unit sector`）
  17:00 sentiment_temp（短线情绪温度计算，close-snapshot 未就绪时 10/20 分钟重试共 3 次，落盘 docs/agent-outputs/sentiment，次日晨报/节奏卡引用；cron `0 17 * * 0-4`）
  次日 09:00 rhythm_master_morning（当日节奏 morning 档，事件驱动增量，主档位沿用收盘基准）
  12:30 rhythm_master_midday（当日节奏 midday 档，事件驱动增量，主档位沿用收盘基准）
  18:30 review_full（full 完成后 status=="ok" 发布 review_done{report_date,trace_id}，幂等 event_id=review_done_{date}_{trace_id}）→ 两个独立消费组同频道：prediction_chain 的 PredictionConsumer → predict_from_trace 落 prediction_records（大盘溯源后接预测独立模块，2026-08-14）；sector_chain 的 SectorTraceConsumer → 提取主因板块 → **逐板块并行** run_sector_trace（`persist_report=False`，不自写报告）→ gather 后 `save_sector_trace_report` **一次**写 report_type="sector_trace" 当天报告（Spec D 板块溯源，2026-09-02；`display_report.sectors` = 当天全部已溯源板块，缺省单板块自写路径不变；2026-09-18 写入收敛：修同日多板块同键 upsert 互相覆盖、报告层只剩 1 个板块）；2026-09-03 组长裁决 20:30→18:30）
  19:30 sector_wind_prediction（每日长线风口板块批量预判，板块四环 spec §6.3）：对 leaders 页 hot-sectors 双榜并集（≤16 且 cycle != 'none'）逐板块 predict_sector 落 source_type="sector_prediction"（list_predictions 幂等跳过 + 当日 sector_trace 主因板块 ts_code 排除；排 18:30 review_full 之后执行保证主因排除准确；2026-09-03 组长裁决 21:30→19:30）
  旧串行链路（quick_snapshot_enabled=false）：_run_evening_chain_task 调 review.run()，成功持久化后同样补发 review_done（双保险）；无 EventBus 时显式告警 review_done_skipped_no_event_bus（断链不静默）
```

### 多专家 Agent 协作体系（参考涨乐AI）

```
用户请求（如"早点听"、"异动提醒播报"）
       │
       ▼
   supervisor（意图理解与任务调度）
       │
       ├──→ morning_agent：宏观分析（避险需求、利率、政策等）
       │      └──→ major_events → event_analyst（并行传导分析）
       │
       ├──→ wind_leader_agent：长线风口与龙头筛选
       │
       ├──→ alert_agent：异动识别与风险监控
       │
       ├──→ hot_burst_agent：机构调研共振检测
       │
       ├──→ event_analyst：事件传导链路分析（v3模块化+双层输出）
       │
       ├──→ stock_analyst：个股深度分析
       │
       └──→ broadcast_agent：播报生成
              │
              ├──→ 输出双人对话格式（AI分析师 + AI主持人）
              └──→ Node.js TTS 语音合成 + 前端播报播放
```

### 数据流

- Python 通过 `tools/data/data_client.py`（httpx）回调 Node.js `/internal/*` 获取 A 股数据
- 境外市场数据（yfinance）和全网搜索（Tavily 主源 + Doubao / AnySearch 兜底的多供应商 failover）在 Python 侧直接调用
- **禁止在 Python 重复实现 A 股数据获取逻辑**

### 搜索多供应商 failover 配置（2026-08-18）

- **链路顺序由配置决定（2026-08-24）**：`SEARCH_ENABLED_PROVIDERS` 同时控制启停与顺序（`_build_providers` 按配置顺序建链）；空值=默认 `tavily,doubao,anysearch`。生产配 `anysearch,tavily,doubao` 使 anysearch 优先（日 1000 次额度充足），tavily/doubao 兜底
- **惰性注册**：未配置 key 的 provider 不注册进链路（如只配 Tavily key 则仅注册 tavily），全部未配时保底注册 Tavily 主源
- **key 池**：`TAVILY_API_KEYS` / `DOUBAO_API_KEYS` / `ANYSEARCH_API_KEYS`（逗号分隔多成员共享额度），兼容单 key `*_API_KEY`；单 provider 多 key 用 `services/key_pool.py::KeyPool` 轮换 + 熔断（401/429 固定窗口冷却）
- **fail-fast 预算**：`SEARCH_BUDGET_SECONDS`（默认 10.0s）为整链总预算，超时即返回当前错误集（`budget_exhausted`）
- **工具输出契约**：`tavily_finance_search` 返回 `- {title}\n  {content[:200]}...\n  来源: {url}` 逐字节稳定（`tests/unit/test_search_contract.py` 回归锁定）；`TavilyService.search` 返回 `{"results", "provider", "outcome"}`（加性键，只读 title/content/url 的消费端零破坏）
- **发布时间（PIT）能力（2026-12-01，PR #189）**：Tavily 用 `published_date` + 服务端 `end_date`/`filter_by_published_date` 过滤；anysearch 官方 general 搜索无结构化时间字段/无时间过滤，改为解析结果 `content` 末尾的 `date:` 元数据（`Oct 12, 2026` / `5 days ago`；只到天取上海当日 23:59:59 上界），解析不到为 None、由严格 PIT 账本剔除；doubao 无该能力，带 as-of 窗口的检索会被能力路由跳过。review 研究循环的 PIT 检索因此在 Tavily 故障时可落到 anysearch（官方 `finance.news` 支持 `date_range` 但 2026-12-01 实测 503，未采用）。

### 双模型策略

- `quick_think`（gpt-4o-mini）：意图分类、兜底对话、异动识别、业绩预测
- `deep_think`（gpt-4o）：晨报分析、个股/风口/事件/十倍股/播报深度分析

### CHAT QA 历史迭代（已下沉）

> CHAT QA（chat 子图）2026-08-01 ~ 2026-08-15 的 20+ 次迭代（追问面板契约、market_snapshot 降级、qa_router 增强、深度升级 P1、落库多轮 P2、P3-fix / P3-fix-2、P4、P5、P7+P8、P9 纠错否定、P5-fix、P10/P11、douyin、断点续传、打断停止、Phase 3、问题 18、Phase 4-1/4-2/4-3、Phase 5、批次 1/2、问题 20）已下沉到 `docs/history/agent-py-CHAT-QA-历史迭代.md` 供追溯。现行 CHAT QA 行为以本文件「核心架构」与「开发规范」为准。

### AI 异动解读（已下沉）

> alert「思考过程流式 + 速览/详情并行」的 2026-09-30 迭代细节已下沉到 `docs/history/agent-py-历史变更记录.md`。alert 现状概述见「产品功能 → Agent 映射」。

## 目录结构

> 六层架构（L1 交互 / L2 编排 / L3 工具 / L4 记忆 / L5 模型 / L6 离线调优）。`services/`、`state/`、`brain_v4/` 已于 2026-11-27 迁移删除。

```
src/aistock_agent/            # 六层组织
├── main.py                   # FastAPI 入口
├── config.py                 # pydantic-settings 配置（含全部 feature flag）
├── constants.py              # SSE 事件类型 / intent 集合 / 错误码
│
├── api/                      # L1：HTTP/WS 接入、触发、健康探针
│   ├── routes.py / ws.py / deps.py / middleware.py / tasks.py / chat_task_manager.py
├── consumers/                # L1：Redis Stream 消费进程（stock_trace / insight）
├── agents/general/           # L1：兜底/科普对话（chat.py / node.py）
├── projection/               # L1：投影（long_form/card/notification/briefing/midday/event/…）
│
├── graph/                    # L2：LangGraph 图（builder / chat_builder / nodes / routers）
├── agents/supervisor/        # L2：意图路由（quick_think 分类）
├── agents/workers/           # L2：16 个 worker（morning/midday/review/event/stock/…）
├── agents/registry.py        # L2：worker 注册 + intents 路由
├── agents/task_runner.py     # L2：定时任务直调外壳
├── research/                 # L2：研究内核（on_demand_search/gap_loop/debate_gate/local_revision/judgment_writer/… + kernel/controller/collaboration/contracts/methods）
├── domain/                   # L2：领域业务（attribution/briefing/event/insight/market/prediction/rhythm/sector/stock + jobs.py）
├── skills/                   # L2：CHAT QA 能力（registry + 17 手写 skill）
├── prompts/                  # L2：提示词资产（workers/supervisor/general/chat/methods）
│
├── tools/                    # L3：@tool 函数 + policy/registry/data_guard
│   └── data/                 # L3：数据客户端（data_client/tavily/search/k_band/…）
│
├── memory/                   # L4：记忆与知识
│   ├── state/                #   AgentState / QuestionState
│   ├── cache/                #   cache / report_cache / search_cache / redis_pool
│   ├── facts.py              #   FACT 长期事实账本
│   └── checkpointer.py       #   LangGraph 检查点（memory/sqlite/redis）
│
├── model/                    # L5：llm.py（quick/deep 工厂）+ token_usage.py（chat 计费）
│
├── iterate/                  # L6：迭代闭环（回放/A-B/方法学习）
├── verification/             # L6：到期验证（prediction_validator/…）
│   # research/verification 与 research/methods 亦属 L6（离线调优）
│
├── schemas/                  # 横切：对外 Pydantic 数据模型
├── common/                   # 横切：archiver/http_client/key_pool/mail_sender/scheduler 等
├── trace/                    # 横切：溯源共享推理核心（chain.py 6 阶段枚举）
├── utils/                    # 横切：sse/parser/message/date 等
├── observability/            # 横切：logging/metrics/callback/langfuse_tracing
├── errors/                   # 横切：异常体系
└── data/                     # 横切：种子数据（json）
```
## 开发规范

### 文档存放与归档（2026-12-01）
- **唯一入口**：写任何说明/方案/审计前，先看 `docs/00-文档地图.md`；新增主题必须登记，禁止在 `docs/` 根目录新建散文件。
- **目录约定**：
  - 架构/规范/审计 → `docs/architecture/`（审计进 `audit/`）
  - 产品 PRD/设计/体验 → `docs/product/`
  - 部署/发版 → `docs/ops/`
  - 规划/本地笔记 → `docs/planning/`
  - 历史记录 → `docs/history/`
  - 过期归档 → `docs/archive/YYYY-MM/`
  - 执行包 → `docs/superpowers/plans/`（红区 packet 仍放 `docs/brain-v4/packets/`）
- **生成物不手改**：`docs/架构清单/*`、`docs/统一报告对比评测台.html`、`docs/architecture/batch-flows.md` 由脚本生成；改 cron/channel/trigger 后运行 `python scripts/batch_flows.py validate`。
- **交付说明**：AI 产出文档时必须说明落位；若目标目录不存在，先在文档地图登记再建，不得直接丢到 `docs/` 根目录。

### 接入新架构（worker 开发入口，2026-12-01）
- 开发 agent 只读 `docs/architecture/worker-integration-entry.md`，按其中流程先出 Execution Packet，不要读整个仓库。
- 档位/契约/ID/flag/manifest 的权威定义在团队接入规范 §11.0 / §5.6 / §5.7 / §6.3 / §7.2；状态只看 `docs/architecture/integration-status.md`。
- **prompt 里不要重复规范细节**：只指定 worker 和档位（缺省按 §11.0），细节由入口文档承担。
- 红区改动（`research/`、`graph/`）必须另开平台 Packet；先 Packet 后 TDD。

### Langfuse 观测（2026-12-01，默认关闭）
- **定位**：第三套计量，只做 trace / token / 时段归因；**不替代** `research/token_meter`（review 预算）与 `model/token_usage`（chat 计费），二者逻辑零改动。
- **开关**：`.env.production` 设 `LANGFUSE_ENABLED=true` + `LANGFUSE_HOST/PUBLIC_KEY/SECRET_KEY`；缺 key 自动降级关闭并告警一次（不打断业务）。
- **归因维度**：`feature_id`（review/morning/midday/chat/rhythm…）、`run_id`（Langfuse session）、`profile`、`as_of`。
- **打点位置**：调度统一入口 `domain/jobs._run_agent`；chat WS 两个 producer；HTTP 中间件按路径映射 feature（`/admin/trigger/review*` → review 等）；review 研究 agent 经 `token_meter.meter_config()` 叠加 handler（显式 config 会覆盖 ContextVar）。
- **部署**：`deploy/langfuse/docker-compose.yml`（v3 全栈：web/worker/clickhouse/pg/redis/minio，仅绑 `127.0.0.1:3020`）；密钥只在服务器 `deploy/langfuse/.env`，仓库只留 `.env.example`。
- **成本口径**：token 数准确；金额列需在 Langfuse 配置模型价格后才有值，未配置时为 0（不得当成真实成本）。

> 完整规范见 [AGENT_STANDARDS.md](./AGENT_STANDARDS.md)。以下为速览，新增 Agent / Tool
> 时以 AGENT_STANDARDS.md 为准。

### State-first 原则
- 所有数据通过 AgentState 流转，禁止节点间隐式传递
- 新增状态字段必须修改 `memory/state/schema.py`

### 新增 Tool 流程
1. 在 `tools/` 对应文件中定义 `@tool` + `@safe_tool_call` 装饰的 async 函数
2. 参数必须定义类型注解和 docstring（供 LLM 理解工具用途）
3. 通过 `tools/data/data_client.py` 的 `NodeApiClient` 调用 Node.js `/internal/*` 接口
4. 在文件底部调用 `tools/registry.py` 的 `register(category, tool, capabilities=...)` 自注册到对应 category（如 `morning`/`stock`/`event`），能力标签取自 `CAPABILITIES`
5. 必须编写 mock 测试（正常 + 异常降级，`tests/unit/` 目录）

### 新增 Agent 流程
1. 在 `agents/workers/` 新增文件，实现 `async def run(state: AgentState) -> dict`
2. 在 `graph/builder.py` 注册节点
3. 在 `graph/routers/intent_router.py` 添加路由条件（如果需要新 intent）
4. 在 `model/llm.py` 绑定对应的工具集（quick_think / deep_think）

### 提示词管理
- 统一存放 `prompts/` 目录
- 日期等动态内容用占位符（如 `{{DATE}}`），运行时替换
- 不在代码中硬编码长提示词

### 错误处理
- Tool 失败时返回降级文本（如"数据暂不可用"），不抛异常中断图执行
- Agent 节点必须 try-catch 包裹

### 缓存规范
- 晨报结果缓存 Redis TTL=2小时
- 缓存 key 格式：`briefing:morning:YYYY-MM-DD`

## Node.js 侧配合接口

Python 服务通过以下内部接口获取 A 股数据（需携带内部访问令牌）：

| 接口 | 数据源 | 说明 |
|------|--------|------|
| `GET /internal/quote/:symbol` | 腾讯行情 | 个股实时行情 |
| `GET /internal/flow/:symbol` | 新浪+Tushare | 资金流向 |
| `GET /internal/leader/:tagCode` | Tushare | 板块龙头 |
| `GET /internal/news/search/:symbol` | 财联社 | 个股新闻 |
| `GET /internal/news/fulltext/:id` | 财联社 | 新闻全文 |
| `GET /internal/forecast/:symbol` | 同花顺 | 盈利预测 |
| `GET /internal/wind-leaders` | 风口算法 | 风口龙头数据 |
| `GET /internal/monitor/:symbol` | 异动引擎 | 个股异动数据 |
| `GET /internal/monitor/alerts` | 异动引擎 | 预警历史（支持 `dateFrom=YYYY-MM-DDT00:00:00+08:00`，按 `published_at >= dateFrom` 窗口过滤，`days` 参数已弃用） |
| `GET /internal/tenx/score/:symbol` | 十倍股评分 | 评分详情 |
| `GET /internal/tenx/top` | 十倍股评分 | 排行列表 |
| `GET /internal/trend/score/:symbol` | 趋势股评分 | 评分详情（4维度） |
| `GET /internal/trend/score/:symbol/detail` | 趋势股评分 | 评分展开详情（含K线、新闻等） |
| `GET /internal/trend/top` | 趋势股评分 | 排行列表 |
| `GET /internal/graph/concepts` | 知识图谱 | 产业链概念列表 |
| `GET /internal/graph/:concept` | 知识图谱 | 产业链图谱数据 |
| `GET /internal/institution-research` | 机构调研热门股 | 共振检测结果 |
| `GET /internal/institution-research/history` | 机构调研热门股 | 历史记录 |
| `GET /internal/insight/events?openid=&symbol=&limit=` | 洞察模块 | 自选股洞察列表（阶段 2.1 读层：涨停雷达/价格异动归因结果，仅登录用户自选股命中事件；openid 必填、symbol 可选、limit 默认 50 上限 100） |
| `GET /internal/insight/events/:eventId?openid=` | 洞察模块 | 自选股洞察详情（阶段 2.1 读层：事件 + 归因结果 + 最新证据包；openid 归属校验，无归属 404） |
| `GET /internal/insight/events/:eventId/context` | 洞察模块 | 归因上下文（事件 + LEFT JOIN 来源 + 最新证据包 evidence_package） |
| `PATCH /internal/insight/jobs/:jobId` | 洞察模块 | 任务状态回报（insight_consumer 调用，失败时 increment_attempt） |
| `POST /internal/insight/results/external` | 洞察模块 | 归因结果回写（(event_id, analysis_version) upsert，Node 侧 isSubstantiveChange 决定是否 pushUpdated） |
| `GET /internal/stock-trace/events?openid=&symbol=&limit=` | 异动溯源模块 | 个股异动溯源列表（阶段 2.2 读层：价格异动/涨停雷达归因结果，复用 `listUserEvents`；openid 必填、symbol 可选——为空返回该用户全部异动溯源、limit 默认 50 上限 100） |
| `POST /internal/briefing/generate-audio` | 火山引擎/Azure TTS | 根据 broadcast 报告生成音频并写回 audio_path |
| `POST /internal/midday/generate-audio` | 火山引擎/Azure TTS | 午报音频（方案 A）：根据请求体 `{date, dialogue}` 合成 MP3 并回填同一份 midday 报告 `content.audio_path` |
| `GET /internal/market/quick-snapshot` | 腾讯+Tushare | 15:30 后简版收盘快照；**非交易日 409** → market_snapshot skill 自动回退 last-close |
| `GET /internal/market/sectors` | 腾讯 | 盘内板块快照（indexes/breadth/gainers/losers/availability，绕开 15:30 门禁），午间报机会/风险候选源（data_client `get_intraday_sectors`；2026-09-04 解绑 H6）。**`include_breadth=false` 可关闭全市场宽度**（逐股批量实测 ~31.7s），V4 早午晚报只消费 indexes/gainers/losers 时使用 |
| `GET /internal/market/close-snapshot` | Tushare | 当日完整收盘快照（15:30 门禁 + 交易日/完整性校验） |
| `GET /internal/market/last-close-snapshot` | Tushare | **严格早于今天的最近交易日**快照（数据缺失则 409） |
| `POST /internal/predictions` | prediction_records | 预测记录落库（大盘溯源预测；source_type/source_id/schema_version/prediction/due_dates；支持可选 status='pending'\|'skipped' 与 skip_reason——skip_reason 存 prediction 对象内） |
| `GET /internal/predictions?status=pending` | prediction_records | 读取全部 pending 预测（到期验证扫描）；支持可选 `source_id`（如 `review:2026-08-14`）过滤 |
| `PUT /internal/predictions/:id/verification` | prediction_records | 回写单档位验证结果（horizon/result/actual/reason → 全档位覆盖自动置 verified） |
| `POST /internal/predictions/regenerate` | prediction_records | **按需/补偿预测代理**：仅限当日（trade_date===上海今日）+ Redis 限流（每 date 每小时 ≤3）+ 已验证拒覆盖 409 + 90s 超时，转发 Python `POST /api/agent/internal/predictions/from-trace`（body {trade_date, trace_id}） |
| `POST /api/agent/internal/predictions/from-stock-info` | prediction_records | **agent-py 端点（app-api 转发调用，P2 个股情报入环）**：body `{symbol, stock_name, published_date, ai_impact, ai_horizon, ai_summary, url}`（`extra="forbid"`）→ 确定性映射（不调 LLM；`conditions` 空 / `horizons` 1 档 / `prediction_status=hypothesis`）→ 复用 `_compute_due_dates` 补 `due_dates` → 落 `prediction_records`（`source_type='stock_info'`、`source_id=stock_info:{symbol}:{published_date}`）；响应 `{status, reason_code, reason, record}`（`saved`/`skipped`；`reason_code ∈ {saved, below_threshold, invalid_input, unmapped_value}`，app-api 仅对 `below_threshold` 静默、其余告警）；状态码 403（内部令牌）/422（body 校验）/409（同 source_id 已验证拒覆盖）/502（**落库失败：`save_prediction` 返回 `None`；或按 source_id 查询失败——`list_predictions_strict` fail-closed，不覆盖已 verified 记录**） |
| `GET /internal/ths/index-map` | Tushare 同花顺 | 板块名→885/886 全表（Node 进程缓存 6h TTL；**M2 板块验证**） |
| `GET /internal/ths/resolve?name=` | Tushare 同花顺 | 板块名三级匹配（归一化精确 → 双向包含 → `{ts_code,name}` 或 null；**M2 板块验证**） |
| `GET /internal/ths/:code/daily?start=&end=` | Tushare 同花顺 | 板块区间日 K（rows 升序，键 `trade_date`/`pct_chg`，None 保行为 null；**M2 板块验证**） |
| `GET /internal/index/:code/kline?days=&start_date=&end_date=` | Tushare | 指数日 K（**M2 起支持可选区间参数**：start_date/end_date 存在时按区间过滤，days 忽略；缺省时 days 语义不变——H9 向后兼容；**2026-09-05 起返回行加性含 `vol`（手）/`amount`（千元）**，rhythm_master 消费时按 1e-5 折算亿元） |
| `GET /internal/stocks/basic` | stocks 表 | 全量 A 股基础信息（symbol/name/industry），内存 6h 缓存；供 stock_basic_index 构建股票名称索引（最长匹配优先），支持 company_event_rule 实体匹配；接口失败降级空索引 |
| `GET /internal/calendar/events` | market_calendar_events | 事件日历查询（L1 交割日规则 + 前瞻，rhythm_master 用；data_client `get_calendar_events`） |
| `POST /internal/calendar/events` | market_calendar_events | 事件日历写入（幂等 upsert；data_client `post_calendar_event`） |
| `GET /internal/calendar/earnings-density` | market_calendar_events | 业绩披露密度（rhythm_master 择时用） |
| `GET /internal/fear-greed` | 聚合指标 | 恐惧贪婪指数（rhythm_master 情绪维度；data_client `get_fear_greed`） |
| `GET /internal/analysis-reports/:type/:date/:slot` | agent_analysis_reports | 节奏大师报告读取（`rhythm_master` 按 target_date + refresh_slot 三元组；data_client `get_rhythm_report`） |
| `POST /api/internal/attribution-feedback` | attribution_feedback_signals | **溯源弱反馈审计上报**（Task 7.1，2026-09-17；路径带 `/api` 前缀，同 attribution-chain）：body `{date, unit_key, mode, sample_size, hit_count, miss_count, hit_rate, suggestion, detail}`，`(date, unit_key)` upsert 幂等；失败只 warning 不抛（app-api 未部署 → 404/401 不影响其他链路）。**本期只落建议、不应用权重**（观测层，默认 `attribution_feedback_mode=observe`） |
| `POST /internal/event-entities` | event_entities | Event Entity 物化 upsert（canonical_event_key 幂等；响应含权威 `event_id`/`event_status`；data_client `post_event_entity`；信封恒 code:200——禁止 code:0，记忆 #59） |
| `GET /internal/event-entities` | event_entities | Event Entity 列表查询（status/dateFrom/dateTo AND 组合；status 读时重算；data_client `get_event_entities`；响应 `data.items`） |

> **B2 预测能力（影响持续性推演，独立模块 2026-08-14）**：`schemas/prediction.py` 定义 `PredictionResult` 契约；`services/prediction_service.py` 执行推演（LLM 不输出日期，`due_dates` 由 `add_trading_days` 确定性计算）。**独立拆分后**：预测从 review 内联拆出，单一入口 `predict_from_trace(trace_id, trade_date)`（缓存直读 → DB `content.market_trace` 重建 → trade_date 校验 → `run_predict` 状态化契约 → 落 `prediction_records`，仅 full review 经 `review_done` 事件触发 + from-trace 端点手动触发两条路径写入）；`run_predict` 返回 `PredictionRunResult(status=ok|gate_skipped|llm_failed|parse_failed, ...)`——gate_skipped 落 skipped（skip_reason 存 prediction 对象内），llm/parse 失败可重试一次；**越年逐档容错（P2 裁决 2026-08-14）：chinese_calendar 覆盖 2004-2026 之外时不再整条 due_dates_failed，改为越年档按「周末+已发布节假日 HOLIDAYS_EXTRA」近似计算并显式标记 `due_dates_approximate`（wire 键，Node 合并进 prediction jsonb，`PredictionRunResult.approximate_horizons` 透传）**——理由：验证器对照扫描日单日涨跌幅符号（低信噪比），精确日历无统计增益，显式标注优于预测停产；验证器 reason 加 `(approximate_due_date)` 前缀，Node 统计 `approximateHorizonCount` 分桶（近似档不计入命中率分母）。大盘溯源页预判卡片统一读 `prediction_records`（G14 空态修复，不再读 trace.prediction）。`evolution_steps` 为可选字段，旧记录可能缺失；`evolution_narrative` 保留作展示兜底。
>
> **A1/A2/A3 预测增强（2026-08-31，TradingVane 研报借鉴 v2）**：
> - **A3 确定性置信钳制**：`prediction_stats.clamp_confidence_by_bucket`（纯函数，Wilson 95%CI 上界 < baseline 命中率时钳制到 cap_floor，n<30 返回 None 不动作）；`PredictionHorizon.confidence_source: Literal["llm","deterministic"]|None`；启用规则写死：short 桶恒调用、mid 桶仅 `prediction_conf_cap_mid != "high"`、long 桶不启用（config 新增 `prediction_conf_cap_short/mid`，env `PREDICTION_CONF_CAP_SHORT/MID`，默认 high=不钳制）；run_predict/run_chat_prediction 落库前经 `_load_horizon_stats`（verification 按 horizon 聚合 hit/baseline，只取 result∈{hit,miss}）接线，统计加载失败降级不钳制。
> - **A1 失效条件复核触发器**：新文件 `services/prediction_invalidation.py`——`update_trigger_state` 三态迟滞状态机（inactive→armed 连续 2 日跌破 → de_escalating → inactive 连续 3 日站回，单日抖动不迁移，计数随状态持久化于 `verification[horizon].early_exit`）；`scan_active_pending` 每日扫 pending 指数目标（MA20 读数触发，行情走 `node_api.get_index_kline`），有信号即写早退标记，inactive→armed 当日返回新触发 id；`PredictionRisk` 新增 6 可选字段（indicator/direction/window/measure/snapshot_value/triggered）；验证器 skip 判定改 `"result" in entry`（early_exit-only entry 不阻塞到期验证）——早退标记与最终 result 分离存储，同一价格信号不双用。
> - **A2 独立源冲突检测**：`corroborate_evidence`（确定性方向符号 + 新闻多数票，5 类通道 quote/flow/news/calendar/global，claim/LLM 文本不计入，须 ≥2 通道且 ≥1 非价格源）→ `PredictionResult.evidence_corroboration: dict|None`（run_chat_prediction 接线三通道；run_predict 仅 quote 恒 insufficient 不误报）；不覆盖 confidence 字段。
> **验证口径 3.0（阶段 0，2026-08-27）**：`prediction_validator._METHODOLOGY_VERSION` 升 `"3.0"`，`_judge_window` 主判改**窗口累计**（bullish: sum>0 / bearish: sum<0 / neutral: mean(|p_i|)<thr，v2 的"任一日符号命中"保留给存量回补）；`baseline_neutral` 随版本（v2: any(|p|)<thr / v3: mean(|p_i|)<thr）。**版本分桶隔离（四处同步）**：① `prediction_stats._CURRENT_METHODOLOGY_VERSION`（统计默认过滤，保持 `"2.0"` 防跳变/混桶）② `prediction_validator._METHODOLOGY_VERSION`（`"3.0"`，主链写入）③ `prediction_validator._BACKFILL_METHODOLOGY_VERSION`（`"2.0"`，`backfill_no_data` 只回补 2.0/no_data 存量、用 2.0 口径重验、写 2.0 不混版本）④ Node `publicRouter.CURRENT_METHODOLOGY_VERSION`（`bucketStats`/`computeStats` 命中率按版本过滤、档位进度全量；旧记录无 `methodology_version` 兼容视为 2.0）。3.0 切换为默认过滤版本前，以 2.0/3.0 桶命中率漂移 ≤±1pct 为观测信号（存量重验仅观测不落库）。
>
> **验证口径 4.0（现役，2026-10-06）**：`prediction_validator._METHODOLOGY_VERSION` 升 `"4.0"`，`_judge_window` 主判改**单带宽 k · 复利累计**——取 `[due, due+3 交易日]` 窗口日 K 的复利累计涨跌幅 `x = ∏(1+p/100) − 1`，`bullish hit ⟺ x ≥ +k` / `bearish hit ⟺ x ≤ -k` / `neutral hit ⟺ -k < x < +k`；**`|x| < k` 时方向预判记 miss 并计入 `flat_rate`**（带内涨跌与随机噪声不可区分，不构成方向性 claim）。**口径语义 = 「到期后 3 个交易日的方向延续性」，不是「档位声明区间内的方向兑现」**；因窗口恒为 4 日，**k 只按粒度标定、不按档位细分**，**唯一来源** `services/k_band_table.py::k_for(target_type)`（标定脚本 `scripts/calibration/k_band.py`，区间 20230101–20251231）：index `0.9201` / sector `1.2935` / stock `1.2555`。4.0 恒不产 `grade`（strong_hit/strong_miss 属 legacy v2/v3）。**版本四处同批切 4.0**：① `prediction_stats._CURRENT_METHODOLOGY_VERSION` ② `prediction_validator._METHODOLOGY_VERSION` ③ `skills/prediction_validation._PROFILE_METHODOLOGY_VERSION` ④ Node `publicRouter.CURRENT_METHODOLOGY_VERSION`；⚠️ `prediction_validator._BACKFILL_METHODOLOGY_VERSION = "2.0"` 是**存量回补口径、独立保持不动**（不在同批清单）。**long 档**保留 120 交易日定义但**不计入迭代看板**（仅单独展示命中率）。**条件化预判退役边界（Task 7，已于后续清理收口）**：仅 `prediction_records.conditions` 退役（生成侧 prompt 不再产出、验证侧 `run_once` 不再写 `c{i}`）；`_scan_condition_met` / `_verify_conditions` 已**物理删除**（本文件不再存在，其单测一并删除）；`_judge_condition_met_once` / `condition_met_judge` 因存量回溯 `backfill_condition_met`（默认 dry-run）保留；节奏大师 `branches` 未受影响。**迭代看板三项口径裁决**：① `insufficient` 计入 `settled_ratio` 分母（`pending_slots`，属数据可用性状态、非判定结论）；② `flat_rate` 分母 = 方向预判已结算数（不含 neutral，使 `≈1/3` 成为跨粒度「瞎猜基准线」）；③ `settled_ratio` 的 scope = 记录声明的档位槽（旧版本已结算档位双排除）。
>
> **M2 板块验证数据源（2026-08-15）**：sector target 走 `resolve_sector_target`（Node `/internal/ths/resolve` 三级匹配）→ `_fetch_kline_window("sector", ...)` 按 due 区间拉 `ths_daily`；**阈值参数化（H3）**：index 保持 neutral=0.5%/strong=5.0%，sector 用 G0c 分位标定 neutral=0.25%/strong=3.0%（entry 记 `threshold_version="1.0"`）；**entry 元数据（H8）**：`target_type`/`matched_ts_code`/`matched_name`/`prediction_id` 可审计；**按 due 区间拉取（Task 6）**：`_fetch_kline_window` 统一 index/sector，窗口 = due−20/+10 自然日（修复 index 200 天滚动窗口限制），**`trade_date` 归一化 YYYYMMDD→YYYY-MM-DD**（Node 返回 Tushare 原始格式而 due 为 YYYY-MM-DD，格式不匹配即存量 no_data 的根因，b4dc729）；H7 `pct_chg=None` 行保留占位计数，>0 落 insufficient；**存量回补（D4）**：`run_once` 每日尾随 `backfill_no_data()` 对 verified 中 2.0/no_data 的 index 档按区间重验（幂等，hit/miss 不回补，sector 走主链路）。**统计（Task 8，H3/H4）**：`hit_rate_summary`/`baseline_neutral_summary` 支持 `target_type` 过滤；`bucket_summary` 三桶（combined 仅描述性 + index/sector 各自判 `sufficient_sample`）；`n_predictions` 按 `prediction_id` 去重（旧记录无 id 退化为 n），`sufficient_sample = n≥30 且 n_predictions≥30`。

## 常用命令

```bash
uvicorn aistock_agent.main:app --reload   # 开发模式
pytest tests/ -v                           # 运行全部测试
pytest tests/unit/ -v                      # 仅单元测试（工具函数）
pytest tests/integration/ -v               # 仅集成测试（Agent + Graph）
pytest tests/e2e/ -v                       # 仅端到端测试（HTTP 接口）
$env:PYTHONPATH = "src"; python scripts/run_morning_test.py  # 晨报生成并落盘到 docs/agent-outputs/morning/
ruff check src/                            # 代码检查
mypy src/                                  # 类型检查
python -c "from aistock_agent.graph.builder import compile_graph; compile_graph()"  # 验证图可编译
```

## 部署（华为云服务器，PM2 管理）

`deploy/ecosystem.config.json` 为 PM2 配置，主进程内集成 Stock Trace Consumer（无需独立进程）。

```bash
# 首次部署（在项目根目录执行）
pm2 start deploy/ecosystem.config.json
pm2 save

# 更新代码后重启（一次重启同时刷新主服务 + consumer）
git pull && pm2 restart aistock-agent

# 查看日志
pm2 logs aistock-agent --lines 50
```

### WS 网关待办（P9/P10/P11 部署前提，2026-08-05 方案 1 决策）

外网 `wss://gupiao-api.yaozhineng.com/api/agent/ws/chat` 需 Caddy WS 转发修复（`flush_interval -1`，§roadmap 5.3）。未通期间：前端 WS→HTTP 非流式降级自动生效（`useChatStream` 3s 超时兜底，无需临时代码）；P10 计费仅 WS 路径落库（WS 修复后启用）；P11 cards 由线 5 前端消费（当前前端不渲染 cards，无损失）。

### Stock Trace Consumer 集成模式（2026-08-01，2026-08-15 更新）

- `STOCK_TRACE_CONSUMER_ENABLED=true`（默认，**2026-08-15 起 config.py 默认值改为 True**）：在 main.py lifespan 内用 `asyncio.create_task` 启动 consumer，与主服务共享进程但持有独立 aioredis 实例（db=2，不复用 RedisPool 单例 db=1）
- `STOCK_TRACE_CONSUMER_ENABLED=false`：consumer 不启动，需独立进程运行 `python -m aistock_agent.consumers.stock_trace_consumer`
- 关闭顺序：lifespan 退出时先 `cancel()` consumer task → 等待 CancelledError → 关闭独立 redis 连接 → 再关 RedisPool / HttpClientPool
- **五层候选归因（2026-08-15）**：归因链路从三层（company/sector/market）扩展为五层（company/sector/market/capital/technical）：`schemas/stock_trace.py` 新增 `capital`（资金流向）与 `technical`（技术指标）两层候选 schema；`prompts/workers/stock_trace.py` 提示词扩展为五层；`services/insight_validator.py` 适配五层分类校验
- **primary_phrase 主因短语（2026-08-19）**：`StockTraceResultPayload` 新增必填字段 `primary_phrase`（≤20 字，LLM 生成的简短主因短语，供列表/卡片展示；`attribution_status` 为 insufficient 时给出简短结论如"证据不足"）。`prompts/workers/stock_trace.py` 提示词增加对应输出要求。Node 端持久化为 `stock_trace_results.primary_phrase`，列表接口透传为 `primary_cause`。
- **capital 候选层降级为条件准入层（2026-09-18）**：资金净流入/流出方向与价格涨跌是同一事实的两种记账方式，据此归因属**同义反复**且是五层中最易置 supported 的一层 → 会挤压 company/sector/market 真因；但资金的结构/来源/背离（分单结构、席位来源、量价背离）含价格读不出的增量信息，故**保留维度、收紧准入**而非删除。改动：`schemas/stock_trace.py` `_validate_selected_chain_shape` 的 `required_layers` 由五层改为 `{company, sector, market, technical}`（`capital` 仍在 `TraceCandidate.layer` 枚举中，存量结果继续通过校验）；`prompts/workers/stock_trace.py` 新增 capital 专项规则（禁同义反复；仅结构/来源/背离类证据可置 supported/weak；**时效分档**——trade_date 等于异动交易日可 supported，T-1 及更早最高只能 weak 且不得作为 primary_chain 支撑；仅方向性数据置 insufficient），并删除 primary_phrase 旧示例"主力资金撤离"；配套证据侧由 app-api `toCapitalSourceRecord` 补齐原先被丢弃的 `orders`（分单结构）与 `windows`（1/5/10/20 日拆解）；`services/insight_report.py` PDF 章节标题"五层候选归因"→"分层候选归因"。Node 侧 `validateStockTraceResult` 本就只强制 company/sector/market，无需改动。
- **反向事实反证要求 + 纠错提示语修正（2026-09-18）**：① 提示词新增"若板块/大盘事实与个股方向相反（如个股上涨而板块/大盘下跌）仍将该层置 supported，必须在 `counter_evidence_ids` 中引用该反向 source_id，否则只能置 weak"；② `services/stock_trace_validator.py` **镜像** Node `validateStockTraceResult` 的 `missing_counter_evidence` 规则（Node 侧是回写后的终态门、被拒只会变 `partial` 且无 artifact；Python 侧失败会触发 LLM 纠错重试才有机会修，故两侧同规则）；③ `agents/workers/stock_trace.py` 纠错提示语的非法枚举值 `probable` 改为 `hypothesis`（`attribution_status` 合法值仅 confirmed/hypothesis/insufficient/not_applicable，原值会让重试再次校验失败）。
- **洞察报告由 PDF 渲染改为章节构建（2026-09-25）**：完整洞察报告改为"页面内 SSE 流式输出"（PDF 下载在移动端需外部阅读器、体验差），**PDF 链路整体移除**。`services/insight_report.py` 删除 `render_insight_report()` / reportlab imports / `_register_font` / `_FONT` / `_FONT_FILE` / `_DISCLAIMER` / `_escape`，改为纯模板构建章节：`build_report_response(data) -> {header, sections}`（`build_report_header` + `build_report_sections`）；`_localize` 及全部中文化映射表（provider/kind/术语/证据题名/摘要模板/compact 日期）保留，职责从"渲染 PDF 文本"变为"构建章节文本"。端点 `/api/agent/insight-report/render` → **`/api/agent/insight-report/sections`**（仍 `verify_internal_token`，返回 `application/json`）；由 app-api 分块推 SSE、前端在详情页逐章节渲染。`pyproject.toml` 删除 `reportlab` 依赖、`package-data` 回退为 `data/*.json`；删除字体资产 `assets/fonts/NotoSansSC-Regular-Subset.ttf`（2.33MB）。测试 `tests/unit/test_insight_report.py` 由 PDF 渲染改为章节构建（17 passed）。**保留的历史结论**：CID 字体（STSong-Light）必须内嵌、可变字体默认实例是 Thin 等教训仍是同类"服务端生成可视产物"问题的有效根因知识（见 project_memory）。
- **报告章节内容由纯文本行改为结构化 blocks（2026-09-26）**：用户反馈"完整报告排版不美观"，六阶段因果链想要表格/流程图 → 纯文本 `lines: string[]` 无法做出节点/表格，故整份报告改结构化输出。`build_report_sections` → **`build_report_blocks(data) -> list[(heading, blocks)]`**；`build_report_response` 返回 `sections:[{heading, blocks}]`。Block 判别联合（`type` 区分，6 类）：`kv`（事件事实，键值两列）/ `verdict`（主因结论，正文 + 徽标）/ `candidates`（分层候选）/ `chain`（六阶段因果链）/ `evidence`（证据清单）/ `list`（未解问题）。**空节 → `blocks: []`**（前端渲染"暂缺"），判定规则统一为"源数据非空才出块"（`event` / `attr` / `candidates` / `stages` / `evidence` / `questions` 逐个 guard）。**关键设计**：① `chain` **只含主链**（新增 `_primary_chain()`：取 `role=primary`，缺失降级取第一条，脏数据跳过）——真实 artifact 通常有 primary + alternative 两条链、各 6 节点，旧实现把 12 个节点平铺混在一起，是"看不出是因果链"的根因之一；② 链节点与候选同时给出**中文标签**与**机器 key**（`stageKey` / `epistemicKey` / `statusKey`），前端据此做中性弱化判定，**不对中文标签做字符串匹配**；③ 主因正文的三级兜底（`primaryPhrase ?? primaryCandidate.verdict ?? primary_cause`）仍在 **app-api**，agent-py 不做重复兜底（get 到什么渲染什么，缺则"暂缺"），避免两条兜底链口径漂移；④ 事件事实删掉与页眉重复的「股票：xx（code）」行，涨跌幅拆出「最新价 / 昨收」两行并带 `tone`(up/down) 供涨跌着色。测试 `tests/unit/test_insight_report.py` 由行式断言改为 blocks 断言（25 passed，含主链筛选/兜底/脏数据/空节/中文化回归）。

- **`TriggerEvent` 补声明 `is_limit_up`（2026-09-27，跨服务契约修复）**：Node 侧 `buildTriggerEvent` 会把涨停标记以 camelCase `isLimitUp` 透传，而 `trigger_event_json` 就是该函数产物的冻结副本；Python 侧 `TriggerEvent` 原为 `extra="forbid"` 且未声明该字段 → `StockTraceSnapshot.model_validate` 抛 `ValidationError`，且该调用位于 worker 内层 try **之外**（内层 try 从 LLM 循环才开始），被外层 `except Exception` 兜成 `LLM_OR_DEPENDENCY_UNAVAILABLE`（错误码具误导性，看起来像 LLM 故障）→ 同一 job 连续 3 次**确定性秒失败**进 `dead_letter`、永不产出 result，前端卡片恒显示「归因中」（2026-09-24 宿迁联盛 `mv:603065:2026-09-24:1790233504581:up`）。改动：`schemas/stock_trace.py` `TriggerEvent` 新增 `is_limit_up: bool | None = None`（**保持 `extra="forbid"`**，显式声明而非改成 `extra="ignore"`，以免掩盖后续字段漂移）；测试 `tests/unit/test_stock_trace.py` 新增 `FakeNodeClientWithLimitUp` + `test_node_client_accepts_is_limit_up_in_trigger_event`。**发布顺序约束**：app-api 侧 `buildTriggerEvent` 的 `isLimitUp` 为**无条件**写入（`Boolean(...)`），所以本修复必须**先于** app-api 相应版本部署，否则每条新事件的归因都会同样失败。
- **归因失败明细上报 `error_detail`（2026-10-06，可观测性）**：与上一条同源痛点——worker 外层 `except Exception` 会把一切非校验异常兜成**误导性**错误码 `LLM_OR_DEPENDENCY_UNAVAILABLE`，而真实异常文本（异常类名 + 消息）既没落库、日志也未留存，导致 `dead_letter` 事后**完全无法定位根因**（2026-09-30 海正生材 688203 即如此）。改动：`agents/workers/stock_trace.py` 的 `StockTraceWorkerOutcome` 新增可选 `error_detail`，通用 `except` 与 `VALIDATION_REJECTED` 路径均写 `f"{type(exc).__name__}: {exc}"`（**统一截断 500 字符**）；`workers/stock_trace_consumer.py` 的 `_handle_failure` / `_dead_letter` 透传；`services/stock_trace_client.py::StockTraceNodeClient.report_job` 按存在性**条件写入** `last_error_detail`（None/空串不写，保持既有载荷形状）。**不变量：错误码与 `REPLAYABLE_ERROR_CODES` 未改**（重投语义不变）。app-api 侧对应用 migration 024 新增 `stock_trace_jobs.last_error_detail`，并在 `PATCH /internal/stock-trace/jobs/:jobId` 服务端再截断一次 500（两处截断极限必须一致）。
  - **已知未覆盖**：占死信约 **85%** 的 `NODE_WRITEBACK_FAILED` 仍不带明细——`write_result` 失败时返回 `None` 而非抛异常，确无可捕异常文本；若要覆盖需改造 `write_result` 以回报 HTTP 状态/响应摘要（尚未决策）。
- **板块消息 → 关联个股（2026-10-16，`sector_news` 证据域）**：事件库里的板块级新闻既无 `symbol` 也从不填 `industry`，`load_event_scrape_by_symbol` 永远匹配不到，导致 stock_trace 的 sector 域只能引用板块涨跌幅事实。改动：① 新增 `services/sector_tagging.py`（`tag_sectors` / `expand_sector_names`，**纯规则**：人工别名字典反向索引 + 标准名「/」分段 + 短 ASCII 泛化词守卫，无 LLM/DB）；② `EventRecord` 增 `sector_tags`（`normalize_event` 计算；`load_event_scrape` 对存量事件**读时补算**，无需回填）与 `match_type`（`NotRequired`）；③ `load_event_scrape_by_symbol(symbol, score_date, sectors=None)` 传入 `sectors` 时额外召回「板块标签命中」的事件，并写 `match_type`（`symbol`/`sector`/`both`）；不传时行为逐字不变；④ 路由 `GET /api/agent/event/scrape-by-symbol/{symbol}` 增可选 `sectors`（逗号分隔，≤10 项、单项 2~32，非法忽略不 400）；⑤ `SourceKind` 增 `sector_news`，`_KIND_LABELS` 映射「板块消息」，提示词允许 sector 候选引用它并禁止当公司个体事实。**归属规则**：`both` 事件归 company 域（news），sector 域只收「仅板块命中」，同一事件不重复计数。**刻意限制**：`sector_news` 不参与 `confirmed` 独立事实门槛、也不作为反向事实强制反证（新闻方向可靠性低于行情事实）。测试 `tests/unit/test_sector_tagging.py` + `test_event_store_sector_match.py`。
- **板块召回收紧（2026-10-17）**：首次端到端验证发现 5 条 `sector_news` 全为噪声，根因有二：① 宽基板块（上证180成份股/两融/沪股通）几乎覆盖全市场，字面兜底会把成分股公告全部召回；② `DeepSeek概念` 同时是「AI/算力/半导体」「AI应用/办公软件」的别名，扩张后一只概念股会召回所有 AI/宏观新闻（含"人工智能"）。改动：`sector_tagging.py` 新增 `is_broad_sector_name`（名称含「成份股/成分股」+ 显式名单）与 `_NO_EXPANSION_NAMES`（`DeepSeek概念` 只保留自身）；`load_event_scrape_by_symbol` 在标签求交与字面兜底两条路径前统一过滤宽基板块。app-api 侧同步新增 `isBroadSectorName` / `selectSectorBoardNames`（排除宽基 + 按成分股数升序取 3），两侧宽基名单需同步维护。

### 调度器心跳与 readiness（2026-11-03，P0 误判收口）

- **心跳不只写日志**：`scheduler_heartbeat`（每 2 分钟）同时写进程内时间戳 `_scheduler_last_heartbeat`；`start_scheduler()` 成功后写 `_scheduler_started_at`。`GET /health/ready` 的 `scheduler` 检查项：调度启用但未 start → `error: scheduler not started`；启动后首心跳未到 → `pending`；心跳超过 7 分钟（`HEARTBEAT_STALE_SECONDS=420`）→ `error: heartbeat stale`；正常 → `ok (Ns)`；`SCHEDULER_ENABLED=false` / `QA_MODE=true` → `skipped`。
- **为什么**：2026-10-19 16:05 服务器磁盘写满（ENOSPC）使 pm2 日志流中断（同日 09-15 也发生过），此后日志无任何 job 记录，但调度实际持续运行（每个交易日 08:51 晨报、09:01 trend_score、15:30 review、18:30 iterate 产物照常落盘）。**“日志无心跳”不能证明调度停摆**，必须看 `/health/ready` 的 `scheduler`。
- **misfire grace**：心跳 job 必须先于 misfire 循环注册（或显式 `misfire_grace_time=3600`）。默认 1s 会让诊断 job 在 event loop 繁忙时被跳过（2026-10-22 日志 `scheduler heartbeat ... was missed by 0:00:05` 即此因）。

### 事件地域判定与复盘落库（2026-11-04）

- **jin10 是混合源，不是整体外围源**：`services/event_origin.py` 的 `_PERIPHERAL_SOURCES` 只保留 `global_markets`；`jin10` 归入 `_MIXED_SOURCES`，按内容重判：境内强标记（A股/沪深/两市/科创/人民银行/离岸人民币等）→ `domestic`，海外宏观强词 → `peripheral`，其余 → `unknown`（**不得回落 peripheral**）。
- **存量数据读时重算**：`event_store._rebuild_event_record` 与 `is_peripheral` 对混合源忽略已存的 `event_origin`，按内容重新判定。原因是 2026-10-16 上线的整源白名单已把大量境内 jin10 快讯写成 `peripheral`，仅改分类器不重算存量仍会复发。
- **为什么必须修**：复盘 `_validate_origin_consumption` 规定 peripheral 证据只能支撑 `global_risk_liquidity`、`market_positioning_liquidity` 与 `industry_technology_supply`（产业链与科技供给天然跨境），不得支撑 `domestic_macro_policy`；误标的境内证据会让整份报告降级且**不落库**（quick 3 次重试后前端显示“复盘报告未能完成”）。2026-11-04 生产事故即 `沪深两市成交额`、`科创半导体ETF`、`长鑫科技回购` 三条境内证据被标 peripheral。
- **「日央行」不得纯子串匹配（2026-11-06 事故）**：`_matches_overseas_macro` 对「日央行」用 `(?<![\d昨今当次本])日央行` 正则——`2026年11月2日央行、金融监管总局…` 会天然拼出该子串，把东山精密回购误判 peripheral → 校验拒绝 → 整份降级。其余海外宏观关键词仍是纯子串。
- **校验失败带反馈重试一次**：`_generate_validated_trace` 对任意确定性校验失败（origin 违规、source_id 臆造、链结构不合规）把错误原因追加为 HumanMessage 重试一次，二次仍失败才降级，避免一次违规就整份作废。
- **验证口径**：改完不止看单测，要确认 2026-11-04 复盘重新生成后 `/api/agent/report/review/2026-11-04` 返回非空、`agent_analysis_reports` 出现 `report_type='review'` 行。

### 播报与事件准确性修复（2026-11-22）

- **复盘落库必须 fail loudly**：`review.py::_persist_review_report` 返回 `bool` 且失败重试 1 次；`saved is None` / 异常均记 `review_persist_failed` 并返回 `False`。`run()` 仅在 `persisted=True` 时发布 `review_done`；`run_review()` 持久化失败返回 `status="degraded"`，禁止“生成成功但未落库”静默通过。
- **消费者二次回读**：`ReviewQuickConsumer` / `ReviewFullConsumer` 在 `status="ok"` 后必须 `get_analysis_report_quiet("review", report_date)` 校验可追溯（合法 id、`report_type="review"`、`status="completed"`、非空 `data_source`、非空 dict `content`）；不可追溯则降级并记 `review_report_missing_after_persist`，不得发布下游 `review_done` / snapshot。
- **事件物化必须带摘要与溯源**：`_materialize_event_entity` 的 body 必须含 `summary`（空时回退 title）与 `source_event_id=event_scrape:<event_id>`（保留命名空间，避免与 `cninfo:` 等原文 ID 冲突）。`event_entities.summary` 依赖 app-api upsert 的 `summary = EXCLUDED.summary` 回填。
- **事件开始时间不认结束日**：`_extract_event_start_time` 只认绝对日期；「暂停至 / 有效期至 / 截至 / 截止 Y」等结束语义返回 `None`，交 `publish_time_fallback`（信度 0.5），禁止把到期日排到未来。
- **境内货币政策不得判外围**：`event_origin._DOMESTIC_MARKERS` 含 `LPR` / `贷款市场报价利率` / `政策利率` / `公开市场操作` / `逆回购` / `MLF` / `降准` / `存款准备金率`；`_DOMESTIC_CB_RE` 识别「央行」并排除日本/欧洲/英国/美国/韩国/澳洲/加拿大/瑞士前缀。2026-11-20 回补即因「LPR…降息」被判 peripheral 导致复盘两次失败。
- **归档文件名按 report_date**：`archive_morning` / `archive_review` 接受 `report_date` 参数，历史回补必须传入；`snapshot_builder._find_report` 按交易日前缀查找，用当天自然日命名会导致 `snapshot_missing_reports`。
- **回补验证口径**：`POST /api/agent/admin/trigger/evening_chain {"report_date":"YYYY-MM-DD"}` 后，须确认 `agent_analysis_reports` 中 review / brief_evening 均 `completed`、晚报 `degraded=false` 且 `missing_sources=[]`。

## 关键约束

- 禁止在 Python 重复实现 A 股数据获取逻辑
- **agents 物理分层**：`supervisor/` + `general/` + `workers/`，禁止混放（Phase 4 落地）
- **各 agent run() 必须有顶层 try-catch**，返回降级文本不抛异常（见"异常降级规范"，Phase 4 落地）
- **compile_graph() 默认挂 checkpointer**，graph.ainvoke/astream 必须传 `config={"configurable": {"thread_id": ...}}`（Phase 5 落地，不传会抛 ValueError）
- **工具用 @safe_tool_call 装饰器**，返回降级文本不抛异常（Phase 4 落地）
- LLM 调用失败时返回降级文本，不重试（晨报 Agent 例外：检测到 LLM degraded 输出时重试一次 recursion_limit 50→80，重试仍降级则跳过缓存/持久化）
- yfinance 仅用于境外市场数据（美股/亚太/大宗/汇率）
- 晨报 Agent 必须通过 Redis 缓存，同一天不重复调用 deep_think；缓存写入前校验 `_is_degraded_report`，仅正常报告写入缓存
- 播报 Agent 是核心特色，所有分析 Agent 都需对接播报输出

## 异常降级规范（Phase 4 落地）

### 两层降级体系

1. **工具层**（`tools/base.py` 的 `@safe_tool_call` 装饰器）：
   - 捕获工具异常 → structlog 记录 → 返回 `DEGRADED_MESSAGE = "数据暂不可用，请稍后重试"`
   - LLM 会看到降级文本作为 observation，按 prompts 要求在最终回复中标注"数据暂不可用"
   - 不抛异常，graph 继续执行

2. **Agent 层**（各 `run()` 的顶层 try-catch）：
   - 捕获 LLM/Graph 框架异常（`get_deep_think()` 失败、`create_react_agent()` 失败、`ainvoke()` 失败）
   - structlog 记录 → 返回符合 AGENTS.md 规范的降级文本（标注"暂不可用"，不猜测数据）
   - 不抛异常，graph 不中断

### 降级文本（每个 agent 不同，便于日志区分）

| Agent | 降级文本 |
|-------|---------|
| supervisor | `{"intent": "general"}`（路由降级到 general 兜底） |
| morning | `{"final_response": "晨报生成暂时不可用，请稍后重试"}` |
| stock | `{"final_response": "个股分析暂时不可用，请稍后重试"}` |
| sector | `{"final_response": "板块分析暂时不可用，请稍后重试"}` |
| wind_leader | `{"final_response": "长线风口分析暂时不可用，请稍后重试"}` |
| hot_burst | `{"final_response": "机构调研热门股分析暂时不可用，请稍后重试"}` |
| event | `{"final_response": "事件分析暂时不可用，请稍后重试"}` |
| review | `{"final_response": "复盘生成暂时不可用，请稍后重试"}` |
| alert | `{"final_response": "异动提醒暂时不可用，请稍后重试"}` |
| broadcast | `{"final_response": "播报生成暂时不可用，请稍后重试"}` |
| trend_score | `{"final_response": "趋势股评分分析暂时不可用，请稍后重试"}` |
| general | `{"final_response": "抱歉，我暂时无法处理您的请求，请稍后重试"}` |

### 不做异常分类 catch

只 catch `Exception` 一层，不写 `except ToolExecutionError` / `except LLMTimeoutError`（当前无抛出点，是 dead code）。未来有显式抛出场景再补分类。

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

**已改造 Agent**：wind_leader（尹辰）、broadcast（尹辰）
**待改造 Agent**：morning（王昌泽）、hot_burst（吴涵晶）、alert（李俊良）

### C13 投影层独立（2026-11-29）：source / view 分离 + 投影器接口

- **目录**：`src/aistock_agent/projection/`
  - `contract.py`：产物契约 `ProjectionSource`（来源 / 主因 / 反证 / 置信度 / 下一步 / 情景 / 失效条件），由 `MarketTraceResult` + `MarketTraceSnapshot` 纯派生；来源与反证按「主因候选优先」排序。
  - `base.py`：`ProjectionForm`（`long_form` / `card` / `notification`）、`Projector`（`async render(source) -> str`）、`TraceProjector`（额外 `apply`，长文 narrative 回写判断）。
  - `long_form.py`：长文 = LLM narrative；逻辑自 `research/judgment_writer.py` 逐字迁入，`judgment_writer` 保留为薄兼容入口（逐字节一致）。
  - `card.py` / `notification.py`：代码模板确定性渲染（卡片多行；通知 ≤5 行），不调 LLM、不改 source。
  - `registry.py`：`get_projector(form, **deps)`；未知形态抛 `KeyError`。
- **flag**：`PROJECTION_LAYER_ENABLED`（默认 `False`）。关闭时 review 仍走 `judgment_writer`（零回归）；开启后 review 经注册中心取 `long_form` 投影器，两条路径输出逐字节一致。
- **边界**：投影层只做表达转换，不改判断；`MarketTraceResult` schema 不动。
- **阶段 3 收口（2026-11-29）**：review 走 `get_projector`；morning 复用 `projection.dual_layer`、alert 复用 `projection.reasoning_stream`（投影 helper，不是三形态接口）；**midday / event 已落「附加 judgment」**——`content.midday_judgment`（同一次 LLM 输出追加 market_view/primary_cause/key_drivers/confidence/next_steps，opportunities/risks 由代码注入）与 `analysis_reports.event_judgment`（从 investment + counter + transmission 确定性归一化，反证透出），既有报告与 `final_response` 不变；`judgment-first`（报告由 judgment 投影）列为后续阶段，见 `docs/archive/2026-11/specs/2026-11-29-c13-projection-layer-spec.md` §8 与 gap-inventory C13。
- **测试**：`tests/unit/test_projection_layer.py`（契约 / 注册 / 逐字节等价 / flag 接线）、`tests/unit/test_projection_forms.py`（同一 trace 三形态 / 确定性 / 空字段降级）。

### iterate（迭代 Agent 自动闭环）
- 用途：自动迭代 review/event_analyst 等归因类 agent 的提示词/工作流/数据源
- 约束：回放层为 monkeypatch 注入（不改待迭代 agent 的 run()）；回放子进程所有写副作用 no-op；数据目录 data/ 全部 gitignore；LLM 走 get_deep_think 唯一入口
- `iterate/case_scanner.py`：迭代切片数据扫描器——`find_recent_trading_day()`（最近已收盘交易日，Node close-snapshot/last-close 降级）、`scan_major_events(days)`（电报关键词 + 30 分钟窗口聚类重大事件）
- `iterate/gt_validator.py`：标准答案一致性校验——`validate_gt_against_case(gt, case)` 三条规则（方向/板块/驱动必须可由切片数据推导），返回违反列表
- `iterate/ground_truth.py::generate_data_constrained_gt(case, *, data_dir=None)`：数据约束标准答案生成（方向/板块确定性 + 驱动 LLM 仅基于切片语料，杜绝后验泄漏）
- `scripts/build_iterate_cases.py`：切片生成 CLI（review 最近交易日 / event_analyst 电报事件），只在服务器沙盒运行；review 产片前校验快照数据完整性（`_snapshot_data_sufficient`：a_share.indexes 为空则拒绝产片，`--force` 可跳过，2026-08-13 case_20260731 全 0 分事故防御）
- 回放隔离（fail-closed，2026-08-13 辩论裁决修复）：NodeApiClient 服务层清单制（get_industry_chain/报告读/put/delete/patch）；node_read 精确前缀白名单 + symbol/news_id 语义；persist_event_report 回放返回 False；切片 trade_date 时序断言 + time_unknown 标记；run_review 回放显式拒绝（走 run() 入口）+ 源模块双绑定；节奏大师（2026-08-30）：回放隔离清单（`_SERVICE_ISOLATION_TARGETS`）新增 rhythm_master 4 方法登记（get_calendar_events / post_calendar_event / get_rhythm_report / get_fear_greed）
- 评分体系：归因相似度重归一化（空 GT 满分 1.0 消除）+ direction_present；judge 固定 len(truth) 分母 + corpus 引用机械核验；Tavily 死代码与"指数neutral"兜底删除
- 变体引擎：目标区域补丁（ast 符号地图 + search/replace + fallback）；补丁规格落盘 + best.json 原子固化；轮级异常兜底 + 基线成功才落盘；`_compute_variant_hash` 含完整补丁规格（T9 M3）；`_cleanup_stale_experiments` 跨运行残留清理（T10 Q1）；失败轮 `is_failure` 显式标记 + `infra_failures` 连续计数（T11 M1/M2）；基线轮纳入 try/except（T11 M3）；`_recompute_best` 跳过 `is_failure` 记录（T11 M4）
- 调度：iterated.json 单一权威去重 + 幂等迁移；no_improvement 校准前禁用 + score_then_stall；产片/消费双 job（16:30 产片 / 17:00 消费报告）+ status=complete 检查
- 二期 case-sourcing（Task 1，2026-08-14）：`iterate/adapters.py` 新增 `CaseSourceSpec` 产片源声明模型与 `IterableAgentAdapter.case_sources` 字段——review 声明 `market_close_snapshot`、event_analyst 声明 `telegraph_keyword_scan(window_days=30)`；硬约束：全部已注册 agent 必须声明非空 case_sources（case_sourcers 注册表 provider 已完成 Task 2；通用流水线为二期后续 Task）
- 二期 case-sourcing（Task 2，2026-08-14）：`iterate/case_sourcers.py` 新增 provider 注册表（`SOURCE_PROVIDERS` 清单封闭：`market_close_snapshot`/`telegraph_keyword_scan`）+ `source_cases(adapter, *, data_dir, force)` 采集入口（按 `adapter.case_sources` 逐个 provider 产片，单源失败降级跳过）+ `CaseCandidate`/`SourceContext` 模型；provider 逻辑迁移自 `scripts/build_iterate_cases.py`（telegraph_records 构造 / industry_graph 三时间戳结构 / `_snapshot_data_sufficient` 闸门与 force 语义 / meta 与原实现一致）
- 二期 case-sourcing（Task 3，2026-08-14）：`iterate/case_pipeline.py` 通用产片流水线——`build_cases_for_adapter(adapter, *, data_dir, force)`（sourcing → 逐候选 build_case → 生成 GT → validate_gt_against_case → 违反且非 force 回滚，返回 `{"generated","rejected","case_ids","reasons"}`）+ `candidate_to_case_inputs`（data_deps 覆盖校验：candidate 缺 adapter.data_deps.values() 对应字段即 ValueError，空壳切片不得进闭环）；build_case 显式传 data_dir
- 二期 case-sourcing（Task 4，2026-08-14）：`scripts/build_iterate_cases.py` CLI 改造——`_build_parser()` 提取（`--agent` choices 动态取自 `iterable_agent_ids()`，注册即生效）+ `main()` 删除 `if args.agent ==` 分支统一走 `build_cases_for_adapter`（`--window-days` 显式且 != 30 时经 `replace` 覆盖 provider 参数，默认 30 用 adapter 登记值）+ 删除旧函数（build_review_case / build_event_cases / _rollback / _source_to_record / _snapshot_data_sufficient / _collect_industry_graph，均已迁移到 iterate 包）；集成测试 4 用例迁移为 patch source_cases 注入候选（断言意图不变）
- 二期 case-sourcing（Task 5，2026-08-14）：`iterate/scheduler.py` 产片 job 多 agent 循环——`_build_review_and_event_cases`（lazy import 已删的 scripts.build_iterate_cases.build_event_cases/build_review_case → 生产产片 ImportError 断链）删除，重构为 `produce_cases_daily()`（按 `ITERABLE_AGENTS` 循环调用 `build_cases_for_adapter`，未声明 `case_sources` 的 adapter 跳过，单 agent 失败 → D-3 告警邮件 + `{"error": ...}` 记录不阻断后续，整体性异常由 `_run_iterate_build_task` 外层兜底）；`build_cases_for_adapter`/`ITERABLE_AGENTS` 模块级 import（函数内 lazy import 会使 `monkeypatch.setattr(scheduler, ...)` 失效，Task 5 评审发现）；`case_scanner` import 随旧函数一并清理
- 三期历史回补（Task 3，2026-08-14）：`scripts/build_iterate_cases.py` CLI 新增 `--date YYYY-MM-DD`（仅对 `market_close_snapshot` 产片源注入 `params["date"]`，review 历史回补用）；`--window-days`（telegraph_keyword_scan）与 `--date`（market_close_snapshot）合并进**一次** new_sources 构造循环按 provider 名分别注入（两参数同时传都生效、互不覆盖）；adapter 无对应 provider 时 stderr warning（与 `--window-days` 同模式，final review I-1）；保持无 `args.agent ==` 分支（按 provider 名判断
）
- 三期 monitor_tools dateFrom（Task 4，2026-08-14）：`tools/monitor_tools.py` `get_alert_history` 的 `?days=` 改为 `?dateFrom={shanghai_today()-days 天}&limit=20&offset=0`（days 钳制 max(days,1)，工具参数语义不变，Node 端点零改动）——消除 E-2 探查发现的 days 参数被 Node 静默忽略的失效窗口；`shanghai_today`/`timedelta` 顶部 import（patch 目标成立）；三期最终评审 I1（2026-08-14）：dateFrom 补东八区后缀 `YYYY-MM-DDT00:00:00+08:00`——纯日期 `YYYY-MM-DD` 的过滤语义依赖 DB session 时区，显式后缀消除时区漂移（与 Node 端既有消费先例一致，Node 端点零改动）
- 三期历史回补（Task 2，2026-08-14）：`services/market_trace_snapshot.py` close-snapshot 调用带 `?date={report_date}`（Node 伪时刻重建；非交易日/缺失 → 409 → data_client.get 返回 None → 既有 last-close 降级链 + trade_date 校验不变）；`iterate/case_sourcers.py` `market_close_snapshot` 支持 `ctx.params["date"]` 非空直用（历史分支，不走 find_recent_trading_day），为空走二期行为；`find_recent_trading_day`/`build_market_trace_snapshot` 提升为模块级 import（brief 用例 patch 目标为模块属性）；`--date` CLI 注入为 Task 3；评审修复（IMP-1/2/3，2026-08-14）：date 分支在 `build_market_trace_snapshot` 返回后校验 `snapshot.trade_date == 请求 date`，不一致抛 RuntimeError「历史回补日期不一致」——防 Node 409 后 last-close 兜底静默产"最近交易日"case（回补失败 → provider 抛错 → source_cases 降级 0 候选）；`test_snapshot_date_mismatch_blocks_external_calls` side_effect 改 startswith 修测试假通过
- 三期最终 whole-branch 评审修复（C1/C2/I1，2026-08-14）：C2 在 `build_market_trace_snapshot` last-close 兜底分支加 fail-loud（`_normalize_date_yyyymmdd` 规范化比较，兜底数据日 ≠ 请求日抛 `MarketTraceSnapshotUnavailable`「拒绝产片」）——从根源消除"快照盖章为请求日但数据是最近交易日"，使 case_sourcers 的 trade_date 守卫不再可能被死代码绕过；no-date 路径 report_date 即最近交易日，兜底 actual == report_date 正常通过，每日产片零影响。C1 两处测试 mock close-snapshot 精确匹配改 `startswith`（`test_historical_phenomena.py` 7 参数化用例 + `test_market_trace_event_store.py` 1 用例，URL 带 `?date=` 后落空的 8 个回归）。I1 `get_alert_history` dateFrom 补东八区后缀（与 Node 消费先例一致）。
- 四期 Task 1（2026-08-14）：`iterate/case_sourcers.py` 新增 `event_store_scan` 产片源——逐日 `load_event_scrape`（近 window_days 天，`shanghai_today()` 起，只读消费统一事件抓取中台不改中台）→ `is_major_event`（impact_score>=4）过滤 → CaseCandidate（telegraph_records 用事件 summary/content 进 GT corpus；meta 带 source="event_store"/direction_hint/t_window）；中台契约：`score_date` 纯日期（YYYY-MM-DD）、`scrape_at` 上海 naive 时间（YYYY-MM-DD HH:MM:SS，无时区）、`direction` 值域 positive/negative/neutral（四期最终评审 C1/C2 修正后 event_time 用 scrape_at 补 +08:00 转 aware、direction 经 `_DIRECTION_MAP` 映射为 bullish/bearish/neutral 写 direction_hint，见下方评审修复条目）；单日读取失败 warning 降级跳过不阻断其他天；注册到 `SOURCE_PROVIDERS`（telegraph_keyword_scan 之前）。`adapters.py` event_analyst `case_sources` 更新为 `(event_store_scan, telegraph_keyword_scan)` 双源（事件库在前保证去重优先）。`load_event_scrape`/`is_major_event`/`shanghai_today` 提升为模块级 import（brief 用例 patch 目标是 case_sourcers 模块属性，对齐 market_close_snapshot 先例；无循环依赖）。
- 四期 Task 2（2026-08-14）：`iterate/case_sourcers.py` 事件标题指纹去重——`_candidate_fingerprint`（`re.sub(r"[\s\W_]+", "", title).lower()` → sha1 hexdigest，空白/标点差异视为同事件）+ `source_cases` 合并候选后按指纹去重（首个保留，case_sources 顺序保证事件库在前优先；重复丢弃 info 日志 `case_source_candidate_deduped`；范围限单次调用内，跨日不重叠）；测试 2 用例（指纹归一化 / 两源同事件去重事件库优先，IterableAgentAdapter 按实际字段最小构造）
- 四期 Task 3（2026-08-14）：`iterate/ground_truth.py` GT 事件库方向先验——`generate_data_constrained_gt` 读 `case.meta.direction_hint`（event_store_scan 写入，取值 bullish/bearish/neutral——中台 positive/negative/neutral 经 `_DIRECTION_MAP` 映射后写入，见四期最终评审 C2）→ `source_notes` 注入"事件库方向先验: X" + 驱动语料 corpus 追加一行（LLM 驱动提取输入增强）；非法/缺省无先验（source_notes 空列表）；`gt_version` 1→2（A-3 口径升级可追踪）；`attribution.direction` 保持 `_direction_from_snapshot` 快照市场方向不被覆盖（语义硬约束：GT direction=市场方向，evaluator 计分不变）；测试 2 用例（先验注入+direction 不变 / 非法+缺省无先验）
- 四期最终 whole-branch 评审修复（C1/C2/I1/I2/I3，2026-08-14）：C1 `event_store_scan` 时区轴统一——中台 `score_date` 纯日期（评分日锚点）、`scrape_at` 上海 naive 时间，旧实现 event_time=score_date 补 UTC 零点 vs record=scrape_at 补 UTC（10:00）错位被 `_record_time_le` 全过滤成空壳 case；修复 scrape_at 补 `+08:00` 转 aware 作 event_time、`record_time=event_time.isoformat()`（aware 同轴，`_parse_record_time` 不二次补 UTC），scrape_at 缺失兜底 score_date 零点。C2 新增模块级 `_DIRECTION_MAP`（positive/negative/neutral → bullish/bearish/neutral）写 meta.direction_hint（GT 白名单才注入）。I1 单条事件时间畸形 per-event try/except（warning 跳过，不炸整源）。I2 `test_iterate_ground_truth.py` 2 用例改 `tmp_path`（删真实目录残留 gt_case_x/y.json）。I3 spec/changelog/AGENTS.md/测试数据同步真实契约（score_date 纯日期、direction positive/negative/neutral）；新增 C1 回归断言（`_dt_from_iso(record_time) <= event_time` 同轴）+ I1 单条畸形用例。
- 四期 Task 4（2026-08-14）：`iterate/case_sourcers.py` `_collect_industry_graph` 采集重试加固——`for attempt in range(2)` 重试 1 次（首次异常或非 dict 均二次重试；warning `industry_graph_collect_failed` 含 attempt；两次均失败降级 None 不阻断产片）；成功后段（collected_at/三时间戳/posterior_exposure）不变；`NodeApiClient` 提升为模块级 import（brief 用例 patch 目标是 case_sourcers 模块属性，对齐 event_store_scan 先例；data_client 已被 market_trace_snapshot 传递加载，无循环依赖）；测试 2 用例（重试成功 / 两次失败降级）
- 五期 Task 1（2026-08-14）：`scripts/calibration/compute_delta.py` δ=2σ 校准——`iter_experiment_scores(data_dir)` 读 `data/experiments/` 轮级 score（`*_r*.json` 含 `_r1_baseline` 与 `*_best.json`，单次 glob `experiments/*` 后按文件名过滤两族，天然排除 reporter 的 `{date}_experiments.json` 附件；损坏文件跳过）按 case_id 分组 + score 排序；`compute_delta_from_scores` 轮间相邻 |Δ| 样本 → `δ = 2×std(Δ)`，case < 10 或 Δ 样本 < 20 返回 None；CLI `--data-dir`（默认 data），数据不足打印"数据不足" exit 0（不产出配置），充足打印 δ + 样本摘要 + `ITERATE_NO_IMPROVE_DELTA=` 配置行；裁决书 D4/N3 语义（评分含 LLM judge 噪声，no_improvement 停滞判定需 δ=2σ 置信，T2 接入 run_case）；**五期最终 whole-branch 评审 I-3 修复（2026-08-14）**：轮次时序语义——轮文件按轮号（`_ROUND_FILE_RE` 锚定末尾提取 `_r1_baseline`/`_r{round}`）排序取相邻差（非按 score 值排序），`*_best.json` 不参与 δ 统计（轮文件已含 best 轮记录，重复计入产生伪零 Δ）
- 五期 Task 2（2026-08-14）：`iterate/run_case.py` no_improvement 终止启用（默认禁用）——模块级纯函数 `_should_stop_no_improvement`（delta None 恒 False；否则 stalled >= max_stalls 且 abs(current-best) <= delta）+ 轮循环 stalled 计数后、score_reached 前插入终止分支（`stopped_reason="no_improvement"` + break）；`config.py` 新增 `iterate_no_improve_delta: float | None = None` + `no_improve_max_stalls: int = 4`（env 前缀 ITERATE_ 自动映射）；未配置行为零变化（集成回归 test_iterate_loop.py 15 用例锁定）；测试 2 用例（默认禁用 / 配置后启用 3 断言）
- 五期 Task 3（2026-08-14）：`scripts/calibration/export_calibration_set.py` 人工校准集标注模板导出——`pick_calibration_samples(samples, target=10)` agent 均衡（每 agent ≥max(1,target//3)）+ 方向性覆盖（bullish/bearish 各 ≥1，每 agent 配额内方向优先）+ judge 分数分层（按分数均分低/中/高三桶逐桶轮转补足，防全落低分档）；样本不足（≤target）返回全部；`_collect_samples` 只收已迭代 case（`cases/{case_id}.iterated.json`），judge_score=best.json 的 score（`_recompute_best` 实际契约 {score,round,patch}，无 ground_truth_ref/attribution 字段），gt_id 取 case 文件 ground_truth_ref（缺失按 `gt_{case_id}` 前缀推导），agent_id 从 case 文件归档目录名反查（**agent_id 本身可含下划线如 event_analyst，`split("_")[2]` 会截断为 event，目录是权威来源**）；CLI `--data-dir`（默认 data）/`--target`（默认 10）输出 `calibration/human_scores.template.json`（ensure_ascii=False + indent=2，human 四空字段 direction/drivers/sectors/confidence 待人工回填），空数据导出空模板 exit 0；测试 4 用例（brief 2 + 组装/agent 反查 2）；**评审 I-1 修复（2026-08-14）**：模板补 agent 输出与 judge 维度分解——`_collect_samples` 新增 `_load_round_record` 按 best.round 匹配轮级实验记录（round==1 → `experiments/{case_id}_r1_baseline.json`，round>1 → `experiments/{case_id}_r{round}.json`，variant_engine L450 落盘约定）提取 `agent_output`（final_response 全文，缺失 ""）+ `judge_score_detail`（direction/drivers/sectors 三维分，缺失 {}），人工可对照 agent 输出与 judge 分档评分；`agent_best_attribution` 保留键兼容、值恒 {}（best.json 契约无该字段，见模块 docstring 数据契约）；测试 5 用例（round1→_r1_baseline 匹配并入组装用例 + round2→_r2.json 新增 + 记录缺失降级断言）
- 五期 Task 4（2026-08-14）：`scripts/calibration/report_judge_bias.py` judge bias 对比报告——`compute_dimension_bias(rows, group_by=None)` 逐维度（direction/drivers/sectors）MAD + signed 平均偏差（正 = judge 偏高），维度缺值（human None，Task 3 模板初始态）跳过该行该维不当作 0；可选按字段分组（分组内递归）；`_resolve_gt_direction` 归一化 GT 方向（顶层 gt_direction 优先，其次 gt_attribution.direction——Task 3 模板无顶层字段；白名单 bullish/bearish/neutral 外/缺失 → "unknown" 不丢弃样本）；CLI `--data-dir`（默认 data）读 `calibration/human_scores.json`（缺失打印"请先用 export_calibration_set.py 导出模板并人工回填" exit 0）输出 `calibration/bias_report.md`（逐维度表 + 按 GT 方向分组 signed + 结论占位）；只产出报告、不自动改 evaluator；`.gitignore` 补 `data/calibration/`（人工标注数据族，与 data/experiments 一致）；测试 4 用例（brief 2 + 缺值跳过 + gt_direction 归一化）
- 五期 Task 5（2026-08-14）：`scripts/calibration/report_event_attainment.py` event 达标线评估报告——达标判定**数据驱动**（stopped_reason 不落盘，iterated 标记仅 status/round_type）：达标 = `best_score >= target` 且 GT `confidence != "low"`（A-3 语义：low GT 不构成达标）；`_collect_event_cases(base)`（`experiments/*_best.json` → case_id 含 `_event_analyst_` 过滤 → `cases/{case_id}.iterated.json` 存在且 `status=iterated` → best.json 损坏跳过 → GT confidence 读 `ground_truths/gt_{case_id}.json`（缺失/损坏 → unknown，`gt_` 前缀与 case_builder ground_truth_ref L94 一致））；`compute_event_attainment(cases, *, target_score, max_rounds)`（达标率 + best_round 均值/中位 + max_rounds 耗尽数（best_round >= max_rounds）+ 空输入全零不崩）；CLI `--data-dir/--target/--max-rounds`（默认取 `settings.iterate_data_dir`/`iterate_target_score`/`iterate_max_rounds`）输出 `calibration/event_attainment_report.md`（写入前 `parent.mkdir`——空/不存在数据目录也 exit 0 全零报告）；只产出报告、不自动改达标线；测试 2 用例（brief 原文）；`pyproject.toml` [tool.mypy] 补 `mypy_path = "src"`（scripts 单文件 mypy 分析时本地包按第一方源码解析，否则 import-untyped；`mypy src/` 基线 211 行零回归）

### mail_sender（通用 SMTP 邮件发送）
- 用途：QQ 邮箱 SMTP 邮件发送（HTML 正文 + 可选附件），迭代报告每日汇总等场景复用
- 配置：`services/mail_sender.py` 解析顺序为显式参数 → `settings.iterate_smtp_*` → SMTP 用户/授权码/收件人环境变量（名称见代码，同事交接约定）；授权码只放本地 .env，不进 git
- 要点：`smtplib.SMTP_SSL("smtp.qq.com", 465)` + 授权码登录；附件按扩展名映射 MIME（避免 .bin）；中文文件名用 RFC 2231 tuple 形式

### 自选股洞察阶段 2（已移除）

> light_predict（轻量预判）已于 2026-09-13 彻底下线，相关 cron / services / prompts / schema / data_client 方法已删除；详情见 `docs/history/agent-py-历史变更记录.md`。

### 播报/简报解析契约
- 报告 schema_version 判定必须兼容全部 2.x（现网 midday=2.1），禁止精确等于 2.0，否则 podcast_brief 解析为空、午间播报因素材缺失不生成（`utils/report_parser.py`）。
- 晚报「归因结论」优先取 `market_trace.trace.attribution_summary`（strip 后 8–120 字、非原始 JSON），否则回落 attribution_status/candidates 链式逻辑与「证据不足」文案（`services/briefing.py::_review_attribution_conclusion`）；晚报播报提示词要求围绕该归因结论洞见展开。

## 智慧大脑 V4 红区变更强制流程（跨工具生效）

> 本节对所有 AI 编码工具（Trae / Claude Code / Codex / WorkBuddy / Cursor 等）和人类开发者同等生效。
> 其他工具不读 `.trae/rules/`，但都会读本文件；因此**跨工具的硬规则写在这里**。

### 红区清单（改动前必须确认）

> **状态（2026-11-28）：`brain_v4/` 与 `brain_v4_evals/` 已整体删除**（总纲决定不重建 V4，
> 被实际依赖的最小集已实体化到 `research/` + `verification/` + `iterate/`）。
> 下列清单**保留为"若从 git 恢复该目录则仍然生效"的护栏**，以及 app-api 侧仍在的路径。

~~~text
aistock-agent-py/src/aistock_agent/brain_v4/contracts/
aistock-agent-py/src/aistock_agent/brain_v4/graph/
aistock-agent-py/src/aistock_agent/brain_v4/controller/
aistock-agent-py/src/aistock_agent/brain_v4/deliberation/
aistock-agent-py/src/aistock_agent/brain_v4/tools/
aistock-agent-py/src/aistock_agent/brain_v4/generated/registry.lock
aistock-agent-py/src/aistock_agent/brain_v4/registry.py
aistock-agent-py/brain_v4_evals/contracts.py
aistock-agent-py/brain_v4_evals/ab/
aistock-app-api/src/modules/brain-v4/
aistock-app-api/src/db/migrations/*brain_v4*
~~~

`brain_v4/features/**`、`brain_v4/runtime/**`、`brain_v4/analysts/**`、`brain_v4/renderers/**`、测试与 fixture 为绿区。

### 强制步骤（缺一项即视为流程违规）

1. **停止编码**：发现要改红区，先不要写实现代码。
2. **建执行包**：在 `docs/brain-v4/packets/` 新建 `YYYY-MM-DD-brain-v4-<packet-id>.md`，必须含：`packet_id`、目标、`prerequisite_commit`、`allowed_files`（精确路径）、`forbidden_paths`、消费/产出契约、**一个先失败的测试**、实现步骤、验证命令、完成证据格式。
3. **红区必须附失败案例**：contracts / graph / controller / deliberation 的改动，packet 中必须写明触发该改动的失败案例 ID 或失败测试名；没有失败证据不得改红区。
4. **只改 allowlist**：提交前运行 `uv run python -m scripts.brain_v4.verify_change_scope <packet 文件>`（或等价 git 命令），越界即停止。
5. **提交信息必须带 Packet**：`<type>(brain-v4): <说明>` 正文包含 `Packet: <packet-id>`。
6. **冻结字段变更要升版本**：改动 §11 冻结契约的既有字段（删除/重命名/收紧必填/改变语义）必须升版本号并单独提交，不得与功能改动混在一起。

### 禁止事项

- 禁止"顺手"改红区：任何红区改动都必须先有 packet。
- 禁止在同一提交里混合红区与绿区改动。
- 禁止为了让测试通过而放宽既有断言。
- 禁止在未运行验证命令的情况下声称完成。

### 机器门禁（建议本地启用）

~~~bash
# 安装后，红区改动缺少 Packet 标记或越界会直接拒绝提交
cp scripts/git-hooks/pre-commit .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
~~~

门禁脚本与上述规则使用同一份红区清单；规则改动时两处必须同步。
