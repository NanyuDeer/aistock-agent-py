"""T06：midday_broadcast 1 档-A（DualLayerScript 契约 + 影子 + 回放）。

失败预期（实现前）：
- 无 ``midday_broadcast_dual_layer`` 构建器，run() 不产出契约；
- 无 manifest / capability，影子不归档；
- 无 adapter / _build_state 分支 / midday 切片读取，flag_gate 返回 replay_unsupported。
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.workers import midday_broadcast as mb
from aistock_agent.agents.workers import midday_broadcast_dual_layer as builder
from aistock_agent.config import settings
from aistock_agent.iterate import replay_layer
from aistock_agent.iterate.adapters import get_adapter
from aistock_agent.iterate.replay_layer import (
    apply_replay_patches,
    remove_replay_patches,
)
from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS, _build_state
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope

_DATE = "2026-12-01"
_DIALOGUE = [
    {"role": "host", "content": "午间收盘了。"},
    {"role": "analyst", "content": "沪指收涨，量能温和。"},
]
_DIALOGUE_TEXT = json.dumps(_DIALOGUE, ensure_ascii=False)


def _midday_report(*, judgment_id: str | None = f"midday:{_DATE}") -> dict[str, object]:
    lineage = (
        {"judgment_id": judgment_id, "profile": "midday", "trade_date": _DATE}
        if judgment_id
        else None
    )
    return {
        "id": 1,
        "report_type": "midday",
        "report_date": _DATE,
        "content": {
            "schema_version": "2.1",
            "display_report": {"details": "午间收盘，指数分化。"},
            "podcast_brief": "午间两市分化。",
            "midday_judgment": {"lineage": lineage} if lineage else {},
        },
    }


def _set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "briefing_contract_mode", mode)


# ---- 契约构建器 ----


def test_builder_ok_and_parent() -> None:
    artifact = builder.build_midday_dual_layer(
        dialogue_text=_DIALOGUE_TEXT,
        dialogue=_DIALOGUE,
        midday_report=_midday_report(),
        audio_path="/api/agent/audio/midday-2026-12-01.mp3",
        report_date=_DATE,
        run_id="midday_broadcast:2026-12-01:abc",
    )
    assert artifact.profile == "midday_broadcast"
    assert artifact.artifact_id == f"DualLayerScript:{_DATE}:mid"
    assert artifact.status == "ok"
    assert artifact.parent_judgment_ids == [f"midday:{_DATE}"]
    assert artifact.parent_status == "ok"
    assert artifact.relation == "explain"
    assert artifact.audio_path


def test_builder_partial_when_audio_missing() -> None:
    artifact = builder.build_midday_dual_layer(
        dialogue_text=_DIALOGUE_TEXT,
        dialogue=_DIALOGUE,
        midday_report=_midday_report(),
        audio_path=None,
        report_date=_DATE,
        run_id="midday_broadcast:2026-12-01:abc",
    )
    assert artifact.status == "partial"
    assert artifact.audio_path is None


def test_builder_parent_missing_without_judgment_id() -> None:
    artifact = builder.build_midday_dual_layer(
        dialogue_text=_DIALOGUE_TEXT,
        dialogue=_DIALOGUE,
        midday_report=_midday_report(judgment_id=None),
        audio_path="/a.mp3",
        report_date=_DATE,
        run_id="midday_broadcast:2026-12-01:abc",
    )
    assert artifact.parent_judgment_ids == []
    assert artifact.parent_status == "parent_missing"
    assert artifact.relation is None


def test_builder_insufficient_without_material() -> None:
    artifact = builder.build_midday_dual_layer(
        dialogue_text="",
        dialogue=[],
        midday_report=None,
        audio_path=None,
        report_date=_DATE,
        run_id="midday_broadcast:2026-12-01:abc",
    )
    assert artifact.status == "insufficient"


# ---- run() 影子 ----


def _fake_llm() -> Mock:
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content=_DIALOGUE_TEXT))
    return model


@pytest.mark.asyncio
async def test_run_archives_shadow_in_shadow_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_mode(monkeypatch, "shadow")
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(mb, "is_trading_day", return_value=True),
        patch.object(
            mb.node_api, "get_analysis_report", AsyncMock(return_value=_midday_report())
        ),
        patch.object(mb, "get_deep_think", return_value=_fake_llm()),
        patch.object(
            mb.node_api,
            "post",
            AsyncMock(return_value={"audio_path": "/a.mp3"}),
        ),
        patch.object(mb, "write_run_archive", writer),
    ):
        result = await mb.run({"report_date": _DATE})

    assert result["midday_broadcast"]["generated"] is True
    structured = result.get("structured")
    assert isinstance(structured, dict)
    assert structured["artifact_id"] == f"DualLayerScript:{_DATE}:mid"
    writer.assert_called_once()
    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.feature_id == "midday_broadcast"
    assert envelope.slot == "mid"
    assert envelope.profile == "midday_broadcast"
    assert envelope.candidate.content_type == "dual_layer"
    assert envelope.candidate.status == "valid"


@pytest.mark.asyncio
async def test_run_skips_shadow_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_mode(monkeypatch, "off")
    writer = MagicMock()
    with (
        patch.object(mb, "is_trading_day", return_value=True),
        patch.object(
            mb.node_api, "get_analysis_report", AsyncMock(return_value=_midday_report())
        ),
        patch.object(mb, "get_deep_think", return_value=_fake_llm()),
        patch.object(
            mb.node_api,
            "post",
            AsyncMock(return_value={"audio_path": "/a.mp3"}),
        ),
        patch.object(mb, "write_run_archive", writer),
    ):
        await mb.run({"report_date": _DATE})

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_run_replay_skips_audio_post_and_keeps_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回放态不合成音频（不触网），但仍产出可评分的 DualLayerScript。"""
    _set_mode(monkeypatch, "off")
    with (
        patch.object(mb, "is_replay_mode", return_value=True),
        patch.object(mb, "is_trading_day", return_value=True),
        patch.object(
            mb.node_api, "get_analysis_report", AsyncMock(return_value=_midday_report())
        ),
        patch.object(mb, "get_deep_think", return_value=_fake_llm()),
        patch.object(mb.node_api, "post", AsyncMock()) as post_spy,
    ):
        result = await mb.run({"report_date": _DATE})

    post_spy.assert_not_awaited()
    structured = result.get("structured")
    assert isinstance(structured, dict)
    assert structured["status"] == "partial"
    assert structured["audio_path"] is None


# ---- 回放三件套 ----


def test_adapter_registered_for_replay() -> None:
    adapter = get_adapter("midday_broadcast")
    assert adapter.module_path == "aistock_agent.agents.workers.midday_broadcast"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "dual_layer"
    assert adapter.case_sources == ()


def test_build_state_not_event_fallback() -> None:
    case = {
        "case_id": f"case_{_DATE}_midday_broadcast",
        "agent_id": "midday_broadcast",
        "window_before": {"market_snapshot": {"trade_date": _DATE}},
    }
    assert _build_state("midday_broadcast", case) == {"report_date": _DATE}
    assert "midday_broadcast" in REPLAY_READY_AGENTS


@pytest.mark.asyncio
async def test_midday_report_slice_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {
        "midday_report": {
            "report_type": "midday",
            "report_date": _DATE,
            "content": {"display_report": {"details": "午间收盘"}},
        }
    }
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    apply_replay_patches(get_adapter("review"))
    try:
        from aistock_agent.tools.data.data_client import NodeApiClient, node_api

        with patch.object(
            NodeApiClient,
            "_request",
            new=AsyncMock(side_effect=AssertionError("回放不应触网")),
        ) as request_spy:
            assert await node_api.get_analysis_report("midday", _DATE) == snapshot[
                "midday_report"
            ]
            assert await node_api.get_analysis_report("midday", "2026-11-30") is None
            request_spy.assert_not_called()
    finally:
        remove_replay_patches()


@pytest.mark.asyncio
async def test_write_run_archive_isolated_in_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {"market_snapshot": {"trade_date": _DATE}}
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    with patch.object(mb, "write_run_archive", return_value=None) as writer_spy:
        apply_replay_patches(get_adapter("review"))
        try:
            assert (
                mb.write_run_archive(
                    profile="midday_broadcast",
                    run_id="r",
                    report_date=_DATE,
                    payload={},
                )
                is True
            )
            writer_spy.assert_not_called()
        finally:
            remove_replay_patches()
