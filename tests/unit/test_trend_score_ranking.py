"""T19：trend_score D1 标准包测试（契约适配 / 血缘 / capability / 影子 / 回放）。"""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.workers import trend_score
from aistock_agent.agents.workers.trend_score_ranking import (
    SLICE_FIELD,
    build_trend_score_ranking_artifact,
    freeze_trend_snapshot,
    parse_score_date,
    snapshot_is_valid,
)
from aistock_agent.iterate import replay_runner

_NOW = datetime(2026, 12, 3, 15, 30, tzinfo=UTC)

_ROWS = [
    {
        "symbol": "300750",
        "name": "宁德时代",
        "industry": "电池",
        "score": 87.5,
        "label": "S",
        "expectedMultiple": "2.0",
        "scoreDate": "2026-12-03",
        "description": "4维度共振走强",
    },
    {
        "symbol": "002594",
        "name": "比亚迪",
        "industry": "整车",
        "score": 71.2,
        "label": "A",
        "expectedMultiple": "1.5",
        "scoreDate": "2026-12-03",
    },
]


def _dual_layer(valid: bool = True) -> dict[str, object] | None:
    if not valid:
        return {"schema_version": "2.0"}
    return {
        "schema_version": "2.0",
        "display_report": {
            "summary": "趋势评分摘要",
            "key_points": [{"topic": "T1", "content": "内容"}],
            "action_framework": {"position": "轻仓", "watch": ["W1"]},
            "risk_notes": ["R1"],
        },
        "podcast_brief": "口播稿",
    }


# ---------------------------------------------------------------- 契约适配


def test_manifest_declares_ranking_contract_and_off_default() -> None:
    m = load_manifest("trend_score")
    assert m.contracts.output == "RankingArtifact.v1"
    assert m.contracts.judgment_profile == "trend_score"
    assert m.capabilities["interactive_analysis"] == "INTERACTIVE_ANALYSIS_MODE"
    assert m.rollout.mode_flag == "INTERACTIVE_ANALYSIS_MODE"
    assert m.research_kernel == "none"


def test_build_artifact_maps_rows_deterministically() -> None:
    artifact = build_trend_score_ranking_artifact(
        payload=_ROWS,
        dual_layer_content=_dual_layer(),
        report_date="2026-12-03",
        run_started_at=_NOW,
        run_id="r1",
    )
    assert artifact is not None
    # §5.7 规范 ID：artifact_id=scorecard_trend:<date>，judgment_id=trend_score:<date>
    assert artifact.artifact_id == "scorecard_trend:2026-12-03"
    assert artifact.judgment_id == "trend_score:2026-12-03"
    assert artifact.profile == "trend_score"
    assert artifact.status == "ok"
    # rank 按 payload 顺序（score 降序），不重排
    assert [item.rank for item in artifact.items] == [1, 2]
    assert artifact.items[0].symbol == "300750"
    assert artifact.items[0].score == pytest.approx(87.5)
    assert artifact.items[0].reason == "4维度共振走强"
    # 无 description 的第二行：用 payload 事实拼确定性理由
    assert "评级 A" in artifact.items[1].reason
    # as_of 取评分日（PIT 边界），不是运行时刻
    assert artifact.as_of.year == 2026 and artifact.as_of.month == 12
    assert artifact.data_cutoff == artifact.as_of
    # 默认无父一律空 + ok（不伪造 parent_missing）
    assert artifact.parent_judgment_ids == []
    assert artifact.parent_status == "ok"
    assert artifact.relation is None


def test_build_artifact_empty_payload_returns_none() -> None:
    assert (
        build_trend_score_ranking_artifact(
            payload=[],
            dual_layer_content=_dual_layer(),
            report_date="2026-12-03",
            run_started_at=_NOW,
            run_id="r1",
        )
        is None
    )
    # 结构异常（dict/None）同样按无可用条目处理，绝不伪造空榜单
    assert (
        build_trend_score_ranking_artifact(
            payload={"items": _ROWS},
            dual_layer_content=_dual_layer(),
            report_date="2026-12-03",
            run_started_at=_NOW,
            run_id="r1",
        )
        is None
    )


def test_build_artifact_missing_fields_degrades_not_fabricates() -> None:
    rows = [
        {"symbol": "600519", "scoreDate": "2026-12-03"},  # 无 name/score/description
        {"name": "缺symbol"},  # 无 symbol 的行丢弃
    ]
    artifact = build_trend_score_ranking_artifact(
        payload=rows,
        dual_layer_content=None,
        report_date="2026-12-03",
        run_started_at=_NOW,
        run_id="r1",
    )
    assert artifact is not None
    assert len(artifact.items) == 1
    assert artifact.items[0].name == "600519"  # 名称缺失回退代码，不编造
    assert artifact.items[0].score is None
    assert artifact.status == "partial"  # 旧链内容缺失 → partial


def test_build_artifact_degraded_dual_layer_is_partial() -> None:
    artifact = build_trend_score_ranking_artifact(
        payload=_ROWS,
        dual_layer_content=_dual_layer(valid=False),
        report_date="2026-12-03",
        run_started_at=_NOW,
        run_id="r1",
        dual_layer_degraded=True,
    )
    assert artifact is not None
    assert artifact.status == "partial"


def test_parse_score_date_and_snapshot_validation() -> None:
    parsed = parse_score_date("2026-12-03")
    assert parsed is not None and parsed.hour == 0
    assert parse_score_date("bad-date") is None
    assert parse_score_date(None) is None

    snapshot = freeze_trend_snapshot(_ROWS, _NOW)
    assert snapshot_is_valid(snapshot)
    assert snapshot["total"] == 2
    # 衍生字段不进切片（industry/dimScores 剔除，防膨胀）
    assert "industry" not in snapshot["items"][0]
    assert not snapshot_is_valid({"as_of": "x", "items": [], "total": 5})


# ---------------------------------------------------------------- 血缘（§5.8）


def test_attach_lineage_writes_copy_not_original() -> None:
    content = _dual_layer()
    assert content is not None
    persisted = trend_score._attach_trend_score_lineage(content, "2026-12-03", "ok")
    assert persisted["judgment_id"] == "trend_score:2026-12-03"
    assert persisted["artifact_id"] == "scorecard_trend:2026-12-03"
    assert persisted["parent_judgment_ids"] == []
    assert persisted["parent_status"] == "ok"
    assert persisted["relation"] is None
    # 原对象（影子 baseline / final_response 来源）不被改写
    assert "judgment_id" not in content


@pytest.mark.asyncio
async def test_persisted_report_carries_lineage() -> None:
    captured: dict[str, object] = {}

    async def fake_save(**kwargs: object) -> None:
        captured.update(kwargs)

    with (
        patch.object(trend_score, "is_replay_mode", return_value=False),
        patch.object(trend_score.settings, "interactive_analysis_mode", "off"),
        patch.object(
            trend_score.node_api, "get_list", new_callable=AsyncMock, return_value=_ROWS
        ),
        patch.object(trend_score, "get_deep_think"),
        patch.object(trend_score, "create_react_agent") as agent,
        patch.object(trend_score, "extract_final_ai_response", return_value="报告"),
        patch.object(trend_score, "_archive_trend_score"),
        patch.object(trend_score.node_api, "save_analysis_report", new=fake_save),
        patch.object(trend_score, "parse_dual_layer_response", return_value=_dual_layer()),
        patch.object(trend_score, "is_dual_layer_valid", return_value=True),
    ):
        agent.return_value.ainvoke = AsyncMock(return_value={"messages": []})
        await trend_score.run({"trigger_source": "scheduler", "report_date": "2026-12-03"})

    assert captured["report_type"] == "trend_score"
    content = captured["content"]
    assert isinstance(content, dict)
    assert content["judgment_id"] == "trend_score:2026-12-03"


# ---------------------------------------------------------------- capability / 影子


def test_capability_fail_closed_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "bogus")
    assert trend_score._interactive_analysis_mode() == "off"
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "shadow")
    assert trend_score._interactive_analysis_mode() == "shadow"


@pytest.mark.asyncio
async def test_shadow_off_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "off")
    with patch.object(trend_score, "write_run_archive") as archive:
        await trend_score._maybe_archive_trend_score_shadow(
            final_response="x",
            dual_layer_content=_dual_layer(),
            report_date="2026-12-03",
        )
    archive.assert_not_called()


@pytest.mark.asyncio
async def test_shadow_mode_archives_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "shadow")
    with (
        patch.object(
            trend_score.node_api, "get_list", new_callable=AsyncMock, return_value=_ROWS
        ),
        patch.object(trend_score, "write_run_archive") as archive,
    ):
        await trend_score._maybe_archive_trend_score_shadow(
            final_response="报告",
            dual_layer_content=_dual_layer(),
            report_date="2026-12-03",
        )
    archive.assert_called_once()
    kwargs = archive.call_args.kwargs
    assert kwargs["profile"] == "trend_score"
    payload = kwargs["payload"]
    assert payload["feature_id"] == "trend_score"
    assert payload["candidate"]["content"]["artifact_id"] == "scorecard_trend:2026-12-03"
    assert payload["baseline"]["content_type"] == "dual_layer"


@pytest.mark.asyncio
async def test_shadow_failure_never_blocks_main_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    """取数失败仍归档降级证据（candidate=insufficient）；写档异常只告警不上抛。"""
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "shadow")
    with (
        patch.object(
            trend_score.node_api,
            "get_list",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
        patch.object(
            trend_score, "write_run_archive", side_effect=RuntimeError("disk")
        ) as archive,
    ):
        # 不抛异常即通过：主流程绝不被影子失败阻断
        await trend_score._maybe_archive_trend_score_shadow(
            final_response="x",
            dual_layer_content=None,
            report_date="2026-12-03",
        )
    # 已尝试归档（降级证据），写档异常被吞掉
    archive.assert_called_once()
    assert archive.call_args.kwargs["payload"]["candidate"]["status"] == "insufficient"


# ---------------------------------------------------------------- 回放三件套


def test_adapter_registered_with_ranking_kind() -> None:
    from aistock_agent.iterate.adapters import get_adapter

    adapter = get_adapter("trend_score")
    assert adapter is not None
    assert adapter.ground_truth_kind == "ranking"
    assert adapter.case_sources == ()
    assert "trend_score" in replay_runner.REPLAY_READY_AGENTS


def test_build_state_from_case_slice_date() -> None:
    case = {
        "event_time": "2026-12-03T15:00:00+08:00",
        "window_before": {
            "market_snapshot": {"trade_date": "2026-12-03"},
            SLICE_FIELD: freeze_trend_snapshot(_ROWS, _NOW),
        },
    }
    state = replay_runner._build_state("trend_score", case)
    assert state["report_date"] == "2026-12-03"
    assert state["trigger_source"] == "manual"


@pytest.mark.asyncio
async def test_replay_reads_slice_without_llm_or_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """回放只读切片：不跑 LLM、不落库、不写影子（flag 开 shadow 也一样）。

    node_api.get_list 模拟 replay_layer 切片读取的返回（隔离行为本身由
    test_replay_layer_reader_serves_trend_slice_only 覆盖）。
    """
    monkeypatch.setenv("REPLAY_CASE_ID", "case_trend_score_test")
    monkeypatch.setattr(trend_score.settings, "interactive_analysis_mode", "shadow")
    case = {
        "event_time": "2026-12-03T15:00:00+08:00",
        "window_before": {
            "market_snapshot": {"trade_date": "2026-12-03"},
            SLICE_FIELD: freeze_trend_snapshot(_ROWS, _NOW),
        },
    }
    with (
        patch.object(replay_runner, "_load_case", return_value=case),
        patch.object(replay_runner, "apply_replay_patches"),
        patch.object(
            trend_score.node_api, "get_list", new_callable=AsyncMock, return_value=_ROWS
        ) as get_list,
        patch.object(trend_score, "get_deep_think") as model,
        patch.object(
            trend_score.node_api, "save_analysis_report", new_callable=AsyncMock
        ) as save,
        patch.object(trend_score, "write_run_archive") as archive,
    ):
        result = await replay_runner.run_once("trend_score", "case_trend_score_test", "shadow")
    model.assert_not_called()
    save.assert_not_called()
    archive.assert_not_called()
    # 回放路径只允许一次榜单读取（切片），且不得走 scheduler 预检之外的实时链路
    assert get_list.await_count == 1
    structured = result["structured"]
    assert structured["artifact_id"] == "scorecard_trend:2026-12-03"
    assert [item["symbol"] for item in structured["items"]] == ["300750", "002594"]


@pytest.mark.asyncio
async def test_replay_without_slice_returns_insufficient(monkeypatch: pytest.MonkeyPatch) -> None:
    """切片缺失 → structured=insufficient（fail-closed，绝不回退实时数据）。"""
    monkeypatch.setenv("REPLAY_CASE_ID", "case_trend_score_missing")
    case = {
        "event_time": "2026-12-03T15:00:00+08:00",
        "window_before": {"market_snapshot": {"trade_date": "2026-12-03"}},
    }
    with (
        patch.object(replay_runner, "_load_case", return_value=case),
        patch.object(replay_runner, "apply_replay_patches"),
    ):
        result = await replay_runner.run_once("trend_score", "case_trend_score_missing", "off")
    assert result["structured"] == {"status": "insufficient"}


def test_replay_layer_reader_serves_trend_slice_only() -> None:
    """node_read 隔离：trend/top 命中切片 items；缺失/结构非法一律 None。"""
    import asyncio

    from aistock_agent.iterate.replay_layer import _make_service_node_reader

    reader = _make_service_node_reader({SLICE_FIELD: freeze_trend_snapshot(_ROWS, _NOW)})
    got = asyncio.run(reader(None, "/internal/trend/top?limit=50"))
    assert isinstance(got, list) and got[0]["symbol"] == "300750"

    empty = _make_service_node_reader({})
    assert asyncio.run(empty(None, "/internal/trend/top")) is None

    broken = _make_service_node_reader({SLICE_FIELD: {"items": "bad"}})
    assert asyncio.run(broken(None, "/internal/trend/top")) is None


def test_manifest_file_present_and_parsable() -> None:
    path = (
        Path(trend_score.__file__).parent / "trend_score.manifest.yaml"
    )
    assert path.exists()
    assert "RankingArtifact.v1" in path.read_text(encoding="utf-8")
    # json 可序列化性护栏：切片快照直接进 JSON 归档
    json.dumps(freeze_trend_snapshot(_ROWS, _NOW))
