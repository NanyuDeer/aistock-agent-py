# 风口体系改造 & 个股情报按股票筛选 — 设计方案

- 日期：2026-11-12
- 范围：任务 1（风口体系改造，`aistock-app-api` + `aistock-app-frontend`）、任务 2（个股情报按股票筛选，`aistock-app-frontend`，Web 可选）
- 状态：待用户确认（本轮只出设计，不写实现代码）
- 来源：11.8 项目周会纪要分配给尹辰的 5 项任务中的第 1、2 项

## 1. 背景与目标

| # | 任务 | 拆解目标 |
|---|------|---------|
| 1 | 风口体系改造 | ①「短线风口」→「波段风口」（算法实为近 10 日涨幅榜上榜次数）；②新增「今日风口」展示当天热点；③风口/热点数据每小时同步，追平同花顺口径；④排查涨跌幅获取异常；⑤修复关联龙头股准确性 |
| 2 | 个股情报按股票筛选 | 当前所有资讯混排，增加按股票筛选功能（前端为主） |

## 2. 现状（代码事实）

### 2.1 后端数据链路（`aistock-app-api`）

- `src/modules/monitor/RotationBoardStore.ts`
  - `syncRotationHistory()`：交易日 15:35 由 `src/index.ts` cron 触发，拉取同花顺板块日线 + mrpm 当日榜，写入 `board_rotation_daily`。
  - `fetchBoardRealtime(code)`：today.js 最新价 vs last.js 前收，计算实时涨跌幅，30s 缓存。
  - `queryRotationDaily(days)`：读取近 N 交易日榜单。
  - 硬约束（project_memory）：当日板块榜唯一源为同花顺 mrpm，禁止用 last.js 作当日源；跨源日期统一 `YYYY-MM-DD`。
- `src/modules/monitor/WindLeaderAnalyzerService.ts`
  - `runFullAnalysis()`：每日 03:00 cron 全量分析（`src/index.ts`）。
  - `buildSectorStatsFromRotationRows()`：统计近 10 / 120 交易日**涨幅榜**上榜次数 → `freq10` / `freq120`。
  - `identifyHotConcepts()`：LLM 识别风口概念；`rankTrack()` / `mergeDualRankings()`：短线（freq10 + short_heat）、长线（freq120 + long_heat）排序后合并为一份 `hot_sectors`（长线在前、短线在后）。
  - `extractLeadingStock()`：从同花顺概念页抓候选，按流通市值最大选龙头；未做成分校验。
- `src/modules/monitor/WindLeaderService.ts` + `windLeaderController.ts`
  - `GET /api/cn/wind-leaders?limit=N`：返回合并后的 `hot_sectors`；`getAnalysis()` 在请求时用 `fetchBoardRealtime` 覆盖 `today_change`。
  - `GET /api/cn/wind-leaders/board-kline`、`POST /api/cn/wind-leaders/refresh`。
- 历史快照：`hot-sectors.json` 只保留最新一份，无每日快照。

### 2.2 前端现状

- App 风口页：`aistock-app-frontend/src/modules/market/pages/leaders.vue`
  - Tab 常量约 186-187 行：`短线风口榜` / `长线风口榜`，默认 `short`。
  - 泡泡图标题约 54 行：`短线风口概念` / `长线风口概念`；空态文案约 214 行。
  - 数据：`stockApi.getWindLeaders(40)`（`src/shared/api/modules/stock.ts:584`）。
- App 首页：`src/modules/home/components/MorningContent.vue`「风口洞见」卡片，按 freq10 重建短线榜前 3（约 275-353 行）。
- App 板块详情：`src/modules/market/pages/sector-detail.vue:668` 复用 `getWindLeaders`（仅关联板块，无短线文案）。
- Web 首页：`aistock-frontend/src/modules/home/components/WindLeaderPanel.vue` 仅「长线风口龙头」，不受本次改名影响。
- App 个股情报页：`src/modules/market/pages/event-catcher.vue`
  - 登录：`stockApi.getFavoritesNews` → `GET /api/cn/favorites/news`（不支持 stock_code）。
  - 未登录：`stockApi.getTrendEvents` → `GET /api/cn/stock-monitors/events`（已支持 stock_code）。
  - 当前只有周期筛选（全部/短线/长线），资讯混排、服务端分页 20 条/页。
- 后端：`src/modules/monitor/service.ts`
  - `getEvents(params)` 已支持 `stock_code`。
  - `getEventsByUserFavorites(userId, openid, params)` 不支持 `stock_code`，SQL 仅 `symbol = ANY($1)`。
- Web 自选股情报：`aistock-frontend/src/modules/market/views/StockIntelView.vue`，无股票筛选。

## 3. 方案总览

```
同花顺 mrpm 当日榜 ──┐
同花顺板块日线 ──────┼─> RotationBoardStore ─> board_rotation_daily（收盘后落库）
                     │        │
                     │        └─> fetchBoardRealtime（实时涨跌幅，30s 缓存）
                     │                    │
                     │                    ├─> /api/cn/wind-leaders/today（今日风口，新增）
                     │                    └─> getAnalysis() 覆盖 today_change（修复）
                     │
                     └─> WindLeaderAnalyzerService（03:00 全量 AI 分析）
                                  ├─ 波段风口（freq10，原短线）
                                  ├─ 长线风口（freq120）
                                  └─ 龙头股选择（成分校验 + 领涨排序，修复）
```

核心原则：
1. 盘中每小时刷新只作用于「今日风口 / 实时涨跌幅」，**不把盘中未收盘数据写入 `board_rotation_daily`**，避免污染 freq10/freq120 统计口径。
2. `cycle` 字段值保持 `short` / `long` 不变，只改用户可见文案，避免破坏推送历史（`wind_leader_push_history`）、Web 端和板块详情的兼容性。
3. 今日风口以 mrpm 为唯一当日源，缺失时回退最近交易日收盘榜并明确标记。

## 4. 任务 1 详细设计

### 4.1 「短线风口」→「波段风口」

**性质**：文案与语义澄清，不改算法、不改 API 字段值。

改动点：
- `aistock-app-frontend/src/modules/market/pages/leaders.vue`
  - Tab 文案：`短线风口榜` → `波段风口榜`（`value` 仍为 `short`）。
  - 泡泡图标题：`短线风口概念` → `波段风口概念`。
  - 空态文案：`暂无短线风口数据` → `暂无波段风口数据`。
  - 排序说明文案改为「近 10 个交易日涨幅榜上榜次数（freq10）」。
- `aistock-app-api/src/modules/monitor/WindLeaderAnalyzerService.ts`
  - LLM prompt 与字段描述中的「短线」统一改为「波段（近 10 日涨幅榜上榜）」；`short_heat` / `short_term_days` 字段名保留（API 兼容），仅改展示名。
- `aistock-app-frontend/src/modules/market/AGENTS.md` 等文档同步。
- 首页 `MorningContent.vue` 只在注释/取数逻辑提到短线，取数口径不变，可不改文案；如首页存在「短线」字样则一并改为「波段」。

不改：`cycle` 枚举值、`freq10` 算法、排序规则（freq10 desc → short_heat desc）。

### 4.2 新增「今日风口」

**后端**

1. `RotationBoardStore` 新增 `getTodayBoardRanking(limit)`：
   - 复用现有 mrpm 当日榜拉取逻辑：若当前未抽成独立函数，抽出私有方法 `fetchMrpmTodayRanking()`，`syncRotationHistory()` 与今日风口共用，保证唯一源。
   - 交易日判断复用 15:35 同步任务已有的交易日工具。
   - 对榜单前 N 个板块逐个调用 `fetchBoardRealtime(code)` 补实时涨跌幅/成交额；并发上限 4，失败降级为 `change_pct=null`。
   - 非交易日 / mrpm 日期非今日 / 拉取失败：回退 `queryRotationDaily(1)` 最近交易日涨幅榜前 N，`is_live=false`。
2. `WindLeaderService` 新增 `getTodayHotSpots(limit)`：
   - Redis 缓存 `wind_leaders_today_v1`：实时数据 TTL 60s，回退数据 TTL 10min。
   - 从现有分析快照 `hot_sectors` 按板块名匹配 `leading_stock`（不新增抓取）；匹配不到返回 `null`。
   - 返回契约：

```json
{
  "trading_date": "2026-11-12",
  "is_live": true,
  "update_time": "2026-11-12 14:05:03",
  "source": "ths_mrpm",
  "boards": [
    {
      "board_code": "885xxx",
      "board_name": "概念名称",
      "rank": 1,
      "change_pct": 3.25,
      "amount": 1234567890,
      "change_source": "realtime",
      "leading_stock": { "code": "600xxx", "name": "股票名" }
    }
  ]
}
```

3. `windLeaderController.ts` 新增 `getTodayHotSpots()`，`src/index.ts` 注册 `GET /api/cn/wind-leaders/today`（放在现有 wind-leaders 路由旁）。

**前端（App）**

- `src/shared/api/modules/stock.ts` 新增 `getTodayHotSpots(limit = 10)`。
- `leaders.vue` 改为三档：`今日风口榜` / `波段风口榜` / `长线风口榜`，默认 `today`。
  - 今日档同样展示泡泡图，泡泡大小 = 当日成交额，标题「今日风口概念」。
  - 今日档排行卡片：名次、板块名、龙头股、涨跌幅（红涨绿跌）、成交额；顶部显示 `update_time`。
  - `is_live=false` 时显示条幅「非交易日，展示最近交易日榜单」。
  - 点击卡片跳转现有板块详情页（复用现有导航方法）。

**错误处理**

- 今日接口失败：前端展示错误态并提供重试，不影响波段/长线档。
- 龙头股缺失：显示「--」，不阻塞榜单。

### 4.3 风口/热点数据每小时同步

- `src/index.ts` 新增 cron：`5 9-15 * * 1-5`（Asia/Shanghai），任务内再做交易日 + 交易时段（09:15–15:05）判断，11:30–13:00 午休跳过。
- 任务内容：调用 `WindLeaderService.warmTodayHotSpots()` → 内部执行 `RotationBoardStore.getTodayBoardRanking(20)` 并写缓存；日志 `[TodayHot] refreshed at ...`。
- 保护：模块级单飞标志防重叠；异常捕获后重试 1 次，不抛出。
- 保留：15:35 收盘落库（`syncRotationHistory`）、03:00 全量分析（`runFullAnalysis`）不变。
- 明确不做：盘中每小时重跑 LLM 分析（成本高且口径未定）；盘中写 `board_rotation_daily`（会污染 freq 统计）。
- 可选 P2：每小时热点关键词检测（`HotKeywordDetectorService`），首版不纳入，等用户确认。

### 4.4 涨跌幅获取异常排查与修复

**排查清单（实现阶段逐项取证）**

1. 数据落库正确性：统计近 30 交易日 `board_rotation_daily.pct_change` 非零率，确认 2026-11-07 的日期键修复已生效。

```sql
SELECT trading_date,
       COUNT(*) FILTER (WHERE pct_change = 0) AS zero_cnt,
       COUNT(*) AS total
FROM board_rotation_daily
WHERE trading_date >= CURRENT_DATE - INTERVAL '30 days'
GROUP BY trading_date
ORDER BY trading_date DESC;
```

2. 实时源时效：`fetchBoardRealtime` 的 today.js 返回日期是否等于当前交易日；盘前/停更时 today.js 可能是旧日期。
3. 回退值污染：last.js 缺失/解析失败时，`today_change` 当前回退 snapshot 的 `latestZf5`（可能是旧日期涨幅），前端会误标成今日。
4. 代码覆盖：行业板块 `881xxx` 与概念板块 `885xxx` 的代码/名称在实时源中是否都能命中。

**修复方案**

- `fetchBoardRealtime` 返回值增加 `date` 与 `source`；`date !== 当前交易日` 时视为 stale，返回 `pct=null`，不再冒充今日。
- `WindLeaderService.getAnalysis()`：
  - 仅当实时数据日期匹配当前交易日才覆盖 `today_change`；
  - 否则回退 `board_rotation_daily` 最近交易日 `pct_change`；
  - 都不可用则 `today_change=null`；
  - 新增 `today_change_source`（`realtime` / `latest_close` / `unavailable`）与 `today_change_date`。
- 前端 `leaders.vue`：`today_change` 为 `null` 时显示 `--`（不再 `Number(x)||0` 造成 0.00%），仅在有效数字时上色。
- 单元测试：stale today.js、last.js 缺失、跨周末、正常交易日四类用例。

### 4.5 关联龙头股准确性

**现状问题**：`extractLeadingStock()` 从同花顺概念页候选里按流通市值最大取一只，未校验候选是否属于该板块成分；行业板块回退 `main_stocks` 评分最高，容易出现「园林股份」这类与风口主题无关的龙头。

**修复方案**

1. 成分校验：抓到的候选（最多 30 只）必须命中该概念/行业成分集合（复用现有成分抓取结果或 `getBoardTopStocks(code)`），不命中直接剔除。
2. 候选股当日涨幅/成交额通过现有行情接口批量获取（并发 ≤4）；取不到的维度按 0 处理，不影响其他维度排序。
3. 领涨排序（逐级比较）：
   - 当日是否涨停
   - 连板数
   - 当日涨幅
   - 成交额
   - 流通市值（仅作最后兜底）
3. 行业板块 `881xxx`：使用 `getBoardTopStocks(code)` 成分股，按上述规则排序取第 1。
4. 概念板块候选全部被剔除时：从概念成分股中按同样规则取第 1，`match_source='constituent_rank'`。
5. 都取不到：回退 `long_leader` / `main_stocks`，`match_source='fallback'`，前端仍展示但标记低置信。
6. 输出字段：`leading_stock_info` 增加 `match_source`、`in_concept`（已有则复用），保留 `leading_stock` / `leading_change` legacy 字段一致性。
7. 测试：候选不属于概念（园林股份类）、概念内多只候选选涨停、行业板块成分排序、fallback 标记。

## 5. 任务 2 详细设计（个股情报按股票筛选）

**目标页面**：App `aistock-app-frontend/src/modules/market/pages/event-catcher.vue`（页面标题「个股情报」）。Web 端 `StockIntelView.vue` 作为可选项，待用户确认。

### 5.1 交互（复用通知弹窗的下拉筛选形式）

参照 `aistock-app-frontend/src/shared/components/NotificationDropdown.vue` 的 `notification-stockbar` 实现：

- 周期筛选行下方新增自选股筛选条：漏斗图标 + 当前选择文案（默认「全部股票」）+ 下拉箭头。
- 点击筛选条就地展开下拉菜单（不跳转页面），选项为「全部股票」+ 自选股列表，每项展示名称 + 代码，选中项高亮并显示勾选图标。
- 选择某只股票后收起下拉、重置分页，并携带 `stock_code` 重新请求；选择「全部股票」取消筛选。
- 下拉展开时点击面板其余区域收起；箭头随展开状态旋转。
- 登录用户可用；未登录隐藏筛选条（与通知弹窗行为一致）。
- 选择结果持久化到 storage（新增 `STORAGE_KEYS.STOCK_INTEL_STOCK_FILTER`），下次进入恢复。
- 切换周期时保留已选股票。
- 空态：「该股票暂无资讯」。

### 5.2 后端改动

- `src/modules/monitor/service.ts`
  - `getEventsByUserFavorites` 参数增加 `stock_code?: string`；
  - 在 `conditions` 中追加 `symbol = $n`（`$n` 直接使用前端传入、且属于 `user_stocks` 返回的 symbol，保持与现有 `symbol = ANY($1)` 相同的存储格式）；
  - COUNT 与 LIST 共用同一 `whereClause`，保证 total 一致。
- `src/modules/monitor/controller.ts`
  - `getFavoritesNews` 解析 `stock_code` 查询参数并透传。
- `getEvents`（全市场路径）已支持 `stock_code`，不改。

### 5.3 前端改动

- `src/shared/api/modules/stock.ts`：`getFavoritesNews` 参数增加 `stock_code?: string`。
- `src/shared/utils/storage.ts`：新增 `STORAGE_KEYS.STOCK_INTEL_STOCK_FILTER`。
- `event-catcher.vue`：
  - 新增 `selectedStockCode` / `stockOptions` / `stockPickerOpen` 状态；
  - 筛选条与下拉结构复用 `NotificationDropdown.vue` 的 `notification-stockbar` / `stock-option` 样式与交互；
  - 选项数据来自 `favoritesStore.stocks`，首项「全部股票」；
  - `loadEvents` 请求带 `stock_code`；
  - 切换股票/周期时 `offset` 归零、列表重置。

### 5.4 Web 端（可选）

若确认同步：`aistock-frontend/src/modules/market/views/StockIntelView.vue` 增加同样的下拉筛选；`stockIntelApi.getEvents` 增加 `symbol` 参数；后端 `/api/cn/stock-monitors/events` 已支持 `stock_code`。

## 6. 跨端影响

- 任务 1：仅 App 端 + 后端。Web `WindLeaderPanel.vue` 只有长线风口，且 `cycle` 值不变，无需同步。
- 任务 2：默认仅 App 个股情报页；Web 自选股情报是否同步由用户决定。

## 7. 文档与记录

- `aistock-app-api/src/modules/monitor/AGENTS.md`：补充 `/api/cn/wind-leaders/today` 与涨跌幅来源说明。
- `aistock-app-frontend/src/modules/market/AGENTS.md`：更新风口 Tab 文案与个股情报筛选说明。
- `%USERPROFILE%\.trae-cn\memory\projects\<project_hash>\project_memory.md`：追加「今日风口盘中不落库」「龙头股成分校验与领涨排序」两条硬约束。
- 各仓库 `changelog-pending.md` 追加本次修改记录。

## 8. 验证方案

| 类型 | 命令 / 方法 |
|------|------------|
| 类型检查（后端） | `npx tsc --noEmit`（`aistock-app-api`） |
| 类型检查（前端） | `npx tsc --noEmit`（`aistock-app-frontend`） |
| 今日风口接口 | `curl http://localhost:<port>/api/cn/wind-leaders/today?limit=10`，核对 `is_live`、`update_time`、涨跌幅 |
| 涨跌幅回归 | 4.4 的 SQL 非零率 > 90%；抽查 5 个板块与同花顺网页一致 |
| 龙头股 | 抽查 20 个风口板块，龙头股均在成分内且当日涨幅居前 |
| 个股情报筛选 | 登录有 2 只以上自选股的账号，选择股票后列表仅剩该股资讯，翻页 total 正确 |
| 每小时同步 | 观察 cron 日志 `[TodayHot] refreshed` 与 Redis `wind_leaders_today_v1` 更新时间 |

## 9. 验收标准

1. App 风口页展示「今日风口榜 / 波段风口榜 / 长线风口榜」，今日口径来自 mrpm，非交易日有明确提示。
2. 波段风口文案与「近 10 日涨幅榜上榜次数」口径一致，无「短线」残留。
3. `today_change` 不再出现无来源的 0.00%，缺失时显示 `--` 并带来源日期。
4. 随机抽查风口板块龙头股均在成分内、且为当日领涨股。
5. 个股情报页可按股票筛选，筛选与周期、分页可组合，total 正确。
6. 两个仓库 `npx tsc --noEmit` 通过。

## 10. 已确认的决策（2026-11-12）

| 编号 | 决策点 | 结论 |
|------|--------|------|
| A | 个股情报股票筛选是否同步 Web 端 | 仅 App 端；Web 后续单独排期 |
| B | 「今日风口」是否作为默认 Tab | 是，默认今日风口 |
| C | 龙头股排序是否改为「涨停/连板/当日涨幅优先」 | 是，流通市值仅兜底 |
| D | 每小时同步是否包含热点关键词检测 | 否，只刷新今日风口 + 实时涨跌幅 |
