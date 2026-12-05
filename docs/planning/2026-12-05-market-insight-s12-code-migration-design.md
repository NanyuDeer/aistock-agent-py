# 市场洞见 S12 代码迁移 — 实现设计

> **状态**：🟡 待评审（2026-12-05）
> **上游**：`plans/2026-11-25-insight-improvement-roadmap.md` S12；`docs/2026-12-04-市场洞见与溯源工作流会话纪要.md`（6 条代码评估）
> **任务书**：`aistock-agent-py/docs/planning/2026-12-04-market-insight-task-layers.md`
> **范围**：M2 / M3 / M4 / M5 / M6 / M9（M1、M7、M8 已完成）
> **原则**：**不加新能力**。只让同一份输入能被正确读出来、同一句话不撒谎。

---

## 1. 目标与非目标

### 1.1 目标

1. 回填出来的洞察**只用当时可得的样本**（无前视偏差）；
2. 约束段区分「余额位置」与「资金净变动」，基线公开匹配条件与样本范围；
3. 失效条件**不在出结论当天就已成立**；
4. 盘后消息**不能**用来解释盘中走势；
5. 手动切日不拿错报告，各区块能独立说明「我为什么没内容」。

### 1.2 非目标

- 不接新数据源、不改判定规则（`derive_position_index` 等）；
- 不做 S13 的四步溯源工作流（F1–F5）；
- 不重建历史 `state_rarity_daily`（M9 只修前瞻）；
- 不动板块预判、不动节奏大师。

---

## 2. 决定记录（评审用）

| # | 决定 | 理由 | 被否的选项 |
|---|---|---|---|
| D1 | 一个 spec，按仓分节 | payload 契约与验收只写一遍；M2 回填与 M6 失效条件共用同一套输出断言 | 拆两个/三个 spec（契约要写多遍，易漂） |
| D2 | M2 按日重算 PIT，**只复用统计口径不复用 bootstrap** | 研判层不消费 CI（只用 p25/p50/p75/prob_up/status）；bootstrap 会让单日重算变成分钟级 | 复用完整 S3（含 CI）：正确但慢一个量级；只截断 `date_min/max` 字段：**假 PIT** |
| D3 | M2 回填窗口 **≤60 交易日**，超出拒绝 | 60 日是洞察回填的真实需求上限；再长应走"重算历史"的独立工单 | 不限窗口：单次回填可能跑数小时且无人看 |
| D4 | **M2 验收判据从「等值」改为结构断言** | 日链格子本来就是「只用已实现收益的样本」，历史当日格子没有存档，「等值」不可执行 | 保留等值：永远无法验证（首版写错，本次修正） |
| D5 | M6 全废时 `invalidation=[]` + `degraded=["no_valid_invalidator"]` | 写一个永不成立的条件比留空更糟：它给人一种"有保护"的错觉 | 放宽阈值到永不触发；全部改相对式 |
| **D5-补**（2026-12-05 实施时补） | **相对式只在「存在看多基线（`baseline` 里有 `p50>0`）」时生成；相对目标跌破 0 或无可下降空间时丢弃** | 原规则「全部改相对式」与「全废为空」自相矛盾——若相对式永远可构造，空数组永远不会发生。真正让条件有意义的前提是「这句话可能错」：没有看多判断时，"再跌"没有保护对象。实测 12-04 广度 −10pp = −1.75%，是永不成立的条件，必须丢弃 | 相对式无条件生成（违背 D5）；放宽阈值（违背 M6 初衷） |
| D6 | M5 只做两对齐，首次公开时间外显为未决 | `first_published_at` 未物化（`event_entities` 只有 `event_start_time` 与 `publish_time`=抓取时间）；等它=把 M5 挂在别人身上 | 用 `publish_time` 当首发上限：会丢掉"早发布、晚抓取"的真证据 |
| D7 | M9 只修前瞻，不回补历史 | 历史 payload 已冻结不重算；且 M1 的 `as_of` 校验已使错位行不会被误用 | 全量重建 2000 天（不可逆、需先备份、收益低） |

---

## 3. M2：回填 PIT

### 3.1 现状与病

`scripts/backfill-market-insight.ts` 调 `loadCells(specVersion)` 读 `forward_return_dist`。那张表是**当前**的分布（样本截至最新交易日）。用它给 12-01 算洞察，等于让 12-01 的结论看到 12-01 之后才实现的收益。

### 3.2 设计

新增 `src/modules/insight/pitBaseline.ts`：

```ts
export interface PitInputs {
  states: Array<{ date: string; buckets: Record<string, number | null>; }>;
  indexPct: Array<{ date: string; pct: number }>;
}
export function cellsAt(inputs: PitInputs, cutoff: string): FrdCell[]
```

- **输入**：一次性读全序列（`state_daily` 的六维档位 + `index_daily` 的日收益），在内存里按 `cutoff` 切片；
- **输出**：与 `FrdCell` 同形（`dim/bucket/horizon/caliber/status/nEff/p25/p50/p75/probUp` + `dateMin/dateMax`），CI 字段置 `null`；
- **口径**：复用 `build-forward-dist.ts` 的 block 代表法（块长 = horizon）与 `n_eff` 门槛，**统计常量抽到 `src/modules/insight/forwardStats.ts` 共享**，避免两处漂移；
- **不查** `forward_return_dist`。

`scripts/backfill-market-insight.ts` 改为：读序列一次 → 逐日 `cellsAt(inputs, date)` → `selectCells` → 与现有 `buildInsight` 串联。

**窗口守卫**：`dates.length > 60` 直接抛错退出（提示改用分次回填），不写半套数据。

### 3.3 验收（替代原「等值」判据）

任取回填区间内 3 个日期，断言：

1. 每条 `baseline[].date_max <= 该日`；
2. 每条 `baseline[].n_eff` 不超过「截至该日可形成的完整块数」；
3. 同一 cutoff 调两次 `cellsAt`，结果逐字段相等（确定性）。

---

## 4. M3：切日与区块耦合（frontend）

| 改动 | 位置 | 行为 |
|---|---|---|
| 手动切日精确匹配 | `analytics/pages/traceability.vue`（`strictTarget` 路径） | 指定日期无 `completed` 报告 → 明确提示「该日无复盘报告」，**不回退**到更早日期 |
| 自动回退标明日期 | 同上（非 strict 路径） | 回退时标题栏显示「实际展示日期」，与请求日不同则加「（最近可用）」 |
| 位置卡独立 | `MarketInsightCard.vue` | 复盘报告缺失/失败时，位置卡仍按 `market_insight_daily` 独立渲染；两者都缺才整块空 |

验收：抽 3 个日期（有报告 / 无报告 / 失败）各走一遍，页面提示与数据来源一致。

---

## 5. M4：杠杆与基线的措辞

### 5.1 约束段拆分

现在 `buildConstraint(purge)` 用 `phase` 直接生成「两融仍在出清 / 出清回补中」，把**余额的相对位置**读成了**当日资金进出**。

改为两段拼接：

```
余额位置：距一年高点 -26.2%（第 19 个回合第 90 个交易日）
资金动向：余额较前一日 +0.4%（回升，未确认）
```

- 余额位置来自 `drawdown` + `episode_id/days`；
- 资金动向来自 `margin_daily` 当日与前一日之差（新增 `purge.balance_delta_pct`）；
- 「回升/回落」不升级为「加仓/撤资」——那是解释，不是事实。

### 5.2 基线公开范围

`buildBaselineItem` 文案末尾补：`（匹配条件：{dim}{bucket}；标的：{caliber}；窗口：{horizon} 日；样本 {n_eff} 个独立块，{date_min}~{date_max}）`。

验收：单测断言文案含四要素；线上抽 1 天人工核对。

---

## 6. M5：事件时点两对齐（agent-py）

`domain/attribution/market_trace_snapshot.py` 的证据入池处：

1. **发生时间对齐**：`source.occurred_at <= 行情启动时点`（取当日首个 15 分钟累计跌幅超阈值的时点；无盘中数据时退化为「当日收盘」）；
2. **抓取时间对齐**：`source.captured_at <= snapshot.captured_at`。

不满足的 source **不进证据池**，并在 `unresolved_questions` 追加：
「`{source_id}` 缺首次公开时间，无法判定是否为盘中已知；已按保守口径排除」。

不改 `SourceRecord` 契约（不新增字段），不改抓取侧。

验收：造一个「`occurred_at` 在收盘后、`captured_at` 当晚」的事件，重放后该 source 不在 `evidence_ids` 里，且未决问题含对应条目。

---

## 7. M6：失效条件

`buildInvalidation(state, purge, baseline)` 重写：

```
候选（三条，顺序固定）
 1 绝对：涨停家数 < max(100, 0.2×当日涨停)
 2 绝对：上涨占比 < max(0.35, 当日 − 0.30)
 3 绝对：出清回合结束（余额回到 −8% 以内）

逐条判定：
 未触发 → 采用原文
 已触发 → 换相对式（"较今日收盘再跌 2%" / "广度再降 10 个百分点"）
 仍不成立或无法构造 → 丢弃
全部丢弃 → invalidation = [] 且 degraded += "no_valid_invalidator"
```

每条带 `window`（5 / 20 交易日），写进 payload 的 `invalidation_windows`（加性字段），供 S13 做事后命中。

验收：12-04 复算不再出现「涨停回落到 100 家以下」；空数组路径单测覆盖。

---

## 8. M9：rarity 错位复核（agent-py 一次性脚本）

`scripts/audit_state_rarity_offset.py`：读 `state_daily` 12-01~12-04 的广度/涨停，按 S4 口径复算分位，与 `state_rarity_daily` 同日期行对比，输出：

- 若同日期行匹配 → 无错位，M9 关闭；
- 若 T 日行匹配的是 T+1 的输入 → 确认错位，修 `build-state-rarity` 的日期键，只修前瞻；
- 结果写进本 spec 附录。

---

## 9. 契约变更（加性）

| 字段 | 位置 | 说明 |
|---|---|---|
| `baseline[].date_min/date_max` | 已有（#175） | 本次开始**真正被用于** PIT 断言 |
| `purge.balance_delta_pct` | 新（`PurgeFacts`） | 余额较前一日的百分比变动，供 M4 写「资金动向」；缺失时该句省略，不写「未知」 |
| `invalidation_windows` | 新 | `string[]`，与 `invalidation` 一一对应的观察窗口 |
| `degraded` 新值 `no_valid_invalidator` | 已有字段新取值 | 前端显示「今日无可执行的失效条件」 |
| `purge_as_of` / `provenance.purge.trade_date` | 已有（#176） | 本次修 M4 时继续使用 |

**不变**：`degraded` 既有取值、`position/baseline/constraint` 字段名、`spec_version` 语义。

---

## 10. 失败与降级

| 场景 | 行为 |
|---|---|
| 回填超 60 日 | 抛错退出，不写库 |
| PIT 某格样本不足 | 该格 `status=insufficient` + `degraded` 记录，不编造 |
| 失效条件全废 | `invalidation=[]` + `no_valid_invalidator` |
| `occurred_at` 缺失 | 该事件不进证据池（fail-closed）+ 未决问题 |
| 前端目标日无报告 | 显式提示，不回退 |

---

## 11. 测试与验收

### 11.1 L1（代码）

- `pitBaseline`：切片正确性、确定性、窗口守卫各 1 例；
- `buildConstraint`：两段式文案、`balance_delta_pct` 缺失时的降级；
- `buildInvalidation`：三条路径（全未触发 / 部分换相对 / 全废为空+degraded）；
- 事件两对齐：拒收 + 未决问题各 1 例；
- 回归：`flag_gate --agent review` 不退化；洞察三测试文件不破。

### 11.2 L2/L3（部署与观察）

按 roadmap §S12「完成定义与评价窗口」执行：M2 回填当天、M4/M6 部署后 3 个交易日、M3 前端发版当天。

---

## 12. 实施顺序

```
M9 复算（只读，先做，结论影响 M2 的样本边界）
  → M2（app-api，改动最大）
  → M6（app-api，与 M2 共用 payload 断言）
  → M4（app-api，文案，独立可并行）
  → M5（agent-py）
  → M3（frontend，最后，依赖后端字段稳定）
```

---

## 13. 风险

| 风险 | 处理 |
|---|---|
| PIT 重算与日链统计口径漂移 | 常量抽到共享模块；加「同 cutoff 确定性」单测 |
| 回填结果与线上历史 payload 不一致（历史已被旧口径写过） | 只覆盖本次回填区间；不批量重写历史行，除非单独工单 |
| 失效条件改为相对式后信息量下降 | 相对式必须带基准值（「较今日收盘 3618.69 再跌 2%」） |
| M5 保守剔除过多证据 | 剔除项写进未决问题，可人工复核数量；若剔除率 > 30% 触发复审 |

---

## 14. 附录：M9 复算结果

**执行约定**：复算方式为「用 `state_daily` 截至前一日的历史，按分位 = 严格小于当日的比例重算 `breadth_rank / decline_rank / limit_rank`，再与 `state_rarity_daily` 同日行对比」。

**2026-12-05 13:15 已执行（SSH 恢复）。结论：无错位。**

按 499 交易日滚动窗口复算（与表里 `window_days=499` 对齐）：

| 日期 | 表 `breadth_rank` | 复算 | 表 `decline_rank` | 复算 | 表 `limit_rank` | 复算 |
|---|---|---|---|---|---|---|
| 12-01 | 0.2244 | **0.2244** | 0.7756 | 0.6653 | 0.4790 | 0.5351 |
| 12-02 | 0.7715 | **0.7715** | 0.2285 | 0.1323 | 0.6814 | 0.7335 |
| 12-03 | 0.7074 | **0.7074** | 0.2926 | 0.6152 | 0.7735 | 0.8196 |
| 12-04 | 0.0140 | **0.0140** | 0.9860 | 0.9679 | 0.7515 | 0.0681 |

1. **`breadth_rank` 四天全部逐位对齐** → 「日期键整体错位一天」的假设**不成立**，M9 关闭（按 D7 无需修改代码）；
2. 但 `decline_rank` / `limit_rank` 与「当日家数在 499 日窗口里的分位」**口径不一致**（12-04：表 0.7515 vs 家数分位 0.0681）。这不是错位，是**这两个分位的定义与我的复算假设不同**（可能用了跌停占比、或不同的分母）。**待 S4 owner 用其实现口径确认**，不影响 M1/M2 的结论。

> **同时更正一条我先前的错误结论**：我曾写「12-04 快照用的是 12-02 的分位」。实际快照里的 `{0.7074, 0.2926, 0.6874, 0.7735}` 与**表里 12-03 那一行完全一致** —— 是 **T-1**，不是 T-2。当时 12-03 行还没算出来（`computed_at=12-04 10:25Z`），所以我看表时误判成 12-02。结论不变（闸门用 T-1 分位判 T 日现象是错的），但事实要写对。

> 不再产出 `audit_state_rarity_offset.py`：它需要 `node_api` 提供 state 序列接口（不存在），发一个跑不起来的脚本比不发更糟。复算走「服务器上一次性 SQL + 记录结论」。
