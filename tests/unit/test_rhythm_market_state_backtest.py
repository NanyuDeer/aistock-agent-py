"""任务 5 回测/重建脚本单测：离线截断、不走未来数据、分布与压档差异输出。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aistock_agent.domain.rhythm.market_state import STATE_CAP_INDEX
from scripts.rhythm_market_state_backtest import (
    load_index_rows,
    reconstruct,
    truncate_as_of,
)


def _write_history(tmp_path: Path, closes: list[float]) -> Path:
    rows = []
    for i, close in enumerate(closes):
        d = f"2026{(i // 28) + 1:02d}{(i % 28) + 1:02d}"
        rows.append({
            "ts_code": "000001.SH", "trade_date": d, "open": close, "high": close + 5,
            "low": close - 5, "close": close, "pre_close": close, "change": 0.0,
            "pct_chg": 0.0, "vol": 100.0, "amount": 120000.0,
        })
    fields = list(rows[0].keys())
    payload = {"code": 0, "data": {"fields": fields, "items": [[r[f] for f in fields] for r in rows]}}
    (tmp_path / "index_daily_000001.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    dates = [r["trade_date"] for r in rows[-5:]]
    cal = {"code": 0, "data": {"days": [{"date": f"{d[:4]}-{d[4:6]}-{d[6:]}"} for d in dates]}}
    (tmp_path / "calendar.json").write_text(json.dumps(cal, ensure_ascii=False), encoding="utf-8")
    cards = tmp_path / "cards"
    cards.mkdir()
    # 末日一张生产卡：range 态 raw=3 → final=2 压档（用最近 160 根震荡收盘）
    for idx, d in enumerate(dates):
        iso = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        card = {"data": {"date": iso, "versions": [{
            "refresh_slot": "after_close",
            "created_at": f"{iso}T09:30:00Z",
            "content": {
                "basis_date": iso,
                "target_date": iso,
                "rhythm_card": {
                    "position_index": 3 if idx == len(dates) - 1 else 2,
                    "position_band": {"text": "建议仓位：七成~八成"},
                    "position_ledger": {"items": [], "final_index": 3 if idx == len(dates) - 1 else 2},
                },
            },
        }]}}
        (cards / f"{iso}.json").write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def test_truncate_as_of_is_offline_and_no_future() -> None:
    rows = [
        {"trade_date": "20260101", "close": 1.0},
        {"trade_date": "20260102", "close": 2.0},
        {"trade_date": "20260103", "close": 3.0},
    ]
    got = truncate_as_of(rows, "2026-01-02")
    assert [r["close"] for r in got] == [1.0, 2.0]


def ms_state_cap(state: str) -> int:
    return STATE_CAP_INDEX[state]  # type: ignore[index]


def test_reconstruct_reports_distribution_and_caps(tmp_path: Path) -> None:
    # 160 根震荡 K 线 → range；最后一张卡 raw 3 应被压到 2
    closes = [float(3000 + (i % 7)) for i in range(160)]
    hist = _write_history(tmp_path, closes)
    rows = load_index_rows(hist / "index_daily_000001.json")
    assert len(rows) == 160
    report = reconstruct(hist)
    assert report["window"]["trading_days"] == 5
    assert report["state_distribution"]["total"] == 5
    assert "pending" not in report["state_distribution"]["counts"]
    assert sum(report["state_distribution"]["counts"].values()) == 5
    assert report["card_cap_summary"]["total_capped_cards"] >= 1
    capped = next(c for c in report["capped_cards"] if c["raw_position_index"] == 3)
    assert capped["final_position_index"] <= ms_state_cap(capped["state"])
    assert capped["break_signals"]
    assert report["break_signal_coverage"]["with_signals"] == 5
    assert "historical_reconstruction" == report["mode"]


# ============ 严格时点回放（真实 RunArchive 接入 / 隔离 / 空包缺输入） ============


def _business_rows_until(end_iso: str, n: int = 200) -> list[dict[str, Any]]:
    from datetime import date as date_cls
    from datetime import timedelta

    end = date_cls.fromisoformat(end_iso)
    days: list[date_cls] = []
    cur = end
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    rows: list[dict[str, Any]] = []
    for i, d in enumerate(days):
        close = float(3000 + (i % 7))
        rows.append({
            "ts_code": "000001.SH",
            "trade_date": d.strftime("%Y%m%d"),
            "open": close, "high": close + 5, "low": close - 5, "close": close,
            "pre_close": close, "change": 0.0, "pct_chg": 0.0,
            "vol": 100.0, "amount": 120000.0,
        })
    return rows


@pytest.mark.asyncio
async def test_strict_replay_reads_real_run_archive_and_isolates(tmp_path: Path) -> None:
    from scripts.rhythm_market_state_backtest import (
        _build_rep_base_responses,
        strict_replay_dir,
    )
    rows = _business_rows_until("2026-11-30", 200)
    responses = _build_rep_base_responses(
        rows, target_date="2026-12-01", basis_date="2026-11-30", slot="after_close"
    )
    archive = {
        "run_id": "rhythm_master:2026-12-01:after_close:20261130T093000",
        "profile": "rhythm_master", "role": "shadow",
        "slot": "after_close", "target_date": "2026-12-01",
        "basis_date": "2026-11-30", "data_cutoff": "2026-11-30",
        "as_of": "2026-11-30",
        "rhythm_responses": responses,
    }
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    (bundles / "archive_after_close.json").write_text(
        json.dumps(archive, ensure_ascii=False), encoding="utf-8"
    )
    # 空包 + 关键输入缺失
    empty_archive = {**archive, "rhythm_responses": {}}
    (bundles / "empty.json").write_text(json.dumps(empty_archive), encoding="utf-8")
    missing_responses = {
        k: v for k, v in responses.items() if not k.startswith("get_index_kline|")
    }
    missing_archive = {**archive, "rhythm_responses": missing_responses}
    (bundles / "missing_kline.json").write_text(
        json.dumps(missing_archive), encoding="utf-8"
    )
    (bundles / "not_archive.json").write_text(json.dumps({"hello": "world"}), encoding="utf-8")

    report = await strict_replay_dir(bundles)
    by_name = {Path(r["file"]).name: r for r in report["results"]}
    assert by_name["archive_after_close.json"]["status"] == "ok"
    assert by_name["archive_after_close.json"]["misses"] == 0
    assert by_name["archive_after_close.json"]["writes"] == 0
    assert by_name["archive_after_close.json"]["local_archive_leaks"] == []
    assert by_name["archive_after_close.json"]["candidate_payload"] is not None
    assert by_name["empty.json"]["status"] == "empty_bundle"
    assert by_name["missing_kline.json"]["status"] == "missing_inputs"
    assert any("get_index_kline" in m for m in by_name["missing_kline.json"]["missing_inputs"])
    assert by_name["not_archive.json"]["status"] == "invalid_bundle"
    assert report["wrote_formal_reports"] is False
    assert report["local_archive_leaks"] == []


@pytest.mark.asyncio
async def test_four_slot_chain_replay_groups_independent() -> None:
    from scripts.rhythm_market_state_backtest import four_slot_chain_replay

    # 用真实保全行情目录时跑（本仓库工作区存在忽略目录，CI 环境跳过）
    hist = Path("docs/agent-outputs/rhythm-history-20261215")
    if not (hist / "index_daily_000001.json").exists():
        return
    result = await four_slot_chain_replay(hist)
    assert result["any_writes"] is False
    assert result["any_misses"] is False
    for group in ("off", "on"):
        slots = result["groups"][group]["slots"]
        assert [r["slot"] for r in slots] == ["after_close", "morning", "midday", "tail"]
        assert all(r["misses"] == [] for r in slots)
    # 开关开组：四时槽继承链保留 final<=cap 且状态一致
    on_slots = result["groups"]["on"]["slots"]
    assert all(r["market_state"] == "range" for r in on_slots)
    assert all(r["final_position_index"] <= r["state_cap_index"] for r in on_slots)
    off_slots = result["groups"]["off"]["slots"]
    assert all(r["market_state"] is None for r in off_slots)


@pytest.mark.asyncio
async def test_strict_replay_lagged_after_close_uses_actual_run_date(tmp_path: Path) -> None:
    """滞后收盘卡：运行日取 run_id 时间戳（2026-11-30），不得用 basis_date(11-27) 冒充。"""
    from aistock_agent.agents.workers.rhythm_source import response_key
    from scripts.rhythm_market_state_backtest import (
        _build_rep_base_responses,
        strict_replay_dir,
    )

    rows = _business_rows_until("2026-11-27", 200)
    responses = _build_rep_base_responses(
        rows, target_date="2026-12-01", basis_date="2026-11-27", slot="after_close"
    )
    # 实际运行日 2026-11-30 → 取 K 线键 end_date=20261130；K 线仍只到 11-27（滞后）
    kline_old = response_key("get_index_kline", ("000001",), {"days": 200, "end_date": "20261127"})
    kline_rows = responses.pop(kline_old)
    responses[response_key("get_index_kline", ("000001",), {"days": 200, "end_date": "20261130"})] = kline_rows
    responses.pop(
        response_key("get_rhythm_report", ("2026-11-26", "after_close"), {}), None
    )
    responses[response_key(
        "get_rhythm_report", ("2026-11-27", "after_close"), {}
    )] = {"content": {
        "target_date": "2026-11-27", "basis_date": "2026-11-26",
        "refresh_slot": "after_close",
        "evidence": {"stage": "ebb", "stage_reason": "收盘基准：退潮"},
        "rhythm_card": {
            "position_index": 2,
            "position_band": {"text": "建议仓位：五成~六成"},
        },
    }}
    for probe in ("2026-12-01", "2026-11-30", "2026-11-27", "2026-11-26"):
        responses[response_key("get_analysis_report_quiet", ("event_scrape", probe), {})] = None
    archive = {
        "run_id": "rhythm_master:2026-12-01:after_close:20261130T173000",
        "profile": "rhythm_master", "role": "shadow",
        "slot": "after_close", "target_date": "2026-12-01",
        "basis_date": "2026-11-27", "data_cutoff": "2026-11-27",
        "as_of": "2026-11-27",
        "rhythm_responses": responses,
    }
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    (bundles / "lagged_after_close.json").write_text(
        json.dumps(archive, ensure_ascii=False), encoding="utf-8"
    )
    report = await strict_replay_dir(bundles)
    row = report["results"][0]
    assert row["date"] == "2026-11-30"  # 实际运行日（非 basis_date）
    assert row["status"] == "ok"
    assert row["candidate_payload"] is not None
    assert row["candidate_payload"]["basis_data_date"] == "20261127"
    assert row["candidate_payload"]["position_index"] == 2
    assert any(
        "当日 K 线未到位" in m for m in row["candidate_payload"]["data_missing"]
    )


@pytest.mark.asyncio
async def test_strict_replay_unresolved_run_date_registered_as_gap(tmp_path: Path) -> None:
    """无法确认实际运行日（无 run_date / run_id 时间戳）→ 显式登记缺口，不猜 basis_date。"""
    from scripts.rhythm_market_state_backtest import strict_replay_dir

    archive = {
        "run_id": "rhythm_master:2026-12-01:after_close:old_no_timestamp",
        "profile": "rhythm_master", "role": "shadow",
        "slot": "after_close", "target_date": "2026-12-01",
        "basis_date": "2026-11-27", "data_cutoff": "2026-11-27",
        "rhythm_responses": {"some_key": {"x": 1}},
    }
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    (bundles / "unresolved.json").write_text(json.dumps(archive), encoding="utf-8")
    report = await strict_replay_dir(bundles)
    row = report["results"][0]
    assert row["status"] == "missing_inputs"
    assert "run_date" in row["missing_inputs"]
    assert "实际运行日" in (row["reason"] or "")
