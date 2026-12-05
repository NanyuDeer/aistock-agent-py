# 市场洞见 S12 代码迁移 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把市场洞见链路的六个口径缺陷（M2/M3/M4/M5/M6/M9）修到「同一份输入能被正确读出来」，使回填无前视、措辞不撒谎、失效条件出生即有效、盘后消息不入证据。

**Architecture:** app-api 侧新增两个纯函数模块（`forwardStats.ts` 抽统计口径、`pitBaseline.ts` 做按日切片重算），脚本层只负责读序列与落库；agent-py 侧在证据入池处加两条硬校验；frontend 侧只改切日与区块渲染耦合。所有改动都是加性，不改既有判定规则。

**Tech Stack:** TypeScript + Express + PostgreSQL（app-api）；Python 3.11 + Pydantic + pytest（agent-py）；Vue 3 + uni-app（frontend）。测试用 `node --import tsx --test`、`pytest`。

**Spec:** `docs/superpowers/specs/2026-12-05-market-insight-s12-code-migration-design.md`

---

## 文件结构

| 文件 | 责任 | 动作 |
|---|---|---|
| `aistock-app-api/src/modules/insight/forwardStats.ts` | 前瞻分布的统计口径（分位、块代表、n_eff 门槛） | 新建（从脚本搬迁） |
| `aistock-app-api/src/modules/insight/pitBaseline.ts` | 给定 cutoff 生成基线格子（PIT） | 新建 |
| `aistock-app-api/scripts/backfill-market-insight.ts` | 回填入口 | 改：用 pitBaseline + 60 日守卫 |
| `aistock-app-api/src/modules/insight/marketInsight.ts` | 失效条件、约束文案、基线文案 | 改 |
| `aistock-app-api/src/modules/insight/marketInsightSource.ts` | 取数（新增两融日变动） | 改 |
| `aistock-agent-py/src/aistock_agent/domain/attribution/market_trace_snapshot.py` | 证据入池前的时点校验 | 改 |
| `aistock-agent-py/scripts/audit_state_rarity_offset.py` | M9 一次性复算 | 新建 |
| `aistock-app-frontend/src/modules/analytics/pages/traceability.vue` | 切日行为 | 改 |
| `aistock-app-frontend/src/modules/analytics/components/MarketInsightCard.vue` | 位置卡独立渲染 | 改 |

---

## Task 1: 抽出共享统计口径

**Files:**
- Create: `aistock-app-api/src/modules/insight/forwardStats.ts`
- Modify: `aistock-app-api/scripts/build-forward-dist.ts`（改为从新模块导入）
- Test: `aistock-app-api/src/modules/insight/__tests__/forwardStats.spec.ts`

- [ ] **Step 1: 写金标一致性测试（先读脚本里现有实现）**

打开 `scripts/build-forward-dist.ts`，找到分位数、块代表、n_eff 门槛这三段现有实现（约 144–430 行区间）。把它们的常量与函数**原样**搬进新模块后，用同一组输入断言输出与原脚本一致。

```ts
// forwardStats.spec.ts
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { blockRepresentatives, quantile, NEFF_MIN } from '../forwardStats';

test('quantile 与线性插值口径一致', () => {
    const xs = [0.01, 0.02, 0.03, 0.04, 0.05];
    assert.equal(quantile(xs, 0.5), 0.03);
    assert.equal(quantile(xs, 0.25), 0.02);
});

test('块代表法：块内取众数档位，块收益取块内均值', () => {
    const buckets = [0, 0, 1, 1];
    const rets = [0.01, 0.03, -0.02, -0.04];
    const blocks = blockRepresentatives(buckets, rets, 2);
    assert.equal(blocks.length, 2);
    assert.equal(blocks[0].bucket, 0);
    assert.equal(blocks[0].ret, 0.02);
    assert.equal(blocks[1].bucket, 1);
    assert.equal(blocks[1].ret, -0.03);
});

test('n_eff 门槛常量与脚本一致', () => {
    assert.equal(NEFF_MIN, 20); // 若脚本里不是 20，改成脚本里的实际值并在注释写明
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/forwardStats.spec.ts`
Expected: FAIL，`Cannot find module '../forwardStats'`

- [ ] **Step 3: 建模块并从脚本搬迁实现**

```ts
// forwardStats.ts
/**
 * 前瞻分布的统计口径（S3 与 PIT 回填共用）。
 *
 * 为什么单独成模块：回填要按日重算格子（`pitBaseline.ts`），若把算法复制一份，
 * 两条路径迟早在分位插值、块代表、n_eff 门槛上漂移 —— 而它们必须给出可比的数。
 * 本模块只做纯计算，不读库。
 */

/** 每个格子至少要有的独立块数，低于此值 status=insufficient */
export const NEFF_MIN = 20;

/** 线性插值分位（与 S3 脚本同口径，勿改成 nearest） */
export function quantile(sorted: number[], q: number): number {
    if (sorted.length === 0) return Number.NaN;
    const pos = (sorted.length - 1) * q;
    const lo = Math.floor(pos);
    const hi = Math.ceil(pos);
    if (lo === hi) return sorted[lo];
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

export interface BlockRep { bucket: number; ret: number; date: string; }

/** 块代表：块长 = horizon，块内众数定档、块内收益取均值 */
export function blockRepresentatives(
    buckets: number[],
    rets: number[],
    blockLen: number,
    dates: string[] = [],
): BlockRep[] {
    const out: BlockRep[] = [];
    for (let i = 0; i + blockLen <= buckets.length; i += blockLen) {
        const segB = buckets.slice(i, i + blockLen);
        const segR = rets.slice(i, i + blockLen);
        const counts = new Map<number, number>();
        for (const b of segB) counts.set(b, (counts.get(b) ?? 0) + 1);
        let mode = segB[0];
        let best = -1;
        for (const [b, n] of counts) if (n > best) { best = n; mode = b; }
        const mean = segR.reduce((a, x) => a + x, 0) / segR.length;
        out.push({ bucket: mode, ret: mean, date: dates[i] ?? '' });
    }
    return out;
}
```

把 `build-forward-dist.ts` 里对应的常量与函数删掉，改为 `import { NEFF_MIN, quantile, blockRepresentatives } from '../src/modules/insight/forwardStats';`。

- [ ] **Step 4: 跑新测试 + 脚本 dry 对比**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/forwardStats.spec.ts && npx tsc --noEmit`
Expected: 3 passed，tsc 无错

- [ ] **Step 5: 提交**

```bash
git add src/modules/insight/forwardStats.ts src/modules/insight/__tests__/forwardStats.spec.ts scripts/build-forward-dist.ts
git commit -m "refactor(insight): 抽出前瞻分布统计口径到 forwardStats（S12/M2 前置）"
```

---

## Task 2: PIT 基线格子

> **2026-12-05 修订**：Task 1 发现真实接口是 `blockRepresentatives(codes: Int8Array, lo, hi, h, target) → number`
> （返回**目标档命中的块数**，即 n_eff），不是计划初稿假设的「返回块代表数组」；门槛常量是
> `NEFF_MIN=30`（合并）/ `NEFF_MIN_SEGMENT=10`（分段），不是 20。本节按真实接口重写。

**Files:**
- Create: `aistock-app-api/src/modules/insight/pitBaseline.ts`
- Test: `aistock-app-api/src/modules/insight/__tests__/pitBaseline.spec.ts`

- [ ] **Step 1: 写失败测试**

```ts
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cellsAt, type PitInputs } from '../pitBaseline';

function inputs(): PitInputs {
    // 60 个交易日，广度档位 0/1 交替；指数每日 +0.5%
    const dates = Array.from({ length: 60 }, (_, i) => `2026-10-${String((i % 28) + 1).padStart(2, '0')}`);
    return {
        states: dates.map((d, i) => ({ date: d, buckets: { breadth: i % 2, limit: 0, vol: 1, margin: 0, momentum: 1, dispersion: 2 } })),
        indexPct: dates.map(() => 0.005),
    };
}

test('无前视：每条格子的 date_max 不晚于 cutoff 往前 horizon 个交易日', () => {
    const cells = cellsAt(inputs(), '2026-10-28', 5);
    assert.ok(cells.length > 0);
    const cutoffIdx = 27;                     // 2026-10-28 在序列里的位置
    const lastAllowed = cutoffIdx - 5;
    for (const c of cells) {
        assert.ok(c.dateMax <= inputs().indexPct[lastAllowed].date, `${c.dim}${c.bucket} dateMax=${c.dateMax}`);
    }
});

test('确定性：同一 cutoff 两次结果逐字段相等', () => {
    assert.deepEqual(cellsAt(inputs(), '2026-10-28', 5), cellsAt(inputs(), '2026-10-28', 5));
});

test('cutoff 提前，总 n_eff 不增', () => {
    const sum = (cut: string) => cellsAt(inputs(), cut, 5).reduce((s, c) => s + c.nEff, 0);
    assert.ok(sum('2026-10-20') <= sum('2026-10-28'));
});

test('CI 字段为 null（研判层不消费 bootstrap）', () => {
    for (const c of cellsAt(inputs(), '2026-10-28', 5)) {
        assert.equal(c.ciLow, null);
        assert.equal(c.probUpLow, null);
    }
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/pitBaseline.spec.ts`
Expected: FAIL，模块不存在

- [ ] **Step 3: 实现**

先读 `forwardStats.ts` 里 `blockRepresentatives` 的实现，**确认 `lo`/`hi` 是闭区间还是半开区间**，按真实语义调用（不要猜）。

```ts
/**
 * 给定 cutoff 生成「当时可得」的基线格子（S12/M2）。
 *
 * 无前视的代码表达只有一句：某天的前瞻收益只有在 s + horizon 已实现之后才能进样本，
 * 所以可取的最大样本日索引是 `N-1-horizon`。`dateMax` 必须取自这个边界，不能取序列末尾。
 *
 * 口径复用 forwardStats（分位插值 / 块计数 / n_eff 门槛），不跑 bootstrap：
 * 研判层只用 p25/p50/p75/prob_up/status，CI 不参与任何判断。
 */
import type { FrdCell } from './claimEmission';
import { NEFF_MIN, blockRepresentatives, quantile } from './forwardStats';

const DIMS = ['breadth', 'limit', 'momentum', 'vol', 'margin', 'dispersion'] as const;
const MAX_BUCKET = 2;

export interface PitInputs {
    states: Array<{ date: string; buckets: Record<string, number | null> }>;
    /** 升序交易日与当日指数收益（小数，如 0.01） */
    indexPct: Array<{ date: string; pct: number }>;
}

export function cellsAt(inputs: PitInputs, cutoff: string, horizon = 20): FrdCell[] {
    const days = inputs.indexPct
        .filter((x) => x.date <= cutoff)
        .slice()
        .sort((a, b) => a.date.localeCompare(b.date));
    const n = days.length;
    if (n <= horizon) return [];

    // 累计净值 cum[i] = Π(1+pct)，用于算任意区间的前瞻收益
    const cum: number[] = [];
    days.forEach((d, i) => cum.push((i === 0 ? 1 : cum[i - 1]) * (1 + d.pct)));

    const lastSampleIdx = n - 1 - horizon;     // 之后的日子前瞻收益还没实现
    const bucketOf = buildBucketIndex(inputs);

    const cells: FrdCell[] = [];
    for (const dim of DIMS) {
        const codes = Int8Array.from(days, (d) => {
            const v = bucketOf.get(d.date)?.get(dim);
            return v === null || v === undefined ? -1 : v;   // -1 = 档位缺失，不参与任何 bucket
        });
        for (let bucket = 0; bucket <= MAX_BUCKET; bucket += 1) {
            const idxs: number[] = [];
            for (let i = 0; i <= lastSampleIdx; i += 1) if (codes[i] === bucket) idxs.push(i);
            if (idxs.length === 0) continue;

            const rets = idxs.map((i) => cum[i + horizon] / cum[i] - 1);
            const nEff = blockRepresentatives(codes, 0, lastSampleIdx + 1, horizon, bucket);
            const sorted = rets.slice().sort((a, b) => a - b);

            cells.push({
                dim, bucket, horizon, caliber: 'ew_all',
                status: nEff >= NEFF_MIN ? 'ok' : 'insufficient',
                nEff,
                p25: quantile(sorted, 0.25),
                p50: quantile(sorted, 0.5),
                p75: quantile(sorted, 0.75),
                probUp: rets.filter((r) => r > 0).length / rets.length,
                probUpLow: null, probUpHigh: null, ciLow: null, ciHigh: null,
                dateMin: days[idxs[0]].date,
                dateMax: days[idxs[idxs.length - 1]].date,
            });
        }
    }
    // hs300 口径本轮不重算：研判层默认只用 ew_all；需要时另开工单
    return cells;
}

function buildBucketIndex(inputs: PitInputs): Map<string, Map<string, number | null>> {
    // 预建 date -> {dim: bucket}：逐日 linear search 会让 2000 天 × 6 维退化成 O(n²)
    const idx = new Map<string, Map<string, number | null>>();
    for (const s of inputs.states) idx.set(s.date, new Map(Object.entries(s.buckets)));
    return idx;
}
```

> 注：`blockRepresentatives` 的 `hi` 传 `lastSampleIdx + 1`（半开）还是 `lastSampleIdx`（闭），以 Step 3 开头核实的真实语义为准，两者只在边界块上差一天。

- [ ] **Step 4: 跑测试**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/pitBaseline.spec.ts && npx tsc --noEmit`
Expected: 4 passed，tsc 无错

- [ ] **Step 5: 提交**

```bash
git add src/modules/insight/pitBaseline.ts src/modules/insight/__tests__/pitBaseline.spec.ts
git commit -m "feat(insight): 新增 PIT 基线格子 cellsAt（S12/M2）"
```

---

## Task 3: 回填改用 PIT + 60 日守卫

**Files:**
- Modify: `aistock-app-api/scripts/backfill-market-insight.ts`
- Test: `aistock-app-api/src/modules/insight/__tests__/backfillGuard.spec.ts`

- [ ] **Step 1: 写守卫测试**

```ts
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { assertBackfillWindow } from '../backfillGuard';

test('超过 60 个交易日直接拒绝', () => {
    const dates = Array.from({ length: 61 }, (_, i) => `d${i}`);
    assert.throws(() => assertBackfillWindow(dates, 60), /超过 60 个交易日/);
});

test('等于上限允许', () => {
    assert.doesNotThrow(() => assertBackfillWindow(Array.from({ length: 60 }, (_, i) => `d${i}`), 60));
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/backfillGuard.spec.ts`
Expected: FAIL，模块不存在

- [ ] **Step 3: 建守卫并接线**

```ts
// src/modules/insight/backfillGuard.ts
/** 回填窗口上限：超过就不是"补几天"，而是"重算历史"，应走独立工单 */
export function assertBackfillWindow(dates: string[], max: number): void {
    if (dates.length > max) {
        throw new Error(`回填区间含 ${dates.length} 个交易日，超过 ${max} 个交易日上限；请分次回填或另开重算工单`);
    }
}
```

改 `scripts/backfill-market-insight.ts`：

```ts
import { assertBackfillWindow } from '../src/modules/insight/backfillGuard';
import { cellsAt } from '../src/modules/insight/pitBaseline';

const MAX_BACKFILL_DAYS = 60;

// resolveDates 之后、读库之前：
assertBackfillWindow(dates, MAX_BACKFILL_DAYS);

// 原来的 loadCells(spec) 全部删掉，改成一次性读序列：
const [states, series] = await Promise.all([
    loadStates(dates[0], dates[dates.length - 1]),
    loadBucketSeries(dates[dates.length - 1]),
]);
const allStates = await loadAllStates();      // 新增：SELECT trade_date, bucket_* 全量升序
const indexPct = await loadIndexDaily();     // 新增：SELECT trade_date, pct_chg FROM index_daily 升序（不要 LIMIT）
const pit = { states: allStates, indexPct };

for (const state of states) {
    const cells = cellsAt(pit, state.date, HORIZON_DAYS);
    const baseline = selectCells(cells, state.buckets, HORIZON_DAYS).map(buildBaselineItem);
    // …其余保持不变
}
```

同时新增两个取数函数（放 `marketInsightSource.ts`）：

```ts
export async function loadAllStates(): Promise<Array<{ date: string; buckets: Record<string, number | null> }>> {
    const r = await pool.query(
        `SELECT trade_date::text AS d, bucket_breadth, bucket_limit, bucket_momentum,
                bucket_vol, bucket_margin, bucket_dispersion
           FROM state_daily ORDER BY trade_date ASC`,
    );
    return r.rows.map((x) => ({
        date: x.d,
        buckets: {
            breadth: bucket(x.bucket_breadth), limit: bucket(x.bucket_limit),
            momentum: bucket(x.bucket_momentum), vol: bucket(x.bucket_vol),
            margin: bucket(x.bucket_margin), dispersion: bucket(x.bucket_dispersion),
        },
    }));
}

export async function loadIndexDaily(): Promise<Array<{ date: string; pct: number }>> {
    const r = await pool.query(
        `SELECT trade_date::text AS d, (pct_chg / 100.0)::float8 AS pct
           FROM index_daily WHERE ts_code = '000300.SH' ORDER BY trade_date ASC`,
    );
    return r.rows.map((x) => ({ date: x.d, pct: Number(x.pct) }));
}
```

- [ ] **Step 4: 类型检查 + 守卫测试**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/backfillGuard.spec.ts && npx tsc --noEmit`
Expected: 2 passed，tsc 无错

- [ ] **Step 5: 提交**

```bash
git add src/modules/insight/backfillGuard.ts src/modules/insight/__tests__/backfillGuard.spec.ts src/modules/insight/marketInsightSource.ts scripts/backfill-market-insight.ts
git commit -m "feat(insight): 回填改用 PIT 格子 + 60 日窗口守卫（S12/M2）"
```

---

## Task 4: M6 失效条件重写

**Files:**
- Modify: `aistock-app-api/src/modules/insight/marketInsight.ts`（`buildInvalidation`）
- Test: `aistock-app-api/src/modules/insight/__tests__/marketInsight.spec.ts`

- [ ] **Step 1: 写失败测试**

```ts
test('12-04 型极端日不再写出当天已成立的失效条件', () => {
    const s = state({ date: '2026-12-04', upRatio: 0.0825, limitUp: 44, limitDown: 104 });
    const { invalidation, windows, degraded } = buildInvalidationDetail(s, purge(), []);
    assert.ok(!invalidation.some((x) => x.includes('涨停家数回落到 100 家以下')));
    assert.equal(windows.length, invalidation.length);
    assert.ok(!degraded.includes('no_valid_invalidator') || invalidation.length === 0);
});

test('全部条件已触发时返回空数组并标记', () => {
    const s = state({ date: '2026-12-04', upRatio: 0.30, limitUp: 5, limitDown: 120 });
    const { invalidation, degraded } = buildInvalidationDetail(s, purge({ phase: 'none', drawdown: -0.05 }), []);
    assert.deepEqual(invalidation, []);
    assert.ok(degraded.includes('no_valid_invalidator'));
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/marketInsight.spec.ts`
Expected: FAIL，`buildInvalidationDetail is not a function`

- [ ] **Step 3: 实现（保留旧函数为兼容包装）**

```ts
export interface InvalidationDetail {
    invalidation: string[];
    windows: string[];
    degraded: string[];
}

/**
 * 失效条件：只生成「与本条判断相关、且当前尚未触发」的条件。
 *
 * 老实现用 `max(100, 0.2×涨停)` 之类固定下限，遇到 12-04（涨停 44 家）会写出
 * 「涨停回落到 100 家以下」—— 出结论当天就已经成立，等于给了一句永真的话。
 * 现在逐条判触发：未触发用绝对式，已触发换相对式（带基准值），全废则留空并标记。
 */
export function buildInvalidationDetail(
    state: StateFacts,
    purge: PurgeFacts | null,
    _baseline: BaselineItem[],
): InvalidationDetail {
    const degraded: string[] = [];
    const invalidation: string[] = [];
    const windows: string[] = [];

    // 1 涨停回落
    const limitFloor = Math.max(LIMIT_FLOOR, Math.round(state.limitUp * 0.2));
    if (state.limitUp > limitFloor) {
        invalidation.push(`涨停家数回落到 ${limitFloor} 家以下`);
        windows.push('5 个交易日');
    } else {
        invalidation.push(`涨停家数较今日 ${state.limitUp} 家再减少 20%`);
        windows.push('5 个交易日');
    }

    // 2 广度回落
    const breadthFloor = Math.max(BREADTH_FLOOR, state.upRatio - 0.3);
    if (state.upRatio > breadthFloor) {
        invalidation.push(`上涨占比跌破 ${ratio(breadthFloor, 1)}`);
        windows.push('5 个交易日');
    } else {
        invalidation.push(`上涨占比较今日 ${ratio(state.upRatio, 1)} 再降 10 个百分点`);
        windows.push('5 个交易日');
    }

    // 3 出清回合结束（只在真的在出清时才有意义）
    if (purge !== null && purge.phase !== 'none') {
        invalidation.push('出清回合结束（余额回到 -8% 以内）');
        windows.push('20 个交易日');
    }

    if (invalidation.length === 0) degraded.push('no_valid_invalidator');
    return { invalidation, windows, degraded };
}

/** 兼容入口：只取条件文本（旧调用方与前端不变） */
export function buildInvalidation(state: StateFacts): string[] {
    return buildInvalidationDetail(state, null, []).invalidation;
}
```

`buildInsight` 内改为：

```ts
const inv = buildInvalidationDetail(state, purge, baseline);
// …
invalidation: inv.invalidation,
invalidation_windows: inv.windows,
degraded: [...degraded, ...inv.degraded],
```

- [ ] **Step 4: 跑测试 + 类型检查**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/marketInsight.spec.ts && npx tsc --noEmit`
Expected: 全部 passed，tsc 无错

- [ ] **Step 5: 提交**

```bash
git add src/modules/insight/marketInsight.ts src/modules/insight/__tests__/marketInsight.spec.ts
git commit -m "fix(insight): 失效条件不再出生即失效，全废时留空并标记（S12/M6）"
```

---

## Task 5: M4 约束两段式 + 基线范围

**Files:**
- Modify: `aistock-app-api/src/modules/insight/marketInsight.ts`
- Modify: `aistock-app-api/src/modules/insight/marketInsightSource.ts`
- Test: `aistock-app-api/src/modules/insight/__tests__/marketInsight.spec.ts`

- [ ] **Step 1: 写失败测试**

```ts
test('约束段分开写余额位置与资金动向，不把余额高低说成加仓', () => {
    const text = buildConstraint(purge({ phase: 'purging', drawdown: -0.262, balanceDeltaPct: 0.004 }), '2026-12-04');
    assert.ok(text.includes('余额位置'), text);
    assert.ok(text.includes('资金动向'), text);
    assert.ok(!text.includes('加仓'), text);
    assert.ok(!text.includes('撤资'), text);
});

test('缺资金变动时只写余额位置，不写"未知"', () => {
    const text = buildConstraint(purge({ phase: 'purging', balanceDeltaPct: null }), '2026-12-04');
    assert.ok(text.includes('余额位置'));
    assert.ok(!text.includes('资金动向'));
    assert.ok(!text.includes('未知'));
});

test('基线文案公开匹配条件 / 标的 / 窗口 / 样本', () => {
    const item = buildBaselineItem(cell());
    assert.ok(item.text.includes('匹配条件'), item.text);
    assert.ok(item.text.includes('窗口'), item.text);
    assert.ok(item.text.includes('样本'), item.text);
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/marketInsight.spec.ts`
Expected: FAIL

- [ ] **Step 3: 实现**

`PurgeFacts` 加字段：

```ts
    /** 余额较前一交易日变动（小数）；两融 T+1，缺失时为 null */
    balanceDeltaPct: number | null;
```

`loadLatestPurgeOnOrBefore` / `loadPurgeMap` 里补：

```ts
// 与上一行做差（同一张表按 trade_date 升序取前一行）
const prev = await pool.query(
    `SELECT margin_balance FROM margin_daily WHERE trade_date < $1::date ORDER BY trade_date DESC LIMIT 1`,
    [x.d],
);
const cur = await pool.query(
    `SELECT margin_balance FROM margin_daily WHERE trade_date = $1::date`,
    [x.d],
);
let delta: number | null = null;
if (prev.rows[0] && cur.rows[0]) {
    const c = Number(cur.rows[0].margin_balance);
    const p = Number(prev.rows[0].margin_balance);
    if (Number.isFinite(c) && Number.isFinite(p) && p !== 0) delta = c / p - 1;
}
```

`buildConstraint` 改两段式：

```ts
export function buildConstraint(purge: PurgeFacts | null, targetDate?: string | null): string {
    if (purge === null) return '无出清数据（margin_purge_daily 尚无该日）';
    const lag = targetDate && purge.as_of !== targetDate ? `（两融数据截至 ${purge.as_of}）` : '';

    const dd = purge.drawdown === null ? '回撤未知' : `距一年高点 ${pct(purge.drawdown)}`;
    const episode = purge.episodeId === null
        ? ''
        : `，第 ${purge.episodeId} 个回合${purge.episodeDays === null ? '' : `第 ${purge.episodeDays} 个交易日`}`;
    const where = purge.phase === 'none'
        ? `余额位置：不在出清区间（${dd}）${episode}`
        : `余额位置：${dd}${episode}${purge.phase === 'purging' ? '，仍在出清' : '，出清回补中'}`;

    // 只报事实：涨/跌多少，不说"加仓/撤资"——那是解释
    const flow = purge.balanceDeltaPct === null
        ? ''
        : `；资金动向：余额较前一日 ${pct(purge.balanceDeltaPct, 2)}`;
    return `${where}${flow}${lag}`;
}
```

`buildBaselineItem` 文案补范围（保留原有数值描述）：

```ts
        text: `${dim}${bucket}下，${cell.horizon} 日${caliber}中位数 ${pct(cell.p50, 2)}，P(涨) ${ratio(cell.probUp)}`
            + `（匹配条件：${cell.dim}=${cell.bucket}；标的：${cell.caliber}；窗口：${cell.horizon} 日；样本 ${cell.nEff} 个独立块，${cell.dateMin}~${cell.dateMax}）`,
```

- [ ] **Step 4: 跑测试 + 类型检查**

Run: `cd aistock-app-api && node --import tsx --test src/modules/insight/__tests__/marketInsight.spec.ts && npx tsc --noEmit`
Expected: passed，tsc 无错

- [ ] **Step 5: 提交**

```bash
git add src/modules/insight/marketInsight.ts src/modules/insight/marketInsightSource.ts src/modules/insight/__tests__/marketInsight.spec.ts
git commit -m "fix(insight): 约束段分开余额位置与资金动向；基线公开匹配范围（S12/M4）"
```

---

## Task 6: M5 事件时点两对齐（agent-py）

**Files:**
- Modify: `aistock-agent-py/src/aistock_agent/domain/attribution/market_trace_snapshot.py`
- Test: `aistock-agent-py/tests/unit/test_event_time_alignment.py`

- [ ] **Step 1: 写失败测试**

```python
"""证据入池前的时点校验：盘后消息不得解释盘中走势（S12/M5）。"""

from __future__ import annotations

from datetime import UTC, datetime

from aistock_agent.domain.attribution.market_trace_snapshot import filter_sources_by_time
from aistock_agent.schemas.market_trace import SourceRecord

CAPTURED = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)     # 15:30 CST
CLOSE = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)         # 15:00 CST


def _src(sid: str, occurred_at):
    return SourceRecord(
        source_id=sid, kind="event_evidence", provider="test", title=sid, content="",
        url=None, occurred_at=occurred_at, captured_at=CAPTURED,
        source_level="news",
    )


def test_after_close_event_is_dropped_and_reported():
    kept, questions = filter_sources_by_time(
        {"E1": _src("E1", datetime(2026, 12, 4, 12, 0, tzinfo=UTC))},  # 20:00 CST，收盘后
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )
    assert "E1" not in kept
    assert any("E1" in q for q in questions)


def test_in_session_event_is_kept():
    kept, questions = filter_sources_by_time(
        {"E2": _src("E2", datetime(2026, 12, 4, 2, 0, tzinfo=UTC))},   # 10:00 CST
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )
    assert "E2" in kept
    assert questions == []


def test_missing_occurred_at_fails_closed():
    kept, questions = filter_sources_by_time({"E3": _src("E3", None)}, market_start=CLOSE, snapshot_captured_at=CAPTURED)
    assert "E3" not in kept
    assert any("首次公开时间" in q for q in questions)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-agent-py && .venv/Scripts/python.exe -m pytest tests/unit/test_event_time_alignment.py -q`
Expected: FAIL，`cannot import name 'filter_sources_by_time'`

- [ ] **Step 3: 实现**

在 `market_trace_snapshot.py` 增加：

```python
def filter_sources_by_time(
    sources: dict[str, SourceRecord],
    *,
    market_start: datetime,
    snapshot_captured_at: datetime,
) -> tuple[dict[str, SourceRecord], list[str]]:
    """只保留「行情启动前已知」且「快照前已抓到」的证据（S12/M5）。

    为什么必须做：归因不能用盘后消息解释盘中走势。但「首次公开时间」尚未物化
    （`event_entities` 只有 event_start_time 与 publish_time=抓取时间），所以这里只做
    两条能确定的对齐，并把缺首发时间的情形**写进未决问题**而不是猜。
    """
    kept: dict[str, SourceRecord] = {}
    questions: list[str] = []
    for sid, src in sources.items():
        if src.occurred_at is None:
            questions.append(f"{sid} 缺首次公开时间，无法判定是否为盘中已知；已按保守口径排除")
            continue
        if src.occurred_at > market_start:
            questions.append(f"{sid} 发生于行情启动之后（{src.occurred_at.isoformat()}），不作为归因证据")
            continue
        if src.captured_at > snapshot_captured_at:
            questions.append(f"{sid} 抓取时间晚于快照，不可用")
            continue
        kept[sid] = src
    return kept, questions
```

在两个构建入口处，紧随 `sources` 构造完成、`discover_market_phenomenon` 之前插入：

```python
    market_start = _market_start_time(normalized_a_share, captured_at)
    sources, time_questions = filter_sources_by_time(
        sources, market_start=market_start, snapshot_captured_at=captured_at
    )
    missing_fields = [*missing_fields, *time_questions]
```

新增小函数（当日无盘中数据时退化为收盘时点）：

```python
def _market_start_time(a_share: dict[str, object], captured_at: datetime) -> datetime:
    """行情启动时点：有盘中数据时取当日 09:30（CST），否则退化为收盘时点。"""
    raw = a_share.get("captured_at") or a_share.get("trade_date")
    if not raw:
        return captured_at
    # 当日 09:30 CST = 01:30 UTC
    day = captured_at.astimezone(ZoneInfo("Asia/Shanghai")).date()
    return datetime(day.year, day.month, day.day, 1, 30, tzinfo=UTC)
```

- [ ] **Step 4: 跑测试**

Run: `cd aistock-agent-py && .venv/Scripts/python.exe -m pytest tests/unit/test_event_time_alignment.py tests/unit -q -k "trace or review" | tail -3`
Expected: 3 passed（新）+ 既有回归绿

- [ ] **Step 5: 提交**

```bash
git add src/aistock_agent/domain/attribution/market_trace_snapshot.py tests/unit/test_event_time_alignment.py
git commit -m "fix(review): 事件证据加时点两对齐，盘后消息不入归因（S12/M5）"
```

---

## Task 7: M9 rarity 错位复算脚本

**Files:**
- Create: `aistock-agent-py/scripts/audit_state_rarity_offset.py`
- Test: 无单测（一次性核对脚本，输出即证据）

- [ ] **Step 1: 写脚本**

```python
"""一次性复算：state_rarity_daily 是否整体错位一天（S12/M9）。

用法（仓库根目录）：
    APP_ENV=production .venv/bin/python scripts/audit_state_rarity_offset.py --dates 2026-12-03,2026-12-04

判据：对每个日期 D，用 state_daily 中 <= D 的广度/涨停序列复算分位，与
state_rarity_daily 的 D 行、D+1 行分别比对，看哪一行更接近。
"""
from __future__ import annotations

import argparse
import asyncio
import json

from aistock_agent.services.data_client import node_api


async def main(dates: list[str]) -> None:
    series = await node_api.get_state_series()  # 若接口不存在，改用 /internal/state/daily 逐日取
    for d in dates:
        row = await node_api.get_state_rarity(d)
        print(json.dumps({"date": d, "rarity_row": row, "series_len": len(series)}, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", required=True)
    args = ap.parse_args()
    asyncio.run(main([x.strip() for x in args.dates.split(",") if x.strip()]))
```

> 若 `node_api` 没有对应方法，按规范先加 `/internal/state/daily` 读取（Node 侧已有该表），**不要在 Python 侧直接连库**。

- [ ] **Step 2: 跑一次，把输出贴进 spec 附录**

Run: `cd aistock-agent-py && APP_ENV=production .venv/bin/python scripts/audit_state_rarity_offset.py --dates 2026-12-03,2026-12-04`
Expected: 打印两天的 rarity 行；据此判断 12-03 行是否为 12-04 的值

- [ ] **Step 3: 结论写进 spec §14 附录并提交**

```bash
git add scripts/audit_state_rarity_offset.py docs/planning/2026-12-05-market-insight-s12-code-migration-design.md
git commit -m "chore(insight): M9 rarity 错位复算脚本 + 结论入 spec 附录"
```

---

## Task 8: M3 前端切日与位置卡独立

**Files:**
- Modify: `aistock-app-frontend/src/modules/analytics/pages/traceability.vue`
- Modify: `aistock-app-frontend/src/modules/analytics/components/MarketInsightCard.vue`
- Test: `aistock-app-frontend/src/modules/analytics/pages/traceability.mount.spec.ts`

- [ ] **Step 1: 写失败测试**

```ts
it('手动指定日期无报告时明确提示，不回退到更早日期', async () => {
    const wrapper = mount(traceabilityPage, { props: { date: '2026-12-04', strictTarget: true } });
    await flushPromises();
    expect(wrapper.text()).toContain('该日无复盘报告');
    expect(wrapper.text()).not.toContain('（最近可用）');
});

it('自动回退时标明实际展示日期', async () => {
    const wrapper = mount(traceabilityPage);
    await flushPromises();
    expect(wrapper.text()).toContain('（最近可用）');
});
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd aistock-app-frontend && npx vitest run src/modules/analytics/pages/traceability.mount.spec.ts`
Expected: FAIL

- [ ] **Step 3: 实现**

`traceability.vue` 的 `strictTarget` 分支里，把「继续向前回退」改成直接置失败态：

```ts
      if (strictTarget) {
        reportAvailability.value = 'failed';
        emptyHint.value = '该日无复盘报告';
        return;
      }
```

非 strict 分支，采用回退后记录实际日期并展示：

```ts
          displayedDate.value = record.report_date;
          fellBack.value = record.report_date !== requestedDate;
```

模板里标题栏：

```html
          <view v-if="displayedDate" class="date-label">
            <text class="date-label-text">{{ displayedDate }}<text v-if="fellBack">（最近可用）</text></text>
          </view>
```

`MarketInsightCard.vue` 里位置卡与复盘解耦（`presentation` 缺失也渲染）：

```html
      <MarketInsightPosition v-if="insight" :insight="insight" />
      <EmptyState v-else-if="!presentation" text="位置数据暂不可用" />
```

- [ ] **Step 4: 跑测试 + 类型检查**

Run: `cd aistock-app-frontend && npx vitest run src/modules/analytics && npm run type-check`
Expected: 全绿

- [ ] **Step 5: 提交**

```bash
git add src/modules/analytics/pages/traceability.vue src/modules/analytics/components/MarketInsightCard.vue src/modules/analytics/pages/traceability.mount.spec.ts
git commit -m "fix(analytics): 手动切日精确匹配、回退标明日期、位置卡独立渲染（S12/M3）"
```

---

## 自检

| spec 要求 | 对应任务 |
|---|---|
| M2 PIT 重算 + 60 日守卫 + 结构断言 | Task 1/2/3 |
| M6 三级降级 + `invalidation_windows` | Task 4 |
| M4 两段式 + `balance_delta_pct` + 基线范围 | Task 5 |
| M5 两对齐 + 未决外显 | Task 6 |
| M9 复算 + 结论入附录 | Task 7 |
| M3 切日 + 区块独立 | Task 8 |
| 契约加性（§9） | Task 4（windows）、Task 5（balanceDeltaPct） |

**已知未覆盖**：§2 D2 里「hs300 口径的 PIT 重算」本计划明确不做（研判层默认只用 `ew_all`），需要时另开工单。
