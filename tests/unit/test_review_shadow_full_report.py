"""P1-6a：review 影子完整 candidate 报告 + RunArchive。

覆盖：
- flag 关闭 / 仅开 full 未开 research：candidate stage 不启用、不额外调用 LLM；
- full+research：用影子 memo+账本再合成一次 candidate，baseline 不变；
- candidate 合成异常：status=invalid，baseline 不受影响；
- 无账本：status=insufficient，不调用 LLM；
- RunArchive payload：baseline/candidate markdown、证据表、内容哈希 run_id、invalid 归档。
"""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.kernel import StageContext
from aistock_agent.research.on_demand_search import EvidenceLedger, SearchItem
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _set_flags(
    monkeypatch: pytest.MonkeyPatch,
    *,
    full: bool,
    research: bool,
    on_demand: bool = False,
) -> None:
    """统一关闭方法卡与充分性门，避免夹具依赖；只按用例需要开影子开关。"""
    monkeypatch.setattr(settings, "review_on_demand_search", on_demand)
    monkeypatch.setattr(settings, "review_research_shadow", research)
    monkeypatch.setattr(settings, "review_shadow_full_report", full)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", False)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)


def _ledger_with_one_evidence() -> EvidenceLedger:
    ledger = EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC))
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        items=[
            SearchItem(
                title="降准落地",
                content="正文",
                url="https://example.com/a",
                published_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
            )
        ],
    )
    return ledger


def _context(snapshot, state) -> StageContext:
    return StageContext(
        run_id=snapshot.snapshot_id,
        profile="review",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        snapshot_id=snapshot.snapshot_id,
        metadata={"state": state},
    )


def test_flag_defaults_false() -> None:
    """默认部署仍与改造前一致：flag 默认关。"""
    assert settings.review_shadow_full_report is False


@pytest.mark.asyncio
async def test_flag_off_stage_disabled_and_single_generate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flag 关闭：candidate stage 不启用，只跑一次 baseline 合成。"""
    _set_flags(monkeypatch, full=False, research=False)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[list[object]] = []

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        return trace

    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "skipped"
    assert result.shadow_trace is None
    assert result.trace is trace
    assert len(calls) == 1

    stage = review_module._ReviewShadowCandidateStage()
    state = review_module._ReviewResearchState(
        llm=None, snapshot=snapshot, messages=[], generate=fake_generate
    )
    assert stage.enabled(_context(snapshot, state)) is False


@pytest.mark.asyncio
async def test_full_without_research_shadow_disabled_and_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只开 full 未开 research：stage 不启用，并打一次告警。"""
    _set_flags(monkeypatch, full=True, research=False)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    warnings: list[str] = []

    class _Recorder:
        def warning(self, event: str, **kwargs: object) -> None:
            warnings.append(event)

        def info(self, event: str, **kwargs: object) -> None:
            pass

        def error(self, event: str, **kwargs: object) -> None:
            pass

        def exception(self, event: str, **kwargs: object) -> None:
            pass

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return trace

    monkeypatch.setattr(review_module, "logger", _Recorder())
    monkeypatch.setattr(review_module, "_shadow_full_report_warned", False)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "skipped"
    assert "review_shadow_full_report_requires_research_shadow" in warnings

    stage = review_module._ReviewShadowCandidateStage()
    state = review_module._ReviewResearchState(
        llm=None, snapshot=snapshot, messages=[], generate=fake_generate
    )
    assert stage.enabled(_context(snapshot, state)) is False


@pytest.mark.asyncio
async def test_candidate_generated_once_baseline_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """full+research：额外合成一次 candidate，baseline trace 保持原对象。"""
    _set_flags(monkeypatch, full=True, research=True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    calls: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        return baseline_trace if len(calls) == 1 else candidate_trace

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "valid"
    assert result.trace is baseline_trace
    assert result.shadow_trace is candidate_trace
    assert len(calls) == 2
    # baseline 影子合成：system+human（2 条）；candidate 汇总裁决：多一段研究小结（3 条）
    assert len(calls[0]) == 2
    assert len(calls[1]) == 3


@pytest.mark.asyncio
async def test_shadow_full_report_meter_uses_shadow_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """影子 candidate 合成必须用 REVIEW_SHADOW_TOKEN_BUDGET，不是硬编码 0。"""
    from aistock_agent.research.token_meter import current_meter

    _set_flags(monkeypatch, full=True, research=True)
    monkeypatch.setattr(settings, "review_shadow_token_budget", 23456)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    captured: dict[str, object] = {}
    calls: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        if len(calls) == 2:
            meter = current_meter()
            captured["name"] = meter.name if meter is not None else None
            captured["budget"] = meter.budget if meter is not None else None
        return trace

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "valid"
    assert captured == {"name": "review_shadow_full_report", "budget": 23456}


@pytest.mark.asyncio
async def test_candidate_failure_isolated_from_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """candidate 合成异常：status=invalid + error_type，baseline 不变、不抛出。"""
    _set_flags(monkeypatch, full=True, research=True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    calls: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        if len(calls) == 1:
            return baseline_trace
        raise RuntimeError("candidate boom")

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.trace is baseline_trace
    assert result.shadow_status == "invalid"
    assert result.shadow_error == "RuntimeError"
    assert result.shadow_trace is None
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a2_on_disables_candidate_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2 开启时输出已走研究汇总裁决，candidate stage 与 A2 互斥（不额外调 LLM）。"""
    _set_flags(monkeypatch, full=True, research=True, on_demand=True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    calls: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        return baseline_trace

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.shadow_status == "skipped"
    assert len(calls) == 1  # 仅 A2 汇总裁决一次，无 candidate

    stage = review_module._ReviewShadowCandidateStage()
    state = review_module._ReviewResearchState(
        llm=None, snapshot=snapshot, messages=[], generate=fake_generate
    )
    assert stage.enabled(_context(snapshot, state)) is False


@pytest.mark.asyncio
async def test_candidate_message_build_failure_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """candidate 消息构造失败：status=invalid，baseline 不变、不抛出。"""
    _set_flags(monkeypatch, full=True, research=True)
    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    calls: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        calls.append(list(messages))
        return baseline_trace

    def broken_build(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("build boom")

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)
    monkeypatch.setattr(review_module, "_build_synthesis_messages", broken_build)

    result = await review_module._generate_trace_entry_inner(None, snapshot)

    assert result.trace is baseline_trace
    assert result.shadow_status == "invalid"
    assert result.shadow_error == "RuntimeError"
    assert result.shadow_trace is None
    assert len(calls) == 1  # 只有 baseline 合成，candidate 未调 LLM


@pytest.mark.asyncio
async def test_no_ledger_marks_insufficient_without_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无账本：candidate 标 insufficient，不调用 LLM。"""
    _set_flags(monkeypatch, full=True, research=True)
    snapshot = _make_valid_snapshot()
    called: list[bool] = []

    async def fake_generate(*args, **kwargs):  # noqa: ANN002, ANN003
        called.append(True)
        return _make_valid_trace()

    state = review_module._ReviewResearchState(
        llm=None, snapshot=snapshot, messages=[], generate=fake_generate
    )
    state.memo = "研究小结"
    state.ledger = None  # 研究未产账本

    stage = review_module._ReviewShadowCandidateStage()
    context = _context(snapshot, state)
    assert stage.enabled(context) is True

    out = await stage.run(context)
    out_state = out.metadata["state"]

    assert out_state.shadow_status == "insufficient"
    assert out_state.shadow_error == "no_research_evidence"
    assert out_state.shadow_trace is None
    assert called == []


def _capture_archive(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    def fake_write_run_archive(*, profile, run_id, report_date, payload, base_dir=None):  # noqa: ANN001, ANN202
        captured["profile"] = profile
        captured["run_id"] = run_id
        captured["report_date"] = report_date
        captured["payload"] = payload
        return Path(f"/tmp/{run_id}.json")

    monkeypatch.setattr(review_module, "write_run_archive", fake_write_run_archive)
    return captured


def test_archive_payload_valid_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """RunArchive payload 完整：双 markdown、证据表、内容哈希 run_id、comparison。"""
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_v4_enhancement", False)

    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    candidate_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    sources = ledger.to_source_records()
    generation = review_module._ReviewGenerationResult(
        trace=baseline_trace,
        ledger=ledger,
        shadow_trace=candidate_trace,
        shadow_status="valid",
        shadow_error=None,
        shadow_tokens={"prompt": 3, "completion": 2, "total": 5},
        baseline_tokens={"prompt": 7, "completion": 4, "total": 11},
    )
    captured = _capture_archive(monkeypatch)

    review_module._archive_review_shadow(
        generation,
        trace=baseline_trace,
        snapshot=snapshot,
        baseline_markdown="BASELINE-MD",
        report_date="2026-07-17",
        search_sources=sources,
    )

    payload = captured["payload"]
    assert captured["profile"] == "review"
    assert captured["report_date"] == "2026-07-17"
    assert payload["profile"] == "review"
    assert payload["role"] == "shadow"
    assert payload["snapshot_id"] == snapshot.snapshot_id
    assert payload["as_of"] == snapshot.captured_at.isoformat()
    assert payload["data_cutoff"] == snapshot.captured_at.isoformat()
    assert payload["timings"] == {}
    assert payload["flags"] == {
        "review_research_shadow": True,
        "review_shadow_full_report": True,
        "review_on_demand_search": False,
        "review_v4_enhancement": False,
    }

    assert payload["baseline"]["variant"] == "legacy_review"
    assert payload["baseline"]["markdown"] == "BASELINE-MD"
    assert payload["baseline"]["trace"]["primary_chain_id"] == "domestic_macro_policy"
    assert payload["baseline"]["metrics"] == {
        "tokens": {"prompt": 7, "completion": 4, "total": 11}
    }

    assert payload["candidate"]["variant"] == "review_shadow_full"
    assert payload["candidate"]["status"] == "valid"
    assert payload["candidate"]["error_type"] is None
    assert payload["candidate"]["markdown"]
    assert payload["candidate"]["trace"]["primary_chain_id"] == "domestic_macro_policy"
    assert payload["candidate"]["metrics"] == {
        "tokens": {"prompt": 3, "completion": 2, "total": 5}
    }

    # 真实指标：baseline 用父 meter 的采集值，shadow 用影子 meter，不造假。
    assert payload["token"]["baseline"] == {"prompt": 7, "completion": 4, "total": 11}
    assert payload["token"]["shadow"] == {"prompt": 3, "completion": 2, "total": 5}

    evidence = payload["evidence_ledger"]
    assert len(evidence) == 1
    assert evidence[0]["source_id"] == "SEARCH_01_01"
    assert evidence[0]["title"] == "降准落地"
    assert evidence[0]["url"] == "https://example.com/a"
    assert evidence[0]["used_in"] == "candidate"
    assert "quality" in evidence[0]
    assert "captured_at" in evidence[0]

    expected_digest = hashlib.sha1(
        ("BASELINE-MD" + payload["candidate"]["markdown"]).encode("utf-8")
    ).hexdigest()[:8]
    assert captured["run_id"] == f"review:2026-07-17:{expected_digest}"

    comparison = payload["comparison"]
    assert comparison["comparable"] is True
    assert comparison["primary_cause_same"] is True
    assert comparison["status_same"] is True
    assert comparison["confidence_delta"] == 0.0
    assert comparison["candidate_evidence_count"] == 4


def test_archive_invalid_candidate_still_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """invalid candidate：仍归档，trace={}/markdown=""，证据从 generation.ledger 回退。"""
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)

    snapshot = _make_valid_snapshot()
    baseline_trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    generation = review_module._ReviewGenerationResult(
        trace=baseline_trace,
        ledger=ledger,
        shadow_trace=None,
        shadow_status="invalid",
        shadow_error="RuntimeError",
        shadow_tokens={},
        baseline_tokens={"prompt": 6, "completion": 3, "total": 9},
    )
    captured = _capture_archive(monkeypatch)

    review_module._archive_review_shadow(
        generation,
        trace=baseline_trace,
        snapshot=snapshot,
        baseline_markdown="BASELINE-MD",
        report_date="2026-07-17",
        search_sources=None,
    )

    payload = captured["payload"]
    assert payload["snapshot_id"] == snapshot.snapshot_id
    assert payload["candidate"]["status"] == "invalid"
    assert payload["candidate"]["error_type"] == "RuntimeError"
    assert payload["candidate"]["trace"] == {}
    assert payload["candidate"]["markdown"] == ""
    # 缺失的 shadow token 写 null，绝不写 0 冒充。
    assert payload["token"]["baseline"] == {"prompt": 6, "completion": 3, "total": 9}
    assert payload["token"]["shadow"] is None
    assert payload["candidate"]["metrics"] == {"tokens": None}
    assert payload["baseline"]["metrics"] == {
        "tokens": {"prompt": 6, "completion": 3, "total": 9}
    }
    assert len(payload["evidence_ledger"]) == 1
    # 不可比：三处差异写 null 而不是 False/0.0。
    comparison = payload["comparison"]
    assert comparison["comparable"] is False
    assert comparison["primary_cause_same"] is None
    assert comparison["status_same"] is None
    assert comparison["confidence_delta"] is None
    assert comparison["candidate_evidence_count"] == 0


def test_archive_skipped_when_flag_off_and_when_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flag 关闭或 status=skipped：不写 RunArchive。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    called: list[dict[str, object]] = []

    def fake_write_run_archive(**kwargs):  # noqa: ANN003, ANN202
        called.append(kwargs)
        return Path("/tmp/x.json")

    monkeypatch.setattr(review_module, "write_run_archive", fake_write_run_archive)

    # flag 关闭
    monkeypatch.setattr(settings, "review_shadow_full_report", False)
    generation_off = review_module._ReviewGenerationResult(
        trace=trace,
        ledger=None,
        shadow_trace=_make_valid_trace(),
        shadow_status="valid",
    )
    review_module._archive_review_shadow(
        generation_off,
        trace=trace,
        snapshot=snapshot,
        baseline_markdown="x",
        report_date="2026-07-17",
        search_sources=None,
    )
    assert called == []

    # flag 开启但 status=skipped
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    generation_skipped = review_module._ReviewGenerationResult(
        trace=trace, ledger=None, shadow_status="skipped"
    )
    review_module._archive_review_shadow(
        generation_skipped,
        trace=trace,
        snapshot=snapshot,
        baseline_markdown="x",
        report_date="2026-07-17",
        search_sources=None,
    )
    assert called == []
