"""晨报研判影子模式测试（P1-3a + MORNING-T1-02）。

覆盖：
- flag 关闭 → 不写 RunArchive
- flag 开启 → 写入 ShadowComparisonEnvelope（baseline=旧报告 / candidate=契约信封）
- 父判断只引用已落库上游（缺失/异常标 parent_missing）
- 归档异常 → 只告警，不改变 run() 返回的晨报
- 缓存命中与全新生成两条 return 路径都接入影子归档
"""

import json
import re
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.agents.workers import morning
from aistock_agent.config import settings
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.research.lineage import ParentResolution

REPORT_DATE = "2026-11-28"
PREV_DATE = "2026-11-27"


def _normal_report() -> dict[str, object]:
    """非降级的正常晨报双层报告。"""
    return {
        "display_report": {
            "summary": "隔夜美股走弱，A股开盘承压。",
            "details": "正常晨报内容" * 30,
            "stocks": ["600519"],
            "risks": ["成交量不足"],
        },
        "podcast_brief": "播报摘要",
        "schema_version": "2.0",
    }


def _cached_report_json() -> str:
    return json.dumps(_normal_report(), ensure_ascii=False)


def _patch_parents(
    *,
    parents: tuple[str, ...] = (f"review:{PREV_DATE}",),
    status: str = "ok",
    prediction: dict[str, object] | None = None,
) -> ExitStack:
    """父判断依赖：resolver + prediction 报告可读性。"""
    stack = ExitStack()
    stack.enter_context(
        patch.object(
            morning,
            "resolve_persisted_parents",
            new=AsyncMock(return_value=ParentResolution(parents, status)),  # type: ignore[arg-type]
        )
    )
    stack.enter_context(
        patch.object(
            morning.node_api,
            "get_analysis_report_quiet",
            new=AsyncMock(return_value=prediction),
        )
    )
    return stack


# ── 直接测试影子归档函数 ────────────────────────────────────


@pytest.mark.asyncio
async def test_shadow_flag_off_skips_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    """flag 关闭 → 连归档函数都不调用。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", False)

    with (
        _patch_parents(),
        patch.object(morning, "write_run_archive") as writer,
    ):
        await morning._maybe_archive_morning_shadow(
            _normal_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_shadow_flag_on_writes_baseline_and_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flag 开启 → 写入统一影子信封（baseline=旧报告、candidate=契约信封）。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    report = _normal_report()
    major_events: list[dict[str, object]] = [{"event_id": "e1"}]
    writer = MagicMock(return_value=Path("archive.json"))

    with (
        _patch_parents(),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_shadow(
            report, {"analysis_reports": {}}, REPORT_DATE, major_events
        )

    writer.assert_called_once()
    kwargs = writer.call_args.kwargs
    assert kwargs["profile"] == "morning"
    run_id = kwargs["run_id"]
    assert isinstance(run_id, str)
    assert re.fullmatch(rf"morning:{REPORT_DATE}:[0-9a-f]{{8}}", run_id)
    assert kwargs["report_date"] == REPORT_DATE

    container = ShadowComparisonEnvelope.model_validate(kwargs["payload"])
    assert container.run_id == run_id
    assert container.baseline.content_type == "dual_layer"
    assert container.baseline.content == report
    assert container.candidate.variant == "morning_contract_v1"
    assert container.candidate.content_type == "briefing_v1"

    output = container.candidate.content
    assert isinstance(output, dict)
    assert output["headline"] == "隔夜美股走弱，A股开盘承压。"
    body = output["body"]
    assert isinstance(body, dict)
    assert body["today_baseline"] == "隔夜美股走弱，A股开盘承压。"
    assert body["key_event_ids"] == ["e1"]
    # review 已落库但 prediction 当前不可读 → 降级 parent_missing
    assert output["parent_judgment_ids"] == [f"review:{PREV_DATE}"]
    assert output["parent_status"] == "parent_missing"


@pytest.mark.asyncio
async def test_shadow_writer_exception_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """归档异常只记 warning，不向上抛。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)

    with (
        _patch_parents(),
        patch.object(
            morning, "write_run_archive", side_effect=RuntimeError("archive boom")
        ),
    ):
        await morning._maybe_archive_morning_shadow(
            _normal_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )


def _degraded_report() -> dict[str, object]:
    """LLM 解析失败的降级报告（不得写入影子档案）。"""
    return {
        "display_report": {
            "summary": "",
            "details": "Sorry, need more steps to process this request.",
            "stocks": [],
            "risks": [],
        },
        "podcast_brief": "",
        "schema_version": "1.0",
    }


@pytest.mark.asyncio
async def test_shadow_skips_degraded_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """降级报告 flag 开启也不归档，避免污染基线/候选对比样本。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)

    with (
        _patch_parents(),
        patch.object(morning, "write_run_archive") as writer,
    ):
        await morning._maybe_archive_morning_shadow(
            _degraded_report(), {"analysis_reports": {}}, REPORT_DATE, []
        )

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_shadow_run_id_changes_with_report_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同日不同内容的报告使用不同 run_id，避免覆盖档案。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    first = _normal_report()
    second = _normal_report()
    display = second["display_report"]
    assert isinstance(display, dict)
    display["summary"] = "另一个结论"
    writer = MagicMock(return_value=Path("archive.json"))

    with (
        _patch_parents(),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_shadow(
            first, {"analysis_reports": {}}, REPORT_DATE, []
        )
        await morning._maybe_archive_morning_shadow(
            second, {"analysis_reports": {}}, REPORT_DATE, []
        )

    first_id = writer.call_args_list[0].kwargs["run_id"]
    second_id = writer.call_args_list[1].kwargs["run_id"]
    assert first_id != second_id
    assert first_id.startswith(f"morning:{REPORT_DATE}:")
    assert second_id.startswith(f"morning:{REPORT_DATE}:")


# ── run() 接入：缓存命中路径 ────────────────────────────────


def _patch_cache_hit_deps() -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning.get_cached_briefing",
            new=AsyncMock(return_value=_cached_report_json()),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.domain.event.event_store.load_event_scrape",
            new=AsyncMock(return_value=[]),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning._safe_process_market_push",
            new=AsyncMock(),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning.persist_morning_report",
            new=AsyncMock(return_value=True),
        )
    )
    return stack


@pytest.mark.asyncio
async def test_run_cache_hit_calls_shadow_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存命中路径：flag 开启时写归档，且返回的旧报告逐字不变。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))

    with (
        _patch_cache_hit_deps(),
        _patch_parents(),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    writer.assert_called_once()
    container = ShadowComparisonEnvelope.model_validate(
        writer.call_args.kwargs["payload"]
    )
    assert container.baseline.content == _normal_report()
    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["cached"] is True


@pytest.mark.asyncio
async def test_run_cache_hit_flag_off_skips_shadow_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存命中路径：flag 关闭时不写归档。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", False)

    with (
        _patch_cache_hit_deps(),
        _patch_parents(),
        patch.object(morning, "write_run_archive") as writer,
    ):
        await morning.run({"analysis_reports": {}})

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_run_cache_hit_shadow_failure_does_not_change_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缓存命中路径：归档抛异常时 run() 仍返回原报告。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)

    with (
        _patch_cache_hit_deps(),
        _patch_parents(),
        patch.object(
            morning, "write_run_archive", side_effect=RuntimeError("archive boom")
        ),
    ):
        result = await morning.run({"analysis_reports": {}})

    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["morning_generated"] is True


# ── run() 接入：全新生成路径 ────────────────────────────────


def _patch_fresh_deps() -> ExitStack:
    stack = ExitStack()
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning.get_cached_briefing",
            new=AsyncMock(return_value=None),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.domain.event.event_store.load_event_scrape",
            new=AsyncMock(return_value=[]),
        )
    )
    stack.enter_context(
        patch("aistock_agent.agents.workers.morning.is_trading_day", return_value=True)
    )
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning.load_latest_sentiment",
            new=AsyncMock(return_value=None),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning._invoke_morning_agent",
            new=AsyncMock(return_value=_normal_report()),
        )
    )
    stack.enter_context(
        patch("aistock_agent.agents.workers.morning.set_cached_briefing", new=AsyncMock())
    )
    stack.enter_context(patch("aistock_agent.agents.workers.morning.archive_morning"))
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning.persist_morning_report",
            new=AsyncMock(return_value=True),
        )
    )
    stack.enter_context(
        patch(
            "aistock_agent.agents.workers.morning._safe_process_market_push",
            new=AsyncMock(),
        )
    )
    return stack


@pytest.mark.asyncio
async def test_run_fresh_generation_calls_shadow_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全新生成路径：flag 开启时同样写归档，返回报告不变。"""
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))

    with (
        _patch_fresh_deps(),
        _patch_parents(),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    writer.assert_called_once()
    container = ShadowComparisonEnvelope.model_validate(
        writer.call_args.kwargs["payload"]
    )
    assert container.baseline.content == _normal_report()
    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["cached"] is False
