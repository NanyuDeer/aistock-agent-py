"""定时调度服务测试 — APScheduler 集成

验证：
- get_scheduler 返回单例
- start_scheduler 注册 4 个定时任务（morning/review/snapshot/iterate）
- _run_morning_task 非交易日跳过、交易日执行
- _run_snapshot_task 调用 build_snapshot()
- _run_iterate_task 调用 iterate.run()

mock 路径说明：
- morning_agent / review_agent / iterate_agent 均在对应 task 函数内部
  import（from aistock_agent.agents.workers import <module>），因此通过
  patch.object(<module>, "run", ...) 替换模块的 run 属性。
- build_snapshot 在 _run_snapshot_task 函数内部 import
  （from aistock_agent.domain.attribution.snapshot_builder import build_snapshot），
  patch import 源 aistock_agent.domain.attribution.snapshot_builder.build_snapshot 即生效。
- is_trading_day 在 scheduler 模块顶部 import，patch
  aistock_agent.domain.jobs.is_trading_day。
"""

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.domain import jobs
from aistock_agent.domain.jobs import register_all_jobs


@pytest.fixture(autouse=True)
def _reset_scheduler_singleton():
    """每个测试后清理 scheduler 单例，避免跨测试状态泄漏。"""
    yield
    try:
        from aistock_agent.common.scheduler import shutdown_scheduler

        shutdown_scheduler()
    except Exception:
        pass


def test_get_scheduler_returns_singleton():
    """get_scheduler 返回同一实例（单例）"""
    from aistock_agent.common.scheduler import get_scheduler, shutdown_scheduler

    s1 = get_scheduler()
    s2 = get_scheduler()
    assert s1 is s2
    shutdown_scheduler()


@pytest.mark.asyncio
async def test_start_scheduler_initializes_jobs():
    """start_scheduler 注册了 4 个定时任务"""
    from aistock_agent.common.scheduler import (
        get_scheduler,
        shutdown_scheduler,
        start_scheduler,
    )

    start_scheduler(register_all_jobs)
    scheduler = get_scheduler()
    jobs = scheduler.get_jobs()
    job_ids = [j.id for j in jobs]
    assert "morning_briefing" in job_ids
    assert "broadcast_chain" in job_ids
    assert "evening_chain" in job_ids
    assert "review_report" not in job_ids
    assert "snapshot_build" not in job_ids
    assert "iterate_analysis" not in job_ids
    assert {str(job.trigger.timezone) for job in jobs} == {"Asia/Shanghai"}
    shutdown_scheduler()


def test_start_scheduler_explicitly_passes_configured_timezone_to_cron() -> None:
    """CronTrigger 必须显式绑定调度配置时区，不能依赖进程本地时区。"""
    import asyncio

    from aistock_agent.common import scheduler

    # AsyncIOScheduler.start() 需要当前事件循环：同步测试里显式创建/清理，
    # 避免依赖前面 async 测试遗留的 loop 状态（全套运行时无当前 loop 会抛
    # "There is no current event loop"）。
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        with patch.object(
            scheduler.CronTrigger,
            "from_crontab",
            wraps=scheduler.CronTrigger.from_crontab,
        ) as from_crontab:
            # 同步测试里没有 running loop，AsyncIOScheduler.start() 会抛
            # RuntimeError: no running event loop（Python 3.13 get_running_loop）。
            # 本用例只断言 from_crontab 的 timezone 传参，start 打桩为 no-op 即可，
            # 不影响断言语义（job 注册全部在 start() 之前完成）。
            with patch.object(scheduler.AsyncIOScheduler, "start"):
                scheduler.start_scheduler(register_all_jobs)

        # 本用例真正要守的是「每个 CronTrigger 都显式绑定配置时区」（见下方断言）。
        # 原先此处硬编码 job 数量（21）+ 手写拆分明细，每新增一个调度项就要改一次、
        # 且明细会随之失真（2026-10 即因新增 impact_sectors_precompute 而失败）。
        # 改为断言**不变式**：scheduler.py 中所有 add_job 的触发器均由
        # CronTrigger.from_crontab 构造（该文件无其它触发器类型），故
        # 「注册 job 数 == from_crontab 调用数」。这样新增 job 不必再改本用例，
        # 而「某个 job 漏传 timezone」仍会被下面那条断言抓住。
        registered_jobs = scheduler.get_scheduler().get_jobs()
        assert from_crontab.call_count == len(registered_jobs) > 0
        assert all(
            call.kwargs["timezone"] == scheduler.settings.scheduler_timezone
            for call in from_crontab.call_args_list
        )
    finally:
        scheduler.shutdown_scheduler()
        loop.close()
        asyncio.set_event_loop(None)


def test_qa_mode_hard_disables_scheduler_even_if_scheduler_enabled(monkeypatch) -> None:
    """QA_MODE=true 不得依赖另一个环境变量才能避免真实上游任务。"""
    from aistock_agent.common import scheduler

    monkeypatch.setattr(scheduler.settings, "qa_mode", "true")
    monkeypatch.setattr(scheduler.settings, "scheduler_enabled", True)

    scheduler.start_scheduler(register_all_jobs)

    assert scheduler.get_scheduler().get_jobs() == []
    assert scheduler.get_scheduler().running is False


@pytest.mark.asyncio
async def test_morning_task_skips_non_trading_day():
    """非交易日跳过晨报生成"""
    from aistock_agent.domain.jobs import _run_morning_task

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=False):
        # morning_agent 在函数内 import，patch import 源模块
        with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
            await _run_morning_task()
            mock_agent.run.assert_not_called()


@pytest.mark.asyncio
async def test_morning_task_runs_on_trading_day():
    """交易日正常执行晨报生成"""
    from aistock_agent.domain.jobs import _run_morning_task

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
        # morning_agent 在函数内 import，patch import 源模块
        with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
            mock_agent.run = AsyncMock(return_value={"final_response": "晨报内容"})
            await _run_morning_task()
            mock_agent.run.assert_called_once()


@pytest.mark.asyncio
async def test_morning_task_passes_the_same_shanghai_date_to_session_and_report():
    """交易日判断和晨报状态必须使用同一个上海自然日。"""
    from datetime import date

    from aistock_agent.domain.jobs import _run_morning_task

    shanghai_date = date(2026, 7, 24)
    with (
        patch("aistock_agent.domain.jobs.shanghai_today", return_value=shanghai_date),
        patch("aistock_agent.domain.jobs.is_trading_day", return_value=True),
        patch("aistock_agent.agents.workers.morning", create=True) as mock_agent,
    ):
        mock_agent.run = AsyncMock(return_value={"final_response": "晨报内容"})
        await _run_morning_task()

    state = mock_agent.run.await_args.args[0]
    assert state["session_id"] == "scheduled_morning_2026-07-24"
    assert state["report_date"] == "2026-07-24"


@pytest.mark.asyncio
@patch("aistock_agent.domain.attribution.snapshot_builder.build_snapshot")
@patch("aistock_agent.domain.jobs.is_trading_day", return_value=True)
async def test_scheduler_snapshot_task_calls_build_snapshot(mock_trading, mock_build):
    """_run_snapshot_task 调用 build_snapshot()"""
    from aistock_agent.domain.jobs import _run_snapshot_task

    mock_build.return_value = {"date": "2026-07-08", "error": None}
    await _run_snapshot_task()
    mock_build.assert_called_once()


@pytest.mark.asyncio
@patch("aistock_agent.domain.jobs.is_trading_day", return_value=True)
async def test_scheduler_iterate_task_calls_iterate_agent(mock_trading):
    """_run_iterate_task 调用 iterate.run()"""
    from aistock_agent.agents.workers import iterate as iterate_module
    from aistock_agent.domain.jobs import _run_iterate_task

    with patch.object(iterate_module, "run", new_callable=AsyncMock) as mock_run:
        mock_run.return_value = {"final_response": '{"status": "normal"}'}
        await _run_iterate_task()
    mock_run.assert_called_once()


@pytest.mark.asyncio
async def test_evening_chain_persists_each_artifact_before_next_step() -> None:
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            {
                "id": 1,
                "report_type": "review",
                "status": "completed",
                "data_source": "review_agent",
                "created_at": "2026-07-24T15:30:00+08:00",
                "content": {"text": "saved"},
            },
            {
                "id": 2,
                "report_type": "market_snapshot",
                "status": "completed",
                "data_source": "snapshot_builder",
                "created_at": "2026-07-24T15:35:00+08:00",
                "content": {"text": "snapshot"},
            },
            {
                "id": 3,
                "report_type": "iterate",
                "status": "completed",
                "data_source": "iterate_analyzer",
                "created_at": "2026-07-24T15:40:00+08:00",
                "content": {"text": '{"status": "normal"}'},
            },
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": "2026-07-24", "summary": "snapshot"},
        ) as snapshot,
        patch.object(
            iterate,
            "run",
            new=AsyncMock(return_value={"final_response": '{"status": "normal"}'}),
        ),
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(
            broadcast,
            "run",
            new=AsyncMock(return_value={"final_response": "broadcast"}),
        ) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    snapshot.assert_called_once_with("2026-07-24")
    assert api.save_analysis_report.await_args_list[0].kwargs["report_type"] == "market_snapshot"
    assert api.save_analysis_report.await_args_list[1].kwargs["report_type"] == "iterate"
    assert api.save_analysis_report.await_args_list[0].kwargs["data_source"] == "snapshot_builder"
    assert api.save_analysis_report.await_args_list[1].kwargs["data_source"] == "iterate_analyzer"
    assert [call.args[0] for call in api.get_analysis_report.await_args_list] == [
        "review",
        "market_snapshot",
        "iterate",
    ]
    build_brief.assert_awaited_once_with("evening", "2026-07-24")
    state = run_broadcast.await_args.args[0]
    assert state["brief_type"] == "evening"
    assert state["report_date"] == "2026-07-24"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "review_report",
    [
        None,
        {
            "id": 1,
            "report_type": "review",
            "status": "completed",
            "data_source": "review_agent",
            "created_at": "2026-07-24T15:30:00+08:00",
            "content": {},
        },
    ],
)
async def test_evening_chain_stops_when_review_is_missing_or_incomplete(
    review_report: object,
) -> None:
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value=review_report)
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch("aistock_agent.domain.attribution.snapshot_builder.build_snapshot") as snapshot,
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(
            broadcast,
            "run",
            new=AsyncMock(return_value={"final_response": "broadcast"}),
        ) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    snapshot.assert_not_called()
    build_brief.assert_not_awaited()
    run_broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_chain_skips_snapshot_when_review_artifact_is_not_traceable() -> None:
    """失败的复盘记录不是可驱动快照的已完成工件。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        return_value={
            "id": 42,
            "report_type": "review",
            "status": "failed",
            "data_source": "review_agent",
            "created_at": "2026-07-24T15:30:00+08:00",
            "content": {"text": "review"},
        }
    )
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch("aistock_agent.domain.attribution.snapshot_builder.build_snapshot") as snapshot,
        patch.object(iterate, "run", new=AsyncMock()) as run_iterate,
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(broadcast, "run", new=AsyncMock()) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    snapshot.assert_not_called()
    run_iterate.assert_not_awaited()
    build_brief.assert_not_awaited()
    run_broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_morning_broadcast_chain_persists_brief_before_broadcast() -> None:
    from datetime import date

    from aistock_agent.agents.workers import broadcast, hot_burst, morning, wind_leader

    build_brief = AsyncMock(return_value=True)
    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(morning, "run", new=AsyncMock(return_value={"final_response": "morning"})),
        patch.object(wind_leader, "run", new=AsyncMock(return_value={"final_response": "wind"})),
        patch.object(hot_burst, "run", new=AsyncMock(return_value={"final_response": "burst"})),
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(
            broadcast,
            "run",
            new=AsyncMock(return_value={"final_response": "broadcast"}),
        ) as run_broadcast,
    ):
        await jobs._run_broadcast_task()

    build_brief.assert_awaited_once_with("morning", "2026-07-24")
    state = run_broadcast.await_args.args[0]
    assert state["brief_type"] == "morning"
    assert state["report_date"] == "2026-07-24"


@pytest.mark.asyncio
@pytest.mark.parametrize("iterate_status", ("error", "skip"))
async def test_evening_chain_does_not_persist_invalid_iterate_artifact(
    iterate_status: str,
) -> None:
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            {
                "id": 1,
                "report_type": "review",
                "status": "completed",
                "data_source": "review_agent",
                "created_at": "2026-07-24T15:30:00+08:00",
                "content": {"text": "review"},
            },
            {
                "id": 2,
                "report_type": "market_snapshot",
                "status": "completed",
                "data_source": "snapshot_builder",
                "created_at": "2026-07-24T15:35:00+08:00",
                "content": {"text": "snapshot"},
            },
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": "2026-07-24"},
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(return_value={"final_response": f'{{"status": "{iterate_status}"}}'}),
        ),
        patch.object(
            jobs, "build_and_persist_brief", new=AsyncMock(return_value=True)
        ) as build_brief,
        patch.object(broadcast, "run", new=AsyncMock()) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    persisted_types = [
        call.kwargs["report_type"] for call in api.save_analysis_report.await_args_list
    ]
    assert persisted_types == ["market_snapshot"]
    # 正式简报必须已落库才能开始评估。原有的失败停播条件保持不变。
    build_brief.assert_awaited_once_with("evening", "2026-07-24")
    run_broadcast.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_chain_skips_error_snapshot_and_iterate() -> None:
    """缺少上游事实的快照不能持久化为有效工件，也不能驱动迭代。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        return_value={
            "id": 1,
            "report_type": "review",
            "status": "completed",
            "data_source": "review_agent",
            "created_at": "2026-07-24T15:30:00+08:00",
            "content": {"text": "review"},
        }
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"error": "missing_reports"},
        ),
        patch.object(iterate, "run", new=AsyncMock()) as run_iterate,
        patch.object(jobs, "build_and_persist_brief", build_brief),
    ):
        await jobs._run_evening_chain_task()

    api.save_analysis_report.assert_not_awaited()
    run_iterate.assert_not_awaited()
    build_brief.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [None, {"id": 2}])
async def test_evening_chain_stops_when_snapshot_is_not_traceable(
    saved: object,
) -> None:
    """快照保存失败或回读后不可追溯时，不生成晚报。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    review_report = {
        "id": 1,
        "report_type": "review",
        "status": "completed",
        "data_source": "review_agent",
        "created_at": "2026-07-24T15:30:00+08:00",
        "content": {"text": "review"},
    }
    api = MagicMock()
    api.get_analysis_report = AsyncMock(side_effect=[review_report, None])
    api.save_analysis_report = AsyncMock(return_value=saved)
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": "2026-07-24", "summary": "snapshot"},
        ),
        patch.object(iterate, "run", new=AsyncMock()) as run_iterate,
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(broadcast, "run", new=AsyncMock()) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    run_iterate.assert_not_awaited()
    build_brief.assert_not_awaited()
    run_broadcast.assert_not_awaited()
    expected_reads = 1 if saved is None else 2
    assert api.get_analysis_report.await_count == expected_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [None, {"id": 3}])
async def test_evening_chain_stops_when_iterate_is_not_traceable(
    saved: object,
) -> None:
    """迭代保存失败或回读后不可追溯时，不生成晚报。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            {
                "id": 1,
                "report_type": "review",
                "status": "completed",
                "data_source": "review_agent",
                "created_at": "2026-07-24T15:30:00+08:00",
                "content": {"text": "review"},
            },
            {
                "id": 2,
                "report_type": "market_snapshot",
                "status": "completed",
                "data_source": "snapshot_builder",
                "created_at": "2026-07-24T15:35:00+08:00",
                "content": {"text": "snapshot"},
            },
            None,
        ]
    )
    api.save_analysis_report = AsyncMock(side_effect=[{"id": 2}, saved])
    build_brief = AsyncMock(return_value=True)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": "2026-07-24", "summary": "snapshot"},
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(return_value={"final_response": '{"status": "normal"}'}),
        ),
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(broadcast, "run", new=AsyncMock()) as run_broadcast,
    ):
        await jobs._run_evening_chain_task()

    # 正式简报必须已落库才能开始评估。原有的失败停播条件保持不变。
    build_brief.assert_awaited_once_with("evening", "2026-07-24")
    run_broadcast.assert_not_awaited()
    expected_reads = 2 if saved is None else 3
    assert api.get_analysis_report.await_count == expected_reads


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("id", 0),
        ("report_type", "wrong"),
        ("status", "failed"),
        ("data_source", ""),
        ("created_at", ""),
        ("content", {}),
    ],
)
def test_traceable_report_validation_rejects_invalid_required_fields(
    field: str,
    invalid_value: object,
) -> None:
    from aistock_agent.domain.jobs import _is_traceable_completed_report

    report: dict[str, object] = {
        "id": 1,
        "report_type": "iterate",
        "status": "completed",
        "data_source": "iterate_analyzer",
        "created_at": "2026-07-24T15:40:00+08:00",
        "content": {"text": "iterate"},
    }
    report[field] = invalid_value

    assert _is_traceable_completed_report(report, "iterate") is False


# ── 事件传导触发归属：中台为主，晨报仅事件库为空时兜底（I4） ──


@pytest.mark.asyncio
async def test_morning_task_no_longer_triggers_event_conduction():
    """事件库非空且当日已有传导报告时晨报不直接触发事件传导。

    I4 放宽后（H7，2026-08-13）：仅库非空不再足以抑制兜底，还需当日传导报告
    已落库（has_conduction=True）或中台已标记。本用例以"传导报告已存在"为
    抑制条件，断言晨报不触发（中台负责，防同批事件双跑）。
    """
    import asyncio

    from aistock_agent.domain.jobs import _run_morning_task

    major_events = [
        {"title": "美联储加息", "summary": "加息25bp"},
        {"title": "通胀数据公布", "summary": "CPI 3.2%"},
    ]
    morning_result = {
        "final_response": '{"display_report": {}}',
        "analysis_reports": {"major_events": major_events},
    }

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
        with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
            mock_agent.run = AsyncMock(return_value=morning_result)
            with patch(
                "aistock_agent.domain.event.event_store.load_event_scrape",
                new=AsyncMock(return_value=[{"event_id": "e1", "title": "存量重大事件"}]),
            ), patch(
                # 当日传导报告已存在（has_conduction=True → 抑制兜底）
                "aistock_agent.domain.jobs.node_api.list_analysis_reports",
                new=AsyncMock(return_value=[{"id": 1}]),
            ), patch(
                "aistock_agent.memory.cache.redis_pool.RedisPool"
            ) as mock_pool, patch(
                "aistock_agent.domain.jobs._run_event_analysis_pipeline_task",
                new_callable=AsyncMock,
            ) as mock_pipeline:
                fake_client = AsyncMock()
                fake_client.get = AsyncMock(return_value=None)  # 未标记
                mock_pool.get_client = AsyncMock(return_value=fake_client)
                await _run_morning_task()
                await asyncio.sleep(0.1)

    mock_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_morning_task_no_major_events_no_conduction():
    """无 major_events 时不触发事件传导（无论事件库是否为空）。"""
    import asyncio

    from aistock_agent.domain.jobs import _run_morning_task

    morning_result = {
        "final_response": '{"display_report": {}}',
        "analysis_reports": {"major_events": []},
    }

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
        with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
            mock_agent.run = AsyncMock(return_value=morning_result)
            with patch(
                "aistock_agent.domain.event.event_store.load_event_scrape",
                new=AsyncMock(return_value=[]),
            ), patch(
                "aistock_agent.domain.jobs._run_event_analysis_pipeline_task",
                new_callable=AsyncMock,
            ) as mock_pipeline:
                await _run_morning_task()
                await asyncio.sleep(0.1)

    mock_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_morning_task_falls_back_to_conduction_when_event_store_empty():
    """I4 兜底：当日事件库为空 且 晨报产出 major_events（自主检索兜底）→
    降级 fire-and-forget 触发事件传导（中台抓取全部失败时的安全网）。"""
    import asyncio

    from aistock_agent.domain.jobs import _run_morning_task

    major_events = [
        {"title": "美联储加息", "summary": "加息25bp"},
        {"title": "通胀数据公布", "summary": "CPI 3.2%"},
    ]
    morning_result = {
        "final_response": '{"display_report": {}}',
        "analysis_reports": {"major_events": major_events},
    }

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
        with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
            mock_agent.run = AsyncMock(return_value=morning_result)
            with patch(
                "aistock_agent.domain.event.event_store.load_event_scrape",
                new=AsyncMock(return_value=[]),
            ), patch(
                # 无当日传导报告（I4 放宽后 has_conduction=False 同样触发兜底）
                "aistock_agent.domain.jobs.node_api.list_analysis_reports",
                new=AsyncMock(return_value=[]),
            ), patch(
                "aistock_agent.memory.cache.redis_pool.RedisPool"
            ) as mock_pool, patch(
                "aistock_agent.domain.jobs._run_event_analysis_pipeline_task",
                new_callable=AsyncMock,
            ) as mock_pipeline:
                fake_client = AsyncMock()
                fake_client.get = AsyncMock(return_value=None)  # 未标记
                mock_pool.get_client = AsyncMock(return_value=fake_client)
                await _run_morning_task()
                # fire-and-forget：等待后台 task 完成再断言
                await asyncio.sleep(0.1)

    mock_pipeline.assert_awaited_once_with(major_events)


@pytest.mark.asyncio
async def test_morning_task_skips_fallback_when_major_events_not_list():
    """I4 边界：analysis_reports 缺失 / major_events 非 list → 不触发兜底。"""
    import asyncio

    from aistock_agent.domain.jobs import _run_morning_task

    for analysis_reports in (None, {"major_events": "not-a-list"}):
        morning_result = {
            "final_response": '{"display_report": {}}',
            "analysis_reports": analysis_reports,
        }
        with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
            with patch("aistock_agent.agents.workers.morning", create=True) as mock_agent:
                mock_agent.run = AsyncMock(return_value=morning_result)
                with patch(
                    "aistock_agent.domain.jobs._run_event_analysis_pipeline_task",
                    new_callable=AsyncMock,
                ) as mock_pipeline:
                    await _run_morning_task()
                    await asyncio.sleep(0.1)
        mock_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_event_analysis_pipeline_task_delegates_to_pipeline():
    """_run_event_analysis_pipeline_task 保留供中台复用：委托 pipeline 执行。"""
    from aistock_agent.domain.jobs import _run_event_analysis_pipeline_task

    major_events = [{"title": "央行降准", "summary": "降准0.5个百分点"}]
    with patch(
        "aistock_agent.domain.event.event_analysis_pipeline.run_event_analysis_pipeline",
        new_callable=AsyncMock,
    ) as mock_pipeline:
        await _run_event_analysis_pipeline_task(major_events)

    mock_pipeline.assert_awaited_once_with(major_events)


# ── schema 2.0 持久化契约：market_snapshot / iterate 不得写入原始 JSON ──


def _traceable_report(
    report_type: str, report_id: int, content: dict[str, object]
) -> dict[str, object]:
    """构造可追溯的已完成持久化行。"""
    return {
        "id": report_id,
        "report_type": report_type,
        "status": "completed",
        "data_source": f"{report_type}_source",
        "created_at": "2026-07-24T15:30:00+08:00",
        "content": content,
    }


@pytest.mark.asyncio
async def test_evening_chain_persists_market_snapshot_with_controlled_brief_summary() -> None:
    """market_snapshot 只能持久化由允许指标构造的 brief_summary.v1。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    snapshot_payload = {
        "date": "2026-07-24",
        "dimension_1_coverage": {
            "hit_rate": 0.72,
            "new_coverage_rate": 0.15,
            "overlap_hits": [],
            "missing_in_morning": [],
            "over_focused": [],
        },
    }
    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            _traceable_report("review", 1, {"text": "review"}),
            _traceable_report("market_snapshot", 2, {"text": "should-not-be-used"}),
            _traceable_report("iterate", 3, {"text": '{"status": "normal"}'}),
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value=snapshot_payload,
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(
                return_value={"final_response": '{"status": "normal", "summary": "今日无显著异常"}'}
            ),
        ),
        patch.object(jobs, "build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(broadcast, "run", new=AsyncMock()),
    ):
        await jobs._run_evening_chain_task()

    snapshot_call = api.save_analysis_report.await_args_list[0]
    assert snapshot_call.kwargs["report_type"] == "market_snapshot"
    content = snapshot_call.kwargs["content"]
    summary = content["brief_summary"]
    assert summary["schema_version"] == "brief_summary.v1"
    assert summary["summary"] == "市场快照（2026-07-24）：板块命中率 0.72，新覆盖率 0.15"
    assert content["snapshot"] == snapshot_payload
    assert "text" not in content


@pytest.mark.asyncio
async def test_evening_chain_persists_iterate_with_controlled_brief_summary() -> None:
    """iterate 只能持久化由状态和合法维度构造的 brief_summary.v1。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    iterate_summary = "维度二方向-强度偏差触发，建议复核晨报板块打分"
    iterate_payload = {
        "date": "2026-07-24",
        "status": "alert",
        "summary": iterate_summary,
        "triggered_dimensions": ["dimension_2"],
    }
    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            _traceable_report("review", 1, {"text": "review"}),
            _traceable_report("market_snapshot", 2, {"text": "snapshot"}),
            _traceable_report("iterate", 3, {"text": "should-not-be-used"}),
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={
                "date": "2026-07-24",
                "dimension_1_coverage": {"hit_rate": 0.5, "new_coverage_rate": 0.1},
            },
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(
                return_value={"final_response": json.dumps(iterate_payload, ensure_ascii=False)}
            ),
        ),
        patch.object(jobs, "build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(broadcast, "run", new=AsyncMock()),
    ):
        await jobs._run_evening_chain_task()

    iterate_call = api.save_analysis_report.await_args_list[1]
    assert iterate_call.kwargs["report_type"] == "iterate"
    content = iterate_call.kwargs["content"]
    assert content["brief_summary"]["schema_version"] == "brief_summary.v1"
    assert content["brief_summary"]["summary"] == "检测到异常维度：dimension_2"
    assert content["iterate_payload"] == iterate_payload
    assert "text" not in content


@pytest.mark.asyncio
async def test_evening_chain_ignores_missing_llm_summary_for_legal_iterate_alert() -> None:
    """合法 alert 不依赖 LLM summary，仍由受控维度产生 Brief 摘要。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    iterate_payload = {
        "date": "2026-07-24",
        "status": "alert",
        "triggered_dimensions": ["dimension_2"],
    }
    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            _traceable_report("review", 1, {"text": "review"}),
            _traceable_report("market_snapshot", 2, {"text": "snapshot"}),
            _traceable_report("iterate", 3, {"text": "should-not-be-used"}),
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={
                "date": "2026-07-24",
                "dimension_1_coverage": {"hit_rate": 0.5, "new_coverage_rate": 0.1},
            },
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(
                return_value={"final_response": json.dumps(iterate_payload, ensure_ascii=False)}
            ),
        ),
        patch.object(jobs, "build_and_persist_brief", new=AsyncMock(return_value=True)),
        patch.object(broadcast, "run", new=AsyncMock()),
    ):
        await jobs._run_evening_chain_task()

    iterate_call = api.save_analysis_report.await_args_list[1]
    content = iterate_call.kwargs["content"]
    assert content["brief_summary"]["summary"] == "检测到异常维度：dimension_2"
    assert "text" not in content


def test_extract_snapshot_summary_returns_empty_for_invalid_payload() -> None:
    """缺少 dimension_1_coverage 或指标类型不对时返回空字符串，触发 Brief 降级。"""
    from aistock_agent.domain.jobs import _extract_snapshot_summary

    assert _extract_snapshot_summary(None) == ""
    assert _extract_snapshot_summary({"date": "2026-07-24"}) == ""
    assert _extract_snapshot_summary({
        "date": "2026-07-24",
        "dimension_1_coverage": {},
    }) == ""
    assert _extract_snapshot_summary({
        "date": "2026-07-24",
        "dimension_1_coverage": {"hit_rate": "not-a-number", "new_coverage_rate": 0.1},
    }) == ""
    # bool 不是合法指标（Python 中 bool 是 int 子类，需显式排除）
    assert _extract_snapshot_summary({
        "date": "2026-07-24",
        "dimension_1_coverage": {"hit_rate": True, "new_coverage_rate": 0.1},
    }) == ""


def test_extract_iterate_summary_ignores_llm_summary_and_rejects_invalid_state() -> None:
    """iterate normal 固定摘要，未知状态或非法维度不得构成 Brief 事实。"""
    from aistock_agent.domain.jobs import _extract_iterate_summary

    assert _extract_iterate_summary(None) == ""
    assert _extract_iterate_summary({"status": "alert"}) == ""
    assert _extract_iterate_summary({"status": "normal", "summary": ""}) == ""
    assert _extract_iterate_summary(
        {"status": "normal", "summary": "LLM 改写", "triggered_dimensions": []}
    ) == "今日无显著异常"
    assert _extract_iterate_summary({"status": "skip", "summary": "今日无显著异常"}) == ""
    assert _extract_iterate_summary({"status": "alert", "triggered_dimensions": ["unknown"]}) == ""


# ── 事件驱动 evening_chain 重构测试 ──


@pytest.mark.asyncio
async def test_publish_review_quick_event_publishes_to_event_bus():
    """_publish_review_quick_event 成功发布事件。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.domain.jobs import _publish_review_quick_event

    mock_bus = AsyncMock()
    mock_bus.publish = AsyncMock(return_value="evt-1")

    with patch(
        "aistock_agent.domain.jobs._get_event_bus",
        new_callable=AsyncMock,
        return_value=mock_bus,
    ):
        with patch("aistock_agent.domain.jobs.is_trading_day", return_value=True):
            with patch("aistock_agent.domain.jobs.shanghai_today") as mock_today:
                from datetime import date
                mock_today.return_value = date(2026, 7, 30)
                await _publish_review_quick_event()

    mock_bus.publish.assert_called_once()
    call_args = mock_bus.publish.call_args
    assert call_args[0][0] == "review_quick"
    assert call_args[1]["payload"]["report_date"] == "2026-07-30"


@pytest.mark.asyncio
async def test_publish_review_quick_event_skips_non_trading_day():
    """非交易日跳过。"""
    from unittest.mock import patch

    from aistock_agent.domain.jobs import _publish_review_quick_event

    with patch("aistock_agent.domain.jobs.is_trading_day", return_value=False):
        await _publish_review_quick_event()  # 不应抛异常


def test_is_full_review_report_detects_data_source_and_snapshot_kind():
    from aistock_agent.domain.jobs import _is_full_review_report

    assert _is_full_review_report({"data_source": "review_agent_full"})
    assert _is_full_review_report(
        {"content": {"market_trace": {"snapshot": {"snapshot_kind": "full"}}}}
    )
    assert not _is_full_review_report({"data_source": "review_agent_quick"})
    assert not _is_full_review_report(None)


@pytest.mark.asyncio
async def test_retry_review_full_skips_when_full_already_exists():
    """18:45 重试：已有 full 报告时不重复发布。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.domain.jobs import _retry_review_full_event

    mock_bus = AsyncMock()
    with (
        patch("aistock_agent.domain.jobs.is_trading_day", return_value=True),
        patch("aistock_agent.domain.jobs.shanghai_today") as mock_today,
        patch(
            "aistock_agent.domain.jobs.node_api.get_analysis_report_quiet",
            new_callable=AsyncMock,
            return_value={"data_source": "review_agent_full"},
        ),
        patch(
            "aistock_agent.domain.jobs._get_event_bus",
            new_callable=AsyncMock,
            return_value=mock_bus,
        ),
    ):
        from datetime import date
        mock_today.return_value = date(2026, 7, 30)
        await _retry_review_full_event()

    mock_bus.publish.assert_not_called()


@pytest.mark.asyncio
async def test_retry_review_full_publishes_when_only_quick_exists():
    """18:45 重试：只有 quick 报告时补发 review_full。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.domain.jobs import _retry_review_full_event

    mock_bus = AsyncMock()
    mock_bus.publish = AsyncMock(return_value="evt-retry")
    with (
        patch("aistock_agent.domain.jobs.is_trading_day", return_value=True),
        patch("aistock_agent.domain.jobs.shanghai_today") as mock_today,
        patch(
            "aistock_agent.domain.jobs.node_api.get_analysis_report_quiet",
            new_callable=AsyncMock,
            return_value={"data_source": "review_agent_quick"},
        ),
        patch(
            "aistock_agent.domain.jobs._get_event_bus",
            new_callable=AsyncMock,
            return_value=mock_bus,
        ),
    ):
        from datetime import date
        mock_today.return_value = date(2026, 7, 30)
        await _retry_review_full_event()

    mock_bus.publish.assert_called_once()
    assert mock_bus.publish.call_args[0][0] == "review_full"
    assert mock_bus.publish.call_args[1]["event_id"] == "review_full_retry_2026-07-30"


@pytest.mark.asyncio
async def test_check_review_full_1900_alerts_when_missing():
    """19:00 仍无 full → 显式 error（不静默把 quick 当权威）。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.domain import jobs

    with (
        patch("aistock_agent.domain.jobs.is_trading_day", return_value=True),
        patch("aistock_agent.domain.jobs.shanghai_today") as mock_today,
        patch(
            "aistock_agent.domain.jobs.node_api.get_analysis_report_quiet",
            new_callable=AsyncMock,
            return_value={"data_source": "review_agent_quick"},
        ),
        patch.object(jobs, "logger") as mock_logger,
    ):
        from datetime import date
        mock_today.return_value = date(2026, 7, 30)
        await jobs._check_review_full_1900()

    mock_logger.error.assert_called_once()
    assert mock_logger.error.call_args[0][0] == "review_full_missing_at_1900"


def _scheduler_settings_mock(**overrides):
    """构造 ``services.scheduler.settings`` 的 MagicMock。

    先把 ``config.Settings`` 中**全部** ``scheduler_*_cron`` 按真实默认值填好，
    再套用 overrides。原因：漏配某个 cron 时，MagicMock 属性会被当作字符串传进
    ``CronTrigger.from_crontab``，其内部对表达式做 ``len(expr.split())`` 得到 0 →
    ``ValueError: Wrong number of fields; got 0, expected 5``
    （2026-10 即因新增 ``scheduler_impact_sectors_precompute_cron`` 而失败）。
    改为从真实默认值自动填充后，以后新增调度项无需再逐个补 fixture。
    """
    from unittest.mock import MagicMock

    from aistock_agent.config import Settings

    mock = MagicMock()
    for name, field in Settings.model_fields.items():
        if (
            name.startswith("scheduler_")
            and name.endswith("_cron")
            and isinstance(field.default, str)
        ):
            setattr(mock, name, field.default)
    mock.scheduler_timezone = Settings.model_fields["scheduler_timezone"].default
    for key, value in overrides.items():
        setattr(mock, key, value)
    return mock


def test_start_scheduler_registers_quick_full_crons_when_enabled():
    """quick_snapshot_enabled=True 时注册 review_quick/review_full cron。"""
    from unittest.mock import MagicMock, patch

    from aistock_agent.common.scheduler import start_scheduler

    mock_scheduler = MagicMock()
    mock_settings = _scheduler_settings_mock(
        qa_mode_enabled=False,
        scheduler_enabled=True,
        quick_snapshot_enabled=True,
        scheduler_review_quick_cron="30 15 * * 0-4",
        scheduler_review_full_cron="30 20 * * 0-4",
    )
    with patch("aistock_agent.common.scheduler.get_scheduler", return_value=mock_scheduler):
        with (
            patch("aistock_agent.domain.jobs.settings", mock_settings),
            patch("aistock_agent.domain.jobs.settings", mock_settings),
        ):
            start_scheduler(register_all_jobs)

    job_ids = [call.kwargs["id"] for call in mock_scheduler.add_job.call_args_list]
    assert "review_quick" in job_ids
    assert "review_full" in job_ids
    assert "review_full_retry" in job_ids
    assert "review_full_1900_check" in job_ids
    assert "prediction_validate" in job_ids
    assert "attribution_feedback" in job_ids
    assert "event_scrape_daily" in job_ids
    assert "event_scrape_close" in job_ids
    assert "sentiment_temp" in job_ids
    assert "rhythm_master_after_close" in job_ids
    assert "rhythm_master_morning" in job_ids
    assert "rhythm_master_midday" in job_ids
    assert "sector_wind_prediction" in job_ids
    assert "evening_chain" not in job_ids


def test_start_scheduler_registers_legacy_evening_chain_when_disabled():
    """quick_snapshot_enabled=False 时保留旧 evening_chain。"""
    from unittest.mock import MagicMock, patch

    from aistock_agent.common.scheduler import start_scheduler

    mock_scheduler = MagicMock()
    mock_settings = _scheduler_settings_mock(
        qa_mode_enabled=False,
        scheduler_enabled=True,
        quick_snapshot_enabled=False,
        scheduler_review_cron="30 15 * * 0-4",
    )
    with patch("aistock_agent.common.scheduler.get_scheduler", return_value=mock_scheduler):
        with (
            patch("aistock_agent.domain.jobs.settings", mock_settings),
            patch("aistock_agent.domain.jobs.settings", mock_settings),
        ):
            start_scheduler(register_all_jobs)

    job_ids = [call.kwargs["id"] for call in mock_scheduler.add_job.call_args_list]
    assert "evening_chain" in job_ids
    assert "prediction_validate" in job_ids
    assert "event_scrape_daily" in job_ids
    assert "event_scrape_close" in job_ids
    assert "sentiment_temp" in job_ids
    assert "rhythm_master_after_close" in job_ids
    assert "rhythm_master_morning" in job_ids
    assert "rhythm_master_midday" in job_ids
    assert "sector_wind_prediction" in job_ids
    assert "review_quick" not in job_ids


# ── 手动补跑晚间链路（/admin/trigger/evening_chain 支持） ──


@pytest.mark.asyncio
async def test_evening_chain_explicit_report_date_skips_trading_day_check() -> None:
    """显式传 report_date 时跳过交易日检查（非交易日也执行完整链路）。"""
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import broadcast, iterate, review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(
        side_effect=[
            _traceable_report("review", 1, {"text": "review"}),
            _traceable_report("market_snapshot", 2, {"text": "snapshot"}),
            _traceable_report("iterate", 3, {"text": '{"status": "normal"}'}),
        ]
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    build_brief = AsyncMock(return_value=True)

    with (
        # 非交易日：只有显式传日期的手动补跑才允许执行
        patch.object(jobs, "is_trading_day", return_value=False),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
        patch(
            "aistock_agent.domain.attribution.snapshot_builder.build_snapshot",
            return_value={"date": "2026-07-24", "summary": "snapshot"},
        ),
        patch.object(
            iterate,
            "run",
            new=AsyncMock(return_value={"final_response": '{"status": "normal"}'}),
        ),
        patch.object(jobs, "build_and_persist_brief", build_brief),
        patch.object(broadcast, "run", new=AsyncMock()),
    ):
        result = await jobs._run_evening_chain_task(report_date="2026-07-24")

    assert result["status"] == "ok"
    assert result["report_date"] == "2026-07-24"
    assert result["stages"]["broadcast"] == "ok"
    build_brief.assert_awaited_once_with("evening", "2026-07-24")


@pytest.mark.asyncio
async def test_evening_chain_without_date_skips_non_trading_day() -> None:
    """缺省日期且非交易日时返回 skipped（原调度行为保持）。"""
    from datetime import date


    with (
        patch.object(jobs, "is_trading_day", return_value=False),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 26)),
    ):
        result = await jobs._run_evening_chain_task()

    assert result["status"] == "skipped"


@pytest.mark.asyncio
async def test_evening_chain_returns_failed_stage_when_review_invalid() -> None:
    """review 产物不可追溯时返回 failed + stage=review。"""
    from datetime import date
    from unittest.mock import MagicMock

    from aistock_agent.agents.workers import review

    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value=None)

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 7, 24)),
        patch.object(jobs, "node_api", api),
        patch.object(review, "run", new=AsyncMock(return_value={"final_response": "review"})),
    ):
        result = await jobs._run_evening_chain_task()

    assert result["status"] == "failed"
    assert result["stage"] == "review"


# ── 节奏大师手动补跑 target_date 覆盖（2026-09-19：重算 09-18 数据落回 09-18 键） ──


@pytest.mark.asyncio
async def test_dispatch_rhythm_master_explicit_target_date_writes_state() -> None:
    """显式 target_date 时写入 state 并透传给 worker.run()。"""
    from datetime import date

    import aistock_agent.agents.workers.rhythm_master as rhythm_master_module

    mock_run = AsyncMock(return_value={"analysis_reports": {"rhythm_master": {}}})
    captured = {}

    async def capture_run(state):
        captured["state"] = state
        return await mock_run(state)

    with (
        patch.object(rhythm_master_module, "run", new=capture_run),
        patch.object(jobs, "shanghai_today", return_value=date(2026, 9, 18)),
    ):
        await jobs._dispatch_rhythm_master("after_close", "2026-09-18", "2026-09-18")

    state = captured["state"]
    assert state["report_date"] == "2026-09-18"
    assert state["refresh_slot"] == "after_close"
    assert state["target_date"] == "2026-09-18"
    assert state["session_id"].endswith("_after_close")


@pytest.mark.asyncio
async def test_dispatch_rhythm_master_without_target_date_keeps_default() -> None:
    """缺省 target_date 时不写入 state（保留按 slot 推导的既有行为）。"""
    from datetime import date as _date

    import aistock_agent.agents.workers.rhythm_master as rhythm_master_module

    captured = {}

    async def capture_run(state):
        captured["state"] = state
        return {"analysis_reports": {"rhythm_master": {}}}

    with (
        patch.object(rhythm_master_module, "run", new=capture_run),
        patch.object(jobs, "shanghai_today", return_value=_date(2026, 9, 18)),
    ):
        await jobs._dispatch_rhythm_master("after_close", "2026-09-18")

    assert "target_date" not in captured["state"]


@pytest.mark.asyncio
async def test_heartbeat_records_timestamp_for_readiness():
    """心跳必须写入进程内时间戳：日志流中断时 /health/ready 仍能判断调度存活。

    2026-10-19 pm2 日志因磁盘写满（ENOSPC）中断，但调度实际仍在跑；只写日志的
    心跳会让人误判“调度停摆”，因此心跳戳不依赖日志落盘。
    """
    from aistock_agent.common import scheduler

    scheduler._scheduler_last_heartbeat = None
    started = time.time()
    await scheduler._scheduler_heartbeat()

    assert scheduler._scheduler_last_heartbeat is not None
    assert scheduler._scheduler_last_heartbeat >= started


@pytest.mark.asyncio
async def test_start_scheduler_marks_started_at():
    """成功 start 后记录启动时间，供 readiness 区分“未启动”与“已启动无心跳”。"""
    from aistock_agent.common import scheduler

    scheduler._scheduler_started_at = None
    scheduler.start_scheduler(register_all_jobs)
    try:
        assert scheduler._scheduler_started_at is not None
        assert scheduler.get_scheduler().running is True
    finally:
        # 在 loop 仍存活时 shutdown，避免单例绑定到已关闭的 loop 泄漏到后续测试
        scheduler.shutdown_scheduler()


@pytest.mark.asyncio
async def test_prediction_validate_scans_invalidation_before_verification():
    """16:00 验证任务顺序：先 scan_active_pending（标早退失效），再 run_once（到期验证）。"""
    from aistock_agent.domain.jobs import _run_prediction_validate_task
    from aistock_agent.domain.prediction import prediction_invalidation
    from aistock_agent.verification import prediction_validator

    order: list[str] = []

    async def _scan() -> list[str]:
        order.append("scan")
        return ["7"]

    async def _run_once() -> int:
        order.append("run_once")
        return 1

    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(prediction_invalidation, "scan_active_pending", new=_scan),
        patch.object(prediction_validator, "run_once", new=_run_once),
    ):
        await _run_prediction_validate_task()

    assert order == ["scan", "run_once"]


@pytest.mark.asyncio
async def test_prediction_validate_continues_when_invalidation_scan_raises():
    """scan_active_pending 异常不得阻断当期到期验证（失败隔离）。"""
    from aistock_agent.domain.jobs import _run_prediction_validate_task
    from aistock_agent.domain.prediction import prediction_invalidation
    from aistock_agent.verification import prediction_validator

    async def _scan() -> list[str]:
        raise RuntimeError("node_api down")

    run_once = AsyncMock(return_value=4)
    with (
        patch.object(jobs, "is_trading_day", return_value=True),
        patch.object(prediction_invalidation, "scan_active_pending", new=_scan),
        patch.object(prediction_validator, "run_once", new=run_once),
    ):
        await _run_prediction_validate_task()

    run_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_heartbeat_job_misfire_grace_is_extended():
    """心跳 job 也必须拿到 1h misfire grace。

    APScheduler 默认 1s：loop 繁忙时诊断 job 会被直接跳过（2026-10-22 生产日志
    “scheduler heartbeat ... was missed by 0:00:05” 即此因），从而制造“调度停摆”假象。
    """
    from aistock_agent.common import scheduler

    scheduler.start_scheduler(register_all_jobs)
    try:
        job = scheduler.get_scheduler().get_job("scheduler_heartbeat")
        assert job is not None
        assert job.misfire_grace_time == 3600
    finally:
        scheduler.shutdown_scheduler()
