# 今日风口榜重设计 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让今日风口榜的板块点击复用既有详情页，并把榜单改成前 8 / 3 列（含领涨股名称）、泡泡改成线性大小 + 19 档颜色。

**Architecture:** 后端扩展今日榜 `leading_stock.change_pct`，新增 `GET /api/cn/wind-leaders/today/detail` 把今日快照组装成与 `WindLeaderSector` 同构的对象；前端 `leaders.vue` 只做展示层改造，`sector-detail.vue` 增加 `source=today` 分支复用全部既有区块。

**Tech Stack:** Express + TypeScript（app-api）、uni-app Vue3 + TypeScript（app-frontend）、Vitest。

**前置约束：** 读 `aistock-app-api/AGENTS.md`、`aistock-app-frontend/AGENTS.md`、`aistock-app-frontend/src/modules/market/AGENTS.md`；不改波段/长线档行为；后端今日结果禁止写 `board_rotation_daily`。

---

## Task 1: 后端——今日榜领涨股补 `change_pct`

**Files:**
- Modify: `aistock-app-api/src/modules/monitor/WindLeaderService.ts`（`resolveLeadingStock`、缓存 key 常量、`warmTodayHotSpots`）
- Test: `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`（新建，先写本任务的用例）

- [x] **Step 1: 写失败测试**

```ts
import { describe, expect, it, vi } from 'vitest'
import { WindLeaderService } from '../WindLeaderService'

describe('today leading_stock.change_pct', () => {
  it('保留领涨股当日涨幅', async () => {
    const service = new WindLeaderService()
    // @ts-expect-error 测试直接调用私有映射
    const stock = service.resolveLeadingStock({
      code: '300308.SZ',
      name: '中际旭创',
      change_pct: 5.12,
    })
    expect(stock).toEqual({ code: '300308.SZ', name: '中际旭创', change_pct: 5.12 })
  })

  it('缺失涨幅时为 null', async () => {
    const service = new WindLeaderService()
    // @ts-expect-error 测试直接调用私有映射
    const stock = service.resolveLeadingStock({ code: '300308.SZ', name: '中际旭创' })
    expect(stock).toEqual({ code: '300308.SZ', name: '中际旭创', change_pct: null })
  })
})
```

- [x] **Step 2: 跑测试确认失败**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: FAIL —— 期望对象含 `change_pct`，实际没有。

- [x] **Step 3: 实现**

`resolveLeadingStock` 返回值改为：

```ts
return {
  code: String(stock.code ?? ''),
  name: String(stock.name ?? ''),
  change_pct: typeof stock.change_pct === 'number' ? stock.change_pct : null,
}
```

同时把今日榜缓存 key 从 `wind_leaders_today_v1` 改为 `wind_leaders_today_v2`（读、写、warm 三处一起改）。

- [x] **Step 4: 跑测试确认通过**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: PASS

---

## Task 2: 后端——导出成分股查询 + 今日详情服务

**Files:**
- Modify: `aistock-app-api/src/modules/monitor/WindLeaderAnalyzerService.ts`（`getBoardConstituents` 加 `export`）
- Modify: `aistock-app-api/src/modules/monitor/WindLeaderService.ts`（抽 `readTodaySnapshot` + 新增 `getTodayHotSpotDetail`）
- Test: `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`

- [x] **Step 1: 写失败测试**

```ts
it('按 code 从今日快照组装板块详情', async () => {
  const service = new WindLeaderService()
  vi.spyOn(service as any, 'readTodaySnapshot').mockResolvedValue({
    trading_date: '2026-11-13',
    is_live: true,
    update_time: '2026-11-13 14:30:00',
    source: 'mrpm',
    boards: [{
      board_code: '885517',
      board_name: '人形机器人',
      rank: 1,
      change_pct: 6.2,
      amount: 123456789,
      change_source: 'realtime',
      leading_stock: { code: '300308.SZ', name: '中际旭创', change_pct: 5.12 },
    }],
  })
  vi.spyOn(service as any, 'loadBoardConstituents').mockResolvedValue([
    { code: '300308.SZ', name: '中际旭创', change_pct: 5.12 },
    { code: '002050.SZ', name: '三花智控', change_pct: -1.3 },
  ])

  const detail = await service.getTodayHotSpotDetail('885517')

  expect(detail?.sector.name).toBe('人形机器人')
  expect(detail?.sector.today_change).toBe(6.2)
  expect(detail?.sector.leading_stock_info?.name).toBe('中际旭创')
  expect(detail?.sector.main_stocks).toHaveLength(2)
  expect(detail?.sector.up_count).toBe(1)
  expect(detail?.sector.down_count).toBe(1)
  expect(detail?.sector.freq10).toBe(0)
})

it('code 未命中时按 name 兜底，仍未命中返回 null', async () => {
  const service = new WindLeaderService()
  vi.spyOn(service as any, 'readTodaySnapshot').mockResolvedValue({
    trading_date: '2026-11-13',
    is_live: true,
    update_time: '',
    source: 'mrpm',
    boards: [{ board_code: '885517', board_name: '人形机器人', rank: 1, change_pct: 1, amount: 1 }],
  })
  vi.spyOn(service as any, 'loadBoardConstituents').mockResolvedValue([])

  expect((await service.getTodayHotSpotDetail('nope', '人形机器人'))?.sector.code).toBe('885517')
  expect(await service.getTodayHotSpotDetail('nope', '不存在')).toBeNull()
})
```

- [x] **Step 2: 跑测试确认失败**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: FAIL —— `getTodayHotSpotDetail is not a function`。

- [x] **Step 3: 实现**

1. `WindLeaderAnalyzerService.ts`：`function getBoardConstituents(` → `export function getBoardConstituents(`，实现不动。
2. `WindLeaderService.ts` 抽快照读取：

```ts
interface TodaySnapshot {
  trading_date: string
  is_live: boolean
  update_time: string
  source: string
  boards: TodayHotSpotBoard[]
}

/** 今日榜快照（Redis 仅作当日缓存，不落库） */
private async readTodaySnapshot(): Promise<TodaySnapshot | null> { /* 原 getTodayHotSpots 的读取逻辑 */ }
```

3. 新增成分股加载包装（便于测试替换）：

```ts
/** 成分股失败不阻塞详情：返回空数组，页面隐藏个股区块 */
private async loadBoardConstituents(boardCode: string): Promise<WindLeaderStock[]> {
  try {
    const rows = await getBoardConstituents(boardCode, 'concept', 100)
    return rows
      .map(r => ({
        code: String(r.code ?? ''),
        name: String(r.name ?? ''),
        change_pct: typeof r.change_pct === 'number' ? r.change_pct : null,
      }))
      .filter(r => r.code && r.name)
      .sort((a, b) => (b.change_pct ?? -999) - (a.change_pct ?? -999))
      .slice(0, 10)
  } catch {
    return []
  }
}
```

4. 新增 `getTodayHotSpotDetail`：

```ts
async getTodayHotSpotDetail(code: string, name?: string) {
  const snapshot = await this.readTodaySnapshot()
  if (!snapshot) return null
  const board = snapshot.boards.find(b => b.board_code === code)
    ?? (name ? snapshot.boards.find(b => b.board_name === name) : undefined)
  if (!board) return null

  const cacheKey = `wind_leaders_today_detail_v1:${snapshot.trading_date}:${board.board_code}`
  // 命中缓存直接返回（TTL 300s）
  const constituents = await this.loadBoardConstituents(board.board_code)
  const up = constituents.filter(s => (s.change_pct ?? 0) > 0).length
  const down = constituents.filter(s => (s.change_pct ?? 0) < 0).length

  return {
    trading_date: snapshot.trading_date,
    is_live: snapshot.is_live,
    update_time: snapshot.update_time,
    source: snapshot.source,
    sector: {
      name: board.board_name,
      code: board.board_code,
      today_change: board.change_pct ?? null,
      amount: board.amount ?? null,
      leading_stock_info: board.leading_stock ?? null,
      main_stocks: constituents,
      up_count: constituents.length ? up : null,
      down_count: constituents.length ? down : null,
      freq10: 0,
      freq120: 0,
    },
  }
}
```

字段名以 `WindLeaderSector` 实际定义为准；若 `main_stocks` 元素类型与 `WindLeaderStock` 不完全一致，按该类型补齐必填字段。

- [x] **Step 4: 跑测试确认通过**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: PASS

---

## Task 3: 后端——详情控制器与路由

**Files:**
- Modify: `aistock-app-api/src/modules/monitor/windLeaderController.ts`
- Modify: `aistock-app-api/src/index.ts`
- Test: `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`

- [x] **Step 1: 写失败测试**

用现有 `controller.spec.ts` 的 mock request/response 写法，覆盖三种分支：

```ts
it('code 缺失返回 400', async () => {
  const res = mockRes()
  await getTodayHotSpotDetail({ query: {} } as any, res as any)
  expect(res.status).toHaveBeenCalledWith(400)
})

it('未命中返回 404', async () => {
  vi.spyOn(WindLeaderService.prototype, 'getTodayHotSpotDetail').mockResolvedValue(null)
  const res = mockRes()
  await getTodayHotSpotDetail({ query: { code: '999999' } } as any, res as any)
  expect(res.status).toHaveBeenCalledWith(404)
})
```

- [x] **Step 2: 跑测试确认失败**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: FAIL —— 控制器未导出。

- [x] **Step 3: 实现**

```ts
export async function getTodayHotSpotDetail(req: Request, res: Response) {
  const code = String(req.query.code ?? '').trim()
  const name = typeof req.query.name === 'string' ? req.query.name.trim() : undefined
  if (!code && !name) return res.status(400).json({ error: 'code_required' })
  try {
    const detail = await getWindLeaderService().getTodayHotSpotDetail(code, name)
    if (!detail) return res.status(404).json({ error: 'board_not_found' })
    return res.json(detail)
  } catch {
    return res.status(500).json({ error: 'today_detail_failed' })
  }
}
```

路由（放在 `/api/cn/wind-leaders/today` 之后）：

```ts
app.get('/api/cn/wind-leaders/today/detail', getTodayHotSpotDetail)
```

- [x] **Step 4: 跑测试 + 类型检查**

Run: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Expected: PASS

Run: `npx tsc --noEmit`
Expected: 无错误

---

## Task 4: 前端——类型与 API

**Files:**
- Modify: `aistock-app-frontend/src/shared/api/modules/stock.ts`

- [x] **Step 1: 改类型**

```ts
export interface TodayHotSpotStock {
  code: string
  name: string
  /** 领涨股当日涨幅（%），缺失为 null/undefined */
  change_pct?: number | null
}

export interface TodayHotSpotDetail {
  trading_date: string
  is_live: boolean
  update_time: string
  source: string
  sector: WindLeaderSector
}
```

- [x] **Step 2: 加接口**

```ts
export async function getTodayHotSpotDetail(code: string, name?: string): Promise<TodayHotSpotDetail> {
  const params: Record<string, string> = { code }
  if (name) params.name = name
  return http.get('/cn/wind-leaders/today/detail', { params })
}
```

按 `stock.ts` 现有函数写法对齐（有的用 `http.get`，有的解包 `res.data`），保持同文件风格。

- [x] **Step 3: 类型检查**

Run: `npx vue-tsc --noEmit`
Expected: 无新增错误

---

## Task 5: 前端——泡泡工具 19 档 + 线性半径

**Files:**
- Modify: `aistock-app-frontend/src/modules/market/utils/windLeaderBubble.ts`
- Test: `aistock-app-frontend/src/modules/market/utils/windLeaderBubble.spec.ts`（新建；需同步加入 `vitest.config.ts` include 列表）

- [x] **Step 1: 写失败测试**

```ts
import { describe, expect, it } from 'vitest'
import { calcTodayBubbleColor, calcTodayBubbleRadius } from '../windLeaderBubble'

describe('calcTodayBubbleRadius', () => {
  it('线性映射 20~50', () => {
    expect(calcTodayBubbleRadius(0, 100)).toBe(20)
    expect(calcTodayBubbleRadius(50, 100)).toBe(35)
    expect(calcTodayBubbleRadius(100, 100)).toBe(50)
  })
  it('空值与 0 归一为最小半径', () => {
    expect(calcTodayBubbleRadius(null, 0)).toBe(20)
    expect(calcTodayBubbleRadius(undefined, 100)).toBe(20)
  })
})

describe('calcTodayBubbleColor', () => {
  it('0 与 null 为灰', () => {
    expect(calcTodayBubbleColor(0)).toBe('#9ca3af')
    expect(calcTodayBubbleColor(null)).toBe('#9ca3af')
  })
  it('每 1% 一档，共 9 档，超出封顶', () => {
    expect(calcTodayBubbleColor(0.2)).toBe('#f7b3b3')
    expect(calcTodayBubbleColor(1)).toBe('#f7b3b3')
    expect(calcTodayBubbleColor(2)).toBe('#f28e8e')
    expect(calcTodayBubbleColor(8)).toBe('#55111a')
    expect(calcTodayBubbleColor(20)).toBe('#55111a')
  })
  it('下跌用绿色 9 档', () => {
    expect(calcTodayBubbleColor(-0.5)).toBe('#a7dcb8')
    expect(calcTodayBubbleColor(-3)).toBe('#63c187')
    expect(calcTodayBubbleColor(-9)).toBe('#07301c')
  })
})
```

- [x] **Step 2: 跑测试确认失败**

Run: `npx vitest run src/modules/market/utils/windLeaderBubble.spec.ts`
Expected: FAIL —— 函数未导出。

- [x] **Step 3: 实现**

```ts
export const TODAY_BUBBLE_NEUTRAL = '#9ca3af'
export const TODAY_BUBBLE_RED_SCALE = [
  '#f7b3b3', '#f28e8e', '#ec6a6a', '#e54d5e', '#cf3b4b',
  '#b52d3c', '#97222f', '#761a24', '#55111a',
] as const
export const TODAY_BUBBLE_GREEN_SCALE = [
  '#a7dcb8', '#86cfa0', '#63c187', '#18a058', '#158a4c',
  '#127340', '#0f5c34', '#0b4628', '#07301c',
] as const

/** 今日泡泡半径：成交额线性映射 20~50px（与波段/长线同区间） */
export function calcTodayBubbleRadius(amount: number | null | undefined, maxAmount: number): number {
  const a = typeof amount === 'number' && Number.isFinite(amount) && amount > 0 ? amount : 0
  const ratio = maxAmount > 0 ? Math.min(1, a / maxAmount) : 0
  return 20 + ratio * 30
}

/** 今日泡泡颜色：红 9 档（涨）+ 绿 9 档（跌）+ 灰（平/无数据），每 1% 一档 */
export function calcTodayBubbleColor(changePct: number | null | undefined): string {
  if (changePct === null || changePct === undefined || !Number.isFinite(changePct) || changePct === 0) {
    return TODAY_BUBBLE_NEUTRAL
  }
  const scale = changePct > 0 ? TODAY_BUBBLE_RED_SCALE : TODAY_BUBBLE_GREEN_SCALE
  const step = Math.min(9, Math.max(1, Math.ceil(Math.abs(changePct))))
  return scale[step - 1]
}
```

- [x] **Step 4: 跑测试确认通过**

Run: `npx vitest run src/modules/market/utils/windLeaderBubble.spec.ts`
Expected: PASS

---

## Task 6: 前端——`leaders.vue` 榜单与泡泡

**Files:**
- Modify: `aistock-app-frontend/src/modules/market/pages/leaders.vue`

- [x] **Step 1: 今日展示集合**

```ts
const TODAY_DISPLAY_LIMIT = 8
/** 今日档对外只展示前 8（榜单与泡泡共用同一集合） */
const todayVisibleBoards = computed(() => todayBoards.value.slice(0, TODAY_DISPLAY_LIMIT))
```

- [x] **Step 2: 泡泡数据改线性 + 19 档**

`bubbleData` 今日分支：

```ts
if (activeCycle.value === 'today') {
  const maxAmount = Math.max(0, ...todayVisibleBoards.value.map(b => b.amount ?? 0))
  return todayVisibleBoards.value.map(b => {
    const r = calcTodayBubbleRadius(b.amount, maxAmount)
    return {
      name: b.board_name,
      change: b.change_pct,
      subLabel: formatSignedPct(b.change_pct),
      radius: r,
      color: calcTodayBubbleColor(b.change_pct),
      fontSize: r >= 38 ? 12 : 10,
    }
  })
}
```

删除本地 `todayBubbleColor` 函数，改用导入的 `calcTodayBubbleColor` / `calcTodayBubbleRadius`。

- [x] **Step 3: 泡泡副标签按尺寸隐藏**

模板中涨幅文本加条件（仅今日档且半径 >= 30 才显示）：

```vue
<text
  v-if="activeCycle !== 'today' || b.radius >= 30"
  class="bubble-change"
  :style="{ fontSize: (b.fontSize - 3) + 'px' }"
>
  {{ b.subLabel }}
</text>
```

`bubble-name` 样式补充两行截断：

```scss
.bubble-name {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  word-break: break-all;
}
```

- [x] **Step 4: 气泡点击跳详情**

```ts
function selectBubble(b: Bubble) {
  if (activeCycle.value === 'today') {
    const board = todayVisibleBoards.value.find(item => item.board_name === b.name)
    if (board) {
      goTodayBoardDetail(board)
      return
    }
  }
  uni.showToast({ title: b.name, icon: 'none', duration: 800 })
}
```

- [x] **Step 5: 榜单改前 8 / 3 列 / 删龙头行**

模板：

- `v-for="(board, idx) in todayVisibleBoards"`；
- `:columns="3"`；
- 删除 `leader-mini-row` 整段（含 `v-if/v-else` 两个分支）。

`todayBoardStatItems`：

```ts
function todayBoardStatItems(board: TodayHotSpotBoard): StatGridItem[] {
  return [
    { label: '今日涨幅', value: formatSignedPct(board.change_pct), color: pctColor(board.change_pct) },
    { label: '成交额', value: formatAmount(board.amount) },
    {
      label: '领涨股涨幅',
      value: formatSignedPct(board.leading_stock?.change_pct),
      subtitle: board.leading_stock?.name || '--',
    },
  ]
}
```

`color` 取值参考现有 `sectorStatItems` 的 `'up' | 'down'` 写法；`pctColor` 若不存在则内联三元。

- [x] **Step 6: 跳详情带 source**

```ts
function goTodayBoardDetail(board: TodayHotSpotBoard) {
  const code = encodeURIComponent(board.board_code || '')
  const name = encodeURIComponent(board.board_name || '')
  uni.navigateTo({
    url: `/modules/market/pages/sector-detail?code=${code}&name=${name}&source=today`,
  })
}
```

- [x] **Step 7: 文案**

`bubbleHint` 今日分支改为「泡泡越大成交额越高，红色越深涨幅越大、绿色越深跌幅越大」。

- [x] **Step 8: 类型检查**

Run: `npx vue-tsc --noEmit`
Expected: 无新增错误

---

## Task 7: 前端——`sector-detail.vue` 支持 `source=today`

**Files:**
- Modify: `aistock-app-frontend/src/modules/market/pages/sector-detail.vue`

- [x] **Step 1: 读取参数**

`onLoad` 增加：

```ts
const detailSource = ref<'default' | 'today'>('default')
const sectorCode = ref('')

// onLoad(options)
sectorName.value = typeof options?.name === 'string' ? decodeURIComponent(options.name) : ''
sectorCode.value = typeof options?.code === 'string' ? decodeURIComponent(options.code) : ''
detailSource.value = options?.source === 'today' ? 'today' : 'default'
```

- [x] **Step 2: 加载分支**

```ts
async function loadData() {
  if (loading.value) return
  loading.value = true
  errorMessage.value = ''
  try {
    if (detailSource.value === 'today') {
      const res = await stockApi.getTodayHotSpotDetail(sectorCode.value, sectorName.value)
      sector.value = res?.sector ?? null
      if (!sector.value) errorMessage.value = '未找到该板块今日数据'
      return
    }
    // 原 getWindLeaders(40) 逻辑保持不变
  } catch {
    sector.value = null
    errorMessage.value = detailSource.value === 'today' ? '今日板块详情加载失败' : '板块数据加载失败'
  } finally {
    loading.value = false
  }
}
```

- [x] **Step 3: 统计项分支**

```ts
const sectorStatItems = computed<StatGridItem[]>(() => {
  const s = sector.value
  if (!s) return []
  if (detailSource.value === 'today') {
    return [
      { label: '今日涨幅', value: formatSignedPct(s.today_change), color: pctColor(s.today_change) },
      { label: '成交额', value: formatAmount(s.amount) },
      {
        label: '领涨股涨幅',
        value: formatSignedPct(s.leading_stock_info?.change_pct),
        subtitle: s.leading_stock_info?.name || '--',
      },
    ]
  }
  // 原「今日涨幅 / 均涨幅 / 成交额」逻辑保持不变
})
```

- [x] **Step 4: 空态与标题**

- 空态标题按来源区分：`detailSource === 'today' ? '未找到该板块今日数据' : '未找到该板块数据'`。
- 标题继续用 `sectorName`，为空回退「风口详情」。

- [x] **Step 5: 类型检查**

Run: `npx vue-tsc --noEmit`
Expected: 无新增错误

---

## Task 8: 文档、验证与记录

**Files:**
- Modify: `aistock-app-frontend/src/modules/market/AGENTS.md`
- Modify: `aistock-app-frontend/changelog-pending.md`
- Modify: `aistock-app-api/changelog-pending.md`

- [x] **Step 1: 更新 `market/AGENTS.md`**

`leaders.vue` 条目改为：今日档「泡泡线性大小 + 19 档红绿灰、前 8；榜单前 8、3 列（今日涨幅/成交额/领涨股涨幅+名称）、无单独龙头行、点击进 `sector-detail?source=today`」。

`sector-detail.vue` 条目补一句：支持 `source=today`，走 `GET /api/cn/wind-leaders/today/detail`，统计项为今日涨幅/成交额/领涨股涨幅。

- [x] **Step 2: 追加 changelog**

两个仓库 `changelog-pending.md` 各追加一条（文件+改动点+原因）。

- [x] **Step 3: 全量验证**

Run（app-api）: `npx tsc --noEmit`
Run（app-api）: `npx vitest run src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts`
Run（app-frontend）: `npx vue-tsc --noEmit`
Run（app-frontend）: `npx vitest run src/modules/market/utils/windLeaderBubble.spec.ts`

Expected: 全部通过。

- [ ] **Step 4: H5 手测**（未执行：本地后端/DB 不可用，仅完成类型检查与单测；真实数据下的成分股/K 线兼容性待线上验证）

启动后端 + `pnpm dev:h5`，打开 `http://localhost:5173/h5/` → 行情 → 风口龙头：

1. 今日档榜单与泡泡均为 8 个；
2. 第三列能看到领涨股名称与涨幅；
3. 点卡片 / 点泡泡都能进详情，标题为板块名；
4. 详情页统计为今日涨幅 / 成交额 / 领涨股涨幅，无 `+0.00%` 假值；
5. 切波段 / 长线档，视觉与行为无变化。

后端不可用时：只验证今日档错误态、重试按钮、切档不受影响。
