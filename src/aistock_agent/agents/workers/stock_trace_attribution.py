"""Frozen, point-in-time inputs shared by Stock Trace shadow and replay."""

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aistock_agent.domain.stock.stock_trace_validator import (
    StockTraceValidationError,
    validate_stock_trace_result,
)
from aistock_agent.research.contracts import AttributionArtifact
from aistock_agent.schemas.stock_trace import (
    StockSourceRecord,
    StockTraceResult,
    StockTraceSnapshot,
)

_CHINA_TIME = timezone(timedelta(hours=8))
_PRICE_FACTS = {"trigger_fact", "quote_fact"}


def _visible_at(
    source: StockSourceRecord, cutoff: datetime, *, use_quote_time: bool = True,
) -> bool:
    observed = source.payload.get("first_observed_at")
    if (
        use_quote_time
        and source.kind == "market_fact" and source.provider == "tencent_index"
    ):
        # 腾讯指数的 observed_at 是行情报文时间，captured_at 是快照采集时间。
        # 报文必须新鲜，显式首次可见时间还须独立满足截止要求。
        quote_time = source.payload.get("observed_at")
        if not isinstance(quote_time, str):
            return False
        try:
            visible_at = datetime.fromisoformat(quote_time)
        except ValueError:
            return False
        if (
            visible_at.utcoffset() is None
            or visible_at != source.occurred_at
            or source.captured_at.utcoffset() is None
            or visible_at > source.captured_at
            or cutoff - visible_at > timedelta(minutes=5)
        ):
            return False
        if observed is not None:
            if not isinstance(observed, str):
                return False
            try:
                first = datetime.fromisoformat(observed)
            except ValueError:
                return False
            if first.utcoffset() is None or not visible_at <= first <= source.captured_at:
                return False
            visible_at = first
    elif observed is None:
        visible_at = source.captured_at
    elif isinstance(observed, str):
        try:
            visible_at = datetime.fromisoformat(observed)
        except ValueError:
            return False
    else:
        return False

    timestamps = [visible_at, source.occurred_at, source.window_start, source.window_end]
    return all(
        value.utcoffset() is not None and value <= cutoff
        for value in timestamps
        if value is not None
    )


class StockTraceReplayCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    trigger_revision: int = Field(ge=1)
    analysis_version: str = Field(min_length=1)
    data_cutoff: datetime
    snapshot: StockTraceSnapshot
    result: StockTraceResult
    baseline: dict[str, object]

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        snapshot = self.snapshot
        event = snapshot.trigger_event
        if (
            not snapshot.snapshot_id
            or self.event_id != snapshot.event_id
            or self.event_id != event.event_id
            or self.trigger_revision != snapshot.trigger_revision
            or self.trigger_revision != event.trigger_revision
            or self.result.event_id != self.event_id
            or self.result.snapshot_id != snapshot.snapshot_id
            or self.result.analysis_version != self.analysis_version
        ):
            raise ValueError("stock trace replay identity mismatch")
        if (
            self.data_cutoff.utcoffset() is None
            or self.data_cutoff != event.triggered_at
            or event.trading_date != self.data_cutoff.astimezone(_CHINA_TIME).date().isoformat()
        ):
            raise ValueError("stock trace replay cutoff mismatch")
        if self.baseline != self.result.model_dump(mode="json"):
            raise ValueError("stock trace replay baseline mismatch")
        source_ids = [source.source_id for source in snapshot.source_records]
        if len(source_ids) != len(set(source_ids)):
            raise ValueError("stock trace replay has duplicate evidence IDs")
        validate_stock_trace_result(self.result, snapshot)
        return self

    @property
    def report_date(self) -> date:
        return date.fromisoformat(self.snapshot.trigger_event.trading_date)

    @property
    def run_id(self) -> str:
        identity = json.dumps(
            [self.event_id, self.trigger_revision, self.analysis_version], ensure_ascii=False,
        )
        return f"stock_trace-{hashlib.sha256(identity.encode()).hexdigest()}"

    def build_artifact(self, *, use_quote_time: bool = True) -> AttributionArtifact:
        artifact = AttributionArtifact(
            artifact_id=self.run_id,
            run_id=self.run_id,
            profile="stock_trace",
            report_date=self.report_date,
            as_of=self.data_cutoff,
            data_cutoff=self.data_cutoff,
            target=self.snapshot.trigger_event.symbol,
            status="insufficient",
            confidence="low",
            primary_cause="证据不足：缺少异动触发时已可核验的主因证据",
            render_targets=["shadow_console"],
        )
        result = self.result
        if result.attribution_status not in {"confirmed", "hypothesis"}:
            return artifact
        primary = next(
            (chain for chain in result.chains if chain.chain_id == result.primary_chain_id), None,
        )
        if primary is None:
            return artifact
        candidate = next(item for item in result.candidates if item.candidate_id == primary.candidate_id)
        source_by_id = {source.source_id: source for source in self.snapshot.source_records}
        eligible = {
            source_id: source
            for source_id, source in source_by_id.items()
            if _visible_at(source, self.data_cutoff, use_quote_time=use_quote_time)
        }
        primary_ids = {
            source_id
            for node in primary.nodes
            for source_id in node.evidence_ids
            if source_by_id[source_id].kind not in _PRICE_FACTS
        }
        causal_ids = [
            source_id for source_id in dict.fromkeys(candidate.supporting_evidence_ids)
            if source_by_id[source_id].kind not in _PRICE_FACTS
        ]
        if not causal_ids:
            artifact.primary_cause = "证据不足：只有行情触发或价格事实，缺少独立的归因证据"
            return artifact
        if not (primary_ids | set(causal_ids)).issubset(eligible):
            artifact.primary_cause = "证据不足：主因依赖的材料缺少触发前可见的时间依据"
            return artifact

        cited = [eligible[source_id] for source_id in causal_ids]
        if any(source.source_level == "D" or not source.content_excerpt.strip() for source in cited):
            artifact.primary_cause = "证据不足：主因材料缺少可核验的来源或原文摘录"
            return artifact
        if any(
            source.kind in {"capital_fact", "sector_fact"}
            and (source.occurred_at or source.captured_at).astimezone(_CHINA_TIME).date()
            < self.report_date
            for source in cited
        ):
            artifact.primary_cause = "证据不足：缺少与本次异动同一交易日的资金或板块事实"
            return artifact

        # Keep the primary hypothesis conditional if confirmed status depended on other
        # sources that were not yet available (e.g. independent market corroboration).
        status = "partial"
        if result.attribution_status == "confirmed":
            filtered = self.snapshot.model_copy(update={"source_records": list(eligible.values())})
            try:
                validate_stock_trace_result(result, filtered)
            except StockTraceValidationError:
                pass
            else:
                status = "ok"
        return artifact.model_copy(update={
            "status": status,
            "confidence": result.confidence_level if status == "ok" else "low",
            "primary_cause": result.primary_phrase,
            "evidence_ids": causal_ids,
            "evidence_quotes": [source.content_excerpt for source in cited],
            "source_level": max(source.source_level for source in cited),
        })
