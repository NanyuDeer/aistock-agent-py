import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from aistock_agent.agents.workers import alert, alert_selection, alert_shadow
from aistock_agent.agents.workers.alert_selection import capture_selection
from aistock_agent.domain.stock.stock_trace_client import StockTraceNodeClient
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.schemas.stock_trace import AlertShadowSelection, StockTraceSnapshot

AS_OF = datetime(2026, 12, 4, 3, tzinfo=UTC)
QUOTE = "某公司披露主要客户新增订单"


def _authority_snapshot(*, revision: int = 2) -> StockTraceSnapshot:
    trigger = datetime(2026, 12, 4, 2, 30, tzinfo=UTC)
    return StockTraceSnapshot.model_validate({
        "snapshot_id": "snapshot-1",
        "event_id": "mv:600519:evt-1",
        "trigger_revision": revision,
        "snapshot_stage": "enriched",
        "source_revision_hash": "snapshot-hash",
        "captured_at": AS_OF,
        "missing_fields": [],
        "data_readiness": {},
        "collector_versions": {},
        "trigger_event": {
            "event_id": "mv:600519:evt-1",
            "trigger_revision": revision,
            "symbol": "600519",
            "stock_name": "示例公司",
            "trading_date": "2026-12-04",
            "direction": "up",
            "triggered_at": trigger,
            "window_start_at": trigger,
            "window_end_at": trigger,
            "latest_price": 12.0,
            "previous_close": 10.0,
            "actual_value": 20.0,
            "threshold_value": 10.0,
            "severity": "high",
            "rule_version": "fixture",
        },
        "source_records": [
            {
                "source_id": "announcement-1",
                "kind": "announcement",
                "provider": "disclosure",
                "source_level": "A",
                "title": "订单公告",
                "content_excerpt": QUOTE,
                "occurred_at": "2026-12-04T02:00:00+00:00",
                "captured_at": AS_OF,
                "payload": {"first_observed_at": "2026-12-04T02:05:00+00:00"},
                "content_hash": "ann-1",
            },
            {
                "source_id": "later-observed",
                "kind": "news",
                "provider": "provider",
                "source_level": "B",
                "title": "事后补采",
                "content_excerpt": "不得用于归因",
                "occurred_at": "2026-12-04T02:12:00+00:00",
                "captured_at": AS_OF,
                "content_hash": "news-2",
            },
        ],
    })


def _bound_state() -> dict[str, object]:
    return {
        "symbol": "600519",
        "alert_event": {
            "event_id": "mv:600519:evt-1", "trigger_revision": 2, "analysis_version": "v1",
        },
    }


@pytest.mark.asyncio
async def test_exact_snapshot_reader_accepts_raw_snapshot_contract() -> None:
    snapshot = _authority_snapshot()
    record = snapshot.model_dump(mode="json")
    record["trigger_event_json"] = record.pop("trigger_event")
    node = Mock(get=AsyncMock(return_value=record))
    assert await StockTraceNodeClient(node).get_frozen_snapshot(snapshot.snapshot_id) == snapshot
    node.get.assert_awaited_once_with(f"/internal/stock-trace/snapshots/{snapshot.snapshot_id}")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "wrong_revision", "shadow"])
async def test_point_selected_alert_has_no_legacy_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str,
) -> None:
    snapshot_id = "781a97e0-f4fa-481a-a56c-2dc6c467b535"
    request = AlertShadowSelection.model_validate({
        **_bound_state(), "snapshot_id": snapshot_id,
    })
    snapshot = _authority_snapshot(revision=3 if mode == "wrong_revision" else 2)
    snapshot = snapshot.model_copy(update={
        "snapshot_id": snapshot_id,
        "captured_at": snapshot.trigger_event.triggered_at + timedelta(minutes=1),
    })
    monkeypatch.setattr(alert_shadow.settings, "all_agent_rollout", True)
    monkeypatch.setattr(alert_shadow.settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(alert_shadow.settings, "attribution_mode", "off" if mode == "off" else "shadow")
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: snapshot.captured_at)
    read_snapshot = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(alert_selection.StockTraceNodeClient, "get_frozen_snapshot", read_snapshot)
    lock = Mock(acquire=AsyncMock(return_value=True), release=AsyncMock())
    redis = Mock(lock=Mock(return_value=lock), get=AsyncMock(return_value=None))

    async def pin(_: str, value: str, *, nx: bool) -> bool:
        assert nx
        redis.get.return_value = value
        return True

    redis.set = AsyncMock(side_effect=pin)
    monkeypatch.setattr(alert_selection.RedisPool, "get_client", AsyncMock(return_value=redis))
    path = tmp_path / "alert.json"
    monkeypatch.setattr(alert_selection, "run_archive_path", lambda **_: path)

    def write_archive(*, payload: dict[str, object], **_: object) -> Path:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    monkeypatch.setattr(alert_shadow, "write_run_archive", write_archive)
    subagent = AsyncMock(return_value="旧版分析")
    monkeypatch.setattr(alert, "_run_sub_agent", subagent)
    monkeypatch.setattr(alert, "_run_master_preview", AsyncMock(return_value={"summary": QUOTE}))
    monkeypatch.setattr(alert, "_run_master_detail", AsyncMock(return_value=({}, "")))
    monkeypatch.setattr(alert, "_judge_alert_evidence", AsyncMock(return_value={
        "primary_cause": QUOTE, "evidence_id": "announcement-1", "evidence_quote": QUOTE,
    }))
    cache, report = Mock(), AsyncMock()
    monkeypatch.setattr(alert, "_cache_alert_result", cache)
    monkeypatch.setattr(alert.node_api, "save_analysis_report", report)

    result = await capture_selection(request)
    cache.assert_not_called()
    report.assert_not_called()
    if mode == "off":
        assert result["reason"] == "shadow_disabled"
        read_snapshot.assert_not_called()
    elif mode == "wrong_revision":
        assert result["reason"] == "snapshot_identity_mismatch"
    else:
        assert result["status"] == "archived"
        assert (await capture_selection(request))["reason"] == "already_archived"
        assert subagent.await_count == 3
        envelope = ShadowComparisonEnvelope.model_validate_json(path.read_bytes())
        assert envelope.candidate.status == "valid"
        return
    subagent.assert_not_called()
    assert not path.exists()
