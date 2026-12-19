"""任务 7 Task 4：review 链路缺口（节点 06/07/08/09/11/14/15）单元测试。

覆盖：
- 节点 07 独立反证适配器 ``research.refutation.review.refute_review``（自有证据、
  排除未核验发布时间、空证据/无主因 abstain、异常降级不抛）；
- 影子全链：节点 06 影子充分性补证、节点 07 反证接线、节点 11 stop_check 留痕、
  单写者标记、archive 审计字段、five_questions 透传（ledger/shadow_audit/
  cross_period/refutation）与 run() 接线；
- 节点 09 协作 LLM 调用记账（meter_kwargs + phase_scope）；
- 节点 08 局部回改：新证据出现时允许 insufficient 候选进入回改；
- 节点 14 judgment 验证记录（保守、确定性）；
- 节点 15 跨期溯源（确定性标签 + 缺口披露）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import structlog

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.domain.attribution.historical_trace_summary import (
    DailyTraceSummary,
    TraceHistory,
)
from aistock_agent.domain.top_level.cross_period import (
    CrossPeriodPoint,
    CrossPeriodResult,
    classify_cross_period,
    cross_period_point_for_trace,
    gather_cross_period_for_review,
)
from aistock_agent.domain.top_level.judgment_verification import (
    JudgmentVerificationRecord,
    ObservedMarketOutcome,
    observe_market_outcome,
    verify_five_questions,
)
from aistock_agent.domain.top_level.review_adapter import trace_to_judgment
from aistock_agent.research.analyst_kernel import AnalystResult
from aistock_agent.research.collaboration.executor import converge_with_analysts
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.research.gap_loop import GapLoopOutcome
from aistock_agent.research.kernel import StageContext
from aistock_agent.research.local_revision import apply_local_revision
from aistock_agent.research.on_demand_search import EvidenceLedger
from aistock_agent.research.refutation.engine import Answer, Comparison, Finding, RefutationResult
from aistock_agent.research.refutation.review import refute_review
from aistock_agent.research.stop_check import StopCheckReport
from aistock_agent.research.token_meter import TokenMeter, activate, deactivate
from aistock_agent.schemas.market_trace import MarketMoveProfile, ReviewArtifact, SourceRecord
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

_CAPTURED_AT = datetime(2026, 7, 17, 15, 30, tzinfo=UTC)
_TRADE_DATE = datetime(2026, 7, 17, 15, 0, tzinfo=UTC)
_REPORT_DATE = "2026-07-17"


def _disable_review_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", False)
    monkeypatch.setattr(settings, "review_shadow_full_report", False)
    monkeypatch.setattr(settings, "review_shadow_full_chain", False)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", False)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(settings, "review_v4_enhancement", False)
    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(settings, "review_collaboration_enabled", False)
    monkeypatch.setattr(settings, "projection_layer_enabled", False)


def _source(source_id: str, **overrides: object) -> SourceRecord:
    defaults: dict[str, object] = {
        "source_id": source_id,
        "kind": "event_evidence",
        "provider": "cls",
        "title": f"来源 {source_id}",
        "content": f"{source_id} 的正文内容",
        "url": f"https://example.com/{source_id}",
        "occurred_at": _TRADE_DATE,
        "captured_at": _CAPTURED_AT,
        "source_level": "reporting",
    }
    defaults.update(overrides)
    return SourceRecord(**defaults)  # type: ignore[arg-type]


def _ledger(snapshot: object, *, query: str = "降准") -> EvidenceLedger:
    ledger = EvidenceLedger(_CAPTURED_AT)
    ledger.record(
        query=query,
        tool="tavily_finance_search",
        raw_text="- 央行降准（2026-07-17 14:00）\n  降准落地\n  来源: https://example.com/a",
    )
    assert ledger.entries
    return ledger


def _ledger_with_queries(*queries: str) -> EvidenceLedger:
    """构造含多条检索记录的账本（每条主题不同，便于断言隔离）。"""
    ledger = EvidenceLedger(_CAPTURED_AT)
    for index, query in enumerate(queries, start=1):
        ledger.record(
            query=query,
            tool="tavily_finance_search",
            raw_text=(
                f"- {query}新闻（2026-07-17 14:{index:02d}）\n"
                f"  {query}正文\n"
                f"  来源: https://example.com/{index}"
            ),
        )
    assert len(ledger.entries) == len(queries)
    return ledger


def _artifact(**overrides: object) -> ReviewArtifact:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    review_module.attach_review_lineage(
        trace,
        _REPORT_DATE,
        parent_judgment_ids=["morning:2026-07-17"],
        parent_status="ok",
    )
    markdown = review_module.render_market_trace_markdown(trace, snapshot)
    payload: dict[str, object] = {
        "schema_version": "1.1",
        "snapshot": snapshot,
        "trace": trace,
        "markdown": markdown,
        "trace_summary": review_module._extract_trace_summary(markdown),
        "sectors": review_module._extract_review_sectors(markdown),
    }
    payload.update(overrides)
    return ReviewArtifact(**payload)  # type: ignore[arg-type]


# ============================================================================
# 节点 07：research/refutation/review.py
# ============================================================================


class _StructuredRunnable:
    def __init__(
        self,
        responses: list[object],
        schema: type[object],
        calls: list[tuple[type[object], list[object]]],
    ) -> None:
        self._responses = responses
        self._schema = schema
        self._calls = calls

    async def ainvoke(self, messages: list[object]) -> object:
        self._calls.append((self._schema, messages))
        return self._responses.pop(0)


class _StructuredLLM:
    """按顺序返回 Answer/Comparison 的假 structured LLM。"""

    def __init__(self, responses: list[object]) -> None:
        self._responses = responses
        self.schemas: list[tuple[type[object], object]] = []
        self.calls: list[tuple[type[object], list[object]]] = []

    def with_structured_output(self, schema: type[object], method: object = None) -> object:
        self.schemas.append((schema, method))
        return _StructuredRunnable(self._responses, schema, self.calls)


class _ExplodingLLM:
    def __init__(self) -> None:
        self.calls = 0
        self.schemas: list[tuple[type[object], object]] = []

    def with_structured_output(self, schema: type[object], method: object = None) -> object:
        self.schemas.append((schema, method))
        llm = self

        class _Runnable:
            async def ainvoke(self, messages: list[object]) -> object:  # noqa: ARG002
                llm.calls += 1
                raise RuntimeError("boom")

        return _Runnable()


class _ScriptedLLM:
    """按调用序号执行 handler 的假 structured LLM（记录每次 schema/消息）。"""

    def __init__(
        self,
        handler: Callable[[int, type[object], list[object]], object],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[type[object], list[object]]] = []

    def with_structured_output(self, schema: type[object], method: object = None) -> object:
        llm = self

        class _Runnable:
            async def ainvoke(self, messages: list[object]) -> object:
                llm.calls.append((schema, messages))
                return llm._handler(len(llm.calls), schema, messages)

        return _Runnable()


def _valid_answer() -> Answer:
    return Answer(
        findings=[
            Finding(reason="央行降准直接支撑国内政策主因", evidence_ids=["NEWS_001"])
        ]
    )


def _valid_comparison() -> Comparison:
    return Comparison(
        overall_verdict="upheld",
        overall_reason="现有证据未发现明显反证",
        evidence_ids=["NEWS_001"],
        claim_refutations=[],
    )


def _valid_responses() -> list[object]:
    return [_valid_answer(), _valid_comparison()]


@pytest.mark.asyncio
async def test_refute_review_runs_engine_and_ignores_extra_sources() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _StructuredLLM(_valid_responses())
    extra = {"SEARCH_EXTRA": _source("SEARCH_EXTRA", provider="tavily")}

    result = await refute_review(trace, snapshot, llm=llm, extra_sources=extra)

    assert isinstance(result, RefutationResult)
    assert result.overall_verdict == "upheld"
    assert result.evidence_ids == ["NEWS_001"]
    assert result.coverage.total == len(snapshot.sources)
    assert result.coverage.admitted == len(snapshot.sources)
    assert [schema for schema, _ in llm.schemas] == [Answer, Comparison]
    assert all(method == settings.stock_trace_structured_output_method for _, method in llm.schemas)
    first_payload = str(llm.calls[0][1][-1].content)
    assert "SEARCH_EXTRA" not in first_payload
    assert "NEWS_001" in first_payload


@pytest.mark.asyncio
async def test_refute_review_excludes_unverified_and_invalid_time_sources() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    sources = dict(snapshot.sources)
    sources["NEWS_BAD"] = _source(
        "NEWS_BAD", content="published_at_precision_unverified 的检索证据"
    )
    sources["NEWS_NO_TIME"] = _source("NEWS_NO_TIME", occurred_at=None)
    sources["NEWS_FUTURE"] = _source(
        "NEWS_FUTURE", occurred_at=_CAPTURED_AT + timedelta(minutes=1)
    )
    snap2 = snapshot.model_copy(update={"sources": sources})
    llm = _StructuredLLM(_valid_responses())

    result = await refute_review(trace, snap2, llm=llm)

    assert result.overall_verdict == "upheld"
    assert result.coverage.total == len(sources)
    assert result.coverage.excluded.get("unverified") == 3
    assert result.coverage.admitted == len(snapshot.sources)
    sent = str(llm.calls[0][1][-1].content)
    for excluded in ("NEWS_BAD", "NEWS_NO_TIME", "NEWS_FUTURE"):
        assert excluded not in sent


@pytest.mark.asyncio
async def test_refute_review_abstains_on_empty_evidence_and_missing_primary() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    empty_snapshot = snapshot.model_copy(update={"sources": {}})
    llm_empty = _StructuredLLM([])
    empty_result = await refute_review(trace, empty_snapshot, llm=llm_empty)
    assert empty_result.overall_verdict == "inconclusive"
    assert empty_result.overall_reason == "没有符合时间和来源要求的证据"
    assert empty_result.coverage.total == 0
    assert empty_result.coverage.admitted == 0
    assert empty_result.coverage.excluded == {}
    assert llm_empty.schemas == []

    trace_no_primary = trace.model_copy(
        update={"primary_chain_id": None, "attribution_status": "hypothesis"}
    )
    llm_no_primary = _StructuredLLM([])
    no_primary = await refute_review(trace_no_primary, snapshot, llm=llm_no_primary)
    assert no_primary.overall_verdict == "inconclusive"
    assert no_primary.overall_reason == "原判断没有可定位的主因"
    assert no_primary.coverage.total == len(snapshot.sources)
    assert no_primary.coverage.admitted == len(snapshot.sources)
    assert llm_no_primary.schemas == []


@pytest.mark.asyncio
async def test_refute_review_infer_failure_returns_inconclusive_with_coverage() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _ExplodingLLM()

    result = await refute_review(trace, snapshot, llm=llm)

    assert result.overall_verdict == "inconclusive"
    assert result.overall_reason == "独立反证调用失败，暂记为无法判断"
    assert result.evidence_ids == []
    assert result.claim_refutations == []
    assert result.coverage.total == len(snapshot.sources)
    assert result.coverage.admitted == len(snapshot.sources)
    # 非 ValueError 不重试（网络/超时等失败一次即降级）
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_refute_review_retries_once_on_validation_value_error() -> None:
    """模型输出校验 ValueError：最多重试 1 次（总 2 次），第二次合法则产出有效结果。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    def handler(call_index: int, schema: type[object], messages: list[object]) -> object:
        if call_index == 1:
            raise ValueError("primary verdict mismatch")
        if schema is Answer:
            return _valid_answer()
        assert schema is Comparison
        return _valid_comparison()

    llm = _ScriptedLLM(handler)
    result = await refute_review(trace, snapshot, llm=llm)

    assert result.overall_verdict == "upheld"
    assert result.evidence_ids == ["NEWS_001"]
    assert result.coverage.total == len(snapshot.sources)
    assert result.coverage.admitted == len(snapshot.sources)
    # 第 1 次在首阶段 ValueError；第 2 次尝试跑 Answer + Comparison（共 3 次调用）
    assert len(llm.calls) == 3
    assert llm.calls[1][0] is Answer
    assert llm.calls[2][0] is Comparison
    # 重试轮两个阶段都追加纠正提示，并带上上一轮具体错误摘要
    answer_system = str(llm.calls[1][1][0].content)
    comparison_system = str(llm.calls[2][1][0].content)
    assert "纠正提示" in answer_system
    assert "纠正提示" in comparison_system
    assert "overall_verdict" in comparison_system
    assert "primary verdict mismatch" in comparison_system


@pytest.mark.asyncio
async def test_refute_review_retry_both_fail_returns_inconclusive_with_coverage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    def handler(call_index: int, schema: type[object], messages: list[object]) -> object:
        if schema is Answer:
            return _valid_answer()
        raise ValueError("primary verdict mismatch")

    llm = _ScriptedLLM(handler)
    with caplog.at_level(
        logging.WARNING, logger="aistock_agent.research.refutation.review"
    ):
        result = await refute_review(trace, snapshot, llm=llm)

    assert result.overall_verdict == "inconclusive"
    assert result.overall_reason == "独立反证未通过一致性校验，暂记为无法判断"
    assert result.evidence_ids == []
    assert result.claim_refutations == []
    assert result.coverage.total == len(snapshot.sources)
    assert result.coverage.admitted == len(snapshot.sources)
    # 三次尝试 × (Answer + Comparison)
    assert len(llm.calls) == 6
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "attempts=3/3" in message
        and "ValueError" in message
        and "primary verdict mismatch" in message
        for message in messages
    )


# ============================================================================
# 影子全链接线
# ============================================================================


class _FakeRefutation:
    overall_verdict = "upheld"

    def model_dump(self, mode: str = "json") -> dict[str, object]:  # noqa: ARG002
        return {
            "overall_verdict": "upheld",
            "overall_reason": "未发现明显反证",
            "evidence_ids": [],
            "claim_refutations": [],
            "coverage": {"total": 1, "admitted": 1, "excluded": {}},
        }


async def _passthrough_refute(
    trace: object, snapshot: object, *, llm: object, extra_sources: object = None
) -> _FakeRefutation:
    return _FakeRefutation()


@pytest.mark.asyncio
async def test_generate_trace_entry_skips_refutation_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_decode(llm: object, messages: object, snap: object, **kwargs: object) -> object:
        return trace

    async def fake_refute(*args: object, **kwargs: object) -> _FakeRefutation:
        calls.append("refute")
        return _FakeRefutation()

    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_decode)
    monkeypatch.setattr(review_module, "refute_review", fake_refute)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert calls == []
    assert result.shadow_refutation is None
    assert result.shadow_audit == {}


def _stub_shadow_full_chain_stage(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ledger: EvidenceLedger,
    trace: object,
) -> None:
    """开启 shadow full chain 但把影子补证/增强替身化（只测反证门控与接线）。"""

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        return "研究小结", ledger

    async def fake_supplement(
        state: object, candidate: object, current_ledger: EvidenceLedger
    ) -> tuple[object, EvidenceLedger, int, bool]:
        return candidate, current_ledger, 0, True

    async def fake_enhance(
        trace_: object, snap: object, llm: object, **kwargs: object
    ) -> object:
        return trace_

    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_shadow_gap_supplement", fake_supplement)
    monkeypatch.setattr(review_module, "_enhance_trace_v4_inner", fake_enhance)
    monkeypatch.setattr(review_module, "_generate_validated_trace", _const_decode(trace))


def _const_decode(trace: object) -> object:
    async def fake_decode(llm: object, messages: object, snap: object, **kwargs: object) -> object:
        return trace

    return fake_decode


@pytest.mark.asyncio
async def test_generate_trace_entry_runs_refutation_when_full_chain_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_queries("降准")
    _stub_shadow_full_chain_stage(monkeypatch, ledger=ledger, trace=trace)
    captured: dict[str, object] = {}
    sentinel_llm = object()

    async def fake_refute(
        trace_: object, snapshot_: object, *, llm: object, extra_sources: object = None
    ) -> _FakeRefutation:
        captured.update(trace=trace_, snapshot=snapshot_, llm=llm, extra_sources=extra_sources)
        return _FakeRefutation()

    monkeypatch.setattr(review_module, "refute_review", fake_refute)

    result = await review_module._generate_trace_entry_inner(sentinel_llm, snapshot)

    assert result.shadow_refutation == _FakeRefutation().model_dump(mode="json")
    assert result.shadow_audit["refutation_overall"] == "upheld"
    assert captured["trace"] is trace
    assert captured["snapshot"] is snapshot
    assert captured["llm"] is sentinel_llm
    assert captured["extra_sources"] == ledger.to_source_records()


@pytest.mark.asyncio
async def test_refutation_gate_requires_shadow_full_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只开 REVIEW_SHADOW_FULL_CHAIN 但未开 full_report：stage plan 关闭，不误跑主链反证。"""
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []
    monkeypatch.setattr(review_module, "_generate_validated_trace", _const_decode(trace))

    async def fake_refute(*args: object, **kwargs: object) -> _FakeRefutation:
        calls.append("refute")
        return _FakeRefutation()

    monkeypatch.setattr(review_module, "refute_review", fake_refute)

    result = await review_module._generate_trace_entry_inner(object(), snapshot)

    assert calls == []
    assert result.shadow_refutation is None
    assert "refutation_overall" not in result.shadow_audit


@pytest.mark.asyncio
async def test_refutation_gate_skipped_when_on_demand_search_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2 完整开启时影子全链互斥：即使 full_chain/full_report 为真也不跑主链反证。"""
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_queries("降准")
    calls: list[str] = []

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        return "研究小结", ledger

    async def fake_refute(*args: object, **kwargs: object) -> _FakeRefutation:
        calls.append("refute")
        return _FakeRefutation()

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", _const_decode(trace))
    monkeypatch.setattr(review_module, "refute_review", fake_refute)

    result = await review_module._generate_trace_entry_inner(object(), snapshot)

    assert calls == []
    assert result.shadow_refutation is None
    assert result.shadow_status == "skipped"


@pytest.mark.asyncio
async def test_generate_trace_entry_refutation_failure_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_queries("降准")
    _stub_shadow_full_chain_stage(monkeypatch, ledger=ledger, trace=trace)

    async def broken_refute(*args: object, **kwargs: object) -> object:
        raise RuntimeError("refute boom")

    monkeypatch.setattr(review_module, "refute_review", broken_refute)

    result = await review_module._generate_trace_entry_inner(object(), snapshot)

    assert result.trace is trace
    assert result.shadow_refutation is None
    assert "refutation_overall" not in result.shadow_audit


def _gap_report(*, passed: bool) -> SimpleNamespace:
    gaps = []
    if not passed:
        gaps.append(
            SimpleNamespace(
                gap_type="missing_evidence",
                description="missing_evidence:domestic_macro_policy",
                target_hypothesis_refs=[],
                materiality="high",
                status="open",
            )
        )
    return SimpleNamespace(gaps=gaps, passed=passed)


@pytest.mark.asyncio
async def test_shadow_candidate_stage_runs_sufficiency_gap_loop_and_audits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    revised_trace = _make_valid_trace()
    ledger1 = _ledger_with_queries("降准")
    ledger2 = _ledger_with_queries("降准", "半导体")
    assert len(ledger1.entries) == 1 and len(ledger2.entries) == 2
    research_calls: list[dict[str, object]] = []
    generate_calls: list[list[object]] = []
    enhance_calls: list[dict[str, object]] = []
    evaluate_calls = {"count": 0}

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        research_calls.append(kwargs)
        return ("研究小结", ledger1) if len(research_calls) == 1 else ("补证小结", ledger2)

    async def fake_generate(
        llm: object, messages: object, snap: object, **kwargs: object
    ) -> object:
        generate_calls.append([messages])
        if len(generate_calls) == 1:
            return baseline_trace
        if len(generate_calls) == 2:
            return candidate_trace
        return revised_trace

    def fake_evaluate(trace_: object, snap: object, *, extra_sources: object = None) -> object:
        evaluate_calls["count"] += 1
        return _gap_report(passed=evaluate_calls["count"] > 1)

    async def fake_enhance(
        trace_: object,
        snap: object,
        llm: object,
        *,
        extra_sources: object = None,
        revision_sink: object = None,
        plan: object = None,
        audit_sink: object = None,
    ) -> object:
        enhance_calls.append(
            {
                "trace": trace_,
                "extra_sources": extra_sources,
                "audit_sink": audit_sink,
                "plan": plan,
            }
        )
        if isinstance(audit_sink, dict):
            audit_sink["stop_check"] = {
                "passed": True,
                "checked": 1,
                "failures": [],
                "downgrade_hint": "",
            }
            audit_sink["writer_applied"] = True
        return trace_

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)
    monkeypatch.setattr(
        "aistock_agent.research.review_sufficiency.evaluate_review_sufficiency",
        fake_evaluate,
    )
    monkeypatch.setattr(review_module, "_enhance_trace_v4_inner", fake_enhance)
    monkeypatch.setattr(review_module, "refute_review", _passthrough_refute)

    with structlog.testing.capture_logs() as logs:
        result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "valid"
    assert result.shadow_trace is revised_trace
    assert result.shadow_gap_rounds == 1
    assert result.shadow_sufficiency_passed is True
    assert result.shadow_audit["gap_rounds"] == 1
    assert result.shadow_audit["sufficiency_passed"] is True
    assert result.shadow_stop_check == {
        "passed": True,
        "checked": 1,
        "failures": [],
        "downgrade_hint": "",
    }
    assert result.shadow_writer_applied is True
    # 影子补证后的账本只挂在 shadow_ledger；baseline ledger 保持不变/不被改写。
    assert result.ledger is ledger1
    assert result.shadow_ledger is ledger2
    assert len(ledger1.entries) == 1
    assert len(research_calls) == 2
    assert research_calls[1]["budget"].max_searches == 2  # type: ignore[union-attr]
    assert len(generate_calls) == 3
    assert len(enhance_calls) == 1
    assert enhance_calls[0]["trace"] is revised_trace
    assert enhance_calls[0]["audit_sink"] is result.shadow_audit
    assert enhance_calls[0]["extra_sources"] == ledger2.to_source_records()
    assert any(entry.get("event") == "review_shadow_sufficiency_done" for entry in logs)


@pytest.mark.asyncio
async def test_shadow_candidate_stage_sufficiency_failure_keeps_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    ledger = _ledger(snapshot)
    generate_calls: list[list[object]] = []
    enhance_calls: list[dict[str, object]] = []

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        return "研究小结", ledger

    async def fake_generate(
        llm: object, messages: object, snap: object, **kwargs: object
    ) -> object:
        generate_calls.append([messages])
        return baseline_trace if len(generate_calls) == 1 else candidate_trace

    def broken_evaluate(
        trace_: object, snap: object, *, extra_sources: object = None
    ) -> object:
        raise RuntimeError("sufficiency boom")

    async def fake_enhance(
        trace_: object,
        snap: object,
        llm: object,
        *,
        extra_sources: object = None,
        revision_sink: object = None,
        plan: object = None,
        audit_sink: object = None,
    ) -> object:
        enhance_calls.append({"trace": trace_, "extra_sources": extra_sources})
        return trace_

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)
    monkeypatch.setattr(
        "aistock_agent.research.review_sufficiency.evaluate_review_sufficiency",
        broken_evaluate,
    )
    monkeypatch.setattr(review_module, "_enhance_trace_v4_inner", fake_enhance)
    monkeypatch.setattr(review_module, "refute_review", _passthrough_refute)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "valid"
    assert result.shadow_trace is candidate_trace
    assert result.shadow_gap_rounds == 0
    assert result.shadow_sufficiency_passed is None
    assert result.shadow_audit["gap_rounds"] == 0
    assert result.shadow_audit["sufficiency_passed"] is None
    assert result.shadow_audit["sufficiency_error"] == "RuntimeError"
    assert result.ledger is ledger
    assert len(ledger.entries) == 1
    assert result.shadow_ledger is not None
    assert result.shadow_ledger is not ledger
    assert len(result.shadow_ledger.entries) == 1
    assert len(generate_calls) == 2
    assert enhance_calls[0]["trace"] is candidate_trace


@pytest.mark.asyncio
async def test_shadow_gap_supplement_does_not_mutate_baseline_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """影子补证在账本副本上原地 append：baseline ledger entries 必须不变。"""
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    revised_trace = _make_valid_trace()
    ledger1 = _ledger_with_queries("降准")
    captured: dict[str, object] = {}
    enhance_calls: list[dict[str, object]] = []
    generate_calls: list[str] = []

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        return "研究小结", ledger1

    async def fake_generate(
        llm: object, messages: object, snap: object, **kwargs: object
    ) -> object:
        generate_calls.append("call")
        return baseline_trace if len(generate_calls) == 1 else candidate_trace

    async def fake_loop(
        trace_: object,
        ledger_: EvidenceLedger,
        *,
        evaluate: object,
        research_round: object,
        synthesize: object,
        max_rounds: int,
    ) -> GapLoopOutcome:
        captured["gap_ledger"] = ledger_
        # 模拟真实补证在传入账本上原地 append（若未克隆，会污染 baseline ledger）
        ledger_.record(
            query="影子新证据",
            tool="tavily_finance_search",
            raw_text=(
                "- 影子新证据（2026-07-17 14:30）\n  影子追加正文\n"
                "  来源: https://example.com/shadow"
            ),
        )
        return GapLoopOutcome(
            trace=revised_trace,
            ledger=ledger_,
            report=SimpleNamespace(passed=True),
            rounds=1,
        )

    async def fake_enhance(
        trace_: object,
        snap: object,
        llm: object,
        *,
        extra_sources: object = None,
        revision_sink: object = None,
        plan: object = None,
        audit_sink: object = None,
    ) -> object:
        enhance_calls.append({"trace": trace_, "extra_sources": extra_sources})
        return trace_

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)
    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )
    monkeypatch.setattr(review_module, "_enhance_trace_v4_inner", fake_enhance)
    monkeypatch.setattr(review_module, "refute_review", _passthrough_refute)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert captured["gap_ledger"] is not ledger1
    assert len(ledger1.entries) == 1  # baseline 未被原地污染
    assert result.ledger is ledger1
    assert result.shadow_ledger is not None
    assert result.shadow_ledger is not ledger1
    assert len(result.shadow_ledger.entries) == 2
    assert "SEARCH_02_01" in result.shadow_ledger.to_source_records()
    assert "SEARCH_02_01" not in ledger1.to_source_records()
    assert result.shadow_gap_rounds == 1
    assert result.shadow_sufficiency_passed is True
    assert enhance_calls and enhance_calls[0]["trace"] is revised_trace
    assert "SEARCH_02_01" in enhance_calls[0]["extra_sources"]


@pytest.mark.asyncio
async def test_shadow_gap_failure_rolls_back_shadow_ledger_not_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补证中途写账本后抛错：baseline ledger 不变，shadow ledger 回退为副本。"""

    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    ledger1 = _ledger_with_queries("降准")
    generate_calls: list[str] = []

    async def fake_research(llm: object, snap: object, **kwargs: object) -> tuple[str, EvidenceLedger]:
        return "研究小结", ledger1

    async def fake_generate(
        llm: object, messages: object, snap: object, **kwargs: object
    ) -> object:
        generate_calls.append("call")
        return baseline_trace if len(generate_calls) == 1 else candidate_trace

    async def broken_loop(
        trace_: object,
        ledger_: EvidenceLedger,
        *,
        evaluate: object,
        research_round: object,
        synthesize: object,
        max_rounds: int,
    ) -> GapLoopOutcome:
        ledger_.record(
            query="会失败的新证据",
            tool="tavily_finance_search",
            raw_text=(
                "- 会失败的新证据（2026-07-17 14:30）\n  正文\n"
                "  来源: https://example.com/fail"
            ),
        )
        raise RuntimeError("gap loop boom")

    async def fake_enhance(
        trace_: object, snap: object, llm: object, **kwargs: object
    ) -> object:
        return trace_

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)
    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", broken_loop
    )
    monkeypatch.setattr(review_module, "_enhance_trace_v4_inner", fake_enhance)
    monkeypatch.setattr(review_module, "refute_review", _passthrough_refute)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert len(ledger1.entries) == 1
    assert result.ledger is ledger1
    assert result.shadow_status == "valid"
    assert result.shadow_trace is candidate_trace
    assert result.shadow_ledger is not None
    assert result.shadow_ledger is not ledger1
    assert len(result.shadow_ledger.entries) == 1
    assert result.shadow_audit["sufficiency_error"] == "RuntimeError"


def _stage_context(
    snapshot: object,
    trace: object,
    *metadata: dict[str, object] | None,
) -> StageContext:
    base: dict[str, object] = {
        "trace": trace,
        "snapshot": snapshot,
        "llm": None,
        "card": None,
        "extra_sources": None,
        "revision_sink": None,
    }
    for extra in metadata:
        if extra:
            base.update(extra)
    return StageContext(
        run_id="run-1",
        profile="review",
        as_of=_CAPTURED_AT,
        data_cutoff=_CAPTURED_AT,
        snapshot_id=snapshot.snapshot_id,  # type: ignore[attr-defined]
        metadata=base,
    )


@pytest.mark.asyncio
async def test_stop_check_stage_writes_report_and_audit_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    card = {
        "method_id": "review-test",
        "stop_conditions": [
            {
                "check": "evidence_sufficiency",
                "field": "confirmed",
                "expect": "证据不足则降级",
            }
        ],
    }
    monkeypatch.setattr(settings, "method_card_evidence_sufficiency_min_sources", 3)
    plan = review_module._EnhancementPlan(
        debate=False,
        revision=False,
        collaboration=False,
        projection=False,
        stop_check=True,
        risk_override=False,
        judgment=False,
    )
    stage = review_module._ReviewStopCheckStage(plan)
    sink: dict[str, object] = {}
    context = _stage_context(snapshot, trace, {"card": card, "audit_sink": sink})

    out = await stage.run(context)

    report = out.metadata["stop_check_report"]
    assert isinstance(report, StopCheckReport)
    assert report.passed is False
    assert sink["stop_check"] == {
        "passed": False,
        "checked": 1,
        "failures": [
            {"check": report.failures[0].check, "detail": report.failures[0].detail}
        ],
        "downgrade_hint": report.downgrade_hint,
    }


@pytest.mark.asyncio
async def test_writer_stage_marks_audit_and_enhance_forwards_sink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    plan = review_module._EnhancementPlan(
        debate=False,
        revision=False,
        collaboration=False,
        projection=False,
        stop_check=False,
        risk_override=False,
        judgment=True,
    )

    async def fake_writer(t: object, s: object, llm: object) -> object:
        return t

    monkeypatch.setattr(review_module, "judgment_writer", fake_writer)

    sink: dict[str, object] = {}
    stage = review_module._ReviewWriterStage(plan)
    await stage.run(_stage_context(snapshot, trace, {"audit_sink": sink}))
    assert sink["writer_applied"] is True

    sink2: dict[str, object] = {}
    out = await review_module._enhance_trace_v4_inner(
        trace, snapshot, None, plan=plan, audit_sink=sink2
    )
    assert out is trace
    assert sink2["writer_applied"] is True

    # 校验失败回滚：不得把已回滚阶段标记成 writer_applied
    def broken_validate(*args: object, **kwargs: object) -> None:
        raise ValueError("V-test rollback")

    monkeypatch.setattr(review_module, "validate_trace_against_snapshot", broken_validate)
    sink3: dict[str, object] = {}
    rollback_trace = trace.model_copy(deep=True)
    out3 = await review_module._enhance_trace_v4_inner(
        rollback_trace, snapshot, None, plan=plan, audit_sink=sink3
    )
    assert out3 is not rollback_trace
    assert "writer_applied" not in sink3


@pytest.mark.asyncio
async def test_archive_review_shadow_includes_chain_audit_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    ledger = _ledger_with_queries("降准")
    shadow_ledger = _ledger_with_queries("降准", "半导体")
    captured: dict[str, object] = {}

    def fake_write_run_archive(
        *, profile: str, run_id: str, report_date: str, payload: dict[str, object], base_dir: object = None
    ) -> Path:
        captured["payload"] = payload
        return Path(f"/tmp/{run_id}.json")

    monkeypatch.setattr(review_module, "write_run_archive", fake_write_run_archive)
    stop_payload = {"passed": True, "checked": 1, "failures": [], "downgrade_hint": ""}
    refutation = {"overall_verdict": "upheld", "coverage": {"admitted": 2}}
    generation = review_module._ReviewGenerationResult(
        trace=baseline_trace,
        ledger=ledger,
        shadow_trace=candidate_trace,
        shadow_status="valid",
        shadow_audit={
            "refutation_overall": "upheld",
            "stop_check": stop_payload,
            "gap_rounds": 1,
            "sufficiency_passed": True,
            "writer_applied": True,
        },
        shadow_refutation=refutation,
        shadow_gap_rounds=1,
        shadow_sufficiency_passed=True,
        shadow_stop_check=stop_payload,
        shadow_writer_applied=True,
        shadow_ledger=shadow_ledger,
    )

    review_module._archive_review_shadow(
        generation,
        trace=baseline_trace,
        snapshot=snapshot,
        baseline_markdown="BASELINE-MD",
        report_date=_REPORT_DATE,
        search_sources=None,
    )

    envelope = ShadowComparisonEnvelope.model_validate(captured["payload"])
    candidate_content = envelope.candidate.content
    assert isinstance(candidate_content, dict)
    assert candidate_content["refutation"] == refutation
    assert candidate_content["stop_check"] == stop_payload
    assert candidate_content["gap_rounds"] == 1
    assert candidate_content["sufficiency_passed"] is True
    assert candidate_content["writer_applied"] is True
    # 影子归档证据表必须来自 shadow_ledger（基线 ledger 只有 1 条），
    # baseline 侧内容仍只有 markdown+trace，不被影子账本污染。
    candidate_rows = candidate_content["evidence_ledger"]
    assert isinstance(candidate_rows, list) and len(candidate_rows) == 2
    assert {row["source_id"] for row in candidate_rows} == {"SEARCH_01_01", "SEARCH_02_01"}
    assert any("半导体" in str(row["title"]) for row in candidate_rows)
    baseline_content = envelope.baseline.content
    assert isinstance(baseline_content, dict)
    assert set(baseline_content) == {"markdown", "trace"}


def test_build_review_report_passes_ledger_audit_cross_period_and_refutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    refutation = {"overall_verdict": "upheld", "coverage": {"admitted": 5}}
    artifact = _artifact(refutation=refutation)
    snapshot = artifact.snapshot
    ledger = _ledger(snapshot)
    audit = {
        "shadow_status": "valid",
        "gap_rounds": 1,
        "sufficiency_passed": True,
        "refutation_overall": "upheld",
        "stop_check_passed": True,
        "writer_applied": True,
    }
    cross_period = {
        "label": "trend",
        "transition": "continuing",
        "window": 5,
        "dates": ["2026-07-16"],
        "missing_dates": [],
        "reason": "近 5 日 3 次同一主因",
    }

    content = review_module._build_review_report(
        artifact, ledger=ledger, shadow_audit=audit, cross_period=cross_period
    )

    payload = content["five_questions"]
    assert isinstance(payload, dict)
    assert payload["refutation"] == refutation
    assert payload["refutation_note"] == "仅基于 5 条自有证据，未含搜索结果"
    assert payload["shadow_audit"] == audit
    assert payload["cross_period"] == cross_period
    assert payload["evidence_ledger"]["entries"] == len(ledger.entries)
    assert payload["evidence_ledger"]["source_ids"] == list(ledger.to_source_records().keys())


@pytest.mark.asyncio
async def test_persist_review_report_forwards_five_questions_extras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    artifact = _artifact()
    ledger = _ledger(artifact.snapshot)
    audit = {"shadow_status": "valid", "gap_rounds": 0, "sufficiency_passed": True}
    cross_period = {
        "label": "temporary",
        "transition": "new",
        "window": 5,
        "dates": [],
        "missing_dates": [],
        "reason": "样本不足",
    }
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value={"id": 1}),
    ) as save:
        ok = await review_module._persist_review_report(
            _REPORT_DATE,
            artifact,
            ledger=ledger,
            shadow_audit=audit,
            cross_period=cross_period,
        )

    assert ok is True
    content = save.call_args.kwargs["content"]
    payload = content["five_questions"]
    assert payload["shadow_audit"] == audit
    assert payload["cross_period"] == cross_period
    assert payload["evidence_ledger"]["entries"] == len(ledger.entries)
    assert isinstance(payload["notification"], str) and payload["notification"].strip()


@pytest.mark.asyncio
async def test_run_wires_refutation_and_forwards_audit_cross_period_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_review_flags(monkeypatch)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_queries("降准")
    shadow_ledger = _ledger_with_queries("降准", "半导体")
    refutation = {
        "overall_verdict": "upheld",
        "overall_reason": "未发现明显反证",
        "evidence_ids": [],
        "claim_refutations": [],
        "coverage": {
            "total": 1,
            "admitted": 1,
            "excluded": {},
            "start": None,
            "end": None,
            "cutoff": _CAPTURED_AT.isoformat(),
        },
    }
    generation = review_module._ReviewGenerationResult(
        trace=trace,
        ledger=ledger,
        shadow_status="valid",
        shadow_audit={"gap_rounds": 1, "sufficiency_passed": True, "writer_applied": True},
        shadow_refutation=refutation,
        shadow_gap_rounds=1,
        shadow_sufficiency_passed=True,
        shadow_stop_check={"passed": True},
        shadow_writer_applied=True,
        shadow_ledger=shadow_ledger,
    )
    cross_period = {
        "label": "trend",
        "transition": "continuing",
        "window": 5,
        "dates": ["2026-07-16"],
        "missing_dates": [],
        "reason": "近 5 日 3 次同一主因",
    }
    captured: dict[str, object] = {}

    async def fake_cached(report_date: str) -> None:
        return None

    async def fake_build(report_date: str) -> object:
        return snapshot

    async def fake_entry(
        llm: object, snap: object
    ) -> review_module._ReviewGenerationResult:
        return generation

    async def fake_scene(trace_: object, report_date: str) -> None:
        return None

    async def fake_set_cached(report_date: str, artifact: dict[str, object]) -> bool:
        captured["cached"] = artifact
        return True

    async def fake_ensure_lineage(artifact: object, report_date: str) -> None:
        return None

    async def fake_persist(
        report_date: str,
        artifact: ReviewArtifact,
        *,
        data_source: str = "review_agent",
        ledger: object = None,
        shadow_audit: object = None,
        cross_period: object = None,
    ) -> bool:
        captured["persist"] = {
            "report_date": report_date,
            "artifact": artifact,
            "ledger": ledger,
            "shadow_audit": shadow_audit,
            "cross_period": cross_period,
        }
        return True

    async def fake_publish(report_date: str) -> None:
        return None

    async def fake_compute_cross_period(trace_: object, snapshot_: object) -> dict[str, object]:
        return cross_period

    def fake_persist_fact(
        ledger_arg: object, *, report_date: str, as_of: object
    ) -> int:
        captured["fact_ledger"] = ledger_arg
        return 0

    monkeypatch.setattr(review_module, "get_cached_review", fake_cached)
    monkeypatch.setattr(review_module, "build_market_trace_snapshot", fake_build)
    monkeypatch.setattr(review_module, "archive_market_trace_snapshot", lambda s: None)  # noqa: ARG005
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(review_module, "_generate_trace_entry", fake_entry)
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", fake_scene)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(review_module, "set_cached_review", fake_set_cached)
    monkeypatch.setattr(review_module, "_ensure_review_lineage", fake_ensure_lineage)
    monkeypatch.setattr(review_module, "_persist_review_report", fake_persist)
    monkeypatch.setattr(review_module, "_publish_review_done_if_available", fake_publish)
    monkeypatch.setattr(review_module, "_persist_fact_ledger", fake_persist_fact)
    monkeypatch.setattr(review_module, "_compute_cross_period", fake_compute_cross_period)

    result = await review_module.run(
        {"report_date": _REPORT_DATE, "trigger_source": "scheduler"}
    )

    assert result["final_response"]
    cached = captured["cached"]
    assert isinstance(cached, dict)
    assert cached["refutation"] == refutation
    persist = captured["persist"]
    assert isinstance(persist, dict)
    artifact = persist["artifact"]
    assert isinstance(artifact, ReviewArtifact)
    assert artifact.refutation == refutation
    assert persist["ledger"] is ledger
    assert persist["cross_period"] == cross_period
    audit = persist["shadow_audit"]
    assert isinstance(audit, dict)
    assert audit["shadow_status"] == "valid"
    assert audit["gap_rounds"] == 1
    assert audit["sufficiency_passed"] is True
    assert audit["refutation_overall"] == "upheld"
    assert audit["stop_check_passed"] is True
    assert audit["writer_applied"] is True
    assert audit["evidence_ledger_entries"] == len(ledger.entries) == 1
    assert audit["shadow_ledger_entries"] == len(shadow_ledger.entries) == 2
    assert audit["revision_events"] == 0
    # 长期事实账本只落 baseline ledger，影子补证账本不得写入
    assert captured["fact_ledger"] is ledger


# ============================================================================
# 节点 09：协作记账
# ============================================================================


class _MeterFakeLLM:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] = {}

    async def ainvoke(self, messages: object, **kwargs: object) -> SimpleNamespace:
        self.kwargs = kwargs
        config = kwargs.get("config")
        callbacks = config.get("callbacks", []) if isinstance(config, dict) else []
        for callback in callbacks:
            if getattr(callback, "raise_error", False):
                callback.on_llm_end(
                    SimpleNamespace(
                        usage_metadata={"input_tokens": 10, "output_tokens": 5}
                    )
                )
        return SimpleNamespace(
            content=json.dumps({"attribution_summary": "央行降准释放流动性是主因"})
        )


@pytest.mark.asyncio
async def test_collaboration_converge_passes_meter_kwargs_and_records_tokens() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _MeterFakeLLM()
    meter = TokenMeter(name="collab-test")
    activate(meter)
    try:
        out = await converge_with_analysts(
            trace,
            snapshot,
            llm,
            [AnalystResult(role="independent_0", claim="央行降准是主因", confidence=0.8)],
        )
    finally:
        deactivate()

    assert out.attribution_summary == "央行降准释放流动性是主因"
    assert "config" in llm.kwargs
    config = llm.kwargs["config"]
    assert isinstance(config, dict)
    assert "callbacks" in config
    usage = meter.usage("collaboration")
    assert usage.input_tokens == 10
    assert usage.output_tokens == 5
    assert meter.unknown_calls == 0


# ============================================================================
# 节点 08：局部回改 insufficient 扩容
# ============================================================================


def _trace_with_insufficient_counter(counter_id: str) -> object:
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"counter_evidence_ids": [counter_id]})
        if c.id == "industry_technology_supply"
        else c
        for c in trace.candidates
    ]
    return trace.model_copy(update={"candidates": candidates})


def _candidate_by_id(trace: object, candidate_id: str) -> object:
    return next(c for c in trace.candidates if c.id == candidate_id)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_local_revision_allows_insufficient_candidate_with_new_evidence() -> None:
    snapshot = _make_valid_snapshot()
    trace = _trace_with_insufficient_counter("NEWS_NEW")
    new_source = _source("NEWS_NEW", title="产业新证据", content="半导体供给受限")
    original_primary = _candidate_by_id(trace, "domestic_macro_policy")
    original_primary_verdict = original_primary.verdict  # type: ignore[attr-defined]

    outcome = await apply_local_revision(
        trace,  # type: ignore[arg-type]
        snapshot,
        run_id="run-1",
        extra_sources={"NEWS_NEW": new_source},
    )

    assert len(outcome.events) == 1
    revised = _candidate_by_id(outcome.trace, "industry_technology_supply")
    assert revised.status == "weak"  # type: ignore[attr-defined]
    assert "产业新证据" in revised.verdict  # type: ignore[attr-defined]
    assert "反证" in revised.verdict  # type: ignore[attr-defined]
    # 局部性：其余候选不改写
    assert _candidate_by_id(outcome.trace, "domestic_macro_policy").verdict == original_primary_verdict  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_local_revision_skips_insufficient_without_new_evidence() -> None:
    snapshot = _make_valid_snapshot()

    # 反证 id 不在任何来源里 → 跳过
    trace_missing = _trace_with_insufficient_counter("NEWS_NEW")
    outcome = await apply_local_revision(
        trace_missing,  # type: ignore[arg-type]
        snapshot,
        run_id="run-1",
    )
    assert outcome.events == ()
    assert _candidate_by_id(outcome.trace, "industry_technology_supply").status == "insufficient"  # type: ignore[attr-defined]

    # 反证 id 在快照里但无新增来源 → 保持旧的「insufficient 不可回改」行为
    trace_existing = _trace_with_insufficient_counter("NEWS_001")
    outcome2 = await apply_local_revision(
        trace_existing,  # type: ignore[arg-type]
        snapshot,
        run_id="run-1",
    )
    assert outcome2.events == ()
    assert _candidate_by_id(outcome2.trace, "industry_technology_supply").status == "insufficient"  # type: ignore[attr-defined]


# ============================================================================
# 节点 14：judgment_verification
# ============================================================================


def _judgment(**overrides: object) -> object:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    judgment, _claims, _evidence = trace_to_judgment(trace, snapshot)
    return judgment.model_copy(update=overrides) if overrides else judgment


def _observed(
    *,
    direction: str = "up",
    category: str | None = "domestic_macro_policy",
    next_trade_date: date | None = date(2026, 7, 20),
) -> ObservedMarketOutcome:
    return ObservedMarketOutcome(
        observed_at=datetime(2026, 7, 20, 15, 0, tzinfo=UTC),
        next_trade_date=next_trade_date,
        observed_direction=direction,  # type: ignore[arg-type]
        observed_primary_category=category,
    )


def test_verify_five_questions_correct_when_direction_and_cause_match() -> None:
    judgment = _judgment(market_move={"direction": "up"}, attribution_status="confirmed")

    record = verify_five_questions(judgment, observed=_observed())  # type: ignore[arg-type]

    assert isinstance(record, JudgmentVerificationRecord)
    assert record.judgment_id == judgment.judgment_id  # type: ignore[attr-defined]
    assert record.verify_at == judgment.verify_at  # type: ignore[attr-defined]
    assert record.expected_status == "confirmed"
    assert record.expected_primary_category == "domestic_macro_policy"
    assert record.direction_match is True
    assert record.cause_match is True
    assert record.verdict == "correct"
    assert record.observed_at == datetime(2026, 7, 20, 15, 0, tzinfo=UTC)


def test_verify_five_questions_wrong_and_partially_correct() -> None:
    judgment = _judgment(market_move={"direction": "up"})

    wrong = verify_five_questions(
        judgment,  # type: ignore[arg-type]
        observed=_observed(direction="down", category="global_risk_liquidity"),
    )
    assert wrong.direction_match is False
    assert wrong.cause_match is False
    assert wrong.verdict == "wrong"

    partial = verify_five_questions(
        judgment,  # type: ignore[arg-type]
        observed=_observed(direction="up", category="global_risk_liquidity"),
    )
    assert partial.direction_match is True
    assert partial.cause_match is False
    assert partial.verdict == "partially_correct"


def test_verify_five_questions_hypothesis_caps_correct_to_partially_correct() -> None:
    judgment = _judgment(
        market_move={"direction": "up"}, attribution_status="hypothesis"
    )

    record = verify_five_questions(judgment, observed=_observed())  # type: ignore[arg-type]

    assert record.expected_status == "hypothesis"
    assert record.direction_match is True
    assert record.cause_match is True
    assert record.verdict == "partially_correct"


def test_verify_five_questions_not_verifiable_without_usable_observation_or_criteria() -> None:
    judgment = _judgment(market_move={"direction": "up"})

    missing = verify_five_questions(judgment, observed=None)  # type: ignore[arg-type]
    assert missing.verdict == "not_verifiable"
    assert missing.direction_match is None
    assert missing.cause_match is None
    assert missing.reason

    unknown = verify_five_questions(
        judgment,  # type: ignore[arg-type]
        observed=_observed(direction="unknown"),
    )
    assert unknown.verdict == "not_verifiable"
    assert "unknown" in unknown.reason

    stale = verify_five_questions(
        judgment,  # type: ignore[arg-type]
        observed=_observed(next_trade_date=date(2026, 7, 17)),
    )
    assert stale.verdict == "not_verifiable"
    assert "早于验证日" in stale.reason

    no_criteria = verify_five_questions(
        _judgment(thesis="市场震荡整理"),  # type: ignore[arg-type]
        observed=_observed(),
    )
    assert no_criteria.verdict == "not_verifiable"
    assert no_criteria.direction_match is None
    assert no_criteria.cause_match is None

    insufficient = verify_five_questions(
        _judgment(market_move={"direction": "up"}, attribution_status="insufficient"),  # type: ignore[arg-type]
        observed=_observed(),
    )
    assert insufficient.verdict == "not_verifiable"


# ============================================================================
# 节点 14 生产接线：观测适配 + run_review 持久化路径写入 judgment_verification
# ============================================================================


def _snapshot_with_move(direction: str | None) -> object:
    """构造带/不带 market_move 的合法快照（direction=None 表示缺失）。"""
    snapshot = _make_valid_snapshot()
    if direction is None:
        return snapshot
    move = MarketMoveProfile(
        as_of="2026-07-17",
        kind="broad_same_direction",
        direction=direction,  # type: ignore[arg-type]
    )
    return snapshot.model_copy(update={"market_move": move})


def test_observe_market_outcome_maps_snapshot_and_trace() -> None:
    snapshot = _snapshot_with_move("up")
    trace = _make_valid_trace()

    observed = observe_market_outcome(snapshot, trace, report_date="2026-07-17")  # type: ignore[arg-type]

    assert observed.observed_at == snapshot.captured_at  # type: ignore[attr-defined]
    assert observed.next_trade_date == date(2026, 7, 17)
    assert observed.observed_direction == "up"
    assert observed.observed_primary_category == "domestic_macro_policy"

    # market_move 缺失 → unknown，不猜方向
    missing_move = observe_market_outcome(_snapshot_with_move(None), trace)  # type: ignore[arg-type]
    assert missing_move.observed_direction == "unknown"

    # primary_chain_id 为空 → observed_primary_category 为 None
    trace_no_primary = trace.model_copy(update={"primary_chain_id": None})
    no_primary = observe_market_outcome(snapshot, trace_no_primary)  # type: ignore[arg-type]
    assert no_primary.observed_primary_category is None


def _prev_judgment_with_verify_date() -> object:
    """上一交易日研判：verify_at 对齐当前观测日（2026-07-17），且经 V9 一致更新。"""
    judgment = _judgment(market_move={"direction": "up"})
    attribution_section = judgment.sections["attribution"].model_copy(  # type: ignore[attr-defined]
        update={"status": "confirmed"}
    )
    sections = {**judgment.sections, "attribution": attribution_section}  # type: ignore[attr-defined]
    return judgment.model_copy(  # type: ignore[attr-defined]
        update={
            "verify_at": date(2026, 7, 17),
            "attribution_status": "confirmed",
            "sections": sections,
        }
    )


def _prev_report_with_judgment(judgment: object) -> dict[str, object]:
    return {
        "id": 1,
        "report_type": "review",
        "report_date": "2026-07-16",
        "content": {
            "five_questions": {
                "schema_version": "five_questions.v1",
                "judgment": judgment.model_dump(mode="json"),  # type: ignore[attr-defined]
            }
        },
    }


@pytest.mark.asyncio
async def test_compute_judgment_verification_reads_prev_day_and_returns_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prev_report = _prev_report_with_judgment(_prev_judgment_with_verify_date())
    reads = AsyncMock(return_value=prev_report)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    payload = await review_module._compute_judgment_verification(
        _REPORT_DATE,
        _snapshot_with_move("up"),  # type: ignore[arg-type]
        _make_valid_trace(),
    )

    reads.assert_awaited_once_with("review", "2026-07-16")
    assert isinstance(payload, dict)
    assert payload["verdict"] == "correct"
    assert payload["reason"] == "预期方向与主因分类均与观测一致"
    assert payload["observed_direction"] == "up"
    assert payload["next_trade_date"] == "2026-07-17"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prev_report",
    [
        None,
        {"content": {}},
        {"content": {"five_questions": {}}},
        {"content": {"five_questions": {"judgment": {"judgment_id": "not-a-valid-judgment"}}}},
        {"content": "not-json"},
    ],
)
async def test_compute_judgment_verification_omits_on_unusable_prev_report(
    monkeypatch: pytest.MonkeyPatch, prev_report: object
) -> None:
    """上一日缺失/无五问/非法 judgment：返回 None，绝不抛异常。"""
    reads = AsyncMock(return_value=prev_report)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    payload = await review_module._compute_judgment_verification(
        _REPORT_DATE,
        _snapshot_with_move("up"),  # type: ignore[arg-type]
        _make_valid_trace(),
    )

    assert payload is None


@pytest.mark.asyncio
async def test_compute_judgment_verification_swallows_network_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = AsyncMock(side_effect=RuntimeError("node api down"))
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    payload = await review_module._compute_judgment_verification(
        _REPORT_DATE,
        _snapshot_with_move("up"),  # type: ignore[arg-type]
        _make_valid_trace(),
    )

    assert payload is None


def test_build_review_report_injects_judgment_verification_additively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    artifact = _artifact()
    verification = {
        "judgment_id": "judgment_20260716_market_ALL_1d",
        "verdict": "correct",
        "reason": "预期方向与主因分类均与观测一致",
    }

    baseline = review_module._build_review_report(artifact)
    injected = review_module._build_review_report(
        artifact, judgment_verification=verification
    )

    assert "judgment_verification" not in baseline["five_questions"]
    assert injected["five_questions"]["judgment_verification"] == verification
    # 旧键不受影响
    assert injected["display_report"] == baseline["display_report"]
    assert injected["judgment_id"] == baseline["judgment_id"]


def test_build_review_report_skips_judgment_verification_when_five_questions_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(
        review_module, "_report_five_questions_payload", lambda *a, **k: None
    )

    content = review_module._build_review_report(
        _artifact(), judgment_verification={"verdict": "correct"}
    )

    assert "five_questions" not in content


@pytest.mark.asyncio
async def test_persist_review_report_forwards_judgment_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    verification = {"judgment_id": "judgment_prev", "verdict": "wrong", "reason": "不一致"}
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value={"id": 1}),
    ) as save:
        ok = await review_module._persist_review_report(
            _REPORT_DATE, _artifact(), judgment_verification=verification
        )

    assert ok is True
    content = save.call_args.kwargs["content"]
    assert content["five_questions"]["judgment_verification"] == verification


@pytest.mark.asyncio
async def test_persist_review_report_omits_verification_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证缺失时其它内容照常落库，five_questions 不含 judgment_verification。"""
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value={"id": 1}),
    ) as save:
        ok = await review_module._persist_review_report(_REPORT_DATE, _artifact())

    assert ok is True
    content = save.call_args.kwargs["content"]
    assert content["five_questions"]["schema_version"] == "five_questions.v1"
    assert "judgment_verification" not in content["five_questions"]


@pytest.mark.asyncio
async def test_run_review_persist_path_computes_and_passes_judgment_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_review(persist=True) 持久化路径自动计算并把验证记录传给落库。"""
    _disable_review_flags(monkeypatch)
    snapshot = _snapshot_with_move("up")
    trace = _make_valid_trace()
    prev_report = _prev_report_with_judgment(_prev_judgment_with_verify_date())
    reads = AsyncMock(return_value=prev_report)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(
        review_module,
        "_generate_trace_entry",
        AsyncMock(return_value=review_module._ReviewGenerationResult(trace=trace, ledger=None)),
    )
    monkeypatch.setattr(review_module, "archive_market_trace_snapshot", lambda s: None)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(
        review_module, "set_cached_review", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", AsyncMock())
    monkeypatch.setattr(review_module, "_archive_review_shadow", lambda *a, **k: None)
    monkeypatch.setattr(review_module, "_ensure_review_lineage", AsyncMock())
    monkeypatch.setattr(review_module, "_persist_fact_ledger", lambda *a, **k: 0)
    monkeypatch.setattr(
        review_module, "_compute_cross_period", AsyncMock(return_value=None)
    )
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(review_module, "_persist_review_report", persist)

    result = await review_module.run_review(
        report_date=_REPORT_DATE,
        snapshot_kind="full",
        trace_id="verify-wiring-001",
        snapshot_override=snapshot,  # type: ignore[arg-type]
        persist=True,
    )

    assert result.status == "ok"
    persist.assert_awaited_once()
    verification = persist.await_args.kwargs["judgment_verification"]
    assert isinstance(verification, dict)
    assert verification["verdict"] == "correct"
    assert verification["reason"] == "预期方向与主因分类均与观测一致"


@pytest.mark.asyncio
async def test_run_review_persist_false_does_not_compute_or_write_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回放模式 persist=False 不触网、不写 judgment_verification。"""
    _disable_review_flags(monkeypatch)
    snapshot = _snapshot_with_move("up")
    trace = _make_valid_trace()
    reads = AsyncMock(side_effect=AssertionError("replay must not read prev report"))
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(
        review_module,
        "_generate_trace_entry",
        AsyncMock(return_value=review_module._ReviewGenerationResult(trace=trace, ledger=None)),
    )
    monkeypatch.setattr(
        review_module,
        "_compute_cross_period",
        AsyncMock(return_value=None),
    )

    result = await review_module.run_review(
        report_date=_REPORT_DATE,
        snapshot_kind="full",
        trace_id="verify-wiring-002",
        snapshot_override=snapshot,  # type: ignore[arg-type]
        persist=False,
    )

    assert result.status == "ok"
    assert isinstance(result.five_questions, dict)
    assert "judgment_verification" not in result.five_questions
    reads.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_review_snapshot_override_does_not_rearchive_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产问题回归：重跑传入已归档 snapshot_override 时不得重复归档 facts。

    归档目录用 ``open("x")`` 写不可变 ``<snapshot_id>-facts.json``；重跑同一归档
    快照若再次调用会抛 ``FileExistsError``，此前导致 5 天历史重跑全部 degraded。
    """
    _disable_review_flags(monkeypatch)
    snapshot = _snapshot_with_move("up")
    trace = _make_valid_trace()
    reads = AsyncMock(return_value=None)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(
        review_module,
        "_generate_trace_entry",
        AsyncMock(return_value=review_module._ReviewGenerationResult(trace=trace, ledger=None)),
    )
    archive_calls: list[object] = []

    def _archive_existing(snapshot_arg: object) -> None:
        # 模拟归档目录里已有同名 facts 文件：open("x") 抛 FileExistsError
        archive_calls.append(snapshot_arg)
        raise FileExistsError("facts already archived")

    monkeypatch.setattr(review_module, "archive_market_trace_snapshot", _archive_existing)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(
        review_module, "set_cached_review", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", AsyncMock())
    monkeypatch.setattr(review_module, "_archive_review_shadow", lambda *a, **k: None)
    monkeypatch.setattr(review_module, "_ensure_review_lineage", AsyncMock())
    monkeypatch.setattr(review_module, "_persist_fact_ledger", lambda *a, **k: 0)
    monkeypatch.setattr(
        review_module, "_compute_cross_period", AsyncMock(return_value=None)
    )
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(review_module, "_persist_review_report", persist)

    result = await review_module.run_review(
        report_date=_REPORT_DATE,
        snapshot_kind="full",
        trace_id="rerun-override-001",
        snapshot_override=snapshot,  # type: ignore[arg-type]
        persist=True,
    )

    assert result.status == "ok"
    assert archive_calls == []
    persist.assert_awaited_once()


# ============================================================================
# 节点 15：跨期溯源
# ============================================================================

_CURRENT = CrossPeriodPoint(
    date="2026-07-17",
    primary_category="policy",
    attribution_status="confirmed",
    direction="up",
    magnitude=1.2,
)


def _point(
    day: str,
    category: str | None,
    *,
    status: str | None = "confirmed",
    direction: str | None = "up",
) -> CrossPeriodPoint:
    return CrossPeriodPoint(
        date=day,
        primary_category=category,
        attribution_status=status,
        direction=direction,  # type: ignore[arg-type]
        magnitude=0.5,
    )


def test_classify_cross_period_trend_continuing() -> None:
    history = [
        _point("2026-07-10", "policy", direction="up"),
        _point("2026-07-13", "policy", direction="up"),
        _point("2026-07-14", "liquidity", direction="down"),
        _point("2026-07-15", "policy", direction="up"),
        _point("2026-07-16", "liquidity", direction="down"),
    ]

    result = classify_cross_period(_CURRENT, history, window=5)

    assert isinstance(result, CrossPeriodResult)
    assert result.label == "trend"
    assert result.transition == "continuing"
    assert result.window == 5
    assert result.dates == [
        "2026-07-10",
        "2026-07-13",
        "2026-07-14",
        "2026-07-15",
        "2026-07-16",
    ]
    assert result.missing_dates == []
    assert "3 日同一主因类别" in result.reason


def test_classify_cross_period_temporary_new_when_no_same_category() -> None:
    history = [
        _point("2026-07-13", "liquidity", direction="up"),
        _point("2026-07-14", "liquidity", direction="down"),
        _point("2026-07-15", "technology", direction="up"),
        _point("2026-07-16", "technology", direction="down"),
        _point("2026-07-17", "liquidity", direction="up"),
    ]

    # 当天记录与 current 同日 → 应被排除在历史窗外
    result = classify_cross_period(_CURRENT, history, window=5)

    assert result.label == "temporary"
    assert result.transition == "new"
    assert "2026-07-17" not in result.dates
    assert result.missing_dates == []


def test_classify_cross_period_temporary_new_when_below_trend_threshold() -> None:
    history = [
        _point("2026-07-13", "policy", direction="up"),
        _point("2026-07-14", "policy", direction="up"),
        _point("2026-07-15", "liquidity", direction="down"),
        _point("2026-07-16", "technology", direction="down"),
    ]

    result = classify_cross_period(_CURRENT, history, window=5)

    assert result.label == "temporary"
    assert result.transition == "new"
    assert "仅出现 2 次" in result.reason


def test_classify_cross_period_fading_for_old_driver_or_direction_conflict() -> None:
    old_driver = [
        _point("2026-07-13", "liquidity", direction="up"),
        _point("2026-07-14", "liquidity", direction="up"),
        _point("2026-07-15", "liquidity", direction="up"),
        _point("2026-07-16", "technology", direction="up"),
    ]
    fading = classify_cross_period(_CURRENT, old_driver, window=5)
    assert fading.label == "temporary"
    assert fading.transition == "fading"
    assert "liquidity" in fading.reason

    conflict = [
        _point("2026-07-13", "policy", direction="up"),
        _point("2026-07-14", "policy", direction="down"),
        _point("2026-07-15", "policy", direction="up"),
        _point("2026-07-16", "policy", direction="flat"),
    ]
    conflict_result = classify_cross_period(_CURRENT, conflict, window=5)
    assert conflict_result.label == "temporary"
    assert conflict_result.transition == "fading"
    assert "方向反复" in conflict_result.reason


def test_classify_cross_period_unclear_when_insufficient_or_missing() -> None:
    missing = [
        _point("2026-07-13", "policy", status="insufficient", direction=None),
        _point("2026-07-14", None, status="hypothesis", direction="up"),
        _point("2026-07-15", "policy", status="confirmed", direction="up"),
        _point("2026-07-16", "liquidity", status="confirmed", direction="down"),
    ]
    result = classify_cross_period(_CURRENT, missing, window=5)

    assert result.label == "unclear"
    assert result.transition == "unknown"
    assert result.missing_dates == ["2026-07-13", "2026-07-14"]
    assert "样本不足" in result.reason

    one_valid = [_point("2026-07-16", "policy")]
    short = classify_cross_period(_CURRENT, one_valid, window=5)
    assert short.label == "unclear"
    assert short.transition == "unknown"
    assert "仅有 1 日有效归因" in short.reason


def test_classify_cross_period_current_missing_category_is_unclear() -> None:
    history = [_point("2026-07-15", "policy"), _point("2026-07-16", "policy")]
    current = CrossPeriodPoint(
        date="2026-07-17",
        primary_category=None,
        attribution_status="insufficient",
        direction="unknown",
        magnitude=None,
    )

    result = classify_cross_period(current, history, window=2)

    assert result.label == "unclear"
    assert result.transition == "unknown"
    assert "当前主因类别缺失" in result.reason


@pytest.mark.asyncio
async def test_cross_period_gather_adapts_history_and_missing_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = TraceHistory(
        requested=5,
        days=[
            DailyTraceSummary(
                date="2026-07-14",
                attribution_status="confirmed",
                driver_type="policy",
                driver_summary="",
                direction="bullish",
                magnitude=0.8,
                confidence="high",
            ),
            DailyTraceSummary(
                date="2026-07-15",
                attribution_status="confirmed",
                driver_type="policy",
                driver_summary="",
                direction="bullish",
                magnitude=1.0,
                confidence="high",
            ),
            DailyTraceSummary(
                date="2026-07-16",
                attribution_status="confirmed",
                driver_type="policy",
                driver_summary="",
                direction="bullish",
                magnitude=0.6,
                confidence="high",
            ),
        ],
        missing_dates=["2026-07-13"],
    )

    async def fake_history(*, end_date: str, window: int) -> TraceHistory:
        assert end_date == "2026-07-16"
        assert window == 5
        return history

    monkeypatch.setattr(
        "aistock_agent.domain.attribution.historical_trace_summary.load_trace_history",
        fake_history,
    )

    result = await gather_cross_period_for_review(
        current=CrossPeriodPoint(
            date="2026-07-17",
            primary_category="policy",
            attribution_status="confirmed",
            direction="up",
            magnitude=1.2,
        ),
        end_date="2026-07-16",
        window=5,
    )

    assert result.label == "trend"
    assert result.transition == "continuing"
    assert result.missing_dates == ["2026-07-13"]


def test_cross_period_point_for_trace_maps_snapshot_and_trace() -> None:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    point = cross_period_point_for_trace(trace, snapshot, trade_date=_REPORT_DATE)

    assert point.date == _REPORT_DATE
    assert point.attribution_status == "confirmed"
    assert point.direction == "up"
    assert point.magnitude == pytest.approx(1.2)
    assert point.primary_category
