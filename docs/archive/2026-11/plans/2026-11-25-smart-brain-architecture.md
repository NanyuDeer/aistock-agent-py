# 智慧大脑架构改造（第一期：骨架 + 样板链）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 `aistock-agent-py` 内落地智慧大脑骨架（独立 `BrainState` + 8 通道 + 研判契约 + 单一入口 `run_orchestrator`），并跑通一条「市场研判」样板链（感知 → 研究 → 多空 → 冲突 → 研判 → 落账 → 简报）。

**Architecture:** 新建 `graph/brain/` 独立主图，与旧 `graph/builder.py`（supervisor 单 agent 图）完全隔离、互不 import；研判结论统一走 `schemas/judgment.py` 契约，落账复用 `prediction_records.prediction` JSONB（零迁移）；其他功能负责人通过 `register_subgraph()` 插槽接入，主图骨架不改。

> **执行状态（2026-11-25）**：Task 1~13 全部完成，合并为一次提交 `dfdba02`（aistock-agent-py，main，未 push）。全量 `pytest tests/` 5153 passed / 5 skipped；ruff、mypy 全绿；`eval_brain.py` accuracy=1.0。C 段接入规范已就绪，待分发给组员。P1 未尽三项（judgment 验证闭环、反证选取、run_id 唯一）已收尾，见 `docs/superpowers/specs/2026-11-25-smart-brain-p1-wrapup/spec.md`。

**Tech Stack:** Python 3.11 / LangGraph / Pydantic v2 / pytest(`asyncio_mode=strict`) / FastAPI / httpx ASGITransport。

---

## 分三段实施（对应「组长先跑通、组员再接」）

| 段 | 负责人 | 目标 | 覆盖任务 |
|----|--------|------|---------|
| **A 骨架 + 样板链** | 组长（你） | 契约、状态、账本、市场研判样板链端到端跑通 | Task 1 ~ Task 10 |
| **B 开关 + 评测** | 组长（你） | 默认关闭的入口 + 离线评测，确认无回归后再放量 | Task 11、Task 12 |
| **C 扩展插槽 + 接入规范** | 组员 | 其他人按统一插槽挂子图，不改主图骨架 | Task 13 |

> 只有 A/B 段全部通过，才允许把 `brain_enabled` 打开并把 C 段分发给组员。C 段的产出是「插槽 + 接入规范」，不是新的业务功能。

## 对 spec 的 7 处修正（本计划以此为准）

1. **账本零迁移**：spec §4.6 原写「给 `prediction_records` 加可空列 + 迁移脚本」。经核 `aistock-app-api/src/modules/prediction/internalRouter.ts`，`POST /internal/predictions` 只要求 `source_type/source_id/prediction/due_dates` 四键，`source_type` 是自由字符串、`prediction` 整包写 JSONB，`GET ?source_id=` 可精确回查。故本期 **不建表、不加列、不改 Node**，用 `source_type="judgment"` + `source_id=judgment_id`。
2. **验证器守卫**：`prediction_validator.run_once()` 会扫描全部 pending 记录。judgment 记录没有 `horizons`，会被当成坏预测写 `insufficient`。必须加 `source_type == "judgment"` 跳过守卫（Task 4）。
3. **命名避冲突**：`schemas/chat_contract.py` 已有 `Evidence`/`Insight`，新契约统一前缀 `Judgment*`（`JudgmentEvidence`/`JudgmentClaim`），禁止复用旧名。
4. **S3 不包 3 个旧工具**：spec §5 S3 写「包 3 个现有工具」。样板链只消费指数行情一个数据源，另两个包出来没有调用方（YAGNI）。本期只交付信封函数 + 领域映射表（Task 3）；旧工具的真实包装等 C 段各子图接入时，由各自负责人按自己用到的工具落地。
5. **S9 评测口径**：spec §5 S9 写「新链 vs 旧 `stock_trace` 主因对比表」。旧 `stock_trace` 主因是 LLM 产出、不可离线复现，硬做对比会引入不可控变量。本期改为**24 题固定标签的规则回归集**（Task 12），回答「归因规则本身对不对」；spec §6.2 验收 4「能区分大盘/板块/个股三类」由该规则集判定，端到端三类证据链（板块、个股子图）列 C 段。
6. **「app-api 不动」是契约不动，不是不演进**：原文容易读成「app-api 一行都不能加」。准确口径是——现有 `/internal/*` 入参出参、表结构、Node 现有路由**一律不动**（judgment 只是新增一种 `source_type`）；但**允许新增只读聚合端点**（如首页结论聚合、个股研判卡聚合）来支撑 P3 出口切换。禁止的是「改旧契约」与「Agent 直连外部数据源」，不是「新增查询」。详见后文 `app-api 与前端：谁被优化、谁不动`。
7. **P1 渲染产物是 `brief.v1`，不是 `briefing.v1`**：spec §1.5 / S7 / S10 写「渲染成 `briefing.v1` 信封，复用 `briefingEnvelope.ts` 口径」。核对拉取后的代码后修正——`briefing.v1` 是 app-api 的 **slot 信封**（`pre/mid/post`，`sections[]` 由多份报告投影，挂在 `GET /api/agent/briefing/:slot/:date`），且 P1 不改 app-api；agent-py 现有的受控契约是 `utils/brief_contract.py` 的 `brief.v1`。故 P1 由 `briefing_writer` 产 `brief.v1`（复用 `validate_brief_v1` / `build_degraded_brief`），P3 出口切换时再映射进 `briefing.v1` 的 `sections[].judgment_id / claim_ids`（字段已预留）。验收口径同步改为「`brief.v1` 通过 `validate_brief_v1`，且 `thesis/confidence` 与 judgment 一致」。

## 一处实现口径说明

`Judgment` 需要可校验的幂等键，而 `subject`（如「上证指数」）含中文无法进 `jdg_{date}_{subject}`。故契约增加 `subject_code`（如 `000001`），`judgment_id = jdg_{YYYYMMDD}_{subject_code}`，`subject` 仍保留展示名。这是 spec §4.3 字段表的增量，不是语义变更。

## 文件结构（先锁定职责，再拆任务）

**新建**

| 文件 | 职责 |
|------|------|
| `aistock-agent-py/src/aistock_agent/schemas/judgment.py` | 研判契约 + 5 条硬约束（唯一结论载体） |
| `aistock-agent-py/src/aistock_agent/graph/brain/__init__.py` | 包标记，不导出业务符号（避免 import 副作用） |
| `aistock-agent-py/src/aistock_agent/graph/brain/state.py` | `BrainState` + 5 个 reducer |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/__init__.py` | 包标记 |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/perception.py` | `market_perception`：指数 K → evidence |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/research.py` | `insight_research`：evidence → claims + 主因三分类 |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/debate.py` | `bull_researcher` / `bear_researcher` |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/resolve.py` | `conflict_resolver` / `judgment_writer` |
| `aistock-agent-py/src/aistock_agent/graph/brain/nodes/render.py` | `briefing_writer`：Judgment → `brief.v1` |
| `aistock-agent-py/src/aistock_agent/graph/brain/builder.py` | 子图注册表 + 主图装配 |
| `aistock-agent-py/src/aistock_agent/graph/brain/orchestrator.py` | `run_orchestrator` 唯一入口（超时/partial） |
| `aistock-agent-py/src/aistock_agent/tools/provenance.py` | 工具信封 + 领域视图 + 证据转换 |
| `aistock-agent-py/src/aistock_agent/services/judgment_ledger.py` | 研判落账/回查（零迁移） |
| `aistock-agent-py/tests/unit/test_judgment_contract.py` | 契约 5 条硬约束 |
| `aistock-agent-py/tests/unit/test_brain_state.py` | reducer + 通道不被丢弃 |
| `aistock-agent-py/tests/unit/test_tool_provenance.py` | 信封与证据转换 |
| `aistock-agent-py/tests/unit/test_judgment_ledger.py` | 落账幂等 |
| `aistock-agent-py/tests/unit/test_prediction_validator_judgment_guard.py` | 守卫 |
| `aistock-agent-py/tests/unit/test_brain_nodes.py` | 五个节点 + 主因分类 |
| `aistock-agent-py/tests/integration/test_brain_graph.py` | 端到端 fixture 链路 |
| `aistock-agent-py/tests/e2e/test_brain_run_api.py` | 入口 404/200 |
| `aistock-agent-py/tests/fixtures/brain_eval_cases.json` | 24 题离线评测集 |
| `aistock-agent-py/scripts/eval_brain.py` | 24 题归因规则离线评测（退出码门槛） |

**修改**

| 文件 | 改动 |
|------|------|
| `aistock-agent-py/src/aistock_agent/services/prediction_validator.py` | `run_once` 增加 judgment 跳过守卫（约 L1058 之后） |
| `aistock-agent-py/src/aistock_agent/config.py` | 新增 `brain_enabled: bool = False` |
| `aistock-agent-py/src/aistock_agent/api/routes.py` | 新增 `POST /brain/run`（默认 404） |
| `aistock-agent-py/AGENTS.md` | 新增 `graph/brain` 模块条目 |
| `docs/智慧大脑-架构与研判契约.md` | 追加「子图接入规范」章节 |
| `aistock-agent-py/changelog-pending.md` | 追加本次变更记录 |

**统一验证命令（在 `d:\aistock\aistock-agent-py` 下执行）**

```bash
.\.venv\Scripts\python.exe -m pytest tests/unit/test_judgment_contract.py -v
```

> 必须用项目 `.venv`：本机系统 Python 3.14 未安装本包，直接跑 `pytest` 会报
> `ModuleNotFoundError: No module named 'aistock_agent'`（这不是红，是环境错）。

---

### Task 1: 研判契约 `schemas/judgment.py`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/schemas/judgment.py`
- Test: `aistock-agent-py/tests/unit/test_judgment_contract.py`

- [x] **Step 1: 先写失败测试**

```python
"""研判契约 5 条硬约束。"""

import pytest
from pydantic import ValidationError

from aistock_agent.schemas.judgment import Judgment


def _evidence(evidence_id: str, source: str = "internal:index_kline") -> dict:
    return {
        "evidence_id": evidence_id,
        "kind": "market",
        "subject": "上证指数",
        "claim": f"证据 {evidence_id}",
        "source": source,
        "source_type": "market_data",
        "published_at": "2026-11-25",
        "fetched_at": "2026-11-25T07:00:00+00:00",
        "quality": "high",
        "weight": 1.0,
        "value": 1.23,
        "unit": "%",
    }


def _payload(**overrides) -> dict:
    payload = {
        "schema_version": "judgment.v1",
        "judgment_id": "jdg_20261125_000001",
        "subject": "上证指数",
        "subject_code": "000001",
        "subject_type": "market",
        "horizon": "short",
        "as_of": "2026-11-25",
        "due_date": "2026-12-02",
        "direction": "bullish",
        "confidence": 0.62,
        "thesis": "缩量企稳后维持震荡走强",
        "evidence": [_evidence("ev_1"), _evidence("ev_2", source="internal:market_breadth")],
        "counter_evidence": [_evidence("ev_3")],
        "conflicts": [],
        "invalidators": ["收盘跌破近 5 日最低点"],
        "verify_at": "2026-12-05",
        "modules": ["market_perception"],
        "render": {
            "home": True, "stock_page": False, "event_page": False,
            "broadcast": True, "push": True, "chat": True, "pick_page": False,
        },
    }
    payload.update(overrides)
    return payload


def test_valid_judgment_passes():
    judgment = Judgment.model_validate(_payload())
    assert judgment.judgment_id == "jdg_20261125_000001"
    assert judgment.confidence == 0.62
    assert judgment.verified_result is None


def test_bad_judgment_id_rejected():
    with pytest.raises(ValidationError):
        Judgment.model_validate(_payload(judgment_id="jdg-20261125-000001"))


def test_single_source_high_confidence_is_downgraded():
    """硬约束 #2：confidence >= 0.7 必须 >= 2 个独立 source，否则降到 0.69 并记冲突。"""
    payload = _payload(confidence=0.8, evidence=[_evidence("ev_1")])
    judgment = Judgment.model_validate(payload)
    assert judgment.confidence == 0.69
    assert len(judgment.conflicts) == 1
    assert "single_source" in judgment.conflicts[0].conflict_id


def test_missing_counter_evidence_rejected():
    payload = _payload()
    payload.pop("counter_evidence")
    with pytest.raises(ValidationError):
        Judgment.model_validate(payload)


def test_verify_at_must_be_due_plus_3_trading_days():
    """硬约束 #4：verify_at = due_date + 3 个交易日（2026-12-02 → 2026-12-07）。"""
    judgment = Judgment.model_validate(_payload(verify_at="2026-12-07"))
    assert judgment.verify_at == "2026-12-07"
    with pytest.raises(ValidationError):
        Judgment.model_validate(_payload(verify_at="2026-12-04"))


def test_render_requires_all_seven_targets():
    """硬约束 #5：7 个出口键必须齐全，缺一即失败（禁止隐式默认）。"""
    render = {
        "home": True, "stock_page": False, "event_page": False,
        "broadcast": True, "push": True, "chat": True,
    }
    with pytest.raises(ValidationError):
        Judgment.model_validate(_payload(render=render))
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_judgment_contract.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'aistock_agent.schemas.judgment'`

- [x] **Step 3: 写契约实现**

```python
"""研判契约 —— 智慧大脑唯一结论载体（第一期 P0）。

命名加 Judgment 前缀，避免与 schemas/chat_contract.py 的 Evidence/Insight 冲突。
所有模型 extra="forbid"：多吐字段立即失败，不静默丢弃。
"""

import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aistock_agent.utils.date import add_trading_days

JudgmentKind = Literal["market", "sector", "stock", "event", "fundamental", "sentiment"]
JudgmentDirection = Literal["bullish", "bearish", "neutral"]
JudgmentHorizon = Literal["short", "mid", "long"]
JudgmentQuality = Literal["high", "medium", "low"]

RENDER_TARGET_KEYS: tuple[str, ...] = (
    "home", "stock_page", "event_page", "broadcast", "push", "chat", "pick_page",
)

_JUDGMENT_ID_RE = re.compile(r"^jdg_\d{8}_[A-Za-z0-9_]+$")
_CONFIDENCE_SINGLE_SOURCE_CAP = 0.69
_VERIFY_TRADING_DAYS = 3


class JudgmentEvidence(BaseModel):
    """单条可溯源证据。source 是"独立来源"判定键，不是 channel。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    kind: JudgmentKind
    subject: str
    claim: str
    source: str
    source_type: str
    published_at: str
    fetched_at: str
    quality: JudgmentQuality = "medium"
    weight: float = 1.0
    value: float = 0.0
    unit: str = ""
    degraded: bool = False


class JudgmentClaim(BaseModel):
    """研究层结论（未定稿），必须挂证据。"""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    subject: str
    kind: JudgmentKind
    statement: str
    evidence_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    invalidated_by: list[str] = Field(default_factory=list)
    produced_by: str

    @model_validator(mode="after")
    def _need_invalidator(self) -> "JudgmentClaim":
        if not self.invalidated_by:
            raise ValueError("claim must declare at least one invalidator")
        return self


class JudgmentConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conflict_id: str
    claim_ids: list[str] = Field(min_length=2)
    description: str
    resolution: Literal["kept", "downgraded", "resolved"] = "kept"


class VerifiedResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["hit", "miss", "insufficient"]
    verified_at: str
    actual: str = ""


class JudgmentRender(BaseModel):
    """7 个出口全量声明：缺键即失败，防止"少写一个出口"的隐式漏渲染。"""

    model_config = ConfigDict(extra="forbid")

    home: bool
    stock_page: bool
    event_page: bool
    broadcast: bool
    push: bool
    chat: bool
    pick_page: bool

    @model_validator(mode="after")
    def _at_least_one(self) -> "JudgmentRender":
        if not any(getattr(self, key) for key in RENDER_TARGET_KEYS):
            raise ValueError("render must enable at least one target")
        return self


class Judgment(BaseModel):
    """研判定稿 —— 所有出口的唯一事实来源。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["judgment.v1"] = "judgment.v1"
    judgment_id: str
    subject: str
    subject_code: str
    subject_type: JudgmentKind
    horizon: JudgmentHorizon
    as_of: str
    due_date: str
    direction: JudgmentDirection
    confidence: float = Field(ge=0.0, le=1.0)
    thesis: str
    evidence: list[JudgmentEvidence] = Field(min_length=1)
    counter_evidence: list[JudgmentEvidence]
    conflicts: list[JudgmentConflict] = Field(default_factory=list)
    invalidators: list[str] = Field(min_length=1)
    verify_at: str
    verified_result: VerifiedResult | None = None
    modules: list[str] = Field(default_factory=list)
    render: JudgmentRender

    @model_validator(mode="after")
    def _check_id_format(self) -> "Judgment":
        if not _JUDGMENT_ID_RE.match(self.judgment_id):
            raise ValueError("judgment_id must match jdg_{YYYYMMDD}_{subject_code}")
        compact = self.as_of.replace("-", "")
        if not self.judgment_id.startswith(f"jdg_{compact}_"):
            raise ValueError("judgment_id date segment must equal as_of")
        return self

    @model_validator(mode="after")
    def _check_verify_window(self) -> "Judgment":
        """硬约束 #4：verify_at 必须精确等于 due_date + 3 个交易日。"""
        expected = add_trading_days(date.fromisoformat(self.due_date), _VERIFY_TRADING_DAYS)
        if self.verify_at != expected.isoformat():
            raise ValueError(f"verify_at must be {expected.isoformat()} (due + 3 trading days)")
        return self

    @model_validator(mode="after")
    def _downgrade_single_source_high_confidence(self) -> "Judgment":
        """硬约束 #2：高置信必须多源；不满足则确定性降级并显式记冲突。"""
        if self.confidence < 0.7:
            return self
        sources = {item.source for item in self.evidence}
        if len(sources) >= 2:
            return self
        self.confidence = _CONFIDENCE_SINGLE_SOURCE_CAP
        self.conflicts = [
            *self.conflicts,
            JudgmentConflict(
                conflict_id=f"cft_{self.judgment_id}_single_source",
                claim_ids=[self.judgment_id, self.judgment_id],
                description="confidence >= 0.7 但独立来源不足 2 个，确定性降级至 0.69",
                resolution="downgraded",
            ),
        ]
        return self
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_judgment_contract.py -v`
Expected: PASS（6 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/schemas/judgment.py tests/unit/test_judgment_contract.py
git commit -m "feat(brain): 研判契约 + 5 条硬约束"
```

---

### Task 2: `BrainState` 与 5 个 reducer

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/__init__.py`
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/__init__.py`
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/state.py`
- Test: `aistock-agent-py/tests/unit/test_brain_state.py`

- [x] **Step 1: 先写失败测试**

```python
"""BrainState 通道与 reducer —— 同时守住"未声明键被静默丢弃"这个已知坑。"""

import pytest

from aistock_agent.graph.brain.state import (
    append,
    append_dedupe,
    latest_by_version,
    latest_committed,
    set_union,
)
from aistock_agent.schemas.judgment import JudgmentEvidence


def _ev(evidence_id: str, claim: str = "x") -> JudgmentEvidence:
    return JudgmentEvidence(
        evidence_id=evidence_id,
        kind="market",
        subject="上证指数",
        claim=claim,
        source="internal:index_kline",
        source_type="market_data",
        published_at="2026-11-25",
        fetched_at="2026-11-25T07:00:00+00:00",
    )


def test_append_dedupe_keeps_first():
    reducer = append_dedupe("evidence_id")
    merged = reducer([_ev("ev_1", "first")], [_ev("ev_1", "second"), _ev("ev_2")])
    assert [item.evidence_id for item in merged] == ["ev_1", "ev_2"]
    assert merged[0].claim == "first"


def test_append_keeps_duplicates_for_audit():
    merged = append([{"node": "a"}], [{"node": "a"}])
    assert len(merged) == 2


def test_set_union_sorted_and_deduped():
    assert set_union(["home"], ["chat", "home"]) == ["chat", "home"]


def test_latest_committed_ignores_none():
    marker = object()
    assert latest_committed(marker, None) is marker
    assert latest_committed(marker, "new") == "new"


def test_latest_by_version_overrides_same_key():
    assert latest_by_version({"short": {"v": 1}}, {"short": {"v": 2}}) == {"short": {"v": 2}}


@pytest.mark.asyncio
async def test_channels_survive_graph_roundtrip():
    """真图跑一遍：证据/出口/追踪都必须留在终态（防未声明键被静默丢弃）。"""
    from langgraph.graph import END, START, StateGraph

    from aistock_agent.graph.brain.state import BrainState

    graph = StateGraph(BrainState)
    graph.add_node(
        "first",
        lambda state: {"evidence": [_ev("ev_1")], "render_targets": ["home"], "trace": [{"node": "first"}]},
    )
    graph.add_node(
        "second",
        lambda state: {"evidence": [_ev("ev_1"), _ev("ev_2")], "render_targets": ["chat"]},
    )
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)

    out = await graph.compile().ainvoke({"subject_code": "000001", "as_of": "2026-11-25"})
    assert [item.evidence_id for item in out["evidence"]] == ["ev_1", "ev_2"]
    assert out["render_targets"] == ["chat", "home"]
    assert len(out["trace"]) == 1
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_state.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'aistock_agent.graph.brain'`

- [x] **Step 3: 写实现（含两个包标记文件）**

`src/aistock_agent/graph/brain/__init__.py` 与 `src/aistock_agent/graph/brain/nodes/__init__.py` 均为一行注释（不导出业务符号，避免 import 副作用）：

```python
"""智慧大脑主图包（P1 样板链）。"""
```

```python
"""智慧大脑节点包。"""
```

`src/aistock_agent/graph/brain/state.py`：

```python
"""BrainState —— 智慧大脑主图状态，与旧 AgentState 完全隔离。

为什么必须独立：LangGraph 只保留 state schema 声明过的键，未声明键会被静默丢弃
（services/task_runner.py 已有实测记录：stream_mode="updates" 与终态都没有该键、无告警）。
所以 8 条通道必须显式声明在这里，禁止复用 AgentState。
"""

from collections.abc import Callable
from typing import Annotated, TypedDict

from aistock_agent.schemas.judgment import Judgment, JudgmentClaim, JudgmentEvidence


def _ident(item: object, key: str) -> object:
    if isinstance(item, dict):
        return item.get(key)
    return getattr(item, key, None)


def append(
    left: list[dict[str, object]],
    right: list[dict[str, object]] | None,
) -> list[dict[str, object]]:
    """纯追加：conflicts / trace / cost 允许同 id 多条（审计留痕不合并）。"""
    return [*left, *(right or [])]


def append_dedupe(key: str) -> Callable[[list, list | None], list]:
    """按业务 id 去重追加，保留先到的一条。

    同 id 不同内容的分歧不在这里处理（reducer 无法跨通道写 conflicts），
    由 conflict_resolver 节点比对后显式写入 conflicts 通道。
    """

    def reducer(left: list, right: list | None) -> list:
        merged = list(left)
        seen = {_ident(item, key) for item in merged}
        for item in right or []:
            ident = _ident(item, key)
            if ident in seen:
                continue
            seen.add(ident)
            merged.append(item)
        return merged

    return reducer


def latest_committed(left: Judgment | None, right: Judgment | None) -> Judgment | None:
    """只接受最后一次 committed 研判；None 不覆盖已有值（部分节点失败时保住结论）。"""
    return left if right is None else right


def latest_by_version(
    left: dict[str, dict[str, object]],
    right: dict[str, dict[str, object]] | None,
) -> dict[str, dict[str, object]]:
    """method_prior 按 key 合并，同 key 后写覆盖（方法先验允许迭代修正）。"""
    merged = dict(left)
    merged.update(right or {})
    return merged


def set_union(left: list[str], right: list[str] | None) -> list[str]:
    """render_targets 取并集并排序，保证快照稳定、便于断言。"""
    return sorted({*left, *(right or [])})


class BrainState(TypedDict, total=False):
    run_id: str
    subject_code: str
    subject: str
    as_of: str
    mode: str
    evidence: Annotated[list[JudgmentEvidence], append_dedupe("evidence_id")]
    claims: Annotated[list[JudgmentClaim], append_dedupe("claim_id")]
    conflicts: Annotated[list[dict[str, object]], append]
    judgment: Annotated[Judgment | None, latest_committed]
    verification: Annotated[list[dict[str, object]], append]
    method_prior: Annotated[dict[str, dict[str, object]], latest_by_version]
    render_targets: Annotated[list[str], set_union]
    trace: Annotated[list[dict[str, object]], append]
    cost: Annotated[list[dict[str, object]], append]
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_state.py -v`
Expected: PASS（7 passed：6 个计划用例 + 1 个缺键守卫用例）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain tests/unit/test_brain_state.py
git commit -m "feat(brain): BrainState 8 通道与 reducer"
```

---

### Task 3: 工具信封 `tools/provenance.py`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/tools/provenance.py`
- Test: `aistock-agent-py/tests/unit/test_tool_provenance.py`

> 旧工具返回 `str` 且被 15 个 agent 直接调用，**不改旧返回体**。新链路改用「数据客户端 + 信封」：结构化数据 + 溯源元数据一起进 `JudgmentEvidence`。

- [x] **Step 1: 先写失败测试**

```python
"""工具信封：溯源元数据必须能无损落到 JudgmentEvidence。"""

from aistock_agent.tools import provenance
from aistock_agent.tools.provenance import (
    degraded_envelope,
    envelope_to_evidence,
    get_domain_tools,
    ok_envelope,
)


class _FakeTool:
    def __init__(self, name: str) -> None:
        self.name = name


def test_ok_envelope_maps_provenance_to_evidence():
    envelope = ok_envelope(
        {"close": 3200.0},
        source="internal:index_kline",
        source_type="market_data",
        published_at="2026-11-25",
        quality="high",
    )
    evidence = envelope_to_evidence(
        envelope,
        evidence_id="ev_idx_20261125",
        kind="market",
        subject="上证指数",
        claim="上证指数收 3200.00",
        weight=1.0,
    )
    assert evidence.source == "internal:index_kline"
    assert evidence.quality == "high"
    assert evidence.published_at == "2026-11-25"
    assert evidence.degraded is False


def test_degraded_envelope_forces_low_quality():
    envelope = degraded_envelope(
        source="internal:index_kline", source_type="market_data", error="index_kline_empty"
    )
    evidence = envelope_to_evidence(
        envelope,
        evidence_id="ev_idx_missing",
        kind="market",
        subject="上证指数",
        claim="指数数据缺失",
    )
    assert evidence.quality == "low"
    assert evidence.degraded is True


def test_get_domain_tools_maps_categories_and_dedupes(monkeypatch):
    monkeypatch.setattr(
        provenance,
        "_get_tools",
        lambda category: [_FakeTool("get_quote"), _FakeTool("get_capital_flow")]
        if category == "stock"
        else [],
    )
    tools = get_domain_tools("stock")
    assert [tool.name for tool in tools] == ["get_quote", "get_capital_flow"]
    assert get_domain_tools("unknown") == []
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_tool_provenance.py -v`
Expected: FAIL — `ImportError: cannot import name 'provenance'`（模块不存在）

- [x] **Step 3: 写实现**

```python
"""工具返回体统一信封 —— 新链路专用，旧工具零改动。

旧 tools 由 15 个 agent 直接调用且返回 str，改返回体属破坏性变更。
本模块只做三件事：领域视图映射、信封构造、信封 → 研判证据。
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from langchain_core.tools import BaseTool

from aistock_agent.schemas.judgment import JudgmentEvidence, JudgmentKind, JudgmentQuality

# agent 分类 → 7 个领域组（只读视图映射，不改旧注册表）
AGENT_DOMAIN: dict[str, str] = {
    "morning": "market",
    "trend_score": "market",
    "general": "market",
    "stock": "stock",
    "sector": "sector",
    "wind_leader": "sector",
    "event": "event",
    "alert": "event",
    "hot_burst": "sentiment",
    "broadcast": "render",
}


def _get_tools(category: str) -> list[BaseTool]:
    """间接引用 registry，便于测试注入（生产走真实注册表）。"""
    from aistock_agent.tools.registry import get_tools

    return get_tools(category)


def get_domain_tools(domain: str) -> list[BaseTool]:
    """按领域聚合现有工具（按 name 去重）；未知领域返回空列表。"""
    seen: set[str] = set()
    result: list[BaseTool] = []
    for category, mapped in AGENT_DOMAIN.items():
        if mapped != domain:
            continue
        for tool in _get_tools(category):
            if tool.name in seen:
                continue
            seen.add(tool.name)
            result.append(tool)
    return result


@dataclass(frozen=True)
class Provenance:
    """溯源元数据 —— 随证据一路带到出口，禁止中途改写。"""

    source: str
    source_type: str
    published_at: str
    fetched_at: str
    quality: JudgmentQuality = "medium"


@dataclass(frozen=True)
class ToolEnvelope:
    data: object
    provenance: Provenance
    error: str | None = None

    @property
    def degraded(self) -> bool:
        return self.error is not None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ok_envelope(
    data: object,
    *,
    source: str,
    source_type: str,
    published_at: str,
    quality: JudgmentQuality = "medium",
) -> ToolEnvelope:
    return ToolEnvelope(
        data=data,
        provenance=Provenance(
            source=source,
            source_type=source_type,
            published_at=published_at,
            fetched_at=_now(),
            quality=quality,
        ),
    )


def degraded_envelope(
    *,
    source: str,
    source_type: str,
    error: str,
    published_at: str = "",
) -> ToolEnvelope:
    return ToolEnvelope(
        data=None,
        provenance=Provenance(
            source=source,
            source_type=source_type,
            published_at=published_at,
            fetched_at=_now(),
            quality="low",
        ),
        error=error,
    )


def envelope_to_evidence(
    envelope: ToolEnvelope,
    *,
    evidence_id: str,
    kind: JudgmentKind,
    subject: str,
    claim: str,
    weight: float = 1.0,
    value: float = 0.0,
    unit: str = "",
) -> JudgmentEvidence:
    """信封 → 研判证据；降级信封强制 quality=low，防止坏数据冒充高置信依据。"""
    provenance_meta = envelope.provenance
    quality: JudgmentQuality = "low" if envelope.degraded else provenance_meta.quality
    return JudgmentEvidence(
        evidence_id=evidence_id,
        kind=kind,
        subject=subject,
        claim=claim,
        source=provenance_meta.source,
        source_type=provenance_meta.source_type,
        published_at=provenance_meta.published_at,
        fetched_at=provenance_meta.fetched_at,
        quality=quality,
        weight=weight,
        value=value,
        unit=unit,
        degraded=envelope.degraded,
    )
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_tool_provenance.py -v`
Expected: PASS（3 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/tools/provenance.py tests/unit/test_tool_provenance.py
git commit -m "feat(brain): 工具溯源信封与领域视图"
```

---

### Task 4: 研判账本（零迁移）+ 验证器守卫

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/services/judgment_ledger.py`
- Modify: `aistock-agent-py/src/aistock_agent/services/prediction_validator.py`（`run_once` 循环内，约 L1058 `if not isinstance(record_id, int): continue` 之后）
- Test: `aistock-agent-py/tests/unit/test_judgment_ledger.py`
- Test: `aistock-agent-py/tests/unit/test_prediction_validator_judgment_guard.py`

- [x] **Step 1: 先写账本测试**

```python
"""研判落账：零迁移、按 judgment_id 幂等。"""

import pytest

from aistock_agent.schemas.judgment import Judgment
from aistock_agent.services import judgment_ledger


def _judgment() -> Judgment:
    from tests.unit.test_judgment_contract import _payload

    return Judgment.model_validate(_payload())


def test_record_payload_reuses_jsonb_contract():
    payload = judgment_ledger.to_record_payload(_judgment())
    assert set(payload) == {"source_type", "source_id", "schema_version", "prediction", "due_dates"}
    assert payload["source_type"] == "judgment"
    assert payload["source_id"] == "jdg_20261125_000001"
    assert payload["due_dates"] == {"short": "2026-12-02"}
    assert payload["prediction"]["judgment_id"] == "jdg_20261125_000001"


@pytest.mark.asyncio
async def test_write_skips_when_already_exists(monkeypatch):
    async def _list(source_id: str):
        return [{"id": 42, "source_id": source_id}]

    async def _save(payload: dict):
        raise AssertionError("must not write twice for same judgment_id")

    monkeypatch.setattr(judgment_ledger.node_api, "list_predictions", _list)
    monkeypatch.setattr(judgment_ledger.node_api, "save_prediction", _save)

    record = await judgment_ledger.write_judgment(_judgment())
    assert record == {"id": 42, "source_id": "jdg_20261125_000001"}


@pytest.mark.asyncio
async def test_write_persists_when_absent(monkeypatch):
    captured: dict[str, object] = {}

    async def _list(source_id: str):
        return []

    async def _save(payload: dict):
        captured.update(payload)
        return {"id": 7, **payload}

    monkeypatch.setattr(judgment_ledger.node_api, "list_predictions", _list)
    monkeypatch.setattr(judgment_ledger.node_api, "save_prediction", _save)

    record = await judgment_ledger.write_judgment(_judgment())
    assert record["id"] == 7
    assert captured["source_type"] == "judgment"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_judgment_ledger.py -v`
Expected: FAIL — 模块不存在

- [x] **Step 3: 写账本实现**

```python
"""研判账本 —— 复用 prediction_records，零迁移。

为什么不需要建表/加列：app-api ``POST /internal/predictions`` 只校验
source_type/source_id/prediction/due_dates 四键（internalRouter.ts），
source_type 是自由字符串、prediction 整包写 JSONB；``GET ?source_id=`` 可精确回查。
故 source_type="judgment" + source_id=judgment_id 即可幂等落账，Node 端零改动。
"""

import structlog

from aistock_agent.schemas.judgment import Judgment
from aistock_agent.services.data_client import node_api

logger = structlog.get_logger()

JUDGMENT_SOURCE_TYPE = "judgment"


def to_record_payload(judgment: Judgment) -> dict[str, object]:
    """Judgment → app-api 预测记录入参（四键契约不变）。"""
    return {
        "source_type": JUDGMENT_SOURCE_TYPE,
        "source_id": judgment.judgment_id,
        "schema_version": judgment.schema_version,
        "prediction": judgment.model_dump(mode="json"),
        "due_dates": {judgment.horizon: judgment.due_date},
    }


async def write_judgment(judgment: Judgment) -> dict[str, object] | None:
    """先查后写：同 judgment_id 已存在则直接返回旧记录（同标的同日仅 1 条）。"""
    existing = await node_api.list_predictions(judgment.judgment_id)
    if existing:
        logger.info("judgment_ledger.skip_existing", judgment_id=judgment.judgment_id)
        return existing[0]
    record = await node_api.save_prediction(to_record_payload(judgment))
    logger.info("judgment_ledger.written", judgment_id=judgment.judgment_id)
    return record


async def get_judgment_record(judgment_id: str) -> dict[str, object] | None:
    rows = await node_api.list_predictions(judgment_id)
    return rows[0] if rows else None
```

- [x] **Step 4: 写守卫测试**

```python
"""16:00 到期验证环必须跳过 source_type="judgment" 的记录。"""

import pytest

from aistock_agent.services import prediction_validator


@pytest.mark.asyncio
async def test_run_once_skips_judgment_records(monkeypatch):
    async def _backfill():
        return 0

    async def _pending(limit: int = 200, before_id: int | None = None):
        return [
            {
                "id": 11,
                "source_type": "judgment",
                "source_id": "jdg_20261120_000001",
                "due_dates": {"short": "2026-11-20"},
                "verification": {},
                "prediction": {"judgment_id": "jdg_20261120_000001"},
            }
        ]

    async def _update(*args, **kwargs):
        raise AssertionError("judgment record must not enter the verification ring")

    monkeypatch.setattr(prediction_validator, "backfill_no_data", _backfill)
    monkeypatch.setattr(prediction_validator.node_api, "list_pending_predictions", _pending)
    monkeypatch.setattr(prediction_validator.node_api, "update_prediction_verification", _update)

    assert await prediction_validator.run_once() == 0
```

- [x] **Step 5: 运行确认守卫失败**

Run: `pytest tests/unit/test_prediction_validator_judgment_guard.py -v`
Expected: FAIL — `AssertionError: judgment record must not enter the verification ring`

- [x] **Step 6: 加守卫**

在 `prediction_validator.py` 的 `run_once()` 中，`if not isinstance(record_id, int): continue` 之后插入：

```python
        # 研判契约（source_type="judgment"）不归 16:00 到期验证环：它没有 horizons，
        # 被当坏预测会写 insufficient 覆盖已验证结果。judgment 的到期复核走校准链路。
        if record.get("source_type") == "judgment":
            logger.info("prediction_validate_skip_judgment", id=record_id)
            continue
```

- [x] **Step 7: 全量跑这两个文件**

Run: `pytest tests/unit/test_judgment_ledger.py tests/unit/test_prediction_validator_judgment_guard.py -v`
Expected: PASS（4 passed；实际 5 passed：新增 save 失败抛错用例）

- [x] **Step 8: 提交**

```bash
git add src/aistock_agent/services/judgment_ledger.py src/aistock_agent/services/prediction_validator.py tests/unit/test_judgment_ledger.py tests/unit/test_prediction_validator_judgment_guard.py
git commit -m "feat(brain): 研判账本复用 prediction_records + 验证器守卫"
```

---

### Task 5: 感知节点 `market_perception`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/perception.py`
- Test: `aistock-agent-py/tests/unit/test_brain_nodes.py`（本任务创建，后续任务追加）

- [x] **Step 1: 先写失败测试**

```python
"""感知节点：指数 K 线 → 3 条带溯源证据。"""

import pytest

from aistock_agent.graph.brain.nodes import perception

ROWS = [
    {"trade_date": "2026-11-21", "close": 3180.0, "high": 3195.0, "pct_chg": -0.42},
    {"trade_date": "2026-11-24", "close": 3190.0, "high": 3205.0, "pct_chg": 0.31},
    {"trade_date": "2026-11-25", "close": 3210.0, "high": 3220.0, "pct_chg": 0.63},
]


@pytest.mark.asyncio
async def test_market_perception_builds_three_evidence(monkeypatch):
    async def _rows(code: str, days: int):
        assert code == "000001"
        assert days == 5
        return ROWS

    monkeypatch.setattr(perception, "_load_index_rows", _rows)

    update = await perception.market_perception(
        {"subject_code": "000001", "subject": "上证指数", "as_of": "2026-11-25"}
    )
    evidence = update["evidence"]
    assert [item.evidence_id for item in evidence] == [
        "ev_idx_20261125",
        "ev_idx_prev_20261124",
        "ev_idx_high_20261125",
    ]
    assert evidence[0].value == 0.63
    assert evidence[0].unit == "%"
    assert evidence[2].value == pytest.approx((3210.0 / 3220.0 - 1) * 100, abs=0.01)
    assert "home" in update["render_targets"]
    assert update["trace"][0]["status"] == "ok"


@pytest.mark.asyncio
async def test_market_perception_degrades_on_empty(monkeypatch):
    async def _rows(code: str, days: int):
        return []

    monkeypatch.setattr(perception, "_load_index_rows", _rows)

    update = await perception.market_perception({"subject_code": "000001", "as_of": "2026-11-25"})
    assert "evidence" not in update
    assert update["trace"][0]["status"] == "degraded"
    assert update["trace"][0]["error"] == "index_kline_empty"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: FAIL — `ModuleNotFoundError: aistock_agent.graph.brain.nodes.perception`

- [x] **Step 3: 写实现**

```python
"""感知层最小实现（第一期只做大盘指数）。

数据源走 node_api（结构化），不解析旧工具返回的格式化字符串；
空数据一律降级留痕，不抛异常打断整条链。
"""

from aistock_agent.graph.brain.state import BrainState
from aistock_agent.services.data_client import node_api
from aistock_agent.tools.provenance import degraded_envelope, envelope_to_evidence, ok_envelope


async def _load_index_rows(code: str, days: int) -> list[dict[str, object]] | None:
    return await node_api.get_index_kline(code, days=days)


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


async def market_perception(state: BrainState) -> dict[str, object]:
    code = state.get("subject_code", "000001")
    subject = state.get("subject", "上证指数")
    rows = await _load_index_rows(code, 5)

    if not rows:
        envelope = degraded_envelope(
            source="internal:index_kline", source_type="market_data", error="index_kline_empty"
        )
        return {
            "trace": [
                {"node": "market_perception", "status": "degraded", "error": envelope.error}
            ],
            "render_targets": ["home"],
        }

    latest = rows[-1]
    prev = rows[-2] if len(rows) > 1 else rows[-1]
    close = _as_float(latest.get("close"))
    pct = _as_float(latest.get("pct_chg"))
    prev_close = _as_float(prev.get("close"))
    prev_pct = _as_float(prev.get("pct_chg"))
    high = max(_as_float(row.get("high")) for row in rows)
    drawdown = (close / high - 1) * 100 if high else 0.0

    def _wrap(claim: str, *, evidence_id: str, published_at: str, value: float, quality: str = "high"):
        envelope = ok_envelope(
            latest,
            source="internal:index_kline",
            source_type="market_data",
            published_at=published_at,
            quality=quality,  # type: ignore[arg-type]
        )
        return envelope_to_evidence(
            envelope,
            evidence_id=evidence_id,
            kind="market",
            subject=subject,
            claim=claim,
            value=value,
            unit="%",
        )

    evidence = [
        _wrap(
            f"{subject}收 {close:.2f}（{pct:+.2f}%）",
            evidence_id=f"ev_idx_{latest['trade_date']}",
            published_at=str(latest["trade_date"]),
            value=pct,
        ),
        _wrap(
            f"前一交易日收 {prev_close:.2f}（{prev_pct:+.2f}%）",
            evidence_id=f"ev_idx_prev_{prev['trade_date']}",
            published_at=str(prev["trade_date"]),
            value=prev_pct,
        ),
        _wrap(
            f"近 5 日最高 {high:.2f}，当前回撤 {drawdown:+.2f}%",
            evidence_id=f"ev_idx_high_{latest['trade_date']}",
            published_at=str(latest["trade_date"]),
            value=drawdown,
            quality="medium",
        ),
    ]
    return {
        "evidence": evidence,
        "render_targets": ["home", "stock_page"],
        "trace": [{"node": "market_perception", "status": "ok", "evidence_count": len(evidence)}],
    }
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: PASS（2 passed；evidence_id 日期段实际为无横线格式 `ev_idx_20261125`）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain/nodes/perception.py tests/unit/test_brain_nodes.py
git commit -m "feat(brain): market_perception 节点"
```

---

### Task 6: 研究节点 `insight_research` + 主因三分类

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/research.py`
- Modify: `aistock-agent-py/tests/unit/test_brain_nodes.py`（追加测试）

- [x] **Step 1: 追加失败测试**

在 `tests/unit/test_brain_nodes.py` 末尾追加：

```python
from aistock_agent.graph.brain.nodes import research


def test_classify_primary_cause_three_branches():
    assert research.classify_primary_cause(market_pct=0.6, sector_pct=0.9, stock_pct=1.2) == "market"
    assert research.classify_primary_cause(market_pct=0.2, sector_pct=2.0, stock_pct=2.4) == "sector"
    assert research.classify_primary_cause(market_pct=-0.3, sector_pct=0.1, stock_pct=4.5) == "stock"


@pytest.mark.asyncio
async def test_insight_research_projects_claims(monkeypatch):
    async def _rows(code: str, days: int):
        return ROWS

    monkeypatch.setattr(perception, "_load_index_rows", _rows)
    perceived = await perception.market_perception(
        {"subject_code": "000001", "subject": "上证指数", "as_of": "2026-11-25"}
    )
    update = await research.insight_research(
        {"subject_code": "000001", "as_of": "2026-11-25", "evidence": perceived["evidence"]}
    )
    claims = update["claims"]
    assert len(claims) == 1
    assert claims[0].produced_by == "insight_research"
    assert claims[0].evidence_ids == ["ev_idx_20261125", "ev_idx_prev_20261124", "ev_idx_high_20261125"]
    assert update["method_prior"]["default"]["primary_cause"] == "market"


@pytest.mark.asyncio
async def test_insight_research_degrades_without_evidence():
    update = await research.insight_research({"as_of": "2026-11-25", "evidence": []})
    assert "claims" not in update
    assert update["trace"][0]["error"] == "no_market_evidence"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: FAIL — `ImportError: cannot import name 'research'`

- [x] **Step 3: 写实现**

```python
"""研究层（第一期：evidence 投影，不调 LLM）。

为什么先不接 LLM：样板链要先证明"契约 + 状态 + 出口"在真实运行下自洽；
LLM 接入是 P2 的替换点，替换时只改本文件的 insight_research，不动主图与出口。
"""

from typing import Literal

from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import JudgmentClaim

PrimaryCause = Literal["market", "sector", "stock"]

# 归因阈值（pct 为百分点，不是百分比数值）
_STOCK_DEVIATION = 3.0
_SECTOR_DEVIATION = 1.0


def classify_primary_cause(
    *,
    market_pct: float,
    sector_pct: float | None = None,
    stock_pct: float | None = None,
) -> PrimaryCause:
    """主因三分类：个股独立行情优先，其次板块，最后大盘。"""
    if stock_pct is not None and abs(stock_pct - market_pct) >= _STOCK_DEVIATION:
        return "stock"
    if sector_pct is not None and abs(sector_pct - market_pct) >= _SECTOR_DEVIATION:
        return "sector"
    return "market"


async def insight_research(state: BrainState) -> dict[str, object]:
    evidence = [item for item in state.get("evidence") or [] if item.kind == "market"]
    if not evidence:
        return {
            "trace": [
                {"node": "insight_research", "status": "degraded", "error": "no_market_evidence"}
            ]
        }

    latest = evidence[0]
    cause = classify_primary_cause(market_pct=latest.value)
    claim = JudgmentClaim(
        claim_id=f"clm_{latest.evidence_id}",
        subject=latest.subject,
        kind="market",
        statement=f"{latest.claim}；主因归类：{cause}",
        evidence_ids=[item.evidence_id for item in evidence],
        confidence=0.62,
        invalidated_by=["下一交易日收盘跌破近 5 日最低点"],
        produced_by="insight_research",
    )
    return {
        "claims": [claim],
        "method_prior": {"default": {"primary_cause": cause}},
        "trace": [{"node": "insight_research", "status": "ok", "primary_cause": cause}],
    }
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: PASS（5 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain/nodes/research.py tests/unit/test_brain_nodes.py
git commit -m "feat(brain): insight_research 主因三分类"
```

---

### Task 7: 多空节点 `bull_researcher` / `bear_researcher`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/debate.py`
- Modify: `aistock-agent-py/tests/unit/test_brain_nodes.py`（追加测试）

- [x] **Step 1: 追加失败测试**

```python
from aistock_agent.graph.brain.nodes import debate


@pytest.mark.asyncio
async def test_bull_and_bear_use_different_evidence(monkeypatch):
    async def _rows(code: str, days: int):
        return ROWS

    monkeypatch.setattr(perception, "_load_index_rows", _rows)
    perceived = await perception.market_perception(
        {"subject_code": "000001", "subject": "上证指数", "as_of": "2026-11-25"}
    )
    researched = await research.insight_research(
        {"subject_code": "000001", "as_of": "2026-11-25", "evidence": perceived["evidence"]}
    )
    base = {
        "subject_code": "000001",
        "as_of": "2026-11-25",
        "evidence": perceived["evidence"],
        "claims": researched["claims"],
    }

    bull = await debate.bull_researcher(base)
    bear = await debate.bear_researcher({**base, "claims": [*base["claims"], *bull["claims"]]})

    bull_claim = bull["claims"][0]
    bear_claim = bear["claims"][0]
    assert bull_claim.confidence == 0.62
    assert bear_claim.confidence == 0.42
    assert bear_claim.evidence_ids == ["ev_idx_high_20261125"]
    assert set(bull_claim.evidence_ids) != set(bear_claim.evidence_ids)


@pytest.mark.asyncio
async def test_debate_degrades_without_claims():
    bull = await debate.bull_researcher({"claims": []})
    bear = await debate.bear_researcher({"claims": [], "evidence": []})
    assert bull["trace"][0]["status"] == "degraded"
    assert bear["trace"][0]["status"] == "degraded"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: FAIL — `ImportError: cannot import name 'debate'`

- [x] **Step 3: 写实现**

```python
"""多空两方（第一期确定性规则）。

关键设计：空方必须引用与多方**不同**的证据（回撤类证据），
否则 counter_evidence 只是多方证据的副本，等于没有反证。
"""

from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import JudgmentClaim

_BULL_CONFIDENCE = 0.62
_BEAR_CONFIDENCE = 0.42


async def bull_researcher(state: BrainState) -> dict[str, object]:
    claims = state.get("claims") or []
    if not claims:
        return {"trace": [{"node": "bull_researcher", "status": "degraded", "error": "no_claims"}]}

    base = claims[0]
    claim = JudgmentClaim(
        claim_id=f"clm_bull_{base.claim_id}",
        subject=base.subject,
        kind=base.kind,
        statement=f"维持判断：{base.statement}",
        evidence_ids=base.evidence_ids,
        confidence=_BULL_CONFIDENCE,
        invalidated_by=base.invalidated_by,
        produced_by="bull_researcher",
    )
    return {"claims": [claim], "trace": [{"node": "bull_researcher", "status": "ok"}]}


async def bear_researcher(state: BrainState) -> dict[str, object]:
    claims = state.get("claims") or []
    evidence = state.get("evidence") or []
    base = next((item for item in claims if item.produced_by == "insight_research"), None)
    risk = evidence[-1] if evidence else None

    if base is None or risk is None:
        return {
            "trace": [
                {"node": "bear_researcher", "status": "degraded", "error": "no_counter_evidence"}
            ]
        }

    claim = JudgmentClaim(
        claim_id=f"clm_bear_{base.claim_id}",
        subject=base.subject,
        kind=base.kind,
        statement=f"反向风险：{risk.claim}",
        evidence_ids=[risk.evidence_id],
        confidence=_BEAR_CONFIDENCE,
        invalidated_by=["指数重新站上近 5 日高点"],
        produced_by="bear_researcher",
    )
    return {"claims": [claim], "trace": [{"node": "bear_researcher", "status": "ok"}]}
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: PASS（7 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain/nodes/debate.py tests/unit/test_brain_nodes.py
git commit -m "feat(brain): 多空两方节点"
```

---

### Task 8: 裁决节点 `conflict_resolver` / `judgment_writer`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/resolve.py`
- Modify: `aistock-agent-py/tests/unit/test_brain_nodes.py`（追加测试）

- [x] **Step 1: 追加失败测试**

```python
from datetime import date

from aistock_agent.graph.brain.nodes import resolve
from aistock_agent.schemas.judgment import JudgmentClaim
from aistock_agent.utils.date import add_trading_days


def _claim(produced_by: str, confidence: float, evidence_ids: list[str]) -> JudgmentClaim:
    return JudgmentClaim(
        claim_id=f"clm_{produced_by}",
        subject="上证指数",
        kind="market",
        statement="测试结论",
        evidence_ids=evidence_ids,
        confidence=confidence,
        invalidated_by=["跌破前低"],
        produced_by=produced_by,
    )


def test_detect_conflicts_only_when_gap_small():
    close_gap = [_claim("bull_researcher", 0.5, ["ev_1"]), _claim("bear_researcher", 0.46, ["ev_3"])]
    wide_gap = [_claim("bull_researcher", 0.62, ["ev_1"]), _claim("bear_researcher", 0.42, ["ev_3"])]
    assert len(resolve.detect_conflicts(close_gap)) == 1
    assert resolve.detect_conflicts(wide_gap) == []


@pytest.mark.asyncio
async def test_judgment_writer_builds_valid_judgment(monkeypatch):
    async def _rows(code: str, days: int):
        return ROWS

    monkeypatch.setattr(perception, "_load_index_rows", _rows)
    perceived = await perception.market_perception(
        {"subject_code": "000001", "subject": "上证指数", "as_of": "2026-11-25"}
    )
    researched = await research.insight_research(
        {"subject_code": "000001", "evidence": perceived["evidence"], "as_of": "2026-11-25"}
    )
    bull = await debate.bull_researcher({"claims": researched["claims"]})
    bear = await debate.bear_researcher(
        {"claims": [*researched["claims"], *bull["claims"]], "evidence": perceived["evidence"]}
    )
    conflicts = await resolve.conflict_resolver({"claims": [*researched["claims"], *bull["claims"], *bear["claims"]]})

    update = await resolve.judgment_writer(
        {
            "subject_code": "000001",
            "subject": "上证指数",
            "as_of": "2026-11-25",
            "evidence": perceived["evidence"],
            "claims": [*researched["claims"], *bull["claims"], *bear["claims"]],
            "conflicts": conflicts["conflicts"],
        }
    )
    judgment = update["judgment"]
    assert judgment.judgment_id == "jdg_20261125_000001"
    assert judgment.direction == "bullish"
    assert judgment.confidence == 0.62
    assert [item.evidence_id for item in judgment.counter_evidence] == ["ev_idx_high_20261125"]
    assert judgment.verify_at == "2026-12-07"
    assert judgment.verify_at == add_trading_days(date(2026, 12, 2), 3).isoformat()


@pytest.mark.asyncio
async def test_judgment_writer_degrades_without_debate():
    update = await resolve.judgment_writer({"as_of": "2026-11-25", "subject_code": "000001", "evidence": [], "claims": []})
    assert update["judgment"] is None
    assert update["trace"][0]["status"] == "degraded"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: FAIL — `ImportError: cannot import name 'resolve'`

- [x] **Step 3: 写实现**

```python
"""裁决层：冲突检测 + 研判定稿。

direction/confidence 只在这里算一次，所有出口读同一个 Judgment，
因此"各出口 direction/confidence/thesis 一致"是结构保证，不靠事后比对。
"""

from datetime import date

from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import (
    Judgment,
    JudgmentClaim,
    JudgmentConflict,
    JudgmentDirection,
    JudgmentRender,
)
from aistock_agent.utils.date import add_trading_days

_CONFLICT_GAP = 0.1
_SHORT_HORIZON_TRADING_DAYS = 5
_VERIFY_TRADING_DAYS = 3
_MODULES = [
    "market_perception",
    "insight_research",
    "bull_researcher",
    "bear_researcher",
    "conflict_resolver",
]


def detect_conflicts(claims: list[JudgmentClaim]) -> list[dict[str, object]]:
    """多空置信差 < 0.1 视为"没有分出胜负"，必须降级为中性并留痕。"""
    bull = next((item for item in claims if item.produced_by == "bull_researcher"), None)
    bear = next((item for item in claims if item.produced_by == "bear_researcher"), None)
    if bull is None or bear is None:
        return []
    if abs(bull.confidence - bear.confidence) >= _CONFLICT_GAP:
        return []
    return [
        {
            "conflict_id": f"cft_{bull.claim_id}",
            "claim_ids": [bull.claim_id, bear.claim_id],
            "description": "多空置信差 < 0.1，方向降级为中性",
            "resolution": "downgraded",
        }
    ]


async def conflict_resolver(state: BrainState) -> dict[str, object]:
    conflicts = detect_conflicts(state.get("claims") or [])
    return {
        "conflicts": conflicts,
        "trace": [{"node": "conflict_resolver", "status": "ok", "conflict_count": len(conflicts)}],
    }


def _direction(bull: JudgmentClaim, bear: JudgmentClaim) -> JudgmentDirection:
    if abs(bull.confidence - bear.confidence) < _CONFLICT_GAP:
        return "neutral"
    return "bullish" if bull.confidence > bear.confidence else "bearish"


def _to_conflict_models(raw: list[dict[str, object]]) -> list[JudgmentConflict]:
    return [JudgmentConflict.model_validate(item) for item in raw]


async def judgment_writer(state: BrainState) -> dict[str, object]:
    claims = state.get("claims") or []
    evidence = state.get("evidence") or []
    bull = next((item for item in claims if item.produced_by == "bull_researcher"), None)
    bear = next((item for item in claims if item.produced_by == "bear_researcher"), None)

    if bull is None or bear is None or not evidence:
        return {
            "judgment": None,
            "trace": [
                {"node": "judgment_writer", "status": "degraded", "error": "insufficient_claims"}
            ],
        }

    as_of = state["as_of"]
    subject_code = state["subject_code"]
    due_date = add_trading_days(date.fromisoformat(as_of), _SHORT_HORIZON_TRADING_DAYS)
    counter = [item for item in evidence if item.evidence_id in set(bear.evidence_ids)]
    if not counter:
        counter = [evidence[-1]]

    judgment = Judgment(
        judgment_id=f"jdg_{as_of.replace('-', '')}_{subject_code}",
        subject=bull.subject,
        subject_code=subject_code,
        subject_type="market",
        horizon="short",
        as_of=as_of,
        due_date=due_date.isoformat(),
        direction=_direction(bull, bear),
        confidence=round(max(bull.confidence, bear.confidence), 2),
        thesis=bull.statement,
        evidence=evidence,
        counter_evidence=counter,
        conflicts=_to_conflict_models(state.get("conflicts") or []),
        invalidators=bull.invalidated_by,
        verify_at=add_trading_days(due_date, _VERIFY_TRADING_DAYS).isoformat(),
        modules=list(_MODULES),
        render=JudgmentRender(
            home=True, stock_page=False, event_page=False,
            broadcast=True, push=True, chat=True, pick_page=False,
        ),
    )
    return {
        "judgment": judgment,
        "trace": [
            {"node": "judgment_writer", "status": "ok", "judgment_id": judgment.judgment_id}
        ],
    }
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: PASS（10 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain/nodes/resolve.py tests/unit/test_brain_nodes.py
git commit -m "feat(brain): 冲突裁决与研判定稿"
```

---

### Task 9: 表达节点 `briefing_writer`

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/nodes/render.py`
- Modify: `aistock-agent-py/tests/unit/test_brain_nodes.py`（追加测试）

- [x] **Step 1: 追加失败测试**

```python
from aistock_agent.graph.brain.nodes import render
from aistock_agent.utils.brief_contract import validate_brief_v1


def _judgment_fixture():
    from tests.unit.test_judgment_contract import _payload
    from aistock_agent.schemas.judgment import Judgment

    return Judgment.model_validate(_payload())


def test_judgment_to_brief_passes_contract_and_keeps_thesis():
    judgment = _judgment_fixture()
    brief = render.judgment_to_brief(judgment)
    assert validate_brief_v1(brief) is not None
    item = brief["items"][0]
    assert item["conclusion"] == judgment.thesis
    assert item["confidence"] == "medium"
    assert "看多" in item["title"]


@pytest.mark.asyncio
async def test_briefing_writer_degrades_without_judgment():
    update = await render.briefing_writer({"as_of": "2026-11-25", "judgment": None})
    brief = update["trace"][0]["brief"]
    assert brief["degraded"] is True
    assert brief["items"] == []
    assert update["trace"][0]["status"] == "degraded"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: FAIL — `ImportError: cannot import name 'render'`

- [x] **Step 3: 写实现**

```python
"""表达层：Judgment → brief.v1（agent-py 内部受控简报契约）。

与 app-api 的 briefing.v1 区分：后者是前端公开信封
（GET /api/agent/briefing/:slot/:date，sections 已预留 judgment_id / claim_ids），
本期不改；P3 出口切换时再把 brief.v1 映射成 briefing.v1 投影，
不直接把 brief.v1 暴露给前端。

confidence 在契约里是文本档位，这里由同一 float 确定性映射，
保证 brief 与 API 返回不会出现两套置信口径。
"""

from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import Judgment
from aistock_agent.utils.brief_contract import build_degraded_brief, validate_brief_v1

_DIRECTION_LABEL = {"bullish": "看多", "bearish": "看空", "neutral": "中性"}
_MAX_BRIEF_EVIDENCE = 3


def confidence_label(confidence: float) -> str:
    if confidence >= 0.7:
        return "high"
    if confidence >= 0.5:
        return "medium"
    return "low"


def judgment_to_brief(judgment: Judgment) -> dict[str, object]:
    evidence = [*judgment.evidence, *judgment.counter_evidence][:_MAX_BRIEF_EVIDENCE]
    return {
        "schema_version": "brief.v1",
        "brief_type": "brain_judgment",
        "as_of": judgment.as_of,
        "degraded": False,
        "missing_sources": [],
        "items": [
            {
                "title": f"{judgment.subject} · {_DIRECTION_LABEL[judgment.direction]}",
                "conclusion": judgment.thesis,
                "evidence": [
                    {
                        "report_type": "judgment_evidence",
                        "id": item.evidence_id,
                        "data_source": item.source,
                        "created_at": item.published_at,
                    }
                    for item in evidence
                ],
                "as_of": judgment.as_of,
                "confidence": confidence_label(judgment.confidence),
                "uncertainty": "；".join(judgment.invalidators),
            }
        ],
    }


async def briefing_writer(state: BrainState) -> dict[str, object]:
    judgment = state.get("judgment")
    as_of = state["as_of"]

    if judgment is None:
        brief = build_degraded_brief(
            brief_type="brain_judgment", as_of=as_of, missing_sources=["judgment"]
        )
        status = "degraded"
    else:
        brief = judgment_to_brief(judgment)
        if validate_brief_v1(brief) is None:
            brief = build_degraded_brief(
                brief_type="brain_judgment", as_of=as_of, missing_sources=["brief_contract_invalid"]
            )
            status = "degraded"
        else:
            status = "ok"

    return {
        "trace": [{"node": "briefing_writer", "status": status, "brief": brief}],
        "render_targets": ["home", "broadcast", "chat"],
    }
```

- [x] **Step 4: 运行确认通过**

Run: `pytest tests/unit/test_brain_nodes.py -v`
Expected: PASS（12 passed）

- [x] **Step 5: 提交**

```bash
git add src/aistock_agent/graph/brain/nodes/render.py tests/unit/test_brain_nodes.py
git commit -m "feat(brain): briefing_writer 复用 brief.v1"
```

---

### Task 10: 主图装配 + `run_orchestrator` 端到端

**Files:**
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/builder.py`
- Create: `aistock-agent-py/src/aistock_agent/graph/brain/orchestrator.py`
- Test: `aistock-agent-py/tests/integration/test_brain_graph.py`

- [x] **Step 1: 先写失败测试**

```python
"""端到端：fixture 数据跑完整条样板链（不碰网络、不写库）。"""

import asyncio

import pytest

from aistock_agent.graph.brain import builder, orchestrator
from aistock_agent.graph.brain.nodes import perception
from aistock_agent.utils.brief_contract import validate_brief_v1

ROWS = [
    {"trade_date": "2026-11-21", "close": 3180.0, "high": 3195.0, "pct_chg": -0.42},
    {"trade_date": "2026-11-24", "close": 3190.0, "high": 3205.0, "pct_chg": 0.31},
    {"trade_date": "2026-11-25", "close": 3210.0, "high": 3220.0, "pct_chg": 0.63},
]


def test_default_subgraph_is_registered():
    assert "insight_research" in builder.registered_subgraphs()


@pytest.mark.asyncio
async def test_run_orchestrator_full_chain(monkeypatch):
    async def _rows(code: str, days: int):
        return ROWS

    monkeypatch.setattr(perception, "_load_index_rows", _rows)

    result = await orchestrator.run_orchestrator(
        subject_code="000001", subject="上证指数", as_of="2026-11-25", persist=False
    )

    assert result.partial is False
    assert result.errors == []
    judgment = result.judgment
    assert judgment is not None
    assert judgment.judgment_id == "jdg_20261125_000001"
    assert judgment.direction == "bullish"
    assert judgment.verify_at == "2026-12-07"
    assert len(judgment.evidence) == 3
    assert judgment.counter_evidence[0].evidence_id == "ev_idx_high_20261125"
    assert validate_brief_v1(result.brief) is not None
    assert result.brief["items"][0]["conclusion"] == judgment.thesis


@pytest.mark.asyncio
async def test_run_orchestrator_returns_partial_on_timeout(monkeypatch):
    class _SlowGraph:
        async def ainvoke(self, initial):
            await asyncio.sleep(0.5)
            return initial

    monkeypatch.setattr(orchestrator, "build_brain_graph", lambda: _SlowGraph())

    result = await orchestrator.run_orchestrator(as_of="2026-11-25", timeout_s=0.01, persist=False)
    assert result.partial is True
    assert result.errors == ["timeout"]
    assert result.judgment is None


@pytest.mark.asyncio
async def test_run_orchestrator_degrades_when_data_missing(monkeypatch):
    async def _rows(code: str, days: int):
        return []

    monkeypatch.setattr(perception, "_load_index_rows", _rows)

    result = await orchestrator.run_orchestrator(as_of="2026-11-25", persist=False)
    assert result.partial is False
    assert result.judgment is None
    assert result.brief["degraded"] is True
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/integration/test_brain_graph.py -v`
Expected: FAIL — `ModuleNotFoundError: aistock_agent.graph.brain.builder`

- [x] **Step 3: 写 `builder.py`**

```python
"""主图装配器 —— 组员只在这里挂子图，不改主图骨架。

插槽规则（C 段分发给组员时以此为准）：
1. 子图必须用 BrainState 作为 state schema；
2. 子图只允许写 evidence / claims / conflicts / method_prior / trace / cost / render_targets；
3. 子图不得写 judgment（定稿权只在 judgment_writer）；
4. 通过 register_subgraph("名字", 工厂函数) 注册，主图按注册顺序串行执行。
"""

from collections.abc import Callable

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from aistock_agent.graph.brain.nodes.debate import bear_researcher, bull_researcher
from aistock_agent.graph.brain.nodes.perception import market_perception
from aistock_agent.graph.brain.nodes.render import briefing_writer
from aistock_agent.graph.brain.nodes.research import insight_research
from aistock_agent.graph.brain.nodes.resolve import conflict_resolver, judgment_writer
from aistock_agent.graph.brain.state import BrainState

SubgraphFactory = Callable[[], CompiledStateGraph]

_SUBGRAPHS: dict[str, SubgraphFactory] = {}


def register_subgraph(name: str, factory: SubgraphFactory) -> None:
    """注册研究子图；同 name 覆盖，便于本地迭代。"""
    _SUBGRAPHS[name] = factory


def registered_subgraphs() -> dict[str, SubgraphFactory]:
    return dict(_SUBGRAPHS)


def build_insight_research_subgraph() -> CompiledStateGraph:
    """市场研判子图（组长负责的样板，可独立编译与单测）。"""
    graph = StateGraph(BrainState)
    graph.add_node("insight_research", insight_research)
    graph.add_node("bull_researcher", bull_researcher)
    graph.add_node("bear_researcher", bear_researcher)
    graph.add_node("conflict_resolver", conflict_resolver)
    graph.add_edge(START, "insight_research")
    graph.add_edge("insight_research", "bull_researcher")
    graph.add_edge("bull_researcher", "bear_researcher")
    graph.add_edge("bear_researcher", "conflict_resolver")
    graph.add_edge("conflict_resolver", END)
    return graph.compile()


register_subgraph("insight_research", build_insight_research_subgraph)


def build_brain_graph() -> CompiledStateGraph:
    graph = StateGraph(BrainState)
    graph.add_node("market_perception", market_perception)

    previous = "market_perception"
    for name, factory in registered_subgraphs().items():
        graph.add_node(name, factory())
        graph.add_edge(previous, name)
        previous = name

    graph.add_node("judgment_writer", judgment_writer)
    graph.add_node("briefing_writer", briefing_writer)
    graph.add_edge(previous, "judgment_writer")
    graph.add_edge("judgment_writer", "briefing_writer")
    graph.add_edge(START, "market_perception")
    graph.add_edge("briefing_writer", END)
    return graph.compile()
```

- [x] **Step 4: 写 `orchestrator.py`**

```python
"""run_orchestrator —— 智慧大脑唯一对外入口（P1）。

职责边界：装配 + 超时 + 落账 + 结果整形。业务判断一律在节点里，
入口不写业务分支，保证组员接入子图后入口零改动。
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any

import structlog

from aistock_agent.graph.brain.builder import build_brain_graph
from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import Judgment
from aistock_agent.services.judgment_ledger import write_judgment
from aistock_agent.utils.date import shanghai_today

logger = structlog.get_logger()

DEFAULT_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class BrainRunResult:
    run_id: str
    partial: bool
    judgment: Judgment | None
    brief: dict[str, object] | None
    record_id: int | None
    errors: list[str] = field(default_factory=list)


def _extract_brief(state: dict[str, Any]) -> dict[str, object] | None:
    """brief 由 briefing_writer 写进 trace，逆序取最后一条（重跑时以最新为准）。"""
    for item in reversed(state.get("trace") or []):
        brief = item.get("brief")
        if isinstance(brief, dict):
            return brief
    return None


async def run_orchestrator(
    *,
    subject_code: str = "000001",
    subject: str = "上证指数",
    as_of: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    persist: bool = True,
) -> BrainRunResult:
    as_of = as_of or shanghai_today().isoformat()
    run_id = f"run_{as_of}_{subject_code}"
    initial: BrainState = {
        "run_id": run_id,
        "subject_code": subject_code,
        "subject": subject,
        "as_of": as_of,
        "mode": "full",
    }

    try:
        state = await asyncio.wait_for(build_brain_graph().ainvoke(initial), timeout=timeout_s)
    except TimeoutError:
        logger.warning("brain_run_timeout", run_id=run_id, timeout_s=timeout_s)
        return BrainRunResult(
            run_id=run_id, partial=True, judgment=None, brief=None, record_id=None, errors=["timeout"]
        )

    judgment: Judgment | None = state.get("judgment")
    brief = _extract_brief(state)

    record_id: int | None = None
    if judgment is not None and persist:
        try:
            record = await write_judgment(judgment)
            raw_id = record.get("id") if record else None
            record_id = int(raw_id) if isinstance(raw_id, (int, str)) else None
        except Exception as exc:  # 落账失败不吞结论：返回 partial 让调用方降级展示
            logger.exception("brain_ledger_write_failed", run_id=run_id)
            return BrainRunResult(
                run_id=run_id,
                partial=True,
                judgment=judgment,
                brief=brief,
                record_id=None,
                errors=[f"ledger_write_failed: {exc}"],
            )

    return BrainRunResult(
        run_id=run_id, partial=False, judgment=judgment, brief=brief, record_id=record_id, errors=[]
    )
```

- [x] **Step 5: 运行确认通过**

Run: `pytest tests/integration/test_brain_graph.py -v`
Expected: PASS（4 passed）

- [x] **Step 6: 提交**

```bash
git add src/aistock_agent/graph/brain/builder.py src/aistock_agent/graph/brain/orchestrator.py tests/integration/test_brain_graph.py
git commit -m "feat(brain): 主图装配与 run_orchestrator 样板链跑通"
```

---

### Task 11: 对外触发入口 `POST /api/agent/brain/run` 与 `brain_enabled` 开关

**为什么先做开关**：A/B 段由组长独占开发，组员在别的分支并行干活。`brain_enabled` 默认 `False`，
未开启时入口直接 404（对外等于「不存在」），避免半成品被 Node 侧或其他服务误调。
只有样板链在真实环境跑通、Task 12 评测达标后，组长才在 `.env.{APP_ENV}` 里打开。

**Files:**
- Modify: `aistock-agent-py/src/aistock_agent/config.py:140`（插在 `internal_api_token` 之后）
- Modify: `aistock-agent-py/src/aistock_agent/api/routes.py`（import 区 + 文件末尾新增路由）
- Test: `aistock-agent-py/tests/e2e/test_brain_run_api.py`

- [x] **Step 1: 写失败测试**

```python
"""POST /api/agent/brain/run —— 开关 + 鉴权 + 响应整形（B 段）。

鉴权复用 ``api.deps.verify_internal_token``（与 /chat/message 同一套 403 语义）；
关闭态返回 404，开启态透传 BrainRunResult 的六个字段。
"""
import httpx
import pytest

from aistock_agent.api import routes as routes_module
from aistock_agent.config import settings
from aistock_agent.graph.brain.orchestrator import BrainRunResult
from aistock_agent.main import app

_URL = "/api/agent/brain/run"
_HEADERS = {"X-Internal-Token": settings.internal_api_token}


async def _post(headers: dict[str, str] | None = None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(_URL, json={"subject_code": "000001"}, headers=headers or {})


@pytest.mark.asyncio
async def test_brain_run_hidden_when_disabled(monkeypatch):
    """关闭态对外表现为 404，且绝不执行主图。"""
    monkeypatch.setattr(settings, "brain_enabled", False)

    async def boom(**kwargs):
        raise AssertionError("disabled 时不得调用 run_orchestrator")

    monkeypatch.setattr(routes_module, "run_orchestrator", boom)
    resp = await _post(_HEADERS)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_brain_run_requires_token(monkeypatch):
    """开启态仍受 X-Internal-Token 保护。"""
    monkeypatch.setattr(settings, "brain_enabled", True)
    resp = await _post()
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_brain_run_returns_result(monkeypatch):
    """开启态 + 正确 token：透传 run_id/partial/record_id/errors/judgment/brief。"""
    monkeypatch.setattr(settings, "brain_enabled", True)
    captured: dict[str, object] = {}

    async def fake_run(**kwargs) -> BrainRunResult:
        captured.update(kwargs)
        return BrainRunResult(
            run_id="run_2026-11-25_000001",
            partial=False,
            judgment=None,
            brief={"schema_version": "brief.v1", "brief_type": "judgment"},
            record_id=42,
            errors=[],
        )

    monkeypatch.setattr(routes_module, "run_orchestrator", fake_run)
    resp = await _post(_HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == "run_2026-11-25_000001"
    assert body["record_id"] == 42
    assert body["partial"] is False
    assert body["errors"] == []
    assert body["judgment"] is None
    assert body["brief"]["schema_version"] == "brief.v1"
    assert captured["subject_code"] == "000001"
```

- [x] **Step 2: 运行确认失败**

Run: `pytest tests/e2e/test_brain_run_api.py -v`
Expected: FAIL — `test_brain_run_returns_result` 得到 404（路由还不存在）；另两条恰好 404/403 通过。
> 说明：这是「测试先红」的正常形态——第三条用例锁住响应契约，缺实现时它必须红。

- [x] **Step 3: 加开关字段**

修改 `src/aistock_agent/config.py`，在 `internal_api_token` 之后插入两行：

```python
    # 内网鉴权
    internal_api_token: str = "change-me-in-production"

    # 智慧大脑总开关：默认关闭；关闭时 /brain/run 返回 404（B 段组长独占验证期）
    brain_enabled: bool = False
```

- [x] **Step 4: 加路由**

先在 `src/aistock_agent/api/routes.py` 的 import 区（`from aistock_agent.graph.chat_builder import compile_chat_graph` 之后）加一行：

```python
from aistock_agent.graph.brain.orchestrator import run_orchestrator
```

再在文件末尾追加：

```python
class BrainRunRequest(BaseModel):
    """智慧大脑触发入参（P1 只支持指数主体；个股/板块由 C 段子图接入后扩展）。"""

    subject_code: str = "000001"
    subject: str = "上证指数"
    as_of: str | None = None


@router.post("/brain/run")
async def trigger_brain_run(
    body: BrainRunRequest | None = None,
    _: None = Depends(verify_internal_token),
) -> dict[str, object]:
    """智慧大脑唯一对外入口：跑主图 → 落账 → 返回研判 + brief。

    开关语义：``brain_enabled=False`` 时返回 404，让未验证的样板链在环境里"不存在"，
    避免 Node 侧或其他服务误接；开启动作由组长在 B 段验收后改 .env 完成。
    不做业务分支——业务判断全在节点内，保证组员接入子图后本入口零改动。
    """
    if not settings.brain_enabled:
        raise HTTPException(status_code=404, detail="brain not enabled")

    req = body or BrainRunRequest()
    result = await run_orchestrator(
        subject_code=req.subject_code, subject=req.subject, as_of=req.as_of
    )
    return {
        "run_id": result.run_id,
        "partial": result.partial,
        "record_id": result.record_id,
        "errors": result.errors,
        "judgment": result.judgment.model_dump(mode="json") if result.judgment else None,
        "brief": result.brief,
    }
```

> 为什么不套 `{code, data}` 信封：本服务现有内部路由（如 `/briefing/morning/trigger`）
> 一律直接返回 dict，信封由 Node 侧统一包装。这里跟随既有风格，避免引入第二套响应约定。

- [x] **Step 5: 运行确认通过**

Run: `pytest tests/e2e/test_brain_run_api.py -v`
Expected: PASS（3 passed）

Run: `pytest tests/e2e/test_brain_run_api.py tests/e2e/test_chat_message_auth.py -q`
Expected: PASS（7 passed）——确认新增 import 没打坏既有鉴权行为。

- [x] **Step 6: 提交**

```bash
git add src/aistock_agent/config.py src/aistock_agent/api/routes.py tests/e2e/test_brain_run_api.py
git commit -m "feat(brain): 新增 brain_enabled 开关与 POST /api/agent/brain/run 触发入口"
```

---

### Task 12: 归因规则评测集与离线评测脚本

**评测边界（务必看清）**：本任务只评测**纯规则函数** `classify_primary_cause` 的规则表，
不启动 LangGraph、不打真实行情，所以能离线跑、能进 CI；它回答的是"归因规则本身对不对"。
spec 里的 `old_path_judgment_rate / new_path_judgment_rate`（旧路径 0/24、新路径 24/24）**不在本脚本内**，
由 Task 10 的 `tests/integration/test_brain_graph.py` 覆盖（整图跑一遍、断言产出 judgment 且 brief 合契约），
避免在离线脚本里 mock 图执行。板块/个股真实证据链属 C 段组员接入范围。

**Files:**
- Create: `aistock-agent-py/tests/fixtures/brain_eval_cases.json`
- Create: `aistock-agent-py/scripts/eval_brain.py`
- Test: `aistock-agent-py/tests/unit/test_brain_eval_cases.py`

- [x] **Step 1: 写评测集（24 题：market / sector / stock 各 8 题）**

```json
[
  {"id": "m01", "market_pct": -0.5, "sector_pct": -0.6, "stock_pct": -0.4, "expected": "market"},
  {"id": "m02", "market_pct": 0.8, "sector_pct": 0.9, "stock_pct": 0.7, "expected": "market"},
  {"id": "m03", "market_pct": -1.2, "sector_pct": -1.5, "stock_pct": -1.0, "expected": "market"},
  {"id": "m04", "market_pct": 1.5, "sector_pct": 2.0, "stock_pct": 1.8, "expected": "market"},
  {"id": "m05", "market_pct": 0.2, "sector_pct": 0.9, "stock_pct": -0.5, "expected": "market"},
  {"id": "m06", "market_pct": -2.0, "sector_pct": -2.5, "stock_pct": -2.8, "expected": "market"},
  {"id": "m07", "market_pct": 0.5, "sector_pct": null, "stock_pct": null, "expected": "market"},
  {"id": "m08", "market_pct": -3.5, "sector_pct": -4.0, "stock_pct": -3.2, "expected": "market"},
  {"id": "s01", "market_pct": 0.3, "sector_pct": 2.0, "stock_pct": 1.2, "expected": "sector"},
  {"id": "s02", "market_pct": -0.4, "sector_pct": -2.5, "stock_pct": -1.0, "expected": "sector"},
  {"id": "s03", "market_pct": 1.0, "sector_pct": 3.5, "stock_pct": 2.0, "expected": "sector"},
  {"id": "s04", "market_pct": -1.0, "sector_pct": 0.2, "stock_pct": -0.5, "expected": "sector"},
  {"id": "s05", "market_pct": 0.0, "sector_pct": -1.5, "stock_pct": -1.2, "expected": "sector"},
  {"id": "s06", "market_pct": 2.0, "sector_pct": 4.0, "stock_pct": 2.7, "expected": "sector"},
  {"id": "s07", "market_pct": -0.8, "sector_pct": 0.5, "stock_pct": -0.6, "expected": "sector"},
  {"id": "s08", "market_pct": 0.6, "sector_pct": 2.2, "stock_pct": 2.4, "expected": "sector"},
  {"id": "k01", "market_pct": 0.2, "sector_pct": 0.5, "stock_pct": 5.0, "expected": "stock"},
  {"id": "k02", "market_pct": -0.3, "sector_pct": -0.6, "stock_pct": -6.2, "expected": "stock"},
  {"id": "k03", "market_pct": 1.0, "sector_pct": 2.5, "stock_pct": 4.5, "expected": "stock"},
  {"id": "k04", "market_pct": -1.5, "sector_pct": -2.0, "stock_pct": 2.0, "expected": "stock"},
  {"id": "k05", "market_pct": 0.0, "sector_pct": 0.4, "stock_pct": -3.1, "expected": "stock"},
  {"id": "k06", "market_pct": 0.9, "sector_pct": 2.0, "stock_pct": 9.9, "expected": "stock"},
  {"id": "k07", "market_pct": -0.2, "sector_pct": null, "stock_pct": -4.0, "expected": "stock"},
  {"id": "k08", "market_pct": 1.8, "sector_pct": 3.9, "stock_pct": 5.5, "expected": "stock"}
]
```

> 用例设计口径：market 组 `|sector−market| < 1.0` 且 `|stock−market| < 3.0`；
> sector 组 `|sector−market| >= 1.0` 且 `|stock−market| < 3.0`；
> stock 组 `|stock−market| >= 3.0`（含 `k08` 的「个股优先于板块」争用题）。

- [x] **Step 2: 写失败测试**

```python
"""评测集合法性 + 归因规则准确率门槛（B 段）。"""
import json
from pathlib import Path

from aistock_agent.graph.brain.nodes.research import classify_primary_cause

_CASES = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "brain_eval_cases.json").read_text(
        encoding="utf-8"
    )
)


def test_cases_are_well_formed():
    assert len(_CASES) == 24
    assert {c["expected"] for c in _CASES} == {"market", "sector", "stock"}
    assert all(c["market_pct"] is not None for c in _CASES)
    ids = [c["id"] for c in _CASES]
    assert len(set(ids)) == len(ids)


def test_attribution_rule_accuracy_above_threshold():
    hits = sum(
        classify_primary_cause(
            market_pct=c["market_pct"],
            sector_pct=c["sector_pct"],
            stock_pct=c["stock_pct"],
        )
        == c["expected"]
        for c in _CASES
    )
    assert hits / len(_CASES) >= 0.9
```

Run: `pytest tests/unit/test_brain_eval_cases.py -v`
Expected: FAIL — `FileNotFoundError: ...brain_eval_cases.json`（Step 1 先只写测试时）。

- [x] **Step 3: 先落评测集文件，再跑一次**

把 Step 1 的 JSON 写入 `tests/fixtures/brain_eval_cases.json`，重跑：`pytest tests/unit/test_brain_eval_cases.py -v`
Expected: PASS（2 passed）——规则表在 Task 6 已实现，本任务只补评测资产。

- [x] **Step 4: 写离线评测脚本**

```python
"""智慧大脑离线规则评测（B 段）。

只跑纯规则函数 ``classify_primary_cause``：不启动 LangGraph、不打真实行情，
可离线执行、可进 CI。评测集为 ``tests/fixtures/brain_eval_cases.json``（24 题）。

用法（在 aistock-agent-py 下）：
    python scripts/eval_brain.py
    python scripts/eval_brain.py --json

退出码：评测集全部合法且 attribution_rule_accuracy >= 0.9 → 0，否则 1。

注：spec 的 old_path_judgment_rate / new_path_judgment_rate 由
``tests/integration/test_brain_graph.py`` 覆盖（整图 + 契约断言），此处不重复跑图。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES_PATH = ROOT / "tests" / "fixtures" / "brain_eval_cases.json"

sys.path.insert(0, str(ROOT / "src"))

from aistock_agent.graph.brain.nodes.research import classify_primary_cause  # noqa: E402

_ALLOWED = {"market", "sector", "stock"}
_THRESHOLD = 0.9


def _opt_float(value: object) -> float | None:
    return None if value is None else float(value)  # type: ignore[arg-type]


def evaluate() -> dict[str, object]:
    cases: list[dict[str, object]] = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    contract_pass = 0
    correct = 0
    failures: list[dict[str, object]] = []

    for case in cases:
        if case.get("expected") not in _ALLOWED:
            failures.append({"id": case.get("id"), "reason": "bad_expected"})
            continue
        contract_pass += 1
        actual = classify_primary_cause(
            market_pct=float(case["market_pct"]),  # type: ignore[arg-type]
            sector_pct=_opt_float(case.get("sector_pct")),
            stock_pct=_opt_float(case.get("stock_pct")),
        )
        if actual == case["expected"]:
            correct += 1
        else:
            failures.append(
                {"id": case.get("id"), "expected": case["expected"], "actual": actual}
            )

    total = len(cases)
    return {
        "total": total,
        "contract_pass": contract_pass,
        "attribution_rule_accuracy": round(correct / total, 4) if total else 0.0,
        "failures": failures,
    }


def main() -> int:
    metrics = evaluate()
    if "--json" in sys.argv:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
    else:
        print(
            f"total={metrics['total']} contract_pass={metrics['contract_pass']} "
            f"attribution_rule_accuracy={metrics['attribution_rule_accuracy']}"
        )
        for item in metrics["failures"]:  # type: ignore[index]
            print(f"  FAIL {item}")

    ok = (
        metrics["contract_pass"] == metrics["total"]
        and float(metrics["attribution_rule_accuracy"]) >= _THRESHOLD  # type: ignore[arg-type]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

- [x] **Step 5: 跑脚本确认指标**

Run: `python scripts/eval_brain.py`
Expected: `total=24 contract_pass=24 attribution_rule_accuracy=1.0`，退出码 0。

Run: `python scripts/eval_brain.py --json`
Expected: 输出含 `"failures": []`。

- [x] **Step 6: 提交**

```bash
git add tests/fixtures/brain_eval_cases.json scripts/eval_brain.py tests/unit/test_brain_eval_cases.py
git commit -m "test(brain): 归因规则 24 题评测集与离线评测脚本"
```

---

### Task 13（C 段，交接给组员）: 子图接入规范与文档登记

**前提**：Task 1~12 全绿、`brain_enabled=true` 在环境里跑通过一次真实调用。**这是组员开始接入的分界线**：
在此之前，其他功能负责人不得改动 `graph/brain/`。

**Files:**
- Modify: `docs/智慧大脑-架构与研判契约.md`（追加一节，不新建文件）
- Modify: `aistock-agent-py/AGENTS.md`（`### Graph 拓扑` 之后新增一小节）
- Modify: `aistock-agent-py/changelog-pending.md`

- [x] **Step 1: 在 `docs/智慧大脑-架构与研判契约.md` 末尾追加「子图接入规范」**

```markdown
## 子图接入规范（P1 落地口径）

主图 `build_brain_graph()` 只有两类节点是固定的：入口 `market_perception` 与出口
`judgment_writer → briefing_writer`。中间环节全部是可插拔研究子图，按注册顺序串联。

### 4 条插槽规则

1. **只读 evidence / claims，只写 claims / evidence / trace。**
   `judgment`、`brief`、`verified_result` 是出口/校准专用：子图**禁止**写入（`verified_result`
   只能由 P3 的 `verifier` 回填，见「P2/P3 预留点」）；`method_prior` 只允许按
   `method_prior["<子图名>"]["<字段>"]` 新增自己的命名空间，禁止改 `default` 命名空间。
2. **必须能独立编译、独立单测。** 暴露 `build_<name>_subgraph() -> CompiledStateGraph`，
   并在模块级调用 `register_subgraph("<name>", build_<name>_subgraph)`。
   不得修改 `builder.py` 的装配顺序（顺序即注册顺序，模块导入顺序即执行顺序）。
3. **证据必须带溯源信封。** 用 `tools/provenance.py` 的 `ok_envelope()` / `degraded_envelope()`
   取数，再用 `envelope_to_evidence()` 落成 `schemas/judgment.py` 的 `JudgmentEvidence`；
   禁止手搓 evidence 字面量（缺 `source`/`domain`/`observed_at` 会被 `judgment_writer` 的
   多源校验判死）。
4. **失败必须降级，不得抛出中断主图。** 数据缺失/超时/契约不符一律
   `trace.append({"node": "<name>", "status": "degraded", "error": "<原因>"})` 并返回空 claims；
   整图超时由 `run_orchestrator` 的 `asyncio.wait_for` 兜底，子图不自己 sleep 重试。

### 最小注册示例

```python
# src/aistock_agent/graph/brain/nodes/sector_research.py
from langgraph.graph import END, START, StateGraph

from aistock_agent.graph.brain.builder import register_subgraph
from aistock_agent.graph.brain.state import BrainState
from aistock_agent.schemas.judgment import JudgmentClaim
from aistock_agent.tools.provenance import envelope_to_evidence, ok_envelope


async def sector_research(state: BrainState) -> dict[str, object]:
    envelope = await ok_envelope(
        domain="sector", source="ths_daily", subject=state["subject"], as_of=state["as_of"]
    )
    evidence = envelope_to_evidence(envelope)
    if evidence is None:
        return {"trace": [{"node": "sector_research", "status": "degraded", "error": "no_data"}]}
    claim = JudgmentClaim(
        claim_id=f"clm_sector_{evidence.evidence_id}",
        subject=state["subject"],
        kind="sector",
        statement=evidence.claim,
        evidence_ids=[evidence.evidence_id],
        confidence=0.6,
        invalidated_by=["板块指数收盘跌破 20 日线"],
        produced_by="sector_research",
    )
    return {
        "evidence": [evidence],
        "claims": [claim],
        "trace": [{"node": "sector_research", "status": "ok"}],
    }


def build_sector_research_subgraph():
    graph = StateGraph(BrainState)
    graph.add_node("sector_research", sector_research)
    graph.add_edge(START, "sector_research")
    graph.add_edge("sector_research", END)
    return graph.compile()


register_subgraph("sector_research", build_sector_research_subgraph)
```

### 接入自检清单（提交 PR 前逐条打勾）

- [ ] 子图能单独 `pytest tests/unit/test_<name>_subgraph.py` 通过（不依赖主图）
- [ ] `build_brain_graph()` 节点数比接入前多 1，且 `python -c "from aistock_agent.graph.brain.builder import registered_subgraphs; print(list(registered_subgraphs()))"` 能看到自己的名字
- [ ] `pytest tests/integration/test_brain_graph.py -q` 仍全绿（出口契约没被打破）
- [ ] 子图代码里没有对 `judgment` / `brief` 的写回（人工检查 `return {"judgment": ...}` / `return {"brief": ...}` 均不存在）
- [ ] 降级路径有单测（数据源返回 None 时 trace 出现 `status="degraded"`）
```

- [x] **Step 2: 在 `aistock-agent-py/AGENTS.md` 的 `### Graph 拓扑` 之后新增一节**

```markdown
### 智慧大脑主图（brain，P1 样板，2026-11-25）

入口 `POST /api/agent/brain/run`（`brain_enabled=false` 时 404）。主图 = 入口感知 + 可插拔研究子图
+ 固定出口（`judgment_writer → briefing_writer`）：

```
START → market_perception
  → [已注册研究子图，按 register_subgraph 注册顺序串联，当前仅 insight_research]
  → judgment_writer（产 judgment，写账本 source_type="judgment"）
  → briefing_writer（judgment → brief.v1）
  → END
```

- 代码：`graph/brain/{state,builder,orchestrator}.py` + `graph/brain/nodes/*`；契约 `schemas/judgment.py`；
  账本 `services/judgment_ledger.py`（零迁移复用 `/internal/predictions`，`source_type="judgment"`）。
- 硬约束：子图只读 evidence/claims、只写 claims/evidence/trace；`judgment`/`brief` 仅出口节点可写；
  未落账不得渲染；`confidence>=0.7` 必须 ≥2 独立来源（否则 `judgment.py` 自动降到 0.69 并记冲突）。
- 接入规范见 `docs/智慧大脑-架构与研判契约.md`「子图接入规范」。
- 评测：`python scripts/eval_brain.py`（24 题归因规则集，阈值 0.9）。
- 已知边界（P1 不做）：`render` 只出 `brief.v1`，七出口分发、板块/个股真实证据链、旧链路口径对齐均在后续期。
```

- [x] **Step 3: 追加修改记录**

在 `aistock-agent-py/changelog-pending.md` 末尾追加（沿用文件已有格式；若文件不存在则跳过并在 PR 说明里注明）：

```markdown
## 2026-11-25 智慧大脑 P1 骨架 + 市场研判样板链

- 新增 `schemas/judgment.py`：研判契约 `Judgment`（含 `verify_at=due+3 交易日`、单源高置信自动降级）。
- 新增 `graph/brain/`：`BrainState` 8 通道 + reducer、`register_subgraph` 插槽、`run_orchestrator`。
- 新增 `graph/brain/nodes/`：`market_perception`、`insight_research`、`bull/bear_researcher`、
  `conflict_resolver`、`judgment_writer`、`briefing_writer`。
- 新增 `tools/provenance.py`：`ToolEnvelope` + 证据溯源信封。
- 新增 `services/judgment_ledger.py`：研判落账（复用 `/internal/predictions`，零迁移）。
- 修改 `services/prediction_validator.py`：跳过 `source_type=="judgment"` 的记录。
- 修改 `config.py` / `api/routes.py`：`brain_enabled` 开关 + `POST /api/agent/brain/run`。
- 新增 `tests/fixtures/brain_eval_cases.json` + `scripts/eval_brain.py`：24 题归因规则评测。
- 新增 `docs/智慧大脑-架构与研判契约.md`「子图接入规范」章节（组员接入依据）。
```

- [x] **Step 4: 验证文档与代码口径一致**

Run: `pytest tests/unit/test_brain_eval_cases.py tests/integration/test_brain_graph.py tests/e2e/test_brain_run_api.py -q`
Expected: PASS（9 passed）

Run: `git diff --stat`
Expected: 三份文档均在 diff 中，且 `src/` 无新增改动（本任务只改文档）。

- [x] **Step 5: 提交并分发**

```bash
git add docs/智慧大脑-架构与研判契约.md aistock-agent-py/AGENTS.md aistock-agent-py/changelog-pending.md
git commit -m "docs(brain): 子图接入规范与 AGENTS/changelog 登记"
```

> 提交后组长把三样东西发给各功能负责人：本 plan 的 Task 1~12（已实现代码即参考实现）、
> 上面这份「子图接入规范」、以及 `graph/brain/nodes/research.py` 作为样板。

---

## B 段 → C 段放行门槛（组长自检，全绿才分发）

1. `pytest tests/unit tests/integration/test_brain_graph.py tests/e2e/test_brain_run_api.py -q` 全绿
2. `python scripts/eval_brain.py` 退出码 0（`contract_pass=24`、`attribution_rule_accuracy>=0.9`）
3. 真实环境 `brain_enabled=true` 后 `curl -X POST -H "X-Internal-Token: $TOKEN" -H "Content-Type: application/json" -d '{"subject_code":"000001"}' http://<agent-host>:8000/api/agent/brain/run`
   返回 `record_id` 非空、`partial=false`
4. Node 侧 `GET /internal/predictions?source_id=judgment` 能查到本次记录；且证券验证器日志中
   judgment 记录被跳过（无「due_dates 缺失」类告警）
5. `brain_enabled=false` 时同一条 curl 返回 404（开关双向可用）

## 代码基线核对（2026-11-25 拉取后）

> 背景：计划写完后仓库又拉取了新代码（app-api `briefing.v1` 统一出口、事件节点映射按日期批量、
> agent-py 热点候选生成与复盘修复）。本节记录**逐项核对结果**，避免执行时对着旧行号/旧契约改错。

**结论：计划里的文件路径、函数签名、插入行号、账本契约全部仍然成立；只有 2 处表述已修正**
（Task 9 的 `brief.v1`/`briefing.v1` 命名、附录 MCRE 行改为复用现成接口），其余任务不变。

| 计划假设 | 核对结果 |
|---|---|
| 18 个新建文件均不存在，`graph/brain/` 需从零建 | ✅ 全部不存在，无命名冲突 |
| `prediction_validator.run_once()` 在文件末尾，judgment 守卫插在类型守卫之后 | ✅ `run_once` L1023，`if not isinstance(record_id, int)` L1057（Task 4 写「L1057 之后」） |
| `config.py` 无 `brain_enabled`，`internal_api_token` 已存在 | ✅ 仅 `internal_api_token` L140 |
| `routes.py` 的 router 由 `main.py` 挂到 `/api/agent` | ✅ `main.py` L202 |
| `utils/date.py` 提供 `add_trading_days` / `shanghai_today` | ✅ L60 / L103 |
| `utils/brief_contract.py` 提供 `validate_brief_v1` / `build_degraded_brief` | ✅ L152 / L174，`missing_sources` 非空校验与 Task 9 调用一致 |
| `scheduler.py` / `task_runner.py` / `task_store.py` / `agents/registry.py` 可复用 | ✅ 均存在 |
| `prediction/internalRouter.ts` 四键契约未变（零迁移前提） | ✅ 必填仍为 `source_type/source_id/schema_version/prediction/due_dates` |
| `AGENTS.md` 有 `### Graph 拓扑` 可挂新模块条目 | ✅ L74 |

**拉取带来的 3 个新资产（不改计划，但 C 段应直接用）**

1. **app-api `briefingEnvelope.ts` + `GET /api/agent/briefing/:slot/:date`**（2026-11-22）：
   前端公开的 `briefing.v1` 信封，`sections[]` 已预留 `judgment_id` 与 `claim_ids`。
   → 这是 P3 出口的目标契约，**不要另造一套**；P1 只在 agent-py 内产 `brief.v1`。
2. **`GET /internal/event-node-mappings?date=YYYY-MM-DD`**（2026-11-23，`causal/eventNodeMappingService.ts`）：
   MCRE 事件→行业节点按日期批量查询。→ C 段 `event_perception` 直接消费，不必自建映射表。
3. **agent-py `services/candidate_generation.py` 与热点历史改动**（2026-11-24）：
   属选股链路，与 P1 骨架无交集，本期不纳入。

---

## 已知边界（本期不做，避免组员误解范围）

- `render` 只产出 `brief.v1`（agent-py 内部受控简报），七出口（home/stock_page/event_page/broadcast/push/chat/pick_page）分发属于后续期。
- **不碰既有公开出口**：app-api `GET /api/agent/briefing/:slot/:date`（`briefing.v1` 信封）本期零改动；
  P3 才把 judgment 映射进 `sections[].judgment_id / claim_ids`（这两个字段 2026-11-22 已预留）。
- 板块/个股真实证据链未接入：`insight_research` 目前只消费大盘证据，`primary_cause` 落地为 `market`。
- 旧链路（supervisor 多专家图）不删不改：本期是**并行新增**，`brain_enabled` 就是两者的隔离阀。
- **不做定时触发**：P1 只有 `POST /api/agent/brain/run` 手动入口，`services/scheduler.py` 的旧 job 一个都不动；
  cron → `run_orchestrator` 的接线属 P2（预留 5）。因此 P1 上线后新图**不会自动产出研判**，这是预期行为。
- **app-api 只读聚合端点本期不加**：P1 只在 agent-py 内产 `brief.v1`；首页/个股卡等聚合端点随 P3 出口切换再加（修正 ⑥）。
- 研判账本零迁移：`source_type="judgment"` 复用 `prediction_records`，不建表、不加列、不改 Node。

---

## P2/P3 预留点（现在不实现，但接口与边界已锁死）

本节不是任务，是**给组员与未来自己的边界约定**。P1 的代码不得违反，后期加能力时也不得改主图骨架。

### 预留 1：校准回路（`verifier`）的挂载位置

- **不进主图**。作为独立离线任务：`services/judgment_verifier.py` + `scripts/verify_judgments.py`，
  收盘后由 cron 触发（与现有 `prediction_validator` 同节奏）。
- 取数：`GET /internal/predictions?source_id=judgment` → 过滤 `verify_at <= shanghai_today()`
  且 `prediction.verified_result is None` 的记录。
- 判定口径：复用 `prediction_validator` 的窗口语义 `[verify_at, verify_at+3 交易日]` +
  `k_band_table.k_for("index")`，**禁止另建一套阈值**（否则同一结论两个命中口径）。
- 回写：`PUT /internal/predictions/:id/verification`（`x-internal-token`），只写
  `Judgment.verified_result`（`hit/miss/insufficient` + `actual` + `error_type`），
  **绝不改 `direction/confidence/thesis`**（出口一致性硬约束）。
- 为什么不用改主图：主图每次 run 产新 `judgment_id`；历史验证属于另一个时间尺度的任务，
  塞进主图会让「一次 run」依赖数据库历史状态，破坏可复现性。

### 预留 2：方法迭代（`method_evolver`）的版本键

- 现状：`method_prior["default"]["primary_cause"]` 是固定口径（Task 6）。
- 迭代后写：`method_prior["default"] = {"version": "v2", "primary_cause": {...}}`，
  并把 `version` 随记录落进 `prediction.methodology_version`，用于命中率分桶。
- 硬规则：**方法先验只能由 verifier 的统计结果更新**，禁止节点在单次 run 内自改
  （否则同一输入两次 run 结论不同，无法归因）。
- 灰度：新增 `method_evolver_enabled: bool = False`，与 `brain_enabled` 独立开关；
  开启后先只写候选命名空间 `method_prior["candidate"]`，人工比对后再提升为 `default`。

### 预留 3：子图内自建 `ToolNode`（组员唯一合法做法）

需要 LLM 自主选工具的子图（如后续的事件/业绩子图），在**子图内部**建 ReAct 循环，
不要把 `ToolNode` 挂到主图：

```python
# 子图内部：需要 LLM 自主选工具时
from langchain_core.tools import StructuredTool
from langgraph.prebuilt import ToolNode

from aistock_agent.tools.provenance import get_domain_tools

tools = get_domain_tools("sector")      # 复用 tools/provenance.py 的领域视图
tool_node = ToolNode(tools)             # 只存在于该子图的 StateGraph 里
```

三条约束：
1. 循环只在子图内部，主图仍是线性装配（`register_subgraph` 顺序即执行顺序）；
2. 工具输出必须经 `envelope_to_evidence()` 落成 `JudgmentEvidence` 后写 `evidence`，
   不允许把 `BaseTool` 的 `str` 直接塞进 state；
3. 每次工具调用写 `trace`（`{"node": "<name>", "tool": "<tool>", "status": "ok|degraded"}`）。

旧工具是 `BaseTool` 且返回 `str`，要拿结构化结果需包一层：

```python
def wrap_tool(name: str, fn, schema, description: str) -> StructuredTool:
    """把返回 str 的旧工具包成带 Pydantic args_schema 的 StructuredTool。"""
    return StructuredTool.from_function(
        func=fn, name=name, args_schema=schema, description=description
    )
```

> 这正是「修正 ④」的落地方式：不批量包 20+ 工具，谁用谁包，包的时候顺手补 `args_schema`。

### 预留 4：七出口分发

- 现状：`briefing_writer` 只产 `brief.v1`（单出口）。
- P3：新增**出口后置子图** `render_router`，读 `judgment.render.targets` 分发到
  home / stock_page / event_page / broadcast / push / chat / pick_page；
  `briefing_writer` 不改——它只负责「judgment → 可读文本」，分发是另一层职责。
- 硬约束仍然生效：`render.targets` 为空或账本 `record_id` 为空 → 一个出口都不发。

### 预留 5：触发层接入（cron → `run_orchestrator`）

- **P1 现状**：只有 `POST /api/agent/brain/run` 手动入口；`services/scheduler.py` 里 20+ 个 job
  仍各自调 `run_agent_task` / `run_data_task`，新图**不会被任何定时任务叫醒**。这是刻意为之，不是遗漏。
- **P2 做法**：新增 `register_brain_jobs(scheduler)`，与现有 job 并列注册，job 体只有一行
  `await run_orchestrator(trigger=BrainTrigger(source="schedule", slot="morning", ...))`，
  **不搬任何业务逻辑**；cron 表达式继续放 `config.py`，命名 `scheduler_brain_*_cron`，
  默认 `brain_enabled=false` 时 job 直接 return（不抛异常）。
- **逐模块替换**：每个模块迁移时，先加 `scheduler_brain_<module>_cron`，与旧 job 并存跑 14 天，
  对比命中率后停旧 job（对应 S1 → S3）。禁止一次性把旧 job 全删。
- **必交对齐表**：B 段放行时附「触发源 ↔ 旧 cron 一一对齐表」（触发源 / 旧 cron 配置键 / 新 job 名 /
  档位 / 是否已双跑），缺行即视为未接入。
- **不放进主图的理由**：触发是时间维度的事，塞进图会让「一次 run」依赖 wall clock，
  破坏可复现与 A/B 回放（与预留 1 同一原则）。

### 预留 6：工具带注册表 + 同 run 数据 memo

- **P1 现状**：`tools/provenance.py` 只有信封函数与领域视图；「谁允许取哪些数」没有唯一清单，
  重复取数只能靠「感知层取一次 + `evidence_id` 去重」兜住。
- **P2 工具带注册表**：`tools/registry_brain.py` 声明 `TOOL_BAND: dict[str, list[StructuredTool]]`，
  子图从注册表按域取工具，禁止直接 import 底层 `node_api`。收益：可以按工具名统计调用次数、
  重复率、失败率（工具规范 4/5），也为「同一事实被几个子图重复取」提供数据。
- **P2 同 run memo**：在 `run_orchestrator` 入口建 `dict[tuple[str, str, str], ToolEnvelope]`
  （键 = 工具名 + 参数摘要 + `as_of`），随 state 传递，run 结束即丢弃。**禁止跨 run 缓存**
  （会破坏 `as_of` 语义与可复现性）。
- **触发条件**：等 C 段至少两个子图接入、`trace` 里出现同一工具同参数的重复调用后再做；
  现在做没有第二个调用方，属于 YAGNI。
- **反面约束**：不要为此新建「统一数据中台/统一抓取服务」。设计的收敛方式是单一入口 + 取一次 +
  证据去重（原则 1 / L75 / L256），多一层中间服务等于多一份数据源。

### 三条不可逆约束（P1 必须遵守，否则后期返工）

1. `judgment_id` 全局幂等 + `verify_at` 必填（Task 1/8 已实现，测试锁定）。
2. `write_judgment()` 必须返回并透出 `record_id`，且 `run_orchestrator` 把它放进 `BrainRunResult`
   （Task 4/10 已实现）——没有 `record_id` 就无法回填验证、无法渲染。
3. 子图不得写 `judgment` / `brief` / `verified_result`，不得改 `method_prior["default"]`
   （Task 13 接入规范第 1 条已锁定）。

---

## 全部落地后，原架构怎么办

### 先厘清「原架构」是三层，本次只换中间一层

| 层 | 现状 | 本次是否替换 |
|----|------|-------------|
| 前端出口 | 各页面各自取报告接口渲染，首页/洞见/研判卡还要拼 3-6 个接口 | **本期不动**；P3 切 `judgment` 渲染（先双读）。纯行情/K 线/自选列表这类「不拼结论」的页面不在改造范围 |
| **Agent 编排层** | `graph/builder.py` supervisor 单专家图 + `services/scheduler.py` 各功能定时任务 + 各自 prompt | **被替换**（新增 `graph/brain/`，旧图冻结不再加功能）；**定时任务的 cron 与执行器保留**，只把「直连 Agent 函数」改成「产 trigger → `run_orchestrator`」 |
| 数据与账本 | app-api `/internal/*`、`prediction_records`、`prediction_validator` | **契约不动**：不建表、不加列、不改旧路由；judgment 只是新增 `source_type`，允许新增只读聚合端点（修正 ⑥） |

三个**明确保留**的资产，别误删：

1. **`graph/chat_builder.py` 与会话链路**：对话是「问一句答一句」，与研判是两张图，不存在替代关系。
2. **`tools/registry.py` 的旧工具**：`provenance.get_domain_tools()` 直接复用，是资产不是包袱（修正 ④）。
3. **`services/prediction_validator.py`**：它验证的是 `prediction_records`，加上 judgment 跳过守卫后，**同时服务新旧两条链路**，是新旧命中率对比的同一把尺子。

### 四阶段退役路线（禁止一次性删除）

| 阶段 | 动作 | 完成标志 |
|------|------|---------|
| **S0 双轨并行**（P1，现在） | 旧链路完全不动，继续服务线上；`brain_enabled=false`，新图只在测试环境跑 | B 段门槛 5 条全绿 |
| **S1 双写** | 对已迁移的模块（首批：市场研判），新链路产 `judgment` 落账，旧链路照旧出报告；前端仍读旧接口 | 连续 14 天 `partial_rate` 达标、`?source_id=judgment` 可回查完整 |
| **S2 切读（dual-read）** | 前端改为「有 `judgment` 读 `judgment`，缺失回退旧报告」；旧接口标 `deprecated` 但保留 | 前端回退次数 = 0，旧接口调用量降为 0 |
| **S3 停旧写 + 删代码** | 关掉对应模块的旧定时任务 → 删旧 prompt / 旧报告生成分支 → 旧图节点逐个下线 | `graph/builder.py` 只剩 chat 无关的兜底节点，或无引用可删 |

**退役判据（客观，不靠感觉）**：

1. 同一 subject、同一窗口，新链路命中率 **不低于** 旧链路（`prediction_records` 按 `source_type` 分组即可算）；
2. 新链路 14 天内 `partial=true` 占比 < 5%，且 `degraded` 集中在已知数据源故障；
3. 前端 0 次回退旧接口；
4. 三条不可逆约束的测试仍全绿（防止为了下线旧代码而放松契约）。

**注意**：S3 之前**不要删任何旧 prompt 或旧报告字段**。旧链路是新链路的对照基线，删了就没法证明"新架构更好"，也没法在事故时回退。

### supervisor 与定时任务的职责去哪了（会丢功能吗）

**结论：两项能力都不会消失，但「宿主」换了。** supervisor 的「单次路由」由 `run_orchestrator` 接手（设计文档 L74 原文：`run_orchestrator`「按触发源+标的+预算选择档位，并行扇出｜替代 supervisor 的单次路由」）；定时任务不是被删掉，而是**从「直接调各 Agent 函数」改成「只产统一 trigger」**（L73：触发层「只产生统一 run 触发，不直接调各 Agent 函数｜调度与图解耦」）。

| 能力 | 原实现（真实文件） | 新架构落点 | P1 状态 |
|------|-------------------|-----------|---------|
| 单次路由 | `graph/builder.py` supervisor | `run_orchestrator`：按 trigger + subject + budget 选档位、并行扇出 | ✅ Task 10 |
| Agent 声明表 | `agents/registry.py`（15 个声明、4 个仅调度） | 子图注册表 `register_subgraph()`；旧 registry 原样保留 | ✅ Task 10 |
| 时段调度（晨报/盘中/复盘/播报/验证等 20+ cron） | `services/scheduler.py`（APScheduler，cron 定义在 `config.py`，job 内部走 `run_agent_task` / `run_data_task`） | 触发层：同一个 scheduler，job 体改为 `run_orchestrator(trigger=...)` | ⚠️ **P1 未接**（见下） |
| 任务执行记录 | `services/task_runner.py` + `task_store.py` | `trace` 通道的雏形，`run_id` 贯穿 | ✅ 直接复用（L443） |
| 到期验证 | `scheduler_prediction_validate_cron` → `prediction_validator.run_once()` | 新记录交给 verifier（预留 1）；`prediction_validator` 加守卫后继续服务旧记录 | ✅ Task 4 |

**为什么 P1 不立刻换 scheduler**：先证明「一条链能跑对」，再换「谁来按时叫醒它」。P1 只有 `POST /api/agent/brain/run` 手动入口，`brain_enabled=false` 时 404，旧 cron 全量照旧 → **对线上零影响**。

**P2 接入方式（预留 5）**：在 `services/scheduler.py` 增加 `register_brain_jobs()`，只做「cron → `run_orchestrator`」的翻译，不搬任何业务逻辑；旧 job 按模块逐个替换，节奏与 S1/S3 退役表一致，禁止一次性切换。

**最容易踩的坑**：新架构最大的隐性风险不是「图不对」，而是**「没人触发」**。任务跑不跑只取决于 scheduler 里有没有对应 job，与图多完整无关。所以 P1 明确写死：**新图不带定时触发，也不会自动产出研判**；P2 接入 scheduler 前必须先交一张「触发源 ↔ 旧 cron 一一对齐表」，缺一行都不算接完。

### app-api 与前端：谁被优化、谁不动

**为什么 app-api 本期不动**，三条理由：

1. 它是**数据 owner**（设计原则 1：「app-api 仍是数据 owner，Agent 通过工具取数，不直连外部源」）。24 项工具全依赖它的稳定契约，动它的风险远大于收益。
2. 研判是「读数据 + 产结论」，不是「换数据层」。结论落账复用 `prediction_records.prediction` JSONB，**不需要新表**（修正 ①）。
3. 本期范围是「组长跑通样板链」。跨仓库改动越多，出问题时越难归因到底是架构问题还是数据层问题。

**「不动」的准确边界（修正 ⑥）**：

| 允许 | 禁止 |
|------|------|
| 新增只读聚合端点（首页结论、个股研判卡等） | 改现有 `/internal/*` 的入参/出参 |
| 新增只读查询（按 `judgment_id` 取结论） | 建表 / 加列 / 改表结构 |
| 复用现有 `/internal/predictions` 写账本 | 在 Node 侧做研判或拼结论 |
| — | Agent 越过 app-api 直连外部数据源 |

**前端哪些内容会被优化，看的是「有没有在拼结论」，不是「读不读 app-api」**：

| 前端内容类型 | 例子 | 是否被优化 | 机制 |
|---|---|---|---|
| 结论型（拼多接口） | 首页「今日结论」、洞见卡 `primary_cause`、个股研判卡、播报 | **会** | 出口层读同一 `judgment_id`，页面从「调 3-6 个接口拼结论」变成「读一个结论」（L269） |
| 报告型 | 趋势/风口/事件/业绩等报告页 | **会**（随各模块迁移） | 研究子图产 claim → 研判 → 报告由 judgment 渲染 |
| 纯数据展示 | K 线、盘口、资金流、自选列表行情 | **不会，也不该** | 这类页面本来不产结论，直接读 app-api 就是正确形态；再套一层研判只会增加延迟与不一致风险 |
| 交互/账户 | 登录、自选增删、提醒设置 | **不会** | 与研判无关 |

一句话：**只依赖 app-api 的纯数据页面不存在「各说各话」的问题，所以不需要被优化；需要优化的是那些「在前端用多个接口拼一个结论」的页面。** 落地顺序也不变：P1 只做后端出口 `brief.v1`，P3 才动前端，且先双读（有 judgment 读 judgment，缺失回退旧接口），回退次数归零后才删旧调用。

### 重复取数怎么收敛（设计文档里的四条机制）

「各功能各抓各的、数据不统一、同一事实重复抓」正是设计文档要消除的问题。它没有靠「再建一个数据中台」解决，而是靠**四条机制 + 一个账本**：

| 机制 | 设计依据 | 具体做法 | P1 状态 |
|------|---------|---------|---------|
| 1. 单一数据源 | 原则 1；§7.1 边界（L421）；工具规范 2（L256） | 只有 app-api 能连外部源；Agent 一律走工具信封，子图内禁止 `await node_api` 直取、禁止自带 requests | ✅ Task 3 信封 + Task 13 接入规范禁止直取 |
| 2. 感知层取一次，全图共用 | L75 感知层「取一次数、做一次实体链接，写成证据｜消除各模块重复取数」 | 取数只发生在感知节点，一次写成 `evidence` 进账本；研究节点读 evidence，不重复取 | ✅ Task 5/6（指数行情样板） |
| 3. 证据按 id 去重 | §4.1 `evidence` reducer「按 `evidence_id` append，去重，不覆盖」 | `evidence_id` 由「来源 + 标的 + 时间窗 + 指标」确定性生成；同一事实第二次取数命中同 id → reducer 丢弃 | ✅ Task 2 reducer |
| 4. 跨子图只读 claims | §4.2「研究子图之间只能通过只读工具 + claims 互相影响」 | 需要别人的结论就读 `claims`（如洞见读板块强度），不要重算；确需重算也不得写别人的通道 | ✅ Task 13 规范第 1 条 |

**P1 还没做、P2 补齐的两点（预留 6）**：

- **工具带注册表**：现在 `provenance.get_domain_tools()` 只是信封函数，还没有「谁能取什么」的唯一清单。P2 建 `tools/registry_brain.py`，子图只能从注册表取工具，才能统计「同一工具被重复调用几次、失败率多少」（工具规范 4/5）。
- **同 run 数据 memo**：同一 run 内相同参数的工具调用命中内存缓存（键：`tool + 参数 + as_of`），避免两个子图各调一次 `kline_query`。P1 不做的原因很实际：样板链只有一个数据源，做了没有第二个调用方来验证它对不对。

**反向提醒**：不要在 P1 就建「统一数据中台/统一抓取服务」。设计的收敛方式是「唯一入口 + 取一次 + 证据去重」，再加一层中间服务等于造出第三份数据源，反而更难对齐。真要抽，也应该等 C 段各子图接入后，按 `trace` 里统计出的真实重复调用来抽，而不是现在拍脑袋抽。

### 新架构相比原架构的优势

按四组看：**结论质量 / 工程协作 / 运行运维 / 演进与风险**。

**A. 结论质量（用户能感知的部分）**

| 维度 | 原架构（supervisor 单图 + 各功能自出报告） | 新架构（brain 主图 + 子图插槽 + judgment 契约） |
|------|------|------|
| 结论一致性 | 同一只票在不同页面可能三份结论（各自算、各自措辞） | 一个 `judgment_id` 一个结论，`direction/confidence/thesis` 各出口强制一致 |
| 归因质量 | 洞见主因只看个股自身证据，说不清「大盘带的还是板块带的」 | `market_perception` / `wind_research` 的 claim 注入同一条归因（L2.2 影响链），三类主因可区分 |
| 可解释 | 只有最终文本，证据散落在各 Agent 的上下文里 | `evidence` 带 `source/published_at/fetched_at` 信封，claim 必须挂 `evidence_ids` |
| 可验证 | 置信度是模型自评，没人回测，错了也不知道 | `verify_at = due + 3 交易日` + `verified_result` 回填，命中率可按 subject / horizon 统计 |
| 可评测 | 只能人眼看报告像不像 | 24 题规则集 + `eval_brain.py` 退出码进 CI（Task 12） |
| 冲突可见 | 模块矛盾时被 LLM 顺手抹平，看不出来 | `conflicts` 显式保留 + 高置信单源自动降档 0.69，不强行合并 |

**B. 工程与协作**

| 维度 | 原架构 | 新架构 |
|------|--------|--------|
| 并行开发 | 所有人在同一张图里加节点、改同一份 prompt，互相踩 | `register_subgraph` 插槽，一人一子图一文件，唯一共享点只有 `builder.py` 的 import 行 |
| 契约稳定性 | 靠 code review 和口头约定 | 写进 Pydantic：id 格式、单源降档、verify 窗口、`render` 七键缺一即失败 |
| 加能力成本 | 改图 + 改路由 + 改升级表 + 改前端，四处手抄 | 加能力 = 注册一个子图；改数据源 = 换信封实现，前端不动 |
| 资产复用 | 15 个 Agent 各写各的取数与重试 | `agents/registry.py`、`task_runner`/`task_store`、`chat_builder`、`prediction_validator` 全部保留复用（L442-443） |

**C. 运行与运维**

| 维度 | 原架构 | 新架构 |
|------|--------|--------|
| 触发与调度 | cron 直接调各 Agent 函数，调度与业务耦合，加一个触发源要改 scheduler | cron 只产 trigger，`run_orchestrator` 统一选档位扇出；加触发源不改业务（P2 接入，预留 5） |
| 数据获取 | 各模块各取各的，同一事实重复抓、口径还会漂 | 单一数据源 + 感知层取一次 + `evidence_id` 去重（见上一节四条机制） |
| 上下文/token 成本 | 每个 Agent 把一堆工具结果塞进自己的上下文 | 共享通道 + reducer 去重；节点只读 `projection(subject, sector, time_window)` 或 `delta`（L211） |
| 延迟与预算 | 无统一预算，长尾 run 不可控 | 档位 + 预算 + 单节点超时，超限降级并标 `partial` |
| 失败可见 | 节点抛异常被吞，或静默给出低质量文本 | `trace` 记 `status=degraded`，`run_orchestrator` 返回 `partial/errors`，`run_id` 贯穿日志 |
| 故障隔离 | supervisor 一路挂则整条 run 挂 | 子图可独立编译/独立超时/独立降级，单点失败只让该部分 `partial`，研判仍可产出 |

**D. 演进与风险**

| 维度 | 原架构 | 新架构 |
|------|--------|--------|
| 发布风险 | 改 prompt 或加节点直接影响线上 | `brain_enabled` 默认 false + 测试环境先开，线上零感知 |
| 回退成本 | 没有对照基线，出问题只能整体回滚 | S0 并行 → S1 双写 → S2 双读 → S3 删代码，任一阶段可停可退，旧链路始终在 |
| 归因能力 | 效果变差说不清是模型、数据还是 prompt | 每次 run 记 `model_version/prompt_version/module_versions` + 工具调用 trace |
| 准确率闭环 | 复盘靠人工看文件 | `verifier` 回填 → `method_evolver` 出版本（预留 1/2），方法先验只能由统计结果更新 |

一句话：**原架构优化的是「这次回答像不像人写的」，新架构优化的是「这个结论对不对、错了能不能发现、下一个人能不能安全地加东西」。**

同时也要承认新架构的**代价**（写在这里，避免只讲好处）：多一层契约与状态管理、调试要先看 trace 而不是看 prompt、P1 阶段还没有自动触发、单条链路的实现成本高于「直接写个 Agent」。这些代价换的是上面 A/C/D 三组能力，不是免费的。

---

## 执行期注意事项（踩坑清单）

### A. 契约与状态

1. **契约漂移是本期头号风险**。每个 Task 结束时必跑 `pytest tests/unit/test_judgment_contract.py -q`；
   后续任务里凡是出现 `judgment.xxx`，字段名必须与 Task 1 的定义逐字一致（本项目已有 `Judgment*` 前缀约定，别再造 `Evidence`/`Insight`）。
2. **LangGraph 会静默丢弃 `BrainState` 未声明的键**（`services/task_runner.py` 有实测记录）。
   加通道的顺序永远是：先改 `state.py` → 加 reducer → 加 roundtrip 测试 → 再让节点写它。
3. **注册顺序 = 执行顺序**。`register_subgraph` 在模块级执行，`builder.py` 必须显式 import 各节点模块；
   不要在 `graph/brain/__init__.py` 里 import 节点（会打乱注册顺序、也容易循环导入）。

### B. 账本与时间

4. **judgment 落账必须带 `due_dates`**：Node 端 `POST /internal/predictions` 校验四键，
   缺 `due_dates` 直接 400。Task 4 的 `to_record_payload()` 用 `{judgment.horizon: judgment.due_date}`
   填充；Node 侧不推导验证窗口，`verify_at = due + 3 交易日` 必须由 Python 侧（`add_trading_days`）算好并写进
   `prediction`，否则两边口径会漂。
5. **只用 `utils/date.py` 的 `shanghai_today()` / `add_trading_days()`**，禁止 `date.today()`。
   跨节假日算出的 `verify_at` 会偏，且这种偏差只会在验收时才暴露。
6. **幂等策略要写死**：同日同标的重复 run 命中同一 `judgment_id`，Task 4 是「先查后写、存在则跳过」。
   即**同日首次为准**；需要重算时必须显式传 `force=True`（P1 可不实现，但要在 docstring 里写明，避免组员以为能反复刷新）。

### C. 测试

7. `asyncio_mode=strict`：所有 async 测试必须 `@pytest.mark.asyncio`，漏了会直接 skip 而不是报错——**skip 也要看**。
8. 单测禁止真实网络：`node_api` 一律 monkeypatch；集成测试用 fixture K 线，不依赖本地 Node 服务是否启动。
9. `monkeypatch.setattr(settings, "brain_enabled", True)` 是进程级修改，跑并行（xdist）时注意用函数级 fixture 复原。
10. 降级路径必须有测试：数据源返回 `None` → `trace` 出现 `status="degraded"` 且不抛异常。

### D. 协作（组长视角）

11. **每人一个子图一个文件一个分支**，唯一的共享改动点是 `builder.py` 的 import 区——
    约定按字母序插入，冲突基本只在这一行。
12. 组员动手前先交「一页纸」：子图名 / 读哪些通道 / 用哪些工具 / 写哪些通道 / 降级条件。
    没有这页纸就别开分支，否则大概率写回 `judgment` 或直接 `await node_api`。
13. `brain_enabled=true` **只允许在测试环境**先开；生产开启要等 S2 切读方案确定，否则新结论没人消费。
14. 每完成一段（A/B/C），同步更新 `AGENTS.md` + `changelog-pending.md`，别攒到最后一次性补。
15. **别把「图能跑」当成「功能上线」**：P1 没有定时触发，验证只能靠手动 curl。汇报时必须写清
    「已跑通 = 手动入口可产出 judgment」，不能写成「已替代旧定时任务」——旧 cron 一个都没动。
16. **组员提「要改 app-api」时先问一句**：是不是只是想查数据？只读聚合端点可以新增（修正 ⑥），
    但改旧入参/出参/表结构一律拒绝；想直连外部源的，一律打回走工具信封。

### E. 观测

17. `run_id` 必须贯穿所有节点日志（structlog 绑定），否则 `partial=true` 时无法定位是哪一步降级。
18. 上线前先看 `trace`：如果 `degraded` 全集中在同一个数据源，说明是数据问题不是架构问题，别急着回退。
19. P2 接入工具带注册表后，定期看「同一工具同参数在单 run 内被调用几次」——这是重复取数是否真的收敛的
    唯一客观指标，比看代码里有没有 `await node_api` 更可靠。
20. **`brief.v1` ≠ `briefing.v1`**：前者是 agent-py 的受控简报（`utils/brief_contract.py`），
    后者是 app-api 给前端的公开信封（`/api/agent/briefing/:slot/:date`）。P1 只产前者，
    P3 才映射进后者；两个 `schema_version` 禁止混用，否则前端拿到的是「看起来像报告但没有 judgment_id」的字符串。

---

## 附录：现状问题清单 → 新架构机制对照

> 来源：`docs/智慧大脑-系统结构设计图.html`「① 现状：功能孤岛」视图（45 个节点各自标注的 `problem`）。
> 用途：C 段各模块负责人接入时，先在本表找到自己模块那一行，再按「机制」列的要求改造；**不要求一次解决整行**，
> 但必须做到「新增部分不再产生该问题」。
> 阶段口径：P1 = Task 1~12（组长）；C 段 = Task 13 插槽接入；P2/P3 = 预留点。

### A. 前端出口层（页面节点）

| 现状标注（节选） | 新架构机制 | 阶段 |
|---|---|---|
| 首页：「卡片之间不共享上下文」「晨报、风口、异动各自生成结论，可能互相矛盾」「同一入口三套实现：晨/晚报走 broadcast+brief，午报走 report」 | 出口统一读同一 `judgment_id`；P1 产 `brief.v1`，P3 映射进 app-api 既有 `briefing.v1` 的 `sections`（`judgment_id`/`claim_ids` 已预留），**不新建信封**；页面不再自行综合 | P1 后端出口；P3 前端切读 |
| 个股页：「不知道所属板块的风口状态、相关事件、机构观点」「同一只票在个股页/风口页/事件页口径可能不同」 | `insight_research` 读板块/事件/基本面 claims 后产个股 claim → 同一 judgment 供个股页与风口页 | C 段 |
| 对话：「与页面各说各话，没有同一 judgment」「追问只能重新取数」 | `chat_responder` 只读账本；新结论必须回写，禁止对话内独立推理出第二份结论 | P1 契约；P3 出口 |
| 风口页：「风口强度不吸收事件、研报、资金证据」「板块结论与个股洞见互不影响」 | `wind_research` 读 event/fundamental claims 与龙头 claim；事件热度、龙头异动双向修正板块强度 | C 段 |
| 事件页：「事件有三套库」「同一事件可能三条记录、三种存活度口径」 | 统一写入点 `event_perception` + 实体链接一次；其他节点只引用 `evidence_id` | C 段（**历史库迁移另行排期，见 E**） |
| 节奏页：「不读同日研判、事件、风口」「恐贪读数与市场结论割裂」 | `rhythm_research` 显式读 M3 **最近一条同标的 judgment**（上一交易日 / 上一次 run；本轮 judgment 尚未生成，不读）；仓位建议与全站结论同源 | C 段 |
| Web 端：「两端各自拼结论，口径与交互不一致」「Web 端有一套独立的 AI 分析流」 | 两个前端消费同一 judgment 投影；AI 分析流收敛到图里 | P3（架构只保证数据同源，UI 一致性归前端） |
| 播报/推送：「播报只读 podcast_brief」「推送只看异动阈值」「音频与文字来自不同接口，午报 audio_path 回填位置不一致」 | `push_dispatcher` 读 judgment **delta** 才推；文字/音频由同一 judgment 派生，回填点收敛一处 | P1 契约；P3 出口 |

### B. app-api 数据层（模块节点）

| 现状标注 | 新架构机制 | 阶段 |
|---|---|---|
| quote：「monitor、trend、fear-greed 等模块绕过 quote 各自再抓腾讯/同花顺」「缓存 TTL 与复权口径不统一」 | 单一数据源：Agent 一律走工具信封，禁止直连；同一指标只有一个出口 | P1 规则；C 段逐个替换 |
| monitor：「能力多但输出各成一套，没有『证据』抽象」「跨能力无法互证」 | `provenance.py` 统一信封 + `evidence` 契约；失败显式 `failed` | P1（Task 3） |
| crawler：「与 monitor 新闻、agent 事件抓取中台重复抓同一批源」 | 抓取收敛到唯一入口；重复源按 `evidence_id` 去重 | C 段 + P2 工具带 |
| event-entities / calendar：「与 agent event_store 平行存在」「实体链接规则与存活度口径不一致」 | `entity_perception` 统一实体链接；事件主记录唯一 | C 段（迁移见 E） |
| fear-greed / rotation：「自取同花顺板块与资金数据，与 wind/trend 口径不一致」 | 感知层取一次写成证据，研究节点只读 evidence | C 段 |
| stock-trace / insight：「洞见靠单模块规则，读不到风口、事件、机构观点」 | 归因改为「市场基调 + 板块强弱 + 事件/基本面」四类上游 claim 合成；无解释时显式输出 `insufficient` | **P1 样板链核心**（Task 6） |
| prediction / selection / causal：「聚合逻辑在路由层，不在图里」「MCRE 结果没有变成共享论点」 | 聚合上移到 graph；MCRE 映射直接复用 `GET /internal/event-node-mappings?date=YYYY-MM-DD`（2026-11-23 新增按日期批量查询）转成 `event_perception` 的 claim | P1 架构；C 段接入 |
| agent 路由：「只做转发，不参与编排」「Agent 结果没有统一落账，前端拿到的是文本」 | `run_orchestrator` 唯一入口；结果统一落 M3，出口拿 judgment 而非文本 | P1（Task 10） |

### C. agent-py 编排与各 Agent

| 现状标注 | 新架构机制 | 阶段 |
|---|---|---|
| supervisor：「一次 run 只走一个分支，没有阶段、没有回边、没有共享工作记忆」「意图错，整条链就错」 | 档位 + 并行扇出 + 共享 8 通道；意图只选档位 | P1（Task 10） |
| morning / stock_analyst / sector_analyst / event_analyst / wind_leader / hot_burst / trend_score / alert：「独立 ReAct、独立提示词」「不读同日其他 Agent 的中间结论」「职责重叠但不共享证据」 | 各功能变研究子图：只读共享 evidence/claims，只写自己命名空间的 claims；禁止写 `judgment`/`brief` | C 段（Task 13 规范） |
| broadcast：「只读 podcast_brief，不读其他推理链与冲突」「可能引入 brief 之外的新结论」 | 表达层只能扩写，不得新增结论；冲突来自 `conflicts` 通道 | P1/P3 |
| rhythm_master：「不读同日研判、事件、风口」 | 同上（节奏子图读 M3） | C 段 |
| chat / qa：「回答不落账本，无法被页面或播报引用」 | 对话只读账本，新结论回写后才可引用 | P1 契约；P3 |
| insight_worker：「与其他 Agent 完全隔离，单条解读无法形成连续判断」 | 归因走主图，单条解读不再独立成链 | **P1 样板链** |
| scheduler / task_runner / task_store：「仍绕过图的 run 入口」「时区/交易日守卫分散在各任务里」 | 触发层只产 trigger；`as_of` 由 run 注入；`shanghai_today`/`add_trading_days` 单点 | P2（预留 5） |
| review / snapshot / iterate：「产物是文件，不是结构化先验」「改动不回灌到图」「无法追溯哪次改动影响了哪条研判」 | `verifier` 回填 + `method_evolver` 版本化 + run 版本字段 | P2（预留 1/2） |

### D. 账本 / 存储 / 观测

| 现状标注 | 新架构机制 | 阶段 |
|---|---|---|
| 报告库：「结果是报告文本，不是结构化研判，难以跨 Agent 引用与验证」 | M3 judgment 契约（方向/置信/证据/失效条件/验证时间） | P1（Task 1/4） |
| 数据源：「同一个源被多个模块直连，限流、缓存、口径各自为政」「限流与故障放大，无法统一降级」 | 单一数据源 + 工具信封 + `partial` 降级 + trace | P1/P2 |
| 表结构：「表按模块切分，跨模块关联要靠 JOIN 或路由层拼」 | P1：run 内靠 state 通道；M3 靠 `prediction_records`。跨 run 物化查询**不在 P1** | P1 边界 / P2 |
| 共享记忆：「晨报不知道风口看到了什么」「无法互相纠错，也无法形成反方观点」 | append-only evidence/claims + `bear_advocate` + `conflict_resolver` | P1（Task 2/7/8） |
| 观测：「只有文本，没有证据引用、置信度、失效条件」「准确率无法归因到具体结论」 | trace 四指标（空内容率/降级率/低置信率/回填率）+ `model/prompt/module_versions` | P1 口径 / P2 看板 |

### E. 新架构**不解决**（必须单独排期，别写进子图接入 PR）

1. **三套事件库的历史迁移**：架构只提供统一写入点，旧库（agent `event_store` / app-api `event_entities` / `calendar`）的去重、存活度口径拉齐、存量迁移是数据工程；S3 之前旧库仍并存。
2. **表按模块切分的历史数据**：P1 零迁移，不重排表结构；M1/M2 只在 run 内存/state 中，不建表。
3. **双端 UI 一致性**：架构只保证两个前端拿到同一 judgment，组件与交互收口归前端（P3）。
4. **脏数据与单点 bug**：`openid` 空值、`trading_date` 漏 `::text`、静态资源 ENOENT 等，属数据清洗/代码修复，不在本计划范围。
5. **观测阈值与告警规则**：trace 提供口径，基线要人定。

### F. 四条不变量 ↔ 问题簇（一眼对照）

| 不变量 | 治哪些病 |
|---|---|
| app-api 是唯一数据源 | 重复取数、缓存/复权口径不一、限流故障放大 |
| 一个 `judgment_id` 只落一次账 | 多份结论、播报/对话引入新结论、各页口径漂移 |
| 前端不拼结论 | 首页/个股/风口/事件页各调 3-6 接口、双端各拼一套 |
| 无来源不进入高置信 | 只有文本没有证据、用户不知信哪个、准确率无法归因 |
