# 独立反证开发计划与平台 Execution Packet

> 状态：🚧 部分完成（2026-12-17，接入已实现，待平台联审及效果验收）

## 变更边界

首接 stock_trace，D1，提请 research 平台负责人审核。仅新增 research/refutation 包，修改配置与 StockTraceConsumer 成功 ACK 后的调用点。沿用现有消费者，不注册新 worker，不改 graph、共享内核或原归因结果。

其他 Agent 可适配 engine.review，提供中性 Question、带时间及来源的 Evidence、原文 Claim、主判断 ID 与推理函数。先用准入证据独立作答，再在比较阶段提供原文。对照冻结快照校验证据和原句，缺证时允许无法判断。stock_trace.py 负责领域映射、版本绑定与回写，projection.py 提供展示映射。同模型的两次推理仍可能共同误判。

## 运行边界与证据

- ✅ 2026-12-17，pytest 反证及 Stock Trace 回归 40 项通过。此前合成事件联调覆盖 Redis 消费、真实模型和 HTTP 写回，Pending 为 0。
- ✅ 2026-12-17，第一阶段复核完成。两份错误均未推翻，其中一次契约失败，三份有支持样本均无法判断，另两份不计分。缺第三份合格错误样本。评测入口为 scripts/evaluate_refutation.py。
- 待办：平台联审、后续效果复验、真机验收。未执行生产变更。

可选 STOCK_REFUTATION_MODEL 为空时沿用深度推理模型。每个进程最多并发 4 个任务，超限跳过，进程退出可能丢失任务。每次完整复核增加两阶段推理，推理与快照读取合计限时 90 秒，写回限时 15 秒。监控 refutation_capacity_skipped、refutation_failed 和 refutation_unsaved。原任务不等待反证，也不会因其失败重新消费。

## 联合部署与验证

本次交付默认关闭。效果评估未通过，暂缓优化。真机验收已延期。合并代码不会自动开启功能。

1. 在隔离环境确认 PostgreSQL 已初始化 stock_trace_results，先执行 API 仓库的 sql 文件
   `psql -v ON_ERROR_STOP=1 -f src/db/migrations/044_stock_trace_refutations.sql`，连接由环境提供。检查 `SELECT to_regclass('stock_trace_refutations');` 返回表名。
2. 两端先以 `STOCK_REFUTATION_ENABLED=false` 部署。确认 API 的 INTERNAL_API_TOKEN 与 Agent 内部请求令牌相符，禁止使用默认值。检查 Agent 的 Node 地址、Redis 消费组和模型配置。
3. 获准试运行后先在 API 设置 `STOCK_REFUTATION_ENABLED=true` 并重启，再在 Agent 设置同名变量为 true 并重启。API 同时开放内部写入及有权限的详情读取，已安装新客户端的用户可能看到结果。外部模型调用涉及证据传输和费用，先用合成事件验证。
4. 用新事件检查原归因成功、Redis 对应消息已 ACK、反证可按 result_id 查询。登录持有人重新打开详情检查原句、来源和历史，访客响应应省略 refutations。模型失败时原归因、推送和置信度应保持不变。App 可单独发版，旧服务不返回字段时隐藏面板。

## 回滚

先将 Agent 开关置 false，停止新任务，给在途任务预留最多 105 秒再重启。随后关闭 API 同名开关并重启，重新请求详情确认字段消失和原归因正常。若需紧急隐藏，先关 API，此时在途回写可能失败。保留表和历史。如需回退版本，按各服务上次稳定制品恢复，客户端可退至上版。
