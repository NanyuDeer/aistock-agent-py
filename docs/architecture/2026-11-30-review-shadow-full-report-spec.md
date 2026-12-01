# Review Shadow 完整新报告 + 双栏评测页（Spec）

> 日期：2026-11-30
> 状态：设计 spec，待确认后实现
> 范围：`aistock-agent-py`，不改 App / app-api
> 前置：P1-2 review D2（`REVIEW_RESEARCH_SHADOW=true`）已上线

## 1. 目标

让 review 在影子模式下不仅跑研究，还能用影子研究结果生成一份**完整的 candidate 报告**；baseline 用户报告保持不变；两者写入 RunArchive，并由独立静态 HTML 双栏页展示。

一句话：

```text
baseline：用户实际看到的 review 报告（旧链路）
candidate：用影子研究 memo + EvidenceLedger 生成的完整 MarketTraceResult
对比页：独立内部 HTML，不进 App
```

## 2. 非目标

- 不把 candidate 写入用户报告、DB、`review_done`、prediction、sector_trace。
- 不接 App 页面、不改 app-api 路由。
- 不在 candidate 上跑 debate/revision/collaboration；只做“研究 + 汇总裁决”。
- 不改变 baseline 的任何字节。
- 不强制 candidate 一定优于 baseline；页面只呈现差异，不做自动晋级。

## 3. 现状与缺口

当前 `REVIEW_RESEARCH_SHADOW=true` 的行为：

1. 影子研究跑 `_run_review_research`，产 `memo` + `EvidenceLedger`；
2. 合成阶段仍用 baseline `_generate(messages)`；
3. 只打日志 `review_research_shadow` / `review_shadow_tokens`；
4. 没有 candidate trace，也没有可看的完整新报告。

缺口：

- 需要一次**影子合成**：用 `memo + ledger.to_source_records()` 生成 candidate `MarketTraceResult`。
- 需要 candidate 校验与失败隔离。
- 需要 RunArchive 同时保存 baseline/candidate。
- 需要独立静态 HTML 双栏页。

## 4. 设计

### 4.1 新 flag

```python
# config.py
review_shadow_full_report: bool = False
```

规则：

- `review_shadow_full_report=true` 必须同时 `review_research_shadow=true`；
- 若只开 full、未开 research，启动/运行日志告警并跳过 candidate，不静默；
- 默认 `false`，对现有 D2 零影响；
- 不与 `review_v4_enhancement` 混用；candidate 不跑 debate/revision。

命名理由：`research_shadow` 只跑研究；`shadow_full_report` 明确“额外生成完整 candidate 报告”。

### 4.2 影子合成

位置：`agents/workers/review.py`，`_ReviewSynthesisStage` 之后新增一个 stage：

```text
_ReviewShadowCandidateStage
  name = "review_shadow_candidate"
  enabled = settings.review_shadow_full_report and settings.review_research_shadow
```

流程：

1. 读取 `_ReviewResearchState` 的 `memo`、`ledger`、`snapshot`、`messages`、`generate`。
2. 若 `memo` 为空或 `ledger` 为空：candidate 标记 `insufficient`，不调用 LLM，写 archive。
3. 构造 `search_sources = ledger.to_source_records()`。
4. 构造 synthesis messages：
   - 复用 `_build_synthesis_messages(...)`，与 baseline 同一套汇总裁决 prompt；
   - 不做一套新 prompt，避免“candidate 赢在 prompt 不同”。
5. 在**影子 TokenMeter** 下调用 `generate(synthesis_messages, extra_sources=search_sources)`：
   - baseline 合成仍走 parent meter；
   - candidate 合成走 `review_shadow` meter；
   - 记录 `review_shadow_full_report` 日志（tokens/searches/citable_sources）。
6. 校验 candidate：
   - `validate_trace_against_snapshot(candidate, snapshot, card=card)`；
   - 失败：candidate `status="invalid"` + `error_type`，baseline 不受影响；
   - 成功：candidate `status="valid"`。
7. **不写回** `state.trace`；candidate 只存 `state.shadow_trace`。
8. 不触发 `review_done`、不写 DB、不进入 prediction/sector_trace。

异常策略：

- candidate 合成/校验异常全部吞掉并记录，绝不阻断 baseline；
- baseline 已有异常语义保持不变。

### 4.3 RunArchive

复用 `common/run_archive.py`，新增 review 归档 helper：

```text
_archive_review_shadow(...)
```

路径：

```text
docs/agent-outputs/runs/<report_date>/review/<run_id>.json
```

`run_id`：

```text
review:{report_date}:{sha1(baseline_markdown + candidate_markdown)[:8]}
```

避免同日重跑覆盖；同内容去重。

payload：

```json
{
  "run_id": "review:2026-11-30:ab12cd34",
  "profile": "review",
  "report_date": "2026-11-30",
  "role": "shadow",
  "flags": {
    "review_research_shadow": true,
    "review_shadow_full_report": true,
    "review_on_demand_search": false,
    "review_v4_enhancement": false
  },
  "token": {
    "baseline": {"prompt": 0, "completion": 0, "total": 0},
    "shadow": {"prompt": 0, "completion": 0, "total": 0}
  },
  "timings": {"research_ms": 0, "baseline_synthesis_ms": 0, "candidate_synthesis_ms": 0},
  "baseline": {
    "variant": "legacy_review",
    "trace": {},
    "display_report": {},
    "markdown": "..."
  },
  "candidate": {
    "variant": "review_shadow_full",
    "status": "valid | invalid | insufficient",
    "error_type": null,
    "trace": {},
    "display_report": {},
    "markdown": "..."
  },
  "evidence_ledger": [
    {
      "source_id": "SEARCH_01_01",
      "title": "...",
      "url": "...",
      "captured_at": "...",
      "quality": "fresh | stale | None",
      "used_in": "candidate"
    }
  ],
  "comparison": {
    "primary_cause_same": true,
    "status_same": false,
    "confidence_delta": -0.1,
    "candidate_evidence_count": 3
  }
}
```

约束：

- `candidate.trace` 必须是完整 `MarketTraceResult`（含 candidates/chains/evidence ids/status/confidence）；
- `baseline` 与 `candidate` 都保存 markdown，页面可直接渲染；
- archive 只写本地 `docs/agent-outputs`，该目录已 gitignore；
- 不写 DB、不发事件。

### 4.4 静态双栏页

新增脚本：

```text
scripts/render_review_shadow.py
```

用法：

```bash
APP_ENV=production .venv/bin/python scripts/render_review_shadow.py --date 2026-11-30
```

输入：

- `docs/agent-outputs/runs/2026-11-30/review/*.json`

输出：

- `docs/agent-outputs/shadow/2026-11-30/review.html`

页面结构：

```text
┌──────────────────────────────────────────────────────────────┐
│ 2026-11-30 收盘溯源 · Shadow 对比                            │
│ flags / baseline tokens / shadow tokens / candidate status    │
├───────────────────────────┬──────────────────────────────────┤
│ Baseline（用户实际看到）   │ Candidate（影子研究完整报告）     │
│ markdown / display_report │ markdown / display_report        │
├───────────────────────────┴──────────────────────────────────┤
│ 差异：主因 / 归因状态 / 置信度 / 候选状态                      │
├──────────────────────────────────────────────────────────────┤
│ 证据账本：source_id / title / captured_at / quality / used_in │
└──────────────────────────────────────────────────────────────┘
```

实现约束：

- 单文件 HTML，内联 CSS，无外链；
- markdown 渲染优先用项目已有渲染器；没有则 `<pre>` 兜底；
- candidate invalid/insufficient 用显式红色/灰色 badge，不伪装成正常报告；
- 页面顶部固定提示：“内部评测页，不是用户报告”；
- 不包含任何 secret/token/API key；
- 不部署到 App；可 `scp` 下载或内网静态服务打开。

## 5. 接入点

### 5.1 review 代码

- `agents/workers/review.py`
  - 新增 `_ReviewShadowCandidateStage`；
  - `_generate_trace_entry_inner` 的 stage 列表追加该 stage（仅 shadow full 时启用）；
  - 新增 `_archive_review_shadow` 调用点：baseline markdown 渲染完成后；
  - 两处入口都要覆盖：`run`（quick/full）与 `run_review`。
- `config.py`
  - 新增 `review_shadow_full_report: bool = False`。
- `common/run_archive.py`
  - 复用，不新增存储后端。

### 5.2 静态页

- `scripts/render_review_shadow.py`
- 可选：`scripts/render_shadow_report.sh` 包装 cron，但不在本期自动跑；先手动生成。

## 6. 灰度与验证

### 6.1 阶段

| 阶段 | 配置 | 验证 |
|---|---|---|
| R1 baseline-only | `review_shadow_full_report=false` | baseline 字节不变；无 extra LLM |
| R2 candidate shadow | `review_research_shadow=true` + `review_shadow_full_report=true` | baseline 不变；candidate 归档；页面可看 |
| R3 人工对比 | 看 3–5 个交易日 | 主因/状态/证据差异是否合理 |
| R4 决策 | 不自动晋级 | 决定是否进入 S1（A2 正式开） |

### 6.2 验收

- flag off：无 candidate 合成、无 archive、baseline 逐字节一致。
- flag on：candidate 合成一次；baseline 不变；archive 写入；HTML 生成。
- candidate 校验失败：archive `status=invalid` + error，baseline 正常。
- candidate 不触发 `review_done` / DB / prediction / sector_trace。
- shadow token 单独计量，不污染 parent meter。
- 测试：
  - flag off 不调用 candidate stage；
  - shadow full 调用一次 candidate synthesis；
  - baseline 不变；
  - invalid candidate 被归档且不阻断；
  - archive payload 字段完整；
  - HTML 页面包含双栏与证据表。

## 7. 风险与取舍

| 风险 | 处理 |
|---|---|
| 多一次 LLM 调用，成本上升 | 仅 D2/R2 开；默认 false；token 单独记录 |
| candidate 校验失败 | 归档 invalid，不阻断 baseline |
| candidate 泄露到用户侧 | 只写 `state.shadow_trace`；不写 DB/事件/报告 |
| 页面误被当成正式报告 | 顶部固定“内部评测页”提示 |
| 旧 `services/` 生产定制干扰 | 本功能不依赖 `services/`；不恢复旧 import |

## 8. 待确认

1. candidate 合成复用 baseline 的 `_build_synthesis_messages`，不另写 prompt —— 是否认可？
2. flag 命名用 `review_shadow_full_report` —— 是否认可？
3. 静态页先手动生成，不自动 cron —— 是否认可？
4. archive 路径 `docs/agent-outputs/runs/<date>/review/` —— 是否认可？
