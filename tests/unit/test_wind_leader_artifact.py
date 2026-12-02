"""WIND-01：wind_leader 1 档-A 契约影子（先失败测试）。

覆盖：
- ``build_wind_leader_ranking_artifact`` 的确定性映射/排序/降级语义；
- worker 影子归档：off 不写、shadow 写 ``ShadowComparisonEnvelope(content_type=json)``、
  数据缺失/异常时候选标 ``insufficient``、归档失败不打断主流程；
- run() 旧链输出逐字段不变；
- manifest 声明 ``interactive_analysis`` capability。
"""

import importlib
import json
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.workers import wind_leader as wind_leader_module
from aistock_agent.agents.workers.wind_leader_ranking import (
    build_wind_leader_ranking_artifact,
)
from aistock_agent.config import settings
from aistock_agent.iterate.artifact_scorers import evaluate_ranking
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope
from aistock_agent.research.relation_selector import JudgmentSnapshot

REPORT_DATE = "2026-12-01"
SH = ZoneInfo("Asia/Shanghai")
RUN_STARTED = datetime(2026, 12, 1, 9, 0, tzinfo=SH)


@pytest.fixture(autouse=True)
def _clear_replay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认按非回放运行；回放用例自行 setenv。"""
    monkeypatch.delenv("REPLAY_CASE_ID", raising=False)
    monkeypatch.delenv("REPLAY_AGENT", raising=False)


def _payload() -> dict[str, object]:
    """对齐 Node getAnalysis 输出的风口数据（含缺失 reason 的板块）。"""
    return {
        "update_time": "2026-12-01 09:05",
        "hot_sectors": [
            {
                "code": "885001",
                "name": "半导体",
                "cycle": "long",
                "today_change": 2.0,
                "score": 90,
                "freq20": 3,
                "leading_stock": "中芯国际",
                "ai_analysis": {},
            },
            {
                "code": "885525",
                "name": "白酒",
                "cycle": "short",
                "today_change": 1.2,
                "score": 90,
                "freq20": 9,
                "leading_stock": "贵州茅台",
                "ai_analysis": {"short_reason": "旺季提价"},
            },
            {
                "code": "885002",
                "name": "光伏",
                "cycle": "long",
                "today_change": 3.1,
                "score": 95,
                "freq20": 1,
                "leading_stock": "隆基绿能",
                "ai_analysis": {"long_reason": "政策催化"},
            },
        ],
    }


def _dual_layer() -> dict[str, object]:
    return {
        "display_report": {
            "summary": "光伏领跑，白酒短线活跃。",
            "details": "## 风口概览\n- 光伏最强",
            "stocks": ["600000"],
            "risks": ["高位波动"],
        },
        "podcast_brief": "今日风口集中在光伏。",
        "schema_version": "2.0",
    }


# ── adapter：纯函数映射 ───────────────────────────────────────


def test_build_artifact_returns_none_for_empty_payload() -> None:
    """无风口数据 → 不造 artifact（避免伪造成榜单）。"""
    assert (
        build_wind_leader_ranking_artifact(
            payload={"hot_sectors": []},
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
            run_started_at=RUN_STARTED,
            run_id="wind_leader:2026-12-01:deadbeef",
        )
        is None
    )
    assert (
        build_wind_leader_ranking_artifact(
            payload=None,
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
            run_started_at=RUN_STARTED,
            run_id="wind_leader:2026-12-01:deadbeef",
        )
        is None
    )


def test_build_artifact_maps_and_sorts_items() -> None:
    """items 按 score→freq20→code 排序，rank 连续，外层字段齐全。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
    )

    assert artifact is not None
    assert [item.name for item in artifact.items] == ["光伏", "白酒", "半导体"]
    assert [item.rank for item in artifact.items] == [1, 2, 3]
    assert artifact.items[0].reason == "政策催化"
    assert artifact.items[1].reason == "旺季提价"
    # 缺失 ai 理由时用 payload 事实拼确定性说明，不留空（契约要求 reason 非空）
    assert artifact.items[2].reason

    assert artifact.profile == "wind_leader"
    assert artifact.report_date == date(2026, 12, 1)
    assert artifact.artifact_id == "ranking_wind_leader:2026-12-01"
    assert artifact.judgment_id == "wind_leader:2026-12-01"
    assert artifact.run_id == "wind_leader:2026-12-01:deadbeef"
    assert artifact.method == "wind_leaders_payload"
    assert artifact.match_source == "crawler"
    assert artifact.status == "ok"
    assert artifact.confidence == "medium"
    assert artifact.render_targets == ["list", "card"]
    assert artifact.evidence_ids == []
    assert artifact.as_of == datetime(2026, 12, 1, 9, 5, tzinfo=SH)
    assert artifact.data_cutoff == artifact.as_of
    assert artifact.items[0].source == "internal/wind-leaders"
    assert artifact.items[0].as_of == artifact.as_of


def test_build_artifact_partial_when_dual_layer_invalid() -> None:
    """旧链结构无效（repair 失败降级）→ 状态 partial、置信 low。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content={
            "display_report": {"summary": "", "details": "原始文本"},
            "podcast_brief": "",
            "schema_version": "2.0",
        },
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
    )

    assert artifact is not None
    assert artifact.status == "partial"
    assert artifact.confidence == "low"


def test_build_artifact_partial_when_update_time_missing() -> None:
    """缺 update_time 时不猜数据时点：as_of 退回运行时刻并降级 partial。"""
    payload = _payload()
    payload.pop("update_time")
    artifact = build_wind_leader_ranking_artifact(
        payload=payload,
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
    )

    assert artifact is not None
    assert artifact.status == "partial"
    assert artifact.as_of == RUN_STARTED


# ── adapter：父判断（可选）────────────────────────────────────


def test_artifact_without_parent_keeps_empty_ids_and_no_relation() -> None:
    """wind 父可选：无父 → 空列表 + relation=None，绝不伪造 parent_missing。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
    )

    assert artifact is not None
    assert artifact.parent_judgment_ids == []
    assert artifact.relation is None
    assert artifact.parent_status == "ok"


def test_artifact_with_parent_uses_select_relation() -> None:
    """有父（sector/event）→ 由 select_relation 确定性推导 relation。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
        parent_judgment_ids=["sector_trace:2026-12-01:白酒"],
        parent_snapshot=JudgmentSnapshot(direction="bullish", confidence=0.6),
        current_snapshot=JudgmentSnapshot(direction="bearish", confidence=0.6),
    )

    assert artifact is not None
    assert artifact.parent_judgment_ids == ["sector_trace:2026-12-01:白酒"]
    assert artifact.parent_status == "ok"
    assert artifact.relation == "reverse"


def test_artifact_with_parent_intent_uses_select_relation() -> None:
    """无法数值比较的场景由 relation_intent 显式指定（如 explain）。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
        parent_judgment_ids=["event:e1"],
        parent_snapshot=JudgmentSnapshot(),
        relation_intent="explain",
    )

    assert artifact is not None
    assert artifact.parent_status == "ok"
    assert artifact.relation == "explain"


def test_artifact_claimed_parent_without_snapshot_marks_parent_missing() -> None:
    """声称有父但快照缺失 → select_relation fail-closed 标 parent_missing。"""
    artifact = build_wind_leader_ranking_artifact(
        payload=_payload(),
        dual_layer_content=_dual_layer(),
        report_date=REPORT_DATE,
        run_started_at=RUN_STARTED,
        run_id="wind_leader:2026-12-01:deadbeef",
        parent_judgment_ids=["event:e1"],
        parent_snapshot=None,
    )

    assert artifact is not None
    assert artifact.parent_status == "parent_missing"
    assert artifact.relation is None


# ── worker 影子归档 ─────────────────────────────────────────


def _enable_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "interactive_analysis_mode", "shadow")


@pytest.mark.asyncio
async def test_shadow_off_skips_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """capability off → 不取数、不写归档。"""
    monkeypatch.setattr(settings, "interactive_analysis_mode", "off")

    with (
        patch.object(wind_leader_module, "write_run_archive") as writer,
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        await wind_leader_module._maybe_archive_wind_leader_shadow(
            final_response=json.dumps(_dual_layer(), ensure_ascii=False),
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
        )

    writer.assert_not_called()
    mock_api.get.assert_not_called()


@pytest.mark.asyncio
async def test_shadow_archives_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """shadow → 写统一影子信封，候选为 RankingArtifact(json)。"""
    _enable_shadow(monkeypatch)

    with (
        patch.object(
            wind_leader_module, "write_run_archive", MagicMock(return_value=Path("a.json"))
        ) as writer,
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        await wind_leader_module._maybe_archive_wind_leader_shadow(
            final_response=json.dumps(_dual_layer(), ensure_ascii=False),
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
        )

    writer.assert_called_once()
    kwargs = writer.call_args.kwargs
    assert kwargs["profile"] == "wind_leader"
    assert kwargs["report_date"] == REPORT_DATE
    assert kwargs["run_id"].startswith(f"wind_leader:{REPORT_DATE}:")

    envelope = ShadowComparisonEnvelope.model_validate(kwargs["payload"])
    assert envelope.feature_id == "wind_leader"
    assert envelope.profile == "wind_leader"
    assert envelope.baseline.content_type == "dual_layer"
    assert isinstance(envelope.baseline.content, dict)
    assert envelope.candidate.content_type == "json"
    assert envelope.candidate.status == "valid"
    assert isinstance(envelope.candidate.content, dict)
    assert envelope.candidate.content["method"] == "wind_leaders_payload"
    assert envelope.evidence_count == 3


@pytest.mark.asyncio
async def test_shadow_insufficient_when_payload_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拿不到风口数据 → 候选取 insufficient 且 content=None，不伪造 items。"""
    _enable_shadow(monkeypatch)

    with (
        patch.object(
            wind_leader_module, "write_run_archive", MagicMock(return_value=Path("a.json"))
        ) as writer,
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=None)
        await wind_leader_module._maybe_archive_wind_leader_shadow(
            final_response=json.dumps(_dual_layer(), ensure_ascii=False),
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
        )

    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.status == "insufficient"
    assert envelope.candidate.content is None
    assert envelope.evidence_count == 0


@pytest.mark.asyncio
async def test_shadow_writer_exception_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """归档异常只告警，不向上抛。"""
    _enable_shadow(monkeypatch)

    with (
        patch.object(
            wind_leader_module,
            "write_run_archive",
            side_effect=RuntimeError("archive boom"),
        ),
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        await wind_leader_module._maybe_archive_wind_leader_shadow(
            final_response=json.dumps(_dual_layer(), ensure_ascii=False),
            dual_layer_content=_dual_layer(),
            report_date=REPORT_DATE,
        )


# ── run() 旧链不变 ─────────────────────────────────────────


def _mock_agent(content: str = "风口分析完成") -> MagicMock:
    mock = MagicMock()
    mock.ainvoke = AsyncMock(return_value={"messages": [AIMessage(content=content)]})
    return mock


@pytest.mark.asyncio
async def test_run_returns_legacy_output_with_shadow_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """shadow 开启时 run() 返回与 analysis_reports 不变，仅额外写归档。"""
    _enable_shadow(monkeypatch)
    expected = json.dumps(_dual_layer(), ensure_ascii=False)

    with (
        patch.object(wind_leader_module, "get_deep_think", return_value=MagicMock()),
        patch.object(wind_leader_module, "create_react_agent", return_value=_mock_agent(expected)),
        patch.object(
            wind_leader_module, "write_run_archive", MagicMock(return_value=Path("a.json"))
        ) as writer,
        patch.object(wind_leader_module, "_archive_wind_leader"),
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        result = await wind_leader_module.run(
            {"messages": [], "analysis_reports": {"morning": "晨报"}}
        )

    assert result["final_response"] == expected
    assert result["analysis_reports"]["wind_leader"] == expected
    assert result["analysis_reports"]["morning"] == "晨报"
    writer.assert_called_once()


@pytest.mark.asyncio
async def test_run_archives_insufficient_on_agent_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM 异常 → 旧链降级文案不变，影子候选标 insufficient。"""
    _enable_shadow(monkeypatch)

    with (
        patch.object(wind_leader_module, "get_deep_think", side_effect=RuntimeError("boom")),
        patch.object(
            wind_leader_module, "write_run_archive", MagicMock(return_value=Path("a.json"))
        ) as writer,
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        result = await wind_leader_module.run({"messages": [], "analysis_reports": {}})

    assert result["final_response"] == "风口龙头分析暂时不可用，请稍后重试"
    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.status == "insufficient"
    assert envelope.candidate.content is None


# ── 回放态 structured（D2 门控）────────────────────────────


def _enable_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    """开启回放模式；capability 保持 off（structured 与影子 flag 解耦）。"""
    monkeypatch.setattr(settings, "interactive_analysis_mode", "off")
    monkeypatch.setenv("REPLAY_CASE_ID", "case_w")
    monkeypatch.setenv("REPLAY_AGENT", "wind_leader")


@pytest.mark.asyncio
async def test_replay_mode_returns_structured_items(monkeypatch: pytest.MonkeyPatch) -> None:
    """回放态 run() 回传 RankingArtifact items，evaluate_ranking 能得正分。"""
    _enable_replay(monkeypatch)
    expected = json.dumps(_dual_layer(), ensure_ascii=False)

    with (
        patch.object(wind_leader_module, "get_deep_think", return_value=MagicMock()),
        patch.object(wind_leader_module, "create_react_agent", return_value=_mock_agent(expected)),
        patch.object(wind_leader_module, "_archive_wind_leader"),
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=_payload())
        result = await wind_leader_module.run(
            {"messages": [], "analysis_reports": {}, "report_date": REPORT_DATE}
        )

    structured = result["structured"]
    assert isinstance(structured, dict)
    assert [item["symbol"] for item in structured["items"]] == [
        "885002",
        "885525",
        "885001",
    ]
    score = evaluate_ranking(
        result,
        {"items": [{"symbol": "885002"}, {"symbol": "885525"}]},
    )
    assert score > 0


@pytest.mark.asyncio
async def test_replay_mode_missing_slice_is_insufficient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切片缺失（回放取数 None）仍 insufficient，不拿空榜单骗分。"""
    _enable_replay(monkeypatch)

    with (
        patch.object(wind_leader_module, "get_deep_think", side_effect=RuntimeError("boom")),
        patch.object(wind_leader_module, "_archive_wind_leader"),
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.get = AsyncMock(return_value=None)
        result = await wind_leader_module.run(
            {"messages": [], "analysis_reports": {}, "report_date": REPORT_DATE}
        )

    assert result["structured"] == {"status": "insufficient"}
    assert evaluate_ranking(result, {"items": [{"symbol": "885002"}]}) == 0


@pytest.mark.asyncio
async def test_replay_runner_passes_structured_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """replay_runner.run_once 把 run() 的 structured dict 原样回传。"""
    from types import SimpleNamespace

    from aistock_agent.iterate import replay_runner

    adapter = SimpleNamespace(
        module_path="aistock_agent.agents.workers.wind_leader",
        run_entry="run",
        ground_truth_kind="ranking",
    )
    monkeypatch.setattr(replay_runner, "get_adapter", lambda _: adapter)
    monkeypatch.setattr(
        replay_runner, "_load_case", lambda _: {"case_id": "case_w", "meta": {}}
    )
    monkeypatch.setattr(replay_runner, "apply_replay_patches", lambda _: None)
    monkeypatch.setattr(
        wind_leader_module,
        "run",
        AsyncMock(
            return_value={
                "final_response": "x",
                "structured": {"items": [{"symbol": "885002"}], "status": "ok"},
            }
        ),
    )

    out = await replay_runner.run_once("wind_leader", "case_w", "v")

    assert out["structured"] == {"items": [{"symbol": "885002"}], "status": "ok"}


# ── manifest ───────────────────────────────────────────────


def test_manifest_declares_interactive_analysis() -> None:
    """manifest 是 capability flag 的唯一声明源（§6.3/§7.2）。"""
    manifest = load_manifest("wind_leader")
    assert manifest.id == "wind_leader"
    assert manifest.status == "legacy"
    assert manifest.capabilities == {"interactive_analysis": "INTERACTIVE_ANALYSIS_MODE"}
    assert manifest.rollout is not None
    assert manifest.rollout.mode_flag == "INTERACTIVE_ANALYSIS_MODE"
    assert manifest.contracts.output == "RankingArtifact.v1"
    assert {trigger.type for trigger in manifest.triggers} == {"cron", "interactive"}
    # entry 必须指向真实可调用对象（§7.3）
    module_path, func_name = manifest.entry.split(":")
    assert callable(getattr(importlib.import_module(module_path), func_name))
