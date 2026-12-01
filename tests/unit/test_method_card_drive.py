"""B6 阶段 3：方法卡硬约束字段驱动节点（打通）。

对齐 `docs/archive/2026-11/specs/2026-11-29-b6-s3-method-card-drive-node-spec.md`：

1. ``card_interpreter`` 把硬约束声明分派到 ``checks.py``，产出可审计报告；
2. ``debate_gate`` 读 ``falsification_conditions``：声明检查失败 → 确定性降置信，
   LLM 仍只补「语义反证」；
3. ``validate_trace_against_snapshot`` 读 ``evidence_requirements``：追加声明式检查，
   写死规则保留为兜底（卡缺失/写错不放水）；
4. 「换卡 = 改 YAML，节点行为跟着变」：同一 trace 下改声明 field 即改变结果；
5. flag 关闭零回归。

全部测试离线、确定性、不触网、不调真 LLM。
"""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace

import pytest

from aistock_agent.schemas.market_trace import SourceRecord
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _FakeLLM:
    def __init__(self, payload: dict[str, object] | None = None) -> None:
        self._payload = payload or {
            "counter_evidence_ids": [],
            "counter_note": "",
            "confidence": "high",
        }
        self.calls = 0

    async def ainvoke(self, messages):  # noqa: ANN001, ARG002
        self.calls += 1
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


def _candidate(trace, candidate_id: str):  # type: ignore[no-untyped-def]
    return next(c for c in trace.candidates if c.id == candidate_id)


def _set_candidate(trace, candidate):  # type: ignore[no-untyped-def]
    return trace.model_copy(
        update={
            "candidates": [candidate if c.id == candidate.id else c for c in trace.candidates]
        }
    )


def _add_source(snapshot, source_id: str, *, occurred_at: datetime.datetime):  # type: ignore[no-untyped-def]
    record = SourceRecord(
        source_id=source_id,
        kind="event_evidence",
        provider="test",
        title=source_id,
        content="test",
        url="https://example.com/x",
        occurred_at=occurred_at,
        captured_at=snapshot.captured_at,
        source_level="reporting",
    )
    return snapshot.model_copy(update={"sources": {**snapshot.sources, source_id: record}})


def _with_late_trigger(trace, snapshot):  # type: ignore[no-untyped-def]
    """主因链 trigger 指向「现象之后」才发生的证据（时间顺序矛盾）。"""
    late = snapshot.captured_at + datetime.timedelta(hours=1)
    snapshot = _add_source(snapshot, "LATE_NEWS", occurred_at=late)
    primary = _candidate(trace, trace.primary_chain_id)
    assert primary.chain is not None
    nodes = [
        node.model_copy(update={"evidence_ids": ["LATE_NEWS"]})
        if node.stage == "trigger"
        else node
        for node in primary.chain.nodes
    ]
    trace = _set_candidate(
        trace,
        primary.model_copy(update={"chain": primary.chain.model_copy(update={"nodes": nodes})}),
    )
    return trace, snapshot


def _card(*decls: dict[str, object], section: str = "falsification_conditions") -> dict[str, object]:
    return {
        "method_id": "market_trace",
        "method_kind": "specific",
        "version": "test",
        "name": "测试卡",
        section: list(decls),
    }


# ---------------------------------------------------------------------------
# card_interpreter：声明 → 检查报告（稳定引擎，算子仍由 checks.py 提供）
# ---------------------------------------------------------------------------


def test_interpret_declarations_returns_report_per_decl() -> None:
    from aistock_agent.research.methods.card_interpreter import interpret_declarations

    card = _card(
        {"check": "evidence_sufficiency", "field": "confirmed", "expect": "证据不足降级"},
        {"check": "not_registered", "expect": "未知类型"},
    )

    reports = interpret_declarations(
        card, "falsification_conditions", _make_valid_trace(), _make_valid_snapshot()
    )

    assert len(reports) == 2
    assert reports[0].check == "evidence_sufficiency"
    assert reports[0].passed is True
    assert reports[1].skipped is True
    assert reports[1].expect == "未知类型"


def test_interpret_declarations_ignores_missing_section() -> None:
    from aistock_agent.research.methods.card_interpreter import interpret_declarations

    assert (
        interpret_declarations(
            {"method_id": "x"}, "evidence_requirements", _make_valid_trace(), _make_valid_snapshot()
        )
        == []
    )


# ---------------------------------------------------------------------------
# debate_gate：声明检查失败 → 确定性降置信（LLM 仍补语义反证）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debate_gate_downgrades_confidence_on_failed_declaration() -> None:
    from aistock_agent.research.debate_gate import debate_gate

    trace, snapshot = _with_late_trigger(_make_valid_trace(), _make_valid_snapshot())
    card = _card({"check": "time_order", "field": "primary_chain", "expect": "时间倒序即推翻"})

    out = await debate_gate(trace, snapshot, _FakeLLM(), card=card)

    assert out.confidence == "medium"


@pytest.mark.asyncio
async def test_debate_gate_keeps_confidence_when_no_card() -> None:
    from aistock_agent.research.debate_gate import debate_gate

    trace, snapshot = _with_late_trigger(_make_valid_trace(), _make_valid_snapshot())

    out = await debate_gate(trace, snapshot, _FakeLLM())

    assert out.confidence == "high"


@pytest.mark.asyncio
async def test_debate_gate_still_calls_llm_for_semantic_counter_evidence() -> None:
    """声明检查只补确定性纪律；「找语义反证」仍交给 LLM，不被框死。"""
    from aistock_agent.research.debate_gate import debate_gate

    trace, snapshot = _with_late_trigger(_make_valid_trace(), _make_valid_snapshot())
    card = _card({"check": "time_order", "field": "primary_chain"})
    llm = _FakeLLM(
        {"counter_evidence_ids": ["SEARCH_001"], "counter_note": "反证", "confidence": "high"}
    )

    out = await debate_gate(trace, snapshot, llm, card=card)

    assert llm.calls == 1
    main = _candidate(out, out.primary_chain_id)
    assert "SEARCH_001" in main.counter_evidence_ids


@pytest.mark.asyncio
async def test_debate_gate_card_field_switch_changes_behavior() -> None:
    """换卡（只改 field）→ 检查行为跟着变：主假设通过，但全候选里有一条反证占优。"""
    from aistock_agent.research.debate_gate import debate_gate

    trace = _make_valid_trace()
    weak = _candidate(trace, "global_risk_liquidity").model_copy(
        update={
            "supporting_evidence_ids": ["GLOBAL_001"],
            "counter_evidence_ids": ["NEWS_001", "SEARCH_001"],
        }
    )
    trace = _set_candidate(trace, weak)

    main_card = _card({"check": "evidence_weight", "field": "main_hypothesis"})
    all_card = _card({"check": "evidence_weight", "field": "all_candidates"})

    main_out = await debate_gate(trace.model_copy(deep=True), _make_valid_snapshot(), _FakeLLM(), card=main_card)
    all_out = await debate_gate(trace.model_copy(deep=True), _make_valid_snapshot(), _FakeLLM(), card=all_card)

    assert main_out.confidence == "high"
    assert all_out.confidence == "medium"


# ---------------------------------------------------------------------------
# validate：声明式证据要求（写死规则兜底不放水）
# ---------------------------------------------------------------------------


def _trace_with_untraceable_weak_candidate():  # type: ignore[no-untyped-def]
    trace = _make_valid_trace()
    weak = _candidate(trace, "industry_technology_supply").model_copy(
        update={"status": "weak", "supporting_evidence_ids": []}
    )
    return _set_candidate(trace, weak)


def test_validate_passes_without_declared_card() -> None:
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    validate_trace_against_snapshot(_trace_with_untraceable_weak_candidate(), _make_valid_snapshot())


def test_validate_applies_declared_evidence_requirements() -> None:
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    card = _card(
        {"check": "evidence_traceable", "field": "all_candidates", "expect": "每条假设有证据"},
        section="evidence_requirements",
    )

    with pytest.raises(ValueError, match="evidence_traceable"):
        validate_trace_against_snapshot(
            _trace_with_untraceable_weak_candidate(), _make_valid_snapshot(), card=card
        )


def test_validate_card_field_switch_changes_behavior() -> None:
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    trace = _trace_with_untraceable_weak_candidate()
    snapshot = _make_valid_snapshot()
    main_card = _card(
        {"check": "evidence_traceable", "field": "main_hypothesis"},
        section="evidence_requirements",
    )

    validate_trace_against_snapshot(trace, snapshot, card=main_card)  # 主假设有证据 → 通过


def test_validate_keeps_hardcoded_rules_when_card_missing() -> None:
    """卡缺失/写错时不放水：写死兜底规则仍然生效。"""
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    trace = _make_valid_trace()
    fabricated = _candidate(trace, "global_risk_liquidity").model_copy(
        update={"supporting_evidence_ids": ["FABRICATED"]}
    )

    with pytest.raises(ValueError, match="unknown source_id"):
        validate_trace_against_snapshot(_set_candidate(trace, fabricated), _make_valid_snapshot(), card={})


def test_validate_unknown_check_type_does_not_bypass_hardcoded_rules() -> None:
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    card = _card(
        {"check": "not_registered"}, section="evidence_requirements"
    )
    trace = _make_valid_trace()
    fabricated = _candidate(trace, "global_risk_liquidity").model_copy(
        update={"supporting_evidence_ids": ["FABRICATED"]}
    )

    with pytest.raises(ValueError, match="unknown source_id"):
        validate_trace_against_snapshot(_set_candidate(trace, fabricated), _make_valid_snapshot(), card=card)


# ---------------------------------------------------------------------------
# 接线：生成路径与增强链都按 flag 读卡；flag 关闭零回归
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generate_validated_trace_applies_card_on_retry_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import review

    trace = _trace_with_untraceable_weak_candidate()
    card = _card(
        {"check": "evidence_traceable", "field": "all_candidates"},
        section="evidence_requirements",
    )

    async def _fake_generate(llm, messages):  # noqa: ANN001, ARG001
        return trace.model_copy(deep=True)

    monkeypatch.setattr(review, "_generate_trace_with_retry", _fake_generate)

    # 无卡：只看写死规则 → 通过
    out = await review._generate_validated_trace(object(), [], _make_valid_snapshot())
    assert out is not None

    # 有卡：声明检查失败 → 带反馈重试一次仍失败 → 抛出（不放水）
    with pytest.raises(ValueError, match="evidence_traceable"):
        await review._generate_validated_trace(object(), [], _make_valid_snapshot(), card=card)


@pytest.mark.asyncio
async def test_enhance_passes_card_to_debate_gate_and_validate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import review
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "method_card_drive_enabled", True)
    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(settings, "review_collaboration_enabled", False)
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    seen: dict[str, object] = {}

    async def _fake_debate(trace, snapshot, llm, **kwargs):  # noqa: ANN001, ARG001
        seen["debate_card"] = kwargs.get("card")
        return trace

    async def _fake_judgment(trace, snapshot, llm):  # noqa: ANN001, ARG001
        return trace

    monkeypatch.setattr(review, "debate_gate", _fake_debate)
    monkeypatch.setattr(review, "judgment_writer", _fake_judgment)
    monkeypatch.setattr(review, "stop_check", lambda *a, **k: None)

    original_validate = review.validate_trace_against_snapshot

    def _validate_spy(trace, snapshot, **kwargs):  # noqa: ANN001
        seen["validate_card"] = kwargs.get("card")
        return original_validate(trace, snapshot, **kwargs)

    monkeypatch.setattr(review, "validate_trace_against_snapshot", _validate_spy)

    await review._enhance_trace_v4_inner(_make_valid_trace(), _make_valid_snapshot(), _FakeLLM())

    assert isinstance(seen["debate_card"], dict)
    assert seen["debate_card"]["method_id"] == "market_trace"
    # 最后一次 validate 也带卡（增强链尾部校验）
    assert isinstance(seen["validate_card"], dict)
    assert seen["validate_card"]["method_id"] == "market_trace"


@pytest.mark.asyncio
async def test_enhance_does_not_pass_card_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from aistock_agent.agents.workers import review
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(settings, "review_collaboration_enabled", False)
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    seen: dict[str, object] = {}

    async def _fake_debate(trace, snapshot, llm, **kwargs):  # noqa: ANN001, ARG001
        seen["card"] = kwargs.get("card")
        return trace

    async def _fake_judgment(trace, snapshot, llm):  # noqa: ANN001, ARG001
        return trace

    monkeypatch.setattr(review, "debate_gate", _fake_debate)
    monkeypatch.setattr(review, "judgment_writer", _fake_judgment)
    monkeypatch.setattr(review, "stop_check", lambda *a, **k: None)

    await review._enhance_trace_v4_inner(_make_valid_trace(), _make_valid_snapshot(), _FakeLLM())

    assert seen["card"] is None
