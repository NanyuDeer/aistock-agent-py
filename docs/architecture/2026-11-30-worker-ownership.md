# Worker 负责人与接入分工（现行）

> 日期：2026-11-30  
> 状态：现行；与 `2026-11-30-team-integration-spec.md` 配套  
> 数据来源：飞书 Base「股票AI项目管理系统」（项目全貌表 / 团队成员表）+ `aistock-agent-py` 代码调研  
> 原则：**同一套接入动作，人人对自己名下的 worker 做一遍；尹辰作为组长额外负责红区、模板与评审。**

## 1. 统一接入作业包（7 人同一套）

对名下每个 worker/功能，按顺序执行：

1. **盘点入口**：从功能找到代码入口（`agents/workers/<name>.py` 或 `domain/*` 服务）与触发方式（cron / EventBus / trigger / 交互）。
2. **写 manifest**：`src/aistock_agent/agents/workers/<name>.manifest.yaml`，声明 `owner / entry / triggers / contracts / capabilities / rollout / research_kernel / legacy / degradation`。
3. **定契约与 provenance**：明确输入快照与输出契约；结论只能引用本 run 账本内的 `evidence_id`，必须带 `as_of / data_cutoff / snapshot_id`。
4. **单写者 + 开关**：每个 profile 一个 writer；开关只用 capability 枚举（`BRIEFING_CONTRACT_MODE` / `RESEARCH_KERNEL_MODE` / `INTERACTIVE_ANALYSIS_MODE` 等，见规范 §6.3），默认 `off`；**不得新增逐 worker 布尔**，单 worker 例外走 `AGENT_OVERRIDES_JSON`。
5. **影子归档**：baseline + candidate 写入 `docs/agent-outputs/runs/<date>/<profile>/<run_id>.json`；用户输出不变，影子数据不得进入正式页面/API。
6. **回放就绪（D2 前置）**：按规范 §5.9 在自己 agent 的 `iterate/adapters.py` 条目、`replay_runner._build_state` 分支、`window_before` 切片字段三处补齐；用 `flag_gate --agent <id>` 自测不再 `replay_unsupported`。
7. **测试**：正常 / partial / insufficient / timeout + flag off 零回归。
8. **提 PR 并申 D 阶段**：D1 合并；D2 影子通过（≥3 冻结案例 + 双栏 + `flag_gate` exit 0）；D3 灰度；D4 删旧链。

接入深度由 manifest 的 `research_kernel` 声明决定，不由人决定：review 为 `full`（3 档/T2 全链）；morning 为 `t1`；event / prediction 是 `a2` 候选；其余为 `none`（只接契约/投影）。

## 2. 16 个 worker 负责人

> 本节只列 16 个 worker。**预见 forecast worker（原大盘预判，复用 `domain/prediction`）是独立 agent，不属于这 16 个**，见 §3；负责人王昌泽，先重新设计并评审，评审通过后再接新链。

| # | worker | 作用 | 触发 / 消费 | 负责人 | 接入深度 |
|---|---|---|---|---|---|
| 1 | `review` | 收盘溯源归因（复盘Agent） | cron 18:30 / review_done / trigger | 尹辰 | full（manifest: full；生产影子 2 日，D2 未通过） |
| 2 | `morning` | 晨报（早午晚报） | cron 08:50 / 交互 | 尹辰 | T1（生产 flag 已开；12-01 合同影子 1 次，T1 影子 0 次，待下一轮晨报） |
| 3 | `midday` | 盘中报（早午晚报） | cron 12:05 | 尹辰 | none（契约/投影） |
| 4 | `broadcast` | 双人对话播报 | cron / EventBus | 尹辰 | none（契约/投影） |
| 5 | `midday_broadcast` | 午报双人播报 | cron 12:15 | 尹辰 | none（契约/投影） |
| 6 | `rhythm_master` | 节奏大师三时点 | cron 4 时点 | 王昌泽 | none（契约/投影） |
| 7 | `event` | 事件传导链分析 | 交互 / cron | 徐思云 | a2 候选（先评估） |
| 8 | `alert` | 异动提醒多维分析（异动捕手） | 交互 `/briefing/alert` | 李俊良 | none（契约/投影） |
| 9 | `hot_burst` | 机构调研热门股解读（机构推荐热门股） | 交互 / cron | 吴涵晶 | none（契约/投影） |
| 10 | `sector` | 板块分析 | 交互 intent=`sector` | 尹辰 | none（契约/投影） |
| 11 | `sector_trace` | 板块级溯源 | review_done 事件 | 尹辰 | none（契约/投影） |
| 12 | `stock` | 个股综合分析（聊天 intent=`stock`） | 交互 `/api/agent/chat/*` | 高婧雯 | none（契约/投影） |
| 13 | `stock_trace` | 个股异动溯源 | EventBus | 李俊良 | none（契约/投影） |
| 14 | `trend_score` | 趋势股评分 | 交互 / cron | 林晓研 | none（契约/投影） |
| 15 | `wind_leader` | 风口龙头 | 交互 / cron | 尹辰 | 1 档-A（契约/影子 + 生产落库血缘） |
| 16 | `iterate` | 迭代Agent（偏差分析） | cron / EventBus | 尹辰 | none（契约/投影） |

## 3. 非 `agents/workers` 但同属链路的服务

| 模块 | 类型 | 消费 / 触发 | 负责人 |
|---|---|---|---|
| `domain/prediction`（预见 forecast worker，原大盘预判；复用 prediction） | 独立 agent（不占 16 worker 名单） | review_done / 内部调用；定位为多轮 ReAct + 按需搜索的长远眼光分析；**先重新设计并评审，通过后再接新链** | 王昌泽 |
| `consumers/insight_worker` | 消费者 | 自选股洞察归因；Redis Stream | 李俊良 |
| `domain/event/event_scraper` | 服务 | 事件抓取中台；cron | 尹辰 |
| `event_graph_resolver` / `graph_tools` | 服务 | 知识图谱 | 徐思云 |
| `tools/stock_tools` + `performance_tools` | 工具 | 业绩预测 / 业绩报告 | 高婧雯 |
| `projection/briefing.py`（`brief_evening`） | 投影 | review 报告 → 晚报 brief；content 顶层携带 `evening:<date>` 血缘 | 尹辰 |
| `agents/workers/evening_briefing.py` | 契约适配 | 晚报 brief → `BriefingEnvelope(EveningBody)`；不属于 16 worker 名单 | 尹辰 |

> evening 不是独立 LLM worker：按 `research_kernel: none` 的 1 档-A 投影/契约接入（`brief_evening`），不占 16 worker 名单。

## 4. app-api / 前端功能归属

| 功能 | 实现位置 | 负责人 |
|---|---|---|
| 选股 Agent | `aistock-app-api/src/core/routes/aiStockSelectionRouter.ts` + `modules/stock-selection/*`；前端 `AiPickContent.vue`；当前未开发（规划落 app-api） | 吴涵晶 |
| 个股情报（提醒页） | `modules/crawler/StockInfoService.ts` + `stock_info_judgements`；前端 `market/pages/event-catcher.vue`、`favorites/components/AlertContent.vue` | 高婧雯 |
| 个股详情页 | 前端 `favorites/pages/detail.vue` + app-api 行情/详情；“AI 快评”取 `GET /api/cn/stock-info/latest` | 高婧雯 |
| 业绩预测 / 业绩报告 | `modules/monitor/profitForecastController.ts` | 高婧雯 |
| 即时通知 | app-api / 前端推送链路 | 林晓研 |
| 前端组件库 | 前端共享组件 | 林晓研 |
| 市场恐慌贪婪指数 | 前端 + 数据接口 | 林晓研 |
| 市场洞见 | 前端 `MarketInsightCard`，复用 review trace | 王昌泽 |
| AI 投顾 | `agents/general` / supervisor 交互 | 王昌泽 |
| 抖音视频抓取与解读 | 事件源抓取 | 王昌泽 |
| 行情数据、自选股管理、WebSocket、K线图、用户认证、资讯新闻、消息推送 | app-api / 前端 | 尹辰 |

## 5. 消费边界（必须说清的三件事）

1. **`stock` worker 只在聊天里消费**：`POST /api/agent/chat/message`、`/chat/stream/*`，supervisor 识别 intent=`stock` 时调用；不落表，不写个股详情页。
2. **个股情报、个股详情页不是 `stock` worker**：个股情报走 app-api `StockInfoService`（抓取时生成 `stock_info_judgements`），个股详情页走 app-api 行情/详情 + 前端页面；两者产品 owner 均为高婧雯。
3. **选股 Agent 与 `sector` 不耦合**：选股 Agent 在 app-api（`aiStockSelectionRouter` + `stock-selection`），`sector` 是 agent-py 的板块分析对话 worker；板块溯源 `sector_trace` 是另一个 worker，归尹辰。

## 6. 每人的接入工作包

| 成员 | 名下 worker / 功能 | 本轮动作 |
|---|---|---|
| **尹辰（组长）** | review、morning、midday、broadcast、midday_broadcast、sector、sector_trace、wind_leader、iterate、event_scraper；行情/自选/K线/WebSocket/认证/资讯/推送 | 自己功能走同一作业包；额外维护 `research/kernel`、`graph`、flag_gate、RunArchive/渲染器、CI；评审红/黄区改动 |
| 王昌泽 | 预见 forecast worker（独立 agent，原大盘预判）、rhythm_master、市场洞见、AI 投顾、抖音视频抓取与解读 | 先重新设计预见 forecast worker 并评审，通过后再接新链；其余 manifest + 契约/投影 |
| 吴涵晶 | hot_burst、选股 Agent（app-api） | manifest + 契约/投影；选股 Agent 只做边界/消费，不碰 agent-py |
| 李俊良 | alert、stock_trace、insight_worker（自选股洞察归因） | manifest + 契约/投影；stock_trace 影子归档 |
| 徐思云 | event、知识图谱 | event 先出评估报告；manifest + 契约/投影 |
| 高婧雯 | stock、个股情报、个股详情页（含前端实现）、业绩预测、业绩报告 | manifest + 契约/投影；个股情报/详情按 app-api 消费边界接入 |
| 林晓研 | trend_score、即时通知、前端组件库、市场恐慌贪婪指数 | trend_score 按作业包接入；其余消费侧接入；影子数据不进正式页面 |

## 7. 红黄绿与门禁（摘录）

| 区域 | 目录 | 修改权限 | 门禁 |
|---|---|---|---|
| 红区 | `research/`、`graph/` | 平台 owner（尹辰）主改 | 平台 owner + 跨层契约 review + 回放；组长自己改红区需他人交叉 review |
| 黄区 | `projection/`、`memory/`、`tools/`、`domain/`、`common/`、`prompts/shared` | capability owner 主改 | 平台联审 + 受影响 profile 回放 |
| 绿区 | `agents/workers/<name>.py`、`prompts/workers/<name>.py`、该 worker tests、manifest | 功能 owner 自主 | 本功能契约、测试、降级、影子通过 |

完成定义：D1 接入完成（代码合并、测试绿、flag 关）≠ D3 正式 owner；D2 必须有影子归档 + 双栏 + `flag_gate` exit 0；D4 才删旧链。

## 8. 已确认安排

- **高婧雯**：个股详情页前端实现已由高婧雯负责（产品 owner 与前端实现同一人）；原承接人陈菲已退出团队，其名下不再保留任何 worker/功能。
- **林晓研**：新增 `trend_score`（趋势股评分）worker 归属，按统一作业包接 D1/D2。
- **王昌泽**：预见 forecast worker（原大盘预判，复用 `domain/prediction`）为独立 agent，不占 16 worker 名单；本轮先重新设计并评审（定位/输入输出/工具/血缘），评审通过后再接新链；板块级 `sector_prediction` 不在此次调整内。
- **项目工作台**：所有成员统一通过 SSH 隧道访问服务器 8899（`ssh -L 8899:127.0.0.1:8899 aistock@121.37.46.229`）；详见规范 §8.5 与任务表 §10。
- 其余 worker/功能负责人已确认，无空位。
- 飞书 Base：本轮 review / trend_score / 预见 forecast worker 已同步；后续人事变更仍需同步。
