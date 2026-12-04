"""Frozen evidence and the deterministic part of alert candidate generation."""

import re
from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from aistock_agent.research.contracts import AlertCard, V4Contract
from aistock_agent.schemas.stock_trace import AlertEventBinding, StockTraceSnapshot
from aistock_agent.tools.news_tools import normalize_news_time

_TAVILY_ITEM = re.compile(
    r"^- \[([^\]\n]+)\] [^\n]+\n  ([^\n]+)\n  来源: (https?://\S+)$", re.MULTILINE
)


class AlertEvidence(V4Contract):
    id: str
    available_at: AwareDatetime
    source: str
    text: str

    def for_judge(self) -> dict[str, str]:
        return {
            "id": self.id,
            "published_at": self.available_at.isoformat(),
            "source": self.source,
            "text": self.text,
        }


class AlertInput(V4Contract):
    run_id: str
    symbol: str = Field(min_length=1)
    cycle: str | None = None
    report_date: date
    as_of: AwareDatetime
    data_cutoff: AwareDatetime
    event: AlertEventBinding | None = None
    snapshot: StockTraceSnapshot | None = None
    tool_calls: dict[str, list[dict[str, object]]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_time_and_identity(self) -> "AlertInput":
        if self.data_cutoff > self.as_of:
            raise ValueError("data_cutoff cannot be after as_of")
        if self.event is None:
            if self.snapshot is not None or self.data_cutoff != self.as_of:
                raise ValueError("unbound alert requires the analysis start as its cutoff")
        elif self.snapshot is not None:
            trigger = self.snapshot.trigger_event
            if (
                not self.snapshot.snapshot_id
                or self.event.event_id != self.snapshot.event_id
                or self.event.event_id != trigger.event_id
                or self.event.trigger_revision != self.snapshot.trigger_revision
                or self.event.trigger_revision != trigger.trigger_revision
                or self.symbol != trigger.symbol
                or trigger.triggered_at != self.data_cutoff
            ):
                raise ValueError("alert snapshot does not match the event, revision, symbol and cutoff")
        return self

    def evidence(self) -> list[AlertEvidence]:
        if self.event is not None and self.snapshot is None:
            return []
        items: dict[str, AlertEvidence] = {}
        if self.snapshot is not None:
            for source in self.snapshot.source_records:
                if source.kind not in {"announcement", "news", "sector_news"}:
                    continue
                # Only claim publication/visibility when both timestamps are evidenced.
                occurred = source.occurred_at
                if occurred is None or occurred.utcoffset() is None:
                    continue
                observed = source.payload.get("first_observed_at", source.captured_at)
                if isinstance(observed, str):
                    try:
                        observed = datetime.fromisoformat(observed)
                    except ValueError:
                        continue
                if not isinstance(observed, datetime) or observed.utcoffset() is None:
                    continue
                available = max(occurred, observed)
                source_window_end = source.window_end
                if source_window_end is not None and (
                    source_window_end.utcoffset() is None or source_window_end > self.data_cutoff
                ):
                    continue
                if available > self.data_cutoff or not source.content_excerpt.strip():
                    continue
                items[source.source_id] = AlertEvidence(
                    id=source.source_id,
                    available_at=available,
                    source=source.canonical_url or source.source_ref or source.provider,
                    text=source.content_excerpt,
                )
        seen: set[tuple[str, str]] = {(item.source, item.text) for item in items.values()}
        sequence = 0
        for record in self.tool_calls.get("资讯情报", []):
            output = record.get("output")
            if (
                record.get("tool_name") != "tavily_finance_search"
                or record.get("status") != "success"
                or not isinstance(output, str)
            ):
                continue
            for stamp, text, url in _TAVILY_ITEM.findall(output):
                published = normalize_news_time(stamp)
                if published is None or published > self.data_cutoff or (url, text) in seen:
                    continue
                seen.add((url, text))
                sequence += 1
                evidence_id = f"alert-news-{sequence}"
                while evidence_id in items:
                    sequence += 1
                    evidence_id = f"alert-news-{sequence}"
                items[evidence_id] = AlertEvidence(
                    id=evidence_id, available_at=published, source=url, text=text
                )
        return list(items.values())

    def card(
        self, proposal: dict[str, object] | None, *, evidence: list[AlertEvidence]
    ) -> AlertCard:
        cause = None
        evidence_ids: list[str] = []
        evidence_quotes: list[str] = []
        if proposal is not None:
            text = proposal.get("primary_cause")
            evidence_id = proposal.get("evidence_id")
            quote = proposal.get("evidence_quote")
            retained = next((item for item in evidence if item.id == evidence_id), None)
            if (
                retained and isinstance(text, str) and text.strip()
                and isinstance(quote, str) and quote.strip()
                and quote.strip() in retained.text
            ):
                cause = text.strip()
                evidence_ids = [retained.id]
                evidence_quotes = [quote.strip()]
        binding = self.event if self.snapshot is not None else None
        status: Literal["partial", "insufficient"] = "partial" if cause else "insufficient"
        return AlertCard(
            artifact_id=self.run_id,
            profile="alert",
            report_date=self.report_date,
            as_of=self.as_of,
            data_cutoff=self.data_cutoff,
            run_id=self.run_id,
            status=status,
            confidence="low",
            judgment_status="provisional",
            event_id=binding.event_id if binding else None,
            judgment_id=f"alert:{binding.event_id}:{binding.analysis_version}" if binding else None,
            primary_cause=cause,
            evidence_ids=evidence_ids,
            evidence_quotes=evidence_quotes,
            render_targets=["card", "notification"],
        )


class AlertReplayCase(V4Contract):
    inputs: AlertInput
    baseline: str = Field(min_length=1)
    proposal: dict[str, object] | None = None
