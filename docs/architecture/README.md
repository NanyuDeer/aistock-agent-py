# aistock 项目总纲（README）

> 更新日期：2026-12-10  
> 定位：项目级总纲 / 阅读入口，不是规范全文，也不是逐行代码审计。  
> 当前代码基线：`main @ 7ceed6dd`（2026-12-10）。

## 1. 一句话定位

aistock 是一个 AI 股票分析系统，目标不是“多写几份报告”，而是让系统像资深分析师一样：**先有证据，再形成判断，判断可追溯、可联动、可回放、可灰度上线**。

产品最高判据见 [`docs/brain-v4/north-star.md`](../brain-v4/north-star.md)。

## 2. 当前架构路线

**不重建 brain_v4 新架构。** 当前路线是「原代码升级版」：旧链保生产，新链按 worker 逐个接入，接稳一个开一个。

- `brain_v4/` 文档只作历史参考；新架构路线已放弃。
- 研究内核、契约、血缘、回放、`flag_gate` 是平台公共能力，worker 不自己另起一套。
- 分档接入：0 档只登记 manifest；1 档对齐平台层（契约/影子/血缘/回放/3 案例/开关）；2/3 档才接研究内核。

## 3. 六层结构

| 层 | 职责 | 当前重点 |
|---|---|---|
| L1 交互与运行时 | API、SSE、调度运行时、任务管理 | 入口稳定，影子不冒充生产 |
| L2 编排 | supervisor、worker、事件链、批处理 | 16 worker 的 D1/D2 接入 |
| L3 工具与集成 | 行情、新闻、搜索、数据客户端 | 工具权限与证据源 |
| L4 记忆与知识 | 状态、缓存、FACT、会话 | 长期记忆的读写闭环 |
| L5 模型 | LLM 客户端、token 计量 | Langfuse / 成本归因 |
| L6 离线调优 | iterate、回放、评测、方法学习 | 冻结案例、`flag_gate`、D2 验证 |
| app-api 跨仓 | Node/TS 接口与消费侧 | 只消费新链工件，不让影子进正式页面 |

可点击结构图：[`docs/智慧大脑-完整架构图.html`](../智慧大脑-完整架构图.html)。

## 4. 当前状态（2026-12-10）

| 项目 | 状态 |
|---|---|
| D1 接入 | **15/16 worker 完成**；`iterate` 为 0 档，只登记 manifest |
| 进入阶段 | **D2** |
| 生产影子 | `review`、`morning`（合同影子）有生产证据；其余多为 D1 本地影子，开关默认 off |
| D2 证据 | `rhythm_master` 案例/GT/门控最全，待生产影子满 3 日复核；其余仍缺 3 案例 + GT 签核 + `flag_gate` |
| 本地数据 | `data/cases` 目前只有 `review` 2 个案例、2 份 GT，且 GT 无签核字段；D2 不能据此宣称通过 |
| 未接线项 | 架构图 2026-12-10 已增量刷新（D1 新增 worker 文件与契约入库）；图内 `unwired` 合计 98 项；「未接线处理方案」去重口径为 83 项，两者不是同一统计 |

逐 worker 状态以 [`integration-status.md`](integration-status.md) 为准；工作台入口：[`docs/项目工作台.html`](../项目工作台.html)。

## 5. 权威文档顺序

1. 产品目标与 AI 纪律：[`north-star.md`](../brain-v4/north-star.md)
2. 现行规范：[`2026-11-30-team-integration-spec.md`](2026-11-30-team-integration-spec.md)
3. Worker 接入入口：[`worker-integration-entry.md`](worker-integration-entry.md)
4. 当前状态：[`integration-status.md`](integration-status.md)
5. 本 README（项目总纲）

历史审计、旧设计、已完成的执行包都不进这个顺序；历史材料在 `docs/archive/`，执行 spec/plan 在根目录 `docs/superpowers/`，不进仓库。

## 6. 维护规则

- 改契约、接线、状态、flag 时，必须同步 `integration-status.md` 和工作台；不能以“用户没让我改文档”为由跳过。
- 改先读 MD 后运行：
  ```bash
  uv run --with markdown python scripts/render_docs.py
  python scripts/check_docs.py
  ```
- 改架构结构时只改 `docs/架构清单/L*.json` / `app-api.json`，再运行：
  ```bash
  python docs/架构清单/normalize.py
  python docs/架构清单/gen_html.py
  ```
- 组长专属文件（`AGENTS.md`、team spec、integration-status、工作台、架构清单、渲染脚本、`research/`、`graph/`）由平台统一改；worker 只改自己的绿区，共享文档在 PR 里写证据由平台合并。

## 7. 非目标（当前不做）

- 不重建 brain_v4 新架构，不为了“统一”让所有 worker 跑 full research kernel。
- 不用本地静态页冒充生产工作台；生产证据以服务器 8899 为准。
- 不把 D1 的“代码已接”写成 D2 的“生产跑通”；D2 必须有 3 个冻结案例、GT 签核、影子 ≥3 日、`flag_gate` exit 0。
