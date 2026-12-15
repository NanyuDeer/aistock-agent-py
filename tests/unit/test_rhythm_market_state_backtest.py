"""任务 5 回测/重建脚本单测：离线截断、不走未来数据、分布与压档差异输出。"""

from __future__ import annotations

import json
from pathlib import Path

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
