# 北极星缺口盘点与治理方案（2026-12-05）

> 状态：🚧 部分完成（R02/R18/R19 代码已修复待部署；G13 代码已实现待部署写库；12-07 生产验证待做）
> 范围：`aistock-agent-py`（重点 `review`）、`aistock-app-api` 出口、`aistock-app-frontend` 复盘页、生产只读观测
> 判据：`docs/brain-v4/north-star.md` §1 用户原话 + §3 工程判据
> 生产核实时间：2026-12-05 15:25 CST（17:10/18:00 补充 SSH 复核）
> 核实方式：生产公开只读接口 + 仓库代码 + 服务器 SSH 只读复核 + 冻结快照回放
> 限制：12-07 新快照是否出现 `phenomenon_rarity_as_of` 需下个交易日验证；本文未部署项均标「未部署」

---

## 0. 结论先行

1. **生产用户看到的仍是旧链**；新链只在 `review` / `morning` 的影子路径运行，影子不改变用户输出。
2. **review 自 12-02 起连续 3 个交易日输出「未检测到明确的市场主导现象」**：`attribution_status=not_applicable`、候选 0、来源 0、情景 0；12-04 是跌停 104 家、等权 -4.02% 的极端杀跌日，仍被判成「没现象」。
3. 这不是一个 bug，而是 **3 个叠加缺陷**：
   - 12-04 型：罕见度分位用了 T-2 数据，`broad_decline` 已经命中却被旧分位 0.2926 门控掉；
   - 12-03 型：指数微跌、个股强势（上涨 63%、涨停 91 家），现有规则一条都没命中；
   - 12-04 18:30 的 full review 未落库，最终只留下 15:30 quick 版本（待核实）。
4. **大盘预见 12-02~12-04 全部 skipped 是正确的门禁行为**，不是预见坏了；它被 review 的「无现象」饿死。修 review 后预见会自动恢复。
5. **离线自进化目前没有在线闭环**：每天真正自动跑的只有 prediction 到期验证（16:00）；`iterate` / 方法学习默认关，A/B 案例默认空，晋级只到草稿，生产方法卡必须人工改。
6. **评估口径（用户 2026-12-05 补充）**：新链更好不是「更难确认主因」，而是「更能确认主因 + 思考更深 + 原因更准」。如果新链只是更保守、把旧链本来能确认的主因丢了，算退化；此时优先把「修正：先证伪 → 局部回改 → 裁决」跑通，而不是把「不确定」当优点。

---

## 1. 生产核实记录

### 1.1 可达性

| 检查 | 结果 | 说明 |
|---|---|---|
| `ssh aistock@121.37.46.229`（22） | ❌ 超时 | 本机无法登录服务器，pm2 / env / 日志未实时复核 |
| `127.0.0.1:8899`（SSH 隧道） | ❌ 超时 | 评测台未实时复核 |
| `121.37.46.229:80/443` | ✅ 开放 | 服务器本身在线 |
| `https://gupiao-api.yaozhineng.com` | ✅ 可达 | 以下生产证据来自公开只读接口 |

### 1.2 review 近期生产输出（公开接口逐日拉取）

| 研判日 | 返回报告日 | 快照 | attribution_status | 候选数 | 来源数 | 摘要 |
|---|---|---|---|---|---|---|
| 12-01 | 12-01 | `trace-quick-20261201-...T130847Z` | `hypothesis` | 4（全 weak） | 0 | 今日概念板块集中异动且与大盘方向相反… |
| 12-02 | 12-02 | `trace-quick-20261202-...T073000Z`（15:30） | `not_applicable` | 0 | 0 | 行情完整，未发现显著市场现象 |
| 12-03 | 12-03 | `trace-20261203-...T103000Z`（18:30 full） | `not_applicable` | 0 | 0 | 行情完整，未发现显著市场现象 |
| 12-04 | 12-04 | `trace-quick-20261204-...T073000Z`（15:30） | `not_applicable` | 0 | 0 | 行情完整，未发现显著市场现象 |

12-04 的 `market_trace.trace.unresolved_questions = ["未检测到明确的市场主导现象"]`，`confidence=low`，`scenarios/observation_items` 均为空。

### 1.3 12-04 罕见度证据（生产快照）

```json
phenomenon_rarity = {
  "broad_rally": 0.7074,
  "broad_decline": 0.2926,
  "style_divergence": 0.6874,
  "sentiment_extreme": 0.7735
}
phenomenon_discovery = {
  "status": "no_phenomenon",
  "diagnostics": [
    {"rule": "broad_decline", "matched": true, "rarity": 0.2926, "gated_by_rarity": true}
  ]
}
```

即：**规则已经命中「普跌」，但被 T-2 的旧罕见度 0.2926 丢弃**。快照里没有 `phenomenon_rarity_as_of` / `phenomenon_rarity_skipped` 字段，说明 12-04 的快照是在修复 `8f7aa3bc`（只认同日分位）之前生成的。

### 1.4 12-03 规则未命中证据（生产快照）

- 广度：`advance_count=3534 / total=5576`，`advance_ratio=0.6338`
- 涨跌停：`up_count=91`、`down_count=15`、`broken_count=27`、`highest_board=6`
- 指数：上证 `-0.1018%`、沪深300 `-0.3965%`（未达到 ±0.8% 的普涨/普跌阈值）
- 规则诊断：`broad_rally`、`broad_decline`、`style_divergence`、`sector_concentration`、`sentiment_extreme` **全部 matched=false**
- `rarity={}`（未就绪，不启用罕见度闸门）

结论：这是一个「指数平、个股强」的结构性行情，现有规则没有覆盖；同时 `sentiment_extreme` 因 `broken=27 < 91×0.35≈32` 差一点未命中。

### 1.5 下游生产表现

| 项 | 生产结果 | 说明 |
|---|---|---|
| 大盘归因链 12-04 | `root.summary = "证据不足，未确认主因"`，3 个子板块 | 页面溯源主因空 |
| 板块洞见 12-04 | 12 个候选，抽样 `trace.summary` 为空 | 板块详情溯源空 |
| 晚报 `briefing/post/2026-12-04` | `display_report.summary = "行情完整，未发现显著市场现象"`，`judgment_ids=[]` | 晚报也空 |
| 晨报 12-04 | 摘要正常（半导体/AI 算力） | 相对正常 |
| 午报 12-04 | 摘要正常（高开低走、存储链兑现回落） | 相对正常 |
| 预测统计 | 总 1280，pending 373，verified 892，skipped 15，命中率 41.25% | 到期验证环在跑 |

说明：prediction 的 12-02~12-04 skipped 记录见 `docs/planning/2026-12-04-forecast-starved-diagnosis.md`。

### 1.6 2026-12-05 17:10 生产复核（SSH 恢复后）

| 项 | 结果 |
|---|---|
| 服务器 HEAD | `a1075fd6`（PR #247），`git merge-base --is-ancestor 8f7aa3bc HEAD` = yes，**罕见度修复已部署** |
| pm2 | `aistock-agent` online，restart 79 |
| 实际 settings | `review_on_demand_search=False`、`review_research_shadow=True`、`review_shadow_full_report=True`、`review_v4_enhancement=False`、`review_local_revision=False`、`review_collaboration_enabled=False`、`projection_layer_enabled=False`、`method_card_mode=off`、`method_card_drive_enabled=False`、`iterate_enabled=False`、`method_learning_enabled=False`、`prediction_foresight_enabled=False`、`review_token_budget=0`、`review_shadow_token_budget=0`、`research_kernel_mode=off`、`agent_overrides_json={}` |
| 12-04 18:30 full 失败 | `close-snapshot?date=2026-12-04` 18:30:10 请求失败；18:30:39 `run_review_snapshot_failed`：last-close 兜底数据日 2026-12-03 与请求日 2026-12-04 不一致，拒绝产片；最终只保留 15:30 quick |
| 12-04 下游 | `review_full_done` 仍发布，`snapshot_degraded_fallback reason=review_degraded`，晚报/广播使用降级快照 |
| 12-04 影子 | `docs/agent-outputs/runs/2026-12-04/review` 为 0 个文件；日志无 `review_research_shadow` / `review_shadow_tokens` |
| 12-03 影子 | 1 个归档：candidate 有 `evidence_ledger`（14 条）、88,368 shadow tokens；baseline=`hypothesis`，candidate=`confirmed`，`primary_cause_same=false` |
| 16:00 验证 | `scheduler_prediction_validate_done updated=17`；16:05 统计 n=547，hit_rate=38.57%（基线 20.48%） |
| 调度 job | 心跳 job 列表含 review_quick/review_full/prediction_validate 等，**不含 iterate / method_learning** |

关键代码路径：`run_review` 在 `phenomenon_discovery.status ∈ {no_phenomenon, insufficient_data}` 且无异动闸门时，直接构造空 trace 并跳过 LLM/研究/增强（`review.py:3286-3305`）。所以 12-04 不仅 review 空，影子研究也根本没跑。

### 1.7 2026-12-05 17:45 冻结快照重跑结果（含本地修复）

同一份 `-facts.json` 快照、当前代码 + 本地修复（R02/R18，未部署）、重算 discovery 后：

| 日期 | discovery 重算 | 旧链 | 新链（A2+充分性+增强） | 关键差异 |
|---|---|---|---|---|
| 12-02 | `no_phenomenon` → **`detected`（broad_rally）** | **`confirmed`**，4 候选，primary=`industry_technology_supply`，medium | `hypothesis`，4 候选，primary=null，low；3 次检索 / 5 条证据 / 3 次回改 | 旧链断言「DeepSeek 昇腾代码+光模块放量驱动国产算力」；新链说「普涨主因尚难确认，存量资金向小盘再配置+尾盘宽基 ETF 托底」 |
| 12-03 | `detected`（sector_concentration） | `hypothesis`，4 候选，primary=null，low | `hypothesis`，4 候选，primary=null，low；3 次检索 / 3 条证据 / 4 次回改 | 两者结论接近：存量资金从高位龙头向低位主题腾挪；新链不再被外围证据校验挡住 |
| 12-04 | `no_phenomenon` → `detected`（broad_decline） | `hypothesis`，4 候选，primary=null，medium | `hypothesis`，4 候选，primary=null，low；3 次检索 / 7 条证据 / 3 次回改 | 旧链更肯定（高位兑现+炸板踩踏）；新链更谨慎（高位拥挤踩踏+防御性调仓，非单一外部冲击） |

产物：
- `docs/agent-outputs/reruns/2026-12-05/<date>/`（baseline/candidate/compare）
- 统一评测台新增 3 张 rerun 卡片：
  - `review_2026-12-02_rerun-afdc55bb.json`
  - `review_2026-12-03_rerun-777dcfba.json`
  - `review_2026-12-04_rerun-a7dbf383.json`

**APP 可见性（2026-12-05，用户批准）**：临时覆盖已完成，随后按部署流程还原原 `review` 行，并写入独立 `review_rerun` 三份（12-02/03/04）。
- 原 review 行已从备份还原：`docs/agent-outputs/reruns/2026-12-05/backup_app_reports/review_<date>.json`
- `review_rerun` 已写入（app-api `GET /api/agent/review-rerun` 列表 + `/:date` 已验证）。
- 12-03 原行是真实 18:30 full（`not_applicable`，snapshot `trace-20261203-...T103000`），已还原。
- APP 前端 #175 不在服务器目录，需 H5/App 构建后新页面才可见；当前 APP 大盘溯源页显示的是还原后的原 review 行。

### 1.8 本地修复（未部署）

| 项 | 改动 | 验证 |
|---|---|---|
| R02 | `phenomenon_discovery.py` 增加「广度普涨」分支：`advance_ratio>=0.65` + `limit_up>=60` + `limit_down<=10` + 中位涨幅>0；config 新增三个阈值 | `test_phenomenon_discovery.py` 新增 2 例；目标测试 55 passed |
| R18 | `event_origin.py` 增加 `resolve_record_origin`；混合源（含 tavily/anysearch 短名）读时重算；补「市委/省委/省政府/国务院/常委会/产业创新/现代化产业体系」境内标记；`review._validate_origin_consumption` 改用重算 origin | `test_event_origin.py` / `test_review_origin_consumption.py` 新增 3 例；目标测试 55 passed |

代码在本地工作区，**未 commit / 未部署到生产**；服务器文件在重跑后已 `git checkout` 还原，生产进程未重启。

### 1.9 2026-12-05 19:20 post-#250 新链重跑（已部署代码）

`#250` 已实现「refutes/qualifies 分流 + 市场事实强制 qualifies + judgment_writer 现象/行情上下文」。用部署后的代码重跑新链（只跑 candidate，旧链沿用）：

| 日期 | post-#250 新链 | 盲评结论 | 判断 |
|---|---|---|---|
| 12-02 | **confirmed**，primary=`industry_technology_supply`，medium；摘要自述「仅解释结构性超额、广度覆盖有限」 | 不足以确认单一主因 | **过度确认**：摘要已承认广度覆盖有限，却仍 confirmed |
| 12-03 | hypothesis，primary=null，medium；摘要「存量资金高低切换主导结构分化，但单一流动性解释不足以完全覆盖」 | 存量资金高低切换可确认（72/100） | **确认不足**：机制正确但没确认 |
| 12-04 | **confirmed**，primary=`global_risk_liquidity`，medium；debate 指出多重因素/时序错位 | 不足以确认单一主因（内部约 7 成、外部约 3 成） | **过度确认**：外部风险只解释约 3 成，却 confirmed |

执行证据：三天的 debate → revision → collaboration → writer 都跑了；12-04 collaboration 升到 tier=2；revision 全部 `severity=qualifies`，没有 `refutes`。

**结论**：修正段「先证伪 → 局部回改 → 裁决」**已经实现并跑通**，但**校准不达标**：
- 12-02/12-04 该 hypothesis 却 confirmed（过度确认）；
- 12-03 该 confirmed 却 hypothesis（确认不足）。
- `#250` 解决了 07-16 的「限定性反证误降级」，但把「保留主因」放得过宽；judgment_writer 的「确认主因必须解释现象本身」还只是 prompt 规则，没有确定性 guard。

下一步不是再调 prompt，而是给 judgment_writer 加确定性闸门：
- 现象为 broad_rally/broad_decline 时，候选若只解释结构性超额/单一外部因子，不能 confirmed；
- broad_decline 且 debate/revision 显示多驱动（内部+外部），不能单类 confirmed；
- sector_concentration 且机制/证据充分时，允许 confirmed（12-03 型）。

**12-04 重跑稳定性（2026-12-05 19:47）**：同一 post-#250 代码、同一冻结快照再跑一次，结果从 `confirmed(global_risk_liquidity)` 变为 `hypothesis(primary=null/low)`，摘要「普跌广度远超单一产业主题可解释范围…」。
两次差异来自 revision 的 severity 判定：v2 全部 `qualifies` → 保留主因 → confirmed；v3 `global_risk_liquidity` 被判 `refutes` → 降级 → hypothesis。说明修正段的 severity 分类仍受 LLM 输出波动影响，需要确定性 guard 和稳定性验收，不能只看单次结果。
- 最新 12-04 归档：`docs/agent-outputs/runs/2026-12-04/review/review_2026-12-04_rerun-post250.json`
- 评测台已刷新（19:48），最新 candidate 摘要「普跌广度远超…」可见
- `review_rerun` 已更新为 v3 hypothesis
- 评测台已补齐 12-02/03 的 post250 归档；三份最新 candidate 摘要分别为：
  12-02「国产算力与AI应用产业链共振…广度覆盖有限」、12-03「存量资金高低切换…」、
  12-04「普跌广度远超单一产业主题…」
- `GET /api/agent/review-rerun` 当前状态：12-02 baseline/candidate 均 confirmed；
  12-03 均 hypothesis；12-04 均 hypothesis

### 1.9 2026-12-05 18:00 人工盲评与「回改过度降级」修复（本地，未部署）

**盲评方法**：用两个独立子代理（无本会话上下文、只读冻结证据包、不给系统结论）分别做
开放式归因与特定主张评估；证据包只含日期、行情、新闻/证据。

| 日期 | 盲评结论 | 旧链 | 新链（修复前） |
|---|---|---|---|
| 12-02 | 不足以确认单一主因；产业催化只能解释最强结构线，无法解释 67% 广度；更可能是政策/流动性+存量再配置 | confirmed（industry_technology_supply）——**主因不成立** | hypothesis——**合理** |
| 12-03 | 存量资金高低切换可确认为主因（置信 72/100） | hypothesis | hypothesis（摘要正确但未确认） |
| 12-04 | 不足以确认单一主因；内部踩踏≈7、外部冲击≈3 | hypothesis | hypothesis——**合理** |

**冻结案例对照**（同一案例、同一冻结快照，只切换开关）：

| 案例 | 基线（增强全关） | 新链修复前 | 新链修复后 |
|---|---|---|---|
| 07-16 | **confirmed，隔夜美股存储链暴跌传导**（与 GT drivers 一致） | hypothesis，正确主因被降级 | **confirmed，主因恢复 + 限定性说明** |
| 12-02 | confirmed（industry_technology_supply，盲评判不成立） | hypothesis | **hypothesis（未误确认）** |
| 12-03 | hypothesis | hypothesis | hypothesis（摘要指向正确机制；未强行确认） |
| 12-04 | hypothesis | hypothesis | hypothesis |
| 08-07 | hypothesis | hypothesis | hypothesis |

**根因**：`local_revision.apply_local_revision` 把候选的任意 `counter_evidence_ids`
一律当成「推翻性矛盾」，`_apply_decision` 无条件 `status=weak`、清空
`primary_chain_id`、翻 `hypothesis`。07-16 的「纳指/道指收高」、12-03 的
「国证2000」都只是市场事实（现象本身/观测结果），却把正确主因降级；回改抢在
单写者 `judgment_writer` 之前写判断字段，违反单写者约束。

**修复（代码已落地，未部署）**：
1. `local_revision` 增加 `severity` 分流：`refutes` 才降级；`qualifies` 只改陈述与
   置信度、保留 `supported` 与 `primary`。
2. **纯市场事实反证强制 qualifies**（不调 LLM）：市场事实不能单独推翻因果解释。
3. 限定性反证不重写链节点（避免「主因保留但链已改口」的新不自洽），并落
   `severity` 留痕。
4. `judgment_writer` 输入补现象 + 关键行情（指数/广度/涨跌停/成交额/板块），
   并增加「确认主因必须解释现象本身」「指数分化时单一产业主题不足以解释广度」
   两条裁决规则。
5. 单测：`test_review_local_revision.py` 新增 4 例（qualifies 保留主因、无据陈述
   兜底、旧格式默认 refutes、市场事实不能推翻）；`test_review_judgment_writer.py`
   新增 1 例（裁决上下文含现象/行情）。

**验收证据**：目标测试 136 passed；ruff 全过；`check_docs.py` 通过；07-16 本地
回放确认恢复；12-02/03/04/08-07 未误确认。

**未完成**：12-03 的「可确认存量腾挪」仍未 confirmed（新链与旧链都保守），属于
合成阶段的保守措辞，不是本次回改回归；需在 3 案例 GT 门控下校准，禁止单案例调参。


---

## 2. Review 专项缺口（重点）

> 状态口径：✅ 已落地且有生产/代码证据；🚧 部分；❌ 未落地；⚠️ 未核实

| ID | 大白话问题 | 证据 | 影响 | 解决动作 | 验收 |
|---|---|---|---|---|---|
| R01 | 大跌日被判成「今天没现象」 | 12-04 快照 `broad_decline matched=true, gated_by_rarity=true`；旧分位 0.2926；生产 `not_applicable`。服务器 HEAD `a1075fd6` 已含修复 `8f7aa3bc`（`fix_deployed=yes`） | 溯源空、预见 skipped、页面空 | 已部署；用 12-02/03/04 冻结快照回放验证；12-07（周一）起看新快照是否出现 `rarity_as_of` | 有现象日不再误判；平静日允许 `not_applicable` 但 diagnostics 可解释；12-07/08/09 三个交易日验证 |
| R02 | 强势普涨日也判成「没现象」 | 12-02：上涨 67%、涨停 85，但指数未达 +0.8%；`sentiment_extreme` 炸板 29 < 85×0.35≈29.75 → 重跑仍 `no_phenomenon`。12-03 quick 能靠 sector_concentration 命中，但 full 仍会漏 | 结构性行情整段丢失 | ✅ 本地已修：`phenomenon_discovery.py` 新增「广度普涨」分支（advance>=0.65 + 涨停>=60 + 跌停<=10 + 中位涨幅>0），config 加三个阈值；未部署 | 12-02 冻结快照已从 no_phenomenon 变 detected(broad_rally)；目标测试 55 passed |
| R03 | 18:30 full review 没稳定落库 | 12-04 日志：18:30:10 `close-snapshot?date=2026-12-04` 请求失败；18:30:39 `run_review_snapshot_failed`「last-close 兜底数据日 2026-12-03 与请求日期 2026-12-04 不一致」；最终只留 15:30 quick。12-01/12-02 也是 quick | 关键日反而用 quick；晚报使用 degraded 快照 | close-snapshot 重试/等待（18:30→18:45→19:00）；失败时显式标记 full 缺失，不让晚报把 quick 当权威；`review_full_done` 事件带 status；19:00 无 full 告警 | 连续 5 个交易日 19:00 前有 full；失败有告警且不进入「正常」分支 |
| R04 | A2 研究与充分性门默认关，且「无现象」直接跳过 | `review_on_demand_search=False`、`review_sufficiency_gate_enabled=False`；`review.py:1042-1053` 对 `not_applicable` 直接 skip | 研究循环/补证/账本无法验证 | 先修 R01/R02；再开 A2 影子；再开 sufficiency 门做定向补证 | 影子归档出现 `SEARCH_*` 与 gap 轮次；用户输出零变化 |
| R05 | 影子只跑研究循环，不跑反证/回改/协作/单写 | 生产影子 `review_research_shadow=true`；12-03 归档 candidate 只有 `evidence_ledger/markdown/trace`，无 revision/collaboration 字段；master/A1/P3 全关。注：`_EnhancementPlan` 已允许 A1/P3/C13 独立子 flag，但生产全 off | 北极星后半段没有真实运行证据 | 开 master + A1/P3/C13 的**影子**组合需要先补全链路影子（见 R17 与 Step 5）；否则会直接改用户输出 | candidate 归档里有 debate/revision/collaboration 计数；baseline 逐字节不变 |
| R06 | 用户可见输出仍是旧链，缺少「影子验收指标」 | 公开报告 `schema_version=2.0`，无 `evidence_ledger` / `SEARCH_*`；影子另存 RunArchive | 「实现了多少」无法用用户输出衡量，容易误判 | 在 8899 评测台固定展示 baseline vs candidate 的归因状态/主因/证据数/token/耗时/人工盲评 | 每份影子有统一指标卡 |
| R07 | 回改留痕写了但没人展示 | `revision_sink` 写入 artifact `local_revisions`（`review.py:3103/3154`），但页面/评测台无消费 | 无法回答「改了什么、为什么改」 | 把 `revision_events` 放进影子信封并在评测台双栏展示 | 影子卡片能看到修订前后与触发证据 |
| R08 | 方法卡的停止条件只记日志，不生效 | `_ReviewStopCheckStage` 调 `stop_check(...)` 但丢弃返回值（`review.py:1705-1714`） | 超预算/该停不停 | 要么真正阻断（结构化停止），要么明确降级为 advisory 并从「硬约束」里移除 | 触发 stop_conditions 时影子有结构化停止记录 |
| R09 | 协作收敛的 token 没记账 | `collaboration/executor.py` 的 `llm.ainvoke` 未带 `meter_kwargs()` | 北极星 §3.8「按阶段记账」不完整 | 补 `meter_kwargs()` 与 collaboration phase | `review_tokens` 出现 collaboration 阶段；unknown_calls 不增加 |
| R10 | 方法卡只有 2 张、静态路由 1 条、默认关 | `market_trace.yaml` / `general_verification.yaml`；selector 只有 `review → market_trace`；`method_card_drive_enabled=False` | 方法论系统未成形，仍只是 prompt | 扩到 3–5 张，每张带 `eval_cases`；扩静态路由；先影子 | 每张卡有适用边界/反证/停止/失败案例 + A/B |
| R11 | 溯源结论本身没有自动对答案 | `Verifier/verify_judgment` 全仓零生产调用；16:00 验证跳过 `source_type=judgment` | 归因对错只能靠人工/影子，不能统计 | 接 `verifier` 到 judgment，或明确「只验证派生 prediction」并写进规范 | judgment 有 `VerificationRecord`，或规范明确豁免 |
| R12 | 回改范围太窄 | 只处理有可追溯反证的 `supported/weak` 候选；单假设 ≤2、单 run ≤4 | insufficient/rejected 的错判永远改不回来 | 允许「新证据出现时」把 insufficient 候选纳入回改；预算可配 | 冻结案例里 insufficient 候选能被回改 |
| R13 | 证据账本只在 review 用，其他深度功能没复用 | event/prediction 有 ReAct 搜索但无 `EvidenceLedger`；morning T1 是轻量账本；FACT 读取默认关 | 其他功能不可回放、不可审计 | 抽通用 ledger adapter；event/prediction 先影子接入；FACT 上下文开关灰度 | event/prediction 归档有 evidence ids；`review_facts_context_enabled` 影子不回归 |
| R14 | 投影只有 long_form 和 card，notification 没生产调用 | card 已接 `review.py:2755-2761`；notification 零调用 | 「同一判断多形态」只完成两形态 | 要么接推送消费者，要么明确通知投影为 library-only，不再宣称三形态 | 有真实消费端，或文档改为两形态 |
| R15 | 统一 briefing 信封没透出 judgment 血缘 | 生产 `briefing/pre/2026-12-04` 的 `judgment_ids=[]`，但 morning 内容里有 `judgment_id=morning:2026-12-04` | UI 看不到父子关系，口径不一致 | 在 briefingEnvelope 里把底层 `judgment_id` 映射进 `judgment_ids`；补测试 | pre/post 的 `judgment_ids` 在底层存在时非空 |
| R16 | 预见 12-02~12-04 全 skipped | 生产 `prediction_records` skipped，`skip_reason=attribution_status=not_applicable` | 预见空转 | 随 R01/R02 修复自动恢复；加 2 日连续 skipped 告警 | 连续 3 个交易日不再 skipped |
| R17 | 平静日「无现象」直接短路，影子/全链根本不跑 | `run_review` 在 `no_phenomenon/insufficient_data` 且无异动闸门时直接构造空 trace（`review.py:3286-3305`）；12-04 因此 0 个 review 影子归档、无 `review_research_shadow` 日志 | 无法在平静日观察研究/增强行为；测试只能等自然现象日 | 加「强制研究/回放」测试模式（仅影子/冻结案例，不改用户输出）；自然日仍遵守无现象短路 | 12-04 冻结案例在测试模式下能跑完研究/增强并归档 |
| R18 | 12-03 新链被外围证据校验挡住 | 2026-12-05 重跑：candidate 在 synthesis 抛 `peripheral evidence EVENT_2026-12-03-44592636 cannot support domestic_macro_policy`，重试 2 次失败，消耗 213,080 tokens | 新链无法在 12-03 完成，无法与旧链对比 | ✅ 本地已修：`event_origin.resolve_record_origin` + 混合源读时重算 + 补地方党政/产业境内标记；`review._validate_origin_consumption` 改用重算 origin；未部署 | 12-03 新链重跑成功（hypothesis / 4 候选 / low）；目标测试 55 passed |
| R19 | 回改把「限定性反证」当「推翻」→ 丢掉正确主因 | 07-16 冻结案例：基线 confirmed（隔夜美股存储链暴跌，GT 一致）；新链修复前 hypothesis（正确主因被降级）。12-03 的「国证2000」市场事实也被当反证降级 | 新链越跑越保守，正确主因无法确认；回改抢写判断字段，违反单写者 | ✅ 本地已修：`local_revision` severity 分流（refutes 才降级，qualifies 保留主因）；纯市场事实反证强制 qualifies；`judgment_writer` 补现象/行情输入与现象覆盖度规则；未部署 | 07-16 恢复 confirmed；12-02/04、08-07 未误确认；目标测试 136 passed；ruff/check_docs 通过 |

### 2.1 Review 已确认修好的项（不要重复立项）

| 项 | 现状 | 证据 |
|---|---|---|
| 单写者只写叙事 | ✅ 已扩权为真正的裁决者：可裁决 `attribution_status / primary / alternative / confidence / 每个候选 status` | `research/judgment_writer.py:1-17,49-92` |
| 两个入口不一致 | ✅ `run` 与 `run_review` 现在都传 `extra_sources` / `revision_sink` | `review.py:3061-3067`、`3325-3331` |
| 充分性门零调用 | ✅ `_ReviewSufficiencyStage` 已接 `evaluate_review_sufficiency`，只是默认关、且对 `not_applicable` 跳过 | `review.py:1022-1105` |
| card 投影无调用 | ✅ review 已接 `get_projector("card")` | `review.py:2755-2761` |
| FACT 只写不读 | ✅ review/morning 有读取入口，但默认关 | `review.py:545,612`、`morning.py:683` |

---

## 3. 跨 worker / 平台缺口

| ID | 大白话问题 | 证据 | 影响 | 解决动作 | 验收 |
|---|---|---|---|---|---|
| G01 | 默认生产没有任何 worker 走完整新链 | `audit §4`：完整「研究→反证→回改→协作→单写→投影」只有 review，且需 master flag | 北极星行为只在影子/代码里 | 按 review → morning → event 顺序做灰度，不一次全开 | 每个 worker 有 D2 证据 + 灰度记录 |
| G02 | 16 个 worker 只有 2 个接研究内核 | 工作台 12-02：review 3 档、morning T1；其余旧链或自研 | 「共享内核」覆盖低 | 先 review 跑稳，再抽通用 runner 给 morning/event/prediction | 接入清单逐项打勾 |
| G03 | D2 门控证据不足 | review 只有 2 个案例（需 ≥3）；morning T1 影子 0 次；`flag_gate` 均 `no_cases` | 不能证明新链不退化 | 补冻结案例 + GT 签核；先跑 flag_gate 再开开关 | 每 worker 3 案例 + gate 通过 |
| G04 | 离线自进化默认全关 | `iterate_enabled=False`、`method_learning_enabled=False`；A/B 案例默认空 | 报告不会越写越好 | 先修 `iterate/adapters.py` 的 `services/` 死路径；iterate 影子产片；再开方法学习 | 有 experiments/case、A/B 报告、ab_passed |
| G05 | 方法学习晋级只到草稿 | `method_learning.py` 只落 `candidate.json / ab_comparison.json`，生产方法卡人工改 | 闭环最后一公里靠人 | 保持人工发布（北极星 §3.5），但把发布流程做成清单 + 版本记录 | 每次生产方法卡变更有版本与依据 |
| G06 | RAG 双路检索、六类记忆没消费者 | `research/verification/error_retrieval.py` / `memory_kinds.py` 仅测试 | 错误经验无法反哺 | 等错误轴样本 ≥3 后接入；先离线评测 | 错误检索有生产调用与命中日志 |
| G07 | 83 项「定义了但零调用」 | 工作台/架构清单 7 份层 JSON 合计 | 架构噪声，误判「已实现」 | 按清单逐项：接消费者或删除；每项留证据 | 清单归零或有明确保留理由 |
| G08 | 工作台状态与代码漂移 | 工作台 12-02 矩阵 5/16；12-02 后又合入 alert/stock/trend_score/hot_burst 等 D1/D2 | 读工作台会误判进度 | 由架构清单/接入状态生成矩阵，禁止手改；每次 D1/D2 同步 | 工作台与 `integration-status` 一致 |
| G09 | 生产观测入口不稳定 | 今日 SSH 22 / 8899 均超时 | 无法及时看日志/影子/门控 | 恢复安全组/VPN；加公网只读 health + 影子摘要页 | 每日可拉取 pm2/env/日志摘要 |
| G10 | PM2 环境变量会覆盖 `.env.production` | 既有教训：空值 env 优先级更高 | 开关状态与文件不一致 | 改 env 后必须 `pm2 restart <id> --update-env && pm2 save --force`；启动日志打印关键 flag | 启动日志与预期一致 |
| G11 | 只完成了「平台层 D1」，不等于研究内核 | 多数 worker 是 manifest/血缘/影子/回放，无 research 内核 | 容易把「已接新链」理解成「已像分析师」 | 工作台把「平台层」与「研究内核」分两列打勾 | 两列分开，禁止合并口径 |
| G12 | 晚报/晨报等出口仍可能引用空 review | 12-04 `briefing/post` 摘要为空；`judgment_ids` 为空 | 用户看到「没现象」 | 随 R01/R02 恢复；出口加「上游不可用」显式降级标记 | 上游空时出口显式标 `insufficient`，不伪装成正常 |
| G13 | APP 看不到 rerun 新旧对比 | APP 只读 `agent_analysis_reports` 的 `review` 行；rerun 只写 `docs/agent-outputs/runs` 与 8899 评测台 | 人工对比只能在 8899 看 | ✅ agent-py/app-api 已部署：`review_rerun` 写入 + `GET /api/agent/review-rerun` 列表/`:date` 已验证；⏳ APP 前端 #175 需 H5/App 构建（服务器无 app-frontend 目录） | API 可读 12-02/03/04 三份；APP 构建后新页面可见；历史 review 行零改动 |

---

## 4. 治理路线图（按依赖排序）

### 阶段 0：今天（12-05）

1. 本文档落位并登记文档地图。
2. 恢复 SSH 22 / 8899（安全组/VPN），拿到 pm2 env、ReviewFullConsumer 日志、`docs/agent-outputs/runs` 影子归档。
3. 用 12-02/03/04 冻结快照回放，确认 R01/R02 修复效果（不写生产历史）。

### 阶段 1：下个交易日之前（12-07 开盘前）

1. 服务器同步到包含 `8f7aa3bc` 的 main（#246/#247），`pm2 restart --update-env`。
2. 验证 12-07 15:30 快照出现 `phenomenon_rarity_as_of` / `phenomenon_rarity_skipped`。
3. 加每日监控（建议做成 job 或外部探针）：
   - review `attribution_status` 连续 2 日 `not_applicable` → 告警；
   - `prediction_records` 当日 `market_trace` skipped → 告警；
   - 19:00 前无 full review → 告警。
4. 修复 R03：查 18:30 full 未落库原因；补回退语义与告警。

### 阶段 2：12-07 ~ 12-11（review 规则与影子）

1. R02：新增「指数平/个股强」的广度-指数背离规则；复核 `sentiment_extreme` 阈值；诊断补 rule score；用历史标注案例回归。
2. 打开 A2 影子 + sufficiency 门影子；用 `flag_gate` 对比 off/on；确认用户输出逐字节不变。
3. 定义并上线影子验收指标（R06）。

### 阶段 3：12-15 ~ 12-19（增强段与可观测）

1. 打开 master + A1/P3/C13 影子组合，验证反证/回改/协作/单写。
2. R07：回改留痕进影子信封并在评测台展示。
3. R08/R09：stop_conditions 与 collaboration token 记账。
4. R11：judgment 验证门接入或明确豁免。

### 阶段 4：12-22 起（自进化与跨 worker）

1. 修 `iterate/adapters.py` 死路径，开 iterate 影子产片；积累 case/experiment。
2. 开 `method_learning` 周 job；补 3–5 张方法卡与 `eval_cases`；只到 `ab_passed`，人工发布。
3. event/prediction 复用账本与预算；投影通知消费者；83 项清理。
4. 按 `review → morning → event` 顺序做 D2 → 灰度 → D3/D4。

---

## 5. 验收命令与探针

### 5.1 生产只读探针（无需 SSH）

```powershell
# 最近 4 个交易日 review 归因状态
$dates = @('2026-12-01','2026-12-02','2026-12-03','2026-12-04')
foreach ($d in $dates) {
  $r = Invoke-RestMethod "https://gupiao-api.yaozhineng.com/api/agent/report/review/$d"
  $t = $r.data.content.market_trace.trace
  "{0} status={1} cand={2} unresolved={3}" -f $d, $t.attribution_status,
    ($t.candidates | Measure-Object).Count, ($t.unresolved_questions -join '|')
}
```

期望：修复后不再连续 `not_applicable`；12-04 型日子至少出现 `hypothesis`/`confirmed`。

```powershell
# 预测验证与 skipped
Invoke-RestMethod "https://gupiao-api.yaozhineng.com/api/predictions?status=all&page=1&pageSize=1" |
  Select-Object -ExpandProperty data | Select-Object -ExpandProperty stats
```

### 5.2 代码/离线验证

```bash
# 单测
uv run pytest tests/unit/test_phenomenon_rarity_gate.py -q
uv run pytest tests/unit/test_phenomenon_discovery.py -q   # 若存在
uv run pytest tests/unit/test_review_shadow.py -q
uv run pytest tests/unit/test_shadow_console.py -q

# flag 门控（人工步骤）
python -m aistock_agent.iterate.flag_gate gate --agent review --flag review_on_demand_search --case-ids <case1,case2,case3>
python -m aistock_agent.iterate.flag_gate gate --agent review --flag review_v4_enhancement --case-ids <...>

# 文档门禁
python scripts/check_docs.py
```

### 5.3 每日监控指标

| 指标 | 阈值 | 动作 |
|---|---|---|
| review `attribution_status=not_applicable` | 连续 2 个交易日 | 告警 + 拉快照 diagnostics |
| `phenomenon_rarity_as_of` 缺失 | 任意交易日 | 告警（说明修复未部署或回退） |
| 19:00 无 full review | 任意交易日 | 告警 + 查 ReviewFullConsumer |
| `prediction_records` skipped | 任意交易日 | 告警（附 skip_reason） |
| 影子归档数 | 0 新增 | 告警（影子链断） |
| `review_tokens.unknown_calls` | >0 | 查 usage 回调 |

---

## 6. 未核实事项

1. 12-03 各规则 score：现有 diagnostics 不输出分数，只能从快照数值推断；需补 score 后再复核。
2. 12-04 18:30 full 失败的上游原因：`close-snapshot` 当时返回了什么（超时/409/数据未就绪）还需 app-api 侧日志确认；agent-py 侧已确认 last-close 兜底 12-03 被拒。
3. `review_v4_enhancement` / `review_token_budget` 的实际 env 值已核实为 false/0；后续改动需重新读。
4. 12-07 新快照是否出现 `phenomenon_rarity_as_of` / `phenomenon_rarity_skipped`：需要下一个交易日验证。

---

## 7. 变更记录

- 2026-12-05：创建本文档；完成生产公开接口核实、review 12-01~12-04 输出对比、12-03/12-04 快照 diagnostics 分析；整理 R01–R16 / G01–G12 与四阶段治理路线。
