# 实施任务清单 — 风口体系改造 & 个股情报按股票筛选

> 对应设计：[spec.md](./spec.md)。本轮只交付设计与任务清单，用户批准后再执行。
> 执行顺序即编号顺序；每完成一项更新状态并留下验证证据。

## 阶段一：后端数据与接口（aistock-app-api）

### T1. [x] 抽出 mrpm 当日榜复用方法 + 今日风口数据方法
- 文件：`src/modules/monitor/RotationBoardStore.ts`
- 改动：
  - 将 `syncRotationHistory()` 中 mrpm 当日榜拉取/解析逻辑抽为私有 `fetchMrpmTodayRanking()`，原调用处改为复用。
  - 新增 `getTodayBoardRanking(limit: number)`：交易日判断 → mrpm 当日榜 → 前 N 个板块 `fetchBoardRealtime(code)` 补实时涨跌幅/成交额（并发≤4，单项失败降级 null）→ 非交易日/日期不匹配/失败时回退 `queryRotationDaily(1)`。
  - 返回 `{ trading_date, is_live, update_time, source, boards[] }`，不写 `board_rotation_daily`。
- 验证：`npx tsc --noEmit`；单测 mock mrpm/realtime，覆盖实时、回退、单项失败三类。

### T2. [x] 新增今日风口服务与接口
- 文件：`src/modules/monitor/WindLeaderService.ts`、`src/modules/monitor/windLeaderController.ts`、`src/index.ts`
- 改动：
  - `WindLeaderService.getTodayHotSpots(limit)`：调用 T1 方法；Redis 缓存 `wind_leaders_today_v1`（实时 60s / 回退 10min）；按板块名从现有分析快照匹配 `leading_stock`。
  - Controller 新增 `getTodayHotSpots`；`index.ts` 注册 `GET /api/cn/wind-leaders/today`。
- 验证：`curl /api/cn/wind-leaders/today?limit=10` 返回契约字段；非交易日 `is_live=false`。

### T3. [x] 每小时同步任务
- 文件：`src/index.ts`、`src/modules/monitor/WindLeaderService.ts`
- 改动：
  - 新增 cron `5 9-15 * * 1-5`，任务内判断交易日与 09:15–15:05 交易时段，11:30–13:00 跳过。
  - 调用 `WindLeaderService.warmTodayHotSpots()`（内部 `getTodayBoardRanking(20)` 并写缓存）。
  - 模块级单飞标志防重叠；失败重试 1 次并记录 `[TodayHot]` 日志。
- 验证：日志出现每小时刷新记录；Redis key 的 `update_time` 每小时变化；不改动 15:35 落库任务。

### T4. [x] 涨跌幅获取修复
- 文件：`src/modules/monitor/RotationBoardStore.ts`、`src/modules/monitor/WindLeaderService.ts`
- 改动：
  - `fetchBoardRealtime` 返回 `{ pct, amount, date, source }`；`date !== 当前交易日` 时 `pct=null`、`source='stale'`。
  - `getAnalysis()` 仅在实时日期匹配时覆盖 `today_change`；否则回退最近交易日 `pct_change`；都不可用则 `null`。新增 `today_change_source`、`today_change_date`。
- 验证：
  - 单测：stale today.js、last.js 缺失、跨周末、正常交易日。
  - SQL（近 30 交易日 `pct_change=0` 占比 < 10%）：

```sql
SELECT trading_date,
       COUNT(*) FILTER (WHERE pct_change = 0) AS zero_cnt,
       COUNT(*) AS total
FROM board_rotation_daily
WHERE trading_date >= CURRENT_DATE - INTERVAL '30 days'
GROUP BY trading_date
ORDER BY trading_date DESC;
```

### T5. [x] 龙头股准确性修复
- 文件：`src/modules/monitor/WindLeaderAnalyzerService.ts`
- 改动：
  - `extractLeadingStock()`：候选必须命中概念/行业成分集合；排序改为「当日涨停 → 连板数 → 当日涨幅 → 成交额 → 流通市值」。
  - 行业板块 `881xxx` 使用 `getBoardTopStocks(code)` 成分股同规则排序。
  - 候选全部剔除时从成分股取第 1（`match_source='constituent_rank'`）；仍无则回退 `long_leader`/`main_stocks`（`match_source='fallback'`）。
  - 输出增加 `match_source`，保持 `leading_stock`/`leading_change` legacy 字段一致。
- 验证：单测覆盖「候选不在概念（园林股份类）」「概念内多候选选涨停」「行业板块成分排序」「fallback」；抽查 20 个风口板块龙头股均在成分内。

## 阶段二：前端（aistock-app-frontend）

### T6. [x] 风口页三档改造与文案
- 文件：`src/modules/market/pages/leaders.vue`、`src/shared/api/modules/stock.ts`（`MorningContent.vue` 如有「短线」字样一并改）
- 改动：
  - Tab：`今日风口榜`（默认）/ `波段风口榜` / `长线风口榜`；`short` 值不变。
  - 泡泡图标题、空态、排序说明改为「波段」口径；今日档也展示泡泡图（泡泡大小 = 当日成交额）。
  - `stock.ts` 新增 `getTodayHotSpots(limit)`；今日档渲染排行卡片（名次、涨跌幅、成交额、龙头股、更新时间），`is_live=false` 显示提示条。
  - `today_change` 为 null 显示 `--`，不上色。
- 验证：`npx tsc --noEmit`；真机/模拟器检查三档切换、非交易日提示、板块详情跳转。

### T7. 个股情报按股票筛选
- 文件：`src/modules/market/pages/event-catcher.vue`、`src/shared/api/modules/stock.ts`、`src/shared/utils/storage.ts`
- 改动：
  - `getFavoritesNews` 参数增加 `stock_code?: string`。
  - 复用 `NotificationDropdown.vue` 的筛选条 + 下拉菜单结构：漏斗图标 + 当前选择 + 下拉箭头，展开后展示「全部股票」+ 自选股（名称/代码/勾选）。
  - 新增 `selectedStockCode` / `stockOptions` / `stockPickerOpen`；选择持久化到 `STORAGE_KEYS.STOCK_INTEL_STOCK_FILTER`。
  - 选择股票后重置 `offset`、带 `stock_code` 重新请求；切换周期保留股票筛选；未登录隐藏筛选条。
- 验证：登录账号选择股票后列表仅含该股，翻页 total 正确；取消筛选恢复全部。

## 阶段三：后端配套（任务 2）

### T8. [x] 自选股资讯接口支持 stock_code
- 文件：`src/modules/monitor/service.ts`、`src/modules/monitor/controller.ts`
- 改动：
  - `getEventsByUserFavorites` 参数增加 `stock_code`，`whereClause` 追加 `symbol = $n`（与 `symbol = ANY($1)` 同源格式）；COUNT 与 LIST 共用条件。
  - `getFavoritesNews` 解析并透传 `stock_code`。
- 验证：接口测试 2 只自选股 × 各 2 条资讯，按单只筛选 total=2；与 cycle 组合筛选结果正确。

## 阶段四：文档与收尾

### T9. [x] 文档与硬约束更新
- 文件：`aistock-app-api/src/modules/monitor/AGENTS.md`、`aistock-app-frontend/src/modules/market/AGENTS.md`、project_memory、两仓库 `changelog-pending.md`
- 内容：今日风口接口、盘中不落库约束、龙头股成分校验规则、风口 Tab 文案、个股情报筛选说明。

### T10. [x] 全量验证
- `aistock-app-api`：`npx tsc --noEmit`；monitor 测试 114/114；新增 3 个 spec 全绿。
- `aistock-app-frontend`：`npx vue-tsc --noEmit` 通过。
- 环境限制未执行（本机无 DB / 非交易时段）：接口 curl、SQL 非零率、真机手验——详见 checklist.md「环境限制未验证」。

## 已确认决策

- A：个股情报筛选仅做 App 端，Web 后续单独排期。
- B：今日风口作为默认 Tab。
- C：龙头股排序改为涨停/连板/当日涨幅优先，流通市值兜底。
- D：每小时同步只刷新今日风口 + 实时涨跌幅，不含热点关键词检测。
