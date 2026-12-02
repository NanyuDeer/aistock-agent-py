"""T07：sector 1 档（ReportArtifact 契约 + 影子 + 回放 + 确定性评分）。

失败预期（实现前）：
- 无 sector_report_artifact 构建器，run() 不产出契约；
- 无 manifest / capability，影子不归档；
- 无 adapter / _build_state 分支，flag_gate 返回 replay_unsupported；
- flag_gate 无 report 评分器。
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from aistock_agent.agents.workers import sector as worker
from aistock_agent.agents.workers.sector_report_artifact import (
    build_sector_report_artifact,
)
from aistock_agent.config import settings
from aistock_agent.iterate import replay_layer
from aistock_agent.iterate.adapters import get_adapter
from aistock_agent.iterate.artifact_scorers import evaluate_report
from aistock_agent.iterate.replay_layer import (
    apply_replay_patches,
    remove_replay_patches,
)
from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS, _build_state
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope

_DATE = "2026-12-01"
_TAG = "BK0475"


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "interactive_analysis_mode", mode)


# ---- 契约构建器 ----


def test_builder_ok_with_tool_evidence() -> None:
    artifact = build_sector_report_artifact(
        final_response="## 结论\n白酒板块领涨。\n\n## 资金\n主力资金净流入。",
        tag_code=_TAG,
        report_date=_DATE,
        run_id="sector:2026-12-01:abc",
        messages=[
            ToolMessage(
                content="龙头股：贵州茅台", name="get_leader_stocks", tool_call_id="t1"
            ),
            ToolMessage(
                content="主力净流入 12 亿", name="get_capital_flow", tool_call_id="t2"
            ),
        ],
    )
    assert artifact.profile == "sector"
    assert artifact.judgment_id == f"sector:{_DATE}:{_TAG}"
    assert artifact.status == "ok"
    assert len(artifact.evidence_ids) == 2
    assert artifact.evidence_ids[0].startswith("tool:get_leader_stocks:")
    assert artifact.title == "结论"
    assert [section.heading for section in artifact.sections] == ["结论", "资金"]
    assert artifact.sections[0].evidence_ids == artifact.evidence_ids


def test_builder_partial_without_tool_evidence() -> None:
    artifact = build_sector_report_artifact(
        final_response="白酒板块领涨。",
        tag_code=_TAG,
        report_date=_DATE,
        run_id="r",
        messages=[AIMessage(content="白酒板块领涨。")],
    )
    assert artifact.status == "partial"
    assert artifact.evidence_ids == []
    assert artifact.sections[0].heading == "分析结论"


def test_builder_insufficient_on_degraded_text() -> None:
    artifact = build_sector_report_artifact(
        final_response="板块分析暂时不可用，请稍后重试",
        tag_code=_TAG,
        report_date=_DATE,
        run_id="r",
    )
    assert artifact.status == "insufficient"
    assert artifact.confidence == "low"
    assert artifact.summary


# ---- run() 影子 ----


def _mock_agent(messages: list[object]) -> MagicMock:
    agent = MagicMock()
    agent.ainvoke = AsyncMock(return_value={"messages": messages})
    return agent


@pytest.mark.asyncio
async def test_run_archives_shadow_in_shadow_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "shadow")
    messages = [
        ToolMessage(
            content="龙头股：贵州茅台", name="get_leader_stocks", tool_call_id="t1"
        ),
        AIMessage(content="## 结论\n白酒板块领涨。"),
    ]
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(worker, "get_deep_think", return_value=MagicMock()),
        patch.object(worker, "get_tools", return_value=[]),
        patch.object(worker, "create_react_agent", return_value=_mock_agent(messages)),
        patch.object(worker, "write_run_archive", writer),
    ):
        result = await worker.run(
            {
                "messages": [HumanMessage(content="分析白酒板块")],
                "report_date": _DATE,
                "tag_code": _TAG,
            }
        )

    structured = result.get("structured")
    assert isinstance(structured, dict)
    assert structured["judgment_id"] == f"sector:{_DATE}:{_TAG}"
    writer.assert_called_once()
    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.feature_id == "sector"
    assert envelope.profile == "sector"
    assert envelope.baseline.content_type == "markdown"
    assert envelope.candidate.content_type == "markdown"
    assert envelope.candidate.status == "valid"
    assert "# 结论" in envelope.candidate.content


@pytest.mark.asyncio
async def test_run_skips_shadow_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "off")
    writer = MagicMock()
    with (
        patch.object(worker, "get_deep_think", return_value=MagicMock()),
        patch.object(worker, "get_tools", return_value=[]),
        patch.object(
            worker,
            "create_react_agent",
            return_value=_mock_agent([AIMessage(content="白酒领涨")]),
        ),
        patch.object(worker, "write_run_archive", writer),
    ):
        await worker.run(
            {"messages": [HumanMessage(content="分析白酒")], "report_date": _DATE}
        )

    writer.assert_not_called()


# ---- 确定性评分器 ----


def test_evaluate_report_keyword_coverage() -> None:
    score = evaluate_report(
        {
            "structured": {
                "summary": "白酒板块领涨，情绪修复。",
                "sections": [{"body": "主力资金净流入，龙头走强。"}],
            }
        },
        {"summary_keywords": ["白酒", "情绪"], "section_keywords": ["主力资金"]},
    )
    assert score == 1.0


def test_evaluate_report_without_ground_truth_is_zero() -> None:
    assert evaluate_report({"structured": {"summary": "x"}}, {}) == 0.0


# ---- 回放三件套 ----


def test_adapter_registered_for_replay() -> None:
    adapter = get_adapter("sector")
    assert adapter.module_path == "aistock_agent.agents.workers.sector"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "report"
    assert "sector_close_snapshot" in [s.provider for s in adapter.case_sources]
    assert "sector" in REPLAY_READY_AGENTS


def test_build_state_from_sector_case() -> None:
    case = {
        "case_id": f"case_{_DATE}_sector",
        "agent_id": "sector",
        "window_before": {"market_snapshot": {"trade_date": _DATE}},
        "meta": {"sector_row": {"name": "白酒", "ts_code": _TAG}},
    }
    state = _build_state("sector", case)
    assert state["report_date"] == _DATE
    assert state["tag_code"] == _TAG
    assert state["sector_name"] == "白酒"
    assert state["messages"][0]["content"] == "分析板块：白酒"


@pytest.mark.asyncio
async def test_sector_write_run_archive_isolated_in_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {"market_snapshot": {"trade_date": _DATE}}
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    with patch.object(worker, "write_run_archive", return_value=None) as writer_spy:
        apply_replay_patches(get_adapter("sector"))
        try:
            assert (
                worker.write_run_archive(
                    profile="sector",
                    run_id="r",
                    report_date=_DATE,
                    payload={},
                )
                is True
            )
            writer_spy.assert_not_called()
        finally:
            remove_replay_patches()
