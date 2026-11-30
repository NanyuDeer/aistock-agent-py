"""P0-RK-04：review 门控接线 —— 两个 flag 都开才进入 gap loop。"""

from types import SimpleNamespace

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.gap_loop import GapLoopOutcome
from aistock_agent.research.on_demand_search import EvidenceLedger
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _ledger_with_entry(snapshot) -> EvidenceLedger:
    """构造带一条入账证据的账本（时间早于快照 captured_at，保证严格 PIT 入账）。"""
    ledger = EvidenceLedger(snapshot.captured_at)
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        raw_text="- 央行降准（2026-07-17 14:00）\n  降准落地\n  来源: https://example.com/a",
    )
    assert ledger.entries
    return ledger


def _enable_gate(monkeypatch) -> None:
    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", True)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)


def _stub_research_trace(monkeypatch, ledger, trace) -> None:
    async def fake_research(llm, snapshot, **kwargs):
        return "研究小结", ledger

    async def fake_validated(llm, messages, snapshot, **kwargs):
        return trace

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)


def test_gate_helper_requires_both_flags(monkeypatch):
    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", True)
    assert review_module._sufficiency_gate_enabled() is True


def test_gap_loop_disabled_when_a2_off(monkeypatch):
    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", True)
    assert review_module._sufficiency_gate_enabled() is False


@pytest.mark.asyncio
async def test_gate_invokes_gap_loop_and_uses_its_outcome(monkeypatch):
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with_entry(snapshot)
    base_trace = _make_valid_trace()
    new_trace = _make_valid_trace()
    calls: list[dict[str, object]] = []

    _enable_gate(monkeypatch)
    _stub_research_trace(monkeypatch, ledger, base_trace)

    async def fake_loop(trace, ledger_, **kwargs):
        calls.append({"trace": trace, "ledger": ledger_, **kwargs})
        return GapLoopOutcome(
            trace=new_trace,
            ledger=ledger_,
            report=SimpleNamespace(passed=True),
            rounds=1,
        )

    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert len(calls) == 1
    assert calls[0]["trace"] is base_trace
    assert calls[0]["ledger"] is ledger
    assert calls[0]["max_rounds"] == 2
    assert out_trace is new_trace
    assert out_ledger is ledger


@pytest.mark.asyncio
async def test_gap_loop_failure_keeps_pre_gap_trace(monkeypatch):
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with_entry(snapshot)
    base_trace = _make_valid_trace()

    _enable_gate(monkeypatch)
    _stub_research_trace(monkeypatch, ledger, base_trace)

    async def fake_loop(trace, ledger_, **kwargs):
        raise RuntimeError("gap search blew up")

    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert out_trace is base_trace
    assert out_ledger is ledger


@pytest.mark.asyncio
async def test_gate_runs_even_when_research_ledger_is_empty(monkeypatch):
    """零检索也过门控：用快照证据评估，可能触发定向补证。"""
    snapshot = _make_valid_snapshot()
    empty_ledger = EvidenceLedger(snapshot.captured_at)
    base_trace = _make_valid_trace()
    calls: list[object] = []

    _enable_gate(monkeypatch)
    _stub_research_trace(monkeypatch, empty_ledger, base_trace)

    async def fake_loop(trace, ledger_, **kwargs):
        calls.append(ledger_)
        return GapLoopOutcome(
            trace=base_trace,
            ledger=ledger_,
            report=SimpleNamespace(passed=True),
            rounds=0,
        )

    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert len(calls) == 1
    assert calls[0] is empty_ledger
    assert out_trace is base_trace
    assert out_ledger is empty_ledger


@pytest.mark.asyncio
async def test_gap_round_includes_budget_and_snapshot_context(monkeypatch):
    """补证轮不能只给缺口块：必须带预算提示 + 冻结快照事实（只读）。"""
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with_entry(snapshot)
    base_trace = _make_valid_trace()
    captured: dict[str, object] = {}

    _enable_gate(monkeypatch)

    async def fake_research(llm, snapshot_, **kwargs):
        if kwargs.get("human_content") is not None:
            captured["human_content"] = kwargs["human_content"]
        return "研究小结", ledger

    async def fake_validated(llm, messages, snapshot_, **kwargs):
        return base_trace

    async def fake_loop(trace, ledger_, *, research_round, **kwargs):
        await research_round("缺口块", ledger_)
        return GapLoopOutcome(
            trace=base_trace,
            ledger=ledger_,
            report=SimpleNamespace(passed=True),
            rounds=1,
        )

    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)
    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    await review_module._generate_trace_entry_inner(None, snapshot)

    human = str(captured["human_content"])
    assert "【本轮预算】" in human
    assert "【冻结快照事实（只读）】" in human
    assert "NEWS_001" in human
    assert "缺口块" in human


@pytest.mark.asyncio
async def test_gate_skips_insufficient_trace(monkeypatch):
    """insufficient/not_applicable 是非因果结论，门控不得跑空检索。"""
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with_entry(snapshot)
    insufficient_trace = _make_valid_trace().model_copy(
        update={
            "attribution_status": "insufficient",
            "primary_chain_id": None,
            "alternative_chain_id": None,
        }
    )
    calls: list[object] = []

    _enable_gate(monkeypatch)
    _stub_research_trace(monkeypatch, ledger, insufficient_trace)

    async def fake_loop(*args, **kwargs):  # noqa: ANN002, ANN003
        calls.append((args, kwargs))
        raise AssertionError("gate 不应在 insufficient trace 上运行")

    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert calls == []
    assert out_trace is insufficient_trace
    assert out_ledger is ledger


@pytest.mark.asyncio
async def test_gate_skips_trace_without_live_candidates(monkeypatch):
    """没有 supported/weak 候选 = 没有可补证对象，门控必须跳过。"""
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with_entry(snapshot)
    base_trace = _make_valid_trace()
    no_live_trace = base_trace.model_copy(
        update={
            "attribution_status": "hypothesis",
            "primary_chain_id": None,
            "alternative_chain_id": None,
            "candidates": [
                candidate.model_copy(update={"status": "rejected"})
                for candidate in base_trace.candidates
            ],
        }
    )
    calls: list[object] = []

    _enable_gate(monkeypatch)
    _stub_research_trace(monkeypatch, ledger, no_live_trace)

    async def fake_loop(*args, **kwargs):  # noqa: ANN002, ANN003
        calls.append((args, kwargs))
        raise AssertionError("gate 不应在没有 live 候选时运行")

    monkeypatch.setattr(
        "aistock_agent.research.gap_loop.run_gap_search_loop", fake_loop
    )

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert calls == []
    assert out_trace is no_live_trace
    assert out_ledger is ledger

