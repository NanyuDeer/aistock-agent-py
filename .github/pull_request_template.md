## 变更说明

<!-- 一句话说明这次改了什么、为什么改 -->

## 接入信息

- 归属 worker / profile：
- 负责人：
- 影响 profile：
- 当前 D 阶段：D1 / D2 / D3 / D4

## Manifest

- [ ] `src/aistock_agent/agents/workers/<name>.manifest.yaml` 已更新
- [ ] `owner / entry / status / triggers / contracts / flags` 完整
- [ ] `research_kernel` 已声明（`none | a2 | full`）

## Flag

- [ ] 新 flag 默认 `false`
- [ ] flag 依赖已写入 manifest
- [ ] 回滚方法明确（关闭哪个 flag）

## 契约与 provenance

- [ ] 输入快照 / 输出契约已说明
- [ ] 结论只引用本 run 账本内的 `evidence_id`
- [ ] `as_of / data_cutoff / snapshot_id` 已记录
- [ ] 契约变化有兼容策略

## 测试

- [ ] 正常路径
- [ ] partial
- [ ] insufficient
- [ ] timeout
- [ ] flag off 零回归
- [ ] 测试命令与输出：

## 影子与门禁（D2 及以上）

- [ ] RunArchive 路径：
- [ ] 双栏对比页：
- [ ] `flag_gate` exit 0 证据：
- [ ] 冻结案例数（≥3）：

## 旧链

- [ ] 旧链调用方已列出
- [ ] 旧链删除条件已写（D4）

## 范围自查

- [ ] 改动在绿区（worker / prompt / tests / manifest）
- [ ] 未越红区（`research/`、`graph/`）；如越区，已附平台 packet
- [ ] 黄区改动已联审
- [ ] token / 延迟变化已记录
- [ ] 未新增无消费者的 reducer / state 字段
