# 团队 Worker 任务表（2026-12-02）

> **2026-12-10 更新**：D1 已完成 15/16（iterate 为 0 档，只登记 manifest），当前进入 D2。
> 本文 §1 是 12-02 的分工快照；当前状态以 `docs/architecture/integration-status.md` 和工作台为准。

> **先看这一段（30 秒）**
>
> 组长最近上了新架构，旧的没删，现在**新旧一起跑**：旧链保生产，新链按 worker 一个个接，接稳一个开一个。
>
> 大家做三件事：① 找到自己名下的 worker / 功能（§1、§2）；② 按统一作业包接新链，先 D1（manifest、契约、影子、回放三件套、测试、PR），再 D2（3 个案例 + GT 签核 + 影子 ≥3 日 + `flag_gate` 通过）；③ 别自己另起一套，研究内核、回放、`flag_gate` 用平台的，开工前按 §9 读 5 份文件。
>
> 新链比旧链强在：结论有证据、能追溯、能联动、能回放验证、能开关灰度（详见 §8）。
>
> 项目工作台是组长新加的，建议大家都打开看看：里面有开发者必读的 5 份文件、16 个 worker 的负责人 / 接入进度 / 服务器开关 / 缺口、评测台入口和页面导航，进度以它为准；评测台能看 review 等 worker 的新旧对比报告。看完顺便提 1 条建议（T21），尹辰汇总落地（T22）。
>
> 服务器资源统一走 SSH 隧道，一次全开（PowerShell）：
>
> ```powershell
> ssh -N -L 15432:127.0.0.1:5432 -L 16379:127.0.0.1:6379 `
>     -L 8899:127.0.0.1:8899 -L 3020:127.0.0.1:3020 `
>     aistock@121.37.46.229
> ```
>
> 开完打开 `http://127.0.0.1:8899/项目工作台.html`（评测台同端口），Langfuse 在 `http://127.0.0.1:3020`。本地端口撞了就把左边数字改掉（比如 8899→18899、3020→13020），右边不动。**不要本地另起端口冒充生产工作台**（详见 §10）。

## 1. 16 个 worker 归属与状态

> 本节只列 16 个 worker。**预见 forecast worker（原大盘预判，复用 `domain/prediction`）是独立 agent，不属于这 16 个**，见 §2 N01：负责人王昌泽，先重新设计并评审，评审通过后再接新链。

| ID | worker | 负责人 | 接入深度 | 当前状态 |
|---|---|---|---|---|
| W01 | `review` | 尹辰 | 3 档 | D1 完成；回放 ✅；D2 缺 1 个案例 + GT 签核 + `flag_gate` |
| W02 | `morning` | 尹辰 | 2 档 | D1 闭环（回放 ✅，PR #227 已合入 main）；D2 缺 3 案例 + GT + 生产影子 |
| W03 | `midday` | 尹辰 | 1 档-A | D1 闭环（回放 ✅，PR #227 已合入 main）；D2 缺 3 案例 + GT + 生产影子 |
| W04 | `broadcast` | 尹辰 | 1 档-A | D1 闭环（回放 ✅，PR #227 已合入 main）；D2 缺 3 案例 + GT + 生产影子 |
| W05 | `midday_broadcast` | 尹辰 | 1 档 | 未接 |
| W06 | `rhythm_master` | 王昌泽 | 1 档 | D1 完成（回放 ✅ #230 + position 评分器 12-03）；D2 缺 3 案例 + GT 签核 + 生产影子 |
| W07 | `event` | 徐思云 | 2 档候选 | 未接研究内核；`event_analyst` adapter/回放已接线；先出评估 |
| W08 | `alert` | 李俊良 | 1 档-B | 未接 |
| W09 | `hot_burst` | 吴涵晶 | 1 档 | 未接 |
| W10 | `sector` | 尹辰 | 1 档 | 未接 |
| W11 | `sector_trace` | 尹辰 | 1 档-B | adapter/回放 ✅；契约/影子未接 |
| W12 | `stock` | 高婧雯 | 1 档 | D1 完成（ReportArtifact + 影子 + 回放三件套 12-04，待 PR）；D2 阻塞在 `stock_snapshot` producer 批准 + 3 案例 + GT 签核 + 生产影子 |
| W13 | `stock_trace` | 李俊良 | 1 档-B | 未接 |
| W14 | `trend_score` | 林晓研 | 1 档 | 未接 |
| W15 | `wind_leader` | 尹辰 | 1 档-A | D1 完成；回放 ✅；D2 缺案例 + 生产影子 |
| W16 | `iterate` | 尹辰 | 0 档 | 只登记 manifest（按需） |

## 2. 非 16 worker 但同属链路的功能

| ID | 功能 | 实现位置 | 负责人 | 任务边界 |
|---|---|---|---|---|
| N01 | 预见 forecast worker（原大盘预判，复用 `domain/prediction`；**独立 agent，不占 16 worker 名单**） | `aistock-agent-py/src/aistock_agent/domain/prediction/*`；app-api `modules/prediction/*`；前端 `prediction-history.vue` / `prediction-detail.vue` | 王昌泽 | **先重新设计并评审**（定位/输入输出/工具/血缘），评审通过后再接新链；当前不接 D1；大盘链只读 review 溯源；板块级 `sector_prediction` 不在此次调整内 |
| N02 | 选股 Agent | 规划在 `aistock-app-api/src/core/routes/aiStockSelectionRouter.ts` + `modules/stock-selection/*`；前端 `AiPickContent.vue`；Base 状态为未开发 | 吴涵晶 | 不接 agent-py 新链；只做边界/消费，影子数据不进正式页面 |
| N03 | `insight_worker`（自选股洞察归因） | `consumers/insight_worker` | 李俊良 | fast lane 已有；deep lane 未接 |
| N04 | 事件抓取中台 | `domain/event/event_scraper` | 尹辰 | 已接；保持事件源稳定 |
| N05 | 晚报 brief / `evening_briefing` | `projection/briefing.py` + `agents/workers/evening_briefing.py` | 尹辰 | 1 档-A；D2 待影子/回放 |
| N06 | 即时通知、前端组件库、市场恐慌贪婪指数 | app-api / 前端 | 林晓研 | 消费侧接入；不占 16 worker 名单 |

## 3. D1 / D2 口径

| 代号 | 内容 |
|---|---|
| D1 | manifest + 契约/provenance + 单写者/capability（默认 off）+ 影子归档 + 回放三件套 + 测试 + PR |
| D2 | 3 个冻结案例 + GT 人工签核 + 影子 ≥3 日 + 双栏对比 + `flag_gate` exit 0 |
| 回放三件套 | `iterate/adapters.py` 条目 + `replay_runner._build_state` 分支 + `window_before` 切片字段 |
| 切片最小字段 | review：`market_snapshot` + `cls_telegraph` + `global_markets`；morning/midday/broadcast 的 adapter + 切片读取已由 PR #227 接好，剩余 producer 缺口：morning 的 `global_markets`、midday 的 `morning_report` / `intraday_sectors`、broadcast 的 `brief_evening`；其余按规范 §5.9.3 先提 `UNSPECIFIED` |

## 4. 本轮任务表

| 任务ID | 负责人 | 对象 | 本轮任务 | 完成标准 | 依赖 |
|---|---|---|---|---|---|
| T01 | 尹辰 | `review` | 明天先落地 D2 模板：补第 3 个案例、3 份 GT 签核、跑 `flag_gate` | `data/cases/review` ≥3；GT 带 `signoff`；`flag_gate --agent review` exit 0；产出其他 owner 可复制的字段说明 | 无 |
| T02 | 尹辰 | `morning` | 回放三件套已由 PR #227 补齐；本轮做 D2：3 个冻结案例 + GT 签核 + `flag_gate` | `data/cases/morning` ≥3；GT 带 `signoff`；`flag_gate --agent morning` exit 0（无案例时返回 `no_cases` 属 D1 正常） | T01 模板 |
| T03 | 尹辰 | `midday` | 回放三件套已由 PR #227 补齐；本轮做 D2：3 个冻结案例 + GT 签核 + `flag_gate` | `data/cases/midday` ≥3；GT 带 `signoff`；`flag_gate --agent midday` exit 0（无案例时返回 `no_cases` 属 D1 正常） | T01 模板 |
| T04 | 尹辰 | `broadcast` | 回放三件套已由 PR #227 补齐；本轮做 D2：3 个冻结案例 + GT 签核 + `flag_gate` | `data/cases/broadcast_evening` ≥3；GT 带 `signoff`；`flag_gate --agent broadcast_evening` exit 0（无案例时返回 `no_cases` 属 D1 正常） | T01 模板 |
| T05 | 尹辰 | `wind_leader` | D2：3 个案例 + GT 签核 + 生产影子 | `flag_gate --agent wind_leader` exit 0；影子 ≥3 日 | T01 模板 |
| T06 | 尹辰 | `midday_broadcast` | D1 标准包（新 adapter + 切片提案） | manifest/契约/影子/回放三件套/测试齐 | 无 |
| T07 | 尹辰 | `sector` | D1 标准包（新 adapter，可复用 `sector_close_snapshot`） | 同上 | 无 |
| T08 | 尹辰 | `sector_trace` | 补 D1 契约/provenance + 影子；D2 产片 | manifest/契约/影子齐；3 案例 + gate | T01 模板 |
| T09 | 尹辰 | `iterate` | 0 档只登记 manifest（如需） | manifest 在，不改研究内核 | 无 |
| T10 | 王昌泽 | 预见 forecast worker（独立 agent） | 阶段 0：重新设计并评审（定位、输入输出、工具、血缘）；评审通过前不接新链、不改生产 | 设计文档 + 评审通过；评审通过后再按 D1 接新链（单测 + 真实 run + 契约/回放） | 无 |
| T11 | 王昌泽 | `rhythm_master` | D1 标准包（前一日节奏卡 + 当日快照切片待定义） | 同上 | 无 |
| T12 | 吴涵晶 | `hot_burst` | D1 标准包（榜单条目 `items` + `as_of` 切片待定义） | 同上 | 无 |
| T13 | 吴涵晶 | 选股 Agent（app-api，当前未开发） | 确认边界与落位（app-api）；不接 agent-py；影子数据不进正式页面 | 边界说明 + 页面无影子数据 | 无 |
| T14 | 李俊良 | `alert` | D1 标准包 + 证据锚定/并行降级/硬截止 | 同上 | 无 |
| T15 | 李俊良 | `stock_trace` | D1 已完成，D2 本地门禁通过，待合并及生产复核 | [T15 验收记录](2026-12-05-stock-trace-t15-d1.md) | 无 |
| T16 | 李俊良 | `insight_worker` | deep lane 接线 | deep lane + 两阶段写 + parent/relation | 无 |
| T17 | 徐思云 | `event` | 先出评估报告；决定接则 D1 标准包 | 评估结论 +（如接）manifest/契约/影子/回放 | 无 |
| T18 | 高婧雯 | `stock` | D1 标准包 + `stock_snapshot` 切片产片源（D2 代码侧已接） | 同上；D2 剩余：服务器产 3 案例 + 人工 GT 签核 + shadow ≥3 日 + `flag_gate` | 无 |
| T19 | 林晓研 | `trend_score` | D1 标准包（榜单条目切片待定义） | manifest/契约/影子/回放三件套/测试齐 | 无 |
| T20 | 林晓研 | 即时通知/组件库/恐贪 | 消费侧接入，不占 worker 名额 | 影子数据不进正式页面 | 无 |
| T21 | 全员 | 项目工作台 | 每人至少 1 条建议（入口/信息架构/指标/数据准确性/移动端/加载速度） | 每人 1 条，写飞书任务或任务表 | 无 |
| T22 | 尹辰 | 项目工作台 | 汇总建议，筛可落地项并改工作台 | 至少 1 项落地，改完跑 `check_docs.py` | T21 |

### T21 工作台建议

**李俊良 · 按负责人查看任务**

建议在工作台首页增加负责人筛选。选择姓名后，在同一张列表中展示该成员负责的任务编号、功能名称、当前进度和下一步。列表覆盖 Worker 和其他功能，复用现有任务表与接入状态。

以李俊良为例，选中姓名后应能同时看到 T14 异动捕手、T15 个股异动溯源和 T16 自选股洞察，省去在 16 个 Worker 的接入矩阵和其他功能表之间来回查找的时间。

## 5. D2 案例与 GT 模板（尹辰明天落地）

| 项 | 内容 |
|---|---|
| 模板对象 | `review`（attribution 评分器） |
| 案例数量 | 3 个冻结案例；现有 2 个，补 1 个；建议覆盖涨/跌/震荡 |
| 产片命令 | `python scripts/build_iterate_cases.py --agent review --date YYYY-MM-DD --data-dir data`（服务器/沙盒） |
| 案例文件 | `data/cases/review/case_<YYYYMMDD>_review_<slug>.json` |
| GT 文件 | `data/ground_truths/gt_<case_id>.json`；含 `attribution{direction,drivers,affected_sectors,transmission_path,corpus}` + `signoff{reviewer,reviewed_at,decision}` |
| GT 硬规则 | 方向=快照指数推导；板块 ⊆ `top_gainers ∪ top_losers`；每个 driver 至少 2 字关键词在切片语料 |
| GT 校验 | `validate_gt_against_case` 返回 `PASS` |
| 门控命令 | `python -m aistock_agent.iterate.flag_gate gate --agent review --flag review_research_shadow --case-ids <id1>,<id2>,<id3> --data-dir data` → exit 0 |
| 交付物 | 3 个 case id + 3 个 gt id + `data/flag_gates/` 证据路径 + 字段说明 |
| 其他 owner 参照方式 | case 字段结构直接复制；GT 按自己评分器字段改写：briefing `headline/scenario_labels/invalidators`、ranking `items`、dual_layer `display_report/podcast_brief/keywords`、verification 用验证结果 |

## 6. 预见 forecast worker 落地清单（王昌泽）

| 项 | 要求 | 验收 |
|---|---|---|
| 0 · 重新设计（本轮先做） | 重新定义定位、输入输出、工具与血缘；评审通过前不接新链、不改生产 | 设计文档通过评审（评审记录可追溯） |
| 定位 | 从“影响持续性单次推演”改为“长远眼光分析” | 输出不再被固定字段框死 |
| 行为 | 多轮 ReAct，自由选工具，按需搜索历史/政策/产业数据 | 至少 1 个真实 run 有 >1 轮 + 搜索证据 |
| 输入 | 大盘链只读 `review` 溯源，不读 `sector_trace` | 父 `review:<date>`，`relation` 由 `select_relation` 推导 |
| 输出 | 趋势 vs 暂时 / 回归 / 观望；三情景；失效条件；可量化预期 | `PredictionResult` 契约 + 结构化字段 |
| 工程 | token 计量、硬上限、上下文压缩、超限结构化降级 | 单测覆盖超限/降级 |
| 血缘 | `prediction:<date>:market`，父 `review:<date>`；缺失标 `parent_missing` | 落库记录含 `judgment_id`/`artifact_id`/`parent_status` |
| 回归 | `prediction` 回放已接线；逻辑改动后跑既有回放/单测 | `flag_gate --agent prediction` 仍可用；相关测试绿 |
| 阶段 | 0 重设计 → 评审 → 接新链 D1 → D2 | 评审通过后才允许接新链；D1 测试绿；D2 3 案例 + gate |

## 7. 执行顺序

| 顺序 | 事项 | 依赖 |
|---|---|---|
| 1 | T01 `review` D2 模板 | 无 |
| 2 | T02-T05 已接新链的 D2/回放收尾 | T01 模板 |
| 3 | T10 预见 forecast worker 重新设计 + 评审（通过后再接新链） | 无（与 T01 并行） |
| 4 | T06-T09、T11-T19 D1 | 各 owner；共享 `iterate/` 文件串行合并 |
| 5 | 其余 D2 | 各自 D1 完成 + T01 模板 |
| 6 | T21 工作台建议收集 | 无（可与 D1/D2 并行） |
| 7 | T22 汇总并落地工作台改进 | T21 |

## 8. 为什么接新链（新旧链对比）

| 维度 | 旧链 | 新链 |
|---|---|---|
| 分析方式 | 每个 worker 自己一套 prompt/流程，深度靠单次生成 | 共享 `research/kernel`：预读→假设→按需搜索→反证→局部回改→单写者 |
| 证据 | 结论多为文本，证据散落 | 每条结论绑定 `evidence_id` + 冻结快照 + `as_of/data_cutoff/snapshot_id` |
| 功能联动 | 各功能独立，morning/review/prediction 各说各话 | judgment lineage：review→morning/prediction；review→sector_trace→板块 prediction |
| 结论一致性 | 多 writer 可能产出冲突结论 | 每个 profile 单写者；projection 只渲染、不新增结论 |
| 可验证性 | 改 prompt 只能看最终文本 | 冻结案例 + 回放 + 双栏 + `flag_gate` 量化退化 |
| 上线风险 | 直接改生产，回滚靠代码 | capability flag 默认 off + 影子 + 灰度 + 回滚 |
| 适用范围 | 所有功能同一套 | 分档：0 档只登记、1 档契约/投影、2–3 档研究内核，不是全部重写 |

| 结论 | 内容 |
|---|---|
| 一句话 | 旧链让功能能跑；新链让结论更深、可追溯、能联动、能验证、能安全上线。 |

## 9. AI 必读（5 份先读，按顺序）

| 顺序 | 文件 | 读什么 |
|---|---|---|
| 1 | `docs/brain-v4/north-star.md` | 产品目标与 AI 纪律，最高判据；重点 §2、§3.7、§3.8 |
| 2 | `docs/architecture/2026-11-30-team-integration-spec.md` | 现行规范；重点 §3 红黄绿、§5 manifest/契约/血缘/回放、§6 flag、§9 D1–D4、§10 CI、§18 清单 |
| 3 | `docs/architecture/worker-integration-entry.md` | 最小接入路径、5 个决定、Packet 必填项 |
| 4 | `docs/architecture/integration-status.md` | 自己 worker 的档位、接线、缺什么 |
| 5 | `docs/architecture/audit/2026-11-30-architecture-audit.md` | 项目总纲 / 架构现状审计，先看全局再看自己模块 |

## 10. 项目工作台（启动与建议）

> 工作台是组长新加的，成员先打开看一遍：能看开发者必读、16 worker 接入进度、负责人、开关和缺口，也能进评测台看对比报告。

| 场景 | 命令 / 地址 | 说明 |
|---|---|---|
| 生产真源（推荐） | 服务器 `cd /home/aistock/aistock-agent-py/docs && python3 -m http.server 8899 --bind 127.0.0.1` | 已运行则跳过；用 `ss -ltnp` 确认 8899 端口 |
| 一次性隧道（推荐） | `ssh -N -L 15432:127.0.0.1:5432 -L 16379:127.0.0.1:6379 -L 8899:127.0.0.1:8899 -L 3020:127.0.0.1:3020 aistock@121.37.46.229` | 数据库(15432) / Redis(16379) / 工作台+评测台(8899) / Langfuse(3020) 一次转发；PowerShell 可把 `-L` 分段换行 |
| 成员统一入口 | `http://127.0.0.1:8899/项目工作台.html` | 所有成员统一用这条；读服务器 `docs/`，评测台永远是服务器最新生成 |
| 评测台 | `http://127.0.0.1:8899/统一报告对比评测台.html` | 生产证据以 8899 页面或服务器归档为准 |
| Langfuse | `http://127.0.0.1:3020` | 只绑服务器内网；已含在一次性隧道里 |
| 本地端口冲突 | 把左边数字改掉（如 8899→18899、3020→13020），右边 `127.0.0.1:端口` 不变 | 改完访问对应的本地端口 |
| 停止 | `Ctrl+C` 或结束该 python 进程 | 服务器进程同理 |
| 建议任务 | T21 每人至少 1 条；T22 尹辰汇总并落地至少 1 项 | 建议写入口/信息架构/指标/数据准确性/移动端/加载速度 |

| 硬规则 | 内容 |
|---|---|
| 生产证据 | 工作台/评测台以 8899 服务器页面为准；不得用本地静态页面替代 |
| 生成物 | `统一报告对比评测台.html` 是 gitignore 生成物，不得用本地文件覆盖服务器生成物 |
| 8899 不通 | 先查服务器进程/端口，修复后继续用 8899；不要在本地另起端口冒充生产工作台 |
