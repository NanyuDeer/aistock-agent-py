"""REVIEW-03：review 判断血缘落 artifact / 报告。

规范 §5.7：只引用已存在（当日已落库）的上游 judgment_id；缺失标 parent_missing，
禁止伪造。
"""

from unittest.mock import AsyncMock

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.schemas.lineage import JudgmentLineage
from aistock_agent.schemas.market_trace import MarketTraceResult, ReviewArtifact
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def test_judgment_lineage_supports_parent_status() -> None:
    """parent_missing 必须可显式标注，而不是靠空列表猜。"""
    lineage = JudgmentLineage(
        judgment_id="review:2026-12-01",
        profile="review",
        trade_date="2026-12-01",
        parent_status="parent_missing",
    )
    assert lineage.parent_status == "parent_missing"


@pytest.mark.asyncio
async def test_resolve_parents_both_reports_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """morning / midday 都已落库 → 引用规范定义的确定性 ID，状态 ok。"""
    reads = AsyncMock(
        side_effect=[
            {"content": {"judgment_id": "morning:2026-12-01"}},
            {"content": {"midday_judgment": {"lineage": {"judgment_id": "midday:2026-12-01"}}}},
        ]
    )
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    parents, parent_status = await review_module._resolve_review_parents("2026-12-01")

    assert parents == ["morning:2026-12-01", "midday:2026-12-01"]
    assert parent_status == "ok"


@pytest.mark.asyncio
async def test_resolve_parents_missing_one_marks_parent_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有 morning 落库 → 只引用 morning，并显式标 parent_missing。"""
    reads = AsyncMock(side_effect=[{"content": {"judgment_id": "morning:2026-12-01"}}, None])
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    parents, parent_status = await review_module._resolve_review_parents("2026-12-01")

    assert parents == ["morning:2026-12-01"]
    assert parent_status == "parent_missing"


@pytest.mark.asyncio
async def test_resolve_parents_none_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游都没落库（如手工补历史）→ 不引用任何父，状态留空。"""
    reads = AsyncMock(return_value=None)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    parents, parent_status = await review_module._resolve_review_parents("2026-12-01")

    assert parents == []
    assert parent_status is None


@pytest.mark.asyncio
async def test_resolve_parents_read_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """读取异常不得崩溃，也不得伪造父 → parent_missing。"""
    reads = AsyncMock(side_effect=RuntimeError("node down"))
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    parents, parent_status = await review_module._resolve_review_parents("2026-12-01")

    assert parents == []
    assert parent_status == "parent_missing"


@pytest.mark.asyncio
async def test_ensure_lineage_attached_before_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """artifact 在写缓存前就带 lineage，避免缓存里丢 judgment_id。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown="md",
        trace_summary="s",
        sectors=[],
    )
    reads = AsyncMock(
        side_effect=[
            {"content": {"judgment_id": "morning:2026-12-01"}},
            {"content": {"judgment_id": "midday:2026-12-01"}},
        ]
    )
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    await review_module._ensure_review_lineage(artifact, "2026-12-01")

    assert artifact.trace.lineage is not None
    assert artifact.trace.lineage.judgment_id == "review:2026-12-01"
    assert artifact.trace.lineage.parent_judgment_ids == [
        "morning:2026-12-01",
        "midday:2026-12-01",
    ]
    assert artifact.trace.lineage.relation == "verify"
    assert artifact.trace.lineage.parent_status == "ok"


def test_build_review_report_exposes_lineage_top_level() -> None:
    """报告 content 顶层携带血缘，下游无需深入 market_trace.trace 才能取到。"""
    snapshot = _make_valid_snapshot()
    trace = MarketTraceResult.model_validate(_make_valid_trace().model_dump())
    review_module.attach_review_lineage(
        trace,
        "2026-12-01",
        parent_judgment_ids=["morning:2026-12-01", "midday:2026-12-01"],
        parent_status="ok",
    )
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown="md",
        trace_summary="s",
        sectors=[],
        artifact_id="review_artifact:2026-12-01",
    )

    content = review_module._build_review_report(artifact)

    assert content["judgment_id"] == "review:2026-12-01"
    assert content["artifact_id"] == "review_artifact:2026-12-01"
    assert content["parent_judgment_ids"] == [
        "morning:2026-12-01",
        "midday:2026-12-01",
    ]
    assert content["relation"] == "verify"
    assert content["parent_status"] == "ok"


def test_attach_with_ok_parents_uses_relation_selector() -> None:
    """父判断齐备 → relation_selector(intent=verify) 推导出 verify。"""
    trace = MarketTraceResult.model_construct(confidence="high")

    review_module.attach_review_lineage(
        trace,
        "2026-12-01",
        parent_judgment_ids=["morning:2026-12-01", "midday:2026-12-01"],
        parent_status="ok",
    )

    assert trace.lineage is not None
    assert trace.lineage.parent_status == "ok"
    assert trace.lineage.relation == "verify"


def test_attach_without_parents_marks_parent_missing() -> None:
    """无父 → parent_missing + relation=None（不猜 relation）。"""
    trace = MarketTraceResult.model_construct(confidence="high")

    review_module.attach_review_lineage(trace, "2026-12-01", parent_status=None)

    assert trace.lineage is not None
    assert trace.lineage.parent_judgment_ids == []
    assert trace.lineage.parent_status == "parent_missing"
    assert trace.lineage.relation is None


@pytest.mark.asyncio
async def test_ensure_lineage_sets_artifact_id_even_when_lineage_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """artifact_id 是 §5.6 外层必填：旧缓存已有 lineage 时也要补齐。"""
    snapshot = _make_valid_snapshot()
    trace = MarketTraceResult.model_validate(_make_valid_trace().model_dump())
    review_module.attach_review_lineage(
        trace,
        "2026-12-01",
        parent_judgment_ids=["morning:2026-12-01"],
        parent_status="ok",
    )
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown="md",
        trace_summary="s",
        sectors=[],
    )
    reads = AsyncMock(return_value=None)
    monkeypatch.setattr(review_module.node_api, "get_analysis_report_quiet", reads)

    await review_module._ensure_review_lineage(artifact, "2026-12-01")

    assert artifact.artifact_id == "review_artifact:2026-12-01"
    # lineage 已存在时不重复解析父。
    reads.assert_not_awaited()
