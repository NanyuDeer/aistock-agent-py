import asyncio
from datetime import timedelta
from pathlib import Path
from typing import NoReturn
from unittest.mock import Mock

import pytest

from aistock_agent.agents.workers.stock_trace_attribution import StockTraceReplayCase
from aistock_agent.domain.stock.stock_trace_client import StockTraceNodeClient
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from tests.unit.test_stock_trace import FakeLlm, FakeNodeClient, valid_result


async def make_case(*, late: bool = False, unknown: bool = False) -> StockTraceReplayCase:
    result = valid_result()
    snapshot = await StockTraceNodeClient(FakeNodeClient()).get_analysis_context(
        result.event_id, 1,
    )
    assert snapshot is not None
    cutoff = snapshot.trigger_event.triggered_at
    if late or unknown:
        source = snapshot.source_records[0]
        source.captured_at = cutoff + timedelta(seconds=10)
        source.payload = (
            {"first_observed_at": (cutoff + timedelta(seconds=1)).isoformat()}
            if late else {}
        )
    return StockTraceReplayCase(
        event_id=result.event_id,
        trigger_revision=1,
        analysis_version=result.analysis_version,
        data_cutoff=cutoff,
        snapshot=snapshot,
        result=result,
        baseline=result.model_dump(mode="json"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("late,unknown", [(True, False), (False, True)])
async def test_stock_trace_shadow_excludes_post_cutoff_primary_evidence(
    late: bool, unknown: bool,
) -> None:
    case = await make_case(late=late, unknown=unknown)

    artifact = case.build_artifact()

    assert artifact.status == "insufficient"
    assert artifact.evidence_ids == []
    assert artifact.evidence_quotes == []
    assert "时间依据" in artifact.primary_cause
    assert case.result.attribution_status == "confirmed"
    assert case.baseline["primary_phrase"] == case.result.primary_phrase


@pytest.mark.asyncio
@pytest.mark.parametrize("hypothesis", [False, True])
async def test_stock_trace_artifact_preserves_eligible_evidence(hypothesis: bool) -> None:
    case = await make_case()
    if hypothesis:
        case.result.attribution_status = "hypothesis"
        case.baseline = case.result.model_dump(mode="json")
    artifact = case.build_artifact()
    assert artifact.status == ("partial" if hypothesis else "ok")
    assert artifact.primary_cause == case.result.primary_phrase
    assert artifact.evidence_ids == ["announcement-1"]
    assert artifact.evidence_quotes == ["Official disclosure"]


@pytest.mark.asyncio
async def test_shadow_worker_archives_once_and_replays_both_arms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import stock_trace_shadow
    from aistock_agent.agents.workers.stock_trace import StockTraceWorker
    from aistock_agent.common.shadow_console import refresh_shadow_console
    from aistock_agent.iterate import replay_runner
    from aistock_agent.iterate.case_builder import load_case
    from scripts.build_stock_trace_replay_case import build_stock_trace_replay_case

    archive = tmp_path / "runs" / "2026-07-30" / "stock_trace" / "capture.json"
    console = tmp_path / "console.html"
    monkeypatch.setattr(stock_trace_shadow, "run_archive_path", lambda **_: archive)
    monkeypatch.setattr(
        stock_trace_shadow, "refresh_shadow_console",
        lambda: refresh_shadow_console(runs_dir=tmp_path / "runs", out_path=console),
    )
    monkeypatch.setattr(stock_trace_shadow.settings, "all_agent_rollout", True)
    monkeypatch.setattr(stock_trace_shadow.settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(stock_trace_shadow.settings, "attribution_mode", "off")
    client = StockTraceNodeClient(FakeNodeClient())
    worker = StockTraceWorker(client, llm_factory=FakeLlm)
    result = valid_result()

    off = await worker.analyze(result.event_id, 1, result.analysis_version)
    assert off.status == "completed"
    assert not stock_trace_shadow._tasks

    monkeypatch.setattr(stock_trace_shadow.settings, "attribution_mode", "shadow")
    first, retry = await asyncio.gather(
        worker.analyze(result.event_id, 1, result.analysis_version),
        worker.analyze(result.event_id, 1, result.analysis_version),
    )
    await asyncio.gather(*list(stock_trace_shadow._tasks))
    assert first == retry == off
    assert list(archive.parent.iterdir()) == [archive]
    assert console.is_file()
    archived = ShadowComparisonEnvelope.model_validate_json(archive.read_bytes())
    assert archived.candidate.status == "valid"
    assert archived.candidate.content
    assert archived.baseline.content == result.model_dump(mode="json")
    saved = archive.read_bytes()

    frozen = await make_case()
    changed_snapshot = frozen.snapshot.model_copy(update={"snapshot_id": "other-snapshot"})
    changed_result = frozen.result.model_copy(update={"snapshot_id": "other-snapshot"})
    await stock_trace_shadow._archive_shadow(
        frozen.event_id, frozen.trigger_revision, frozen.analysis_version, changed_snapshot, changed_result,
    )
    assert archive.read_bytes() == saved

    data = tmp_path / "data"
    case = await build_stock_trace_replay_case(archive, data)
    case_id = str(case["case_id"])
    monkeypatch.setattr(replay_runner, "_load_case", lambda cid: load_case(cid, data))

    def forbid_live_access(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("isolated Stock Trace replay must never enter a live path")

    monkeypatch.setattr(replay_runner, "apply_replay_patches", forbid_live_access)
    monkeypatch.setattr(StockTraceNodeClient, "get_analysis_context", forbid_live_access)
    monkeypatch.setattr(stock_trace_shadow, "_archive_comparison", forbid_live_access)
    monkeypatch.setenv("ATTRIBUTION_MODE", "off")
    baseline = await replay_runner.run_once("stock_trace", case_id, "base")
    assert baseline["structured"] == archived.baseline.content
    monkeypatch.setenv("ATTRIBUTION_MODE", "shadow")
    candidate = await replay_runner.run_once("stock_trace", case_id, "candidate")
    assert isinstance(archived.candidate.content, dict)
    assert candidate["structured"] == {
        **archived.candidate.content, "report_text": result.primary_phrase,
    }
    assert archive.read_bytes() == saved


@pytest.mark.asyncio
async def test_replay_rejects_missing_and_mismatched_inputs() -> None:
    from aistock_agent.agents.workers.stock_trace_replay import replay
    from aistock_agent.iterate.replay_layer import read_stock_trace_slice

    case = await make_case()
    data = case.model_dump(mode="json")
    data["trigger_revision"] += 1
    state = read_stock_trace_slice({
        "event_time": case.data_cutoff.isoformat(),
        "window_before": {"stock_trace_context": data},
    })
    assert (await replay(state))["structured"] == {
        "status": "invalid", "reason": "invalid_stock_trace_context",
    }
    assert read_stock_trace_slice({}) == {"reason": "missing_stock_trace_context"}
    assert read_stock_trace_slice({
        "event_time": (case.data_cutoff + timedelta(seconds=1)).isoformat(),
        "window_before": {"stock_trace_context": case.model_dump(mode="json")},
    }) == {"reason": "stock_trace_cutoff_mismatch"}


@pytest.mark.asyncio
async def test_shadow_timeout_and_archive_failure_are_observable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import stock_trace_shadow

    case = await make_case()
    log = Mock()
    monkeypatch.setattr(stock_trace_shadow, "logger", log)

    def broken_archive(*args: object) -> NoReturn:
        raise OSError("archive unavailable")

    monkeypatch.setattr(stock_trace_shadow, "CANDIDATE_DEADLINE_SECONDS", 0)
    monkeypatch.setattr(stock_trace_shadow, "_archive_comparison", broken_archive)
    await stock_trace_shadow._archive_shadow(
        case.event_id, 1, case.analysis_version, case.snapshot, case.result,
    )
    assert log.warning.call_args.args[0] == "stock_trace_shadow_timeout"

    monkeypatch.setattr(stock_trace_shadow, "CANDIDATE_DEADLINE_SECONDS", 60)
    await stock_trace_shadow._archive_shadow(
        case.event_id, 1, case.analysis_version, case.snapshot, case.result,
    )
    assert log.warning.call_args.args[0] == "stock_trace_shadow_archive_failed"


@pytest.mark.asyncio
async def test_index_quote_time_is_bounded_and_never_overrides_first_observation() -> None:
    from aistock_agent.agents.workers.stock_trace_attribution import _visible_at

    case = await make_case()
    cutoff = case.data_cutoff
    source = case.snapshot.source_records[0]
    source.kind = "market_fact"
    source.provider = "tencent_index"
    source.captured_at = cutoff + timedelta(seconds=1)
    source.occurred_at = cutoff - timedelta(seconds=2)
    source.payload = {"observed_at": source.occurred_at.isoformat()}
    assert _visible_at(source, cutoff)
    assert not _visible_at(source, cutoff, use_quote_time=False)

    source.payload["first_observed_at"] = source.captured_at.isoformat()
    assert not _visible_at(source, cutoff)
    del source.payload["first_observed_at"]
    for seconds in (-301, 1):
        source.occurred_at = cutoff + timedelta(seconds=seconds)
        source.payload["observed_at"] = source.occurred_at.isoformat()
        assert not _visible_at(source, cutoff)
    source.occurred_at = cutoff
    source.payload["observed_at"] = cutoff.replace(tzinfo=None).isoformat()
    assert not _visible_at(source, cutoff)
    source.payload["observed_at"] = cutoff.isoformat()
    source.kind = "news"
    assert not _visible_at(source, cutoff)


@pytest.mark.asyncio
async def test_stock_trace_gate_binds_signed_evidence_and_rejects_tampering(tmp_path: Path) -> None:
    from aistock_agent.agents.workers.stock_trace_replay import replay
    from aistock_agent.agents.workers.stock_trace_shadow import _build_comparison
    from aistock_agent.iterate.stock_trace_scorer import prepare_stock_trace_evaluation
    from scripts.build_stock_trace_replay_case import build_stock_trace_replay_case

    frozen = await make_case()
    envelope = _build_comparison(
        frozen.event_id, frozen.trigger_revision, frozen.analysis_version, frozen.snapshot, frozen.result,
    )
    archive = tmp_path / "source.json"
    archive.write_text(envelope.model_dump_json(), encoding="utf8")
    case = await build_stock_trace_replay_case(archive, tmp_path)
    meta = case["meta"]
    assert isinstance(meta, dict)
    gt = {
        "gt_id": case["ground_truth_ref"], "case_id": case["case_id"],
        "replay_scope": "production_shadow", "archive_fingerprint": meta["archive_fingerprint"],
        "event_id": frozen.event_id, "trigger_revision": frozen.trigger_revision,
        "analysis_version": frozen.analysis_version, "snapshot_id": frozen.snapshot.snapshot_id,
        "data_cutoff": frozen.data_cutoff.isoformat(),
        "attribution": {"status": "ok", "primary_cause": frozen.result.primary_phrase,
                        "evidence_ids": ["announcement-1"]},
    }
    evaluation = prepare_stock_trace_evaluation(case, gt, tmp_path)
    output = await replay({"stock_trace_context": frozen, "stock_trace_mode": "shadow"})
    assert evaluation.score(output, candidate=True) == 1
    structured = output["structured"]
    assert isinstance(structured, dict)
    structured["evidence_ids"] = []
    assert evaluation.score(output, candidate=True) == 0
    with pytest.raises(ValueError, match="binding_mismatch"):
        prepare_stock_trace_evaluation(case, {**gt, "snapshot_id": "other"}, tmp_path)
    (tmp_path / "archives" / f"{frozen.run_id}.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="archive_mismatch"):
        prepare_stock_trace_evaluation(case, gt, tmp_path)


@pytest.mark.asyncio
async def test_first_seen_does_not_override_quote_freshness() -> None:
    from aistock_agent.agents.workers.stock_trace_attribution import _visible_at

    case = await make_case()
    cutoff = case.data_cutoff
    source = case.snapshot.source_records[0]
    source.kind = "market_fact"
    source.provider = "tencent_index"
    source.captured_at = cutoff
    source.payload = {"first_observed_at": cutoff.isoformat()}
    for seconds in (301, 300):
        source.occurred_at = cutoff - timedelta(seconds=seconds)
        source.payload["observed_at"] = source.occurred_at.isoformat()
        assert _visible_at(source, cutoff) == (seconds == 300)
    source.payload["observed_at"] = cutoff.isoformat()
    assert not _visible_at(source, cutoff)
    source.occurred_at = cutoff
    source.payload["first_observed_at"] = (cutoff - timedelta(seconds=1)).isoformat()
    assert not _visible_at(source, cutoff)


@pytest.mark.asyncio
async def test_insufficient_cannot_claim_a_primary_chain() -> None:
    from aistock_agent.iterate.stock_trace_scorer import StockTraceEvaluation

    frozen = await make_case()
    frozen.result.attribution_status = "insufficient"
    frozen.baseline = frozen.result.model_dump(mode="json")
    rubric = StockTraceEvaluation(frozen, "insufficient", frozenset(), frozenset())
    out = {"final_response": frozen.result.primary_phrase, "structured": frozen.baseline}
    assert rubric.score(out, candidate=False) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("has_supported_case", [False, True])
async def test_signed_gate_requires_some_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_supported_case: bool,
) -> None:
    from collections.abc import Mapping

    from aistock_agent.agents.workers.stock_trace_replay import replay
    from aistock_agent.iterate import flag_gate, stock_trace_scorer
    from aistock_agent.iterate.stock_trace_scorer import StockTraceEvaluation

    evaluations = {}
    for key in ("a", "b", "c"):
        frozen = await make_case()
        frozen.event_id = key
        if key == "a" and has_supported_case:
            rubric = StockTraceEvaluation(
                frozen, "ok", frozenset([frozen.result.primary_phrase]), frozenset(["announcement-1"]),
            )
        else:
            frozen.result.attribution_status = "insufficient"
            frozen.result.primary_phrase = "证据不足"
            frozen.result.primary_chain_id = None
            frozen.result.chains = []
            rubric = StockTraceEvaluation(frozen, "insufficient", frozenset(), frozenset())
        frozen.baseline = frozen.result.model_dump(mode="json")
        evaluations[key] = rubric

    monkeypatch.setattr(flag_gate, "_load_gate_case",
                        lambda k, *a, **kw: flag_gate.GateCase(k, {"case_id": k}, {}))
    monkeypatch.setattr(flag_gate, "d2_ground_truth_blockers", lambda gt: [])
    monkeypatch.setattr(stock_trace_scorer, "prepare_stock_trace_evaluation",
                        lambda case, *a: evaluations[case["case_id"]])

    async def run(agent: str, key: str, variant: str, env: Mapping[str, str]) -> dict[str, object]:
        return await replay({"stock_trace_context": evaluations[key].frozen,
                             "stock_trace_mode": next(iter(env.values()))})

    result = await flag_gate.run_flag_gate(
        agent_id="stock_trace", flag="attribution_mode", case_ids=list(evaluations),
        data_dir=tmp_path, replay=run,
    )
    assert result.off_scores == result.on_scores == dict.fromkeys(evaluations, 1.0)
    assert result.safe_to_enable is has_supported_case
    if not has_supported_case:
        assert result.skipped_reason == "degenerate_evidence"
