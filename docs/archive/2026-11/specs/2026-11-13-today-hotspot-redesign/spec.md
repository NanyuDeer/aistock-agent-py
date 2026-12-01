# 今日风口榜重设计 Spec

- 日期：2026-11-13
- 范围：App 前端 `aistock-app-frontend` + 后端 `aistock-app-api`
- 状态：待用户审阅（尚未进入实现）

## 1. 背景

「风口龙头」页（`modules/market/pages/leaders.vue`）有今日 / 波段 / 长线三档。今日档是后加的实时涨幅榜，与另外两档在数据源、交互、视觉上都不一致，用户反馈：

1. 点击部分板块没有详情页（直接落到「未找到该板块数据」）。
2. 排行榜设计不合理：与另两档卡片不同构，且单独挂了一行龙头股。
3. 泡泡图设计不合理：大小用开方压缩、颜色只有「红 / 绿」两色，点击只弹 toast。

## 2. 问题与根因

| 问题 | 根因 |
|------|------|
| 点板块无详情 | `sector-detail.vue` 固定调用 `getWindLeaders(40)`，只在 `hot_sectors` 里按 `name` 匹配；今日榜来自 mrpm 当日全量概念榜，很多板块不在这 40 条内。且详情页完全没有使用传入的 `code` 参数 |
| 榜单与另两档不同构 | 今日档单独写了一套卡片：2 列统计 + 单独龙头股行 + 箭头，另两档是 3 列统计 + 龙头股行（行情信息） |
| 泡泡大小不合理 | `20 + sqrt(amount / maxAmount) * 30`，头部板块与其他板块半径差距被人为压缩，视觉上区分度低 |
| 泡泡颜色不合理 | 只有 `#e54d5e` / `#18a058` / 灰三色，不体现涨幅强弱 |
| 泡泡点击无意义 | `selectBubble` 只 `uni.showToast({ title: b.name })` |

## 3. 目标与非目标

### 目标

1. 今日榜（榜单卡片 + 泡泡）点击后，进入与波段 / 长线**完全相同**的板块详情页，复用同一个 `sector-detail.vue`。
2. 今日榜榜单与另两档同构：只展示前 8，3 列统计「今日涨幅 / 成交额 / 领涨股涨幅」，并写出领涨股名称；删除今日榜独有的龙头股行。
3. 泡泡大小改为线性映射，颜色改为 19 档（红 9 + 绿 9 + 灰 1），点击进入详情。

### 非目标

- 不改波段 / 长线档的取数、排序、卡片与泡泡行为。
- 不新建详情页，不改详情页既有的 AI 分析、板块洞见、K 线组件。
- 不改后端今日榜的排序口径（仍按 mrpm 当日涨幅榜），不写 `board_rotation_daily`。
- 不改 Web 端（`aistock-frontend`，Vue2），本次仅 App 端；如需同步另行确认。

## 4. 方案总览

```
今日榜列表 GET /api/cn/wind-leaders/today（扩展 leading_stock.change_pct）
        │
        ├─ 泡泡图（前 8）：线性半径 + 19 档颜色 + 点击跳详情
        └─ 排行榜（前 8）：3 列 = 今日涨幅 / 成交额 / 领涨股涨幅（副标题=领涨股名称）
                 │
                 └─ 点击 → sector-detail?code=<board_code>&name=<board_name>&source=today
                              │
                              └─ GET /api/cn/wind-leaders/today/detail?code=...&name=...
                                        └─ 组装与 WindLeaderSector 同构的 sector 对象
```

## 5. 数据契约

### 5.1 今日榜列表（扩展字段，向后兼容）

`GET /api/cn/wind-leaders/today?limit=N` 响应不变，`boards[].leading_stock` 增加可选字段：

```ts
interface TodayHotSpotStock {
  code: string
  name: string
  /** 领涨股当日涨幅（%）；缺失为 null/undefined，前端显示 -- */
  change_pct?: number | null
}
```

- 后端 `resolveLeadingStock` 不再丢弃 `leading_stock_info.change_pct`。
- 今日榜 Redis 缓存 key 由 `wind_leaders_today_v1` 升级为 `wind_leaders_today_v2`，避免读到不含新字段的旧缓存。

### 5.2 今日板块详情（新增）

`GET /api/cn/wind-leaders/today/detail?code=<board_code>&name=<board_name>`

- `code` 必填；`name` 可选（code 命中失败时按名称兜底）。
- 命中：`200`

```ts
interface TodayHotSpotDetail {
  trading_date: string
  is_live: boolean
  update_time: string
  source: string
  sector: WindLeaderSector
}
```

`sector` 与 `getWindLeaders().hot_sectors[]` 同构，字段口径：

| 字段 | 取值 |
|------|------|
| `name` / `code` | 今日快照的 `board_name` / `board_code` |
| `today_change` | 今日快照的 `change_pct` |
| `amount` | 今日快照的 `amount` |
| `leading_stock_info` | 今日快照的 `leading_stock`（含 `name/code/change_pct`），缺失为 `null` |
| `main_stocks` | 成分股按当日涨幅降序取前 10；取不到为 `[]` |
| `up_count` / `down_count` | 由成分股涨跌统计；取不到为 `null` |
| `freq10` / `freq120` | 固定 `0`（今日板块不参与上榜频次统计） |
| `ai_analysis` | 不返回（详情页 AI 分析卡自动隐藏） |

- 未命中：`404 { error: 'board_not_found' }`。
- 成分股抓取失败：仍返回 `200`，`main_stocks=[]`、`up_count/down_count=null`，前端对应区块自动不渲染。

## 6. 前端设计

### 6.1 排行榜（`leaders.vue`）

- 数据仍请求 `getTodayHotSpots(10)`，展示层统一截取前 8：新增 `todayVisibleBoards = computed(() => todayBoards.value.slice(0, 8))`，榜单与泡泡共用。
- 卡片沿用 `stats-card sector-entry`（与另两档同款），保留：
  - `No.{rank}` 名次 Badge；
  - `change_source === 'latest_close'` 时的「收盘涨幅」Badge；
  - 右侧箭头。
- 统计改 3 列（`:columns="3"`）：

| 列 | label | value | subtitle |
|----|-------|-------|----------|
| 1 | 今日涨幅 | `formatSignedPct(change_pct)` | — |
| 2 | 成交额 | `formatAmount(amount)` | — |
| 3 | 领涨股涨幅 | `formatSignedPct(leading_stock?.change_pct)` | `leading_stock?.name ?? '--'` |

- 领涨股名称放在 `StatGridItem.subtitle`（组件已支持 1 行 label + 2 行 subtitle，见 `shared/components/StatGrid.vue`），避免长名称把 1/3 列挤断。
- **删除**今日卡片里的 `leader-mini-row`（龙头股行）；今日档不再单独渲染该行，另两档保持不变。
- 整卡 `@tap="goTodayBoardDetail(board)"` 跳详情。
- `todayBoardStatItems` 从 2 项改为 3 项，逻辑集中在函数内，模板不再拼装。

### 6.2 泡泡图（`leaders.vue` + `utils/windLeaderBubble.ts`）

- 今日档只画前 8 个（`todayVisibleBoards`）。
- 半径：线性映射，`calcTodayBubbleRadius(amount, maxAmount)`：

```
ratio = maxAmount > 0 ? clamp(amount / maxAmount, 0, 1) : 0
radius = 20 + ratio * 30        // 20 ~ 50px
```

- 颜色：`calcTodayBubbleColor(changePct)`，19 档：

```
changePct 为 null / 非有限数 / 0  → 灰 #9ca3af
changePct > 0 → 红色 9 档，step = clamp(ceil(changePct), 1, 9)
changePct < 0 → 绿色 9 档，step = clamp(ceil(abs(changePct)), 1, 9)
```

即 0–1% 第 1 档、1–2% 第 2 档…… 8–9% 第 9 档，≥9% 封顶第 9 档，每 1% 一档。

红色 9 档（浅 → 深）：

```
#f7b3b3 #f28e8e #ec6a6a #e54d5e #cf3b4b #b52d3c #97222f #761a24 #55111a
```

绿色 9 档（浅 → 深）：

```
#a7dcb8 #86cfa0 #63c187 #18a058 #158a4c #127340 #0f5c34 #0b4628 #07301c
```

- 档位色直接返回固定色值，不做插值（19 档已足够细）。
- 泡泡文字：
  - 名称始终显示，允许两行（`-webkit-line-clamp: 2`）；
  - 涨幅副标签仅在当前档为今日且布局后半径 `>= 30px` 时显示（小泡泡只显示名称）；波段 / 长线档行为不变。
- 点击：
  - 今日档：`selectBubble` 按 `name` 在 `todayVisibleBoards` 中找到 board，调用 `goTodayBoardDetail(board)`；
  - 波段 / 长线档：保持原有 toast 行为。
- 提示文案改为「泡泡越大成交额越高，红色越深涨幅越大、绿色越深跌幅越大」。
- 布局算法（碰撞模拟、包围盒缩放、居中）不改。

### 6.3 详情页复用（`sector-detail.vue`）

- `onLoad` 新增读取 `code`、`source`；`name` 继续作为标题和兜底匹配键。
- 新增本地状态 `detailSource: 'default' | 'today'`、`sectorCode: string`。
- `loadData()` 分支：

```ts
if (detailSource === 'today') {
  const res = await stockApi.getTodayHotSpotDetail(sectorCode, sectorName)
  sector.value = res?.sector ?? null
  errorMessage.value = sector.value ? '' : '未找到该板块今日数据'
  return
}
// 原 getWindLeaders(40) 逻辑保持不变
```

- `sectorStatItems` 在今日来源下返回 3 项：今日涨幅 / 成交额 / 领涨股涨幅（subtitle = 领涨股名称）；不再出现 `avg_change ?? 0` 造成的假 `+0.00%`。
- 其余区块由数据有无自然控制：
  - `ai_analysis` 为空 → AI 分析卡不渲染；
  - `main_stocks` 为空 → 个股列表不渲染；
  - K 线按返回的 `code` 请求，失败走既有空态，不阻塞页面；
  - 板块洞见卡、大盘联动按板块名/代码匹配，保持现有降级逻辑。
- 空态文案：今日来源匹配失败显示「未找到该板块今日数据」，其余来源保持「未找到该板块数据」。

### 6.4 跳转参数

```ts
uni.navigateTo({
  url: `/modules/market/pages/sector-detail?code=${encodeURIComponent(board.board_code)}&name=${encodeURIComponent(board.board_name)}&source=today`,
})
```

`board_code` 为空时只传 `name` + `source=today`，由后端按名称兜底。

## 7. 后端设计

### 7.1 列表扩展

- `WindLeaderService.resolveLeadingStock`：返回值增加 `change_pct: leading_stock_info.change_pct ?? null`。
- `attachLeadingStocks` 逻辑不变（仍按板块名精确匹配）。
- 缓存 key `wind_leaders_today_v1` → `wind_leaders_today_v2`（读、写、warm 三处同步）。

### 7.2 详情接口

新增 `WindLeaderService.getTodayHotSpotDetail(code, name?)`：

1. 读取今日快照（从 `getTodayHotSpots` 中抽出 `readTodaySnapshot()` 复用，返回 `trading_date/is_live/update_time/source/boards`）。
2. 先按 `board_code === code` 匹配，失败再按 `board_name === name` 匹配；仍未命中返回 `null`。
3. 组装 `WindLeaderSector`（字段见 §5.2）。
4. 成分股：调用 `WindLeaderAnalyzerService` 导出的 `getBoardConstituents(boardCode, 'concept', 100)`；成功则映射为 `main_stocks`（涨幅降序前 10）并统计上涨/下跌家数；失败 `try/catch` 吞掉，保持 `[]` / `null`。
5. 结果缓存 Redis `wind_leaders_today_detail_v1:{trading_date}:{code}`，TTL 300s；缓存命中直接返回。

新增控制器 `getTodayHotSpotDetail` 与路由 `GET /api/cn/wind-leaders/today/detail`，`code` 缺失返回 `400`，未命中返回 `404`。

### 7.3 成分股函数导出

`WindLeaderAnalyzerService.ts` 中 `getBoardConstituents` 由模块内私有改为 `export`（仅加导出，不改实现）。

## 8. 边界与降级

| 场景 | 表现 |
|------|------|
| 非交易日（`is_live=false`） | 榜单与详情正常展示，今日涨幅按 `change_source` 口径，榜单保留「收盘涨幅」Badge |
| `change_pct` 为 null | 泡泡灰色、榜单 `--`，不显示 0.00% |
| 领涨股缺失 | 第三列 label「领涨股涨幅」、value `--`、subtitle `--` |
| 领涨股无涨幅 | value `--`，名称照常显示 |
| 成分股抓取失败 | 详情页只显示统计卡 + K 线 + 领涨股，个股列表与涨跌家数不渲染 |
| 详情接口 404 | 详情页显示「未找到该板块今日数据」+ 重试按钮 |
| 今日快照为空 / Redis 不可用 | 列表接口沿用现有错误态；详情接口 404 |

## 9. 影响文件清单

后端 `aistock-app-api`：

- `src/modules/monitor/WindLeaderService.ts`（leading_stock 扩展、缓存版本、readTodaySnapshot、getTodayHotSpotDetail）
- `src/modules/monitor/WindLeaderAnalyzerService.ts`（导出 getBoardConstituents）
- `src/modules/monitor/windLeaderController.ts`（新增详情控制器）
- `src/index.ts`（新增路由）
- `src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`（新增）

前端 `aistock-app-frontend`：

- `src/shared/api/modules/stock.ts`（类型 + getTodayHotSpotDetail）
- `src/modules/market/utils/windLeaderBubble.ts`（19 档色阶 + 线性半径）
- `src/modules/market/utils/__tests__/windLeaderBubble.today.spec.ts`（新增）
- `src/modules/market/pages/leaders.vue`（榜单前 8 / 3 列 / 删龙头行 / 泡泡 / 跳转）
- `src/modules/market/pages/sector-detail.vue`（source=today 分支）
- `src/modules/market/AGENTS.md`（页面说明更新）
- `changelog-pending.md`

## 10. 验收标准

1. 今日榜榜单与泡泡都只出现 8 个；榜单第三列能同时看到领涨股名称与涨幅。
2. 点击今日榜任意板块 / 任意泡泡，进入与波段榜完全一致的详情页；不再出现「未找到该板块数据」。
3. 详情页今日来源统计为「今日涨幅 / 成交额 / 领涨股涨幅」，无假 0.00%。
4. 泡泡半径随成交额线性变化（最大 50px、最小 20px）；颜色按涨幅落在 19 档，0% 为灰。
5. 今日卡片不再有单独的龙头股行；波段 / 长线档视觉与行为零变化。
6. 后端 `npx tsc --noEmit`、前端 `pnpm type-check` 通过；新增单测全绿。
7. H5 预览：后端未启动时只能验证加载失败/空态；后端启动后按 1–6 手测。

## 11. 风险

| 风险 | 处理 |
|------|------|
| mrpm `board_code` 未必是同花顺概念代码，成分股/K 线可能取不到 | 详情接口对成分股失败降级（§8）；实现前先用一条真实快照验证 code 可用性，不可用则只保留概览 + 领涨股 + K 线空态 |
| 旧 Redis 快照缺少 `change_pct` | 缓存 key 升级到 v2 |
| 19 档浅色档白字对比度不足 | 与现有浅色泡泡保持一致；若可读性差，后续统一调整文字颜色（本次不做） |
| 详情页 K 线依赖 code | 失败走既有空态，不阻塞其余区块 |
