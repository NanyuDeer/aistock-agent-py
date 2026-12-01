# A4 方法学习闭环 · 上线 Runbook（S1→S5）

> 日期：2026-11-29
> 依据：`D:/aistock/docs/superpowers/specs/2026-11-28-a4-method-learning-loop-spec.md` §7.5.1
> 代码：`iterate/method_learning.py`、`iterate/method_learning_cli.py`、`research/methods/method_prompt.py`

每阶段都有独立的 kill switch（关 flag）；**绝不跳 S2**——否则「注入态下的 A/B」可能只是把一次退化
包装成一次晋级。所有命令都在 `aistock-agent-py/` 下执行，用项目 venv 的 python。

## S0 · 现状确认（什么都不开）

```bash
# 三个只读命令，确认基线状态（本机无数据时也会给出明确原因，不静默成功）
python -m aistock_agent.iterate.method_learning_cli pending
python -m aistock_agent.iterate.method_learning_cli list-ab-cases --agent review
```

预期：`pending` → 无待办；`list-ab-cases` → 有数据时打印名单，无数据时说明缺什么。

## S1 · 开闭环（注入仍关，线上零变化）

`.env`：

```
METHOD_LEARNING_ENABLED=true
METHOD_LEARNING_AB_CASE_IDS=<下一步挑出来的名单>
```

此时：周 job 注册（默认周日 18:00），只会产 draft 候选 + 证据，**不改线上任何输出**。

```bash
# 挑固定 A/B 名单（只读；按错误轴均衡取样，避免名单全是同一类错误）
python -m aistock_agent.iterate.method_learning_cli list-ab-cases \
    --agent review --per-group 2
# → 打印表格 + 一行可直接粘贴的 METHOD_LEARNING_AB_CASE_IDS=...
```

**验收**：`data/method_candidates/<candidate_id>/candidate.json` 出现，`status` 为 `draft` 或
`ab_passed`/`rejected`，`applied_to_production` 恒为 false。

## S2 · 注入自证（门禁，必须先过）

```bash
python -m aistock_agent.iterate.method_learning_cli selfcheck \
    --agent review --method market_trace
echo "exit=$?"   # 0 = 可开注入；1 = 不可开（含未跑成）
```

比的是「**不注入 vs 生产卡注入**」：注入让输出变差就不允许开——通道先过门，卡片再比。
证据落在 `data/method_candidates/_injection_selfcheck/<method>_<date>.json`。

**不通过怎么办**：看 `degraded_case_ids`，把方法卡小节里那段约束改到不伤输出（或调
`_MAX_SECTION_CHARS` / 渲染字段）后重跑；仍不通过就别开 S3，闭环停在「只产候选」。

## S3 · 开生产注入（kill switch：关 flag 即回滚）

```
METHOD_CARD_INJECTION_ENABLED=true
```

开启后 review 的研究阶段与汇总裁决 prompt 会追加方法卡小节（默认关闭时逐字节不变）。
回滚：改回 `false` 并重启进程即可（无需改代码）。

## S4 · 跑一轮闭环（或等周 job）

```bash
# 手动跑（窗口结束日可指定，便于回溯）
python -m aistock_agent.iterate.method_learning_cli run --today 2026-11-24
```

输出每个候选的 `status` / `change_summary` / A/B（`promote`、old/new 均值、退化案例）。
`change_summary` 里的 AI 诊断都带「（AI 猜测，待人工核实）」。

## S5 · 人工复核 → 发布（代码不写生产卡）

```bash
python -m aistock_agent.iterate.method_learning_cli pending
# → market_trace: 建议版本 2 → 人工确认后手改 prompts/methods/market_trace.yaml
```

人工动作（唯一允许改生产卡的地方）：

1. 读 `data/method_candidates/<id>/{candidate,ab_comparison,candidate_card}.json`；
2. 按北极星 §6.4 做结构化还原（适用边界 / 研究步骤 / 证据要求 / 反证条件 / 停止条件 / 失败案例）；
3. 改 `prompts/methods/<method>.yaml` 并把 `version` 提到建议值；
4. 重跑 `selfcheck` + `run` 确认没有退化。

## 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `list-ab-cases` 说"没有可用案例" | 案例缺标准答案或还没跑过基线轮 | 先让 iterate 每日任务跑过这些案例 |
| `selfcheck` 退出码 1 且 `skipped_reason=no_ab_cases` | 名单为空 | 先做 S1 的挑名单 |
| `run` 提示 flag=false | 未开 S1 | 开 `METHOD_LEARNING_ENABLED` |
| 候选停在 `draft` 且 `no_iterable_agent` | 该方法没有可回放 agent（如 macro_overview） | 刻意 fail-closed，别用代理指标替代 A/B |
| 想省 LLM 成本 | AI 诊断默认开 | `METHOD_LEARNING_DIAGNOSIS_ENABLED=false` |
