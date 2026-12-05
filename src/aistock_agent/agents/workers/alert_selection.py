"""Controlled production collection for one authoritative Stock Trace revision."""

import asyncio
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from typing import Literal

import structlog

from aistock_agent.agents.workers import alert
from aistock_agent.agents.workers.alert_deadline import ALERT_CANDIDATE_DEADLINE_SECONDS
from aistock_agent.agents.workers.alert_input import AlertReplayCase
from aistock_agent.agents.workers.alert_shadow import start_alert_shadow
from aistock_agent.common.run_archive import run_archive_path
from aistock_agent.domain.stock.stock_trace_client import StockTraceNodeClient
from aistock_agent.memory.cache.redis_pool import RedisPool
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.schemas.stock_trace import AlertShadowSelection

logger = structlog.get_logger()
_MAX_EVENT_AGE = timedelta(minutes=15)


def _response(
    status: Literal["archived", "skipped", "busy", "failed"], reason: str, run_id: str = "",
) -> dict[str, str]:
    return {"status": status, "reason": reason, "run_id": run_id}


def _archived(path: Path, run_id: str, snapshot_id: str) -> bool:
    try:
        envelope = ShadowComparisonEnvelope.model_validate_json(path.read_bytes())
        frozen = AlertReplayCase.model_validate((envelope.comparison or {}).get("alert_context"))
    except (OSError, ValueError):
        return False
    snapshot = frozen.inputs.snapshot
    return envelope.run_id == run_id and snapshot is not None and snapshot.snapshot_id == snapshot_id


async def capture_selection(request: AlertShadowSelection) -> dict[str, str]:
    binding = request.alert_event.model_dump(mode="json")
    shadow = start_alert_shadow({"symbol": request.symbol, "alert_event": binding})
    if shadow is None:
        return _response("skipped", "shadow_disabled")

    digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    shadow.run_id = f"alert-pilot-{digest}"
    snapshot_id = str(request.snapshot_id)
    try:
        async with asyncio.timeout(ALERT_CANDIDATE_DEADLINE_SECONDS):
            redis = await RedisPool.get_client()
            lock = redis.lock(f"alert:pilot:{digest}:lock", timeout=180)
            if not await lock.acquire(blocking=False):
                return _response("busy", "in_progress", shadow.run_id)
            try:
                pin_key = f"alert:pilot:{digest}:snapshot"
                pinned = await redis.get(pin_key)
                if pinned is not None and pinned not in (snapshot_id, snapshot_id.encode()):
                    return _response("skipped", "different_pinned_snapshot", shadow.run_id)
                snapshot = await StockTraceNodeClient().get_frozen_snapshot(snapshot_id)
                if snapshot is None:
                    return _response("skipped", "snapshot_unavailable", shadow.run_id)
                event = snapshot.trigger_event
                if (
                    snapshot.snapshot_id != snapshot_id
                    or snapshot.snapshot_stage != "enriched"
                    or snapshot.event_id != request.alert_event.event_id
                    or event.event_id != snapshot.event_id
                    or snapshot.trigger_revision != request.alert_event.trigger_revision
                    or event.trigger_revision != snapshot.trigger_revision
                    or event.symbol != request.symbol
                    or event.triggered_at.utcoffset() is None
                    or snapshot.captured_at.utcoffset() is None
                    or not event.triggered_at <= snapshot.captured_at <= shadow.as_of
                ):
                    return _response("skipped", "snapshot_identity_mismatch", shadow.run_id)
                report_date = event.triggered_at.astimezone(shadow.as_of.tzinfo).date()
                if event.trading_date != report_date.isoformat():
                    return _response("skipped", "snapshot_trading_date_mismatch", shadow.run_id)
                path = run_archive_path(
                    profile="alert", run_id=shadow.run_id, report_date=report_date.isoformat(),
                )
                if pinned is not None and _archived(path, shadow.run_id, snapshot_id):
                    return _response("archived", "already_archived", shadow.run_id)
                if not timedelta(0) <= shadow.as_of - event.triggered_at <= _MAX_EVENT_AGE:
                    return _response("skipped", "outside_live_capture_window", shadow.run_id)
                if pinned is None and not await redis.set(pin_key, snapshot_id, nx=True):
                    return _response("busy", "pin_changed", shadow.run_id)
                shadow.pinned_snapshot = snapshot
                shadow.report_date = report_date
                state: AgentState = {
                    "messages": [],
                    "session_id": shadow.run_id,
                    "user_id": None,
                    "favorites": [],
                    "intent": "alert",
                    "tag_code": None,
                    "analysis_reports": {},
                    "final_response": None,
                    "symbol": request.symbol,
                    "alert_event": binding,
                    "report_date": shadow.report_date.isoformat(),
                }
                result = await alert.run(state, archive_only=shadow)
                baseline = result.get("final_response")
                if not isinstance(baseline, str) or not result.get("analysis_reports"):
                    return _response("failed", "baseline_unavailable", shadow.run_id)
                if shadow.candidate is None:
                    return _response("failed", "candidate_unavailable", shadow.run_id)
                await shadow.candidate
                archive = asyncio.create_task(shadow.archive(baseline))
                try:
                    await asyncio.shield(archive)
                except asyncio.CancelledError:
                    # Keep the lock while an already-started filesystem write finishes.
                    await archive
                    raise
                return _response("archived", "completed", shadow.run_id)
            finally:
                await lock.release()
    except TimeoutError:
        return _response("failed", "timeout", shadow.run_id)
    except Exception:  # noqa: BLE001
        logger.warning("alert_selection_failed", run_id=shadow.run_id, exc_info=True)
        return _response("failed", "capture_failed", shadow.run_id)
    finally:
        shadow.abort()
