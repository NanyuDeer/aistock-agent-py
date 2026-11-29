"""P0-RK-03：review trace/ledger → 研究契约的确定性映射。"""

from datetime import timedelta

from aistock_agent.research.contracts.research import ResearchGap
from aistock_agent.research.controller.sufficiency import evaluate_sufficiency
from aistock_agent.research.review_sufficiency import (
    build_review_contracts,
    evaluate_review_sufficiency,
    high_materiality_gaps,
    render_gap_query_block,
)
from aistock_agent.schemas.market_trace import SourceRecord
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _extra_source(snapshot, *, source_id: str = "SEARCH_02_01") -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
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


def _extra_source_without_time(snapshot) -> SourceRecord:
    """无事件时间的检索来源：事件时间只能退化为抓取时间，时间置信度降为 medium。"""
    return _extra_source(snapshot, source_id="SEARCH_02_02").model_copy(
        update={"occurred_at": None}
    )


def test_maps_candidates_sources_and_edges():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    extra = {
        "SEARCH_02_01": _extra_source(snapshot),
        "SEARCH_02_02": _extra_source_without_time(snapshot),
    }
    bundle = build_review_contracts(trace, snapshot, extra_sources=extra)
    assert [h.ref for h in bundle.hypotheses] == [
        "domestic_macro_policy:v1",
        "global_risk_liquidity:v1",
    ]
    assert [item.evidence_id for item in bundle.evidence] == sorted(
        set(snapshot.sources) | {"SEARCH_02_01", "SEARCH_02_02"}
    )
    evidence = {item.evidence_id: item for item in bundle.evidence}
    assert "NEWS_001" in evidence
    assert "SEARCH_02_01" in evidence
    assert "SEARCH_02_02" in evidence
    assert "domestic_macro_policy:v1" in evidence["NEWS_001"].supports_hypothesis_refs
    assert bundle.edges
    assert all(edge.mechanism for edge in bundle.edges)


def test_evidence_completeness_and_time_invariants():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    extra = {
        "SEARCH_02_01": _extra_source(snapshot),
        "SEARCH_02_02": _extra_source_without_time(snapshot),
    }
    bundle = build_review_contracts(trace, snapshot, extra_sources=extra)

    assert {item.evidence_id for item in bundle.evidence} == set(snapshot.sources) | {
        "SEARCH_02_01",
        "SEARCH_02_02",
    }
    assert all(item.as_of == snapshot.captured_at for item in bundle.evidence)
    assert all(item.fetched_at == snapshot.captured_at for item in bundle.evidence)

    no_time = next(item for item in bundle.evidence if item.evidence_id == "SEARCH_02_02")
    assert no_time.event_time == snapshot.captured_at
    assert no_time.published_at == snapshot.captured_at
    assert no_time.time_confidence == "medium"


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


def test_valid_review_trace_has_no_unsupported_gaps():
    """有效 trace 的占位量级/反事实缺口必须被过滤，不能抬高 passed。

    missing_evidence / time_order / alternative / edge_support 仍是真实检查
    （分别由下面的用例覆盖）。
    """
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    report = evaluate_review_sufficiency(trace, snapshot)

    assert [g for g in report.gaps if g.gap_type in {"magnitude", "invalidator"}] == []
    assert report.passed is True


def _gap_types(report) -> set[str]:  # noqa: ANN001
    return {gap.gap_type for gap in report.gaps}


def test_unsupported_checks_are_real_and_filtered():
    """占位文本被清空后上游真的产出 magnitude/invalidator，再被适配器过滤。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    bundle = build_review_contracts(trace, snapshot)
    raw = evaluate_sufficiency(
        run_id=snapshot.snapshot_id,
        issue_id=f"review:{snapshot.trade_date}",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        hypotheses=bundle.hypotheses,
        evidence=bundle.evidence,
        causal_edges=bundle.edges,
    )
    # 证明过滤不是 no-op：真实 trace 的边已清空占位文本，上游必然产出这类缺口。
    assert {"magnitude", "invalidator"} <= _gap_types(raw)
    assert raw.passed is False

    report = evaluate_review_sufficiency(trace, snapshot)
    assert not [g for g in report.gaps if g.gap_type in {"magnitude", "invalidator"}]
    assert report.passed is True


def test_filter_keeps_real_gap_types():
    """过滤只针对未评估维度，真实检查的缺口必须保留。"""
    snapshot = _make_valid_snapshot()
    base = _make_valid_trace()

    # alternative：只剩一个 live 候选（单一故事无法排除竞争解释）。
    single = base.model_copy(
        update={
            "candidates": [
                candidate
                for candidate in base.candidates
                if candidate.id == "domestic_macro_policy"
            ]
        }
    )
    assert _gap_types(evaluate_review_sufficiency(single, snapshot)) == {"alternative"}

    # time_order：检索证据的事件时间晚于冻结快照。
    late = _extra_source(snapshot, source_id="SEARCH_02_09").model_copy(
        update={"occurred_at": snapshot.captured_at + timedelta(hours=1)}
    )
    time_report = evaluate_review_sufficiency(
        base, snapshot, extra_sources={"SEARCH_02_09": late}
    )
    assert "time_order" in _gap_types(time_report)

    # edge_support：清空链节点证据 → 边无支撑，必须拦截。
    def strip_node_evidence(candidate):  # noqa: ANN001
        if candidate.chain is None:
            return candidate
        nodes = [
            node.model_copy(update={"evidence_ids": []}) for node in candidate.chain.nodes
        ]
        return candidate.model_copy(
            update={"chain": candidate.chain.model_copy(update={"nodes": nodes})}
        )

    no_support = base.model_copy(
        update={"candidates": [strip_node_evidence(c) for c in base.candidates]}
    )
    assert "edge_support" in _gap_types(evaluate_review_sufficiency(no_support, snapshot))


def test_filters_unsupported_gaps_and_recomputes_passed(monkeypatch):
    """即便上游产出 magnitude/invalidator 缺口，适配器也必须过滤并重算 passed。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    base_report = evaluate_review_sufficiency(trace, snapshot)
    assert base_report.gaps == []

    fake_gaps = [
        ResearchGap(
            gap_id=f"gap_{gap_type}_000",
            run_id=snapshot.snapshot_id,
            issue_id=f"review:{snapshot.trade_date}",
            gap_type=gap_type,
            description=f"{gap_type}:placeholder",
            materiality="medium",
            status="open",
        )
        for gap_type in ("magnitude", "invalidator")
    ]

    def fake_evaluate(**kwargs):  # noqa: ANN003, ARG001
        return base_report.model_copy(update={"gaps": fake_gaps, "passed": False})

    monkeypatch.setattr(
        "aistock_agent.research.review_sufficiency.evaluate_sufficiency",
        fake_evaluate,
    )

    report = evaluate_review_sufficiency(trace, snapshot)

    assert report.gaps == []
    assert report.passed is True
