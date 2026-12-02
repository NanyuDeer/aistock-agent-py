"""The hot-burst replay only sees the archived case, even with shadow enabled."""

from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.agents.workers import hot_burst
from aistock_agent.iterate import replay_runner

_CASE = {
    "event_time": "2026-12-02T09:00:00+08:00",
    "window_before": {
        "hot_burst_ranking": {
            "as_of": "2026-12-02T08:59:00+08:00",
            "total": 1,
            "complete": True,
            "legacy_items": ["000001"],
            "items": [{
                "id": 4,
                "symbol": "000001",
                "stock_name": "平安银行",
                "resonance_score": "8.5",
                "resonance_count": 2,
                "detected_at": "2026-12-02T08:00:00+08:00",
            }],
        }
    },
}


@pytest.mark.asyncio
async def test_replay_reads_frozen_ranking_without_node_api(monkeypatch):
    monkeypatch.delenv("REPLAY_CASE_ID", raising=False)
    monkeypatch.setattr(replay_runner, "_load_case", lambda _: _CASE)
    monkeypatch.setattr(hot_burst.settings, "interactive_analysis_mode", "shadow")
    with (
        patch.object(
            replay_runner,
            "apply_replay_patches",
            side_effect=AttributeError("aistock_agent.agents.workers has no attribute 'review'"),
        ) as global_patches,
        patch.object(hot_burst.node_api, "_request", new_callable=AsyncMock) as request,
        patch.object(hot_burst.node_api, "get_hot_burst_data", new_callable=AsyncMock) as source,
        patch.object(hot_burst.node_api, "save_analysis_report", new_callable=AsyncMock) as save,
        patch.object(hot_burst, "write_run_archive") as archive,
        patch.object(hot_burst, "get_deep_think") as model,
    ):
        result = await replay_runner.run_once("hot_burst", "case_hot_burst_test", "shadow")
        global_patches.assert_not_called()
        request.assert_not_called()
        source.assert_not_called()
        save.assert_not_called()
        archive.assert_not_called()
        model.assert_not_called()
    ranking = result["structured"]
    assert ranking["as_of"] == "2026-12-02T08:59:00+08:00"
    assert ranking["data_cutoff"] == "2026-12-02T08:00:00+08:00"
    assert ranking["items"][0]["symbol"] == "000001"


def test_replay_rejects_snapshot_newer_than_case_and_incomplete_page():
    from copy import deepcopy

    case = deepcopy(_CASE)
    case["event_time"] = "2026-12-02T00:58:59Z"
    assert replay_runner._build_state("hot_burst", case) == {}

    case["event_time"] = _CASE["event_time"]
    snapshot = case["window_before"]["hot_burst_ranking"]
    snapshot.update(total=2, complete=False)
    assert replay_runner._build_state("hot_burst", case) == {}


@pytest.mark.asyncio
async def test_replay_uses_archived_baseline_only_when_available_at_case_time(monkeypatch):
    from copy import deepcopy

    monkeypatch.setenv("REPLAY_CASE_ID", "case_hot_burst_test")
    monkeypatch.setattr(hot_burst.settings, "interactive_analysis_mode", "off")

    case = deepcopy(_CASE)
    snapshot = case["window_before"]["hot_burst_ranking"]
    snapshot["legacy_as_of"] = "2026-12-02T09:00:01+08:00"
    state = replay_runner._build_state("hot_burst", case)
    assert (await hot_burst.run(state))["structured"] == {"status": "insufficient"}

    snapshot["legacy_as_of"] = case["event_time"]
    state = replay_runner._build_state("hot_burst", case)
    assert (await hot_burst.run(state))["structured"] == {"status": "ok", "items": ["000001"]}
