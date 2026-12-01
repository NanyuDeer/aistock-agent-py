# C13 执行 Spec：投影层独立（source/view 分离 + 投影器接口）

> 日期：2026-11-29
> 状态：**阶段 1-2 已完成；阶段 3 已收口（review 接三形态；midday / event 已落附加 judgment；judgment-first 列为后续，见 §8）**
> 依据：北极星 §3.6「分层 Profile」投影（工程判据，**非原话**）+ gap-inventory C13
> 前置：目录迁移已完成；review 的 `MarketTraceResult`（结构化判断 source）已就绪

---

## 0. 依据说明（原话 vs 推导）

「同一判断投影成不同形态（长文/卡片/语音/通知）」是 §3.6「分层 Profile」的**工程判据（非原话）**。原话里没有直接说「投影层」。C13 是工程重构，目的是**让后期增加投影形态最方便**（用户明确要求）。

## 1. 现状（已探查）

- 投影逻辑散在 `domain/briefing/`、`domain/insight/insight_report.py`、`domain/attribution/attribution_chain.py`、各 worker 的 `final_response` 生成。
- 现状只有「长文」一种形态；「卡片/语音/通知」未做。
- review 的 `MarketTraceResult` 已是结构化判断（主因/反证/置信度），但「投影」由 `judgment_writer` 内联生成，与「判断」耦合，无独立投影层。

## 2. 方案：投影层独立 + 投影器接口 + source/view 分离

### 2.1 核心：source 与 view 分离

```
source（结构化判断，可追溯）──投影器──▶ view（多形态渲染）
   MarketTraceResult               ├─ 长文 renderer（LLM narrative）
   主因 / 反证 / 置信度 / 下一步     ├─ 卡片 renderer（代码模板，确定性）
                                   └─ 通知 renderer（代码模板，≤5 行）
```

### 2.2 投影器接口（新增 `projection/`）

```python
# projection/base.py
class Projector(Protocol):
    def render(self, source: Judgment) -> str: ...

# projection/long_form.py      # 长文：LLM 从 source 生成 narrative（抽出 judgment_writer 现状逻辑）
# projection/card.py           # 卡片：代码模板，从 source 字段确定性渲染
# projection/notification.py   # 通知：代码模板，≤5 行
# projection/registry.py       # 形态 → 渲染器注册，get_projector(form)
```

### 2.3 产物契约（artifact contract）

source 统一暴露契约字段（来源/主因/反证/置信度/下一步），各渲染器从同一契约派生，不各自手写格式。

## 3. 关键决策（已定）

1. **大改版、拆目录**：新建 `projection/`，投影从 worker 抽离。
2. **长文 = LLM 生成**（保留现状 narrative 能力），**卡片/通知 = 代码模板确定性渲染**（从 source 派生）。
3. **先 review、后铺开**：review 有现成 `MarketTraceResult` source，先做通，再统一 morning/midday/event。

## 4. 分阶段实现（每阶段 TDD + 全量回归 + commit）

- **阶段 1 · 投影层骨架**：建 `projection/`，定义 `Projector` 接口 + `get_projector(form)` 注册中心 + 产物契约字段；把 review 的长文 narrative 生成抽成 `long_form.py`（行为不变，flag 关闭零回归）。
- **阶段 2 · 多形态验证**：加 `card.py`（卡片）+ `notification.py`（通知）两个代码模板渲染器，从同一 `MarketTraceResult` 派生；验证「同一判断 → 三形态」。
- **阶段 3 · 铺开（2026-11-29 收口）**：review 已通过 `get_projector("long_form")` 接入；morning 复用 `projection.dual_layer`、alert 复用 `projection.reasoning_stream`（投影 helper，不是三形态接口）；midday / event 已落「附加 judgment」（`midday_judgment` / `event_judgment`），既有报告与 `final_response` 不变；judgment-first 列为后续阶段（见 §8）。

## 5. 验收标准

1. `projection/` 有 `Projector` 接口 + 三形态渲染器 + 注册中心（阶段 1-2）。
2. 同一 `MarketTraceResult` 能产出「长文 / 卡片 / 通知」三种形态，内容一致、形态不同（阶段 2）。
3. review 长文行为不变（flag 关闭零回归）；新增形态不破坏旧链路。
4. 全量测试零回归。

## 6. 风险与回滚

- 抽出 narrative 生成逻辑时行为漂移：阶段 1 只「搬 + 包一层」，输出逐字节对比，flag 关闭零回归。
- 过度设计：卡片/通知渲染器若暂时无人消费，先做「接口 + 长文」，卡片/通知可留到阶段 2 按需。
- 回滚：projection/ 是新增目录，worker 只改「调用入口」，git 回退即可。

## 7. 不动的部分

- 各 worker 的「判断」逻辑（只抽「投影」，不动「判断」）。
- `MarketTraceResult` schema（作为 source 契约直接复用）。
- morning/midday/event 的判断（阶段 3 才统一，本轮阶段 1-2 只动 review）。

---

## 8. 阶段 3 执行记录：midday / event 附加 judgment（2026-11-29）

> 结论：**midday 与 event 均采用「附加 judgment」落地**——保留现有报告与 `final_response` 不变，只新增结构化判断字段；`judgment-first`（报告由 judgment 投影）列为后续阶段（见 §8.5 与 gap-inventory 第 13 项）。
> 证据路径：agent-py 侧相对 `aistock-agent-py/src/aistock_agent/`；Node/前端路径标注仓库名。

### 8.1 决策与边界

| worker | 结构化 source | 落地方式 | 新增字段 | 既有输出 |
|---|---|---|---|---|
| midday | `market_view / primary_cause / key_drivers / confidence / next_steps`（opportunities/risks 由代码注入） | 同一次 LLM 输出追加字段；解析失败回退 summary | `content.midday_judgment` | `display_report` / `podcast_brief` / `final_response` 不变 |
| event | `investment.conclusion + counter_points + transmission_confidence + keyPoints/opportunities + sources` | 从现有 `analysis_reports` 确定性归一化（零 LLM） | `analysis_reports.event_judgment` | `event_investment` / `event_podcast_brief` / `final_response` 不变 |

### 8.2 midday 实现

- `prompts/workers/midday.py`：JSON 输出追加 `midday_judgment`（同一次调用，不新增 LLM）；明确 opportunities/risks 仍由代码生成。
- `projection/midday.py`：`build_midday_judgment` 归一化枚举/列表，`risks→counter_evidence`，注入代码侧 opportunities/risks；缺失/非法字段逐项降级。
- `utils/output_parser.py`：新增 `parse_midday_output`（display_report + podcast_brief + midday_judgment），`parse_event_output` 不动。
- `agents/workers/midday.py`：`_build_midday_report` / `run` 始终附加 `midday_judgment`（旧/降级路径有兜底）。
- `agents/workers/midday_broadcast.py`：播报素材优先用 judgment 拼「主因/驱动/机会/风险」，缺失回退 `podcast_brief` → `details[:500]`，消除「播报与报告两套文本」的漂移。
- App 首页卡 tags 已改为优先读 `judgment.key_drivers`（`aistock-app-frontend/src/shared/utils/briefingCard.ts`，10 passed）；该文件属于并行 briefing 重构的未跟踪新文件，改动随该重构一并提交，未单独 commit。

### 8.3 event 实现

- `projection/event.py`：`build_event_judgment` 从 `event_investment` + `event_transmission_counter` + `event_transmission` 归一化；`counter_points→counter_evidence`、`transmission_confidence→confidence`、`keyPoints/opportunities→next_steps`、event source→sources。
- `agents/workers/event.py`：在 `analysis_reports` 上附加 `event_judgment`（含 counter_points / counter_note / transmission_confidence），既有字段与 `final_response=podcast_brief` 不变。
- 反证上屏：**App 详情已接入**（`aistock-app-frontend` `eventAdapter.ts` + `InvestmentSummaryCard.vue`，commit `a6588e61`）；旧缓存无 `event_judgment` 时回退 `analysis_reports.event_transmission_counter`。**Web 事件页本轮未同步**（按用户决定只做 App + Node）。

### 8.4 C13 复用

- `projection/base.py`：新增 `JudgmentView` 契约（trade_date / card_title / notification_prefix / confidence / primary_cause / counter_evidence / next_steps / sources）；`Projector.render` 接受通用 view。
- `projection/judgment.py`：`Judgment` dataclass + `to_dict()`（保留键优先，extra 不覆盖）。
- `card.py` / `notification.py` 改为读 `JudgmentView`；review 的 `ProjectionSource` 提供 `card_title="A股收盘溯源"` / `notification_prefix="A股收盘"`，输出逐字节不变。
- `long_form.py` 仍只接受 `ProjectionSource`（长文叙事依赖 trace/snapshot），对通用 judgment 显式 `TypeError`。

### 8.5 后续阶段（已写入 gap-inventory）

**judgment-first**：让 midday 的 `display_report / details / podcast_brief` 由 judgment 投影生成（long_form / card / notification），event 同构；需要 flag + 黄金对比 + 前端迁移。本期不做，避免报告质量漂移。

### 8.6 验证

- 新增/更新测试：`tests/unit/test_projection_judgment.py`、`test_midday_judgment.py`、`test_event_judgment.py`、`test_midday_broadcast_judgment.py`；projection + midday/event 邻近共 140 passed。
- 全量回归：`pytest tests/ -q` → `5706 passed, 5 skipped, 1 failed`；唯一失败为既有任务外 `test_method_learning::test_score_detail_carries_error_axes`（D14 evaluator 并发改动，单跑同样失败，与 C13 无关）。
- ruff src 全绿；mypy 改动文件 0 error（全量 mypy 既有 39 个任务外错误）。
- app-api：`tests/briefingEnvelope.test.ts` 9 passed + `npm run build` 通过（commit `cbb2775`）。
- app-frontend：`eventAdapter.spec.ts` 16 passed、`briefingCard.spec.ts` 10 passed、`pnpm type-check` 通过（event commit `a6588e61`；midday tags 见 §8.2 说明）。

### 8.7 消费侧同步状态

- Node：`aistock-app-api` commit `cbb2775`（信封透出 `judgment`）。
- App：`aistock-app-frontend` commit `a6588e61`（事件反证上屏）；midday tags 改动位于并行 briefing 重构的未跟踪新文件，随该重构提交。
- Web `aistock-frontend`：本轮未同步（用户决定只做 App + Node），待后续按同一契约补事件反证/午报卡。
