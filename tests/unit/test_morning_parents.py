"""MORNING-T1-02：父判断改为统一 resolver（§5.7）+ 契约影子统一信封。

覆盖三分支：
- 父存在（review 已落库 + prediction 可读）→ 规范 ID + ok；
- 父缺失（review/prediction 均读不到）→ 空列表 + parent_missing；
- prediction 读取异常 → 只引用已读到的父 + parent_missing + UNVERIFIED 诊断。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.agents.workers import morning
from aistock_agent.agents.workers.morning_t1 import MorningT1Result, MorningT1State
from aistock_agent.config import settings
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.research.lineage import ParentResolution

REPORT_DATE = "2026-11-28"
PREV_DATE = "2026-11-27"
AS_OF = datetime.fromisoformat(f"{REPORT_DATE}T08:30:00+08:00")


def _normal_report() -> dict[str, object]:
    return {
        "display_report": {
            "summary": "隔夜美股走弱，A股开盘承压。",
            "details": "正常晨报内容" * 30,
            "stocks": ["600519"],
            "risks": ["成交量不足"],
        },
        "podcast_brief": "播报摘要",
        "schema_version": "2.0",
    }


def _patch_writer():
    return patch.object(morning, "write_run_archive", MagicMock(return_value=Path("archive.json")))


def test_attach_persist_ids_adds_canonical_ids_without_touching_display() -> None:
    report: dict[str, object] = {"display_report": {"summary": "早报"}}

    out = morning._attach_persist_ids(report, REPORT_DATE)

    assert out["judgment_id"] == f"morning:{REPORT_DATE}"
    assert out["artifact_id"] == f"briefing_morning:{REPORT_DATE}"
    assert out["display_report"] == {"summary": "早报"}
    # 持久化元数据只进落库副本，不改内存报告（缓存/影子基线保持原样）
    assert "judgment_id" not in report


def test_attach_persist_ids_keeps_existing_values() -> None:
    report = {"judgment_id": "morning:custom"}

    out = morning._attach_persist_ids(report, REPORT_DATE)

    assert out["judgment_id"] == "morning:custom"


@pytest.mark.asyncio
async def test_contract_shadow_uses_persisted_parents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review 已落库 + prediction 可读 → 规范父 ID、ok、carry_forward。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    resolve = AsyncMock(return_value=ParentResolution((f"review:{PREV_DATE}",), "ok"))

    with (
        patch.object(morning, "resolve_persisted_parents", resolve),
        patch.object(
            morning.node_api,
            "list_predictions",
            new=AsyncMock(
                return_value=[
                    {
                        "prediction": {
                            "lineage": {"judgment_id": f"prediction:{PREV_DATE}:market"}
                        }
                    }
                ]
            ),
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_shadow(
            _normal_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )

    payload = writer.call_args.kwargs["payload"]
    container = ShadowComparisonEnvelope.model_validate(payload)
    assert container.baseline.content_type == "dual_layer"
    assert container.candidate.content_type == "briefing_v1"

    candidate = container.candidate.content
    assert isinstance(candidate, dict)
    assert candidate["parent_judgment_ids"] == [
        f"review:{PREV_DATE}",
        f"prediction:{PREV_DATE}:market",
    ]
    assert candidate["parent_status"] == "ok"
    assert candidate["relation"] == "carry_forward"
    assert container.comparison is not None
    assert container.comparison["parent_unverified"] == []


@pytest.mark.asyncio
async def test_contract_shadow_missing_parents_marks_parent_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游都读不到 → 空父列表 + parent_missing，不伪造 ID。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    resolve = AsyncMock(return_value=ParentResolution((), None))

    with (
        patch.object(morning, "resolve_persisted_parents", resolve),
        patch.object(
            morning.node_api,
            "get_analysis_report_quiet",
            new=AsyncMock(return_value=None),
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_shadow(
            _normal_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )

    candidate = ShadowComparisonEnvelope.model_validate(
        writer.call_args.kwargs["payload"]
    ).candidate.content
    assert isinstance(candidate, dict)
    assert candidate["parent_judgment_ids"] == []
    assert candidate["parent_status"] == "parent_missing"
    assert candidate["relation"] is None


@pytest.mark.asyncio
async def test_prediction_read_error_is_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prediction 读取异常 → 不引用该父、标 parent_missing 并记录 UNVERIFIED。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    resolve = AsyncMock(return_value=ParentResolution((f"review:{PREV_DATE}",), "ok"))

    with (
        patch.object(morning, "resolve_persisted_parents", resolve),
        patch.object(
            morning.node_api,
            "get_analysis_report_quiet",
            new=AsyncMock(side_effect=RuntimeError("report read boom")),
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_shadow(
            _normal_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )

    container = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    candidate = container.candidate.content
    assert isinstance(candidate, dict)
    assert candidate["parent_judgment_ids"] == [f"review:{PREV_DATE}"]
    assert candidate["parent_status"] == "parent_missing"
    assert candidate["relation"] == "carry_forward"
    assert container.comparison is not None
    assert container.comparison["parent_unverified"] == [f"prediction:{PREV_DATE}:market"]


def _t1_result() -> MorningT1Result:
    from aistock_agent.agents.workers.morning_briefing import build_morning_envelope

    state = MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[],
    )
    return MorningT1Result(
        status="ok",
        envelope=build_morning_envelope(report=_normal_report(), report_date=REPORT_DATE),
        state=state,
        error=None,
        tokens={"meter": "morning_t1", "budget": 0, "total_tokens": 0, "phases": {}},
    )


@pytest.mark.asyncio
async def test_t1_shadow_receives_resolved_parents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 影子不得再硬编码父 ID：resolved parents/status/relation 透传给 runner。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    resolve = AsyncMock(return_value=ParentResolution((f"review:{PREV_DATE}",), "ok"))
    run_t1 = AsyncMock(return_value=_t1_result())

    with (
        patch.object(morning, "resolve_persisted_parents", resolve),
        patch.object(
            morning.node_api,
            "list_predictions",
            new=AsyncMock(
                return_value=[
                    {
                        "prediction": {
                            "lineage": {"judgment_id": f"prediction:{PREV_DATE}:market"}
                        }
                    }
                ]
            ),
        ),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")),
        patch.object(morning, "write_run_archive", MagicMock(return_value=Path("a.json"))),
    ):
        await morning._maybe_archive_morning_t1_shadow(_normal_report(), REPORT_DATE, [], [])

    kwargs = run_t1.await_args.kwargs
    assert kwargs["parent_judgment_ids"] == [
        f"review:{PREV_DATE}",
        f"prediction:{PREV_DATE}:market",
    ]
    assert kwargs["parent_status"] == "ok"
    assert kwargs["relation"] == "carry_forward"
