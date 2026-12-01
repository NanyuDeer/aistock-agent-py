# 前端报告/播报展示层统一（briefing.v1 信封 + 共享壳）设计规格

- 日期：2026-11-24
- 状态：待评审（批准后才进入实施）
- 仓库：`aistock-app-frontend`
- 架构依据：`docs/智慧大脑-架构与研判契约.md`（前端只渲染、一份研判多处渲染、6.4 briefing.v1）
- 已验收样板：`src/pages-sub-app/briefing/index.vue` + `src/pages-sub-app/briefing/components/BriefingView.vue`

## 1. 目标

把已验收的 `briefing.v1` 信封 + 共享组件壳模式，推广到前端剩余的两个真实用户可见展示面：

1. 首页「今日专属」卡片：数据源从 `getBrief` / `getReport('midday')` 收敛到 `getBriefing(slot, date)`，删除两套旧解析。
2. 双人播报详情页：音频条换成共享 `BriefingAudioBar`，消除重复外壳；双人对话稿仍走 `getBroadcast`。

不改后端接口、不改生成链路、不改 `briefing.v1` 契约。

## 2. 范围

### 2.1 纳入

| 展示面 | 文件 | 改动 |
|---|---|---|
| 首页今日专属卡 | `src/shared/utils/useBriefingCard.ts`、`src/modules/home/components/MorningContent.vue` | 改走信封 + 薄投射层 |
| 双人播报详情页 | `src/pages-sub-app/briefing-detail/index.vue` | 复用 `BriefingAudioBar` |
| 共享音频条 | `src/pages-sub-app/briefing/components/BriefingAudioBar.vue` | 新增 `detailable` 开关 |
| 旧解析清理 | `src/shared/utils/*` | 删除已无引用的旧解析文件与 spec |

### 2.2 不纳入

- `src/modules/chat/pages/agent-report.vue`：走 `analysis_reports` 契约，不是 briefing 信封；纳入需改后端。
- `src/modules/analytics/pages/traceability.vue`：走 `getMarketTraceReview`，契约不同。
- `src/pages-sub-app/briefing/prototype.vue`：保留现状，不删除。
- `src/shared/utils/eveningBriefCards.ts`：未确认全部引用，保持不动。
- `agentApi.getBrief` / `getReport` / `getBroadcast` 方法：保留，其它页面仍在用。

## 3. 现状与证据

| 事实 | 证据 |
|---|---|
| 早点听页已统一 | `briefing/index.vue` 调 `agentApi.getBriefing(slot, date)`，渲染 `BriefingView` |
| 首页卡仍是旧链路 | `useBriefingCard.ts` 用 `getReport('midday')` + `parseMiddayReport`、`getBrief(type, date)` + `parseBriefingReport` |
| 首页卡消费旧结构 | `MorningContent.vue` 使用 `report.items`、`report.degraded`、`report.missing_sources`、`middayReport.content.display_report.summary` |
| 详情页重复实现音频条 | `briefing-detail/index.vue` 内联 `.audio-bar`，与 `BriefingAudioBar.vue` 同款 |
| `getBriefing` 仅两处调用 | `briefing/index.vue`、`briefing/prototype.vue` |
| 旧解析引用面 | `briefingReport.ts` 被 `useBriefingCard` + `briefingAdapter` 引用；`middayReport.ts` 仅 `useBriefingCard` + spec；`reportCard.ts` 仅 `briefingAdapter` + spec；`briefingAdapter.ts` 仅 `BriefingSectionList` 的 `detectSentiment` 仍在用 |
| 信封无降级字段 | `shared/types/briefing.ts` 的 `BriefingEnvelopeV1` 无 `degraded` / `missing_sources` |

## 4. 设计决策

- **D1 单一数据源**：首页卡三个时段统一走 `getBriefing(slot, date)`；slot 映射 `morning→pre`、`midday→mid`、`evening→post`。
- **D2 薄投射层**：新增纯函数 `toBriefingCardModel(envelope)`，把信封投影成首页卡视图模型；`MorningContent` 不再接触信封或旧报告结构。
- **D3 回退口径与早点听页一致**：当日无报告时向前回退最多 7 个自然日；回退只改变卡片内容，不改变用户请求日期。
- **D4 移除降级徽标**：信封无 `degraded` / `missing_sources`，首页卡的「证据不完整」与「缺失来源」不再展示；不伪造数据。
- **D5 音频条复用**：`BriefingAudioBar` 新增 `detailable?: boolean`（默认 `true`）；详情页传 `false`，隐藏「›」，点击条体等同播放/暂停。
- **D6 旧解析下线**：删除已确认无引用的 `briefingReport.ts`、`middayReport.ts`、`reportCard.ts`、`briefingAdapter.ts` 及各自 spec；`detectSentiment` 内联到 `BriefingSectionList.vue`。

## 5. 详细设计

### 5.1 新增 `src/shared/utils/briefingCard.ts`

纯函数模块，不依赖 Vue，便于单测。

```ts
import type {
  BriefingEnvelopeV1,
  BriefingReportType,
  BriefingSlot,
} from '@/shared/types/briefing'

export interface BriefingCardModel {
  slot: BriefingSlot
  reportType: BriefingReportType
  /** 实际命中的报告日期（可能因回退早于请求日期）。 */
  date: string
  summary: string
  tags: string[]
  /** 可展示的洞见条数，不含头条。 */
  clueCount: number
}

export type BriefingFetcher = (
  slot: BriefingSlot,
  date: string,
) => Promise<BriefingEnvelopeV1 | null>

export type BriefingFallbackOutcome =
  | { kind: 'ready'; envelope: BriefingEnvelopeV1; date: string; offset: number }
  | { kind: 'empty' }
  | { kind: 'error' }

export function toBriefingCardModel(envelope: BriefingEnvelopeV1): BriefingCardModel

export async function fetchBriefingWithFallback(
  fetcher: BriefingFetcher,
  slot: BriefingSlot,
  startDate: string,
  maxDays?: number, // 默认 7
): Promise<BriefingFallbackOutcome>
```

`toBriefingCardModel` 规则：

1. `summary = envelope.display_report.summary`。
2. `tags` 优先取 `display_report.highlight.tags.map(t => t.text)`。
3. 无 highlight 标签时，按 `/[，,、+。！!？?]/` 切分 `summary`，过滤空串与长度 > 15 的片段，取前 3；单条超过 12 字截断并加 `…`。
4. 若 `summary` 命中 `/证据不足|未确认主因|暂无明确主因/`，`tags` 置空，避免把降级文案当标签。
5. `clueCount = display_report.sections.filter(s => !s.is_headline).length`。
6. `date`、`slot`、`reportType` 直接取自信封。

`fetchBriefingWithFallback` 规则：

1. 从 `offset = 0` 到 `maxDays`，日期用 `addCalendarDays(startDate, -offset)`（复用 `tradingTime`）。
2. 每次 `await fetcher(slot, date)`；返回非空信封立即返回 `ready`。
3. 抛异常时记录 `hadError = true` 并继续回退，不中断循环。
4. 全部为空：`hadError ? { kind: 'error' } : { kind: 'empty' }`。

### 5.2 改造 `src/shared/utils/useBriefingCard.ts`

保留：`HomeBriefingType`、`briefingTypeAtShanghaiTime`、`type`、`date`、`typeLabel`、`loading`、`status`、`refresh`。

替换：

```ts
export interface BriefingCardState {
  type: Ref<HomeBriefingType>
  date: Ref<string>            // 用户请求日期，不因回退改写
  typeLabel: ComputedRef<string>
  card: Ref<BriefingCardModel | null>
  loading: Ref<boolean>
  status: Ref<BriefingStatus>
  refresh: () => Promise<void>
}
```

删除：`summary`、`report`、`middayReport` 以及 `briefingReport` / `middayReport` 的导入与再导出。

`fetchData` 新流程：

1. `const seq = ++loadSeq`（新增模块内闭包计数），保证迟到结果不覆盖新状态。
2. `const outcome = await fetchBriefingWithFallback((slot, date) => agentApi.getBriefing(slot, date), SLOT_BY_HOME_TYPE[type.value], date.value, 7)`。
3. `seq !== loadSeq` 直接返回。
4. `ready`：`card.value = toBriefingCardModel(outcome.envelope)`，`status = 'ready'`。
5. `empty` / `error`：`card.value = null`，写入对应 `status`。
6. `catch`：`status = 'error'`、`card = null`。
7. `finally`：仅当 `seq === loadSeq` 时 `loading = false`。

常量：

```ts
const SLOT_BY_HOME_TYPE: Record<HomeBriefingType, BriefingSlot> = {
  morning: 'pre',
  midday: 'mid',
  evening: 'post',
}
```

### 5.3 改造 `src/modules/home/components/MorningContent.vue`

脚本：

- 解构改为 `card`，删除 `summary`、`report`、`middayReport`。
- 删除 `isDowngradedAttribution`、`marketAnomalyText`、`summaryTags`、`briefingClueCount`。
- `goBriefing` 的日期优先用 `card?.date ?? briefingDate`，保证回退时直接打开实际报告日期。

模板：

- 删除 `v-if="report?.degraded"` 的「证据不完整」节点。
- 删除 `report?.degraded && report.missing_sources.length` 的「缺失来源」节点。
- 午间报分支：`card` 存在时展示 `card.summary` 与 `card.tags`。
- 晨/晚报分支：`card.clueCount > 0` 时展示 `{{ card.clueCount }}条关键线索需关注` 与 `card.tags`；否则保留「暂无关键线索」。
- 空/错误/加载分支不变，仍由 `getBriefingDesc()` 输出。

样式：删除不再使用的 `.briefing-degraded`、`.briefing-missing` 规则。

### 5.4 改造 `src/pages-sub-app/briefing/components/BriefingAudioBar.vue`

- props 增加 `detailable?: boolean`，默认 `true`。
- 根节点点击：`detailable ? $emit('detail') : $emit('toggle')`。
- 「›」节点加 `v-if="detailable"`。
- 现有早点听页调用不传该 prop，行为不变。

### 5.5 改造 `src/pages-sub-app/briefing-detail/index.vue`

- 引入 `BriefingAudioBar`（`@/pages-sub-app/briefing/components/BriefingAudioBar.vue`）。
- 用以下节点替换内联 `.audio-bar`：

```vue
<BriefingAudioBar
  v-if="audioPath"
  :playing="isPlaying"
  :status-text="audioStatusText"
  :meta-text="`${typeLabel}播报 · 由悬浮球承载`"
  :detailable="false"
  @toggle="togglePlay"
/>
```

- 删除内联 `.audio-bar` / `.play-btn` / `.audio-info` / `.audio-status` / `.audio-meta` 样式。
- `SvgIcon` 若在文件其它位置仍有使用则保留，否则一并删除导入。
- `getBroadcast`、双人稿件渲染、`togglePlay` 逻辑不变。

### 5.6 清理旧解析

- `BriefingSectionList.vue` 内联：

```ts
function detectSentiment(text: string): Sentiment {
  if (/利好|上涨|增长|超预期|强势/.test(text)) return 'bull'
  if (/利空|下跌|下滑|低于预期|风险|承压/.test(text)) return 'bear'
  return 'mixed'
}
```

- 删除文件：
  - `src/shared/utils/briefingAdapter.ts` + `briefingAdapter.spec.ts`
  - `src/shared/utils/briefingReport.ts` + `briefingReport.spec.ts`
  - `src/shared/utils/middayReport.ts` + `middayReport.spec.ts`
  - `src/shared/utils/reportCard.ts` + `reportCard.spec.ts`

删除前在 `src` 内再执行一次引用检索；若出现本 spec 未列出的引用，停止删除并在实施记录中说明。

## 6. 边界与错误处理

| 场景 | 行为 |
|---|---|
| 当日无报告 | 向前回退最多 7 天；卡片展示最近可用报告 |
| 回退期间某天请求异常 | 记录异常并继续回退 |
| 7 天内全部为空 | `status = 'empty'`，沿用「晨报生成中，9:10后查看」等文案 |
| 7 天内全部异常 | `status = 'error'`，沿用「暂不可用，点击查看」 |
| 信封存在但 `sections` 为空 | `clueCount = 0`，展示「暂无关键线索」 |
| 信封存在但无 highlight 标签 | 从 summary 切分标签 |
| summary 为降级文案 | 不生成标签，避免把「证据不足」当关键词 |
| 快速连续刷新 | `loadSeq` 丢弃迟到结果 |

## 7. 测试策略（TDD）

### 7.1 新增 `src/shared/utils/briefingCard.spec.ts`

- `toBriefingCardModel`：
  - pre 信封有 `highlight.tags`：标签来自 highlight，`clueCount` 排除 `is_headline`。
  - mid 信封无 highlight：标签从 summary 切分，最多 3 条。
  - summary 含「证据不足」：`tags = []`。
  - `sections` 为空：`clueCount = 0`。
- `fetchBriefingWithFallback`（用假 fetcher）：
  - 首日返回 null、前一日有值：`ready` 且 `offset = 1`。
  - 全部 null：`empty`。
  - 首日抛异常、前一日有值：`ready`。
  - 全部抛异常：`error`。
  - 回退不超过 `maxDays`。

### 7.2 更新 `src/shared/utils/useBriefingCard.spec.ts`

- 保留上海时段测试。
- 源断言改为：包含 `getBriefing`、`toBriefingCardModel`、`fetchBriefingWithFallback`；不包含 `getBrief`、`getReport('midday')`、`parseBriefingReport`、`parseMiddayReport`。
- 增加 `SLOT_BY_HOME_TYPE` 映射断言（可经 Vite SSR 加载模块）。

### 7.3 更新 `src/modules/home/components/MorningContent.spec.ts`

- 删除「证据不完整」「缺失来源」「大盘无归因」三组旧断言，改为：
  - 断言使用 `card?.tags` 与 `card?.clueCount`。
  - 断言不再出现 `report?.degraded`、`missing_sources`、`isDowngradedAttribution`。
- 其余四宫格/节奏卡/洞见横条测试保持不变。

### 7.4 新增 `src/pages-sub-app/briefing-detail/index.spec.ts`

- 源断言：引入 `BriefingAudioBar`、使用 `:detailable="false"`、不再存在内联 `class="audio-bar"`。

### 7.5 删除测试

删除 `briefingAdapter.spec.ts`、`briefingReport.spec.ts`、`middayReport.spec.ts`、`reportCard.spec.ts`。

## 8. 验证命令与验收

```bash
cd d:\aistock\aistock-app-frontend
npm run type-check
npm run test
npm run test:node
```

- 三条命令全部通过。
- `git diff` 确认未改后端仓库、未改 `briefing.v1` 类型、未动 `prototype.vue`。
- 若本地后端/agent 服务可用：`npm run dev:h5` 检查首页卡、卡片跳转、详情页音频条；若不可用，在交付说明中标注「未做运行时验证」及原因。

## 9. 文档与变更记录

- 检查 `aistock-app-frontend/AGENTS.md` 是否仍描述旧 `useBriefingCard` 数据链路；若有，更新为 `getBriefing` + `toBriefingCardModel`。
- 在 `aistock-app-frontend/changelog-pending.md` 追加本次改动摘要。
- 本 spec 与 `tasks.md` 作为设计记录保留。

## 10. 风险与回滚

| 风险 | 缓解 |
|---|---|
| 首页卡视觉效果变化（少两个徽标） | 已确认接受；不新增假数据 |
| 回退逻辑导致打开旧日期 | `goBriefing` 使用 `card.date`，与展示内容一致 |
| 删除旧解析误伤未发现引用 | 删除前全仓检索 + `type-check` + 全量测试 |
| `BriefingAudioBar` 改动影响早点听页 | `detailable` 默认 `true`，原调用不传参，行为不变 |

回滚：整体回滚本次 commit；无后端与数据迁移，回滚成本低。

## 11. 批准项

实施前需确认：

1. 首页卡移除「证据不完整 / 缺失来源」展示。
2. 首页卡回退窗口为 7 个自然日，与早点听页一致。
3. 删除 `briefingAdapter.ts` / `briefingReport.ts` / `middayReport.ts` / `reportCard.ts` 及各自 spec。
4. `briefing-detail` 仅复用音频条外壳，双人稿件仍走 `getBroadcast`。
