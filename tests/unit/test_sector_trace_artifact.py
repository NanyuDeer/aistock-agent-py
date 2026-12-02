"""T08：sector_trace 1 档-B（AttributionArtifact 契约 + 影子 + 回放隔离）。

失败预期（实现前）：
- 无 AttributionArtifact 契约 / 构建器；
- run_sector_trace / save_sector_trace_report 不产影子信封；
- sector_trace 顶层 write_run_archive 未被回放隔离。
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.agents.workers import sector_trace as st
from aistock_agent.agents.workers.sector_trace import (
    SectorTraceRunResult,
    save_sector_trace_report,
)
from aistock_agent.agents.workers.sector_trace_artifact import (
    build_sector_trace_artifact,
)
from aistock_agent.config import settings
from aistock_agent.iterate import replay_layer
from aistock_agent.iterate.adapters import get_adapter
from aistock_agent.iterate.replay_layer import (
    apply_replay_patches,
    remove_replay_patches,
)
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope
from aistock_agent.research.lineage import ParentResolution
from aistock_agent.schemas.sector_trace import (
    SectorChainResult,
    SectorStage,
    SourceRef,
)

_DATE = "2026-12-01"
_SECTOR = "半导体"


def _trace_result(*, sufficient: bool = True) -> dict[str, object]:
    return {
        "chain_id": "c1",
        "sector": _SECTOR,
        "attribution_status": "sufficient" if sufficient else "insufficient",
        "confidence": "high" if sufficient else "low",
        "conclusion": "存储涨价叠加政策监管预期，板块承压。" if sufficient else "",
        "stages": [
            {
                "kind": "trigger",
                "headline": "存储芯片涨价",
                "claims": ["存储芯片现货涨价"],
                "evidence": [
                    {"url": "https://example.com/a", "title": "存储芯片涨价"},
                    {"url": "https://example.com/b", "title": "政策监管收紧"},
                ]
                if sufficient
                else [],
            },
            {
                "kind": "transmission",
                "headline": "成本传导",
                "claims": [],
                "evidence": [{"url": "https://example.com/a", "title": "存储芯片涨价"}]
                if sufficient
                else [],
            },
        ],
    }


def _run_result(*, sufficient: bool = True) -> SectorTraceRunResult:
    return SectorTraceRunResult(
        report_date=_DATE,
        sector=_SECTOR,
        trace_result=_trace_result(sufficient=sufficient),
        snapshot={"sector": {"name": _SECTOR}},
    )


def _chain_result(*, sufficient: bool = True) -> SectorChainResult:
    return SectorChainResult(
        chain_id="c1",
        sector=_SECTOR,
        attribution_status="sufficient" if sufficient else "insufficient",
        confidence="high" if sufficient else "low",
        conclusion="存储涨价叠加政策监管预期，板块承压。" if sufficient else "",
        stages=[
            SectorStage(
                kind="trigger",
                headline="存储芯片涨价",
                claims=["存储芯片现货涨价"],
                evidence=(
                    [SourceRef(url="https://example.com/a", title="存储芯片涨价")]
                    if sufficient
                    else []
                ),
            )
        ],
    )


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "attribution_mode", mode)


# ---- 契约构建器 ----


def test_builder_ok_with_evidence_and_parent() -> None:
    artifact = build_sector_trace_artifact(
        sector=_SECTOR,
        trace_result=_trace_result(),
        report_date=_DATE,
        run_id="sector_trace:2026-12-01:半导体:abc",
        parent_judgment_ids=[f"review:{_DATE}"],
        parent_status="ok",
        relation="explain",
    )
    assert artifact.profile == "sector_trace"
    assert artifact.judgment_id == f"sector_trace:{_DATE}:{_SECTOR}"
    assert artifact.status == "ok"
    assert artifact.confidence == "high"
    assert artifact.primary_cause.startswith("存储涨价")
    # URL 去重且保持链内顺序
    assert artifact.evidence_ids == [
        "url:https://example.com/a",
        "url:https://example.com/b",
    ]
    assert artifact.source_level == "market_fact+event_evidence"
    assert artifact.parent_judgment_ids == [f"review:{_DATE}"]
    assert artifact.relation == "explain"


def test_builder_insufficient_without_evidence() -> None:
    artifact = build_sector_trace_artifact(
        sector=_SECTOR,
        trace_result=_trace_result(sufficient=False),
        report_date=_DATE,
        run_id="r",
        parent_judgment_ids=[],
        parent_status="parent_missing",
        relation=None,
    )
    assert artifact.status == "insufficient"
    assert artifact.evidence_ids == []
    assert artifact.source_level == "market_fact"
    assert artifact.parent_status == "parent_missing"


# ---- 影子归档 ----


@pytest.mark.asyncio
async def test_run_sector_trace_archives_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "shadow")
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(
            st, "build_sector_snapshot", AsyncMock(return_value={"sector": {}})
        ),
        patch.object(
            st, "_generate_sector_trace_with_retry", AsyncMock(return_value=_chain_result())
        ),
        patch.object(
            st,
            "resolve_persisted_parents",
            AsyncMock(return_value=ParentResolution((f"review:{_DATE}",), "ok")),
        ),
        patch.object(st.node_api, "save_analysis_report", AsyncMock(return_value={})),
        patch.object(st, "write_run_archive", writer),
    ):
        await st.run_sector_trace(
            report_date=_DATE,
            sector_name=_SECTOR,
            sector_row={"name": _SECTOR},
            persist_report=True,
        )

    writer.assert_called_once()
    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.feature_id == "sector_trace"
    assert envelope.profile == "sector_trace"
    assert envelope.candidate.content_type == "json"
    assert envelope.candidate.status == "valid"
    assert envelope.candidate.content["target"] == _SECTOR
    assert envelope.baseline.content_type == "json"


@pytest.mark.asyncio
async def test_run_sector_trace_skips_shadow_when_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "off")
    writer = MagicMock()
    with (
        patch.object(
            st, "build_sector_snapshot", AsyncMock(return_value={"sector": {}})
        ),
        patch.object(
            st, "_generate_sector_trace_with_retry", AsyncMock(return_value=_chain_result())
        ),
        patch.object(
            st,
            "resolve_persisted_parents",
            AsyncMock(return_value=ParentResolution((), None)),
        ),
        patch.object(st.node_api, "save_analysis_report", AsyncMock(return_value={})),
        patch.object(st, "write_run_archive", writer),
    ):
        await st.run_sector_trace(
            report_date=_DATE,
            sector_name=_SECTOR,
            sector_row={"name": _SECTOR},
            persist_report=True,
        )

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_multi_sector_report_archives_one_shadow_per_sector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "shadow")
    writer = MagicMock(return_value=Path("a.json"))
    results = [
        _run_result(),
        SectorTraceRunResult(
            report_date=_DATE,
            sector="存储",
            trace_result={**_trace_result(), "sector": "存储"},
            snapshot={"sector": {"name": "存储"}},
        ),
    ]
    with (
        patch.object(
            st,
            "resolve_persisted_parents",
            AsyncMock(return_value=ParentResolution((), None)),
        ),
        patch.object(st.node_api, "save_analysis_report", AsyncMock(return_value={})),
        patch.object(st, "write_run_archive", writer),
    ):
        saved = await save_sector_trace_report(report_date=_DATE, results=results)

    assert saved == [_SECTOR, "存储"]
    assert writer.call_count == 2


@pytest.mark.asyncio
async def test_sector_trace_write_run_archive_isolated_in_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {"market_snapshot": {"trade_date": _DATE}}
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    with patch.object(st, "write_run_archive", return_value=None) as writer_spy:
        apply_replay_patches(get_adapter("sector_trace"))
        try:
            assert (
                st.write_run_archive(
                    profile="sector_trace",
                    run_id="r",
                    report_date=_DATE,
                    payload={},
                )
                is True
            )
            writer_spy.assert_not_called()
        finally:
            remove_replay_patches()
