# A4 执行 Spec：方法学习闭环（error_tags 聚合 → 方法候选 → 离线 A/B → 晋级）

> 日期：2026-11-28
> 状态：**已定稿，待另开会话执行**
> 依据：北极星 north-star §3.5/§4（越用越聪明 + 离线 A/B 才发布）+ gap-inventory A4
> 前置：A2/A1/A3 已执行；目录迁移已完成（iterate 在 `iterate/`，方法卡在 `prompts/methods/`，方法评测在 `research/methods/evaluator.py`）

---

## 0. 最终目标（北极星原话）

> §3.5「方法改进必须离线 A/B 后发布，不允许线上自动改方法。」
> §4「越用越聪明由真实结果和离线评测驱动，不允许线上自动改方法。」

最终目标：把「到期验证 → 错误标签 → 方法候选 → 离线回放 A/B → 晋级 → 人工复核发布」这条闭环**接起来**，实现从真实错误中稳定进步——但**绝不线上自动改方法**，方法卡改动必须离线 A/B 达标 + 人工复核后才发布。

## 1. 现状（已探查确认）

- `iterate/evaluator.py::evaluate_attribution` 产出 `ScoreDetail.error_tags`（方向错误/主因错误/过度自信等），但**无下游消费**。
- `research/methods/evaluator.py` 的 `candidate_from_error_axes` / `compare_method_ab` / `promote_after_ab` 及 `method_selector.read_method_version` / `next_promoted_version` **均只有定义、无人调用**。
- `iterate/scheduler.py` 两个 cron：`iterate_case_build`（16:30 建案例）+ `iterate`（回放评分），但「错误标签 → 方法候选 → A/B」没接进流程。
- 结论：闭环「有函数没接电」（对应 code-layering-inventory §八）。

## 2. 改造方案（核心，对齐主流 + 北极星）

在 iterate 流程后置，加一个「方法学习」环节，形成完整闭环：

```
evaluate_attribution 产出 error_tags（已有）
  → 【聚合】按方向轴 + 周窗口聚合，某轴错误 ≥3 次才触发（避免单条打补丁）
  → candidate_from_error_axes 生成方法候选（draft）
  → 离线回放 A/B（复用 replay_runner，钉住固定案例集前后对照）
  → compare_method_ab（新卡不劣于旧卡才晋级）
  → promote_after_ab（ab_passed = 可提交人工复核）
  → 人工复核后才真正改方法卡（绝不线上自动改）
```

**对齐主流 + 北极星**：
- 聚合「找高频共性错误、不打补丁」= 腾讯 FDE「badcase 聚类找共性」+ 微语「不当补丁匠」。
- 离线回放 A/B「钉住样本前后对照」= 任务回放（非「再跑一遍」）。
- 「绝不线上自动改方法」= 微语「自进化不是让模型自我改写规则」= 北极星 §4。

## 3. 关键决策（已定）

1. **聚合**：按「方向轴 + 周窗口」聚合，某轴错误累计 **≥3 次** 才生成候选（两者结合，用户已确认）。
2. **断点**：iterate 回放评分后置环节（或独立每周 cron），聚合过去一周 error_tags → `candidate_from_error_axes`。
3. **离线 A/B**：复用 `iterate/replay_runner.py`，把方法候选（新方法卡）喂进固定案例集回放，与旧方法卡对比。
4. **晋级门禁**：`compare_method_ab + promote_after_ab`，**只产出 draft / ab_passed，绝不写生产方法卡**；人工复核后才真正改 `prompts/methods/*.yaml`。

## 4. 验收标准

1. feature flag（如 `method_learning_enabled`，默认 false）开启时，error_tags 按周聚合、某轴 ≥3 次触发方法候选生成。
2. 候选是 draft（`draft=True` / 不写生产），change_summary 由方向轴 + 诊断文本拼出（复用 `candidate_from_error_axes`）。
3. 离线 A/B 用固定案例集回放，`compare_method_ab` 判「新卡不劣于旧卡才晋级」，退化案例被列出。
4. `promote_after_ab` 达标 → `ab_passed`（仅表示「可提交人工复核」），**不写生产方法卡**。
5. 零回归：flag 关闭时 iterate 流程与改造前一致，测试全绿。

## 5. 风险与回滚

- 自动改方法风险 → 严格「离线 A/B 达标 + 人工复核才发布」，代码只产 draft，绝不写生产方法卡。
- 聚合阈值过松 → 单条错误就打补丁；过紧 → 永远不触发。默认「周窗口 + 某轴 ≥3」，阈值进 config 可调。
- 回滚：flag 关掉即回改造前。

## 6. 不动的部分

- `candidate_from_error_axes` / `compare_method_ab` / `promote_after_ab` 本身（P4 已实现，只接线）。
- iterate 的建案例 / 回放评分流程。
- 方法卡 YAML 的生产发布（人工步骤，代码不做）。

---

## 7. 执行记录（2026-11-29）

### 7.1 执行前探查发现的障碍（已与用户确认方向）

spec §2 假设「把候选卡喂进固定案例集回放」即可产生差异，但代码探查坐实：**方法卡此前不进入任何 agent 的 prompt**——

- `load_method_card` 全仓只被 `research/verification/error_retrieval.py`（检索语料）与测试调用；
- `select_method` 只被 `research/problem_definer.py` 用，而 `define_problem` **零调用**；
- review 的 prompt 是静态常量（`prompts/workers/review.py` 的 `REVIEW_PROMPT` / `REVIEW_RESEARCH_PROMPT`）。

因此「旧卡 vs 新卡各回放一遍」两次输入完全相同 → `compare_method_ab` 恒判通过 → 候选一路到 `ab_passed`，
即**假 A/B**，违反 north-star §3.5「方法改进必须离线 A/B 后发布」。

### 7.2 用户确认的两项决策

1. **补注入通道做真 A/B**：新增 `research/methods/method_prompt.py`（确定性渲染 + `REPLAY_METHOD_CARD_INJECT` /
   `REPLAY_METHOD_CARD_PATH`），review 研究阶段与汇总裁决两处 prompt 追加方法卡小节；注入默认关，关闭时逐字节零变化。
   两臂都在注入态下比较：旧卡臂用生产卡，新卡臂用写进数据目录的临时候选卡（生产卡全程只读）。
2. **固定案例集 = 手工钉死名单**：`config.method_learning_ab_case_ids`。跨版本可比；为空则 fail-closed 不出 `ab_passed`。

### 7.3 落地位置（目录迁移后）

- `iterate/method_learning.py`：聚合 + 接线（`aggregate_error_axes` / `run_method_ab` / `run_method_learning` /
  `pending_promotions`），只调用 P4 既有函数，未重写。
- `iterate/evaluator.py`：`ScoreDetail.error_axes`（口径 5 的轴，聚合的结构化输入；`error_tags` 保留兼容）。
- `iterate/scheduler.py`：独立周 job（默认周日晚 18:00），flag 关闭不注册。
- `config.py`：`method_learning_enabled`(false) / `_window_days`(7) / `_min_axis_hits`(3) / `_ab_case_ids`(手工) /
  `method_card_injection_enabled`(false) / `iterate_method_learning_cron`。

### 7.4 验收对照（spec §4）

| 验收项 | 落地 |
|---|---|
| 1. flag 开时按轴 + 周窗口聚合，某轴 ≥3 触发 | `aggregate_error_axes`（只算基线轮、同案例同轴去重、无路由 agent 跳过） |
| 2. 候选恒 draft，change_summary 复用 `candidate_from_error_axes` | `candidate_from_cluster`；`draft=True` / `applied_to_production=False` |
| 3. 固定案例集回放，退化案例列出 | `run_method_ab` → `compare_method_ab`（`degraded_case_ids` 随证据落盘） |
| 4. `ab_passed` 仅可提交人工复核，不写生产卡 | 只写 `data/method_candidates/`；测试用卡目录指纹断言零改动 |
| 5. 零回归 | flag 关闭：不注册 job、不聚合、不回放、prompt 逐字节不变；4975 passed |

### 7.4.1 一个隐藏坑（已守）

注入渲染有 6 条/字段的截断上限。若候选卡的新步骤追加在 `research_steps` 末尾，长卡上会被截掉 →
两臂渲染结果又变相同 → A/B 假通过。因此新步骤**插在最前**，并加测试
`test_candidate_card_diff_survives_render_truncation` 守卫。

### 7.5 收口（2026-11-29 第二轮：检索业界主流 + 对齐北极星后）

#### 7.5.1 开启顺序：S1→S5，注入通道先自证

业界主流把「提示/方法变更」和代码变更放在同一条流水线：**离线 eval → shadow → canary → 在线 A/B → 全量**，
每步都有门禁与秒级 kill switch；「把 prompt 改动当配置修改直接上线」被称为线上质量事故最常见来源
（ofox.ai / plumephp / tianpan prompt-canary / aiengineeringfromscratch）。
北极星 §3.5/§4 更严格：方法改进必须离线 A/B 后发布，不允许线上自动改方法。

因此本闭环的开启顺序固定为：

| 阶段 | 动作 | 门禁 |
|---|---|---|
| S1 | 开 `method_learning_enabled`，注入仍关 | 只产 draft + 证据，线上零变化（等价 shadow） |
| **S2** | **`run_injection_selfcheck`：不注入 vs 生产卡注入** | `safe_to_enable=True`（不劣化）才可进入 S3 |
| S3 | 开 `method_card_injection_enabled` | kill switch = 关 flag，秒级回滚 |
| S4 | 轴聚合 → 候选卡 A/B（旧卡注入 vs 候选卡注入） | `compare_method_ab.promote` + 无退化案例 |
| S5 | 人工复核 → 手改方法卡 + 版本号 | `pending_promotions` 待办；代码不写生产卡 |

**为什么 S2 不可跳**：注入本身是行为变更。若注入让输出变差，"在注入态下比卡"得到的 `ab_passed`
只是把一次退化包装成一次晋级。所以**通道先过门，卡片再比**。

#### 7.5.2 AI 诊断：接进来，但只作参考

用户决策（2026-11-29）：接 LLM 诊断，仅作参考。落地口径：

- `diagnose_cluster` 复用 `error_retrieval.generate_diagnosis`，每聚簇最多 3 个案例（成本上限）；
- 产物**强制标注「（AI 猜测，待人工核实）」**后写入 `change_summary`；
- 失败/空返回 fail-open → 退到聚簇自带的确定性差距文本（`gap_analysis`，可审计、不编造）；
- `method_learning_diagnosis_enabled`（默认 True）可一键关回纯确定性聚合。

依据：错误分析主流要求「前 30 条人工标注、rubric 后置、judge 与人工一致率 80–90% 才上线」，
自动进化系统（GEPA/Hermes）也只产候选 + 强制 PR 人工审查；北极星 §6.4 要求方法改动经
「结构化还原 → 正例/反例/失败案例 → 冻结案例回放 → 版本化发布」。所以 AI 诊断**不能**成为
"方法该怎么改"的结论。

#### 7.5.3 macro_overview：保持 fail-closed（刻意不做）

`macro_overview` 没有可迭代 agent，因此没有回放入口。用"检索命中率"之类代理指标替代 A/B 会制造虚假信心
（主流：通用指标制造虚假信心；北极星 §6.4 要求必须在历史冻结案例上回放）。当前实现停在 draft 并记
`no_iterable_agent`，是**正确行为**。要真闭环需给 morning 建回放适配器 + 标准答案（工作量约等于 A4，另开 spec）；
按 §1.2「不是全部功能都需要资深分析」，也可能不该进闭环。

### 7.6 仍未做
- 注入通道只接 review（唯一有静态方法路由且有回放入口的 agent）。
- `filter_applicable`（LLM 适用性过滤）未接：当前方法归属由静态路由确定，无需召回过滤；
  若将来一张卡覆盖多个 worker 再考虑。
