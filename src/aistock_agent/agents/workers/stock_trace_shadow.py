"""Isolated shadow processing for validated Stock Trace results."""

import asyncio
from pathlib import Path
from tempfile import NamedTemporaryFile

import structlog

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.stock_trace_attribution import StockTraceReplayCase
from aistock_agent.common.run_archive import run_archive_path
from aistock_agent.common.shadow_console import refresh_shadow_console
from aistock_agent.config import settings
from aistock_agent.research.contracts import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.schemas.stock_trace import StockTraceResult, StockTraceSnapshot

logger = structlog.get_logger()
CANDIDATE_DEADLINE_SECONDS = 60
_tasks: set[asyncio.Task[None]] = set()


def start_shadow(
    event_id: str, revision: int, version: str, snapshot: StockTraceSnapshot, result: StockTraceResult,
) -> None:
    try:
        manifest = load_manifest("stock_trace")
        if resolve_capability(settings, "stock_trace", "attribution", manifest) != "shadow":
            return
        task = asyncio.create_task(_archive_shadow(event_id, revision, version, snapshot, result))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception:  # noqa: BLE001 - shadow setup must never affect the legacy result
        logger.warning("stock_trace_shadow_setup_failed", event_id=event_id, exc_info=True)


def _build_comparison(
    event_id: str, revision: int, version: str, snapshot: StockTraceSnapshot, result: StockTraceResult,
) -> ShadowComparisonEnvelope:
    frozen = StockTraceReplayCase(
        event_id=event_id,
        trigger_revision=revision,
        analysis_version=version,
        snapshot=snapshot,
        data_cutoff=snapshot.trigger_event.triggered_at,
        result=result,
        baseline=result.model_dump(mode="json"),
    )
    artifact = frozen.build_artifact()
    return ShadowComparisonEnvelope(
        feature_id="stock_trace",
        profile="stock_trace",
        report_date=frozen.report_date.isoformat(),
        run_id=frozen.run_id,
        as_of=frozen.data_cutoff.isoformat(),
        baseline=ShadowSide(variant="legacy_stock_trace", content_type="json", content=frozen.baseline),
        candidate=ShadowSide(
            variant="stock_trace_attribution_v1",
            content_type="json",
            content=artifact.model_dump(mode="json"),
            status="insufficient" if artifact.status == "insufficient" else "valid",
        ),
        evidence_count=len(artifact.evidence_ids),
        comparison={"stock_trace_context": frozen.model_dump(mode="json")},
    )


def _publish_once(path: Path, envelope: ShadowComparisonEnvelope) -> bool:
    """Publish only a complete archive, without overwriting a concurrent winner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(envelope.model_dump_json(indent=2).encode("utf-8"))
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        try:
            path.hardlink_to(temp)
        except FileExistsError:
            return False
        return True
    finally:
        temp.unlink(missing_ok=True)


def _archive_comparison(envelope: ShadowComparisonEnvelope, snapshot_id: str) -> None:
    path = run_archive_path(
        profile="stock_trace", run_id=envelope.run_id, report_date=envelope.report_date,
    )
    if not _publish_once(path, envelope):
        current = ShadowComparisonEnvelope.model_validate_json(path.read_bytes())
        frozen = StockTraceReplayCase.model_validate(
            (current.comparison or {}).get("stock_trace_context"),
        )
        if frozen.snapshot.snapshot_id != snapshot_id:
            logger.warning("stock_trace_shadow_snapshot_conflict", run_id=envelope.run_id)
        return
    refresh_shadow_console()


async def _archive_shadow(
    event_id: str, revision: int, version: str, snapshot: StockTraceSnapshot, result: StockTraceResult,
) -> None:
    try:
        async with asyncio.timeout(CANDIDATE_DEADLINE_SECONDS):
            envelope = await asyncio.to_thread(
                _build_comparison, event_id, revision, version, snapshot, result,
            )
    except TimeoutError:
        logger.warning("stock_trace_shadow_timeout", event_id=event_id, trigger_revision=revision)
        return
    except ValueError:
        logger.warning("stock_trace_shadow_input_rejected", event_id=event_id, exc_info=True)
        return
    except Exception:  # noqa: BLE001 - the legacy job owns error handling for its result
        logger.warning("stock_trace_shadow_candidate_failed", event_id=event_id, exc_info=True)
        return
    try:
        await asyncio.to_thread(_archive_comparison, envelope, snapshot.snapshot_id)
    except Exception:  # noqa: BLE001 - archive failures are independent of the job
        logger.warning("stock_trace_shadow_archive_failed", run_id=envelope.run_id, exc_info=True)
