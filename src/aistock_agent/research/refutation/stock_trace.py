"""Stock trace adapter. Review the saved Node IDs, never the worker's transient IDs."""

import asyncio
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field

from aistock_agent.config import settings
from aistock_agent.domain.stock.stock_trace_client import StockTraceNodeClient
from aistock_agent.model.llm import get_deep_think
from aistock_agent.schemas.stock_trace import StockTraceSnapshot
from aistock_agent.tools.data.data_client import NodeApiClient

from .engine import Claim, Contract, Evidence, Question, review

LOG = logging.getLogger(__name__)
VERSION = "stock-refutation-v1"
ACTIVE: set[asyncio.Task[None]] = set()
PATHS = {
    ("trigger_fact", "stock_trace_detector"): "trigger:",
    ("quote_fact", "tencent_quote"): "quote:",
    ("news", "cls"): "cls:",
    ("sector_fact", "ths"): "ths-board:",
    ("market_fact", "tencent_index"): "market:",
    ("capital_fact", "tushare_moneyflow"): "capital:",
    ("technical_fact", "eastmoney_kline"): "technical:",
    ("insight_article", "ths_limit_up_radar"): "ths-radar:",
}


class Candidate(BaseModel):
    candidate_id: str = Field(alias="candidateId")
    verdict: str


class Chain(BaseModel):
    candidate_id: str = Field(alias="candidateId")
    chain_id: str = Field(alias="chainId")


class Saved(BaseModel):
    model_config = ConfigDict(extra="ignore")
    result_id: str = Field(alias="resultId")
    snapshot_id: str = Field(alias="snapshotId")
    event_id: str = Field(alias="eventId")
    primary: str | None = Field(None, alias="primaryChainId")
    chains: list[Chain]
    candidates: list[Candidate]


def closed_bars(payload: dict[str, object], cutoff: datetime) -> str:
    """Never reuse aggregate indicators calculated over an unfinished candle."""
    rows = payload.get("kline")
    if not isinstance(rows, list):
        return ""
    bars = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("t"), str):
            return ""
        try:
            end = datetime.strptime(row["t"], "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone(timedelta(hours=8))
            )
        except ValueError:
            return ""
        if end.strftime("%Y-%m-%d %H:%M") != row["t"]:
            return ""
        if end > cutoff:
            continue
        values = [row.get(k) for k in "ohlcv"]
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in values
        ):
            return ""
        bars.append([row["t"], *values])
    if not bars:
        return ""
    return "30分钟K线（北京时间结束、开、高、低、收、量）" + json.dumps(
        sorted(bars)[-16:], separators=(",", ":")
    )


def to_question(snapshot: StockTraceSnapshot) -> Question:
    event = snapshot.trigger_event
    if event.event_id != snapshot.event_id or event.trigger_revision != snapshot.trigger_revision:
        raise ValueError("trigger mismatch")
    sources = []
    for e in snapshot.source_records:
        prefix = PATHS.get((e.kind, e.provider))
        content = f"{e.title} {e.content_excerpt}"[:1600]
        if e.kind == "technical_fact":
            content = closed_bars(e.payload, min(event.triggered_at, e.captured_at))
        valid = bool(
            prefix
            and e.source_id.startswith(prefix)
            and e.occurred_at
            and e.occurred_at <= event.triggered_at
            and (not e.window_end or e.window_end <= event.triggered_at)
            and (not e.window_start or e.window_start <= (e.window_end or e.occurred_at))
            and "published_at_precision_unverified" not in json.dumps(e.payload)
        )
        sources.append(
            Evidence(
                source_id=e.source_id,
                content=content,
                captured_at=e.captured_at,
                occurred_at=e.occurred_at,
                window_end=e.window_end,
                eligible=valid,
            )
        )
    return Question(
        question=f"{event.symbol} 在 {event.triggered_at.isoformat()} 的{event.direction}异动有哪些可能原因？",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        frozen_at=snapshot.captured_at,
        evidence=sources,
    )


async def infer(system: str, data: str, schema: type[Contract]) -> object:
    url = (settings.deep_think_base_url or settings.openai_base_url).lower()
    llm = get_deep_think(
        temperature=0, extra_body={"thinking": {"type": "disabled"}} if "deepseek" in url else None
    )
    if settings.stock_refutation_model:
        llm = llm.model_copy(update={"model_name": settings.stock_refutation_model})
    return await llm.with_structured_output(
        schema, method=settings.stock_trace_structured_output_method
    ).ainvoke([SystemMessage(content=system), HumanMessage(content=data)])


async def run(client: StockTraceNodeClient, revision: int, saved: Saved, run_key: str) -> None:
    body: dict[str, object] = dict(
        event_id=saved.event_id,
        snapshot_id=saved.snapshot_id,
        result_id=saved.result_id,
        run_id=str(uuid5(NAMESPACE_URL, f"{VERSION}/{saved.result_id}/{run_key}")),
        engine_version=VERSION,
        model=settings.stock_refutation_model or settings.deep_think_model,
    )
    try:
        async with asyncio.timeout(90):
            snapshot = await client.get_analysis_context(saved.event_id, revision)
            if not snapshot or (
                snapshot.snapshot_id,
                snapshot.event_id,
                snapshot.trigger_revision,
            ) != (saved.snapshot_id, saved.event_id, revision):
                raise ValueError("snapshot mismatch")
            primary = next(
                (c.candidate_id for c in saved.chains if c.chain_id == saved.primary), None
            )
            result = await review(
                to_question(snapshot),
                [Claim(claim_id=c.candidate_id, statement=c.verdict) for c in saved.candidates],
                primary,
                infer,
            )
            body["result"] = result.model_dump(mode="json")
    except Exception as exc:
        LOG.warning("refutation_failed %s %s", saved.result_id, type(exc).__name__)
        body["result"] = None
    try:
        async with asyncio.timeout(15):
            for _ in range(2):
                if await NodeApiClient().post("/internal/stock-trace/refutations", body):
                    return
    except Exception:
        LOG.exception("refutation write failed")
    LOG.warning("refutation_unsaved %s", saved.result_id)


def schedule(
    client: StockTraceNodeClient, revision: int, writeback: dict[str, object], job_id: str
) -> None:
    if not settings.stock_refutation_enabled:
        return
    try:
        saved = Saved.model_validate(writeback["result"])
        if len(ACTIVE) >= 4:
            LOG.warning("refutation_capacity_skipped %s", saved.result_id)
            return
        task = asyncio.create_task(run(client, revision, saved, job_id))
        ACTIVE.add(task)
        task.add_done_callback(ACTIVE.discard)
    except Exception:
        LOG.exception("refutation scheduling failed")
