import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from aistock_agent.agents.workers import alert, alert_shadow
from aistock_agent.agents.workers.alert_deadline import AlertCandidateDeadline
from aistock_agent.agents.workers.alert_input import AlertInput, AlertReplayCase
from aistock_agent.agents.workers.alert_replay import replay
from aistock_agent.iterate import replay_runner
from aistock_agent.iterate.alert_scorer import prepare_alert_evaluation
from aistock_agent.iterate.flag_gate import GateCase, run_flag_gate
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.research.contracts import AlertCard, ShadowComparisonEnvelope
from aistock_agent.schemas.stock_trace import StockTraceSnapshot
from aistock_agent.tools.data.data_client import NodeApiClient
from scripts.build_alert_replay_case import build_alert_replay_case

AS_OF = datetime(2026, 12, 4, 3, tzinfo=UTC)
QUOTE = "某公司披露主要客户新增订单"


def _news_messages() -> list[AIMessage | ToolMessage]:
    return [
        AIMessage(
            content="",
            tool_calls=[{
                "id": "search-1",
                "name": "tavily_finance_search",
                "args": {"query": "600519 订单"},
            }],
        ),
        ToolMessage(
            tool_call_id="search-1",
            content=(
                f"- [2026-12-04T02:00:00+00:00] 公告\n  {QUOTE}\n"
                "  来源: https://example.test/published\n"
                "- [2026-12-04T04:00:00+00:00] 后续新闻\n  公告发布后续进展\n"
                "  来源: https://example.test/future"
            ),
        ),
    ]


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
@pytest.mark.parametrize("entry", ["run", "stream"])
@pytest.mark.parametrize("mode", ["off", "shadow", "active"])
async def test_alert_entry_archives_shadow_without_changing_legacy(
    monkeypatch: pytest.MonkeyPatch, entry: str, mode: str,
) -> None:
    monkeypatch.setattr(alert_shadow.settings, "all_agent_rollout", True)
    monkeypatch.setattr(alert_shadow.settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(alert_shadow.settings, "attribution_mode", mode)
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: AS_OF)
    event_loop = asyncio.get_running_loop()
    archived: asyncio.Future[ShadowComparisonEnvelope] = event_loop.create_future()

    def write_archive(*, payload: dict[str, object], **_: object) -> Path:
        envelope = ShadowComparisonEnvelope.model_validate(payload)
        event_loop.call_soon_threadsafe(archived.set_result, envelope)
        return Path("alert.json")

    async def sub_agent(
        *, name: str, shadow: alert_shadow.AlertShadow | None, **_: object
    ) -> str:
        if shadow is not None and name == "资讯情报":
            shadow.capture(name, _news_messages())
            shadow.start(alert._judge_alert_evidence)
        return "旧链子报告"

    monkeypatch.setattr(alert, "_run_sub_agent", sub_agent)
    monkeypatch.setattr(alert, "_run_master_preview", AsyncMock(return_value={"summary": "旧链速览"}))
    monkeypatch.setattr(alert, "_run_master_detail", AsyncMock(return_value=({}, "旧链播报")))
    monkeypatch.setattr(alert, "_cache_alert_result", lambda *_: None)
    monkeypatch.setattr(alert.node_api, "save_analysis_report", AsyncMock())
    monkeypatch.setattr(alert, "stream_reasoning_text", AsyncMock())
    monkeypatch.setattr(alert_shadow, "write_run_archive", write_archive)
    judge = AsyncMock(return_value={
        "primary_cause": "新增订单",
        "evidence_id": "alert-news-1",
        "evidence_quote": QUOTE,
    })
    monkeypatch.setattr(alert, "_judge_alert_evidence", judge)

    if entry == "stream":
        frames = [event async for event in alert.stream({"symbol": "600519"})]
        raw = next(frame["raw"] for frame in frames if frame["type"] == "result")
    else:
        state = cast(AgentState, {"symbol": "600519"})
        raw = (await alert.run(state))["final_response"]
    assert isinstance(raw, str)
    assert "旧链速览" in raw
    assert "judgment_status" not in raw

    if mode != "shadow":
        judge.assert_not_awaited()
        assert not archived.done()
        return

    comparison = await asyncio.wait_for(archived, timeout=2)
    assert comparison.baseline.content == raw
    card = AlertCard.model_validate(comparison.candidate.content)
    assert card.status == "partial"
    assert card.judgment_status == "provisional"
    assert card.event_id is None
    assert card.evidence_quotes == [QUOTE]
    assert len(judge.await_args.args[1]) == 1


@pytest.mark.asyncio
async def test_alert_shadow_excludes_unanchored_primary_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: AS_OF)
    shadow = alert_shadow.AlertShadow({"symbol": "600519"})
    shadow.capture("资讯情报", _news_messages())
    card, reason = await shadow._evaluate(AsyncMock(return_value={
        "primary_cause": "新增订单",
        "evidence_id": "alert-news-1",
        "evidence_quote": "正文里没有的摘录",
    }))

    assert reason == "unsupported_attribution"
    assert card.status == "insufficient"
    assert card.primary_cause is None


@pytest.mark.asyncio
async def test_alert_shadow_timeout_retains_evidence_for_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: AS_OF)
    shadow = alert_shadow.AlertShadow({"symbol": "600519"})
    shadow.deadline = AlertCandidateDeadline(0.03)
    shadow.capture("资讯情报", _news_messages())
    cancelled = asyncio.Event()

    async def judge(_: str, __: list[dict[str, str]]) -> dict[str, object]:
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    card, reason = await shadow._evaluate(judge)

    assert reason == "timeout"
    assert card.status == "insufficient"
    assert card.primary_cause is None
    assert shadow.eligible_evidence[0]["text"] == QUOTE
    await asyncio.wait_for(cancelled.wait(), timeout=1)


@pytest.mark.asyncio
async def test_bound_alert_freezes_then_replays_both_arms_without_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: AS_OF)
    snapshot = _authority_snapshot()
    lookup = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(alert_shadow.StockTraceNodeClient, "get_analysis_context", lookup)
    shadow = alert_shadow.AlertShadow(_bound_state())
    shadow.capture("资讯情报", _news_messages())
    judge = AsyncMock(return_value={
        "primary_cause": "新增订单",
        "evidence_id": "announcement-1",
        "evidence_quote": QUOTE,
    })
    archive_path = tmp_path / "shadow.json"
    loop = asyncio.get_running_loop()
    written = asyncio.Event()

    def write_archive(*, payload: dict[str, object], **_: object) -> Path:
        envelope = ShadowComparisonEnvelope.model_validate(payload)
        archive_path.write_text(envelope.model_dump_json(), encoding="utf-8")
        loop.call_soon_threadsafe(written.set)
        return archive_path

    monkeypatch.setattr(alert_shadow, "write_run_archive", write_archive)
    shadow.start(judge)
    shadow.finish("冻结旧报告")
    await asyncio.wait_for(written.wait(), timeout=2)
    lookup.assert_awaited_once_with("mv:600519:evt-1", 2)
    assert [item["id"] for item in judge.await_args.args[1]] == [
        "announcement-1", "alert-news-1",
    ]
    case = await build_alert_replay_case(archive_path, tmp_path)
    case_id = str(case["case_id"])
    monkeypatch.setattr(replay_runner, "_load_case", lambda _: case)

    requests = AsyncMock(side_effect=AssertionError("network forbidden"))
    writes = AsyncMock(side_effect=AssertionError("database writes forbidden"))
    cache = Mock(side_effect=AssertionError("production cache forbidden"))
    archive = Mock(side_effect=AssertionError("archive writes forbidden"))
    live_model = Mock(side_effect=AssertionError("model transport forbidden"))
    monkeypatch.setattr(NodeApiClient, "_request", requests)
    monkeypatch.setattr(alert.node_api, "save_analysis_report", writes)
    monkeypatch.setattr(alert, "_cache_alert_result", cache)
    monkeypatch.setattr(alert_shadow, "write_run_archive", archive)
    monkeypatch.setattr(alert, "get_quick_think", live_model)
    lookup.reset_mock()
    judge.reset_mock()

    monkeypatch.setenv("ATTRIBUTION_MODE", "off")
    baseline = await replay_runner.run_once("alert", case_id, "off")
    assert baseline["final_response"] == "冻结旧报告"
    monkeypatch.setenv("ATTRIBUTION_MODE", "shadow")
    candidate = await replay_runner.run_once("alert", case_id, "shadow")
    assert candidate["final_response"] == "新增订单"
    structured = candidate["structured"]
    assert isinstance(structured, dict)
    assert structured["event_id"] == snapshot.event_id
    assert structured["judgment_id"] == f"alert:{snapshot.event_id}:v1"
    assert structured["data_cutoff"] == "2026-12-04T02:30:00Z"

    case["event_time"] = AS_OF.isoformat()
    invalid = await replay_runner.run_once("alert", case_id, "shadow")
    assert invalid["final_response"] == ""
    assert invalid["structured"] == {"status": "insufficient"}
    for spy in (requests, writes, cache, archive, live_model, lookup, judge):
        spy.assert_not_called()


@pytest.mark.asyncio
async def test_wrong_event_revision_does_not_fall_back_to_unbound_news(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(alert_shadow, "shanghai_now", lambda: AS_OF)
    monkeypatch.setattr(
        alert_shadow.StockTraceNodeClient, "get_analysis_context",
        AsyncMock(return_value=_authority_snapshot(revision=3)),
    )
    shadow = alert_shadow.AlertShadow(_bound_state())
    shadow.capture("资讯情报", _news_messages())
    judge = AsyncMock()

    card, reason = await shadow._evaluate(judge)

    assert reason == "invalid_event_snapshot"
    assert card.status == "insufficient"
    assert card.event_id is None
    judge.assert_not_called()


@pytest.mark.asyncio
async def test_alert_gate_distinguishes_d1_readiness_from_d2_scoring() -> None:
    empty = await run_flag_gate(flag="attribution_mode", agent_id="alert", case_ids=[])
    scored = await run_flag_gate(
        flag="attribution_mode", agent_id="alert", case_ids=["case_20261204_alert_test"],
    )

    assert empty.skipped_reason == "no_cases"
    assert scored.skipped_reason == "alert_requires_three_distinct_cases"


def _d2_fixture(index: int) -> tuple[GateCase, AlertReplayCase]:
    event_id = f"mv:600519:evt-{index}"
    snapshot = _authority_snapshot()
    snapshot = snapshot.model_copy(update={
        "event_id": event_id, "trigger_event": snapshot.trigger_event.model_copy(
            update={"event_id": event_id},
        ),
    })
    inputs = AlertInput.model_validate({
        "run_id": f"fixture-{index}",
        "symbol": "600519",
        "report_date": AS_OF.date(),
        "as_of": AS_OF,
        "data_cutoff": snapshot.trigger_event.triggered_at,
        "event": {"event_id": event_id, "trigger_revision": 2, "analysis_version": "v1"},
        "snapshot": snapshot,
    })
    frozen = AlertReplayCase(
        inputs=inputs,
        baseline=json.dumps({"display_report": {"summary": "公司新增订单。"}}, ensure_ascii=False),
        proposal={
            "primary_cause": "公司新获订单",
            "evidence_id": "announcement-1",
            "evidence_quote": QUOTE,
        },
    )
    case_id = f"case_20261204_alert_fixture-{index}"
    case: dict[str, object] = {
        "case_id": case_id,
        "event_time": inputs.data_cutoff.isoformat(),
        "window_before": {"alert_context": frozen.model_dump(mode="json")},
    }
    gt: dict[str, object] = {
        "case_id": case_id,
        "confidence": "high",
        "signoff": {
            "reviewer": "test-fixture-only",
            "reviewed_at": AS_OF.isoformat(),
            "decision": "approved",
        },
        "alert_card": {
            "accepted_primary_causes": ["公司新增订单", "公司新获订单"],
            "supporting_evidence_ids": ["announcement-1"],
        },
    }
    return GateCase(case_id=case_id, case=case, ground_truth=gt), frozen


@pytest.mark.asyncio
async def test_alert_d2_uses_same_signed_cause_and_validates_candidate_evidence() -> None:
    case, frozen = _d2_fixture(1)
    rubric = prepare_alert_evaluation(case.case, case.ground_truth)
    old = await replay({"alert_context": frozen, "alert_mode": "off"})
    new = await replay({"alert_context": frozen, "alert_mode": "shadow"})

    assert rubric.score(old, candidate=False) == rubric.score(new, candidate=True) == 1
    assert rubric.score(old, candidate=True) == 0
    assert not rubric.matches_cause("公司并未新获订单")
    structured = new["structured"]
    assert isinstance(structured, dict)
    structured["evidence_quotes"] = ["伪造引用"]
    assert rubric.score(new, candidate=True) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "unbound", "unsigned", "forged", "duplicate", "timeout"])
async def test_alert_d2_gate_runs_only_on_eligible_reviewed_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str | None,
) -> None:
    cases = {case.case_id: (case, frozen) for case, frozen in map(_d2_fixture, range(3))}
    first, frozen = next(iter(cases.values()))
    if failure == "unsigned":
        first.ground_truth.pop("signoff")
    if failure == "duplicate":
        last = next(reversed(cases.values()))[0]
        last.case.update({
            "event_time": frozen.inputs.data_cutoff.isoformat(),
            "window_before": {"alert_context": frozen.model_dump(mode="json")},
        })
    if failure == "unbound":
        inputs = frozen.inputs.model_copy(update={
            "event": None, "snapshot": None, "data_cutoff": frozen.inputs.as_of,
        })
        unbound = frozen.model_copy(update={"inputs": inputs})
        first.case.update({
            "event_time": inputs.data_cutoff.isoformat(),
            "window_before": {"alert_context": unbound.model_dump(mode="json")},
        })
    monkeypatch.setattr(
        "aistock_agent.iterate.flag_gate._load_gate_case", lambda case_id, *_args, **_kw:
        cases[case_id][0],
    )

    async def replay_case(
        _: str, case_id: str, __: str, env: dict[str, str],
    ) -> dict[str, object]:
        result = await replay({
            "alert_context": cases[case_id][1], "alert_mode": env["ATTRIBUTION_MODE"],
        })
        if failure == "timeout" and env["ATTRIBUTION_MODE"] == "shadow":
            return {"timed_out": True, "final_response": ""}
        if failure == "forged" and isinstance(result.get("structured"), dict):
            result["structured"] = {**result["structured"], "evidence_ids": ["later-observed"]}
        return result

    outcome = await run_flag_gate(
        flag="attribution_mode", agent_id="alert", case_ids=list(cases),
        data_dir=tmp_path, replay=replay_case,
    )

    if failure is None:
        assert outcome.safe_to_enable
        assert outcome.off_scores == outcome.on_scores == dict.fromkeys(cases, 1.0)
    elif failure == "unbound":
        assert outcome.skipped_reason.endswith("missing_authoritative_event")
    elif failure == "unsigned":
        assert outcome.skipped_reason.startswith("ground_truth_invalid:")
    elif failure == "duplicate":
        assert outcome.skipped_reason.endswith("duplicate_authoritative_event")
    elif failure == "timeout":
        assert outcome.skipped_reason.startswith("replay_failed:")
    else:
        assert outcome.skipped_reason.startswith("alert_candidate_not_supported:")
