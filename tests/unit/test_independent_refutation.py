import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from aistock_agent.research.refutation.engine import (
    Claim,
    Evidence,
    Question,
    admit,
    review,
)

now = datetime(2026, 1, 1, tzinfo=UTC)
source = Evidence(source_id="a", content="公告", captured_at=now, occurred_at=now, eligible=True)
question = Question(
    question="可能有哪些原因？", as_of=now, data_cutoff=now, frozen_at=now, evidence=[source]
)
claims = [Claim(claim_id="1", statement="SECRET"), Claim(claim_id="2", statement="OTHER")]
answer = {"findings": [{"reason": "事实相反", "evidence_ids": ["a"]}]}
issue = dict(
    claim_id="1",
    verdict="overturned",
    reason="直接矛盾",
    evidence_ids=["a"],
    alternative="其他解释",
    invalid_if=None,
)
result = dict(
    overall_verdict="overturned",
    overall_reason="矛盾",
    evidence_ids=["a"],
    claim_refutations=[issue],
)


def test_isolation_and_contract():
    infer = AsyncMock(side_effect=[answer, result])
    r = asyncio.run(review(question, claims, "1", infer))
    isolated = str(infer.call_args_list[0].args)
    for forbidden in [
        "SECRET",
        "OTHER",
        "statement",
        "thesis",
        "confidence",
        "status",
        "counter_evidence",
    ]:
        assert forbidden not in isolated
    assert "SECRET" in infer.call_args_list[1].args[1]
    assert r.coverage.admitted == 1 and r.overall_verdict == "overturned"
    assert [x.claim_id for x in r.claim_refutations] == ["1"]


def test_comparison_sees_only_independently_cited_raw_evidence():
    import json

    other = source.model_copy(update={"source_id": "b", "content": "unused"})
    excluded = source.model_copy(update={"source_id": "c", "eligible": False})
    q = question.model_copy(update={"evidence": [source, other, excluded]})
    infer = AsyncMock(side_effect=[answer, result])
    asyncio.run(review(q, claims, "1", infer))
    comparison = json.loads(infer.call_args_list[1].args[1])
    assert comparison["sources"] == [source.model_dump(mode="json")]


def test_projection_is_non_mutating_and_idempotent():
    from pydantic import BaseModel

    from aistock_agent.research.refutation.projection import project

    class Judgment(BaseModel):
        claims: list[str]
        counter_evidence: list[str]

    class Envelope(BaseModel):
        claim_id: str
        alternative_explanations: list[str]
        invalid_if: list[dict]

    j = Judgment(claims=["1"], counter_evidence=[])
    c = Envelope(claim_id="1", alternative_explanations=[], invalid_if=[])
    condition = dict(condition="正式撤回", window="一周", verify_at=now)
    r = asyncio.run(
        review(
            question,
            claims,
            "1",
            AsyncMock(
                side_effect=[
                    answer,
                    dict(result, claim_refutations=[dict(issue, invalid_if=condition)]),
                ]
            ),
        )
    )
    derived, items = project(r, j, [c])
    assert not j.counter_evidence and not c.invalid_if
    assert derived.counter_evidence and items[0].invalid_if[0]["verify_at"] == now.date()
    assert items[0].alternative_explanations == ["其他解释"]
    assert project(r, derived, items) == (derived, items)


def test_stock_review_uses_saved_ids_and_degrades(monkeypatch):
    from aistock_agent.domain.stock.stock_trace_client import _normalize
    from aistock_agent.research.refutation import stock_trace as adapter
    from tests.unit.test_stock_trace import snapshot_payload

    snap = adapter.StockTraceSnapshot.model_validate(_normalize(snapshot_payload()))
    e = snap.source_records[0].model_copy(
        update={"source_id": "cls:1", "provider": "cls", "kind": "news"}
    )
    snap = snap.model_copy(update={"source_records": [e]})
    saved = adapter.Saved.model_validate(
        dict(
            resultId="r",
            snapshotId=snap.snapshot_id,
            eventId=snap.event_id,
            primaryChainId="chain",
            chains=[dict(chainId="chain", candidateId="persisted")],
            candidates=[dict(candidateId="persisted", verdict="原始结论")],
        )
    )
    client = AsyncMock()
    client.get_analysis_context.return_value = snap
    post = AsyncMock(return_value={"saved": True})
    monkeypatch.setattr(adapter.NodeApiClient, "post", post)
    infer = AsyncMock(
        side_effect=[
            dict(findings=[dict(reason="测试", evidence_ids=["cls:1"])]),
            dict(
                result,
                evidence_ids=["cls:1"],
                claim_refutations=[dict(issue, claim_id="persisted", evidence_ids=["cls:1"])],
            ),
        ]
    )
    monkeypatch.setattr(adapter, "infer", infer)
    asyncio.run(adapter.run(client, 1, saved, "job"))
    body = post.call_args.args[1]
    assert body["result"]["claim_refutations"][0]["claim_id"] == "persisted"
    assert "原始结论" not in infer.call_args_list[0].args[1]
    asyncio.run(adapter.run(client, 2, saved, "job"))
    assert post.call_args.args[1]["result"] is None
    assert post.call_args.args[1]["run_id"] == body["run_id"]
    assert infer.await_count == 2
    monkeypatch.setattr(adapter.settings, "stock_refutation_enabled", False)
    adapter.schedule(client, 1, {}, "disabled")
    assert not adapter.ACTIVE


@pytest.mark.parametrize(
    "bad",
    [
        [dict(findings=[dict(reason="x", evidence_ids=["fake"])])],
        [answer, dict(result, evidence_ids=["fake"])],
        [answer, dict(result, claim_refutations=[dict(issue, evidence_ids=["fake"])])],
        [answer, dict(result, claim_refutations=[dict(issue, claim_id="unknown")])],
        [answer, dict(result, claim_refutations=[dict(issue, verdict="upheld")])],
        [answer, dict(result, claim_refutations=[])],
    ],
)
def test_reject_invalid(bad):
    with pytest.raises(ValueError):
        asyncio.run(review(question, claims, "1", AsyncMock(side_effect=bad)))


def test_empty_and_late():
    late = now + timedelta(seconds=1)
    q = question.model_copy(
        update={
            "evidence": [
                source.model_copy(update={"captured_at": late}),
                source.model_copy(update={"source_id": "b", "eligible": False}),
            ]
        }
    )
    infer = AsyncMock()
    r = asyncio.run(review(q, claims, "1", infer))
    infer.assert_not_called()
    assert r.overall_verdict == "inconclusive" and r.coverage.excluded == {
        "time": 1,
        "unverified": 1,
    }
    with pytest.raises(ValueError):
        admit(question.model_copy(update={"evidence": [source, source]}))


def test_closed_bars_only():
    from aistock_agent.research.refutation.stock_trace import closed_bars

    bar = dict(t="2026-11-09 10:00", o=15.6, h=16.11, l=14.94, c=14.95, v=75235)
    cutoff = datetime(2026, 11, 9, 2, tzinfo=UTC)
    content = closed_bars(
        {"kline": [bar, dict(bar, t="2026-11-09 10:30", c=999)], "vol_ratio": 999}, cutoff
    )
    assert "15.6" in content and "10:30" not in content and "999" not in content
    assert not closed_bars({"kline": [bar]}, cutoff - timedelta(seconds=1))
    assert not closed_bars({"kline": [{}]}, cutoff)


def test_history_thresholds_and_duplicate_guard():
    from scripts.evaluate_refutation import score

    overturned = asyncio.run(review(question, claims, "1", AsyncMock(side_effect=[answer, result])))
    unknown = asyncio.run(review(question, claims, None, AsyncMock()))
    rows = [
        dict(
            result_id=str(i),
            snapshot_id=str(i),
            run_id=str(i),
            label="wrong" if i < 3 else "correct",
            reviewer="fixture",
            review_note="synthetic",
            labeled_at=now,
            created_at=now + timedelta(hours=1),
            report=overturned if i in (0, 1, 3) else unknown,
        )
        for i in range(6)
    ]
    assert score(rows)["threshold_met"] is True
    rows[4]["report"] = overturned
    assert score(rows)["threshold_met"] is False
    with pytest.raises(ValueError):
        score(rows[:5] + [rows[4]])
