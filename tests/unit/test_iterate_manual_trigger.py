"""iterate A 链路手动触发 / 本地闭环（spec 2026-12-10）。

覆盖：
- manual 模式：IterateConsumer 不跑 agent、不写报告、仍发 CHANNEL_BROADCAST；
- auto 模式：写报告、发广播、不发邮件；
- run_iterate_report 幂等（already_exists / in_progress / force）与 skip/invalid；
- 旧串行链路 manual 跳过 iterate，brief/broadcast 继续；
- scripts/trigger_iterate.py 参数、JSON 输出与退出码。
"""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.config import Settings, settings
from aistock_agent.domain import jobs
from aistock_agent.domain.event.event_bus import Event, EventBus
from aistock_agent.domain.event.event_consumers import (
    CHANNEL_BROADCAST,
    ConsumerContext,
    IterateConsumer,
)

REPORT_DATE = "2026-12-10"
BROADCAST_PAYLOAD = {
    "report_date": REPORT_DATE,
    "snapshot_kind": "full",
    "review_status": "ok",
}


def _traceable_report(
    report_type: str = "iterate",
    report_id: int = 7,
    content: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "id": report_id,
        "report_type": report_type,
        "status": "completed",
        "data_source": f"{report_type}_source",
        "created_at": "2026-12-10T17:00:00+08:00",
        "content": content if content is not None else {"text": "saved"},
    }


def _consumer_ctx() -> tuple[ConsumerContext, AsyncMock, AsyncMock]:
    bus = AsyncMock(spec=EventBus)
    bus.publish = AsyncMock(return_value="evt-new")
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(return_value=_traceable_report())
    return ConsumerContext(bus, api), bus, api


def _iterate_event() -> Event:
    return Event(
        event_id="evt-iterate",
        channel="iterate",
        payload={"report_date": REPORT_DATE},
        group="evening_chain",
    )


def test_iterate_report_mode_defaults_to_auto() -> None:
    assert Settings(_env_file=None).iterate_report_mode == "auto"


@pytest.mark.asyncio
async def test_manual_mode_consumer_skips_agent_and_report_but_publishes_broadcast() -> None:
    ctx, bus, api = _consumer_ctx()
    with (
        patch.object(settings, "iterate_report_mode", "manual"),
        patch("aistock_agent.agents.workers.iterate.run", new_callable=AsyncMock) as run_iterate,
    ):
        await IterateConsumer(ctx).handle(_iterate_event())

    run_iterate.assert_not_awaited()
    api.save_analysis_report.assert_not_awaited()
    bus.publish.assert_awaited_once_with(CHANNEL_BROADCAST, payload=BROADCAST_PAYLOAD)


@pytest.mark.asyncio
async def test_auto_mode_consumer_writes_report_and_publishes_broadcast_without_mail() -> None:
    ctx, bus, _ = _consumer_ctx()
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(return_value=_traceable_report())
    payload = {"status": "normal", "summary": "今日无显著异常", "triggered_dimensions": []}
    with (
        patch.object(settings, "iterate_report_mode", "auto"),
        patch("aistock_agent.domain.event.event_consumers.build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": json.dumps(payload)}),
        ),
        patch(
            "aistock_agent.common.iterate_mail.maybe_notify_iterate_mail",
            new_callable=AsyncMock,
        ) as notify_mail,
    ):
        await IterateConsumer(ctx).handle(_iterate_event())

    assert api.save_analysis_report.await_args.kwargs["report_type"] == "iterate"
    assert api.save_analysis_report.await_args.kwargs["data_source"] == "iterate_analyzer"
    notify_mail.assert_not_awaited()
    bus.publish.assert_awaited_once_with(CHANNEL_BROADCAST, payload={**BROADCAST_PAYLOAD, "evening_brief_saved": True})


@pytest.mark.asyncio
async def test_auto_mode_consumer_still_broadcasts_when_iterate_fails() -> None:
    ctx, bus, _ = _consumer_ctx()
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(return_value=_traceable_report())
    with (
        patch.object(settings, "iterate_report_mode", "auto"),
        patch("aistock_agent.domain.event.event_consumers.build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": json.dumps({"status": "error"})}),
        ),
    ):
        await IterateConsumer(ctx).handle(_iterate_event())

    api.save_analysis_report.assert_not_awaited()
    bus.publish.assert_awaited_once_with(CHANNEL_BROADCAST, payload={**BROADCAST_PAYLOAD, "evening_brief_saved": True})


@pytest.mark.asyncio
async def test_run_iterate_report_returns_already_exists_without_llm_call() -> None:
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(
        return_value=_traceable_report(content={"brief_summary": {"summary": "已有摘要"}})
    )
    api.save_analysis_report = AsyncMock()
    with (
        patch.object(jobs, "node_api", api),
        patch("aistock_agent.agents.workers.iterate.run", new_callable=AsyncMock) as run_iterate,
    ):
        result = await jobs.run_iterate_report(REPORT_DATE)

    assert result["status"] == "already_exists"
    assert result["report_date"] == REPORT_DATE
    assert result["summary"] == "已有摘要"
    run_iterate.assert_not_awaited()
    api.save_analysis_report.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_iterate_report_returns_in_progress_when_same_date_running() -> None:
    jobs._iterate_inflight.add(REPORT_DATE)
    try:
        with patch(
            "aistock_agent.agents.workers.iterate.run", new_callable=AsyncMock
        ) as run_iterate:
            result = await jobs.run_iterate_report(REPORT_DATE, force=True)
    finally:
        jobs._iterate_inflight.discard(REPORT_DATE)

    assert result["status"] == "in_progress"
    assert result["report_date"] == REPORT_DATE
    run_iterate.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_iterate_report_force_overrides_existing_report() -> None:
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=_traceable_report())
    api.save_analysis_report = AsyncMock(return_value=_traceable_report(report_id=8))
    run_iterate = AsyncMock(
        return_value={
            "final_response": json.dumps(
                {"status": "normal", "summary": "新摘要", "triggered_dimensions": []}
            )
        }
    )
    with (
        patch.object(jobs, "node_api", api),
        patch("aistock_agent.agents.workers.iterate.run", new=run_iterate),
    ):
        result = await jobs.run_iterate_report(REPORT_DATE, force=True)

    assert result == {
        "status": "ok",
        "report_date": REPORT_DATE,
        "llm_called": False,
        # normal 的摘要由受控构造函数生成，不采用 LLM 自由文本
        "summary": "今日无显著异常",
    }
    run_iterate.assert_awaited_once()
    api.get_analysis_report.assert_not_awaited()
    assert api.save_analysis_report.await_args.kwargs["report_type"] == "iterate"


@pytest.mark.asyncio
async def test_run_iterate_report_alert_payload_marks_llm_called() -> None:
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(return_value=_traceable_report())
    payload = {"status": "alert", "triggered_dimensions": ["dimension_2"]}
    with (
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": json.dumps(payload)}),
        ),
    ):
        result = await jobs.run_iterate_report(REPORT_DATE)

    assert result["status"] == "ok"
    assert result["llm_called"] is True


@pytest.mark.asyncio
async def test_run_iterate_report_skip_status_returns_not_ready_without_save() -> None:
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock()
    with (
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": json.dumps({"status": "skip"})}),
        ),
    ):
        result = await jobs.run_iterate_report(REPORT_DATE)

    assert result["status"] == "not_ready"
    assert result["report_date"] == REPORT_DATE
    api.save_analysis_report.assert_not_awaited()
    assert REPORT_DATE not in jobs._iterate_inflight


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_response",
    ["not-json", json.dumps({"status": "error"}), json.dumps(["not", "a", "dict"])],
)
async def test_run_iterate_report_invalid_payload_returns_failed_without_save(
    final_response: str,
) -> None:
    api = AsyncMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock()
    with (
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": final_response}),
        ),
    ):
        result = await jobs.run_iterate_report(REPORT_DATE)

    assert result["status"] == "failed"
    api.save_analysis_report.assert_not_awaited()
    assert REPORT_DATE not in jobs._iterate_inflight


@pytest.mark.asyncio
async def test_evening_chain_manual_skips_iterate_but_keeps_brief_and_broadcast() -> None:
    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value=_traceable_report("review", 1))
    api.save_analysis_report = AsyncMock(return_value=_traceable_report("market_snapshot", 2))
    build_brief = AsyncMock(return_value=True)
    with (
        patch.object(settings, "iterate_report_mode", "manual"),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": REPORT_DATE, "summary": "snapshot"},
        ),
        patch.object(iterate, "run", new_callable=AsyncMock) as run_iterate,
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(broadcast, "run", new_callable=AsyncMock) as run_broadcast,
    ):
        result = await jobs._run_evening_chain_task(REPORT_DATE)

    run_iterate.assert_not_awaited()
    build_brief.assert_awaited_once_with("evening", REPORT_DATE)
    run_broadcast.assert_awaited_once()
    assert result["status"] == "ok"
    assert result["stages"]["iterate"] == "skipped_manual"
    assert result["stages"]["brief"] == "ok"
    assert result["stages"]["broadcast"] == "ok"


@pytest.mark.asyncio
async def test_evening_chain_auto_writes_iterate_without_mail() -> None:
    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value=_traceable_report("review", 1))
    api.save_analysis_report = AsyncMock(
        side_effect=[
            _traceable_report("market_snapshot", 2),
            _traceable_report("iterate", 3),
        ]
    )
    with (
        patch.object(settings, "iterate_report_mode", "auto"),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": REPORT_DATE, "summary": "snapshot"},
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(
                return_value={
                    "final_response": json.dumps(
                        {"status": "normal", "summary": "正常", "triggered_dimensions": []}
                    )
                }
            ),
        ),
        patch.object(jobs, "build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(broadcast, "run", new_callable=AsyncMock),
        patch(
            "aistock_agent.common.iterate_mail.maybe_notify_iterate_mail",
            new_callable=AsyncMock,
        ) as notify_mail,
    ):
        result = await jobs._run_evening_chain_task(REPORT_DATE)

    saved_types = [call.kwargs["report_type"] for call in api.save_analysis_report.await_args_list]
    assert saved_types == ["market_snapshot", "iterate"]
    notify_mail.assert_not_awaited()
    assert result["stages"]["iterate"] == "ok"


def test_trigger_script_parses_default_date_and_force(capsys) -> None:
    from scripts import trigger_iterate

    runner = AsyncMock(return_value={"status": "ok", "report_date": REPORT_DATE, "summary": "s"})
    with (
        patch.object(trigger_iterate, "shanghai_today", return_value=date(2026, 12, 10)),
        patch.object(trigger_iterate, "run_iterate_report", new=runner),
    ):
        exit_code = trigger_iterate.main([])

    assert exit_code == 0
    runner.assert_awaited_once_with(REPORT_DATE, force=False)
    assert json.loads(capsys.readouterr().out.strip())["status"] == "ok"


def test_trigger_script_passes_explicit_date_and_force(capsys) -> None:
    from scripts import trigger_iterate

    runner = AsyncMock(return_value={"status": "already_exists", "report_date": REPORT_DATE})
    with patch.object(trigger_iterate, "run_iterate_report", new=runner):
        exit_code = trigger_iterate.main(["--date", REPORT_DATE, "--force"])

    assert exit_code == 0
    runner.assert_awaited_once_with(REPORT_DATE, force=True)
    assert json.loads(capsys.readouterr().out.strip())["status"] == "already_exists"


def test_trigger_script_initializes_and_closes_http_client_pool(capsys) -> None:
    """独立 CLI 没有 FastAPI lifespan，必须自行初始化/关闭 HttpClientPool。"""
    from scripts import trigger_iterate

    calls: list[str] = []

    class FakePool:
        @classmethod
        async def init(cls, timeout: float = 10.0) -> None:
            calls.append("init")

        @classmethod
        async def close(cls) -> None:
            calls.append("close")

    runner = AsyncMock(return_value={"status": "ok", "report_date": REPORT_DATE})
    with (
        patch.object(trigger_iterate, "HttpClientPool", FakePool),
        patch.object(trigger_iterate, "run_iterate_report", new=runner),
    ):
        exit_code = trigger_iterate.main(["--date", REPORT_DATE])

    assert exit_code == 0
    assert calls == ["init", "close"]
    json.loads(capsys.readouterr().out.strip())


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [("ok", 0), ("already_exists", 0), ("failed", 1), ("in_progress", 2), ("not_ready", 3)],
)
def test_trigger_script_exit_codes(status: str, expected_code: int, capsys) -> None:
    from scripts import trigger_iterate

    runner = AsyncMock(return_value={"status": status, "report_date": REPORT_DATE})
    with patch.object(trigger_iterate, "run_iterate_report", new=runner):
        exit_code = trigger_iterate.main(["--date", REPORT_DATE])

    assert exit_code == expected_code
    assert json.loads(capsys.readouterr().out.strip())["status"] == status


@pytest.mark.asyncio
async def test_formal_evening_is_persisted_before_automatic_scoring_and_reused() -> None:
    from aistock_agent.domain.event import event_consumers as consumers

    ctx, bus, _ = _consumer_ctx()
    actions = MagicMock()
    save = AsyncMock(return_value=True)
    score = AsyncMock(return_value={"status": "ok"})
    actions.attach_mock(save, "save")
    actions.attach_mock(score, "score")
    with (
        patch.object(settings, "iterate_report_mode", "auto"),
        patch.object(consumers, "build_and_persist_brief", save),
        patch.object(jobs, "run_iterate_report", score),
        patch.object(consumers.broadcast_agent, "run", new_callable=AsyncMock) as speak,
    ):
        await IterateConsumer(ctx).handle(_iterate_event())
        event = _iterate_event()
        await consumers.BroadcastConsumer(ctx).handle(
            Event(event_id="evening", channel=CHANNEL_BROADCAST, group=event.group,
                  payload=bus.publish.await_args.kwargs["payload"])
        )
    assert [call[0] for call in actions.mock_calls] == ["save", "score"]
    speak.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_evening_save_stops_scoring_for_event_retry() -> None:
    from aistock_agent.domain.event import event_consumers as consumers

    ctx, bus, _ = _consumer_ctx()
    with (
        patch.object(settings, "iterate_report_mode", "auto"),
        patch.object(consumers, "build_and_persist_brief", new=AsyncMock(return_value=False)),
        patch.object(jobs, "run_iterate_report", new_callable=AsyncMock) as score,
        pytest.raises(ValueError, match="persist failed"),
    ):
        await IterateConsumer(ctx).handle(_iterate_event())
    score.assert_not_awaited()
    bus.publish.assert_not_awaited()
