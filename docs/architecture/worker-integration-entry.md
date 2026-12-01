# Worker 接入新架构 · 开发入口

> 给开发 agent 的**最小阅读路径**。只读本文件 + 它指向的章节，不要读整个仓库。
> 目标：先产出 Execution Packet，经确认后再按 TDD 实现。

## 1. 必读（按顺序）

1. 本文件。
2. `docs/architecture/2026-11-30-team-integration-spec.md` 的以下章节：
   - §5.6 输出契约矩阵
   - §5.7 parent / judgment ID 方案
   - §6.3 Flag 收敛规则
   - §7.2 Worker Manifest 模板
   - §9.1 分档验收
   - §11.0 改造档位矩阵
   - §14.5 Execution Packet 模板
   - §18 通用接入模式 + 禁止事项 + 平台前置 Packet
   - **§5.8 Worker 血缘接入通用作业规范**（执行顺序 + 探查锚点 + DoD；先读它再拆 Packet）
   - **§5.8.1 接线状态快照**（确认目标 worker 当前是否已接线、生产 D2 是否已跑）
3. `docs/architecture/integration-status.md` 中该 worker 对应行。
4. `src/aistock_agent/agents/workers/<name>.py`；如有 `manifest.yaml` 也读。
5. 工作台/评测台启动：规范 §8.5；所有成员统一用服务器 8899 + SSH 隧道。

## 2. 先做 5 个决定

| 决定 | 看哪 |
|---|---|
| 档位（0 / 1 / 1B / 2 / 3 / 4） | §11.0 |
| 输出契约（`BriefingEnvelope` / `RankingArtifact` / `ScoreCard` / ...） | §5.6 |
| `judgment_id` / parent / relation | §5.7；父判断用 `research/lineage.py:resolve_persisted_parents`，relation 用 `research/relation_selector.py:select_relation`，不要自己拼/自己挑 |
| 改造步骤 / 测试 / 文档 | §5.8；先找全落库写者，再写副本 ID、接 resolver、补四类断言，最后同步状态表 |
| 回放就绪（D2 前置） | §5.9：adapter 条目 + `replay_runner._build_state` 分支 + `window_before` 切片字段，三件缺一不可 |
| flag（用 capability 枚举，不新增 worker 布尔） | §6.3 |
| manifest（capabilities / rollout / triggers / contracts / status） | §7.2 |

## 3. Packet 必须包含

- `packet_id`、`objective`、`prerequisite_commit`
- `allowed_files`（精确路径）、`forbidden_paths`
- `contracts_consumed`、`contracts_produced`
- **回放就绪**：agent_id、`_build_state` 分支形状、`window_before` 字段清单、`flag_gate --agent` 期望输出
- **一个先失败的测试**（文件 + 测试名 + 预期失败原因）
- 实现步骤、验证命令、完成证据格式
- D1–D4 对应证据（§9.1）
- 回滚方法、旧链调用方、删除条件

## 4. 硬规则

- **先 Packet 后 TDD**；没有 Packet 不写生产代码。
- **D1 必须含回放三件套**（§5.9）：没有回放，D2 永远 `replay_unsupported`。只加 `REPLAY_READY_AGENTS` 不加 `_build_state` 分支/切片读取，视为伪造 gate 证据。
- 回放切片缺字段时写 `slice_field: UNSPECIFIED` 并先提切片契约（字段名 + 来源 + 时间边界），**不得用实时数据/生产缓存兜底**。
- 回放隔离按规范 §5.9.8 清单逐项核对：真实读路径（含 `_get_dict/_request` 直连）、from-import 绑定名、缓存/归档写入、无网络 spy 断言；只加 adapter/分支不算完成。
- 禁止修改 `research/`、`graph/`；红区改动必须另开平台 Packet。
- 禁止裸 `display_report` dict；1 档起必须选 §5.6 的契约。
- 禁止新增 worker 级布尔 flag；用 §6.3 的 capability 枚举或 `AGENT_OVERRIDES_JSON`。
- 禁止伪造 `parent_judgment_ids` / `market_trace_judgment_id`；缺失标 `parent_missing`。
- **morning 的 prediction 父是必需项**：`review` + `prediction` 任一缺失/不可读 → `parent_missing`，不得省略（§5.7 规则 12）。
- 影子归档必须用 `ShadowComparisonEnvelope` + `content_type`。
- 至少 3 个 D2 冻结案例；案例为空时 `flag_gate` fail-closed。
- **评测台以服务器 8899 页面为准**：D2 评测看 8899（规范 §8.5），不要用本地静态页面替代。
- **禁止删除/弱化 PIT、`captured_at<=as_of`、血缘、退化保护断言**；测试失败先判定代码缺陷还是测试漂移。
- 规范未定义处标 `UNSPECIFIED`，给最小补充建议；**不要猜**。
- 平台前置 Packet 未完成时（capability resolver / manifest loader / 契约 / D2 适配器），Worker Packet 标 `BLOCKED-ON-PLATFORM`，不要伪造 gate 证据。
- **组长专属文件不得直接改**：`AGENTS.md`、`.trae/**`、`docs/00-文档地图.md`、team spec / integration-status / worker-entry / 架构审计 / 架构清单 / 工作台 / 渲染脚本 / `research/**`、`graph/**`；需要改时在 PR 里写清「改哪一行、证据是什么」，由平台合并。

## 5. 并行接入（必须）

多个 worker 会话同时开发时：

1. **不得在主工作区切分支**；每个会话用独立 worktree：
   ```bash
   cd d:\aistock\aistock-agent-py
   git fetch origin main
   git worktree add .worktrees/<worker> -b feat/<worker>-<task> origin/main
   cd .worktrees/<worker>
   ```
2. 只改 Packet 的 `allowed_files`；**共享文档**（`integration-status.md`、`00-文档地图.md`、`CHANGELOG.md`）由平台统一合并，worker 只改自己那一行。
3. 完成后 push 分支 + 开 PR；不要删除主工作区或别人的 worktree。

## 6. 交付格式

1. Execution Packet（§14.5）。
2. 规范适用性报告：
   - 哪些条款直接可用；
   - 哪些地方 `UNSPECIFIED`；
   - 建议补充到规范的最小条目。
