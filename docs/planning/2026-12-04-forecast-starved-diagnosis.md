# 大盘预见被「无现象」饿死 —— 生产诊断（2026-12-04）

> **状态**：诊断完成，待定修复归属。**本文不改任何代码**。
> **现象**：`prediction_records` 里 `source_type=market_trace` 自 2026-12-02 起每天 `status=skipped`，`skip_reason=attribution_status=not_applicable`；最后一次正常产出是 **12-01**（`hypothesis`）。
> **结论先行**：预见本身没坏，它的门禁是对的。**病根在 review 的「现象发现」把下跌日判成了「今天没有现象」**，而这一步依赖的罕见度分位既滞后又被单向阈值误用。

---

## 1. 证据链（全部来自生产库，2026-12-04 21:00 核查）

### 1.1 预见的 skipped 记录

| 日期 | status | skip_reason |
|---|---|---|
| 12-04 | skipped | `attribution_status=not_applicable` |
| 12-03 | skipped | 同上 |
| 12-02 | skipped | 同上 |
| 12-01 | **pending** | —（`prediction_status=hypothesis`） |

门禁在 `domain/prediction/prediction_service.py:773`：`attribution_status ∈ {confirmed, hypothesis}` 才预判。这条规则本身没错——没有归因结论时硬做预判就是编。

### 1.2 review 的 trace 到底说了什么

| 日期 | attribution_status | candidates | unresolved_questions |
|---|---|---|---|
| 12-04 | `not_applicable` | **0** | 「未检测到明确的市场主导现象」 |
| 12-03 | `not_applicable` | **0** | 同上 |
| 12-02 | `not_applicable` | **0** | 同上 |
| 12-01 | `hypothesis` | 4 | 若干数据缺口 |

**12-04 是跌停 104 家、等权 -4.02% 的极端杀跌日**，被判定"没有主导现象"——这不合理。所以问题在现象发现，不在预见。

### 1.3 现象发现为什么判 no_phenomenon

`domain/attribution/phenomenon_discovery.py:294` 的逻辑：规则分 ≥ `phenomenon_min_match_score`（2）后，还要过罕见度闸门——**`rarity[rule] < 0.90` 就丢弃**（`config.py:517`）。三个交易日的实测：

| 研判日 | 快照里 `phenomenon_rarity` | 当日 `state_rarity_daily` 实际行 | 结果 |
|---|---|---|---|
| 12-01 | `{rally:0.2244, decline:0.7756, style:0.2806, limit:0.4790}` | `{0.7715, 0.2285, 0.8918, 0.6814}` | hypothesis（靠 `sector_concentration`，该规则不受闸门约束） |
| 12-02 | 与 12-01 **完全相同**（= 11-30 的行） | `{0.7074, 0.2926, 0.6874, 0.7735}` | no_phenomenon |
| 12-03 | **空 dict**（未就绪 → 不启用闸门） | `{0.0140, 0.9860, 0.9820, 0.7515}` | no_phenomenon（规则分未达标，另需查 diagnostics） |
| 12-04 | `{rally:0.7074, decline:0.2926, ...}` = **12-02 的行** | **当日行不存在**（表最新到 12-03） | no_phenomenon（`decline 0.2926 < 0.90` 被闸门丢弃） |

两个独立缺陷叠在一起：

**缺陷 A：罕见度严重滞后**
快照里的 rarity 是 **T-2** 的数据（12-04 用 12-02 的行，12-02 用 11-30 的行）。因为 review 收盘后（15:30/18:30）就建快照，而 `state_rarity_daily` 要等日链当晚才算出来。

**缺陷 B：闸门是单向的**
`rarity >= 0.90` 才认"罕见"。但分位的方向是「越高越偏强」：`decline_rank` 高 = 跌得极端。12-04 真实行 `decline_rank=0.986`（够罕见），但快照拿到的是 T-2 的 `0.2926` → 被丢弃。

**缺陷 C（待 S4 owner 核）：`state_rarity_daily` 疑似整体错位一天**
12-03 那行（上涨 63%、涨停 106 的强势日）记的是 `breadth_rank=0.0140 / decline_rank=0.9860` —— 这组数值更像 **12-04**（上涨 8.25%、跌停 104）。而 12-04 的行**至今不存在**。若确认错位，则 A 的"滞后"部分其实是"错位"。

---

## 2. 三条修法（按代价排序）

| # | 修法 | 归属 | 代价 | 效果 |
|---|---|---|---|---|
| **1** | 闸门改**双侧**：`r >= 0.90 或 r <= 0.10` 都算罕见，中间区（0.10~0.90）才丢弃 | review（3 档红区，尹辰） | 改 1 处条件 + 3 条单测 | 12-04 若拿到正确 rarity 即可放行；不改变"只在罕见日认现象"的本意 |
| **2** | 快照明确读 **≤ 当日**的最近一条 rarity，并在 snapshot 里记 `rarity_as_of` | review / 或 app-api close-snapshot | 读侧回退 + 字段 | 消除 A；让"用的是哪天的分位"可审计 |
| **3** | 把 `state_rarity_daily` 的构建提前到 review 之前（日链顺序），或确认错位并修正 | S4 owner（组长） | 日链改动/回补 | 治本；但 review 收盘就跑，当日 rarity 依赖当日 state_daily，先天来不及 |

**我的建议**：先做 **1 + 2**（review 侧，一天能落），3 单独立项核错位。理由：1+2 不改数据口径，只是把"什么时候用哪天的分位"和"什么算罕见"说对；3 涉及回补与日链顺序，风险大且需先确认错位。

---

## 3. 验证方式（修完必须满足）

1. `flag_gate --agent prediction` 回放不回归；
2. 生产连续 3 个交易日 `market_trace` 不再是 `skipped/not_applicable`（跌、涨、分化各一天最好）；
3. `review` 的快照里出现 `rarity_as_of`，且与 `state_rarity_daily` 对应行一致；
4. 12-04 的冻结快照（若有）重放后 `discovery.status` 不再是 `no_phenomenon`。

## 4. 本诊断**没有**下结论的地方

- 12-03 为何 `rarity={}`：可能是 `window_days < 250` 或字段缺失，需看当天 close-snapshot 原始返回；
- `state_rarity_daily` 是否真错位一天：需 S4 owner 用 12-03/12-04 的 `state_daily` 复算对比；
- 12-03 规则分为何未达标：需打印 `RuleDiagnostic`（本次未取）。

---

## 5. 与 T10 的关系

T10（预见重设计）不解决这条：即便按新契约重做输出，**上游 review 判"今天没现象"，预见就仍然没有输入**。所以：

- 短期：按本文 §2 修 review 的 discovery，预见自动恢复；
- 中期：T10 设计（`docs/planning/2026-12-04-forecast-worker-redesign-design.md`）另议，其 `claims[]` 与 `stance` 仍以 review 溯源为父。
