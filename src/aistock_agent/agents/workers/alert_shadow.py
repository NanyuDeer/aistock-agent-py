"""T14 shadow-only candidate and archive for the existing alert entry points."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import date
from uuid import uuid4

import structlog
from langchain_core.messages import AIMessage, ToolMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.alert_deadline import AlertCandidateDeadline
from aistock_agent.agents.workers.alert_input import AlertInput, AlertReplayCase
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.domain.stock.stock_trace_client import StockTraceNodeClient
from aistock_agent.research.contracts import AlertCard, ShadowComparisonEnvelope, ShadowSide
from aistock_agent.schemas.stock_trace import AlertEventBinding, StockTraceSnapshot
from aistock_agent.utils.date import shanghai_now

logger = structlog.get_logger()

_ARCHIVES: set[asyncio.Task[None]] = set()

AlertJudge = Callable[[str, list[dict[str, str]]], Awaitable[dict[str, object]]]


def start_alert_shadow(state: Mapping[str, object]) -> "AlertShadow | None":
    if not state.get("symbol"):
        return None
    try:
        manifest = load_manifest("alert")
        if resolve_capability(settings, "alert", "attribution", manifest) == "shadow":
            return AlertShadow(state)
    except Exception:  # noqa: BLE001 — shadow setup must not affect the legacy entry point
        logger.warning("alert_shadow_setup_failed", exc_info=True)
    return None


class AlertShadow:
    def __init__(self, state: Mapping[str, object]) -> None:
        self.symbol = str(state["symbol"])
        self.as_of = shanghai_now()
        report_date = state.get("report_date")
        self.report_date = date.fromisoformat(str(report_date)) if report_date else self.as_of.date()
        self.run_id = f"alert:{uuid4().hex}"
        self.deadline = AlertCandidateDeadline()
        self.cycle = str(state.get("cycle") or state.get("tag_code") or "") or None
        event = state.get("alert_event")
        self.event = AlertEventBinding.model_validate(event) if event is not None else None
        self.pinned_snapshot: StockTraceSnapshot | None = None
        self.tool_calls: dict[str, list[dict[str, object]]] = {}
        self.eligible_evidence: list[dict[str, str]] = []
        self.inputs: AlertInput | None = None
        self.proposal: dict[str, object] | None = None
        self.candidate: asyncio.Task[tuple[AlertCard, str]] | None = None

    def capture(self, branch: str, messages: object) -> None:
        """Keep only actual tool inputs and outputs, without model reasoning or user messages."""
        if not isinstance(messages, list):
            return
        calls: dict[str, tuple[str, dict[str, object]]] = {}
        records: list[dict[str, object]] = []
        for message in messages:
            if isinstance(message, AIMessage):
                for call in message.tool_calls:
                    call_id = call.get("id")
                    if call_id:
                        calls[call_id] = call["name"], call["args"]
            if isinstance(message, ToolMessage) and message.tool_call_id in calls:
                name, args = calls[message.tool_call_id]
                records.append({
                    "tool_name": name,
                    "arguments": args,
                    "output": message.content,
                    "status": message.status,
                })
        self.tool_calls[branch] = records

    def start(self, judge: AlertJudge) -> None:
        if self.candidate is None:
            self.candidate = asyncio.create_task(self._evaluate(judge))

    async def _evaluate(self, judge: AlertJudge) -> tuple[AlertCard, str]:
        snapshot, reason = await self._snapshot()
        cutoff = snapshot.trigger_event.triggered_at if snapshot is not None else self.as_of
        try:
            inputs = AlertInput(
                run_id=self.run_id,
                symbol=self.symbol,
                cycle=self.cycle,
                report_date=self.report_date,
                as_of=self.as_of,
                data_cutoff=cutoff,
                event=self.event,
                snapshot=snapshot,
                tool_calls=self.tool_calls,
            )
        except ValueError:
            reason = "invalid_event_snapshot"
            inputs = AlertInput(
                run_id=self.run_id,
                symbol=self.symbol,
                cycle=self.cycle,
                report_date=self.report_date,
                as_of=self.as_of,
                data_cutoff=self.as_of,
                event=self.event,
                tool_calls=self.tool_calls,
            )
        self.inputs = inputs
        evidence = inputs.evidence()
        self.eligible_evidence = [item.for_judge() for item in evidence]
        if evidence:
            result = await self.deadline.run_stage({
                "judgment": lambda: judge(self.symbol, self.eligible_evidence),
            })
            if result.timed_out:
                reason = "timeout"
            elif result.failed:
                reason = "judgment_failed"
            else:
                self.proposal = result.completed["judgment"]
                reason = "unsupported_attribution"
        card = inputs.card(self.proposal, evidence=evidence)
        if card.primary_cause is not None:
            reason = "provisional" if card.event_id else "no_bound_event"
        return card, reason

    async def _snapshot(self) -> tuple[StockTraceSnapshot | None, str]:
        if self.pinned_snapshot is not None:
            return self.pinned_snapshot, "no_time_anchored_evidence"
        event = self.event
        if event is None:
            return None, "no_time_anchored_evidence"
        stage = await self.deadline.run_stage({
            "snapshot": lambda: StockTraceNodeClient().get_analysis_context(
                event.event_id, event.trigger_revision
            ),
        })
        if stage.timed_out:
            return None, "timeout"
        snapshot = stage.completed.get("snapshot")
        return snapshot, "no_time_anchored_evidence" if snapshot is not None else "event_snapshot_unavailable"

    def abort(self) -> None:
        if self.candidate is not None:
            if self.candidate.done() and not self.candidate.cancelled():
                self.candidate.exception()
            else:
                self.candidate.cancel()

    def finish(self, baseline: str) -> None:
        if self.candidate is None:
            return
        task = asyncio.create_task(self._archive_in_background(baseline))
        _ARCHIVES.add(task)
        task.add_done_callback(_ARCHIVES.discard)

    async def _archive_in_background(self, baseline: str) -> None:
        try:
            await self.archive(baseline)
        except Exception:  # noqa: BLE001
            logger.warning("alert_shadow_archive_failed", run_id=self.run_id, exc_info=True)

    async def archive(self, baseline: str) -> None:
        if self.candidate is None:
            raise RuntimeError("alert candidate did not start")
        card, reason = await self.candidate
        inputs = self.inputs
        if inputs is None:
            raise RuntimeError("alert candidate did not freeze its inputs")
        if self.pinned_snapshot is not None and inputs.snapshot != self.pinned_snapshot:
            raise RuntimeError("alert candidate did not retain the selected snapshot")
        replay_case = AlertReplayCase(
            inputs=inputs.model_copy(update={"tool_calls": self.tool_calls}),
            baseline=baseline,
            proposal=self.proposal,
        )
        envelope = ShadowComparisonEnvelope(
            feature_id="alert",
            report_date=self.report_date.isoformat(),
            run_id=self.run_id,
            profile="alert",
            as_of=card.as_of.isoformat(),
            baseline=ShadowSide(variant="legacy_alert", content_type="json", content=baseline),
            candidate=ShadowSide(
                variant="alert_card_v1",
                content_type="json",
                content=card.model_dump(mode="json"),
                status="insufficient" if card.status == "insufficient" else "valid",
            ),
            evidence_count=len(card.evidence_ids),
            comparison={
                "reason": reason,
                "evidence": self.eligible_evidence,
                "alert_context": replay_case.model_dump(mode="json"),
            },
        )
        await asyncio.to_thread(
            write_run_archive,
            profile="alert",
            run_id=self.run_id,
            report_date=self.report_date.isoformat(),
            payload=envelope.model_dump(mode="json"),
        )
