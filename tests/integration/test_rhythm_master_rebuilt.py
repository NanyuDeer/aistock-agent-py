# tests/integration/test_rhythm_master_rebuilt.py
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.agents.workers.rhythm_master import run
from aistock_agent.utils.date import shanghai_today


async def _window_cls():
    return type(
        "W",
        (),
        {"events": [], "high_events": [], "source_missing": False, "calendar_uncovered": False},
    )()


@pytest.mark.asyncio
async def test_after_close_produces_master_card():
    with patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_index_kline",
        AsyncMock(
            return_value=[
                {
                    "close": 120,
                    "high": 121,
                    "low": 119,
                    "amount": 5000,
                    "trade_date": "20260903",
                }
                for _ in range(65)
            ]
        ),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_fear_greed",
        AsyncMock(return_value={"index": 65}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.load_event_timeline",
        AsyncMock(return_value=await _window_cls()),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.run_synthesis",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master._load_sentiment_series",
        return_value=([], [35, 40, 45, 50, 55], 0, None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_close_snapshot",
        AsyncMock(
            return_value={
                "breadth": {"advance_count": 3800, "decline_count": 900, "total_count": 5000}
            }
        ),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.save_analysis_report",
        AsyncMock(return_value={"id": 1}),
    ):
        result = await run({"refresh_slot": "after_close", "report_date": "2026-09-03"})
        content = result["analysis_reports"]["rhythm_master"]
        assert content["schema_version"] == "1.0"
        assert "evidence" in content
        assert "synthesis_available" in content


@pytest.mark.asyncio
async def test_run_output_contains_rhythm_card_contract():
    basis = shanghai_today().isoformat()
    state = {"refresh_slot": "after_close", "report_date": basis}
    with patch("aistock_agent.agents.workers.rhythm_master._compose_card") as cc, \
         patch("aistock_agent.agents.workers.rhythm_master.node_api") as api:
        from aistock_agent.schemas.rhythm_master import MasterRhythmCard, RhythmEvidence
        # _compose_card 现返回六元组
        # (MasterRhythmCard, rows, win, position_source, intraday_factors, extra)
        win = type(
            "W",
            (),
            {"events": [], "high_events": [], "source_missing": False, "calendar_uncovered": False},
        )()
        cc.return_value = (
            MasterRhythmCard(
                basis_date=basis,
                target_date=basis,
                refresh_slot="after_close",
                evidence=RhythmEvidence(stage="rally", certainty="high"),
                synthesis_available=False,
            ),
            [],
            win,
            None,
            None,
            {},  # extra: reversal / policy_catalyst / intraday_signal / position_kind
        )
        api.save_analysis_report = AsyncMock(return_value={"id": 1})
        res = await run(state)
    content = res["analysis_reports"]["rhythm_master"]
    assert "rhythm_card" in content
    card = content["rhythm_card"]
    for key in ("level", "score", "position_band", "branches", "data_missing"):
        assert key in card


@pytest.mark.asyncio
async def test_run_persisted_content_has_rhythm_card_branches():
    from unittest.mock import patch

    from aistock_agent.agents.workers.rhythm_master import run
    from aistock_agent.utils.date import shanghai_today

    basis = shanghai_today().isoformat()
    state = {"refresh_slot": "after_close", "report_date": basis}
    with patch("aistock_agent.agents.workers.rhythm_master._compose_card") as cc, \
         patch("aistock_agent.agents.workers.rhythm_master.node_api") as api:
        from aistock_agent.schemas.rhythm_master import MasterRhythmCard, RhythmEvidence
        cc.return_value = (
            MasterRhythmCard(
                basis_date=basis, target_date=basis, refresh_slot="after_close",
                evidence=RhythmEvidence(stage="rally", certainty="high"),
                synthesis_available=True,
            ),
            [{"close": 3000.0, "amount": 100.0, "high": 3010.0, "low": 2990.0}] * 60,
            type("W", (), {"events": [], "high_events": [], "source_missing": False})(),
            None,
            None,
            {},  # extra
        )
        api.save_analysis_report.return_value = {"id": 2}
        await run(state)
    _, kwargs = api.save_analysis_report.call_args
    content = kwargs["content"]
    assert content["rhythm_card"]["level"] == "active"
    assert content["rhythm_card"]["score"] == 60
    assert isinstance(content["rhythm_card"]["branches"], list)
    # 2026-12-01 决策 B：无 high 事件时不产分支（不再用技术点位兜底）
    assert content["rhythm_card"]["branches"] == []
