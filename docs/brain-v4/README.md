# brain-v4 文档目录状态说明

> 更新日期：2026-11-28（夜间，代码删除后）
> 决策来源：总纲 `docs/architecture/2026-11-28-research-kernel-architecture-design.md`
> 状态：**代码已删除，本目录仅存文档**。文档分两类：**仍有效的判据** 与 **历史存档**。

---

## 一句话结论

**`src/aistock_agent/brain_v4/` 与 `brain_v4_evals/` 已于 2026-11-28 整体删除**
（73 模块 / 16,754 行 + 评测框架）。原因：总纲决定**不重建 V4**。

被主代码实际依赖的最小集已**实体化**到六层（不再是"import 不复制"的桥接）：

| 原 brain_v4 | 现在的位置 | 层 |
|---|---|---|
| `contracts/`（V4Contract / judgment / evidence / research / deliberation / briefing / events） | `src/aistock_agent/research/contracts/` | 层2/4 |
| `controller/`（revision / impact / sufficiency / stop_policy） | `src/aistock_agent/research/controller/` | 层2 |
| `analysts/kernel.py`（通用分析师内核） | `src/aistock_agent/research/analyst_kernel.py` | 层2 |
| `graph/profiles.py`（RunProfile / get_profile） | `src/aistock_agent/research/profiles.py` | 层2 |
| `learning/candidates.py`（MethodCandidate 状态机） | `src/aistock_agent/iterate/candidates.py` | 层6 |
| `verification/`（error_tags / verifier） | `src/aistock_agent/verification/` | 层6 |

未实体化的部分（`runtime` / `features` / `deliberation` / `graph` 主体 / `tools` /
`events` / `renderers` / `testing`，约占 84%）是 V4 完整重建的产物，随目录一起删除。
需要时从 git 历史找回（删除提交：`refactor(brain-v4): 删除 brain_v4 与 brain_v4_evals`）。

---

## 文档清单（哪些还有效）

| 文件 | 状态 | 说明 |
|------|------|------|
| `north-star.md` | **仍有效（最高判据）** | 产品北极星。**只有 §1 的 `>` 引用块是用户原话**；§5.x 是讨论得出的方向记录，可随讨论调整。§3 工程判据、§4 AI 工作纪律继续生效。 |
| `archive/2026-11/brain-v4/smart-brain-v4-design.md` | 历史存档 | V4 完整设计（18 契约 + 11 阶段议事 + 4 协作模式）。**不再作为目标架构**——aistock 采用"研究内核 + 分档位协作 + 投影"，不搞 9 席位议会。需要设计灵感时可读。 |
| `archive/2026-11/brain-v4/smart-brain-v4-pilot.md` | 废弃 | V4 独立试点计划，已不执行。 |
| `archive/2026-11/brain-v4/team-integration-spec.md` | 历史存档 | 原基于"brain_v4 独立系统"的双仓协作规范。现状以 `docs/architecture/2026-11-30-team-integration-spec.md` 为准。 |
| `brain-v4-task-packet-template.md` | 仍可用（格式模板） | 受限执行包模板（Scope Lock / Contracts / 验证证据）。**格式仍有效**，只是路径要写实际位置。 |
| `archive/2026-11/brain-v4/evaluation-console-plan.md` / `-spec.md` | 历史存档 | V4 评测台方案。brain_v4_evals 已删；若将来重建评测体系可参考其指标设计。 |
| `archive/2026-11/brain-v4/packets/`（28 个） | 历史存档（经验参考） | V4 落地过程中的真实工程问题记录。**代码已删，勿按包内路径操作**。核心经验已提炼进总纲 §7.2。仍有参考价值的：P12（token 预算）/ P27（按需搜索）/ P28（研判叙事）。 |

---

## 给后续开发者的警告（取代旧版）

1. **不要在 `src/` 下重建 `brain_v4/`**——总纲已决定不重建；确需恢复请先改总纲并说明理由
2. **不要重新引入对 brain_v4 的依赖**——`tests/unit/test_architecture_layering.py` 有断言拦截（`test_frozen_brain_v4_only_reachable_from_scheduler`）
3. **旧文档里的"import 不复制"已作废**——那是 brain_v4 常驻时的策略；现在实现只在六层里，是唯一副本
4. **`north-star.md` 引用前先看有没有 `>` 引用块**——§1 才是用户原话，§5.x 是方向记录，两者判据强度不同
5. **本目录只读**——除 `north-star.md`（追加用户新原话）外，其余文档不再维护

---

## 相关文档

- **总纲（现行架构事实来源）**：`docs/architecture/2026-11-28-research-kernel-architecture-design.md`
- **现状代码分层地图**：`docs/architecture/2026-11-28-code-layering-inventory.md`
- **目录迁移方案**：`docs/architecture/2026-11-28-directory-migration-plan.md`
- **团队接入规范**：`docs/architecture/2026-11-30-team-integration-spec.md`
- **北极星（§1 用户原话）**：`docs/brain-v4/north-star.md`
