"""P0-RK-06：影子模式跑研究但输出仍走基础单次链。"""

from datetime import UTC, datetime

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.on_demand_search import EvidenceLedger, SearchItem
from aistock_agent.research.token_meter import (
    TokenMeter,
    activate,
    current_meter,
    deactivate,
)
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


@pytest.mark.asyncio
async def test_shadow_runs_research_but_uses_base_synthesis(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC))
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        raw_text="降准落地（2026-07-17）\n正文\n来源: https://example.com/a",
    )
    captured_messages = []

    async def fake_research(llm, snapshot, **kwargs):  # noqa: ARG001
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ARG001
        captured_messages.append(list(messages))
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(None, snapshot)

    assert out_trace is trace
    assert out_ledger is ledger
    # 影子模式只发 system+human 两条消息，不拼接研究小结
    assert len(captured_messages) == 1
    assert len(captured_messages[0]) == 2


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


def test_shadow_ledger_not_used_as_enhancement_sources(monkeypatch):
    """影子账本只审计，不进增强链；只有 A2 完整开启才允许作为证据源。"""
    ledger = _ledger_with_one_evidence()

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    assert review_module._enhancement_search_sources(ledger) is None
    assert review_module._enhancement_search_sources(None) is None

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    sources = review_module._enhancement_search_sources(ledger)
    assert sources is not None
    assert set(sources) == {"SEARCH_01_01"}


@pytest.mark.asyncio
async def test_shadow_returns_empty_ledger_without_changing_output(monkeypatch):
    """影子下研究零检索：仍回传空账本供审计，但输出仍是 base synthesis。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    empty_ledger = EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC))
    captured_messages = []

    async def fake_research(llm, snapshot, **kwargs):  # noqa: ARG001
        return "本轮无需检索", empty_ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ARG001
        captured_messages.append(list(messages))
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(None, snapshot)

    assert out_trace is trace
    assert out_ledger is empty_ledger
    assert not out_ledger.entries
    assert len(captured_messages) == 1
    assert len(captured_messages[0]) == 2


def test_review_research_shadow_defaults_false():
    """影子模式默认关：默认部署仍与改造前完全一致。"""
    assert settings.review_research_shadow is False


@pytest.mark.asyncio
async def test_a2_takes_priority_over_shadow(monkeypatch):
    """A2 完整开关优先：两开关同开时走汇总裁决，而不是影子基础链。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    captured_messages = []

    async def fake_research(llm, snapshot, **kwargs):  # noqa: ARG001
        return "研究小结：降准已确认", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ARG001
        captured_messages.append(list(messages))
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(None, snapshot)

    assert out_trace is trace
    assert out_ledger is ledger
    # base system+human + 研究小结/账本 → A2 汇总裁决，而非影子基础链
    assert len(captured_messages) == 1
    assert len(captured_messages[0]) == 3


@pytest.mark.asyncio
async def test_shadow_research_uses_isolated_token_meter(monkeypatch):
    """影子研究必须记到独立 review_shadow meter，不挤占 base review_generate 预算。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = _ledger_with_one_evidence()
    captured: dict[str, object] = {}

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ARG001
        meter = current_meter()
        captured["name"] = meter.name if meter is not None else None
        captured["budget"] = meter.budget if meter is not None else None
        return "研究小结", ledger

    async def fake_generate(llm, messages, snapshot_, **kwargs):  # noqa: ARG001
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_shadow_token_budget", 12345)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_generate)

    parent = TokenMeter(name="review_generate", budget=1000)
    activate(parent)
    try:
        out_trace, out_ledger = await review_module._generate_trace_entry_inner(
            None, snapshot
        )
        # 影子研究结束后必须恢复父 meter，后续 base synthesis 仍记在父账本上。
        assert current_meter() is parent
    finally:
        deactivate()

    # 影子研究不是「只记账」：预算必须来自 REVIEW_SHADOW_TOKEN_BUDGET，
    # 否则双链同跑时成本不可控（A2 影子观察期事故）。
    assert captured == {"name": "review_shadow", "budget": 12345}
    assert out_trace is trace
    assert out_ledger is ledger
