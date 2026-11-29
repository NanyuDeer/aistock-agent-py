"""P0-RK-04：充分性门 → 定向补证 → 重裁决的纯编排。"""

from datetime import datetime

import pytest

from aistock_agent.research.contracts.research import ResearchGap
from aistock_agent.research.controller.sufficiency import SufficiencyReport, SufficiencyScores
from aistock_agent.research.gap_loop import MAX_GAP_ROUNDS, run_gap_search_loop

AS_OF = datetime.fromisoformat("2026-11-26T10:00:00+08:00")


def _report(*gaps: ResearchGap, passed: bool = False) -> SufficiencyReport:
    return SufficiencyReport(
        run_id="run-1",
        issue_id="review:2026-11-26",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        passed=passed,
        gaps=list(gaps),
        scores=SufficiencyScores(
            evidence_coverage=1.0, time_order=1.0, mechanism=1.0,
            magnitude=1.0, alternative=1.0, invalidator=1.0,
        ),
        unsupported_edge_ratio=0.0,
    )


def _gap(index: int = 0, *, materiality: str = "high") -> ResearchGap:
    return ResearchGap(
        gap_id=f"gap_missing_evidence_{index:03d}",
        run_id="run-1",
        issue_id="review:2026-11-26",
        gap_type="missing_evidence",
        description=f"missing_evidence:domestic_macro_policy:v{index + 1}",
        target_hypothesis_refs=[f"domestic_macro_policy:v{index + 1}"],
        materiality=materiality,  # type: ignore[arg-type]
        status="open",
    )


@pytest.mark.asyncio
async def test_runs_one_gap_round_then_passes():
    reports = [_report(_gap()), _report(passed=True)]
    calls: list[tuple[str, object]] = []

    async def research_round(block, ledger):
        calls.append(("research", block))
        return "补证小结", ledger

    async def synthesize(memo, ledger):
        calls.append(("synthesize", memo))
        return object()

    def evaluate(trace, ledger):
        return reports.pop(0)

    outcome = await run_gap_search_loop(
        trace=object(), ledger=object(), evaluate=evaluate,
        research_round=research_round, synthesize=synthesize, max_rounds=2,
    )

    assert outcome.rounds == 1
    assert [kind for kind, _ in calls] == ["research", "synthesize"]
    assert "missing_evidence" in calls[0][1]


@pytest.mark.asyncio
async def test_no_gap_means_no_search():
    async def research_round(block, ledger):
        raise AssertionError("should not search")

    async def synthesize(memo, ledger):
        raise AssertionError("should not synthesize")

    outcome = await run_gap_search_loop(
        trace=object(), ledger=object(),
        evaluate=lambda trace, ledger: _report(passed=True),
        research_round=research_round, synthesize=synthesize, max_rounds=2,
    )
    assert outcome.rounds == 0


@pytest.mark.asyncio
async def test_caps_gap_rounds_even_when_caller_asks_for_more():
    """轮次硬上限：max_rounds=5 也只是 2 轮（产品不变量）。"""
    calls: list[str] = []

    async def research_round(block, ledger):
        calls.append(block)
        return "补证小结", ledger

    async def synthesize(memo, ledger):
        return object()

    outcome = await run_gap_search_loop(
        trace=object(), ledger=object(),
        evaluate=lambda trace, ledger: _report(_gap()),
        research_round=research_round, synthesize=synthesize, max_rounds=5,
    )

    assert outcome.rounds == MAX_GAP_ROUNDS == 2
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_low_materiality_gap_does_not_search():
    """低重要性缺口不花检索预算。"""
    async def research_round(block, ledger):
        raise AssertionError("low materiality gap must not search")

    async def synthesize(memo, ledger):
        raise AssertionError("low materiality gap must not synthesize")

    outcome = await run_gap_search_loop(
        trace=object(), ledger=object(),
        evaluate=lambda trace, ledger: _report(_gap(materiality="low")),
        research_round=research_round, synthesize=synthesize, max_rounds=2,
    )

    assert outcome.rounds == 0


@pytest.mark.asyncio
async def test_renders_at_most_three_gaps_per_round():
    """一轮最多把 3 条缺口塞给模型（剩余缺口留到下一轮）。"""
    blocks: list[str] = []

    async def research_round(block, ledger):
        blocks.append(block)
        return "补证小结", ledger

    async def synthesize(memo, ledger):
        return object()

    gaps = [_gap(index) for index in range(5)]
    await run_gap_search_loop(
        trace=object(), ledger=object(),
        evaluate=lambda trace, ledger: _report(*gaps),
        research_round=research_round, synthesize=synthesize, max_rounds=1,
    )

    assert len(blocks) == 1
    assert blocks[0].count("- [") == 3
