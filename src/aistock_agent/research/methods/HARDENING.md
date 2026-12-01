# 方法卡硬化路径（验证 → 下沉 → 回滚）

> 日期：2026-11-29
> 依据：`docs/archive/2026-11/specs/2026-11-29-b6-s4-hardening-mechanism-spec.md`
> 前置：B6 阶段 1-3 已落地（结构化 schema / 确定性算子 / 三节点读卡驱动）

---

## 1. 定位：默认停在 Config 层

硬化光谱：**Prompt（软）→ Config（声明）→ Graph/Code（硬）**。

- 方法卡默认停在 Config 层：改 YAML 即迭代，不改代码、不重新部署。
- 只有「验证有效且极稳定」的纪律，才进一步下沉 Code。
- 自进化止于「改手册」；不上「自动生成图」（HyEvo 前沿，算子库仍要人写）。

两类迭代边界：

| 边界 | 动作 | 是否需要改代码 |
|---|---|---|
| 参数级 | 改 YAML 的 `field` / `expect` / 勾选哪些 check | 否，自动生效 |
| 逻辑级 | 新增 check 类型（= 新增一种检查方式） | 是，必须注册到 `checks.py` |

## 2. 何时硬化（观察信号）

以下条件**同时满足**才考虑把某条声明下沉为代码默认规则：

1. 某 check 类型在 ≥2 张方法卡、连续 ≥8 周稳定使用，`field`/`expect` 基本不变；
2. 冻结案例回放中，「声明式检查」与「硬编码检查」逐例结论一致（无假阳/假阴）；
3. 该检查已成「无条件前置」——不依赖某张卡的实验性声明；
4. 下沉收益明确：更早失败 / 更省 token / 减少配置错误面。

**不要硬化**的情况：

- 仍在调整参数或适用边界的检查；
- 只有 1 张卡使用、且属于该卡特有方法的检查；
- 需要临场判断的纪律（按需搜索、局部回改的触发）——**永不框死**（north-star §1.2）。

## 3. 硬化四步

1. **观察**：记录 check 类型的使用卡片、最近变更日期、回放结果（人工整理，不自动扫描）。
2. **验证**：在冻结案例上回放，证明声明式检查与准备写死的硬编码规则结果一致；
   复用 iterate 的冻结案例与配对 A/B 门禁纪律。
3. **下沉**：把该检查写死为节点默认规则（例如 validate 的兜底规则）；
   **保留声明版本**（声明继续可覆盖、可审计）。
4. **回滚**：下沉改动单独 commit；硬编码出问题 → `git revert` 该 commit，回到声明驱动，
   不改方法卡内容。

## 4. 现阶段结论（2026-11-29，YAGNI）

- 第一批 4 个算子（`evidence_traceable` / `time_order` / `evidence_weight` /
  `evidence_sufficiency`）刚刚落地；
- 总开关 `method_card_drive_enabled` 默认 `false`，尚无生产使用数据，
  不具备「长期稳定」证据；
- 因此本阶段**只落本文档，不落工具**：
  - 不新增 `CheckDecl.hardened` 字段（没有下沉记录可标记）；
  - 不实现 `list_hardenable_checks()` 只读扫描（无历史使用数据，扫出来的只是
    「刚写的 4 个算子」，会给出误导性建议）。

**触发实现工具的条件**：任一 check 在 ≥2 张卡稳定使用 ≥8 周，且有冻结案例回放证明
一致性后，再同时补齐 `list_hardenable_checks()`（只提示、不自动下沉）与
`CheckDecl.hardened` 字段，并附带测试。

## 5. 禁止事项

- 不在线自动新增 check 类型（算子库必须人写）；
- 不自动下沉（硬化 = 人工判断 + 回放验证，对齐 A4 门禁纪律）；
- 不因硬化删除声明版本（回滚依赖它）；
- 不把临场决策（按需搜索 / 局部回改触发）下沉成写死规则。

## 6. 相关代码索引

| 层 | 文件 |
|---|---|
| 声明 schema | `src/aistock_agent/research/methods/card_schema.py` |
| 确定性算子库 | `src/aistock_agent/research/methods/checks.py` |
| 声明解释器 | `src/aistock_agent/research/methods/card_interpreter.py` |
| 停止条件节点 | `src/aistock_agent/research/stop_check.py` |
| 方法卡 | `src/aistock_agent/prompts/methods/*.yaml` |
| 方法卡渲染 / 注入 | `src/aistock_agent/research/methods/method_prompt.py` |
