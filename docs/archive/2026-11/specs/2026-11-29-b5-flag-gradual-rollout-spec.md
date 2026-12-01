# B5 执行 Spec：flag 灰度开启（让资深分析增强真正生效）

> 日期：2026-11-29
> 状态：**已定稿，待另开会话执行**
> 依据：北极星 §1.1/§1.2（资深分析师深度分析）+ §2.2（不是全部功能都需要资深分析）+ gap-inventory B5
> 前置：A1/A2/A3/A4 已执行、B6 框架已定稿

---

## 0. 目标

把 A1-A4（+B6）的 flag 从「默认关」灰度打开，让「资深分析师深度分析」真正生效——**只对深度 worker 开，轻量 worker 永不开关**（§2.2）。

## 1. 现状（已探查）

- 9 个相关 flag 全默认 `False`（见下），线上「资深分析增强」全部未通电。
- 项目已有灰度先例：`event_scoring_llm_enabled` / `gi_incremental_enabled` 均「默认关闭灰度开启」。
- 现成验证工具：iterate 的 `replay_runner`（回放历史案例）+ `evaluate_attribution`（归因相似度）+ `evaluate_verification`（到期验证）。

## 2. 方案：离线回放门控 + 逐 flag 开 + 观察 N 交易日

### 2.1 分两条线

**在线增强线**（B5 核心，直接影响 review/event 分析行为），按批开：

| 批 | flag | 内容 | 前置 |
|---|---|---|---|
| 1 | `review_v4_enhancement` | P0 反证 + 单写者裁决 | 无（最早最稳） |
| 2 | `review_on_demand_search` + `review_local_revision` | A2 搜索 + A1 回改 | 批 1 稳定 |
| 3 | `prediction_foresight_enabled` | A3 预见 agent | 批 2 稳定 |
| 4 | `review_collaboration_enabled` | P3 协作分档位 | **先探查 E17**（spawn_analysts 是否真调内核） |

`event_v4_enhancement`（P2 event）是另一个 worker，单独一批，可排在 review 之后。

**离线闭环线**（不影响在线分析，风险低，可并行推进）：`method_learning_enabled`（A4）+ `method_card_injection_enabled`（B6，待阶段 3 打通后）。

### 2.2 每批开启流程（四步）

1. **离线回放门控**：replay 历史真实案例，flag 关 vs 开各跑一遍，对比 `evaluate_attribution` / `evaluate_verification`，**不退化才放行**；
2. **开 flag**（单批单个或多个 flag 一起，看批次）；
3. **观察 N 交易日**（N=3~5）：无报错、无格式破坏、归因合理；
4. **人工抽检**：确认「过程变深」（反证数/搜索次数/回改次数增加）且「更深 = 更好」（参考资深分析师框架，§4）。

退化 → **回滚该 flag**（秒级，flag 翻转），不阻塞其它批。

### 2.3 双层验证标准

- **结果不退化（确定性）**：归因方向一致、主因命中、预判 hit 率，低于基线即回滚。
- **过程变深（人工抽检）**：反证数、搜索次数、回改次数增加；是否「更好」由人工参考资深分析师框架判断（北极星 §4：做系统的人对股票是小白，不凭感觉判）。

## 3. 关键决策（已定）

1. **顺序**：在线线 P0 → A2/A1 → A3 → 协作（最后，先探查 E17）；离线线并行。
2. **粒度**：逐个（或按批）flag 开，每个过离线回放门控。
3. **验证**：结果不退化（确定性）+ 过程人工抽检（双层）。
4. **观察窗**：N=3~5 交易日。

## 4. 验收标准

1. 批 1（P0 反证+单写者）通过离线回放门控并开启，观察期内无退化。
2. 每批开启有「离线门控结果 + 观察记录 + 抽检结论」留痕。
3. 任一 flag 退化可秒级回滚（flag 翻转），不影响其它 flag。
4. 轻量 worker（chat/播报）确认**未**开任何深度 flag。

## 5. 风险与回滚

- **静默降级**（HTTP 200 但内容错）：靠 `evaluate_attribution`（归因对照）持续抓，不是靠报错率。
- **token/成本上升**：A2 搜索 + A1 回改会多调 LLM，观察期内同时盯 token 用量（北极星 §1.4 token 管理）。
- 回滚：flag 翻转即回，无需重新部署。

## 6. 不动的部分

- 各 flag 背后的增强逻辑（A1-A4 已实现）。
- 轻量 worker 链路。
- brain_v4 源码已删，不引用旧路径。
