# P4 执行 Spec：验证学习闭环（系统迭代 agent）

> 日期：2026-11-28
> 状态：已完成（2026-11-28 落地 + 测试通过；方法卡 A/B 回放接线留待下一轮增量）
> 总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`（第 7.14/7.9 节 P4）
> 前置：P2（iterate 接入错误标签）+ P3（协作层）

---

## 0. 关键背景（为什么大改）

探查代码发现：V4 设计文档 §10 有完整的"越用越聪明的闭环"（Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → 回放 A/B 晋级），这是**给整个系统做迭代的 agent 角色**。但现状是：

- `brain_v4/verification/`（error_tags + verifier）**只有契约 + 离线测试**，设计 gap 表明确"真实 run 到期自动生成 VerificationRecord 是 P2 待做"；
- 主代码库的 `iterate/` 是**prompt/workflow diff 优化器**（variant_engine 改 prompt 补丁→回放→评分），改的是 prompt 文件，**不是设计的"方法学习"**。

P4 的目标是把 iterate 从"prompt 优化器"升级为"方法学习闭环"，实现北极星"越用越聪明"（从真实错误中稳定进步）。

---

## 1. 目标

1. iterate 接入错误标签（P2 已做 direction/cause/overconfidence），让评分产出"错在哪类"
2. 方法卡成为 MethodCandidate，用回放 + A/B 决定方法晋级
3. 验证学习闭环：Judgment → 到期验证 → VerificationRecord → ErrorTags → MethodCandidate → A/B 晋级 → 发布 method_version
4. 六类记忆（FACT/CLAIM/JUDGMENT/CASE/METHOD/GOV）
5. brain_v4 剩余模块（contracts/controller/deliberation/verification）迁移收尾 + 归档

---

## 2. 现有代码（已探查）

- `iterate/`：成熟回放/评分基础设施（case_builder 冻结切片、replay_runner 回放、variant_engine 变体、evaluator 评分）
- `brain_v4/verification/error_tags.py`：`classify_error`（7 错误标签，纯函数）
- `brain_v4/verification/verifier.py`：`verify_judgment` → VerificationRecord（direction_match/cause_match/verdict/error_tags）
- `brain_v4/contracts/judgment.py`：V4Judgment（narrative/decision/status/confidence）
- 方法卡（P1 已建 5 张 YAML）+ method_selector（P1 已建）

---

## 3. 改动清单

### 改动 1：验证学习闭环骨架

新增 `research/verification/`，import brain_v4 的 error_tags/verifier（不复制），建立闭环契约：

```
Judgment（review 的 MarketTraceResult）
  → 到期验证（预判验证结果 hit/miss）
  → ErrorTags（classify_error：direction_wrong/cause_wrong/overconfidence/...）
  → 离线反思 → MethodCandidate（方法卡新版本）
  → 固定回放集 + 配对 A/B → 置信校准 → 发布 method_version
```

### 改动 2：方法卡成为 MethodCandidate

- 方法卡 YAML 加 `version` 字段（已有），作为 MethodCandidate 的版本
- method_selector 读 `method_version`，离线 A/B 达标后才晋级新版本
- 禁止线上自动改方法（V4 硬承诺 5）

### 改动 3：iterate 回放/评分复用

- iterate 的 `case_builder`（冻结切片）+ `replay_runner`（回放）+ `evaluator`（评分）复用为"方法 A/B 回放"基础设施
- 变体目标从"prompt 文件"扩展到"方法卡 YAML"（方法卡 A/B 时，变体改方法卡而非 prompt）

### 改动 4：六类记忆

建立记忆分层（V4 §10.1），P4 先落地 METHOD（方法卡，已建）和 CASE（iterate 切片，已有），其余（FACT/CLAIM/JUDGMENT/GOV）作为渐进目标。

### 改动 5：brain_v4 迁移收尾 + 归档

- contracts/controller/deliberation/verification 迁移到 research/（import 不复制）
- brain_v4 归档为"设计参考库"，README 更新迁移进度

---

## 4. 不动的部分

- P0-P3 已完成的 review/morning/event/iterate 改动
- brain_v4 源码（冻结，只 import）
- 生产 prompt/阈值（离线 A/B 后才改）

---

## 5. 验证方式

1. 错误标签：iterate 评分产出 direction_wrong/cause_wrong/overconfidence
2. 方法 A/B：同一冻结案例，新旧方法卡对比，新卡不劣于旧卡才晋级
3. 闭环：真实 run 到期 → VerificationRecord → ErrorTags 落账（不再只是离线测试）
4. 零回归：feature flag 关闭时旧链路不变

---

## 6. 文件清单

| 文件 | 改动类型 | 说明 |
|------|---------|------|
| `src/aistock_agent/research/verification/` | 新增（import） | error_tags + verifier |
| `src/aistock_agent/research/methods/evaluator.py` | 新增 | 方法卡评测 |
| `src/aistock_agent/iterate/evaluator.py` | 修改 | 接入 classify_error |
| `src/aistock_agent/research/methods/method_selector.py` | 修改 | 读 method_version + 晋级 |
| `src/aistock_agent/research/contracts/` | 新增（迁移） | contracts |
| `src/aistock_agent/research/controller/` | 新增（迁移） | controller |
| `aistock-agent-py/docs/brain-v4/README.md` | 修改 | 迁移进度 |
| 对应 tests | 新增 | 各改动单元测试 |

---

## 7. 风险与回滚

- 自动改方法风险 → 严格"离线 A/B 后才晋级"，线上只读
- 错误标签口径 → **已定案（2026-11-28）**：固定枚举升级为「方向轴 + 自由诊断 + RAG 双路检索」，见总纲 §7.15.1；固定标签（direction/cause/overconfidence）保留兼容
- 验证能力归属 → **已定案（2026-11-28）**：门（结果验证）/ 审查者（过程验证）分离，`evaluate_verification` 剥离到 `research/verification/verification_score.py`，见总纲 §7.15.2
- 回滚：feature flag 关掉即回旧链路；方法版本可回退
