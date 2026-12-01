# B5 flag 灰度 · 执行 Runbook（批 1-5 + 离线线）

> 日期：2026-11-29
> 依据：`D:/aistock/docs/superpowers/specs/2026-11-29-b5-flag-gradual-rollout-spec.md`
> 执行模式：**AI 备脚本与判定口径，操作者在生产服务器执行**；每批回报门控输出 → AI 验收 → 再进下一批。
> 工作目录（服务器）：`/home/aistock/aistock-agent-py`；进程名：`aistock-agent`；日志：`/home/aistock/logs/aistock-agent-out.log`。

---

## 0. 前置事实（已探查，不是「架构上应该」）

| 事实 | 证据 |
|---|---|
| 9 个开关默认全关 | `src/aistock_agent/config.py` L502/510/526/541/562/569/584/595/609 均为 `bool = False` |
| **E17：协作不是桩** | `research/collaboration/executor.py` L123-132：`spawn_analysts` 真调 `run_analyst_async`（真模型、max_steps=4、token_budget=12000、90s 超时）；档位 2/3 由 `research/collaboration/router.py` 确定性路由 |
| 轻量 worker 永不升档 | `router.py` L22-24 `LIGHT_PROFILES = {chat, alert, hot_burst, broadcast, rhythm, rhythm_master, general}` → 恒档位 0；9 个 flag 在 `chat/broadcast` 代码中零引用 |
| 回放隔离 | `iterate/replay_layer.py` L622-651：回放态 Tavily 返回切片电报语料（不发网络请求） |
| token 记账已接 | `agents/workers/review.py` L428/613 两个计量外壳 + `research/token_meter.py`；默认 `review_token_budget=0` = **只记账不设限** |
| 门控工具 | 新增 `iterate/flag_gate.py`（12 单测，`tests/unit/test_flag_gate.py`），判据复用 `compare_method_ab`（逐案例容差内不劣 + 均值不劣） |

**已知限制（必须按「未核实」对待）**：

1. A2 按需搜索在回放态拿到的是**固定切片语料**，不是真实检索结果。因此批 2 门控只能证明「研究循环 + 账本 + 汇总裁决」不退化，**不能证明检索相关性**（真实性靠观察期人工抽检）。
2. `review_token_budget` / `review_shadow_token_budget` 默认均为 0 = **只记账不设限**（§1.4 差距）。
   **2026-11-30 决策：链路未稳定前两条链都保持 0，先观察满一周的真实 token 分布，再按 §3.3 定值**；
   影子链的独立计费键见 §3.3 第 2 条。
3. `prediction_foresight_enabled` 走 `langgraph.prebuilt.create_react_agent`（`prediction_service.py` L711-717）；本机 langgraph 1.2.22 导入正常，服务器执行前先跑一次前置检查（见批 3）。

---

## 1. 通用 SOP（每批四步）

### 1.1 门控（服务器执行，只读 + 真实 LLM 回放）

```bash
cd /home/aistock/aistock-agent-py
source .venv/bin/activate
export APP_ENV=production      # 必须：否则子进程读不到 .env.production（LLM/DB 全空）
export PYTHONPATH=src

# 0) 确认基线：9 个开关当前都是 False
.venv/bin/python - <<'PY'
from aistock_agent.config import settings
flags = ["review_v4_enhancement","review_on_demand_search","review_local_revision",
         "prediction_foresight_enabled","event_v4_enhancement","review_collaboration_enabled",
         "method_learning_enabled","method_card_injection_enabled","method_card_drive_enabled"]
for f in flags:
    print(f"{f} = {getattr(settings, f)}")
PY

# 1) 挑冻结案例集（需同时有「案例 + 标准答案 + 基线评分」；无案例会 fail-closed）
.venv/bin/python -m aistock_agent.iterate.method_learning_cli list-ab-cases --agent review --per-group 2
#    → 复制输出里的 case_id 逗号列表（下一行命令用）

# 2) 跑门控（两臂唯一差异 = flag 环境变量；退出码 0=可开 / 1=退化 / 2=未跑成）
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent review --flag review_v4_enhancement \
  --case-ids <上一步的逗号列表>
echo "exit=$?"
```

门控证据落盘：`data/flag_gates/<flag>_<时间戳>.json`（含逐案例两臂分数、均值、退化案例、判定）。
**把该 JSON 的 `comparison` 段 + 退出码回贴给 AI 验收。**

> 门控在 flag 已开启时也能跑：两臂用显式环境变量覆盖 `.env.production`，关闭臂一定是关的。

### 1.2 开 flag（门控通过后）

```bash
cd /home/aistock/aistock-agent-py
cp .env.production .env.production.bak.$(date +%Y%m%d-%H%M%S)

# 幂等写入：有则改、无则追加（以批 1 为例）
FLAG=REVIEW_V4_ENHANCEMENT
if grep -q "^${FLAG}=" .env.production; then
  sed -i "s/^${FLAG}=.*/${FLAG}=true/" .env.production
else
  echo "${FLAG}=true" >> .env.production
fi

pm2 restart aistock-agent
```

生效核验（以批 1 为例）：

```bash
cd /home/aistock/aistock-agent-py && APP_ENV=production .venv/bin/python -c \
  "from aistock_agent.config import settings; print(settings.review_v4_enhancement)"   # 期望 True

curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/health   # 期望 200
```

### 1.3 观察 N=3~5 交易日（每天收盘后跑一次）

```bash
LOG=/home/aistock/logs/aistock-agent-out.log
TODAY=$(date +%F)

# ① token 用量（按阶段）：每次 review run 一条
grep '"event": "review_tokens"' "$LOG" | grep "$TODAY" | \
  jq -r '[.timestamp, .meter, .total_tokens, .unknown_calls, (.phases|tostring)] | @tsv'

# ② 过程变深指标（与开启前 3 日对比「每次 run 的次数」）
grep -c '"event": "debate_gate_counter_evidence"' "$LOG"   # 反证次数（批1）
grep '"event": "on_demand_search_booked"' "$LOG" | grep "$TODAY" | jq -r '.query' | sort | uniq -c   # 搜索 query（批2）
grep '"event": "on_demand_search_loop_done"' "$LOG" | grep "$TODAY" | jq -r '[.searches,.entries,.memo_chars] | @tsv'
grep '"event": "review_local_revision_done"' "$LOG" | grep "$TODAY" | \
  jq -r '[.applied,.rolled_back,.skipped] | @tsv'   # 回改总量（批2）
grep '"event": "review_local_revision_applied"' "$LOG" | grep "$TODAY" | \
  jq -r '[.candidate,.revision_no,.statement_status,.impacted_claims] | @tsv'   # 回改明细（批2）
grep '"event": "review_collaboration_escalated"' "$LOG" | grep "$TODAY" | jq -r '[.tier,.conflict,.impact] | @tsv'   # 协作（批4）

# ③ 失败/降级事件（任何一条都要解释）
grep -E '"event": "(review_v4_enhancement_failed|review_on_demand_research_failed|debate_gate_llm_failed|review_local_revision_failed|review_local_revision_rolled_back|review_collaboration_failed|collaboration_analyst_failed|on_demand_search_token_budget_exhausted|token_usage_unavailable)"' "$LOG" | grep "$TODAY"
```

### 1.4 人工抽检（双层验证的第二层：过程是否「更深 = 更好」）

每天抽 2~3 条 review 输出，按资深分析师框架人工判：

1. **竞争假设**：是否给出 ≥2 条可证伪假设，而非先选一个故事？
2. **反证**：反证是否真的针对主因（不是凑数），是否保留少数意见？
3. **主因区分**：是否区分主因 / 触发因素 / 放大器 / 伴随现象？
4. **深度 vs 啰嗦**：结论是否更可检验（失效条件/观察项更具体），而不是更长？

判定口径：**结果不退化（门控 + 观察期归因合理）+ 过程指标上升且抽检「更好」** = 通过；任一项不满足 → 回滚。

### 1.5 回滚（秒级）

```bash
cd /home/aistock/aistock-agent-py
sed -i 's/^REVIEW_V4_ENHANCEMENT=.*/REVIEW_V4_ENHANCEMENT=false/' .env.production
pm2 restart aistock-agent
# 生效核验同上（期望 False）
```

回滚后在 `docs/brain-v4/packets/2026-11-29-brain-v4-B5-rollout-log.md` 记一条：时间 / flag / 退化证据 / 回滚耗时。

---

## 2. 每批执行清单

### 批 1 · `review_v4_enhancement`（P0 反证 + 单写者）

```bash
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent review --flag review_v4_enhancement --case-ids <ids>
```
- 开：`REVIEW_V4_ENHANCEMENT=true`
- 观察重点：`debate_gate_counter_evidence` 事件数 > 0；`review_v4_enhancement_failed` 为 0；归因主因不漂移。
- 通过条件：门控 exit=0；5 交易日内 0 次增强失败；抽检 6~9 条无「反证凑数/结论变浅」。

### 批 2 · `review_on_demand_search` + `review_local_revision`（A2 搜索 + A1 回改）

```bash
# 两个 flag 各自过门控（同一案例集，便于对比）
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent review --flag review_on_demand_search --case-ids <ids>
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent review --flag review_local_revision --case-ids <ids>
```
- 开：`REVIEW_ON_DEMAND_SEARCH=true`、`REVIEW_LOCAL_REVISION=true`（同批，按 spec）
- **开前必做**：按 §3.3 设 `REVIEW_TOKEN_BUDGET`（默认 0 无上限）
- 观察重点：`on_demand_search_loop_done.searches`（每 run 1~6 次）、`review_local_revision_applied` 次数、`token_usage_unavailable` 必须为 0、`on_demand_search_token_budget_exhausted` 不能成为常态。
- 已知限制：回放语料固定，检索相关性只能靠观察期抽检（看 query 是否指向缺口、证据是否被结论引用）。

### 批 3 · `prediction_foresight_enabled`（A3 预见 agent）

```bash
# 前置：确认 ReAct 依赖可用（服务器）
.venv/bin/python -c "from langgraph.prebuilt import create_react_agent; print('ok')"

# 挑 prediction 已验证案例（标准答案在 case.meta，无需 ground_truths 文件）
ls data/cases/prediction | head -20
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent prediction --flag prediction_foresight_enabled --case-ids <ids>
```
- 开：`PREDICTION_FORESIGHT_ENABLED=true`
- 观察重点：预判 JSON schema 不破（horizons/phase/evolution_narrative 齐全）、`verification` 仍能正常落库、单 run 延迟与搜索次数。
- 门控打分 = `evaluate_verification`（确定性 hit 率/方向/条件命中，无 LLM judge）。

### 批 4 · `review_collaboration_enabled`（P3 协作分档位）

> E17 已探查：`spawn_analysts` 真调内核，不是桩；轻量 profile 恒档位 0。

```bash
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent review --flag review_collaboration_enabled --case-ids <ids>
```
- 开：`REVIEW_COLLABORATION_ENABLED=true`
- 触发条件（确定性）：`impact=high + confidence=high` → 档位 3（红队）；`conflict_score >= 1.0` → 档位 2；默认阈值 1.0 = 只有主/竞争假设**同为 supported** 才升档（预期触发率低，属正常）。
- 观察重点：`review_collaboration_escalated` 是否出现（不出现不代表坏，代表冲突不足）；`collaboration_analyst_failed` 与 `review_collaboration_failed` 的失败率；协作后主因是否被「拉回」到更合理假设（抽检）。

### 批 5 · `event_v4_enhancement`（event worker，独立一批）

```bash
.venv/bin/python -m aistock_agent.iterate.method_learning_cli list-ab-cases --agent event_analyst --per-group 2
.venv/bin/python -m aistock_agent.iterate.flag_gate gate \
  --agent event_analyst --flag event_v4_enhancement --case-ids <ids>
```
- 开：`EVENT_V4_ENHANCEMENT=true`
- **延迟门禁**：event 是秒级入口。开前记录 3 天事件分析 P50/P95 耗时（日志/接口埋点），开后显著上升（如 P95 +50%）→ 回滚，等「按 impact_score 分档增强」实现后再开。
- 观察重点：传导链反证是否被使用；`investment` 结论是否与反证一致。

### 离线闭环线（与在线线并行，不影响在线输出）

1. **S1**：`METHOD_LEARNING_ENABLED=true`（零在线变化，只产 draft + 证据）；按 A4 runbook 挑 `METHOD_LEARNING_AB_CASE_IDS`。
2. **S2**：注入自证必须先过：
   ```bash
   .venv/bin/python -m aistock_agent.iterate.method_learning_cli selfcheck --agent review --method market_trace
   echo "exit=$?"   # 0 才可进 S3
   ```
3. **S3**：`METHOD_CARD_INJECTION_ENABLED=true`（自证通过后）。
4. **B6 drive**：`method_card_drive_enabled` 用同一门控跑一遍再开：
   ```bash
   .venv/bin/python -m aistock_agent.iterate.flag_gate gate \
     --agent review --flag method_card_drive_enabled --case-ids <ids>
   ```
   观察重点：`review_stop_check_failed`、结算校验重试率、结论是否被「确定性硬约束」误伤。

---

## 3. 观察期盯盘口径

### 3.1 归因结果不退化（确定性）

- 门控（离线）已给逐案例对照；观察期用**归档复盘报告**做线上对照：
  ```bash
  # 每天抽最近 3 份复盘报告（归档：docs/agent-outputs/review/YYYY-MM-DD-HHMM-review.md）
  ls -t /home/aistock/aistock-agent-py/docs/agent-outputs/review/*-review.md | head -3
  ```
  对照当日公开市场解释，人工核对主因/方向/置信是否合理。
- 任一交易日出现「主因明显错、方向反、置信虚高」→ 回滚该批。

### 3.2 过程变深（人工抽检）

见 §1.4；每批至少 2 天 × 2~3 条。

### 3.3 token 用量（北极星 §1.4，防「深度变成本失控」）

1. **开批 2 前**：从 `review_tokens` 取开启前 3 个交易日 `review_generate` 与 `review_enhance` 的 total_tokens，算 P90。
2. 设硬上限（只留 ~1.5 倍浮动空间）：
   ```bash
   echo "REVIEW_TOKEN_BUDGET=<P90×1.5 取整>" >> .env.production
   pm2 restart aistock-agent
   ```
   影子链单独计费：`REVIEW_RESEARCH_SHADOW` / `REVIEW_SHADOW_FULL_REPORT` 的两个 meter
   共用 **`REVIEW_SHADOW_TOKEN_BUDGET`**（各自 1.2 倍硬上限），不要用
   `REVIEW_TOKEN_BUDGET` 去限制影子。
   **2026-11-30 决策：链路未稳定前不设任何预算（两个键都留 0，只记账），先观察满一周
   的真实分布再定值——预算是护栏，不是稳定性问题的替代品。**
3. 观察期规则：
   - `unknown_calls > 0` → 记账失效，先修再谈灰度（P12 教训：统计为 0 的预算等于没有预算）；
   - `total_tokens` 超预算 1.2 倍仍未降级 → 查 `check_budget` 接线；
   - `on_demand_search_token_budget_exhausted` 连续多 run 出现 → 预算过低或搜索空转，需调参而不是关深度。
4. 记录格式（每天一行）：`日期 | generate_total | enhance_total | unknown_calls | 搜索次数 | 回改次数 | 备注`。

### 3.4 轻量 worker 确认（验收标准 4）

```bash
# 期望：chat / broadcast / 播报链路日志里不出现任何深度增强事件
grep -E '"event": "(debate_gate_counter_evidence|review_local_revision_applied|review_collaboration_escalated|on_demand_search_booked)"' "$LOG" | grep -E 'chat|broadcast|播报' | wc -l   # 期望 0
```
（代码层证据：`LIGHT_PROFILES` 恒档位 0；9 个 flag 在 chat/broadcast 零引用。）

---

## 4. 验收留痕表（每批填一行，写入 `2026-11-29-brain-v4-B5-rollout-log.md`）

| 批 | flag | 门控证据文件 | 门控结论 | 开启时间 | 观察窗 | 过程指标变化 | 抽检结论 | 决定 |
|---|---|---|---|---|---|---|---|---|
| 1 | review_v4_enhancement | `data/flag_gates/...json` | | | | | | |
| 2 | review_on_demand_search | | | | | | | |
| 2 | review_local_revision | | | | | | | |
| 3 | prediction_foresight_enabled | | | | | | | |
| 4 | review_collaboration_enabled | | | | | | | |
| 5 | event_v4_enhancement | | | | | | | |
| 离线 | method_learning_enabled | —（A4 S1） | | | | | | |
| 离线 | method_card_injection_enabled | —（A4 S2 selfcheck） | | | | | | |
| 离线 | method_card_drive_enabled | | | | | | | |

## 5. 不动的部分

- 各 flag 背后的增强逻辑（A1-A4 / B6 已实现，本次不改）。
- 轻量 worker 链路（chat / 播报）——永不开深度 flag。
- `brain_v4` 源码已删，不引用旧路径。
