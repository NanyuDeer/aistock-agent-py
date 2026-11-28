# brain-v4 文件夹状态说明

> 更新日期：2026-11-28
> 决策来源：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md` 第 7 章
> 状态：**冻结**——不再在此文件夹内继续开发新功能，作为设计参考库保留

---

## 为什么冻结

brain_v4 已经 10,412 行代码，28 个执行包，真实 LLM 跑通。但 V4 越做越复杂的根因是：**它试图把所有 worker 的分析逻辑都重新实现一遍**（analysts/kernel.py 等），而不是复用现有 worker 几个月打磨的逻辑。

新方案改为：**在现有 worker 上加 feature flag 控制的增强层，import brain_v4 的设计资产（contracts/controller/deliberation/verification/tools），不复制不重写。**

详见总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`

---

## 文件状态清单

| 文件 | 状态 | 说明 |
|------|------|------|
| `north-star.md` | **保留（原始记录）** | 用户原话记录的产品北极星目标 + AI 工作纪律。目标已合并到总纲文档第 0 章，本文件保留作为原始证据。AI 工作纪律（第 4 节）仍然有效，所有会话都应遵守。 |
| `smart-brain-v4-design.md` | **保留（参考库）** | V4 完整设计（18 契约 + 11 阶段议事 + 4 协作模式 + 9 边界）。这是最终目标架构的完整定义，渐进路径向它靠拢。执行 P0-P3 时参考此文件的设计细节。 |
| `smart-brain-v4-pilot.md` | **废弃** | 两条业务链试点实施计划。新方案不再用"V4 独立试点"方式，改为在现有 worker 上 feature flag 增强。不再执行此计划。 |
| `team-integration-spec.md` | **需更新** | 团队接入与迁移规范（双仓职责/红黄绿规则）。原基于 brain_v4 独立系统，需更新为基于"现有 worker 增强"的协作规范。更新前以总纲文档第 7 章为准。 |
| `brain-v4-task-packet-template.md` | **继续使用（模板）** | 受限执行包模板。模板格式仍然有效，新架构的执行包（如 P0 spec）可参考此模板的 Scope Lock / Contracts / 验证格式。但路径从 brain_v4 改为现有 worker 目录。 |
| `evaluation-console-plan.md` | **保留（参考）** | 评测台计划。P2 阶段建评测体系时参考。 |
| `evaluation-console-spec.md` | **保留（参考）** | 评测台规格。P2 阶段建评测体系时参考。 |
| `packets/` | **保留（经验参考）** | 28 个执行包，记录 V4 落地过程中解决的真实工程问题。核心经验已提炼到总纲文档第 7.2 节，原始文件保留备查。重点参考：P12（token 预算）/ P27（按需搜索）/ P28（研判叙事）/ P7（solo analyst）。 |

---

## 代码目录状态

`src/aistock_agent/brain_v4/` 代码目录同样冻结：

| 目录 | 状态 | 后续去向 |
|------|------|---------|
| `contracts/` | ✅ 已迁移（P4） | `src/aistock_agent/research/contracts/`（import 不复制，含 judgment/evidence/research/deliberation 契约） |
| `controller/` | ✅ 已迁移（P4） | `src/aistock_agent/research/controller/`（import 不复制，含 revision/impact/sufficiency/stop_policy） |
| `verification/` | ✅ 已桥接（P2/P4） | `src/aistock_agent/research/verification/`（P2 错误标签 `classify_attribution_errors` + P4 到期验证 `verify_judgment`/`Verifier`） |
| `learning/`（MethodCandidate） | ✅ 已复用（P4） | `research/methods/evaluator.py` import `brain_v4/learning/candidates.py`，作为方法卡 A/B 晋级的状态机 |
| `deliberation/` | 冻结，可 import | 契约已随 contracts 桥接；议事模块待 P3 协作层按需 import |
| `tools/`（gap_search） | 冻结，可 import | 迁移到 `src/aistock_agent/tools/` |
| `analysts/kernel.py` | 冻结，可 import | 迁移到 `src/aistock_agent/research/analyst_kernel.py`（**复用**：通用分析师内核，协作层单个席位执行器，非 worker 重写） |
| `analysts/profiles.py` | 冻结，可 import | 复用为席位/工具映射 |
| `features/` | 冻结，参考 | profile 适配层参考，不直接迁移 |
| `graph/` / `runtime/` | 冻结，参考 | 拓扑设计参考，不直接迁移 |

**迁移原则**：import 不复制。P0-P4 各阶段按需 import 对应模块，不一次性全部迁移。

**P4 迁移进度（2026-11-28）**：
- ✅ `contracts/` → `research/contracts/`（judgment/evidence/research/deliberation 契约，import 桥接）
- ✅ `controller/` → `research/controller/`（revision/impact/sufficiency/stop_policy，import 桥接）
- ✅ `verification/` → `research/verification/`（P2 错误标签 + P4 到期验证 verify_judgment/Verifier）
- ✅ `learning/candidates.py`（MethodCandidate）→ `research/methods/evaluator.py` 复用，作为方法卡 A/B 晋级状态机（draft → replay_passed → ab_passed，永不写生产）
- ✅ 六类记忆：METHOD（方法卡）/ CASE（iterate 切片）已落地；FACT/CLAIM/JUDGMENT/GOV 渐进目标（见 `research/verification/memory_kinds.py`）

---

## 给后续开发者的警告

1. **不要在 brain_v4 文件夹里新增功能**——此文件夹已冻结
2. **不要复制 brain_v4 代码到其他地方**——用 import 引用
3. **不要修改 brain_v4 的现有代码**——如果需要改才能用，说明 P0 范围要调整，先讨论
4. **可以读 brain_v4 的代码和文档**——作为设计参考和经验参考
5. **新功能写在现有 worker 目录或新增的 `research/` 目录里**——不在 brain_v4 里写

---

## 相关文档

- **总纲**：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`
- **P0 执行 spec**：`docs/superpowers/specs/2026-11-28-p0-review-enhancement-spec.md`
- **方法论探索**：`docs/superpowers/specs/2026-11-28-expert-analysis-methodology-exploration.md`
- **V4 完整设计（参考）**：`docs/brain-v4/smart-brain-v4-design.md`
- **北极星目标（原始记录）**：`docs/brain-v4/north-star.md`
