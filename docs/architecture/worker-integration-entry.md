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
3. `docs/architecture/integration-status.md` 中该 worker 对应行。
4. `src/aistock_agent/agents/workers/<name>.py`；如有 `manifest.yaml` 也读。

## 2. 先做 5 个决定

| 决定 | 看哪 |
|---|---|
| 档位（0 / 1 / 1B / 2 / 3 / 4） | §11.0 |
| 输出契约（`BriefingEnvelope` / `RankingArtifact` / `ScoreCard` / ...） | §5.6 |
| `judgment_id` / parent / relation | §5.7；父判断用 `research/lineage.py:resolve_persisted_parents`，relation 用 `research/relation_selector.py:select_relation`，不要自己拼/自己挑 |
| flag（用 capability 枚举，不新增 worker 布尔） | §6.3 |
| manifest（capabilities / rollout / triggers / contracts / status） | §7.2 |

## 3. Packet 必须包含

- `packet_id`、`objective`、`prerequisite_commit`
- `allowed_files`（精确路径）、`forbidden_paths`
- `contracts_consumed`、`contracts_produced`
- **一个先失败的测试**（文件 + 测试名 + 预期失败原因）
- 实现步骤、验证命令、完成证据格式
- D1–D4 对应证据（§9.1）
- 回滚方法、旧链调用方、删除条件

## 4. 硬规则

- **先 Packet 后 TDD**；没有 Packet 不写生产代码。
- 禁止修改 `research/`、`graph/`；红区改动必须另开平台 Packet。
- 禁止裸 `display_report` dict；1 档起必须选 §5.6 的契约。
- 禁止新增 worker 级布尔 flag；用 §6.3 的 capability 枚举或 `AGENT_OVERRIDES_JSON`。
- 禁止伪造 `parent_judgment_ids` / `market_trace_judgment_id`；缺失标 `parent_missing`。
- 影子归档必须用 `ShadowComparisonEnvelope` + `content_type`。
- 至少 3 个 D2 冻结案例；案例为空时 `flag_gate` fail-closed。
- 规范未定义处标 `UNSPECIFIED`，给最小补充建议；**不要猜**。
- 平台前置 Packet 未完成时（capability resolver / manifest loader / 契约 / D2 适配器），Worker Packet 标 `BLOCKED-ON-PLATFORM`，不要伪造 gate 证据。

## 5. 交付格式

1. Execution Packet（§14.5）。
2. 规范适用性报告：
   - 哪些条款直接可用；
   - 哪些地方 `UNSPECIFIED`；
   - 建议补充到规范的最小条目。
