"""任务 7 收尾：历史 review 重跑脚本 ``scripts/rerun_review_reports.py`` 单测。

覆盖：
- dry-run 只加载归档快照并打印计划，不触网、不写任何文件；
- execute 按日期升序、备份先于 run_review 写入、成功后校验五问并记录
  ``judgment_verification`` / ``stop_check`` 存在性；
- 五问校验失败标失败、按规则最多重试 2 次后继续下一日，汇总非 0 退出；
- 全程注入 mock fetcher/runner，不调用真实 LLM/DB/服务器。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import rerun_review_reports as rerun
from tests.unit.test_replay_review_chain import _fixture_payload_and_trace

FACTS_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "task7" / "facts"


def _valid_five_questions(date_str: str) -> dict[str, object]:
    """从 task7 fixture 构造指定日期的合法 five_questions payload。"""
    payload, _trace = _fixture_payload_and_trace()
    result = dict(payload)
    result["date"] = date_str
    return result


def _valid_report(
    date_str: str, *, report_id: int = 1, include_audit: bool = True
) -> dict[str, object]:
    five_questions = _valid_five_questions(date_str)
    if include_audit:
        five_questions["judgment_verification"] = {
            "judgment_id": "prev",
            "verdict": "correct",
        }
        five_questions["stop_check"] = {"passed": True}
    return {
        "id": report_id,
        "report_type": "review",
        "report_date": date_str,
        "content": {"five_questions": five_questions},
    }


# ============================================================================
# dry-run：只读归档快照，不触网、不落盘
# ============================================================================


def test_dry_run_loads_snapshots_sorted_and_does_not_fetch_or_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "out"
    fetcher = AsyncMock(side_effect=AssertionError("dry-run must not fetch"))
    runner = AsyncMock(side_effect=AssertionError("dry-run must not run review"))

    code = rerun.main(
        [
            "--dates",
            "2026-07-17,2026-07-15",
            "--facts-dir",
            str(FACTS_DIR),
            "--out-dir",
            str(out_dir),
        ],
        fetcher=fetcher,
        runner=runner,
        configure=False,
    )

    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == "dry-run"
    assert [item["date"] for item in plan["plan"]] == ["2026-07-15", "2026-07-17"]
    assert all(item["status"] == "ready" for item in plan["plan"])
    assert all(item["snapshot_kind"] == "quick" for item in plan["plan"])
    fetcher.assert_not_awaited()
    runner.assert_not_awaited()
    assert not out_dir.exists()


def test_dry_run_reports_missing_snapshot_as_failed_with_nonzero_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir = tmp_path / "out"
    code = rerun.main(
        [
            "--dates",
            "2026-07-14",
            "--facts-dir",
            str(FACTS_DIR),
            "--out-dir",
            str(out_dir),
        ],
        fetcher=AsyncMock(),
        runner=AsyncMock(),
        configure=False,
    )

    assert code == 1
    plan = json.loads(capsys.readouterr().out)
    assert plan["plan"][0]["status"] == "failed"
    assert "facts" in plan["plan"][0]["error"]
    assert not out_dir.exists()


def test_snapshot_kind_defaults_to_full_without_quick_marker() -> None:
    quick = SimpleNamespace(snapshot_id="trace-quick-20260717-abc")
    full = SimpleNamespace(snapshot_id="trace-20260717-abc")
    assert rerun.snapshot_kind_for(quick) == "quick"  # type: ignore[arg-type]
    assert rerun.snapshot_kind_for(full) == "full"  # type: ignore[arg-type]


# ============================================================================
# execute：备份先写、日期升序、校验与摘要
# ============================================================================


@pytest.mark.asyncio
async def test_execute_backs_up_first_runs_ascending_and_writes_summaries(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "out"
    reports: dict[str, dict[str, object] | None] = {
        "2026-07-15": {"id": 10, "content": {"display_report": {"summary": "old-15"}}},
        "2026-07-17": {"id": 17, "content": {"display_report": {"summary": "old-17"}}},
    }
    events: list[str] = []
    runner_calls: list[tuple[str, str]] = []
    backup_seen: dict[str, bool] = {}

    async def fetcher(date_str: str) -> dict[str, object] | None:
        events.append(f"fetch:{date_str}")
        return reports.get(date_str)

    async def runner(
        *, report_date: str, snapshot_kind: str, snapshot: object
    ) -> SimpleNamespace:
        events.append(f"run:{report_date}")
        runner_calls.append((report_date, snapshot_kind))
        # 备份必须先于 run_review 落盘
        backup_seen[report_date] = (out_dir / f"backup-{report_date}.json").exists()
        reports[report_date] = _valid_report(report_date, report_id=20)
        return SimpleNamespace(status="ok")

    async def init_pool() -> None:
        events.append("init")

    async def close_pool() -> None:
        events.append("close")

    summary = await rerun.execute_reruns(
        ["2026-07-17", "2026-07-15"],
        facts_dir=FACTS_DIR,
        out_dir=out_dir,
        fetcher=fetcher,
        runner=runner,
        init_pool=init_pool,
        close_pool=close_pool,
    )

    assert summary["ok"] is True
    assert summary["dates"] == ["2026-07-15", "2026-07-17"]
    assert summary["failed_dates"] == []
    assert [call[0] for call in runner_calls] == ["2026-07-15", "2026-07-17"]
    assert [call[1] for call in runner_calls] == ["quick", "quick"]
    assert backup_seen == {"2026-07-15": True, "2026-07-17": True}
    assert events[0] == "init" and events[-1] == "close"

    # 原行完整 JSON 备份
    backup = json.loads((out_dir / "backup-2026-07-15.json").read_text(encoding="utf-8"))
    assert backup == {"id": 10, "content": {"display_report": {"summary": "old-15"}}}

    daily = json.loads((out_dir / "summary-2026-07-15.json").read_text(encoding="utf-8"))
    assert daily["status"] == "ok"
    assert daily["attempts"] == 1
    assert daily["five_questions_check"]["ok"] is True
    assert daily["judgment_verification_present"] is True
    assert daily["stop_check_present"] is True
    assert daily["snapshot_kind"] == "quick"

    overall = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert overall["ok"] is True
    assert overall["failed_dates"] == []
    assert [item["date"] for item in overall["results"]] == ["2026-07-15", "2026-07-17"]


@pytest.mark.asyncio
async def test_execute_validation_failure_retries_twice_then_continues(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "out"
    reports: dict[str, dict[str, object] | None] = {
        "2026-07-15": {"id": 1, "content": {"display_report": {"summary": "old-15"}}},
        "2026-07-16": {"id": 2, "content": {"display_report": {"summary": "old-16"}}},
    }
    runner_counts: dict[str, int] = {}
    invalid_payload = _valid_five_questions("2026-07-15")
    for item in invalid_payload["questions_view"]:
        if isinstance(item, dict) and item.get("key") == "expectation":
            item["missing"] = []

    async def fetcher(date_str: str) -> dict[str, object] | None:
        return reports.get(date_str)

    async def runner(
        *, report_date: str, snapshot_kind: str, snapshot: object
    ) -> SimpleNamespace:
        runner_counts[report_date] = runner_counts.get(report_date, 0) + 1
        if report_date == "2026-07-15":
            reports[report_date] = {
                "id": 11,
                "content": {"five_questions": invalid_payload},
            }
        else:
            reports[report_date] = _valid_report(
                report_date, report_id=12, include_audit=False
            )
        return SimpleNamespace(status="ok")

    async def noop_pool() -> None:
        return None

    summary = await rerun.execute_reruns(
        ["2026-07-15", "2026-07-16"],
        facts_dir=FACTS_DIR,
        out_dir=out_dir,
        fetcher=fetcher,
        runner=runner,
        init_pool=noop_pool,
        close_pool=noop_pool,
    )

    assert summary["ok"] is False
    assert summary["failed_dates"] == ["2026-07-15"]
    assert runner_counts == {"2026-07-15": 3, "2026-07-16": 1}

    failed = json.loads((out_dir / "summary-2026-07-15.json").read_text(encoding="utf-8"))
    assert failed["status"] == "failed"
    assert failed["attempts"] == 3
    assert failed["five_questions_check"]["ok"] is False
    assert any("five_questions" in str(err) for err in failed["errors"])
    # 失败不删除备份
    assert (out_dir / "backup-2026-07-15.json").exists()

    good = json.loads((out_dir / "summary-2026-07-16.json").read_text(encoding="utf-8"))
    assert good["status"] == "ok"
    assert good["judgment_verification_present"] is False
    assert good["stop_check_present"] is False


@pytest.mark.asyncio
async def test_execute_runner_exception_is_retried_and_marks_failed(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "out"
    calls = 0

    async def fetcher(date_str: str) -> dict[str, object] | None:
        return None

    async def runner(
        *, report_date: str, snapshot_kind: str, snapshot: object
    ) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        raise RuntimeError("llm timeout")

    async def noop_pool() -> None:
        return None

    summary = await rerun.execute_reruns(
        ["2026-07-15"],
        facts_dir=FACTS_DIR,
        out_dir=out_dir,
        fetcher=fetcher,
        runner=runner,
        init_pool=noop_pool,
        close_pool=noop_pool,
    )

    assert summary["ok"] is False
    assert calls == 3
    failed = json.loads((out_dir / "summary-2026-07-15.json").read_text(encoding="utf-8"))
    assert failed["status"] == "failed"
    assert failed["attempts"] == 3
    assert any("llm timeout" in str(err) for err in failed["errors"])
    # 原行不存在时不伪造备份文件
    assert not (out_dir / "backup-2026-07-15.json").exists()


# ============================================================================
# main --execute：注入 fetcher/runner，退出码由校验结果决定
# ============================================================================


def test_main_execute_with_injected_runner_returns_nonzero_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    reports: dict[str, dict[str, object] | None] = {
        "2026-07-15": {"id": 1, "content": {"display_report": {"summary": "old"}}}
    }

    async def noop_pool() -> None:
        return None

    monkeypatch.setattr(rerun, "_default_init_pool", noop_pool)
    monkeypatch.setattr(rerun, "_default_close_pool", noop_pool)

    async def fetcher(date_str: str) -> dict[str, object] | None:
        return reports.get(date_str)

    async def runner(
        *, report_date: str, snapshot_kind: str, snapshot: object
    ) -> SimpleNamespace:
        reports[report_date] = _valid_report(report_date, report_id=2)
        return SimpleNamespace(status="degraded")

    code = rerun.main(
        [
            "--dates",
            "2026-07-15",
            "--facts-dir",
            str(FACTS_DIR),
            "--out-dir",
            str(out_dir),
            "--execute",
        ],
        fetcher=fetcher,
        runner=runner,
        configure=False,
    )

    assert code == 1
    overall = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert overall["ok"] is False
    assert overall["failed_dates"] == ["2026-07-15"]
    # run_review 非 ok 状态不得误判为成功
    failed = json.loads((out_dir / "summary-2026-07-15.json").read_text(encoding="utf-8"))
    assert failed["status"] == "failed"
    assert any("degraded" in str(err) for err in failed["errors"])


@pytest.mark.asyncio
async def test_default_pool_init_initializes_redis_and_closes_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 2026-12-19 生产事故：默认池初始化漏 RedisPool 会让 persist=True 写缓存 degraded。"""
    from aistock_agent.common.http_client import HttpClientPool
    from aistock_agent.memory.cache.redis_pool import RedisPool

    calls: list[str] = []

    async def fake_http_init(*, timeout: float) -> None:
        calls.append("http_init")

    async def fake_http_close() -> None:
        calls.append("http_close")

    async def fake_redis_init(url: str, max_connections: int = 20) -> None:
        calls.append("redis_init")

    async def fake_redis_close() -> None:
        calls.append("redis_close")

    monkeypatch.setattr(rerun, "load_env_files", lambda: None)
    monkeypatch.setattr(HttpClientPool, "init", fake_http_init)
    monkeypatch.setattr(HttpClientPool, "close", fake_http_close)
    monkeypatch.setattr(RedisPool, "init", fake_redis_init)
    monkeypatch.setattr(RedisPool, "close", fake_redis_close)

    await rerun._default_init_pool()
    await rerun._default_close_pool()

    assert calls == ["http_init", "redis_init", "redis_close", "http_close"]
