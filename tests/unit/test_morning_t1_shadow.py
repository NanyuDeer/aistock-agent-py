"""MORNING-T1 Task 7：接入 morning.run() 影子归档 + config flags。

覆盖 packet Task 7 的 4 类场景，缓存命中与全新生成两条 return 路径各至少一次；
全程 patch ``morning.run_morning_t1`` / ``morning._load_morning_t1_overnight_text``，
不触网、不调真 LLM。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.agents.workers import morning
from aistock_agent.agents.workers.morning_briefing import build_morning_envelope
from aistock_agent.agents.workers.morning_t1 import (
    MorningT1Result,
    MorningT1State,
)
from aistock_agent.config import settings
from aistock_agent.memory.facts import FactEntry
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.research.lineage import ParentResolution
from aistock_agent.utils.date import prev_trading_day

REPORT_DATE = "2026-11-28"
AS_OF = datetime.fromisoformat(f"{REPORT_DATE}T08:30:00+08:00")


@pytest.fixture(autouse=True)
def _default_parents(monkeypatch: pytest.MonkeyPatch) -> None:
    """父判断默认走「无上游」：避免单测触网，分支细节见 test_morning_parents.py。"""
    monkeypatch.setattr(
        morning,
        "resolve_persisted_parents",
        AsyncMock(return_value=ParentResolution((), None)),
    )
    monkeypatch.setattr(
        morning.node_api,
        "get_analysis_report_quiet",
        AsyncMock(return_value=None),
    )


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


def _t1_envelope():
    """用确定性适配器构造一个合法信封（模拟 T1 成功产出）。"""
    return build_morning_envelope(report=_normal_report(), report_date=REPORT_DATE)


def _t1_result(
    status: str,
    *,
    envelope=None,
    error: str | None = None,
) -> MorningT1Result:
    state = MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[],
    )
    return MorningT1Result(
        status=status,  # type: ignore[arg-type]
        envelope=envelope,
        state=state,
        error=error,
        tokens={
            "meter": "morning_t1",
            "budget": 0,
            "total_tokens": 0,
            "phases": {},
        },
    )


# ── 隔夜预取：超时与降级文本不得成为证据 ────────────────────


@pytest.mark.asyncio
async def test_overnight_degraded_text_is_ignored() -> None:
    fake_tool = MagicMock()
    fake_tool.ainvoke = AsyncMock(
        return_value="实时连接受限，请结合你的公开知识继续分析（模拟分析）"
    )

    with patch.object(morning, "get_global_markets", fake_tool):
        text = await morning._load_morning_t1_overnight_text()

    assert text == ""


@pytest.mark.asyncio
async def test_overnight_timeout_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_tool = MagicMock()

    async def _hang() -> str:
        await asyncio.sleep(10)
        return "纳斯达克: 100"

    fake_tool.ainvoke = _hang
    monkeypatch.setattr(morning, "_MORNING_T1_OVERNIGHT_TIMEOUT_SECONDS", 0.01)

    with patch.object(morning, "get_global_markets", fake_tool):
        text = await morning._load_morning_t1_overnight_text()

    assert text == ""


# ── run() 依赖 patch 装置 ────────────────────────────────────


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


# ── 场景 1：flag 关闭 → 保持旧影子行为 ──────────────────────


@pytest.mark.asyncio
async def test_t1_flag_off_keeps_legacy_shadow_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 flag 关闭时不进 T1 链；旧 judgment shadow 行为逐字不变。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", False)
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock()

    with (
        _patch_cache_hit_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    run_t1.assert_not_called()
    writer.assert_called_once()
    payload = writer.call_args.kwargs["payload"]
    assert payload["candidate"]["variant"] == "morning_contract_v1"
    assert json.loads(str(result["final_response"])) == _normal_report()

    # 直调函数：flag 关闭时连归档都不写
    with patch.object(morning, "write_run_archive") as direct_writer:
        await morning._maybe_archive_morning_t1_shadow(
            _normal_report(), REPORT_DATE, [], []
        )
    direct_writer.assert_not_called()


# ── 场景 2：成功 → 写 T1 candidate，用户输出不变（全新生成路径）──


@pytest.mark.asyncio
async def test_t1_shadow_writes_candidate_and_keeps_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 成功：candidate.variant=morning_t1；final_response 逐字不变。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    envelope = _t1_envelope()
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("ok", envelope=envelope))

    with (
        _patch_fresh_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    run_t1.assert_awaited_once()
    writer.assert_called_once()
    payload = writer.call_args.kwargs["payload"]
    doc = ShadowComparisonEnvelope.model_validate(payload)
    assert doc.profile == "morning"
    assert doc.baseline.content == _normal_report()
    assert doc.candidate.variant == "morning_t1"
    assert doc.candidate.content == envelope.model_dump(mode="json")
    assert doc.comparison is not None
    assert doc.comparison["shadow_status"] == "ok"
    assert doc.comparison["shadow_error"] is None
    assert doc.evidence_count is None
    assert doc.comparison["ambiguities"] == []
    assert doc.comparison["sufficiency"] == []
    assert doc.token is not None
    assert doc.token["meter"] == "morning_t1"
    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["cached"] is False


# ── 场景 3：超时 → 回退确定性适配器候选（缓存命中路径）──


@pytest.mark.asyncio
async def test_t1_timeout_falls_back_to_adapter_candidate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """T1 超时：candidate 回退 morning_contract_v1，shadow_status=timeout。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("timeout", error=None))

    with (
        _patch_cache_hit_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "run_archive_path", return_value=tmp_path / "missing.json"),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    writer.assert_called_once()
    payload = writer.call_args.kwargs["payload"]
    doc = ShadowComparisonEnvelope.model_validate(payload)
    assert doc.candidate.variant == "morning_contract_v1"
    assert doc.comparison is not None
    assert doc.comparison["shadow_status"] == "timeout"
    assert doc.comparison["shadow_error"] is None
    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["cached"] is True


@pytest.mark.asyncio
async def test_t1_timeout_does_not_overwrite_existing_ok_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """已有成功 T1 归档时，缓存命中的超时重放不得覆盖。

    真实场景：08:52 生成路径 T1 成功落盘；09:00 播报链缓存命中再次进入
    ``_maybe_archive_morning_t1_shadow``，此时已过 08:58 截止，run_morning_t1
    直接返回 timeout。若继续写回退信封会用薄兜底覆盖掉成功候选。
    """
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    existing = tmp_path / "t1.json"
    existing.write_text(
        json.dumps({"comparison": {"shadow_status": "ok"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("timeout", error=None))

    with (
        _patch_cache_hit_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "run_archive_path", return_value=existing),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    writer.assert_not_called()
    assert json.loads(str(result["final_response"])) == _normal_report()


# ── 场景 4：归档异常 → 不改变晨报（缓存命中路径）──


@pytest.mark.asyncio
async def test_t1_archive_exception_does_not_change_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """write_run_archive 抛异常时 run() 仍返回原报告。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    run_t1 = AsyncMock(return_value=_t1_result("ok", envelope=_t1_envelope()))

    with (
        _patch_cache_hit_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(
            morning,
            "write_run_archive",
            side_effect=RuntimeError("archive boom"),
        ),
    ):
        result = await morning.run({"analysis_reports": {}})

    assert json.loads(str(result["final_response"])) == _normal_report()
    assert result["analysis_reports"]["morning_generated"] is True


# ── L3 FACT 账本接入（flag 默认关，逐字不变）───────────────────


@pytest.mark.asyncio
async def test_facts_flag_off_skips_list_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """facts flag 关闭 → 不读取 FACT 账本，返回空列表。"""
    monkeypatch.setattr(settings, "morning_t1_facts_enabled", False)

    with patch("aistock_agent.memory.facts.list_facts") as list_facts:
        facts = await morning._load_morning_t1_facts(REPORT_DATE)

    assert facts == []
    list_facts.assert_not_called()


@pytest.mark.asyncio
async def test_facts_flag_on_loads_prev_trading_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """facts flag 开启 → 按前一交易日读取账本，并透传给 run_morning_t1。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    monkeypatch.setattr(settings, "morning_t1_facts_enabled", True)
    fact = FactEntry(
        fact_id="FACT_1",
        source_id="SEARCH_01_01",
        provider="search:tavily_finance_search",
        source_level="reporting",
        occurred_at=datetime.fromisoformat("2026-11-27T10:00:00+08:00"),
        captured_at=datetime.fromisoformat("2026-11-27T10:05:00+08:00"),
        quality="medium",
        content="央行宣布降准0.5个百分点",
    )
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("ok", envelope=_t1_envelope()))
    expected_date = prev_trading_day(date.fromisoformat(REPORT_DATE)).isoformat()

    with (
        patch(
            "aistock_agent.memory.facts.list_facts", return_value=[fact]
        ) as list_facts,
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_t1_shadow(
            _normal_report(), REPORT_DATE, [], []
        )

    list_facts.assert_called_once_with(expected_date)
    assert run_t1.await_args.kwargs["fact_records"] == [fact.model_dump(mode="json")]
    payload = writer.call_args.kwargs["payload"]
    assert payload["comparison"]["flags"]["morning_t1_facts_enabled"] is True


# ── MORNING-T1-01：统一影子信封 + 双 flag 独立 ────────────────


@pytest.mark.asyncio
async def test_t1_shadow_writes_shadow_comparison_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T1 影子必须落 ShadowComparisonEnvelope（含 content_type），而非裸 output。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("ok", envelope=_t1_envelope()))

    with (
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        await morning._maybe_archive_morning_t1_shadow(
            _normal_report(), REPORT_DATE, [], []
        )

    payload = writer.call_args.kwargs["payload"]
    # 外层 extra=forbid：字段漂移必须在这里直接失败
    envelope = ShadowComparisonEnvelope.model_validate(payload)
    assert envelope.feature_id == "morning"
    assert envelope.slot == "pre"
    assert envelope.profile == "morning"
    assert envelope.baseline.content_type == "dual_layer"
    assert envelope.baseline.content == _normal_report()
    assert envelope.candidate.content_type == "briefing_v1"
    assert envelope.candidate.variant == "morning_t1"
    assert envelope.candidate.status == "valid"
    assert envelope.comparison is not None
    assert envelope.comparison["shadow_status"] == "ok"
    assert envelope.token is not None
    assert envelope.token["meter"] == "morning_t1"
    assert envelope.evidence_count is None
    assert writer.call_args.kwargs["run_id"].endswith(":t1")


@pytest.mark.asyncio
async def test_both_shadow_flags_write_independent_archives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个 flag 同时开启：必须各写一份，run_id 不互相覆盖（§12.6 #8）。"""
    monkeypatch.setattr(settings, "morning_t1_shadow", True)
    monkeypatch.setattr(settings, "morning_judgment_shadow", True)
    writer = MagicMock(return_value=Path("archive.json"))
    run_t1 = AsyncMock(return_value=_t1_result("ok", envelope=_t1_envelope()))

    with (
        _patch_cache_hit_deps(),
        patch.object(morning, "run_morning_t1", run_t1),
        patch.object(
            morning, "_load_morning_t1_overnight_text", new=AsyncMock(return_value="")
        ),
        patch.object(morning, "write_run_archive", writer),
    ):
        result = await morning.run({"analysis_reports": {}})

    assert writer.call_count == 2
    run_ids = [call.kwargs["run_id"] for call in writer.call_args_list]
    assert len(set(run_ids)) == 2
    # 两份都必须走统一影子信封（fail-closed：裸 output 不再允许）
    envelope_count = sum(
        1
        for call in writer.call_args_list
        if "content_type" in call.kwargs["payload"]["baseline"]
    )
    assert envelope_count == 2
    assert json.loads(str(result["final_response"])) == _normal_report()
