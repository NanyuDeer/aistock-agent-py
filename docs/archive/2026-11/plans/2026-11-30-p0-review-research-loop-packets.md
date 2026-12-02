# P0 · review 研究闭环可执行 Packets

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development`（推荐）或 `superpowers:executing-plans` 按 Packet 执行。每个 Packet 单独提交，禁止合并提交。
> 基线提交：`4127b596`（aistock-agent-py）。执行前先 `git status --short`，有任务外未提交改动则停止并报告。

**Goal:** 让 `review` 成为第一条真正跑通的深度 profile：研究有账本、缺口能定向补证、单写者真裁决、flag 可独立灰度。

**Architecture:** 在现有 `review.run/run_review` 函数流水线上增量插入节点，不新建图、不重写 worker；研究内核节点继续放 `research/`，投影层只做展示。

**Tech Stack:** Python 3.11、LangChain/LangGraph、pytest、pydantic v2、ruff、mypy。

---

## 执行结果（2026-11-30，已完成 P0-RK-01 ~ P0-RK-07 + P0.1 硬化）

- 分支：`feat/p0-review-research-loop`（基于 `4127b596`，未 push）
- 提交：
  - `46372893` P0-RK-01 统一 review 增强调用入口
  - `62e1f038` P0-RK-02 子 flag 独立生效
  - `f431cfdd` P0-RK-03 review 契约适配器
  - `242d4f94` P0-RK-04 充分性门 + 定向补证
  - `d8d1e66a` P0-RK-05 真·单写者
  - `74315132` P0-RK-06 研究影子模式
  - `29021f07` P0.1 gate/shadow 安全硬化
  - `a61ee52d` P0.1 projection narrative-only
  - `546af283` P0.1 纯投影不改 confidence + unsupported checks 显式化
  - P0-RK-07 runbook：`docs/superpowers/specs/2026-11-30-p0-review-rollout-runbook.md`（docs 不在 git 仓库内，未提交）
- 验证：P0 相关 19 个测试文件 **278 passed**；ruff All checks passed；mypy 7 个改动源文件 Success。
- 合并结论：**可合并**（所有新 flag 默认 False，默认路径零回归）。
- 灰度结论：**S0 / S2 / S3 已解除阻塞**，按 runbook 顺序灰度即可。原 5 个 blockers 的处理：
  1. `insufficient` / 零 live 候选 → gate 跳过并记 `review_sufficiency_gate_skipped`。
  2. magnitude / invalidator → 适配器清空占位文本，上游真实产出后由适配器过滤并记 `review_sufficiency_unsupported_checks`；`passed` 反映已评估维度。真实检查落地时需同时删除清空与过滤（注释已标注）。
  3. 影子研究 → 独立 `review_shadow` TokenMeter，父 meter 在 base synthesis 前恢复，记 `review_shadow_tokens`。
  4. `PROJECTION_LAYER_ENABLED` 单独开 → narrative-only（`adjudicate=False`），不改 status/primary/confidence/candidate statuses；master+projection 仍裁决。
  5. `flag_gate` 依赖 → runbook 要求在 A2=true 下跑 sufficiency gate、在 enhancement=true 下跑 local revision gate，避免 false pass。
- 仍为非阻塞的观测/覆盖项：新增日志事件尚无断言；`scores.magnitude/invalidator` 仍反映未评估原始分；影子 artifact 基线已有代码保证但缺 run 级测试。

## 0. P0 总览与依赖

```
P0-01 统一增强入口（修 run_review 丢参数）
  │
P0-02 flag 独立生效（拆 master 依赖）
  │
P0-03 review 契约适配器（trace+ledger → contracts）
  │
P0-04 充分性门 + 定向补证（gap loop）
  │
P0-05 真·单写者（裁决主因/候选状态/置信；移位到 research）
  │
P0-06 研究影子模式（只产账本，不改输出）
  │
P0-07 灰度验收 Runbook（flag_gate + 观察 + 回滚）
```

- **P0-01 / P0-02** 可并行，但都改 `review.py`，建议按序提交避免冲突。
- **P0-03** 独立新模块，可与 P0-01/02 并行。
- **P0-04** 依赖 P0-03；**P0-05** 独立；**P0-06** 依赖 P0-01/02 的调用入口稳定。
- **P0-07** 依赖 P0-01 ~ P0-06 全部完成。

**P0 覆盖的六个问题：**

| 问题 | 覆盖 Packet | 说明 |
|---|---|---|
| 1 只接 review | P0-07（范围声明） | 明确不接 16 个；P1 再扩 morning |
| 2 supervisor 不含 review | 不改代码 | 文档已明确两张拓扑；P0 不塞图 |
| 3 flag 全关 | P0-06 / P0-07 | 先影子，再 flag_gate，再开 |
| 4 flag 层级陷阱 | P0-02 | 子 flag 独立生效 |
| 5 缺充分性 / 单写者名不副实 | P0-03 / P0-04 / P0-05 | 核心 |
| 6 投影 / 离线半通 | 不在 P0 | 投影消费端与 iterate 影子放 P1；P0 只保证 long_form 正确 |

**P0 明确不做：**

- 不接 morning/event/其他 worker 的研究内核。
- 不新增 card/notification 消费端。
- 不改 app-api、不改前端、不改数据库 schema。
- 不启用 collaboration 的生产灰度（P0-05 之后另行评估）。
- 不让单写者修改证据本身（只能选已有 candidate/evidence 与状态）。

---

## P0-01 · 统一 review 增强调用入口

### 1. Packet Metadata

```yaml
packet_id: P0-RK-01
objective: review 的两个入口（run / run_review）共用同一增强调用，run_review 不再丢 extra_sources 与 revision_sink
owner: platform
prerequisite_repo: aistock-agent-py
prerequisite_commit: 4127b596
feature_id: review-research-loop
expected_commit_message: fix(review): pass research context through run_review enhancement
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_enhancement_entry.py
forbidden_paths:
  - src/aistock_agent/research/
  - src/aistock_agent/domain/
  - src/aistock_agent/projection/
  - src/aistock_agent/config.py
  - aistock-app-api/
  - aistock-app-frontend/
  - aistock-frontend/
max_files_changed: 2
```

### 3. Contracts

**Consumes:**
- `research.on_demand_search.EvidenceLedger.to_source_records()`：`dict[str, SourceRecord]`，只读。
- `list[dict[str, object]]` revision sink：`apply_local_revision` 的输出留痕。

**Produces:**
- 内部函数 `_enhance_with_context(trace, snapshot, llm, *, extra_sources, revision_sink) -> MarketTraceResult`。
- 不新增公共类型、不新增配置、不改 schema。

**Invariants:**
- `review_v4_enhancement=False` 时行为与改造前逐字节一致。
- 增强异常仍由 `_enhance_trace_v4` 吞掉，主链路不失败。
- `run` 与 `run_review` 传给增强的 `extra_sources` / `revision_sink` 必须同源同值。

### 4. Required Context

1. 审计报告 `docs/superpowers/specs/2026-11-30-architecture-audit.md` §11 第 17 条。
2. `src/aistock_agent/agents/workers/review.py:608-711`（`_enhance_trace_v4` / `_inner`）。
3. `src/aistock_agent/agents/workers/review.py:1808-1823`（run 调用点）。
4. `src/aistock_agent/agents/workers/review.py:2048-2062`（run_review 调用点）。
5. `tests/unit/test_review_feature_flag.py`（既有增强编排测试风格）。

### 5. Failing Test First

**Test file:** `tests/unit/test_review_enhancement_entry.py`

```python
"""P0-RK-01：两个 review 入口必须共用同一增强调用，且带上研究上下文。"""

import inspect

import pytest

from aistock_agent.agents.workers import review as review_module


@pytest.mark.asyncio
async def test_enhance_with_context_forwards_research_context(monkeypatch):
    captured: dict[str, object] = {}
    source = object()
    sink = [{"revision_id": "rev_01"}]

    async def fake_enhance(trace, snapshot, llm, **kwargs):  # noqa: ARG001
        captured.update(kwargs)
        return trace

    monkeypatch.setattr(review_module, "_enhance_trace_v4", fake_enhance)

    trace = object()
    snapshot = object()
    out = await review_module._enhance_with_context(
        trace,
        snapshot,
        None,
        extra_sources={"SEARCH_01_01": source},
        revision_sink=sink,
    )

    assert out is trace
    assert captured["extra_sources"]["SEARCH_01_01"] is source
    assert captured["revision_sink"] is sink


def test_both_entrypoints_call_shared_helper():
    """run / run_review 不得各自直调 _enhance_trace_v4，否则参数会再次漂移。"""
    for fn in (review_module.run, review_module.run_review):
        src = inspect.getsource(fn)
        assert "_enhance_with_context(" in src
        assert "_enhance_trace_v4(" not in src
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_enhancement_entry.py -q
```

**Expected failure before implementation:**
`AttributeError: module 'aistock_agent.agents.workers.review' has no attribute '_enhance_with_context'`（或 source 断言失败）。

### 6. Implementation Steps

1. 在 `review.py` 的 `_enhance_trace_v4_inner` 之后新增：

```python
async def _enhance_with_context(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    extra_sources: Mapping[str, SourceRecord] | None,
    revision_sink: list[dict[str, object]] | None,
) -> MarketTraceResult:
    """两个入口共用的增强调用：强制带上检索证据与回改留痕。

    为什么单独一层：run 和 run_review 曾各自拼 kwargs，run_review 漏传
    extra_sources/revision_sink，导致事件驱动路径的反证看不到 SEARCH_* 证据。
    """
    return await _enhance_trace_v4(
        trace,
        snapshot,
        llm,
        extra_sources=extra_sources,
        revision_sink=revision_sink,
    )
```

2. `run()` 的调用点（约 `review.py:1816-1823`）改为：

```python
if settings.review_v4_enhancement:
    trace = await _enhance_with_context(
        trace,
        snapshot,
        llm,
        extra_sources=search_sources,
        revision_sink=revision_sink,
    )
```

3. `run_review()` 的调用点（约 `review.py:2059-2060`）改为：

```python
if settings.review_v4_enhancement:
    trace = await _enhance_with_context(
        trace,
        snapshot,
        llm,
        extra_sources=search_sources,
        revision_sink=revision_sink,
    )
```

4. 确认 `run_review` 作用域内 `search_sources` / `revision_sink` 已在调用前定义（`review.py:2049-2051`）。

5. 运行目标测试，确认两个测试通过。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_enhancement_entry.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_feature_flag.py tests/unit/test_review_debate_gate.py tests/unit/test_review_local_revision.py tests/unit/test_projection_layer.py -q
.venv/Scripts/python.exe -m pytest tests/integration/test_review_agent.py -q
.venv/Scripts/python.exe -m ruff check src/aistock_agent/agents/workers/review.py tests/unit/test_review_enhancement_entry.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/agents/workers/review.py
```

任何一步失败不得提交。

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_enhancement_entry.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_enhancement_entry.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/integration/test_review_agent.py -q
    result: <pass/fail + counts>
contract_versions: []
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations: []
unresolved_questions: []
```

### 9. Stop Conditions

- `run_review` 作用域内没有 `search_sources` / `revision_sink`，需要改更多代码才能拿到 → 停止，回签发人。
- 发现其他调用点也直调 `_enhance_trace_v4` → 停止并列出，不自行扩大 allowlist。
- 目标测试通过但 `review_v4_enhancement=False` 路径出现行为变化 → 停止。

---

## P0-02 · 子 flag 独立生效（拆 master 依赖）

### 1. Packet Metadata

```yaml
packet_id: P0-RK-02
objective: review 的 A1/P3/C13/stop_check 子 flag 单独打开时也会执行对应节点，不再被 review_v4_enhancement 静默吞掉
owner: platform
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-01 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: fix(review): make enhancement sub-flags independently effective
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_feature_flag.py
  - tests/unit/test_review_local_revision.py
  - tests/unit/test_review_collaboration.py
  - tests/unit/test_projection_layer.py
  - tests/unit/test_method_card_drive.py
  - tests/unit/test_method_card_checks.py
forbidden_paths:
  - src/aistock_agent/research/
  - src/aistock_agent/config.py
  - src/aistock_agent/domain/
  - aistock-app-api/
max_files_changed: 7
```

### 3. Contracts

**Consumes:**
- `settings.review_v4_enhancement / review_local_revision / review_collaboration_enabled / projection_layer_enabled / method_card_drive_enabled`。

**Produces:**
- 内部 `_EnhancementPlan`（frozen dataclass）与 `_enhancement_plan()`；不新增公共 API。

**Invariants:**
- 全 flag 关 → `_enhancement_plan()` 返回 `None`，`_enhance_trace_v4_inner` 原样返回 trace。
- `review_v4_enhancement=True` 时行为与 P0-01 后一致（debate + judgment + risk）。
- 子 flag 单独开 → 对应节点执行；不相关节点不执行。
- 任何组合都不新增 LLM 调用，除非对应节点被授权。

### 4. Required Context

1. `review.py:608-711`（增强链）。
2. `config.py:505-618`（flag 注释与依赖）。
3. `tests/unit/test_review_feature_flag.py`。
4. 审计报告 §12.3（flag 层级陷阱）。

### 5. Failing Test First

**Test file:** `tests/unit/test_review_feature_flag.py`（追加）

```python
from aistock_agent.agents.workers.review import _enhancement_plan

_FLAGS = (
    "review_v4_enhancement",
    "review_local_revision",
    "review_collaboration_enabled",
    "projection_layer_enabled",
    "method_card_drive_enabled",
)


def _all_off(monkeypatch):
    for flag in _FLAGS:
        monkeypatch.setattr(settings, flag, False)


def test_no_flags_means_no_enhancement(monkeypatch):
    _all_off(monkeypatch)
    assert _enhancement_plan() is None


@pytest.mark.parametrize(
    ("flag", "field"),
    [
        ("review_v4_enhancement", "debate"),
        ("review_v4_enhancement", "judgment"),
        ("review_v4_enhancement", "risk_override"),
        ("review_local_revision", "revision"),
        ("review_collaboration_enabled", "collaboration"),
        ("projection_layer_enabled", "projection"),
        ("projection_layer_enabled", "judgment"),
        ("method_card_drive_enabled", "stop_check"),
    ],
)
def test_each_subflag_produces_its_node(monkeypatch, flag, field):
    _all_off(monkeypatch)
    monkeypatch.setattr(settings, flag, True)
    plan = _enhancement_plan()
    assert plan is not None
    assert getattr(plan, field) is True
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_feature_flag.py -q
```

**Expected failure before implementation:** `ImportError: cannot import name '_enhancement_plan'`。

### 6. Implementation Steps

1. 在 `review.py` 增加：

```python
@dataclass(frozen=True)
class _EnhancementPlan:
    debate: bool
    revision: bool
    collaboration: bool
    projection: bool
    stop_check: bool
    risk_override: bool
    judgment: bool


def _enhancement_plan() -> _EnhancementPlan | None:
    """把一组独立子 flag 解析成节点开关；全关返回 None。

    为什么不再用 review_v4_enhancement 单闸：子 flag 写在 inner 里，
    外层只看 master，会导致「打开 A1/P3/C13 但没有任何效果」的静默失效。
    """
    master = settings.review_v4_enhancement
    revision = settings.review_local_revision
    collaboration = settings.review_collaboration_enabled
    projection = settings.projection_layer_enabled
    stop_check = settings.method_card_drive_enabled
    if not (master or revision or collaboration or projection or stop_check):
        return None
    return _EnhancementPlan(
        debate=master,
        revision=revision,
        collaboration=collaboration,
        projection=projection,
        stop_check=stop_check,
        risk_override=master or projection,
        judgment=master or projection,
    )
```

2. `run()` / `run_review()` 的条件从 `if settings.review_v4_enhancement:` 改为：

```python
if _enhancement_plan() is not None:
```

3. `_enhance_trace_v4_inner` 开头：

```python
plan = _enhancement_plan()
if plan is None:
    return trace
```

4. 把内部各节点包进对应条件：

```python
if plan.debate:
    trace = await debate_gate(...)  # 保留现有 card / extra_sources 分支

if plan.revision:
    ... apply_local_revision(...)

if plan.collaboration:
    trace = await _maybe_collaborate(trace, snapshot, llm)

if plan.judgment:
    if plan.projection:
        projector = cast(TraceProjector, get_projector("long_form", llm=llm))
        trace = await projector.apply(build_projection_source(trace, snapshot))
    else:
        trace = await judgment_writer(trace, snapshot, llm)

if plan.stop_check and card is not None:
    stop_check(trace, snapshot, card=card, extra_sources=extra_sources)

if plan.risk_override:
    trace = risk_override(trace)
```

5. 保留末尾 `validate_trace_against_snapshot(...)`；它只在 plan 非 None 时执行。

6. **适配既有 8 个测试（只加 master=true，不改断言）**：这些测试直接调用 `_enhance_trace_v4` / `_enhance_trace_v4_inner` 验证节点顺序，在旧语义下 master 默认 false 也会跑 debate/judgment/risk；新语义要求显式 master。逐个在对应测试开头补：
   ```python
   monkeypatch.setattr(settings, "review_v4_enhancement", True)
   ```
   涉及：
   - `tests/unit/test_review_local_revision.py`：`test_enhance_v4_flag_off_keeps_old_order`、`test_enhance_v4_flag_on_revises_between_debate_and_judgment`、`test_enhance_v4_revision_failure_does_not_block_judgment`
   - `tests/unit/test_review_collaboration.py`：`test_enhance_trace_v4_flag_off_skips_collab`、`test_enhance_trace_v4_flag_on_calls_collab_between`
   - `tests/unit/test_projection_layer.py`：`test_review_uses_judgment_writer_when_flag_off`
   - `tests/unit/test_method_card_drive.py`：`test_enhance_passes_card_to_debate_gate_and_validate`、`test_enhance_does_not_pass_card_when_flag_off`
   - `tests/unit/test_method_card_checks.py`：`test_enhance_trace_does_not_run_stop_check_when_flag_off`
   原测试的其他 flag（local_revision/collab/projection/method_card）与断言保持不变；只把「旧基础链」显式化。

6b. 在 `test_review_feature_flag.py` 追加「单开排他」参数化用例，锁定「子 flag 单独开只开对应节点」：
   ```python
   @pytest.mark.parametrize(
       ("flag", "expected_true"),
       [
           ("review_v4_enhancement", {"debate", "judgment", "risk_override"}),
           ("review_local_revision", {"revision"}),
           ("review_collaboration_enabled", {"collaboration"}),
           ("projection_layer_enabled", {"projection", "judgment", "risk_override"}),
           ("method_card_drive_enabled", {"stop_check"}),
       ],
   )
   def test_single_flag_only_enables_its_nodes(monkeypatch, flag, expected_true):
       _all_off(monkeypatch)
       monkeypatch.setattr(settings, flag, True)
       plan = _enhancement_plan()
       assert plan is not None
       actual = {
           field
           for field in (
               "debate", "revision", "collaboration", "projection",
               "stop_check", "risk_override", "judgment",
           )
           if getattr(plan, field)
       }
       assert actual == expected_true
   ```

7. 运行目标测试；再跑 P0-01 的入口测试与既有增强测试。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_feature_flag.py tests/unit/test_review_enhancement_entry.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_debate_gate.py tests/unit/test_review_local_revision.py tests/unit/test_review_collaboration.py tests/unit/test_projection_layer.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_method_card_drive.py tests/unit/test_method_card_checks.py -q
.venv/Scripts/python.exe -m ruff check src/aistock_agent/agents/workers/review.py tests/unit/test_review_feature_flag.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/agents/workers/review.py
```

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_feature_flag.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_feature_flag.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_debate_gate.py tests/unit/test_review_local_revision.py tests/unit/test_review_collaboration.py tests/unit/test_projection_layer.py -q
    result: <pass/fail + counts>
contract_versions: []
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations:
  - "projection 单独开时 risk_override 也会执行（保守降置信），这是有意的。"
unresolved_questions: []
```

### 9. Stop Conditions

- 任何子 flag 单开导致主链路异常 → 停止，不通过关掉节点来"修"。
- 发现 `_enhance_trace_v4_inner` 之外还有节点读这些 flag → 停止并列出。
- 需要修改 `config.py` 才能实现 → 停止（本 Packet 不新增 flag）。

---

## P0-03 · review 契约适配器

### 1. Packet Metadata

```yaml
packet_id: P0-RK-03
objective: 把 MarketTraceResult + EvidenceLedger 确定性映射为 Hypothesis / EvidenceItem / CausalEdge，供充分性门使用
owner: research-kernel
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-02 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: feat(research): add review contracts adapter for sufficiency gate
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/research/review_sufficiency.py
  - tests/unit/research/test_review_sufficiency.py
forbidden_paths:
  - src/aistock_agent/research/controller/
  - src/aistock_agent/agents/
  - src/aistock_agent/schemas/
  - src/aistock_agent/domain/
max_files_changed: 2
```

### 3. Contracts

**Consumes:**
- `schemas.market_trace.MarketTraceResult` / `MarketTraceSnapshot` / `SourceRecord`（只读）。
- `research.contracts.{Hypothesis, EvidenceItem, CausalEdge}`。
- `research.local_revision.candidate_to_hypothesis / chain_to_edges`（复用，不复制）。
- `research.controller.sufficiency.evaluate_sufficiency / SufficiencyReport / ResearchGap`。

**Produces:**
- `ReviewContractBundle(hypotheses, evidence, edges)`
- `build_review_contracts(trace, snapshot, *, extra_sources=None) -> ReviewContractBundle`
- `evaluate_review_sufficiency(trace, snapshot, *, extra_sources=None) -> SufficiencyReport`
- `high_materiality_gaps(report) -> tuple[ResearchGap, ...]`
- `render_gap_query_block(gaps) -> str`

**Invariants:**
- 同一输入必须逐字节一致（排序固定、无系统时间、无随机）。
- `as_of` / `data_cutoff` 一律取 `snapshot.captured_at`，不读系统时间。
- 证据来源 = `snapshot.sources ∪ extra_sources`；不新增证据、不丢证据。
- 不修改 trace / snapshot。

### 4. Required Context

1. `research/local_revision.py:87-163`（候选/链映射）。
2. `research/contracts/research.py:53-90`（Hypothesis/CausalEdge 字段）。
3. `research/contracts/evidence.py:18-39`（EvidenceItem 字段）。
4. `research/controller/sufficiency.py:86-237`（门禁判据）。
5. `tests/unit/research/test_sufficiency.py`（fixture 风格）。
6. `tests/unit/test_review_validation.py:130-149、212-339`（review fixture）。

### 5. Failing Test First

**Test file:** `tests/unit/research/test_review_sufficiency.py`

```python
"""P0-RK-03：review trace/ledger → 研究契约的确定性映射。"""

from datetime import datetime

from aistock_agent.research.review_sufficiency import (
    build_review_contracts,
    evaluate_review_sufficiency,
    high_materiality_gaps,
    render_gap_query_block,
)
from aistock_agent.schemas.market_trace import SourceRecord
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _extra_source(snapshot) -> SourceRecord:
    return SourceRecord(
        source_id="SEARCH_02_01",
        kind="event_evidence",
        provider="tavily",
        title="央行公开市场净投放",
        content="央行开展逆回购操作，净投放流动性",
        url="https://example.com/omo",
        occurred_at=snapshot.captured_at,
        captured_at=snapshot.captured_at,
        source_level="reporting",
        origin="domestic",
        quality="medium",
    )


def test_maps_candidates_sources_and_edges():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    extra = {"SEARCH_02_01": _extra_source(snapshot)}

    bundle = build_review_contracts(trace, snapshot, extra_sources=extra)

    assert {h.ref for h in bundle.hypotheses} == {
        "global_risk_liquidity:v1",
        "domestic_macro_policy:v1",
    }
    evidence = {item.evidence_id: item for item in bundle.evidence}
    assert "NEWS_001" in evidence
    assert "SEARCH_02_01" in evidence
    assert "domestic_macro_policy:v1" in evidence["NEWS_001"].supports_hypothesis_refs
    assert bundle.edges
    assert all(edge.mechanism for edge in bundle.edges)


def test_mapping_is_deterministic():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    assert build_review_contracts(trace, snapshot) == build_review_contracts(trace, snapshot)


def test_missing_support_creates_high_materiality_gap():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": []})
        if c.id == "domestic_macro_policy"
        else c
        for c in trace.candidates
    ]
    broken = trace.model_copy(update={"candidates": candidates})

    report = evaluate_review_sufficiency(broken, snapshot)
    gaps = high_materiality_gaps(report)

    assert any(g.gap_type == "missing_evidence" for g in gaps)
    block = render_gap_query_block(gaps)
    assert "missing_evidence" in block
    assert "domestic_macro_policy:v1" in block
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/research/test_review_sufficiency.py -q
```

**Expected failure:** `ModuleNotFoundError: No module named 'aistock_agent.research.review_sufficiency'`。

### 6. Implementation Steps

1. 新建 `research/review_sufficiency.py`，定义：

```python
from dataclasses import dataclass
from datetime import datetime
import hashlib

from aistock_agent.research.contracts.evidence import EvidenceItem
from aistock_agent.research.contracts.research import CausalEdge, Hypothesis, ResearchGap
from aistock_agent.research.controller.sufficiency import SufficiencyReport, evaluate_sufficiency
from aistock_agent.research.local_revision import candidate_to_hypothesis, chain_to_edges
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)


@dataclass(frozen=True)
class ReviewContractBundle:
    hypotheses: tuple[Hypothesis, ...]
    evidence: tuple[EvidenceItem, ...]
    edges: tuple[CausalEdge, ...]
```

2. 实现 `build_review_contracts`（**只映射仍可被补证影响的候选**：`supported` / `weak`；`rejected` / `insufficient` 已是否决/无法解释，若计入会让 `alternative` 判据被已排除候选满足，并产生永远补不齐的 `missing_evidence`）：

```python
_LIVE_STATUSES = frozenset({"supported", "weak"})


def _live_candidates(trace: MarketTraceResult) -> list[CandidateExplanation]:
    return [
        candidate
        for candidate in sorted(trace.candidates, key=lambda item: item.id)
        if candidate.status in _LIVE_STATUSES
    ]


def build_review_contracts(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> ReviewContractBundle:
    candidates = _live_candidates(trace)
    hypotheses = tuple(
        candidate_to_hypothesis(c, version=1, confidence=trace.confidence)
        for c in candidates
    )
    edges = tuple(
        edge
        for c in candidates
        for edge in chain_to_edges(
            c,
            version=1,
            confidence=trace.confidence,
            valid_time=snapshot.captured_at,
        )
    )
    sources = {**snapshot.sources, **(extra_sources or {})}
    evidence = tuple(
        _to_evidence_item(
            source_id=source_id,
            source=source,
            candidates=candidates,
            snapshot=snapshot,
        )
        for source_id, source in sorted(sources.items())
    )
    return ReviewContractBundle(hypotheses=hypotheses, evidence=evidence, edges=edges)
```

> 注意：证据仍然全量（`snapshot.sources ∪ extra_sources`，不丢）；只是 hypothesis/edge 与 supports/contradicts 的 ref 限定在 live 候选内。

3. 实现 `_to_evidence_item`：

```python
def _to_evidence_item(
    *,
    source_id: str,
    source: SourceRecord,
    candidates: Sequence[CandidateExplanation],
    snapshot: MarketTraceSnapshot,
) -> EvidenceItem:
    supports: list[str] = []
    contradicts: list[str] = []
    for candidate in candidates:
        ref = f"{candidate.id}:v1"
        if source_id in candidate.supporting_evidence_ids:
            supports.append(ref)
        if source_id in candidate.counter_evidence_ids:
            contradicts.append(ref)
    event_time = source.occurred_at or source.captured_at
    digest = hashlib.sha1(source.content.encode("utf-8")).hexdigest()[:16]
    return EvidenceItem(
        evidence_id=source_id,
        source=source.provider,
        source_type=source.kind,
        event_time=event_time,
        published_at=event_time,
        fetched_at=source.captured_at,
        as_of=snapshot.captured_at,
        evidence_kind="direct" if source.kind == "market_fact" else "indirect",
        supports_hypothesis_refs=supports,
        contradicts_hypothesis_refs=contradicts,
        data_quality=source.quality or "medium",
        time_confidence="high" if source.occurred_at is not None else "medium",
        tool=source.provider,
        response_digest=digest,
        snapshot_id=snapshot.snapshot_id,
    )
```

4. 实现门禁与缺口工具：

```python
def evaluate_review_sufficiency(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> SufficiencyReport:
    bundle = build_review_contracts(trace, snapshot, extra_sources=extra_sources)
    return evaluate_sufficiency(
        run_id=snapshot.snapshot_id,
        issue_id=f"review:{snapshot.trade_date}",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        hypotheses=bundle.hypotheses,
        evidence=bundle.evidence,
        causal_edges=bundle.edges,
    )


def high_materiality_gaps(report: SufficiencyReport) -> tuple[ResearchGap, ...]:
    return tuple(
        gap
        for gap in report.gaps
        if gap.materiality == "high" and gap.status == "open"
    )


def render_gap_query_block(gaps: Sequence[ResearchGap]) -> str:
    lines = ["请只补以下研究缺口，不要重复已有结论："]
    for gap in gaps:
        targets = "、".join(gap.target_hypothesis_refs) or "-"
        lines.append(f"- [{gap.gap_type}] {gap.description}（目标：{targets}）")
    return "\n".join(lines)
```

5. 补 `Mapping` / `Sequence` / `CandidateExplanation` import；确保 `ruff` 无未使用。

6. 运行目标测试。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/research/test_review_sufficiency.py -q
.venv/Scripts/python.exe -m pytest tests/unit/research/test_sufficiency.py tests/unit/test_review_validation.py -q
.venv/Scripts/python.exe -m ruff check src/aistock_agent/research/review_sufficiency.py tests/unit/research/test_review_sufficiency.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/research/review_sufficiency.py
```

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/research/review_sufficiency.py
  - tests/unit/research/test_review_sufficiency.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/research/test_review_sufficiency.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/unit/research/test_sufficiency.py -q
    result: <pass/fail + counts>
contract_versions:
  - research.contracts.Hypothesis@v1
  - research.contracts.EvidenceItem@v1
  - research.contracts.CausalEdge@v1
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations:
  - "required_evidence_types 暂为空：只要求每个候选至少一条支持证据，不按来源类型细分。"
unresolved_questions: []
```

### 9. Stop Conditions

- `candidate_to_hypothesis` / `chain_to_edges` 的实际签名与 Packet 不一致 → 停止。
- 需要修改 `research/controller/sufficiency.py` 才能映射 → 停止（本 Packet 只做适配）。
- 同一输入映射结果不确定（排序/哈希不稳定）→ 停止。

---

## P0-04 · 充分性门 + 定向补证

### 1. Packet Metadata

```yaml
packet_id: P0-RK-04
objective: review 在首次汇总裁决后跑充分性门；有高 materiality 缺口且预算未尽时，定向补证最多 2 轮再重裁决
owner: research-kernel
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-03 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: feat(review): add sufficiency gate and targeted gap search loop
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/research/gap_loop.py
  - src/aistock_agent/research/on_demand_search.py
  - src/aistock_agent/agents/workers/review.py
  - src/aistock_agent/config.py
  - tests/unit/research/test_gap_loop.py
  - tests/unit/test_review_gap_search.py
forbidden_paths:
  - src/aistock_agent/research/controller/
  - src/aistock_agent/projection/
  - src/aistock_agent/domain/
  - src/aistock_agent/schemas/
max_files_changed: 6
```

### 3. Contracts

**Consumes:**
- `research.review_sufficiency.evaluate_review_sufficiency / high_materiality_gaps / render_gap_query_block`。
- `research.on_demand_search.run_research_loop`（新增可选 `ledger` 参数）。
- `review._run_review_research`（新增可选 `human_content` / `ledger` / `budget`）。

**Produces:**
- `research.gap_loop.GapLoopOutcome(trace, ledger, report, rounds)`
- `run_gap_search_loop(...) -> GapLoopOutcome`
- 新配置 `review_sufficiency_gate_enabled: bool = False`。
- 日志事件：`review_sufficiency_gaps`、`review_gap_search_round`、`review_gap_search_done`。

**Invariants:**
- 门禁/补证只在 `review_on_demand_search=True` 且 `review_sufficiency_gate_enabled=True` 时生效；默认关。
- 补证最多 2 轮；每轮检索 ≤2 次、模型回合 ≤3；总次数受 SearchBudget 硬约束。
- 补证只追加账本，不改写冻结快照 sources。
- 账本 append-only：失败时保留补证前 **trace**；账本允许保留已追加的补证条目（审计超集），不截断。
- 首轮 A2 零入账时，若门控开启仍要跑充分性门（空账本 + 快照证据），不能提前返回。
- 任何一步失败 → 保留已有 trace/ledger，不阻断主链路。

### 4. Required Context

1. `research/on_demand_search.py:801-894`（研究循环）。
2. `agents/workers/review.py:367-526`（研究 → 汇总裁决）。
3. `research/review_sufficiency.py`（P0-03 产物）。
4. `research/controller/sufficiency.py:86-237`。
5. `config.py:510-525`（A2 flag 区）。
6. `tests/unit/test_review_on_demand_search.py`（fake LLM/工具风格）。

### 5. Failing Test First

**Test file:** `tests/unit/research/test_gap_loop.py`

```python
"""P0-RK-04：充分性门 → 定向补证 → 重裁决的纯编排。"""

from datetime import datetime

import pytest

from aistock_agent.research.contracts.research import ResearchGap
from aistock_agent.research.controller.sufficiency import SufficiencyReport, SufficiencyScores
from aistock_agent.research.gap_loop import run_gap_search_loop

AS_OF = datetime.fromisoformat("2026-11-26T10:00:00+08:00")


def _report(*gaps: ResearchGap, passed: bool = False) -> SufficiencyReport:
    return SufficiencyReport(
        run_id="run-1",
        issue_id="review:2026-11-26",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        passed=passed,
        gaps=list(gaps),
        scores=SufficiencyScores(
            evidence_coverage=1.0,
            time_order=1.0,
            mechanism=1.0,
            magnitude=1.0,
            alternative=1.0,
            invalidator=1.0,
        ),
        unsupported_edge_ratio=0.0,
    )


def _gap() -> ResearchGap:
    return ResearchGap(
        gap_id="gap_missing_evidence_000",
        run_id="run-1",
        issue_id="review:2026-11-26",
        gap_type="missing_evidence",
        description="missing_evidence:domestic_macro_policy:v1",
        target_hypothesis_refs=["domestic_macro_policy:v1"],
        materiality="high",
        status="open",
    )


@pytest.mark.asyncio
async def test_runs_one_gap_round_then_passes():
    reports = [_report(_gap()), _report(passed=True)]
    calls: list[tuple[str, object]] = []

    async def research_round(block, ledger):
        calls.append(("research", block))
        return "补证小结", ledger

    async def synthesize(memo, ledger):
        calls.append(("synthesize", memo))
        return object()

    async def evaluate(trace, ledger):
        return reports.pop(0)

    outcome = await run_gap_search_loop(
        trace=object(),
        ledger=object(),
        evaluate=evaluate,
        research_round=research_round,
        synthesize=synthesize,
        max_rounds=2,
    )

    assert outcome.rounds == 1
    assert [kind for kind, _ in calls] == ["research", "synthesize"]
    assert "missing_evidence" in calls[0][1]


@pytest.mark.asyncio
async def test_no_gap_means_no_search():
    async def research_round(block, ledger):
        raise AssertionError("should not search")

    async def synthesize(memo, ledger):
        raise AssertionError("should not synthesize")

    outcome = await run_gap_search_loop(
        trace=object(),
        ledger=object(),
        evaluate=lambda trace, ledger: _report(passed=True),
        research_round=research_round,
        synthesize=synthesize,
        max_rounds=2,
    )

    assert outcome.rounds == 0
```

**Test file:** `tests/unit/test_review_gap_search.py`

```python
"""P0-RK-04：review 门控接线 —— 两个 flag 都开才进入 gap loop。"""

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings


def test_gate_helper_requires_both_flags(monkeypatch):
    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", True)

    assert review_module._sufficiency_gate_enabled() is True


def test_gap_loop_disabled_when_a2_off(monkeypatch):
    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", True)
    assert review_module._sufficiency_gate_enabled() is False
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/research/test_gap_loop.py tests/unit/test_review_gap_search.py -q
```

**Expected failure:** `ModuleNotFoundError: No module named 'aistock_agent.research.gap_loop'`；`_sufficiency_gate_enabled` 不存在。

### 6. Implementation Steps

1. `config.py` 在 `review_on_demand_search` 后新增：

```python
    # 充分性门 + 定向补证（P0-RK-04）：默认 False，A2 先影子/灰度观察后再开。
    review_sufficiency_gate_enabled: bool = False
```

2. `on_demand_search.run_research_loop` 增加可选 `ledger` 参数（默认 None）：

```python
async def run_research_loop(
    llm: object,
    *,
    tools: list[BaseTool],
    system_prompt: str,
    human_content: str,
    as_of: datetime,
    structured_searches: dict[str, StructuredSearch] | None = None,
    side_tools: Sequence[BaseTool] | None = None,
    budget: SearchBudget | None = None,
    ledger: EvidenceLedger | None = None,
) -> tuple[str, EvidenceLedger]:
```

并把函数体内 `ledger = EvidenceLedger(as_of)` 改为（**不要用 `ledger or ...`**：空账本必须能复用，未来加 `__len__` 时 `or` 会静默新建）：

```python
    if ledger is None:
        ledger = EvidenceLedger(as_of)
```

3. 新建 `research/gap_loop.py`，先导入：
   - `from aistock_agent.research.on_demand_search import EvidenceLedger`
   - `from aistock_agent.research.review_sufficiency import high_materiality_gaps, render_gap_query_block`
   - `from aistock_agent.schemas.market_trace import MarketTraceResult`
   - `from aistock_agent.research.controller.sufficiency import SufficiencyReport`

   然后定义：

```python
@dataclass(frozen=True)
class GapLoopOutcome:
    trace: MarketTraceResult
    ledger: EvidenceLedger
    report: SufficiencyReport
    rounds: int


async def run_gap_search_loop(
    *,
    trace: MarketTraceResult,
    ledger: EvidenceLedger,
    evaluate: Callable[[MarketTraceResult, EvidenceLedger], SufficiencyReport],
    research_round: Callable[[str, EvidenceLedger], Awaitable[tuple[str, EvidenceLedger]]],
    synthesize: Callable[[str, EvidenceLedger], Awaitable[MarketTraceResult]],
    max_rounds: int = 2,
) -> GapLoopOutcome:
    report = evaluate(trace, ledger)
    rounds = 0
    for _ in range(max_rounds):
        gaps = high_materiality_gaps(report)
        if not gaps:
            break
        block = render_gap_query_block(gaps[:3])
        memo, ledger = await research_round(block, ledger)
        trace = await synthesize(memo, ledger)
        report = evaluate(trace, ledger)
        rounds += 1
    return GapLoopOutcome(trace=trace, ledger=ledger, report=report, rounds=rounds)
```

4. `review.py` 增加门控 helper：

```python
def _sufficiency_gate_enabled() -> bool:
    return (
        settings.review_on_demand_search
        and settings.review_sufficiency_gate_enabled
    )
```

5. `_run_review_research` 增加可选参数，并在 `run_research_loop` 调用处透传：

```python
async def _run_review_research(
    llm: object,
    snapshot: MarketTraceSnapshot,
    *,
    human_content: str | None = None,
    ledger: EvidenceLedger | None = None,
    budget: SearchBudget | None = None,
) -> tuple[str, EvidenceLedger]:
    ...
    return await run_research_loop(
        llm,
        tools=tools,
        system_prompt=_with_method_section(REVIEW_RESEARCH_PROMPT),
        human_content=human_content or json.dumps(
            snapshot.research_view(), ensure_ascii=False, indent=2
        ),
        side_tools=[read_source],
        as_of=snapshot.captured_at,
        structured_searches={...},
        ledger=ledger,
        budget=budget,
    )
```

6. 在 `_generate_trace_entry_inner` 首次 synthesis 之后接入（同时把 `SearchBudget` 加进 `review.py` 顶部 `from aistock_agent.research.on_demand_search import ...`）：
   - 先抽一个 `_build_synthesis_messages(memo, ledger, fallback)` helper，首轮与补证轮共用，避免 `REVIEW_SYNTHESIS_MEMO_TEMPLATE.format(...)` 逐字重复。
   - 首轮 A2 零入账时：若 `_sufficiency_gate_enabled()` 为 False，保持旧行为返回 `(trace, None)`；若为 True，则用**空账本**继续进入门控（不要提前返回）。

```python
    trace = await _generate(synthesis_messages, extra_sources=search_sources)

    if _sufficiency_gate_enabled():
        assert ledger is not None  # A2 分支已保证；显式收窄供类型检查
        from aistock_agent.research.gap_loop import run_gap_search_loop
        from aistock_agent.research.review_sufficiency import (
            evaluate_review_sufficiency,
        )

        def _evaluate(t, l):
            return evaluate_review_sufficiency(
                t, snapshot, extra_sources=l.to_source_records()
            )

        async def _research_round(block: str, current_ledger: EvidenceLedger):
            # 关键：缺口块不能替换冻结快照——REVIEW_RESEARCH_PROMPT 要求模型基于
            # 快照事实与 sources 索引工作。这里把「本轮预算 + 缺口 + 快照」一起给。
            snapshot_view = json.dumps(
                snapshot.research_view(), ensure_ascii=False, indent=2
            )
            human = (
                "【本轮预算】最多 2 次检索，超出会被硬终止。\n\n"
                f"{block}\n\n【冻结快照事实（只读）】\n{snapshot_view}"
            )
            with phase_scope("research"):
                return await _run_review_research(
                    llm,
                    snapshot,
                    human_content=human,
                    ledger=current_ledger,
                    budget=SearchBudget(max_searches=2, max_rounds=3),
                )

        async def _synthesize(memo: str, current: EvidenceLedger):
            messages = [
                *synthesis_messages,
                HumanMessage(
                    content=REVIEW_SYNTHESIS_MEMO_TEMPLATE.format(
                        search_count=len(current.entries),
                        memo=memo or "（补证阶段未产出小结）",
                        ledger=current.to_prompt_text(),
                        search_sources=current.to_prompt_registry(),
                    )
                ),
            ]
            return await _generate(
                messages,
                extra_sources=cast(dict[str, SourceRecord], current.to_source_records()),
            )

        outcome = await run_gap_search_loop(
            trace=trace,
            ledger=ledger,
            evaluate=_evaluate,
            research_round=_research_round,
            synthesize=_synthesize,
            # 不重复写 2：默认值就是 MAX_GAP_ROUNDS
        )
        trace, ledger = outcome.trace, outcome.ledger
        logger.info(
            "review_gap_search_done",
            rounds=outcome.rounds,
            gaps=len(outcome.report.gaps),
            passed=outcome.report.passed,
        )
```

7. 测试还必须覆盖：
   - review 连线：两个 flag 开时 `run_gap_search_loop` 被调用，返回值被回写；它抛异常时返回补证前 trace（账本允许 append-only 超集）。
   - 首轮零入账 + 门控开：仍调用门控（空账本），不提前返回。
   - gap_loop 不变量：`max_rounds=5` 仍只跑 2 轮；`materiality=low` 不触发；超过 3 条缺口只渲染 3 条。
   - 删除 `inspect.isawaitable` 兼容层：`evaluate` 固定同步，测试改用同步 lambda，减少无必要分支。

8. 运行目标测试；再跑 A2 既有测试，确认 `ledger` 默认 None 时行为不变。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/research/test_gap_loop.py tests/unit/test_review_gap_search.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_on_demand_search.py tests/unit/research/test_review_sufficiency.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_feature_flag.py tests/unit/test_review_enhancement_entry.py -q
.venv/Scripts/python.exe -m ruff check src/aistock_agent/research/gap_loop.py src/aistock_agent/research/on_demand_search.py src/aistock_agent/agents/workers/review.py src/aistock_agent/config.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/research/gap_loop.py src/aistock_agent/research/on_demand_search.py src/aistock_agent/agents/workers/review.py
```

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/research/gap_loop.py
  - src/aistock_agent/research/on_demand_search.py
  - src/aistock_agent/agents/workers/review.py
  - src/aistock_agent/config.py
  - tests/unit/research/test_gap_loop.py
  - tests/unit/test_review_gap_search.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/research/test_gap_loop.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_on_demand_search.py -q
    result: <pass/fail + counts>
contract_versions:
  - research.review_sufficiency.SufficiencyReport@v1
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations:
  - "补证轮次上限 2、每轮检索 2 次是 P0 保守值；真实 token/延迟数据出来后再调。"
  - "缺口 query 直接复用 gap.description 的关键词文本，未做额外的 query 改写。"
unresolved_questions: []
```

### 9. Stop Conditions

- 首次 synthesis 不在 `_generate_trace_entry_inner` 内，或 `synthesis_messages` 结构不匹配 → 停止。
- `run_research_loop` 新增 `ledger` 参数导致既有测试失败且无法兼容 → 停止。
- 需要修改 `MarketTraceResult` schema 或 `sufficiency` 判据 → 停止。
- 发现补证会改写 `snapshot.sources` → 停止。

---

## P0-05 · 真·单写者（移位 + 裁决扩权）

### 1. Packet Metadata

```yaml
packet_id: P0-RK-05
objective: 单写者实现移回 research 层，并能裁决主因/备选/候选状态/置信，而不只是写叙事
owner: research-kernel
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-04 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: feat(research): make judgment_writer a real single-writer adjudicator
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/research/judgment_writer.py
  - src/aistock_agent/projection/long_form.py
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_judgment_writer.py
  - tests/unit/test_projection_layer.py
  - tests/unit/test_projection_forms.py
forbidden_paths:
  - src/aistock_agent/schemas/
  - src/aistock_agent/research/collaboration/
  - src/aistock_agent/domain/
max_files_changed: 6
```

### 3. Contracts

**Consumes:**
- `MarketTraceResult`（候选/主链/置信/叙事字段）。
- `MarketTraceSnapshot`（只读）。
- 既有 LLM `ainvoke`（无新依赖）。

**Produces:**
- `research.judgment_writer.generate_adjudication_fields(...) -> dict[str, object]`
- `research.judgment_writer.apply_adjudication_fields(...) -> MarketTraceResult`
- `research.judgment_writer.judgment_writer(...)`（兼容入口，行为扩展）
- `projection.long_form.LongFormProjector`（薄化，委托 research）

**Invariants:**
- 单写者只能引用现有 candidate id；不得新增 candidate/evidence。
- `confirmed` 必须恰好一个 supported，且 `primary_chain_id` 指向它。
- `hypothesis` / `insufficient` 的 `primary_chain_id` 必须为 None。
- `alternative_chain_id` 必须是现有候选且不等于 primary。
- 任一裁决字段非法 → 整次裁决回滚，trace 保持原样。
- review 层安全网：增强链开始前 deep copy 原 trace；增强末尾 `validate_trace_against_snapshot` 抛 `ValueError` 时返回 deep copy 原 trace，绝不让「schema 合法但语义校验失败」的裁决 trace 逃逸。
- `insufficient` 裁决要求所有候选降为 `insufficient` / `rejected`（与 `validate_trace_against_snapshot` 一致），否则整份回滚。
- `research/judgment_writer.py` 不得 import `projection`（用 `rg` 验证）。

### 4. Required Context

1. `projection/long_form.py:24-166`（现有 prompt/生成/应用）。
2. `research/judgment_writer.py`（兼容入口）。
3. `schemas/market_trace.py:204-229`（MarketTraceResult 字段）。
4. `review.py:1193-1206` + `validate_trace_against_snapshot`（裁决后的校验）。
5. `tests/unit/test_review_judgment_writer.py`。
6. 审计报告 §11 第 2/12/17 条。

### 5. Failing Test First

**Test file:** `tests/unit/test_review_judgment_writer.py`（追加）

```python
@pytest.mark.asyncio
async def test_judgment_writer_can_adjudicate_primary_and_status():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    # 构造两个 supported 候选，让单写者需要二选一
    candidates = [
        c.model_copy(update={"status": "supported"})
        if c.id == "global_risk_liquidity"
        else c.model_copy(update={"status": "weak"})
        if c.id == "domestic_macro_policy"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(
        update={
            "candidates": candidates,
            "primary_chain_id": "domestic_macro_policy",
            "alternative_chain_id": "global_risk_liquidity",
        }
    )
    llm = _FakeLLM(
        {
            "attribution_status": "confirmed",
            "primary_chain_id": "global_risk_liquidity",
            "alternative_chain_id": "domestic_macro_policy",
            "confidence": "medium",
            "candidate_statuses": {
                "global_risk_liquidity": "supported",
                "domestic_macro_policy": "weak",
            },
            "attribution_summary": "全球流动性改善是主因",
        }
    )

    out = await judgment_writer(trace, snapshot, llm)

    assert out.primary_chain_id == "global_risk_liquidity"
    assert out.alternative_chain_id == "domestic_macro_policy"
    assert out.confidence == "medium"
    assert {c.id: c.status for c in out.candidates}["global_risk_liquidity"] == "supported"
    assert {c.id: c.status for c in out.candidates}["domestic_macro_policy"] == "weak"


@pytest.mark.asyncio
async def test_judgment_writer_rejects_unknown_candidate_without_mutation():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()
    llm = _FakeLLM(
        {
            "attribution_status": "confirmed",
            "primary_chain_id": "not_a_candidate",
            "attribution_summary": "不应生效",
        }
    )

    out = await judgment_writer(trace, snapshot, llm)

    assert out.model_dump() == before
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_judgment_writer.py -q
```

**Expected failure:** 新字段未生效（`primary_chain_id` 仍是 domestic；非法 id 仍写 summary）。

### 6. Implementation Steps

1. 把 `projection/long_form.py` 中的以下内容整体移到 `research/judgment_writer.py`：
   - `_JUDGMENT_WRITER_PROMPT`
   - `_as_str_list`
   - `_clip_summary`
   - `generate_narrative_fields` → 改名 `generate_adjudication_fields`
   - `apply_narrative_fields` → 改名 `apply_adjudication_fields`
   - `render_long_form_narrative`
2. `research/judgment_writer.py` 顶部只 import：
   - `json`, `hashlib`（如需）
   - `langchain_core.messages.{SystemMessage, HumanMessage}`
   - `aistock_agent.research.parse_llm_json`
   - `aistock_agent.research.token_meter.meter_kwargs`
   - `aistock_agent.schemas.market_trace.{MarketTraceResult, MarketTraceSnapshot}`
   - **不得 import `aistock_agent.projection`**。
3. Prompt 的 JSON 输出增加：

```text
{
  "attribution_status": "confirmed|hypothesis|insufficient",
  "primary_chain_id": "候选 id 或 null",
  "alternative_chain_id": "候选 id 或 null",
  "confidence": "high|medium|low",
  "candidate_statuses": {"候选 id": "supported|weak|rejected|insufficient"},
  "attribution_summary": "...",
  "scenarios": [...],
  "invalidation_conditions": [...],
  "observation_items": [...]
}
```

硬约束写进 prompt：
- 只能引用输入 `candidates` 中已存在的 id；
- `confirmed` → 恰好一个 supported，且 primary 指向它；
- `hypothesis`/`insufficient` → primary 必须 null；
- `alternative` 不得等于 primary；
- 不得新增证据或候选。

4. 实现 `_validate_adjudication(trace, parsed) -> tuple[bool, dict]`：
   - 检查 status 合法；
   - 检查 candidate_statuses 的 key 都在 trace.candidates；
   - 计算应用后的 candidate status；
   - 按上述 invariants 校验；
   - 任一失败返回 `(False, {})`。
5. `apply_adjudication_fields` 先深拷贝 trace，校验通过后再逐字段写；校验失败返回原 trace（不 mutate）。
6. `projection/long_form.py` 改为：
   - `from aistock_agent.research.judgment_writer import render_long_form_narrative, _as_str_list`；
   - `LongFormProjector.apply` 调 `render_long_form_narrative`；
   - `render` 保留现有模板逻辑（用 `_as_str_list` + `_pick_list`）；
   - 删除本地 prompt/generation/apply 函数。
7. review 层安全网（P0-05 扩权必需）：
   - `_enhance_trace_v4_inner` 开头 `original_trace = trace.model_copy(deep=True)`；
   - 末尾 `validate_trace_against_snapshot(...)` 单独捕获 `ValueError`，log `review_v4_enhancement_validation_failed` 并 `return original_trace`；
   - 其他异常保持现有 `return trace` 语义（避免改变既有 debate 失败测试的身份断言）。
8. `_apply_adjudication` 的 `insufficient` 分支加严：所有候选必须为 `insufficient` / `rejected`，否则返回 None。
9. 深拷贝候选：先 `updated = trace.model_copy(deep=True)`，再在 `updated.candidates` 上逐项 `model_copy(update=..., deep=True)`；确保 `out.candidates[i] is not trace.candidates[i]`。
10. Prompt 与校验对齐：confirmed 的 alternative 只能是 weak；insufficient 要求所有候选降级；输出示例展示多个候选的 `candidate_statuses`。
11. 测试补充：hypothesis 降档、insufficient+weak 拒绝、候选不与入参共享、review 层校验失败回滚到原 trace（在 `tests/unit/test_review_judgment_writer.py` 中调用 `_enhance_trace_v4_inner`，fake judgment 造非法状态，断言返回原 trace）。
12. 运行目标测试 + 投影测试。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_judgment_writer.py tests/unit/test_projection_layer.py tests/unit/test_projection_forms.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_debate_gate.py tests/unit/test_review_local_revision.py tests/unit/test_collaboration_executor.py -q
rg -n "projection" src/aistock_agent/research/judgment_writer.py
# 期望：无输出（research 不再依赖 projection）
rg -n "from aistock_agent.research.judgment_writer" src/aistock_agent/projection/long_form.py
# 期望：有输出（projection 单向依赖 research）
.venv/Scripts/python.exe -m ruff check src/aistock_agent/research/judgment_writer.py src/aistock_agent/projection/long_form.py tests/unit/test_review_judgment_writer.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/research/judgment_writer.py src/aistock_agent/projection/long_form.py
```

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/research/judgment_writer.py
  - src/aistock_agent/projection/long_form.py
  - tests/unit/test_review_judgment_writer.py
  - tests/unit/test_projection_layer.py
  - tests/unit/test_projection_forms.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_judgment_writer.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_projection_layer.py tests/unit/test_projection_forms.py -q
    result: <pass/fail + counts>
contract_versions:
  - MarketTraceResult.schema_version=1.1
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations:
  - "裁决失败整次回滚：summary/scenarios 也不会写入（避免叙事与主因自相矛盾）。"
  - "候选状态只允许四种既有 Literal，不新增状态。"
unresolved_questions: []
```

### 9. Stop Conditions

- 需要修改 `MarketTraceResult` 字段或 `CandidateExplanation.status` 枚举 → 停止。
- `apply_adjudication_fields` 无法在不 import `agents` 的情况下完成校验 → 停止（校验必须留在 research 内）。
- 投影测试要求保留本地 `render_long_form_narrative` 符号 → 停止并报告，不擅自加兼容层。
- 发现 `research/judgment_writer` 仍被 `projection` 反向依赖形成环 → 停止。

---

## P0-06 · 研究影子模式（只产账本，不改输出）

### 1. Packet Metadata

```yaml
packet_id: P0-RK-06
objective: 生产可先跑研究循环并记录证据账本，但输出仍走基础单次链，用于零行为变化的观察期
owner: platform
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-05 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: feat(review): add research shadow mode for zero-behavior observation
```

### 2. Scope Lock

```yaml
allowed_files:
  - src/aistock_agent/config.py
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_research_shadow.py
forbidden_paths:
  - src/aistock_agent/research/
  - src/aistock_agent/projection/
  - src/aistock_agent/domain/
max_files_changed: 3
```

### 3. Contracts

**Consumes:**
- `review._run_review_research`、`_generate_trace_entry_inner`。

**Produces:**
- 新配置 `review_research_shadow: bool = False`。
- 日志事件 `review_research_shadow`（searches / entries / citable_sources）。

**Invariants:**
- `review_on_demand_search=True` 时影子 flag 不改变行为（A2 优先）。
- 影子模式必须仍返回 `EvidenceLedger`（供 C7 FACT 落盘与审计）。
- 影子模式的输出必须与 `review_on_demand_search=False` 时逐字节一致（同一 base synthesis）。
- 研究循环异常 → 回退基础链，不阻断。

### 4. Required Context

1. `review.py:441-526`（`_generate_trace_entry_inner`）。
2. `review.py:367-424`（`_run_review_research`）。
3. `config.py:510-525`。
4. `tests/unit/test_review_on_demand_search.py`（fake LLM/ledger）。

### 5. Failing Test First

**Test file:** `tests/unit/test_review_research_shadow.py`

```python
"""P0-RK-06：影子模式跑研究但输出仍走基础单次链。"""

from datetime import UTC, datetime

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.on_demand_search import EvidenceLedger
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


@pytest.mark.asyncio
async def test_shadow_runs_research_but_uses_base_synthesis(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC))
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        raw_text="降准落地（2026-07-17）\n正文\n来源: https://example.com/a",
    )
    captured_messages = []

    async def fake_research(llm, snapshot, **kwargs):  # noqa: ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, **kwargs):  # noqa: ARG001
        captured_messages.append(list(messages))
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(None, snapshot)

    assert out_trace is trace
    assert out_ledger is ledger
    # 影子模式只发 system+human 两条消息，不拼接研究小结
    assert len(captured_messages) == 1
    assert len(captured_messages[0]) == 2
```

**Run:**

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_research_shadow.py -q
```

**Expected failure:** `review_research_shadow` 属性不存在 / 研究未运行。

### 6. Implementation Steps

1. `config.py` 在 `review_on_demand_search` 后新增：

```python
    # 研究影子模式（P0-RK-06）：只跑研究循环 + 落账本/日志，输出仍走基础单次链。
    # 用于生产观察检索质量与 token，不改变用户可见结论。A2 完整开关优先于本开关。
    review_research_shadow: bool = False
```

2. `_generate_trace_entry_inner` 的研究触发条件改为：

```python
    research_enabled = (
        settings.review_on_demand_search or settings.review_research_shadow
    )
    if not research_enabled:
        with phase_scope("synthesis"):
            return await _generate(messages), None
```

3. 研究完成且 ledger 非空后，新增影子分支：

```python
    if settings.review_research_shadow and not settings.review_on_demand_search:
        logger.info(
            "review_research_shadow",
            searches=len(ledger.entries),
            citable_sources=len(ledger.to_source_records()),
        )
        with phase_scope("synthesis"):
            return await _generate(messages), ledger
```

4. 保留原有 A2 分支（`review_on_demand_search=True` 时走 memo 汇总裁决）。

5. 运行目标测试；再跑 A2 既有测试。

### 7. Verification

```text
.venv/Scripts/python.exe -m pytest tests/unit/test_review_research_shadow.py -q
.venv/Scripts/python.exe -m pytest tests/unit/test_review_on_demand_search.py tests/unit/test_fact_ledger_archive.py -q
.venv/Scripts/python.exe -m ruff check src/aistock_agent/agents/workers/review.py src/aistock_agent/config.py tests/unit/test_review_research_shadow.py
.venv/Scripts/python.exe -m mypy --no-incremental src/aistock_agent/agents/workers/review.py
```

### 8. Completion Evidence

```yaml
changed_files:
  - src/aistock_agent/config.py
  - src/aistock_agent/agents/workers/review.py
  - tests/unit/test_review_research_shadow.py
tests:
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_research_shadow.py -q
    result: <pass/fail + counts>
  - command: .venv/Scripts/python.exe -m pytest tests/unit/test_review_on_demand_search.py -q
    result: <pass/fail + counts>
contract_versions: []
fixture_or_snapshot_sha: not-applicable
generated_artifacts: []
known_limitations:
  - "影子模式仍消耗真实检索/LLM token，只是不改输出；观察期要配合 review_token_budget 观测。"
unresolved_questions: []
```

### 9. Stop Conditions

- 影子模式输出与基础链不是同一 `_generate(messages)` 调用路径 → 停止。
- `_run_review_research` 副作用会改写 snapshot → 停止。
- 需要把 `review_research_shadow` 做成默认开 → 停止（默认必须 False）。

---

## P0-07 · 灰度验收 Runbook（无代码）

### 1. Packet Metadata

```yaml
packet_id: P0-RK-07
objective: 用冻结案例门控 + 生产影子观察，按顺序开启 review 研究闭环；任何一步退化可回滚
owner: platform
prerequisite_repo: aistock-agent-py
prerequisite_commit: <P0-06 完成后的 commit>
feature_id: review-research-loop
expected_commit_message: docs(review): add P0 research loop rollout runbook
```

### 2. Scope Lock

```yaml
allowed_files:
  - docs/superpowers/specs/2026-11-30-p0-review-rollout-runbook.md
forbidden_paths:
  - src/
  - tests/
  - aistock-app-api/
max_files_changed: 1
```

### 3. 前置条件

- 服务器环境（或隔离沙盒）已配置 Node internal API、Redis、LLM key。
- `data/cases/review/` 至少 3 个冻结案例，且有标准答案（`iterate` 产片通过）。
- `prediction_validate` 正常在跑（离线基线不退化）。
- `review_v4_enhancement / review_on_demand_search / review_sufficiency_gate_enabled / review_local_revision / projection_layer_enabled / method_card_drive_enabled` 全部为 False（基线）。

### 4. 产片与门控命令

```text
# 1) 产片（review 历史回补；按需改日期）
.venv/Scripts/python.exe scripts/build_iterate_cases.py --agent review --date 2026-11-25

# 2) 列出现有 case id
.venv/Scripts/python.exe -c "from aistock_agent.iterate.case_builder import list_cases, get_data_dir; print(get_data_dir()); print(list_cases())"

# 3) 逐个 flag 跑两臂门控（flag 关 vs 开）
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_on_demand_search --case-ids <case_a,case_b,case_c>
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_sufficiency_gate_enabled --case-ids <...>
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_v4_enhancement --case-ids <...>
.venv/Scripts/python.exe -m aistock_agent.iterate.flag_gate gate --agent review --flag review_local_revision --case-ids <...>
```

退出码：`0` 可开；`1` 退化（不放行）；`2` 未跑成（fail-closed）。

### 5. 开启顺序

| 阶段 | 动作 | 观察 | 回滚 |
|---|---|---|---|
| S0 | `review_research_shadow=true`（A2 保持 false） | `review_research_shadow` 日志的 searches/entries；`review_tokens` 基线 | shadow=false |
| S1 | `review_on_demand_search=true`，shadow=false | `review_on_demand_search_applied`、`attribution_status`、引用来源数 | on_demand=false |
| S2 | `review_sufficiency_gate_enabled=true` | `review_gap_search_done` 的 rounds/gaps/passed；token/延迟 | gate=false |
| S3 | `review_v4_enhancement=true` | `debate_gate_counter_evidence`、`review_local_revision_*`、`review_tokens` | enhancement=false |
| S4 | `review_local_revision=true` | `review_local_revision_applied/rolled_back`、振荡 | local_revision=false |
| S5 | `review_sufficiency_gate_enabled` + `review_v4_enhancement` 同开 | 全链 token/延迟/质量 | 任一 false |
| S6 | 评估 `review_collaboration_enabled`（最后） | tier 2/3 频次、`collaboration_*` 失败、成本 | collaboration=false |

**纪律：**
- 每次只开一个 flag；至少观察 3 个交易日再进下一阶段。
- S3 之前必须确认 S1/S2 的 `flag_gate` 退出码为 0。
- `projection_layer_enabled` 行为等价，不单独作为灰度阶段；如开，跟随 S3。

### 6. 观察指标

- **行为**：`attribution_status` 分布（confirmed/hypothesis/insufficient）；`unresolved_questions` 是否下降；引用证据数是否上升。
- **研究质量**：`review_gap_search_done` 的 `passed` 比例；补证轮次分布；补证是否真正改判（对比首轮 trace）。
- **成本**：`review_tokens` 的 total/phases；单 run P50/P95；检索次数。
- **稳定性**：`review_v4_enhancement_failed`、`review_local_revision_failed`、`collaboration_*_failed` 计数。
- **下游**：`prediction_done` 状态分布；16:00 验证是否仍正常。

### 7. 回滚

```text
# 任一步退化：立即关对应 flag，保留 shadow/账本用于复盘
REVIEW_SUFFICIENCY_GATE_ENABLED=false
REVIEW_V4_ENHANCEMENT=false
REVIEW_LOCAL_REVISION=false
REVIEW_COLLABORATION_ENABLED=false
REVIEW_ON_DEMAND_SEARCH=false
REVIEW_RESEARCH_SHADOW=false
```

回滚后必须确认：
- `review_done` 仍正常发布；
- `prediction_done` 仍正常落库；
- 次日 review 产出仍可读回。

### 8. Completion Evidence

```yaml
runbook_path: docs/superpowers/specs/2026-11-30-p0-review-rollout-runbook.md
cases_used: [<case_id>...]
gates:
  - flag: review_on_demand_search
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<...>
  - flag: review_sufficiency_gate_enabled
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<...>
  - flag: review_v4_enhancement
    exit_code: <0|1|2>
    evidence_path: data/flag_gates/<...>
observations:
  shadow_days: <n>
  token_p50_p95: <values>
  degraded_events: <counts>
rollback_rehearsed: <true|false>
known_limitations: []
unresolved_questions: []
```

### 9. Stop Conditions

- `flag_gate` 退出码 2（未跑成）→ 停止，不开启。
- 任一 gate 退出码 1（退化）→ 停止，先归因。
- 生产出现 `review_v4_enhancement_failed` 持续上升 → 立即回滚并停止。
- 服务器实际 env 与仓库配置不一致（例如研究 flag 已被外部打开）→ 停止，先对齐配置。

---

## 附录 A · P0 Definition of Done

- [ ] P0-01：`run_review` 不再丢 `extra_sources` / `revision_sink`，有测试锁死。
- [ ] P0-02：每个子 flag 单独打开都有对应节点执行，有组合测试。
- [ ] P0-03：trace+ledger → contracts 映射确定、可测、不读系统时间。
- [ ] P0-04：充分性门 + 定向补证 ≤2 轮，有纯编排测试与接线测试。
- [ ] P0-05：单写者能改主因/候选状态/置信，非法输入整次回滚；research 不再 import projection。
- [ ] P0-06：影子模式只产账本不改输出，有逐消息断言。
- [ ] P0-07：至少 3 个冻结案例的 flag_gate 证据；影子观察与回滚演练完成。
- [ ] 全量相关测试 + ruff + mypy 通过；无 skip/xfail 新增。
- [ ] 生产观察指标达到预期后再进入 P1（morning A2 / 投影消费者 / iterate 影子）。

## 附录 B · 与审计报告的对应

| 审计报告章节 | Packet |
|---|---|
| §11 第 17 条（run/run_review 不一致） | P0-01 |
| §12.3 flag 层级陷阱 | P0-02 |
| §14.2 问题 5（充分性） | P0-03 / P0-04 |
| §14.2 问题 5（单写者） | P0-05 |
| §14.3 P0-5（shadow → gate → enable） | P0-06 / P0-07 |
| §14.4 最小闭环 | P0-01 ~ P0-06 |
