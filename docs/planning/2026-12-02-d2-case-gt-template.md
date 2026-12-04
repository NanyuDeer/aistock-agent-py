# D2 冻结案例 / GT 模板（2026-12-02）

> 状态：🚧 进行中（代码侧模板与签核工具已落地；真实案例/GT/`flag_gate` 需在服务器执行，尚未跑）
>
> 适用：所有 1 档以上 worker owner。本文只给「案例 + GT + 签核 + 门控」的可复制字段与命令，
> 不改团队接入规范正文（规范见 `docs/architecture/2026-11-30-team-integration-spec.md` §9.1/§18.1）。

## 1. 最小交付物

每个 worker 的 D2 至少要有：

| 交付物 | 位置 | 硬要求 |
|---|---|---|
| 3 个冻结案例 | `data/cases/<agent>/case_*.json` | 只含 T 时刻及之前数据（`window_before`） |
| 3 份标准答案 | `data/ground_truths/gt_<case_id>.json` | 人工签核 `signoff.decision=approved`，且 `confidence != low` |
| 门控证据 | `data/flag_gates/<flag>_<timestamp>.json` | `flag_gate` exit 0；两臂不能同时 0 分 |

> `data/` 是 gitignore 目录，案例/GT/门控证据只在服务器/沙盒留档，不进仓库。

## 2. 案例文件字段（`data/cases/<agent>/case_*.json`）

```json
{
  "case_id": "case_20261128_review_收盘归因",
  "agent_id": "review",
  "event_title": "A股收盘归因",
  "event_time": "2026-11-28T15:30:00+08:00",
  "window_before": {
    "cls_telegraph": [
      {"time": "2026-11-28T14:50:00+08:00", "title": "标题", "content": "正文", "url": "https://..."}
    ],
    "market_snapshot": { "trade_date": "2026-11-28" },
    "global_markets": [
      {"ticker": "^IXIC", "change_pct": 1.2, "asof": "2026-11-28T05:00:00+08:00"}
    ],
    "industry_graph": null
  },
  "ground_truth_ref": "gt_case_20261128_review_收盘归因",
  "meta": {"snapshot_kind": "full", "t_window": "close"}
}
```

| 字段 | 说明 |
|---|---|
| `case_id` | 全局唯一；`ground_truth_ref` 默认 `gt_<case_id>` |
| `event_time` | T 时刻；`window_before` 内不得出现晚于它的数据 |
| `window_before` | 回放唯一输入；缺字段时 owner 在 Packet 写 `slice_field: UNSPECIFIED`，不得用实时数据补齐 |
| `meta` | 产片来源/评分所需（如 `sector_row`、`trade_date`、`prediction`） |

按输出契约的切片字段（规范 §5.9.3）：

| agent | `window_before` 必需字段 |
|---|---|
| review | `market_snapshot`、`cls_telegraph`、`global_markets` |
| morning | `market_snapshot`、`cls_telegraph`、`global_markets` |
| midday | `market_snapshot`、`morning_report`、`intraday_sectors` |
| midday_broadcast | `market_snapshot`、`midday_report` |
| broadcast_evening | `market_snapshot`、`brief_evening` |
| wind_leader | `market_snapshot`、`wind_leaders` |
| sector / sector_trace | `market_snapshot`、（sector_trace 另需 `cls_telegraph`） |
| stock | `stock_snapshot`（`symbol`/`name`/`captured_at` + `quote`/`capital_flow`/`profit_forecast`/`performance_report`，`captured_at <= event_time`）；`cls_telegraph`（记录带 `symbol`） |

## 3. GT 字段（按评分器类型）

公共外层：

```json
{
  "gt_id": "gt_<case_id>",
  "case_id": "<case_id>",
  "gt_version": 2,
  "confidence": "high",
  "signoff": {
    "reviewer": "尹辰",
    "reviewed_at": "2026-12-02T18:00:00+08:00",
    "decision": "approved",
    "notes": "已核对快照与语料"
  }
}
```

按 `adapters.py` 的 `ground_truth_kind` 追加：

| 类型 | agent | 必填字段 |
|---|---|---|
| `attribution` | review、sector_trace | `attribution{direction, drivers, affected_sectors, transmission_path, corpus}` |
| `briefing` | morning、midday | `headline`、`scenario_labels[]`、`invalidators[]` |
| `ranking` | wind_leader | `items[{symbol/name, rank, ...}]` |
| `dual_layer` | broadcast_evening、midday_broadcast | `keywords[]` |
| `report` | sector、stock | `summary_keywords[]`、`section_keywords[]` |
| `verification` | prediction / sector_prediction / stock_prediction | 标准答案在 `case.meta`，不要求 GT 文件 |

GT 硬规则（review 归因型）：

1. `attribution.direction` 必须与 `market_snapshot` 指数推导一致（>0.5 bullish / <-0.5 bearish / 否则 neutral）；
2. `affected_sectors` ⊆ 快照 `top_gainers ∪ top_losers`；
3. 每个 `driver` 至少有 2 字关键词出现在切片语料（电报/来源/外盘）；
4. `python -c` 或产片流水线中的 `validate_gt_against_case` 返回 `PASS`。

## 4. 签核（人工）

签核只改 `signoff`，不改 attribution：

```bash
# 查看全部 GT 的签核状态与 D2 阻塞项
python scripts/sign_ground_truth.py --list --data-dir data

# 人工核对后签核（approved / rejected）
python scripts/sign_ground_truth.py --gt <gt_id> \
    --reviewer 尹辰 --decision approved --data-dir data --notes "已核对快照与语料"
```

门控硬门槛（`iterate/flag_gate.py`）：

- 无 `signoff` / `reviewed_at` 非法 / `decision != approved` → `ground_truth_invalid:<case>`，exit 2；
- `confidence == low` → 同样 fail-closed（机器猜的 GT 不能靠补签绕过）。

## 5. 产片命令

自动产片源（服务器/沙盒，依赖 Node 数据源 + LLM key）：

```bash
# review（补第 3 个案例：建议覆盖涨/跌/震荡）
python scripts/build_iterate_cases.py --agent review --date 2026-11-28 --data-dir data

# sector（板块分析，复用 sector_close_snapshot）
python scripts/build_iterate_cases.py --agent sector --date 2026-11-28 --data-dir data

# sector_trace（板块溯源，复用 sector_close_snapshot）
python scripts/build_iterate_cases.py --agent sector_trace --date 2026-11-28 --data-dir data

# stock（个股分析，观察池 3 只；Node 只有实时数据 → 只允许当日产片，勿传 --date）
python scripts/build_iterate_cases.py --agent stock --data-dir data
```

> stock 的 `stock_snapshot` 产片源 `captured_at = event_time = 采集时刻`，`--date` 传非当日会
> 直接抛错（拒绝用当日数据冒充历史快照）。report 型 GT（`summary_keywords` / `section_keywords`）
> 不自动生成，产片只落 case，GT 需人工按 §3 编写后走 §4 签核。

`case_sources=()` 的 agent（morning / midday / midday_broadcast / broadcast_evening / wind_leader）
用手工产片脚本把 `morning_report` / `intraday_sectors` / `midday_report` / `brief_evening` /
`wind_leaders` 放进 `window_before`（`window_extra`），再按 §3 写 GT 并签核：

```bash
# 输入 JSON 形状见脚本 docstring；ground_truth 可选，写入后仍需人工签核
python scripts/build_manual_case.py --agent midday --input /tmp/midday_case.json --data-dir data
```

> 切片 producer 现状：`global_markets`（morning）、`morning_report` / `intraday_sectors`（midday）、
> `brief_evening`（broadcast）、`midday_report`（midday_broadcast）、`wind_leaders`（wind_leader）
> 的**冻结字段 producer 仍未落地**；D2 前必须先补 producer，不得用实时数据兜底。

## 6. 门控命令（exit 0 才算 D2 通过）

> event 的 `ReportArtifact` 走归因评分：回放输出需在 `structured.report_text` 放完整报告正文；
> `flag_gate` 优先用它评分，缺失才回退 `final_response`（播报摘要）。否则驱动/方向维度天然
> 偏低，会把「口径不对」误判成「新链退化」。

```bash
# review
python -m aistock_agent.iterate.flag_gate gate --agent review \
  --flag review_research_shadow --case-ids <id1>,<id2>,<id3> --data-dir data

# morning（T1 影子）
python -m aistock_agent.iterate.flag_gate gate --agent morning \
  --flag morning_t1_shadow --case-ids <id1>,<id2>,<id3> --data-dir data

# midday / midday_broadcast / broadcast_evening（capability 枚举，两臂 off/shadow）
python -m aistock_agent.iterate.flag_gate gate --agent midday \
  --flag briefing_contract_mode --case-ids <id1>,<id2>,<id3> --data-dir data
python -m aistock_agent.iterate.flag_gate gate --agent midday_broadcast \
  --flag briefing_contract_mode --case-ids <id1>,<id2>,<id3> --data-dir data
python -m aistock_agent.iterate.flag_gate gate --agent broadcast_evening \
  --flag briefing_contract_mode --case-ids <id1>,<id2>,<id3> --data-dir data

# wind_leader / sector（interactive_analysis_mode off/shadow）
python -m aistock_agent.iterate.flag_gate gate --agent wind_leader \
  --flag interactive_analysis_mode --case-ids <id1>,<id2>,<id3> --data-dir data
python -m aistock_agent.iterate.flag_gate gate --agent sector \
  --flag interactive_analysis_mode --case-ids <id1>,<id2>,<id3> --data-dir data
python -m aistock_agent.iterate.flag_gate gate --agent stock \
  --flag interactive_analysis_mode --case-ids <id1>,<id2>,<id3> --data-dir data

# sector_trace（attribution_mode off/shadow）
python -m aistock_agent.iterate.flag_gate gate --agent sector_trace \
  --flag attribution_mode --case-ids <id1>,<id2>,<id3> --data-dir data
```

退出码：`0` 可开；`1` 有退化案例；`2` fail-closed（无案例 / 未签核 / 低置信 / 回放失败 / 退化证据）。
证据落 `data/flag_gates/<flag>_<timestamp>.json`。

## 7. 其他 owner 复制方式

1. 复制 §2 的 case 结构，只改 `agent_id`、切片字段和 `meta`；
2. 按 §3 选自己评分器的 GT 字段；
3. 用 §4 签核；
4. 用 §6 对应 agent 的命令跑门控；
5. 门控 exit 0 后，把 case id / gt id / 证据路径写进 PR 和 `integration-status.md`（自己那一行）。
