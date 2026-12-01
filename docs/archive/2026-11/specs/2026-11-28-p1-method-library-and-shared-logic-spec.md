# P1 执行 Spec：方法库 + 共享逻辑抽离 + morning gap_search

> 日期：2026-11-28
> 状态：已完成（2026-11-28 已实现并测试通过）
> 总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`（第 7.9 节 P1）
> 前置：P0 已完成（review.py 的 debate_gate / judgment_writer 已可用，`research/` 目录已存在）

---

## 0. 给执行者的启动说明

先读：总纲第 7.9 节 P1、P0 spec（`2026-11-28-p0-review-enhancement-spec.md`，理解 debate_gate/judgment_writer 的落点）。

关键约束：
- 不在 brain_v4 文件夹做任何改动（冻结，只 import）
- 方法卡是共享资产，放 `prompts/methods/`，各 worker import，不各自维护
- 抽离重复逻辑不改变任何 worker 的对外行为（纯重构，零行为变化，可用测试兜底）

---

## 1. 目标

1. 建 3-5 张方法卡，让研究由方法卡驱动，不再把研究步骤硬编码在 prompt 里
2. method_selector 静态路由（确定性）：review→市场追因，morning→宏观
3. 抽离各 worker 重复的双层输出 / 日期解析逻辑到公共模块
4. morning 加 gap_search（按需搜索，复用 V4 P27 的 news_search）

---

## 2. 现有代码结构（改动前必读，已核对）

### 2.1 方法库 / method_selector：都不存在

- `prompts/methods/` 目录不存在，需新建
- `research/` 目录不存在（P0 会创建，放 debate_gate.py / judgment_writer.py）
- method_selector 不存在，需新建（放 `research/methods/` 或 `research/` 下）

### 2.2 重复逻辑实况（总纲 7.8 部分过时，以此为准）

**已中心化、不必再做**：
- `services/cache.py`：get/set_cached_briefing、get/set_cached_review、get/set_cached_event、get/set_cached_morning_forecast 等已统一
- `services/archiver.py`：archive_morning / archive_review / archive_market_trace_snapshot 已统一

**真正仍重复的（P1 要抽离）**：
- `morning.py:61` `_resolve_report_date`（review.py 也有同款，行号不同）
- `morning.py:71` `_ensure_dual_layer`、`:121` `_report_details`、`:130` `_validate_podcast_brief`、`:173` `_build_dual_layer_report`、`:216` `_is_degraded_report`——这一组"双层输出"函数是 morning 特有实现
- `event.py:482` `_validate_podcast_brief`——**另一个版本**（3 参数、返回 tuple，与 morning 的单参数版本语义不同）
- `utils/report_parser.py` 已有 `extract_display_report` / `extract_podcast_brief` / `repair_dual_layer_with_llm`（被 broadcast.py / hot_burst.py 用）

结论：双层输出逻辑目前散在 morning.py（一套完整实现）+ event.py（一个变体）+ utils/report_parser.py（一套读侧实现），需要统一收口。

### 2.3 morning 的工具集

- `morning.py:268` `get_tools("morning")` 从 `tools/registry.py` 取工具集
- 现有工具：tavily_finance_search, get_global_markets, get_cls_news（见 morning.py 顶部 docstring）
- `brain_v4/tools/tool_map.py:123` 有 `news_search` ToolSpec（P27 按需搜索成果；注意 brain_v4 **没有** `gap_search.py` 这个文件）

---

## 3. 改动清单

### 改动 1：方法卡（新建 `prompts/methods/`）

建 3-5 张方法卡，每张一个 YAML 文件，8 个字段：

```yaml
method_id: market_trace_v1          # 唯一 id
applicable_problems: [...]          # 适用问题
inapplicable_problems: [...]        # 不适用问题
research_steps: [...]               # 研究步骤（注入 worker prompt）
evidence_requirements: [...]        # 证据要求
falsification_conditions: [...]     # 反证条件（什么证据能推翻）
stop_conditions: [...]              # 停止条件
output_structure: {...}             # 输出结构
failure_cases: [...]                # 失败案例（必填，防幸存者偏差）
eval_cases: [...]                   # 评测案例
version: "1"                        # 版本
```

优先建这 5 张（对应总纲 2.1 的"优先建设的 5 个特定问题方法"）：
1. `market_trace`（市场追因）——review 用
2. `macro_overview`（宏观）——morning 用
3. `fundamental_market_conflict`（基本面与市场行为冲突）
4. `policy_event_transmission`（政策/事件传导）
5. `red_team_verification`（红队反证）

方法卡是"中间产物生成器"，只产假设/证据/局部判断，**不写最终结论**（最终结论由 P0 的 judgment_writer 裁决）。

### 改动 2：method_selector（新建，静态路由）

放 `research/methods/method_selector.py`，确定性路由，**不用 LLM**：

```python
def select_method(worker: str) -> str:
    # 静态映射，边缘情况才留给 P3 的 LLM 动态选择
    return {
        "review": "market_trace",
        "morning": "macro_overview",
    }.get(worker, "")
```

method_selector 只返回 method_id；由 worker 或 research 层把方法卡内容注入 prompt。

### 改动 3：抽离重复逻辑（纯重构，零行为变化）

目标：把 morning.py 的"双层输出"函数 + `_resolve_report_date` 抽到公共模块。

- 新建 `services/dual_layer.py`（或并入现有 `utils/report_parser.py`）：收口 `_ensure_dual_layer` / `_report_details` / `_validate_podcast_brief` / `_build_dual_layer_report` / `_is_degraded_report`
- `_resolve_report_date` 抽到 `utils/date.py`（或新建 `utils/report_date.py`）
- morning.py 改为 import 调用，**不改变任何行为**
- event.py 的 `_validate_podcast_brief`（3 参数版）与 morning 版语义不同，P1 **只抽 morning 版**，event 版暂不动（避免跨 worker 行为变化，P2 再统一）

**验收标准**：重构后所有现有单元测试 + live run 输出与重构前逐字节一致（零回归）。

### 改动 4：morning 加 gap_search

- 从 `brain_v4/tools/tool_map.py` import `news_search` ToolSpec（不复制）
- 或直接用现有 `tavily_finance_search`（chat.py 已在用，成本更低）
- 在 morning 的 ReAct 工具集中加入按需搜索工具
- 在 MORNING_PROMPT 加一段："分析过程中若发现知识缺口（如某政策的具体内容、某板块的近期催化），主动搜索关键词补证，不要停留在表面"

### 改动 5：研究内核骨架（problem_definer + state 分层）

**problem_definer（问题定义节点，轻量）**：
- 新增 `research/problem_definer.py`，研究循环的第一环
- 按 profile 判断：问题类型 / 时间周期 / 单人深研 or 协作
- 轻量实现：静态规则为主（深度 profile 走全套、轻量 profile 短路），可选 LLM 兜底
- 输出三个字段：problem_type / horizon / collaboration_mode

**state 分层（FactLayer / HypothesisLayer / JudgmentLayer）**：
- `state/schema.py` 增加三层字段（对应总纲 3.3 变化 1）
- worker 只能写 FactLayer（事实）和 HypothesisLayer（假设）；judgment_writer 才能写 JudgmentLayer（裁决）
- 旧字段（analysis_reports 等）保留兼容期，渐进迁移，不一次性替换
- 这是把 V4 `contracts/` 迁移到现有 state 的第一步（完整迁移在 P3）

---

## 4. 不动的部分

- 其他 10 个 worker 的 ReAct 链路 / prompt / 工具调用
- brain_v4 文件夹（冻结）
- supervisor 意图路由
- 双层输出 schema（display_report + podcast_brief）本身不变
- scheduler 时间窗
- event_scrape 中台
- iterate sandbox
- app-api（P1 不需要改 app-api）

---

## 5. 验证方式

1. 方法卡：5 张卡都有 8 字段，且 failure_cases 非空
2. method_selector：静态路由返回正确 method_id
3. 抽离重构：现有单元测试全部通过 + 抽离前后 live run 输出逐字节一致
4. gap_search：morning 在知识缺口场景能主动搜索（live run 观察工具调用日志）

---

## 6. 文件清单

| 文件 | 改动类型 | 说明 |
|------|---------|------|
| `src/aistock_agent/prompts/methods/*.yaml` | 新增 | 3-5 张方法卡 |
| `src/aistock_agent/research/methods/method_selector.py` | 新增 | 静态路由 |
| `src/aistock_agent/services/dual_layer.py`（或 utils/report_parser.py） | 新增/修改 | 收口双层输出函数 |
| `src/aistock_agent/agents/workers/morning.py` | 修改 | 改为 import 公共函数 + 加 gap_search |
| `src/aistock_agent/utils/date.py` | 修改 | 收口 _resolve_report_date |
| `src/aistock_agent/tools/registry.py` | 修改 | morning 工具集加 news_search |
| `tests/unit/test_method_selector.py` | 新增 | 静态路由测试 |
| `tests/unit/test_dual_layer.py` | 新增 | 双层输出函数测试 |

**不动的文件**：brain_v4 所有文件、其他 worker（除 morning）、app-api、前端

---

## 7. 风险与回滚

### 风险
1. 抽离重构引入行为漂移——验收标准是"逐字节一致"，否则回滚
2. 方法卡过度设计——方法卡是"中间产物生成器"，不是第二套研究流程
3. gap_search 增加 token 成本——参考 V4 P12（token 预算真实计数）

### 回滚
- 方法卡 / method_selector 是新增文件，删除即回滚
- 抽离重构用 git 对比，行为不一致即 revert
- gap_search 用 feature flag 或直接删工具注册即回滚
