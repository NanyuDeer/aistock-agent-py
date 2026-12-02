"""EVENING-ENVELOPE-01：evening 影子归档（BRIEFING_CONTRACT_MODE=shadow）。

影子只写 RunArchive（baseline=旧链 brief.v1，candidate=BriefingEnvelope），
不改变落库 content 与旧链输出；任何异常只告警，不阻断 brief 持久化。
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.config import settings
from aistock_agent.projection.briefing import build_and_persist_brief
from aistock_agent.projection.qa_briefing import run_qa_brief_chain
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope

_REPORT_DATE = "2026-12-01"


def _review_report(*, full_trace: bool = True) -> dict[str, object]:
    trace: dict[str, object] = (
        {
            "attribution_status": "confirmed",
            "attribution_summary": "高位题材兑现叠加放量净流出，情绪退潮主导普跌。",
            "primary_chain_id": "c1",
            "unresolved_questions": ["板块轮动是否独立于风格分化仍待验证"],
            "observation_items": ["验证成长板块是否止跌"],
            "prediction_validation": {
                "status": "hit",
                "sector_hits": [],
                "event_hits": [],
                "overall_note": "方向部分兑现",
            },
        }
        if full_trace
        else {}
    )
    sectors: dict[str, object] = (
        {
            "top_gainers": [{"name": "银行", "pct_change": 1.2}],
            "top_losers": [{"name": "半导体", "pct_change": -3.1}],
        }
        if full_trace
        else {}
    )
    return {
        "id": 31,
        "report_type": "review",
        "report_date": _REPORT_DATE,
        "status": "completed",
        "data_source": "review_agent",
        "created_at": f"{_REPORT_DATE}T18:30:00+08:00",
        "content": {
            "judgment_id": f"review:{_REPORT_DATE}",
            "display_report": {"summary": "缩量调整，情绪退潮"},
            "market_trace": {
                "trace": trace,
                "snapshot": {"a_share": {"sectors": sectors}},
            },
        },
    }


class FakeApi:
    def __init__(self, review_report: dict[str, object] | None) -> None:
        self.review_report = review_report
        self.saved: dict[str, object] | None = None

    async def get_analysis_report(self, report_type: str, report_date: str):
        return self.review_report if report_type == "review" else None

    async def list_analysis_reports(self, report_type: str, report_date: str):
        return []

    async def save_analysis_report(self, **kwargs: object):
        self.saved = kwargs
        return {"id": 99}


def _fetch(review_report: dict[str, object] | None):
    async def fetch(report_type: str, report_date: str):
        return review_report if report_type == "review" else None

    return fetch


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "briefing_contract_mode", mode)


def _plain_report(report_type: str, _date: str) -> dict[str, object]:
    return {
        "id": 11,
        "report_type": report_type,
        "status": "completed",
        "data_source": "agent",
        "created_at": "2026-12-01T07:00:00+08:00",
        "content": {"display_report": {"summary": f"{report_type} 结论"}},
    }


@pytest.mark.asyncio
async def test_shadow_off_skips_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "off")
    api = FakeApi(_review_report())
    writer = MagicMock()
    with patch("aistock_agent.projection.briefing.write_run_archive", writer):
        saved = await build_and_persist_brief(
            "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(_review_report())
        )

    assert saved is True
    writer.assert_not_called()


@pytest.mark.asyncio
async def test_shadow_archives_briefing_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "shadow")
    api = FakeApi(_review_report())
    writer = MagicMock(return_value=Path("a.json"))
    with patch("aistock_agent.projection.briefing.write_run_archive", writer):
        saved = await build_and_persist_brief(
            "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(_review_report())
        )

    assert saved is True
    writer.assert_called_once()
    kwargs = writer.call_args.kwargs
    assert kwargs["profile"] == "evening"
    assert kwargs["report_date"] == _REPORT_DATE
    assert kwargs["run_id"].startswith(f"evening:{_REPORT_DATE}:")

    envelope = ShadowComparisonEnvelope.model_validate(kwargs["payload"])
    assert envelope.feature_id == "evening"
    assert envelope.slot == "post"
    assert envelope.profile == "briefing_evening"
    assert envelope.candidate.content_type == "briefing_v1"
    assert envelope.candidate.status == "valid"
    assert envelope.candidate.content["profile"] == "briefing_evening"
    assert envelope.baseline.content_type == "json"
    assert envelope.baseline.content["judgment_id"] == f"evening:{_REPORT_DATE}"

    # 落库 content 仍是旧链 brief.v1 + 血缘，不混入 envelope 字段
    assert api.saved is not None
    saved_content = api.saved["content"]
    assert isinstance(saved_content, dict)
    assert saved_content["schema_version"] == "brief.v1"
    assert "body" not in saved_content


@pytest.mark.asyncio
async def test_shadow_marks_insufficient_when_body_fields_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "shadow")
    partial = _review_report(full_trace=False)
    api = FakeApi(partial)
    writer = MagicMock(return_value=Path("a.json"))
    with patch("aistock_agent.projection.briefing.write_run_archive", writer):
        await build_and_persist_brief(
            "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(partial)
        )

    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.status == "insufficient"
    notes = envelope.comparison or {}
    assert "closing_attribution_ref" in str(notes)


@pytest.mark.asyncio
async def test_shadow_writer_exception_does_not_break_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "shadow")
    api = FakeApi(_review_report())
    with patch(
        "aistock_agent.projection.briefing.write_run_archive",
        side_effect=OSError("disk full"),
    ):
        saved = await build_and_persist_brief(
            "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(_review_report())
        )

    assert saved is True
    assert api.saved is not None


@pytest.mark.asyncio
async def test_qa_chain_reuses_same_shadow_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "shadow")
    api = FakeApi(_review_report())
    writer = MagicMock(return_value=Path("a.json"))
    broadcast_runner = AsyncMock(
        return_value={
            "final_response": "[]",
            "audio_path": f"/api/agent/audio/broadcast-evening-{_REPORT_DATE}.mp3",
        }
    )
    with patch("aistock_agent.projection.briefing.write_run_archive", writer):
        result = await run_qa_brief_chain(
            "evening",
            _REPORT_DATE,
            "run-evening-envelope",
            api=api,
            broadcast_runner=broadcast_runner,
            parent_fetch=_fetch(_review_report()),
        )

    assert result["success"] is True
    writer.assert_called_once()
    saved_content = api.saved["content"] if api.saved else None
    assert isinstance(saved_content, dict)
    assert saved_content["judgment_id"] == f"evening:{_REPORT_DATE}"


@pytest.mark.asyncio
async def test_morning_never_writes_evening_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "shadow")
    api = AsyncMock()
    api.get_analysis_report.side_effect = _plain_report
    api.list_analysis_reports.return_value = []
    api.save_analysis_report.return_value = {"id": 99}
    writer = MagicMock()
    with patch("aistock_agent.projection.briefing.write_run_archive", writer):
        await build_and_persist_brief("morning", _REPORT_DATE, api=api)

    writer.assert_not_called()
