"""任务 7 Task 5：``run_review`` 回放入口（``snapshot_override`` / ``persist=False``）。

锁定行为：
- ``persist=False`` 时跳过所有生产副作用（归档快照/复盘报告、缓存、写库、生产影子归档、
  scene 探针、父 lineage 网络解析），但仍跑 LLM 主链并返回可落盘产物；
- 正常路径（``persist=True`` 无 override）行为不变：仍调用 build + 归档/缓存/写库；
- ``snapshot_override`` 生效且跳过 ``build_fn(report_date)``；仍做 discovery 校验。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from tests.unit.test_review_validation import (
    _VALID_TRACE_DICT,
    _make_valid_snapshot,
)


def _disable_flags(monkeypatch: pytest.MonkeyPatch) -> None:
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


def _fake_llm() -> AsyncMock:
    llm = AsyncMock()
    llm.ainvoke.return_value = AIMessage(
        content=json.dumps(_VALID_TRACE_DICT, ensure_ascii=False)
    )
    return llm


@pytest.mark.asyncio
async def test_run_review_persist_false_skips_all_production_side_effects(
    monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    _disable_flags(monkeypatch)
    snapshot = _make_valid_snapshot()

    mocker.patch.object(review_module, "_build_trace_llm", return_value=_fake_llm())
    archive_snapshot = mocker.patch.object(review_module, "archive_market_trace_snapshot")
    archive_review = mocker.patch.object(review_module, "archive_review", return_value=True)
    set_cached = mocker.patch.object(
        review_module, "set_cached_review", new=AsyncMock(return_value=True)
    )
    persist = mocker.patch.object(
        review_module, "_persist_review_report", new=AsyncMock(return_value=True)
    )
    shadow_archive = mocker.patch.object(review_module, "_archive_review_shadow")
    scene = mocker.patch.object(
        review_module, "_attach_scene_confirmations", new=AsyncMock()
    )
    ensure_lineage = mocker.patch.object(
        review_module, "_ensure_review_lineage", new=AsyncMock()
    )
    compute_cross = mocker.patch.object(
        review_module, "_compute_cross_period", new=AsyncMock(return_value={"label": "unclear"})
    )
    persist_facts = mocker.patch.object(review_module, "_persist_fact_ledger")
    existing = mocker.patch.object(
        review_module.node_api, "get_analysis_report_quiet", new=AsyncMock(return_value=None)
    )
    build_market = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.build_market_trace_snapshot",
        new=AsyncMock(side_effect=AssertionError("replay must not build snapshot")),
    )
    build_quick = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.build_quick_snapshot",
        new=AsyncMock(side_effect=AssertionError("replay must not build quick snapshot")),
    )

    result = await review_module.run_review(
        report_date="2026-07-17",
        snapshot_kind="quick",
        trace_id="replay-001",
        snapshot_override=snapshot,
        persist=False,
    )

    assert result.status == "ok"
    assert result.markdown
    assert isinstance(result.trace, dict)
    assert result.trace["attribution_status"] == "confirmed"
    assert result.trace["lineage"]["judgment_id"] == "review:2026-07-17"
    assert isinstance(result.snapshot, dict)
    assert result.snapshot["snapshot_id"] == snapshot.snapshot_id
    assert isinstance(result.five_questions, dict)
    assert result.five_questions["schema_version"] == "five_questions.v1"
    assert result.five_questions["date"] == "2026-07-17"
    assert result.five_questions["cross_period"] == {"label": "unclear"}
    assert result.ledger_entries == 0
    assert result.refutation is None

    archive_snapshot.assert_not_called()
    archive_review.assert_not_called()
    set_cached.assert_not_awaited()
    persist.assert_not_awaited()
    shadow_archive.assert_not_called()
    scene.assert_not_awaited()
    ensure_lineage.assert_not_awaited()
    persist_facts.assert_not_called()
    existing.assert_not_awaited()
    build_market.assert_not_awaited()
    build_quick.assert_not_awaited()
    # 回放仍做跨期计算（可降级）
    compute_cross.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_review_normal_path_keeps_side_effects_and_result_shape(
    monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    _disable_flags(monkeypatch)
    snapshot = _make_valid_snapshot()

    mocker.patch.object(review_module, "_build_trace_llm", return_value=_fake_llm())
    archive_snapshot = mocker.patch.object(review_module, "archive_market_trace_snapshot")
    archive_review = mocker.patch.object(review_module, "archive_review", return_value=True)
    set_cached = mocker.patch.object(
        review_module, "set_cached_review", new=AsyncMock(return_value=True)
    )
    persist = mocker.patch.object(
        review_module, "_persist_review_report", new=AsyncMock(return_value=True)
    )
    shadow_archive = mocker.patch.object(review_module, "_archive_review_shadow")
    scene = mocker.patch.object(
        review_module, "_attach_scene_confirmations", new=AsyncMock()
    )
    ensure_lineage = mocker.patch.object(
        review_module, "_ensure_review_lineage", new=AsyncMock()
    )
    compute_cross = mocker.patch.object(
        review_module, "_compute_cross_period", new=AsyncMock(return_value=None)
    )
    mocker.patch.object(review_module, "_persist_fact_ledger")
    build_market = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.build_market_trace_snapshot",
        new=AsyncMock(return_value=snapshot),
    )

    result = await review_module.run_review(
        report_date="2026-07-17",
        snapshot_kind="full",
        trace_id="normal-001",
    )

    assert result.status == "ok"
    assert result.markdown
    # 正常路径返回字段保持旧形状（新字段保持默认空）
    assert result.five_questions is None
    assert result.trace is None
    assert result.snapshot is None
    assert result.shadow_audit is None
    assert result.refutation is None
    assert result.tokens is None

    build_market.assert_awaited_once_with("2026-07-17")
    archive_snapshot.assert_called_once_with(snapshot)
    archive_review.assert_called_once()
    set_cached.assert_awaited_once()
    persist.assert_awaited_once()
    shadow_archive.assert_called_once()
    scene.assert_awaited_once()
    ensure_lineage.assert_awaited_once()
    compute_cross.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_review_snapshot_override_still_validates_discovery(
    monkeypatch: pytest.MonkeyPatch, mocker
) -> None:
    _disable_flags(monkeypatch)
    snapshot = _make_valid_snapshot()
    mocker.patch.object(
        review_module,
        "validate_snapshot_discovery",
        side_effect=ValueError("invalid discovery"),
    )
    build_market = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.build_market_trace_snapshot",
        new=AsyncMock(side_effect=AssertionError("should not build")),
    )

    result = await review_module.run_review(
        report_date="2026-07-17",
        snapshot_kind="full",
        trace_id="replay-invalid-001",
        snapshot_override=snapshot,
        persist=False,
    )

    assert result.status == "degraded"
    assert review_module.DEGRADED_RESPONSE in result.markdown
    build_market.assert_not_awaited()
