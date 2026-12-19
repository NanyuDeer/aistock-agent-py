"""B6 阶段 2：check 算子库 + stop_conditions 确定性检查节点。

对齐 `docs/archive/2026-11/specs/2026-11-29-b6-s2-stop-condition-node-spec.md`：

1. 第一批 4 个 check 函数确定性可测（通过 / 失败 / 边界）；
2. ``run_check`` 按声明分派；未注册的 check 类型不崩、标记 skipped（人写的算子库，
   不在线自动加类型）；
3. ``stop_check`` 纯规则校验（禁 LLM），对「证据不足却 confirmed」给出降级提示；
4. review 增强链接线由 ``method_card_drive_enabled`` 控制，默认关、零回归。

全部测试离线、确定性、不触网、不调真 LLM。
"""

from __future__ import annotations

import datetime

import pytest

from aistock_agent.schemas.market_trace import SourceRecord
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

_TZ = datetime.UTC


def _add_source(
    snapshot, source_id: str, *, occurred_at: datetime.datetime
):  # type: ignore[no-untyped-def]
    record = SourceRecord(
        source_id=source_id,
        kind="event_evidence",
        provider="test",
        title=source_id,
        content="test",
        url="https://example.com/x",
        occurred_at=occurred_at,
        captured_at=snapshot.captured_at,
        source_level="reporting",
    )
    return snapshot.model_copy(update={"sources": {**snapshot.sources, source_id: record}})


def _candidate(trace, candidate_id: str):  # type: ignore[no-untyped-def]
    return next(c for c in trace.candidates if c.id == candidate_id)


def _set_candidate(trace, candidate):  # type: ignore[no-untyped-def]
    return trace.model_copy(
        update={
            "candidates": [candidate if c.id == candidate.id else c for c in trace.candidates]
        }
    )


def _with_trigger(trace, source_id: str):  # type: ignore[no-untyped-def]
    candidate = _candidate(trace, trace.primary_chain_id)
    assert candidate.chain is not None
    nodes = [
        node.model_copy(update={"evidence_ids": [source_id]})
        if node.stage == "trigger"
        else node
        for node in candidate.chain.nodes
    ]
    return _set_candidate(
        trace, candidate.model_copy(update={"chain": candidate.chain.model_copy(update={"nodes": nodes})})
    )


# ---------------------------------------------------------------------------
# check_evidence_traceable
# ---------------------------------------------------------------------------


def test_evidence_traceable_passes_on_valid_trace() -> None:
    from aistock_agent.research.methods.checks import check_evidence_traceable

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    result = check_evidence_traceable(trace, snapshot, "all_candidates", "每条假设至少 1 条证据")

    assert result.passed is True
    assert result.skipped is False


def test_evidence_traceable_fails_when_asserting_candidate_has_no_evidence() -> None:
    from aistock_agent.research.methods.checks import check_evidence_traceable

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    weak = _candidate(trace, "industry_technology_supply").model_copy(
        update={"status": "weak", "supporting_evidence_ids": []}
    )

    result = check_evidence_traceable(_set_candidate(trace, weak), snapshot, "all_candidates", "")

    assert result.passed is False
    assert "industry_technology_supply" in result.detail


def test_evidence_traceable_fails_on_fabricated_source_id() -> None:
    from aistock_agent.research.methods.checks import check_evidence_traceable

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    global_candidate = _candidate(trace, "global_risk_liquidity").model_copy(
        update={"supporting_evidence_ids": ["FABRICATED"]}
    )

    result = check_evidence_traceable(_set_candidate(trace, global_candidate), snapshot, "", "")

    assert result.passed is False
    assert "FABRICATED" in result.detail


def test_evidence_traceable_accepts_search_registry() -> None:
    from aistock_agent.research.methods.checks import check_evidence_traceable

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    global_candidate = _candidate(trace, "global_risk_liquidity").model_copy(
        update={"supporting_evidence_ids": ["SEARCH_999"]}
    )
    search = {
        "SEARCH_999": SourceRecord(
            source_id="SEARCH_999",
            kind="event_evidence",
            provider="tavily",
            title="检索证据",
            content="x",
            url="https://example.com/y",
            occurred_at=snapshot.captured_at,
            captured_at=snapshot.captured_at,
            source_level="reporting",
        )
    }

    without = check_evidence_traceable(
        _set_candidate(trace, global_candidate), snapshot, "all_candidates", ""
    )
    with_registry = check_evidence_traceable(
        _set_candidate(trace, global_candidate),
        snapshot,
        "all_candidates",
        "",
        extra_sources=search,
    )

    assert without.passed is False
    assert with_registry.passed is True


def test_evidence_traceable_ignores_rejected_and_insufficient() -> None:
    """rejected/insufficient 候选本就不主张成立，无支持证据不算违规。"""
    from aistock_agent.research.methods.checks import check_evidence_traceable

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()  # industry=insufficient(空), market=rejected(空支持)

    assert check_evidence_traceable(trace, snapshot, "all_candidates", "").passed is True


# ---------------------------------------------------------------------------
# check_time_order
# ---------------------------------------------------------------------------


def test_time_order_passes_when_trigger_not_later_than_phenomenon() -> None:
    from aistock_agent.research.methods.checks import check_time_order

    result = check_time_order(_make_valid_trace(), _make_valid_snapshot(), "primary_chain", "")

    assert result.passed is True
    assert result.skipped is False


def test_time_order_fails_when_trigger_occurs_after_phenomenon() -> None:
    from aistock_agent.research.methods.checks import check_time_order

    snapshot = _make_valid_snapshot()
    late = snapshot.captured_at + datetime.timedelta(hours=1)
    snapshot = _add_source(snapshot, "LATE_NEWS", occurred_at=late)
    trace = _with_trigger(_make_valid_trace(), "LATE_NEWS")

    result = check_time_order(trace, snapshot, "primary_chain", "")

    assert result.passed is False
    assert "trigger" in result.detail


def test_time_order_skips_when_no_primary_chain() -> None:
    from aistock_agent.research.methods.checks import check_time_order

    trace = _make_valid_trace().model_copy(
        update={"primary_chain_id": None, "alternative_chain_id": None}
    )

    result = check_time_order(trace, _make_valid_snapshot(), "primary_chain", "")

    assert result.skipped is True
    assert result.passed is True


def _shanghai_dt(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime.datetime:
    return datetime.datetime(
        year, month, day, hour, minute, second,
        tzinfo=datetime.timezone(datetime.timedelta(hours=8)),
    )


def _date_only_observable_snapshot(date_str: str = "2026-12-14"):  # type: ignore[no-untyped-def]
    """observable_result 引用的 INDEX_000001_SH 设为日期精度（UTC 午夜）。"""
    occurrence = datetime.datetime.fromisoformat(f"{date_str}T00:00:00+00:00")
    return _add_source(
        _make_valid_snapshot(), "INDEX_000001_SH", occurred_at=occurrence
    )


def test_time_order_date_only_observable_passes_same_shanghai_day() -> None:
    """真实事故：market_fact occurred_at 为 UTC 午夜（日期精度），同日 trigger 不应误判倒序。"""
    from aistock_agent.research.methods.checks import check_time_order

    snapshot = _add_source(
        _date_only_observable_snapshot(),
        "NEWS_001",
        occurred_at=_shanghai_dt(2026, 12, 14, 11, 0, 2),
    )
    result = check_time_order(_make_valid_trace(), snapshot, "primary_chain", "")

    assert result.passed is True
    assert result.skipped is False
    assert "上海日期" in result.detail

    # 盘中 15:05 上海时间同日同样通过（12-18 事故形态）
    snapshot_1818 = _add_source(
        _date_only_observable_snapshot("2026-12-18"),
        "NEWS_001",
        occurred_at=_shanghai_dt(2026, 12, 18, 15, 5, 0),
    )
    result_1505 = check_time_order(
        _make_valid_trace(), snapshot_1818, "primary_chain", ""
    )
    assert result_1505.passed is True
    assert result_1505.skipped is False
    assert "上海日期" in result_1505.detail


def test_time_order_date_only_observable_fails_when_trigger_next_shanghai_day() -> None:
    """observable 为日期精度时，trigger 落到次日（上海日期）仍按时间倒序失败。"""
    from aistock_agent.research.methods.checks import check_time_order

    snapshot = _add_source(
        _date_only_observable_snapshot("2026-12-14"),
        "NEWS_001",
        occurred_at=_shanghai_dt(2026, 12, 15, 9, 0, 0),
    )
    result = check_time_order(_make_valid_trace(), snapshot, "primary_chain", "")

    assert result.passed is False
    assert result.skipped is False
    assert "上海日期" in result.detail
    assert "2026-12-15" in result.detail and "2026-12-14" in result.detail


def test_time_order_naive_utc_midnight_treated_as_date_only() -> None:
    """naive datetime 按 UTC 处理：UTC 午夜 → 日期精度，按上海日期比较。"""
    from aistock_agent.research.methods.checks import check_time_order

    snapshot = _add_source(
        _make_valid_snapshot(),
        "INDEX_000001_SH",
        occurred_at=datetime.datetime(2026, 12, 14, 0, 0, 0),
    )
    snapshot = _add_source(
        snapshot, "NEWS_001", occurred_at=_shanghai_dt(2026, 12, 14, 15, 5, 0)
    )
    result = check_time_order(_make_valid_trace(), snapshot, "primary_chain", "")

    assert result.passed is True
    assert "上海日期" in result.detail


def test_time_order_shanghai_midnight_converted_to_utc_is_not_date_only() -> None:
    """边界：上海 00:00 = UTC 前一天 16:00，不是 UTC 午夜 → 仍走精确 timestamp 比较。"""
    from aistock_agent.research.methods.checks import check_time_order

    # 2026-12-13T16:00:00+00:00 = 2026-12-14 00:00 上海（显式时刻，非日期精度）
    observable = datetime.datetime(2026, 12, 13, 16, 0, 0, tzinfo=datetime.UTC)
    snapshot = _add_source(
        _make_valid_snapshot(), "INDEX_000001_SH", occurred_at=observable
    )
    snapshot = _add_source(
        snapshot, "NEWS_001", occurred_at=_shanghai_dt(2026, 12, 14, 11, 0, 2)
    )
    result = check_time_order(_make_valid_trace(), snapshot, "primary_chain", "")

    assert result.passed is False
    assert "上海日期" not in result.detail
    assert "trigger" in result.detail


# ---------------------------------------------------------------------------
# check_evidence_weight
# ---------------------------------------------------------------------------


def test_evidence_weight_passes_when_equal() -> None:
    from aistock_agent.research.methods.checks import check_evidence_weight

    trace = _make_valid_trace()
    main = _candidate(trace, trace.primary_chain_id).model_copy(
        update={"supporting_evidence_ids": ["NEWS_001"], "counter_evidence_ids": ["SEARCH_001"]}
    )

    result = check_evidence_weight(_set_candidate(trace, main), _make_valid_snapshot(), "", "")

    assert result.passed is True


def test_evidence_weight_fails_when_counter_outweighs_support() -> None:
    from aistock_agent.research.methods.checks import check_evidence_weight

    trace = _make_valid_trace()
    main = _candidate(trace, trace.primary_chain_id).model_copy(
        update={
            "supporting_evidence_ids": ["NEWS_001"],
            "counter_evidence_ids": ["SEARCH_001", "GLOBAL_001"],
        }
    )

    result = check_evidence_weight(
        _set_candidate(trace, main), _make_valid_snapshot(), "main_hypothesis", ""
    )

    assert result.passed is False
    assert "2" in result.detail and "1" in result.detail


# ---------------------------------------------------------------------------
# check_evidence_sufficiency
# ---------------------------------------------------------------------------


def test_evidence_sufficiency_passes_when_confirmed_has_enough_sources() -> None:
    from aistock_agent.research.methods.checks import check_evidence_sufficiency

    # 默认阈值 2；主假设支持来源 = NEWS_001 + INDEX_000001_SH（去重后 2）
    result = check_evidence_sufficiency(
        _make_valid_trace(), _make_valid_snapshot(), "confirmed", ""
    )

    assert result.passed is True


def test_evidence_sufficiency_fails_when_confirmed_but_too_few_sources() -> None:
    from aistock_agent.research.methods.checks import check_evidence_sufficiency

    trace = _make_valid_trace()
    main = _candidate(trace, trace.primary_chain_id).model_copy(
        update={"supporting_evidence_ids": ["NEWS_001"]}
    )

    result = check_evidence_sufficiency(
        _set_candidate(trace, main), _make_valid_snapshot(), "confirmed", ""
    )

    assert result.passed is False
    assert "降级" in result.detail


def test_evidence_sufficiency_skips_when_already_downgraded() -> None:
    from aistock_agent.research.methods.checks import check_evidence_sufficiency

    trace = _make_valid_trace().model_copy(update={"attribution_status": "hypothesis"})

    result = check_evidence_sufficiency(trace, _make_valid_snapshot(), "confirmed", "")

    assert result.skipped is True
    assert result.passed is True


def test_evidence_sufficiency_threshold_is_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.config import settings
    from aistock_agent.research.methods.checks import check_evidence_sufficiency

    monkeypatch.setattr(settings, "method_card_evidence_sufficiency_min_sources", 3)

    result = check_evidence_sufficiency(
        _make_valid_trace(), _make_valid_snapshot(), "confirmed", ""
    )

    assert result.passed is False


# ---------------------------------------------------------------------------
# run_check 分派：未注册类型不崩、标记 skipped
# ---------------------------------------------------------------------------


def test_run_check_dispatches_known_type() -> None:
    from aistock_agent.research.methods.checks import run_check

    result = run_check(
        {"check": "evidence_sufficiency", "field": "confirmed", "expect": "x"},
        _make_valid_trace(),
        _make_valid_snapshot(),
    )

    assert result.check == "evidence_sufficiency"
    assert result.passed is True
    assert result.skipped is False


def test_run_check_marks_unknown_type_skipped() -> None:
    from aistock_agent.research.methods.checks import run_check

    result = run_check({"check": "not_a_real_check"}, _make_valid_trace(), _make_valid_snapshot())

    assert result.skipped is True
    assert "not_a_real_check" in result.detail


def test_run_check_skips_legacy_string_entry() -> None:
    from aistock_agent.research.methods.checks import run_check

    result = run_check("证据不足时降级", _make_valid_trace(), _make_valid_snapshot())

    assert result.skipped is True


def test_checks_do_not_mutate_inputs() -> None:
    from aistock_agent.research.methods.checks import run_check

    trace = _make_valid_trace()
    snapshot = _make_valid_snapshot()
    before_trace = trace.model_dump()
    before_snapshot = snapshot.model_dump()

    run_check({"check": "time_order", "field": "primary_chain"}, trace, snapshot)
    run_check({"check": "evidence_weight", "field": "main_hypothesis"}, trace, snapshot)

    assert trace.model_dump() == before_trace
    assert snapshot.model_dump() == before_snapshot


# ---------------------------------------------------------------------------
# stop_check 节点：证据不足却 confirmed → 降级提示（禁 LLM）
# ---------------------------------------------------------------------------


def test_stop_check_flags_confirmed_with_insufficient_evidence() -> None:
    from aistock_agent.research.stop_check import stop_check

    trace = _make_valid_trace()
    main = _candidate(trace, trace.primary_chain_id).model_copy(
        update={"supporting_evidence_ids": ["NEWS_001"]}
    )
    card = {
        "method_id": "market_trace",
        "stop_conditions": [
            {
                "check": "evidence_sufficiency",
                "field": "confirmed",
                "expect": "证据不足则降级",
            }
        ],
    }

    report = stop_check(_set_candidate(trace, main), _make_valid_snapshot(), card=card)

    assert report.checked == 1
    assert report.passed is False
    assert len(report.failures) == 1
    assert "降级" in report.downgrade_hint


def test_stop_check_passes_without_declarations() -> None:
    from aistock_agent.research.stop_check import stop_check

    report = stop_check(_make_valid_trace(), _make_valid_snapshot(), card={"method_id": "x"})

    assert report.checked == 0
    assert report.passed is True
    assert report.downgrade_hint == ""


def test_stop_check_tolerates_legacy_and_unknown_declarations() -> None:
    from aistock_agent.research.stop_check import stop_check

    card = {
        "stop_conditions": [
            "证据不足时降级（自然语言旧卡）",
            {"check": "unknown_check"},
        ]
    }

    report = stop_check(_make_valid_trace(), _make_valid_snapshot(), card=card)

    assert report.passed is True
    assert len(report.skipped) == 2


# ---------------------------------------------------------------------------
# 接线：review 增强链由 flag 控制（默认关，零回归）
# ---------------------------------------------------------------------------


class _FakeLLM:
    async def ainvoke(self, messages):  # noqa: ARG002
        return None


@pytest.mark.asyncio
async def test_enhance_trace_does_not_run_stop_check_when_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import review
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(settings, "review_collaboration_enabled", False)
    # 增强链必须真正跑起来，否则 early-return 会让 stop_check 断言变成空转。
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    calls: list[object] = []

    async def _passthrough(trace, *args, **kwargs):  # noqa: ANN001, ARG001
        return trace

    monkeypatch.setattr(review, "debate_gate", _passthrough)
    monkeypatch.setattr(review, "judgment_writer", _passthrough)
    monkeypatch.setattr(review, "stop_check", lambda *a, **k: calls.append(1))

    out = await review._enhance_trace_v4_inner(
        _make_valid_trace(), _make_valid_snapshot(), _FakeLLM()
    )

    assert out is not None
    assert calls == []


@pytest.mark.asyncio
async def test_enhance_trace_runs_stop_check_with_market_trace_card_when_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import review
    from aistock_agent.config import settings
    from aistock_agent.research.stop_check import StopCheckReport

    monkeypatch.setattr(settings, "method_card_drive_enabled", True)
    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(settings, "review_collaboration_enabled", False)
    seen: list[dict[str, object]] = []

    async def _passthrough(trace, *args, **kwargs):  # noqa: ANN001, ARG001
        return trace

    def _spy(trace, snapshot, *, card=None, extra_sources=None):  # noqa: ANN001, ARG001
        seen.append(card or {})
        return StopCheckReport(checked=1, failures=(), skipped=())

    monkeypatch.setattr(review, "debate_gate", _passthrough)
    monkeypatch.setattr(review, "judgment_writer", _passthrough)
    monkeypatch.setattr(review, "stop_check", _spy)

    await review._enhance_trace_v4_inner(_make_valid_trace(), _make_valid_snapshot(), _FakeLLM())

    assert seen and seen[0]["method_id"] == "market_trace"
