# 风口龙头（wind_leader）旧链逻辑探查

- 功能 ID：`wind_leader`（风口领涨 / 风口龙头）
- 负责人：（待填）
- 旧文件：
  - 数据/分析（TS，线上主力）：`aistock-app-api/src/modules/monitor/WindLeaderAnalyzerService.ts`、`WindLeaderService.ts`、`RotationBoardStore.ts`、`windLeaderController.ts`
  - 分析（Python，播报链路）：`aistock-agent-py/src/aistock_agent/agents/workers/wind_leader.py`、`prompts/workers/wind_leader.py`、`tools/sector_tools.py`
- 探查日期：2026-11-27

---

## 1. 三句话版

- 什么时候跑：每天收盘后凌晨 3 点自动跑一次全量分析；另在工作日 9 点播报链路里再跑一次「分析 + 播报」；盘中每个整点刷新「今日风口榜」缓存。
- 回答什么问题：现在哪些板块是风口（反复上榜、涨幅靠前）、能持续多久（长线还是短线）、每个风口的龙头股是哪只、产业链上下游还有哪些股值得关注。
- 最值钱的判断经验：龙头股排序「涨停 → 连板数 → 涨幅 → 成交额 → 流通市值」，且候选必须命中板块成分集合，否则宁可不给龙头也不把无关股票硬塞进去。

---

## 2. 大白话版

这个功能做一件事：**每天收盘后，帮用户把「最近哪些板块在反复走强、哪个是龙头、还能不能持续」梳理成一张风口榜，并顺着产业链把上下游的股票也列出来。**

**它什么时候跑？** 收盘后凌晨 3 点自动跑一遍全量分析（只在交易日跑，周末节假日跳过）。另外工作日早上 9 点还有一条「播报」链路，会再调一次分析然后把结果念成播报。盘中每个整点（9 点到 15 点）刷新「今日风口榜」的缓存。用户也可以在后端点按钮手动重跑。

**谁在看？** 手机 App 和网页都有入口。网页首页有一块「风口」面板；App 有「风口龙头」页面和「今日风口榜」；点任意一个板块能进详情页，看到龙头股、上下游股票和一张产业链流向图。用户一般在开盘前或者盘中看。

**要回答什么？** 三个问题：现在哪些板块是风口；这个风口是长线（能持续一个月以上）还是短线（就热几天）；每个风口的龙头股是哪只。

**数据从哪来？** 板块的涨跌排名和每日涨跌幅（同花顺的板块轮动榜 + 板块指数日 K 线）；板块的实时涨跌和成交额（同花顺实时盘口）；板块成分股名单和龙头股（同花顺概念页爬虫）；个股的资金流向、涨停、换手率、市值（Tushare 数据）。

**分几步做完？** 大致五步：
1. 数一下过去 120 个交易日里，每个板块上过几次「涨幅榜」，挑出两个候选池——「长线候选」（120 天里上榜至少 8 次）和「短线候选」（最近 10 天里至少上榜 1 次），各取前 16 个，重合的合并去重。
2. 对每个候选板块，找出它对应的行业，再顺着产业链找出上游和下游行业。
3. 让大模型判断：这个板块长线能持续多少天、置信度多高、短线热度多高、现在处于哪个热度阶段。
4. 在相关行业里给个股打分选股（趋势、资金、概念、风险四个维度加权）。
5. 最后选龙头股，拼出流向图，把整份结果写进一个快照文件。

**哪里要「看情况」？** 最关键的三处：
- 长线风口要求「预计持续 30 天以上、且置信度不低于 50%」；短线要求「预计至少 1 天、热度不低于 30%」。
- 选龙头股时按固定顺序比：先比谁涨停，再比连板数，再比涨幅，再比成交额，最后比流通市值。
- 选股时，流通市值低于 20 亿的直接跳过（盘子太小容易被操纵）；换手率超过 12% 算「过热」，进入高潮期。

**什么时候会缩水？** 外部数据抓不到（同花顺或 Tushare 挂了）时，会退回到一套写死的规则给个保守判断，或者干脆保留上一次的有效结果不覆盖；大模型没配密钥、超时、或者返回一堆乱码解析不了时，就改用写死的规则引擎。今日风口榜如果实时数据取不到，就回退到最近一个交易日的收盘榜；涨跌幅拿不到就显示「不可用」，绝不拿昨天的涨幅冒充今天。

### 负责人确认

> 硬门槛：以下 7 项由功能负责人逐条打勾，没有「不确定」才验收。

| 项 | 对 | 大致对但有错 | 不确定 |
|---|---|---|---|
| 触发时间 | ☐ | ☐ | ☐ |
| 用户看到的位置 | ☐ | ☐ | ☐ |
| 要回答的问题 | ☐ | ☐ | ☐ |
| 数据来源 | ☐ | ☐ | ☐ |
| 步骤顺序 | ☐ | ☐ | ☐ |
| 关键判断 | ☐ | ☐ | ☐ |
| 缩水处理 | ☐ | ☐ | ☐ |

---

## 3. 触发与调度

「风口龙头」其实有**两条旧链、四个触发入口**：

| 入口 | 触发方式 | 时区/守卫 | 代码位置 |
|---|---|---|---|
| 全量分析（TS 引擎） | 每天 `0 3 * * *`，函数内交易日守卫 | Asia/Shanghai，非交易日直接 return | `aistock-app-api/src/index.ts:812-826` |
| 板块轮动榜同步（数据底座） | 每天 `35 15 * * *`，`runIfTradingDay` 守卫 | Asia/Shanghai | `aistock-app-api/src/index.ts:985-993` |
| 今日风口榜缓存预热 | 交易日盘中每小时 `5 9-15 * * 1-5`，`isAShareTradingTime` 守卫 | Asia/Shanghai | `aistock-app-api/src/index.ts:999-1016` |
| 分析 + 播报（Python 引擎） | 每天 `0 9 * * 0-4`，`is_trading_day` 守卫 | Asia/Shanghai（`scheduler_timezone`） | `aistock-agent-py/src/aistock_agent/services/scheduler.py:258`、`config.py:204` |

补充入口：

- **手动全量分析**：`POST /api/cn/wind-leaders/refresh` → `runFullAnalysis`（`windLeaderController.ts:158-189`）。非交易日只警告不阻断（`windLeaderController.ts:161-165`）。
- **启动回填**：服务启动时异步 `syncRotationHistory()` 回填近 140 个交易日（`index.ts:1903`）。
- **旧 Python 引擎推送兼容口**：`POST /api/internal/wind-leaders`（需内部 token）→ `WindLeaderService.saveData`（`windLeaderController.ts:131-152`）。这是已废弃的旧引擎写入路径，现在只作兼容保留。

**时区**：全部 cron 显式 `{ timezone: 'Asia/Shanghai' }`（`index.ts` 各 cron；agent-py `config.py:205`）。

**交易日判定**：app-api 侧唯一事实源 `trading_calendar` 表（经 `isAShareTradingDay` / `isAShareTradingTime` / `runIfTradingDay` 守卫）。agent-py 侧 `is_trading_day(shanghai_today())`（`scheduler.py:1438`）。

**幂等键（同一天重复触发会不会重复发）**：

- `board_rotation_daily`：主键 `(trading_date, board_code)`，`ON CONFLICT ... DO UPDATE`（`RotationBoardStore.ts:417-423`）；且 `replaceRotationRows` 先按日期 DELETE 再 INSERT，避免新旧两套榜并存（`RotationBoardStore.ts:397-432`）。
- 风口快照 `hot-sectors.json`：`saveData` 整体覆盖文件（`WindLeaderService.ts:1086-1099`）；但**空结果不覆盖旧数据**（`WindLeaderAnalyzerService.ts:4215-4221`）。
- Python 播报报告：`node_api.save_analysis_report(report_type="wind_leader")` upsert（`wind_leader.py:101-106`）。
- 今日风口榜：Redis 缓存 `wind_leaders_today_v2`，盘中 60s / 收盘 600s TTL（`WindLeaderService.ts:539-544`）。

**上游依赖与迟到**：Python 引擎预检 `ensure_data_available` 会检查 `/internal/wind-leaders` 是否为空，为空则触发 `/api/cn/wind-leaders/refresh` 后重试（`wind_leader.py:48-59`）；重试次数在 `data_guard.py`（此处为「最多重试 3 次」注释，实际次数**未核实**，见未核实清单）。

---

## 4. 数据来源清单

| 数据 | 业务含义 | 关键字段 | 时点口径 | 更新频率 | 缺失时表现 |
|---|---|---|---|---|---|
| `board_rotation_daily` 表 | 板块轮动榜（每日涨/跌前10） | `trading_date`、`board_code`、`up_rank`、`down_rank`、`pct_change` | `trading_date` = 该榜单的交易日；`pct_change` = 当日涨跌幅% | 每日 15:35 增量同步 | 单板块日线拉取失败忽略；池空则跳过同步（`RotationBoardStore.ts:470-472`、`486-488`） |
| hotCirclePlate mrpm 接口 | 近30日每日完整涨/跌榜（官网同款） | `mrpm.up/down[].datetime`、`stocks[].stockcode/stockname` | `datetime` = 交易日 YYYY-MM-DD；`up` 数组第1名→第10名，`down` 数组第10名→第1名 | 每日 15:35 拉取 | 失败返回空 pool/mrpm，回退 Tushare 全量池（`RotationBoardStore.ts:142-173`、`getBoardPool:74-115`） |
| 同花顺 last.js | 板块指数历史日 K（约140交易日） | date,open,high,low,close,volume,amount | 日期 YYYYMMDD = 历史收盘日 | 按需拉取，1h/30s 缓存 | 单板块失败忽略（`RotationBoardStore.ts:486-488`） |
| 同花顺 today.js | 板块指数当日实时价/成交额 | `1`=日期、`11`=现价、`19`=成交额 | 盘口日期；非交易日/盘前会返回「上一交易日」→ 判 stale | 按需拉取，30s 内存缓存 | 解析失败返回 null（`RotationBoardStore.ts:604-632`、`679-699`） |
| 同花顺概念页 `basic.10jqka.com.cn/48/<code>` | 概念板块成分股 + 龙头股 | topStock 隐藏字段、concept_data、龙头股表格 | 页面快照（抓取时刻） | 每次全量分析爬取 | 爬取失败回退 API 成分接口（`WindLeaderAnalyzerService.ts:3776-3802`） |
| Tushare `ths_index` / `ths_daily` | 板块指数映射 + 板块日线（算月线/MA60/量能） | name→ts_code、trade_date、close、vol、turnover_rate | trade_date = 交易日（EOD，日线倒序返回） | 按需拉取，映射24h缓存 | 无映射/无数据/异常 → 返回默认（`WindLeaderAnalyzerService.ts:374-534`） |
| Tushare `limit_list_ths` / `moneyflow_ths` / `daily_basic` / `daily` | 涨停/连板、主力资金、换手/市值、近10日日线 | status、lu_desc、net_mf_amount、mf_5day、turnover_rate、circ_mv、amount | trade_date = 交易日 | 全量分析时批量拉取 | 取不到按 0 处理（`fetchTushareEnhancement` 及选股各处 `?? 0`） |
| `trend_scores` 表 | 趋势股评分（长线龙头用） | score、label、ma60_excluded、score_date | score_date = 评分日 | 凌晨2点批量评分 | 无命中返回 null → 回退 main_stocks 评分最高（`queryTopTrendScore:202-239`） |
| `stocks` 表 | 个股基础信息（行业） | symbol、name、industry | — | — | 无命中行业回退概念名 |
| `hot-sectors.json` 文件 | 风口分析快照（唯一存储） | update_time、hot_sectors[] | update_time = 分析生成时间（上海时间） | 凌晨3点全量分析覆盖写 | 读取失败返回缓存值或 null（`WindLeaderService.ts:171-189`） |
| `hot_block_list` 接口（旧） | 5日涨幅榜（legacy 降级源） | block_list、zf5 | — | DB 空时降级 | 见 `fetchBlockRotationDataLegacy:1258` |

**时点口径特别提示（旧链最常见问题）**：`today.js` 的日期在盘前/非交易日会返回「上一交易日」，代码显式判 `stale` 并把涨跌幅/成交额置 null，只保留 `latest_change_pct` 供收盘兜底（`RotationBoardStore.ts:644-672`）。Tushare 日线是 EOD（收盘后才有），盘中拉取仍停在上一交易日，所以「今日领涨股补全」必须先校验日线交易日 === 榜单交易日（`WindLeaderService.ts:919-921`）。

---

## 5. 处理流程（分步）

### 5.1 TS 全量分析引擎（`WindLeaderAnalyzerService.runFullAnalysis`）

| 步骤 | 输入 | 做什么 | 输出 | 失败会怎样 | 类型 |
|---|---|---|---|---|---|
| 1. 识别候选池 | 板块轮动榜统计（freq120/freq10/freq_delta/avgZf5/latestZf5） | 双池预筛 + 双轨选板，各取 top16 并集去重 | `hotConcepts[]` | 候选池空 → 返回空榜，不再降级重试 | 纯计算 |
| 2. 爬成分股/龙头 | 概念页 HTML | 并发爬概念成分股 + 龙头股（4 策略） | 成分集合、龙头候选 | 爬失败回退 API 成分接口 | 查数据 |
| 3. 行业映射 | 概念成分股 | 概念→强关联行业 + 上下游传导 | `industryResult`、`transmission` | 行业板块（881xxx）改走知识图谱产业链 | 查数据+纯计算 |
| 4. AI 研判 | 板块数据 + 传导 + 月线信号 | 调模型判断长短线持续性/热度 | `AiAnalysis`（14字段JSON） | 无密钥/超时/解析失败 → 规则引擎 | 调模型 |
| 5. 选股 | 行业成分股 + Tushare 增强 | 12因子四维打分选股 | `main_stocks/upstream/downstream` | 市值<20亿跳过；总分<15跳过 | 纯计算+查数据 |
| 6. 龙头股 | 爬取候选 + 成分集合 | 成分校验 + 排序选龙头 | `leading_stock_info` | 爬取全剔除→成分榜→fallback | 纯计算 |
| 7. 组装 + 保存 | 全部字段 | 双榜合并 top8+top8、拼流向图、写文件 | `hot_sectors[]` | 空结果不覆盖旧数据 | 纯计算 |

### 5.2 「今日风口榜」读路径（`WindLeaderService.getTodayHotSpots`）

| 步骤 | 输入 | 做什么 | 输出 | 失败会怎样 | 类型 |
|---|---|---|---|---|---|
| 1. 当日榜 | mrpm 当日涨榜前10 | 取当日涨幅榜排名 | `ranking` | mrpm 缺当日 → 回退收盘榜 | 查数据 |
| 2. 补实时涨跌幅 | today.js 盘口 | source=realtime 才填，否则 null | 涨跌幅/成交额/来源 | stale 不冒充今日 | 查数据 |
| 3. 过滤下跌板块 | 涨跌幅 | 涨跌幅<=0 的剔除（未知保留） | 过滤后榜 | 过滤后为空返回空数组 | 纯计算 |
| 4. 挂龙头股 | hot_sectors 快照 | 按板块名精确匹配龙头 | `leading_stock` | 匹配不到 → 用成分股当日涨幅第一补 | 纯计算+查数据 |
| 5. 切片返回 | 整份20条 | 按 limit 切片 | 榜单 | — | 纯计算 |

### 5.3 模型调用明细

**调用 1：TS 引擎 `aiAnalyzeSector`（每个候选板块各调一次）**

- prompt 角色：`role: 'user'`（无独立 system 消息，整个 prompt 作为 user 消息，`WindLeaderAnalyzerService.ts:2431`）。
- 输入：`buildAiPrompt` 拼装的概念名、评分、120日上榜次数、近10日上榜、今日涨幅、领涨股、涨跌家数、MA60/月线、量能/换手/涨停家数/连板、上下游传导（`buildAiPrompt:2357-2383`）。
- 输出：**结构化 JSON**（14 字段：`long_term_days`、`long_confidence`、`logic_type`、`long_reason`、`driver_type`、`short_term_days`、`short_heat`、`heat_stage`、`short_reason`、`persistence_reason`、`heat_transfer`、`transfer_direction`、`transfer_reason`、`risk_warning`）。
- 解析失败：先剥 ```` ``` ```` 代码块，再 `JSON.parse`；天数 clamp 到 `[0,120]` / `[0,30]`（`WindLeaderAnalyzerService.ts:2457-2474`）。JSON 截断→提高 max_tokens 重试一次；连接错误/401→标记 AI 不可用；最终仍失败→**规则引擎 `ruleBasedAnalysis`**（`aiAnalyzeSector:2477-2493`）。

**调用 2：Python 引擎 `wind_leader.run`（播报链路，每天9点一次）**

- prompt 角色：`SystemMessage(WIND_LEADER_ANALYST_PROMPT)` + 最近 5 条历史消息（`wind_leader.py:68-70`）。
- 输入：`get_wind_leaders` 工具返回的「长线链简报 + 短线链简报」文本（`sector_tools.py:90-129`）。
- 输出：**自由文本**（ReAct 循环），最终回复应为一整段 JSON（`display_report{summary,details,stocks,risks}` + `podcast_brief`）。
- 解析：`parse_dual_layer_response` → `is_dual_layer_valid`；无效 → `repair_dual_layer_with_llm`（二次模型调用修复）；修复失败 → 用 LLM 原文填充 summary 降级（`wind_leader.py:82-100`）。

---

## 6. 规则与阈值清单（旧链最值钱的部分）

### 6.1 候选池 / 榜单

| # | 规则/阈值 | 具体值 | 作用 | 触发条件 | 代码位置 | 归到新链 | 备注 |
|---|---|---|---|---|---|---|---|
| 1 | 长线统计窗口 | 120 交易日 | freq120 口径 | — | `WindLeaderAnalyzerService.ts:2504` | 确定性能力 | 60日只算波段不算长线 |
| 2 | 长线池门槛 | freq120 ≥ 8 | 入长线池 | 涨幅榜上榜次数 | `:2510` | 确定性能力 | 注释：由16等比下调，原因见注释 |
| 3 | 短线池门槛 | freq10 ≥ 1 | 入短线池 | 近10日涨幅榜上榜≥1 | `:2517` | 确定性能力 | 由「不设门槛」收紧为1 |
| 4 | 双池预筛 | 长线∪短线，交集两链都跑 | 选候选 | — | `:1548-1554` | 确定性能力 | |
| 5 | 双轨选板各取 | topN=16 | 每池选前16 | — | `runFullAnalysis:3696` | 确定性能力 | |
| 6 | 长线轨排序 | 评分降序 | — | freq120主导 | `rankTrack:1561-1570` | 确定性能力 | |
| 7 | 短线轨排序 | freq10 降序，相同按评分 | — | — | `:1568` | 确定性能力 | 必须按 freq10，否则短线语义丢失 |
| 8 | 双榜合并 | 长线top8 + 短线top8，name 去重 | 最终≤16板块 | — | `applyDualRankings:2544-2569` | 确定性能力 | none 板块保留末尾 |
| 9 | 长线榜排序 | long_term_days 降序，同按 freq120 | — | — | `:2546-2550` | 确定性能力 | |
| 10 | 短线榜排序 | freq10 降序，同按 short_heat | — | — | `:2554-2561` | 确定性能力 | |
| 11 | 初始评分公式 | freqScore×4 + avgChange×2 + latestChange×1 | 长线轨评分 | freqScore=min(10, freq120×1.2)；avgChange=min(10, |avgZf5|×1.5)；latest=min(10, |latestZf5|×1.0) | `:1593-1596` | 确定性能力 | |
| 12 | 最终评分公式 | freqScore×6 + avgChange×2.5 + latestChange×1.5 | 覆盖初始评分 | 领涨股补充后 | `:1742-1745` | 确定性能力 | 与第11条是两次不同计算 |
| 13 | 板块综合分（泡泡大小） | freq120×5 + avg_change×3 + today_change×2 | 前端泡泡图 | — | `:4172-4176` | 确定性能力 | |

### 6.2 长短线周期判定

| # | 规则/阈值 | 具体值 | 作用 | 代码位置 | 备注 |
|---|---|---|---|---|---|
| 14 | 长线天数下限 | 30 天 | cycle=long 条件之一 | `:2497` | |
| 15 | 长线置信度下限 | 0.5 | cycle=long 条件之一 | `:2498` | |
| 16 | 短线天数下限 | 1 天 | cycle=short 条件之一 | `:2499` | |
| 17 | 短线热度下限 | 0.3 | cycle=short 条件之一 | `:2500` | |
| 18 | 换手过热阈值 | 12% | 换手>12 判过热 | `:2501`、`buildAiPrompt:2323` | |
| 19 | 频次变化率陡升阈值 | 1.5 | freq_delta≥1.5 判「陡升」 | `:2502`、`buildAiPrompt:2322` | |
| 20 | cycle 推导 | long_term_days≥30 且 conf≥0.5 → long；short_term_days≥1 且 heat≥0.3 → short；都满足→both；都不→none | 最终风口属性 | `deriveCycle:2524-2530` | none 不再无条件归 short |

### 6.3 龙头股选择

| # | 规则/阈值 | 具体值 | 作用 | 代码位置 | 备注 |
|---|---|---|---|---|---|
| 21 | 龙头排序 | 涨停 → 连板数 → 涨幅 → 成交额 → 流通市值 | 全平手保持原序 | `isBetterLeadingCandidate:3357-3372` | 市值仅兜底 |
| 22 | 成分校验 | 候选必须命中板块成分集合 | 剔无关股 | `rankLeadingStockCandidates:3380-3394` | 成分集合空时不剔除 |
| 23 | 涨停近似阈值 | 主板≥9.8%、300/301/688/689≥19.8%、43/83/87/92≥29.8% | 无 limit 记录时兜底判涨停 | `isApproxLimitUp:3401-3406` | 各留0.2%余量 |
| 24 | 连板解析 | `N天M板`→M；`首板`→1；无→0 | 连板数 | `parseBoardCount:3409-3414` | |
| 25 | 爬取候选上限 | slice(0,30) | 最多30只 | `extractLeadingStock:3589` | 需过A股代码校验 |
| 26 | 龙头回退链 | crawler → constituent_rank → fallback(main_stocks评分最高) | 兜底 | `extractLeadingStock:3598-3643` | match_source 标识来源 |
| 27 | 龙头股评分 | 基础60 + min(15, |changePct|×2) + 涨停+10 | main_stocks 里龙头股评分 | `:3950-3953` | 与第30条选股分不同 |

### 6.4 选股打分（`selectStocksFromIndustry`，12因子四维）

| # | 规则/阈值 | 具体值 | 作用 | 代码位置 |
|---|---|---|---|---|
| 28 | 市值过滤 | 流通市值 < 20 亿（circ_mv<200000 万元）跳过 | 剔易被操纵小盘 | `:2919` |
| 29 | 四维权重 | 趋势40% + 资金30% + 概念20% + 风险10% | 加权求和 | `:2927`、`:3106` |
| 30 | 总分门槛 | totalScore < 15 跳过 | 剔低分 | `:3109` |
| 31 | 当日涨幅因子 | ≥9.5→25；≥5→15+min(10,(x-5)×2)；≥2→8+(x-2)×2.33；>0→x×4；≤0→max(0,3+x) | 趋势分 | `:2932-2942` |
| 32 | 连续上涨因子 | ≥7天→25；≥5→20；≥3→12+(n-3)×4；≥1→4 | 趋势分 | `:2946-2954` |
| 33 | 涨停/连板因子 | 4板+→30；3板→27；2板→24；首板→18+min(12,封板率/10×2) | 趋势分 | `:2958-2966` |
| 34 | 20日涨幅因子 | ≥30%→20；≥15→14；≥5→8；≥0→3；≥-10→1 | 趋势分 | `:2981-2991` |
| 35 | 主力净流入占比因子 | ≥20→25；≥10→18；≥5→12；≥0→5；≥-5→2 | 资金分 | `:3001-3011` |
| 36 | 5日主力净额因子 | ≥5亿→25；≥2亿→16+(x-2)×3；≥0.5亿→8+(x-0.5)×5.33；<0.5亿→x×16 | 资金分 | `:3016-3026` |
| 37 | 换手率因子 | 3-5→25；5-7→22；7-10→18；2-3→15；1-2→8；10-15→10；0-1→3；15-25→4；>25→0 | 资金分 | `:3031-3048` |
| 38 | 量比因子 | ≥3→25；≥2→18+(x-2)×7；≥1.5→10；≥1→5；>0→2 | 资金分 | `:3052-3062` |
| 39 | 概念共振因子 | 属概念成分→60 | 概念分 | `:3069-3072` |
| 40 | 板块联动因子 | 板块连涨且个股涨→40；仅板块连涨→15；个股涨>3→20 | 概念分 | `:3076-3082` |
| 41 | 风险减分 | 涨>7且换手>20→-40；涨>5且换手>15→-25；涨>3且换手>10→-10 | 风险分（基准50） | `:3088-3094` |
| 42 | 资金流出减分 | 涨且5日资金<0且占比<-5→-20；涨且5日资金<0→-8 | 风险分 | `:3097-3101` |

### 6.5 技术面信号（长线/短线证据）

| # | 规则/阈值 | 具体值 | 代码位置 |
|---|---|---|---|
| 43 | 月线多头 | 需≥13个月；latest>MA5>MA10 且 latest>prev>prev2 且 latest>去年同期 | `isMonthlyBullish:303-312` |
| 44 | 月线分级 | strong=近3月连续多头；weak=近6月多头≥4且最近1月多头；需≥16月 | `classifyMonthlySignal:348-359` |
| 45 | MA60 位置 | >+2% 站上；<-2% 跌破；否则贴近 | `calcMa60Status:434-443` |
| 46 | 量能趋势 | 近5均量/前5均量：>1.2放量、<0.8缩量、否则平量 | `calcVolTrend:446-455` |
| 47 | 频次变化率 | 近5日/前5日上榜天数；前5日=0且近5>0→99 | `calcFreqDelta:458-464` |

### 6.6 规则引擎降级（AI 不可用时的写死逻辑）

| # | 规则/阈值 | 具体值 | 代码位置 | 备注 |
|---|---|---|---|---|
| 48 | 极高频档 | freq≥16 且 avgChange>1.5 → 90天/置信0.85 | `ruleBasedAnalysis:2596` | 注释称「按60日8/6/4等比对齐为16/12/8」，但实际最低档是 freq≥8 |
| 49 | 高频档 | freq≥12 且 avgChange>2 → 60天/置信0.8 | `:2602` | |
| 50 | 中频档 | freq≥8 且 avgChange>1 → 30天/置信0.5 | `:2608` | |
| 51 | 兜底 | 其余 → 持续性存疑 | `:2614-2616` | |
| 52 | 热度传递 | max(上游factor)>0.5 或 max(下游factor)>0.5 → 有传递 | `:2626` | |
| 53 | 风险提示 | freq<4 → 追高风险；否则关注量能 | `:2641` | |
| 54 | 逻辑类型推断 | 板块名含政策关键词→政策；业绩关键词→业绩；否则沿用 | `inferRuleLogicType:2579-2583`、`2574-2576` | 关键词表见文件 |

### 6.7 今日风口榜（读路径）

| # | 规则/阈值 | 具体值 | 代码位置 |
|---|---|---|---|
| 55 | 过滤下跌板块 | change_pct ≤ 0 剔除（null 保留） | `dropNonRisingBoards:803-808` |
| 56 | 龙头匹配 | 板块名精确匹配；code 与 leading_stock 名不一致时不用 | `resolveLeadingStock:592-608` |
| 57 | 龙头补全 | 空/负/缺失时用成分股当日涨幅第一（仅涨幅更高才替换） | `fillLeadingStocksFromTopGainers:637-653` |
| 58 | stale 守卫 | 快照早于交易日或同日<09:30 → 清空龙头涨幅 | `isHotSectorsSnapshotStale:666-675` |
| 59 | 日线交易日校验 | 成分股日线交易日 !== 榜单交易日 → 不补 | `WindLeaderService:919-921` |
| 60 | 收盘兜底 | 轮动榜 pct 优先 → stale盘口最近收盘 → unavailable | `getAnalysis:830-868` |

---

## 7. 输出与前端依赖

### 7.1 最终产物

两个出口，产物不同：

1. **`GET /api/cn/wind-leaders`** 返回 `hot_sectors[]`（每条含 code/name/cycle/freq120/freq10/freq_delta/avg_change/today_change/today_change_source/today_change_date/amount/leading_stock/leading_stock_info/main_stocks/upstream_stocks/downstream_stocks/flow_data/ai_analysis/long_leader 等）。
2. **`GET /api/cn/wind-leaders/today`** 返回 `{trading_date, is_live, update_time, source, boards[]}`，每条 board 含 `board_code/board_name/rank/change_pct/amount/change_source/leading_stock{code,name,change_pct}`。

### 7.2 前端在用字段（必须列全，否则新链漏字段会空白）

网页端 `WindLeaderPanel.vue` 实际消费（据 `aistock-frontend/src/modules/home/components/WindLeaderPanel.vue`）：

- `sector.name`、`sector.today_change`（null 显示 `--`）、`sector.ai_analysis.persistence`（含「长期/中期」判断标签）、`ai_analysis.transfer_direction`、`transfer_reason`、`persistence_reason`、`risk_warning`。
- `sector.long_leader`（第一候选龙头）、`sector.leading_stock_info`（第二候选）、`sector.main_stocks`（按评分补候选）。
- `stock.code`、`stock.name`、`stock.today_change`（列表项）。
- `sector.main_stocks` / `upstream_stocks` / `downstream_stocks` 三个表格分别渲染（`:152-205`）。

App 端 `leaders.vue` / `sector-detail.vue`（`aistock-app-frontend`）复用同一详情结构（详情接口 `getTodayHotSpotDetail` 返回与 `hot_sectors` 同构对象，见 `WindLeaderService.ts:980-1037`）。

### 7.3 必填/可空/条数限制

- `cycle`：`short|long|both|none`（`WindLeaderService.ts:736` 读时兜底为 `short`，但分析端可产出 `none`）。
- `today_change` / `today_change_date`：可空，`unavailable` 时 `today_change_date=null`，前端显示 `--`（`:743-746`）。
- `amount`：可空，数据文件里为 0 时兜底 0（`:747`）。
- `main_stocks` 最多 5 只（`finalMainStocks = uniqueMain.slice(0,5)`，`WindLeaderAnalyzerService.ts:4050`）。
- `upstream_stocks` / `downstream_stocks` 各最多 6 只（`:4141-4142`）。
- 榜单 limit：`/wind-leaders` 默认 8（上限 20），`/today` 默认 10（上限 20），`/board-kline` days 默认 120（上限 120）。

---

## 8. 降级与异常

| 场景 | 旧链怎么处理 | 用户看到什么 |
|---|---|---|
| 关键数据缺失（板块轮动榜 DB 空） | 回退旧 `hot_block_list` 接口（`fetchBlockRotationData:1248-1254`） | 榜单可能偏离网页口径 |
| 板块池空 | 跳过同步返回 0（`RotationBoardStore.ts:470-472`） | 无轮动榜数据 |
| 部分数据缺失（单板块日线/成分股抓取失败） | 忽略该板块或回退 API（`:486-488`、`runFullAnalysis:3776-3802`） | 该板块可能缺龙头/成分 |
| 模型未配置密钥 | 直接走规则引擎（`aiAnalyzeSector:2399-2406`） | 仍是风口榜，但研判偏保守 |
| 模型超时（90s） | 抛错→规则引擎（`:2424`、`:2490`） | 同上 |
| 模型输出无法解析 | 剥代码块→JSON.parse→截断提高 max_tokens 重试→规则引擎（`:2457-2493`） | 同上 |
| 数据互相矛盾（板块大涨但领涨股大跌/旧快照正涨幅） | 清空龙头涨幅用当日成分股第一替换；校验成分股日线交易日（`WindLeaderService.ts:637-688`、`:909-921`） | 领涨股涨幅显示当日值或 `--` |
| 重复触发 | 空结果不覆盖旧数据；DB 幂等 upsert；Redis 缓存 TTL | 不重复发、不丢历史 |
| 分析结果为空 | `runFullAnalysis` 不写文件、保留上次有效数据（`:4215-4221`） | 展示上次结果（可能已过期，无「过期」标记） |

**`try/except` 吞异常后返回空值/默认值的地方（最易被误当「正常逻辑」）**：

- `WindLeaderService.loadData` 读文件失败 → 返回 `cachedData`（`:185-188`）。
- `getAnalysis` 行情增强整体 try/catch → warn，不中断返回（`:770-872`）；收盘兜底 try/catch → 全部置 `unavailable`（`:860-867`）。
- `readTodaySnapshot` 缓存解析失败忽略、build 失败返回 null（`:947-963`）。
- `loadBoardConstituents` 失败返回 `[]`（`:1040-1057`）。
- `getBoardPool` hotCirclePlate 失败回退 Tushare，Tushare 失败返回 `[]`（`:74-115`）。
- `fetchHotCirclePlate` / `fetchBoardRealtime` / `fetchMrpmTodayRanking` / `fetchBoardKline` 失败返回 null/空（`:169-172`、`:695-698`、`:750-753`、`:577-580`）。
- `syncRotationHistory` 单板块日线失败 `catch {}` 静默（`:486-488`）。
- `queryTopTrendScore` 失败返回 null（`:235-238`）。
- `confirmLongTermMonthly` / `fetchLongEvidence` / `fetchShortEvidence` 失败返回 `none`/默认（`:398-401`、`:483-486`、`:530-533`）。
- `aiAnalyzeSector` 失败 → 规则引擎（`:2490`）。
- Python `wind_leader.run` 整体 try/except → 返回「风口龙头分析暂时不可用」（`wind_leader.py:116-118`）；`_archive_wind_leader` 失败 warn（`:129-131`）。

---

## 9. 旧链已知问题（不要搬的部分）

1. **两条引擎产出同一功能、模型与 prompt 不一致**：TS 引擎用 `gpt-4o-mini` 单次 JSON 完成（14 字段），Python 引擎用 `deep_think` 的 ReAct + 双层 JSON。`/api/cn/wind-leaders` 读 TS 数据，播报链路读 Python 报告。两者对「长线/短线」的措辞和字段口径不统一（如 Python prompt 里写 `freq60`/`freq20`，但工具实际不返回这两个字段——`prompts/workers/wind_leader.py:43-51` 与 `sector_tools.py:106-119` 不一致）。
2. **Python 引擎输出已退化为占位文本**：`docs/agent-outputs/wind_leader/` 下多份归档内容仅为「风口分析结果」四个字（如 `2026-11-27-0222-analysis.md`），说明该 worker 的 deep_think 链路目前产不出有效正文（根因**未核实**，可能 ReAct 未完成 / 最终消息提取为空被兜底）。这条链路不应被当作「正常产出」搬进新链。
3. **规则引擎门槛与常量不一致**：`ruleBasedAnalysis` 用 freq 16/12/8 三档（`:2596-2608`），但 `LONG_POOL_MIN_FREQ` 已改为 8（`:2510`），且 `buildAiPrompt` 里仍写「120日上榜≥16次」（`:2345`）。同一份「长线门槛」在三个地方三个值，注释口径过时。
4. **空结果不覆盖旧数据导致无过期标记**：连续多日外部 API 失败时，前端会持续展示旧快照，`today_change_source` 只能标「不可用」，没有「这份数据是哪天」的强提示（`WindLeaderAnalyzerService.ts:4215-4221`）。
5. **评分公式存在两套且权重注释与代码不完全一致**：初始评分权重 4/2/1（`:1596`），领涨股补充后覆盖为 6/2.5/1.5（`:1745`），注释写「频次60%+平均25%+最新15%」（`:1740`）与 6/2.5/1.5 归一后（60/25/15）恰好对应，但初始 4/2/1 无注释说明用途差异。
6. **AI 降级为规则引擎对用户不可见**：用户无法区分某板块是「大模型研判」还是「写死的规则判断」，规则引擎的 `long_reason`/`short_reason` 是模板文案（`ruleBasedAnalysis:2596-2616`），新链应显式标注证据来源。

---

## 10. 七角色映射（只归类，不设计）

| 角色 | 含义 | 这里有什么 |
|---|---|---|
| Trigger | 何时启动、幂等键 | 03:00 全量 cron（交易日守卫）、09:00 播报 cron、15:35 轮动同步、盘中每小时今日榜预热、启动回填；幂等键 = `(trading_date, board_code)`、`hot-sectors.json` 覆盖写、`wind_leaders_today_v2` 缓存 |
| 确定性能力 | 可计算、可复现的规则/算法 | 候选池门槛（8/1）、双轨选板、cycle 推导（30/0.5/1/0.3）、龙头排序（涨停→连板→涨幅→成交额→市值）、12因子四维选股、月线/MA60/量能/频次变化率、规则引擎降级 |
| 证据适配 | 权威数据转带来源和时点的证据 | 板块轮动榜（up/down_rank + pct_change + trading_date）、today.js/last.js 时点（realtime/stale 区分）、Tushare 日线（EOD 交易日校验）、成分股集合 |
| 分析师 | 解释不确定事实、形成结构化结论 | `aiAnalyzeSector`（14字段JSON，长线天数/置信/逻辑类型/短线热度/阶段）；Python `wind_leader` worker（双层JSON + 播报摘要） |
| 产品功能 | 必答问题、输出优先级、档位 | 「哪些板块是风口 + 长线/短线/龙头」，输出 top8+top8 去重榜单；今日风口榜只保留上涨板块 |
| 渲染/通知 | 投影成页面/文字/语音/推送 | `hot_sectors[]` → 前端风口面板/详情页；`podcast_brief` → 播报；`wind_leader` 报告 → broadcast_agent 消费 |
| 验证 | 到期验证、错误标签 | **无**（旧链风口研判无到期验证环节；`match_source` 只是龙头来源标记，非结论验证） |

### A. 能力勾选

| 风口 | 事件 | 资金 | 基本面 | 宏观 | 预期 | 估值 | 情绪 | 机构调研 |
|---|---|---|---|---|---|---|---|---|
| ☑ | ☐ | ☑ | ☐ | ☐ | ☐ | ☐ | ☑ | ☐ |

（资金：主力净流入/5日净额/量比；情绪：涨停/连板/换手过热/热度阶段）

### B. 输出属于哪种模板

| 6段因果链（溯源） | 情景树（预判） | 播报/早报文本 | 卡片/榜单 | 分数/评级 |
|---|---|---|---|---|
| ☐ | ☐ | ☑ | ☑ | ☑ |

（榜单 + 龙头评分 + 播报摘要）

### C. 依赖的其他功能的结果

- 板块轮动榜（`RotationBoardStore` 落库的 `board_rotation_daily`）——风口候选的 freq 统计依赖它。
- 趋势股评分（`trend_scores` 表）——长线龙头 `long_leader` 依赖它。
- 知识图谱（`IndustryKGService`）——行业板块的上下游产业链依赖它。
- 播报（`broadcast_agent`）——读本功能写出的 `wind_leader` 报告。

---

## 11. 证据附录

### 11.1 关键文件与行号

1. `aistock-app-api/src/index.ts:812-826`（03:00 全量 cron）、`:985-993`（15:35 轮动同步）、`:999-1016`（盘中每小时今日榜预热）、`:1903`（启动回填）
2. `aistock-app-api/src/modules/monitor/windLeaderController.ts:30-152`（各读接口）、`:158-189`（手动刷新）
3. `aistock-app-api/src/modules/monitor/WindLeaderAnalyzerService.ts:3690-4225`（`runFullAnalysis` 主流程）
4. 同文件 `:1572-1754`（`identifyHotConcepts`）、`:1548-1570`（池预筛/双轨）、`:2519-2571`（cycle/双榜合并）
5. 同文件 `:2497-2517`（核心阈值常量）、`:2585-2660`（规则引擎降级）
6. 同文件 `:2851-3161`（选股12因子）、`:3357-3643`（龙头股选择）
7. 同文件 `:2306-2493`（AI prompt + 调用 + 降级）
8. `aistock-app-api/src/modules/monitor/RotationBoardStore.ts:74-173`（板块池）、`:296-432`（榜单计算/落库）、`:644-905`（实时盘口 + 今日榜）
9. `aistock-app-api/src/modules/monitor/WindLeaderService.ts:722-878`（`getAnalysis`）、`:884-1058`（今日榜组装/龙头补全）、`:1086-1099`（saveData）
10. `aistock-agent-py/src/aistock_agent/agents/workers/wind_leader.py:43-131`（Python worker）
11. `aistock-agent-py/src/aistock_agent/prompts/workers/wind_leader.py:5-72`（prompt）
12. `aistock-agent-py/src/aistock_agent/tools/sector_tools.py:25-33`、`:90-138`（工具 + 格式化）
13. `aistock-agent-py/src/aistock_agent/services/scheduler.py:1426-1520`（播报链路串行调用）

### 11.2 真实输出样例（3 个）

**样例 A（正常，旧 Python 引擎格式，`aistock-api/data/hot-sectors.json`）**：

```json
{
  "update_time": "2026/6/25 20:17:58",
  "hot_sectors": [{
    "code": "886009", "name": "先进封装", "type": "concept",
    "frequency": 8, "avg_change": 11.02, "today_change": 10.14,
    "leading_stock": "利尔达", "leading_change": 29.99,
    "score": 93,
    "ai_analysis": {
      "persistence": "中期(1-2周)",
      "persistence_reason": "主力资金持续流入、产业链支撑强，但短期涨幅过大需消化获利盘",
      "heat_transfer": true, "transfer_direction": "上游半导体材料/设备、下游消费电子/激光设备",
      "risk_warning": "短期涨幅过快，警惕高位回调风险"
    },
    "main_stocks": [{ "code": "688380", "name": "中微半导", "score": 61, "reason_tag": "涨停", ... }]
  }]
}
```

（说明：此为旧引擎写入 `aistock-api` 的旧格式，含 `frequency`/`net_inflow`/`amount_trend`/`driver` 等字段；当前 TS 引擎已改用 `freq120/freq10/cycle` 新格式，本样例用于对照「旧格式字段已被替换」。）

**样例 B（异常/退化，`aistock-agent-py/docs/agent-outputs/wind_leader/2026-11-27-0222-analysis.md`）**：

```
风口分析结果
```

（说明：该归档文件全文仅 6 字，是 Python `wind_leader` worker 归档的 `final_response`，说明该 worker 目前产出的正文为空/占位。同目录下 `2026-11-25-2110-analysis.md`、`2026-10-08-0307-analysis.md` 等多份同样仅此 6 字。）

**样例 C（测试 fixture，`aistock-app-api/src/modules/monitor/__tests__/RotationBoardStore.today.spec.ts:27-34`）**：

```
today.js:  quotebridge_1({"bk_881175":{"1":"20261112","7":"100","8":"112","9":"99","11":"110","13":"1000","19":"12345678"}})
last.js:   quotebridge_2({"data":"20261110,100,105,99,98,1000,100000;20261111,100,105,99,100,1000,100000"})
```

（该 fixture 用于验证：today.js 日期=当前交易日时按昨收 100、现价 110 算出涨跌幅 10%，source=realtime；today.js 日期为前一交易日时判 stale，涨跌幅/成交额置 null，仅保留 latest 供收盘兜底。）

### 11.3 相关测试 / fixture / 回归用例位置

- `aistock-app-api/src/modules/monitor/__tests__/RotationBoardStore.today.spec.ts`（实时/stale/今日榜）
- `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts`（今日榜龙头补全）
- `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`（板块详情）
- `aistock-app-api/src/modules/monitor/__tests__/rotationBoardMrpm.spec.ts`（mrpm 解析/合并）
- `aistock-agent-py/tests/integration/test_wind_leader_agent.py`（Python worker 集成）
- `aistock-agent-py/tests/unit/test_sector_tools.py`（工具格式化）

### 11.4 调度配置位置

- app-api cron：`aistock-app-api/src/index.ts`（`0 3 * * *`、`35 15 * * *`、`5 9-15 * * 1-5`）
- agent-py cron：`aistock-agent-py/src/aistock_agent/config.py:204`（`scheduler_broadcast_cron = "0 9 * * 0-4"`）+ `scheduler.py:258` 注册

---

## 12. 未核实清单

1. **Python `wind_leader` worker 的 `ensure_data_available` 实际重试次数**：`wind_leader.py:48-59` 注释写「最多重试3次」，但重试次数实现在 `data_guard.py`，本次未读该文件，具体重试次数/间隔**未核实**。
2. **`docs/agent-outputs/wind_leader/*.md` 内容均为「风口分析结果」的根因**：代码里 `extract_final_ai_response` 找不到 AI 消息会返回空串，但归档内容是「风口分析结果」而非空串，说明该文本来自模型实际输出或其他路径，**未核实**是模型退化还是旧版本代码遗留。
3. **`fetchTushareEnhancement` 内部各 Tushare 接口的失败/重试细节**：本次只确认了选股侧取不到按 0 处理，函数内部（`WindLeaderAnalyzerService.ts:2707-2842`）的批量拉取与限流/重试未逐行读全，**未核实**。
4. **`mapConceptToIndustries` / `calculateTransmissionFactor` / `mapIndustryToChain` 的行业映射与传导因子具体算法**：本次只确认了入口与上下游过滤（`filterTransmissionForFlow` 按 source_industry 每组取 top3），传导因子的 pearson 相关计算细节（`:2173-2262`）未逐行读全，**未核实**。
5. **`aiGenerateChainBatch` 的知识图谱 AI 产业链生成**（`:1996-2056`）：本次未读，行业板块的上下游是否走 AI 生成还是专家表，**未核实**（AGENTS.md 提到「专家人工修正表」+「AI 批量生成」双保障）。
6. **前端 App 端 `leaders.vue` / `sector-detail.vue` 的完整字段消费清单**：本次只核实了网页端 `WindLeaderPanel.vue` 的字段，App 端（`aistock-app-frontend`）字段清单**未核实**。
7. **`hot-sectors.json` 生产环境实际路径与写入是否生效**：本地 Glob 只在 `aistock-api/data/` 找到旧文件，`aistock-app-api/data/` 下无该文件，生产环境（服务器）的 app-api 是否正常落盘**未核实**。
8. **Python worker 使用的 `get_deep_think()` 具体模型名与温度参数**：本次只确认了「deep_think」模型与 `create_react_agent` 调用，模型具体名称/参数在 `services/llm.py`，**未核实**。
