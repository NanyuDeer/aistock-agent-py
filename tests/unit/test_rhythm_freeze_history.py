"""任务 5 冻结脚本合规性单测（根 AGENTS.md：Python 不直连第三方数据源/无独立 Token）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts import freeze_rhythm_market_state_history as fr
from scripts.rhythm_market_state_backtest import load_index_rows


def _fake_calendar() -> dict[str, Any]:
    dates = ["2026-11-27", "2026-11-30", "2026-12-01"]
    return {
        "code": 0,
        "data": {"days": [{"date": d} for d in dates]},
    }


def _fake_card(date: str) -> dict[str, Any]:
    return {
        "code": 0,
        "data": {"date": date, "versions": [{"refresh_slot": "after_close", "content": {}}]},
    }


def _legacy_index_payload() -> dict[str, Any]:
    rows = []
    for i, d in enumerate(["20261126", "20261127", "20261130"]):
        c = 3600.0 + i
        rows.append([c, c + 1, c - 1, c, c, c, d, 100.0, 120000.0])
    fields = [
        "open", "high", "low", "close", "pre_close", "change",
        "trade_date", "vol", "amount",
    ]
    return {"code": 0, "data": {"fields": fields, "items": rows}}


def test_freeze_script_has_no_direct_tushare_or_token_entry() -> None:
    src = Path(fr.__file__).read_text(encoding="utf-8")
    low = src.lower()
    assert "tushare" not in low
    assert "api.tushare.pro" not in low
    assert "tushare_token" not in low


def test_freeze_consumes_owner_exported_frozen_file_without_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "hist"
    out_dir.mkdir()
    index_file = tmp_path / "owner_index.json"
    index_file.write_text(json.dumps(_legacy_index_payload()), encoding="utf-8")

    def _fake_http(url: str, **kwargs: object) -> Any:
        if "calendar" in url:
            return _fake_calendar()
        return _fake_card(url.rsplit("/", 1)[-1])

    monkeypatch.setattr(fr, "_http_get_json", _fake_http)

    class _NoNode:
        async def get_index_kline(self, *a: object, **k: object) -> list[dict[str, object]] | None:
            raise AssertionError("must consume frozen file, not call Node")

    manifest = fr.freeze_history(
        out_dir,
        days=3,
        index_file=index_file,
        via_node=True,
        node_client=_NoNode(),
        sleep_seconds=0,
    )
    assert manifest["source"]["index_source"] == "owner_exported_frozen_file"
    assert manifest["index_daily"]["rows"] == 3
    assert manifest["index_daily"]["first_trade_date"] == "20261126"
    assert manifest["index_daily"]["last_trade_date"] == "20261130"
    saved = out_dir / "index_daily_000001.json"
    assert saved.exists()
    assert len(load_index_rows(saved)) == 3
    # 既有冻结文件直接复用（无需 index_file）
    manifest2 = fr.freeze_history(
        out_dir, days=3, via_node=False, sleep_seconds=0
    )
    assert manifest2["source"]["index_source"] == "frozen_file_reused"
    assert manifest2["index_daily"]["rows"] == 3


def test_freeze_uses_node_index_range_interface_with_start_and_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "hist"
    out_dir.mkdir()
    monkeypatch.setattr(
        fr,
        "_http_get_json",
        lambda url, **kw: _fake_calendar() if "calendar" in url else _fake_card(url.rsplit("/", 1)[-1]),
    )

    calls: list[dict[str, Any]] = []

    class _FakeNode:
        async def get_index_kline(
            self,
            code: str,
            days: int = 200,
            start_date: str | None = None,
            end_date: str | None = None,
        ) -> list[dict[str, object]]:
            calls.append({
                "code": code, "days": days,
                "start_date": start_date, "end_date": end_date,
            })
            return [
                {
                    "trade_date": d,
                    "open": 3600.0, "high": 3601.0, "low": 3599.0,
                    "close": 3600.0, "pct_chg": 0.0, "vol": 100.0, "amount": 120000.0,
                }
                for d in ("20261126", "20261127", "20261130")
            ]

    manifest = fr.freeze_history(
        out_dir,
        days=3,
        via_node=True,
        node_client=_FakeNode(),
        sleep_seconds=0,
    )
    assert len(calls) == 1
    assert calls[0]["code"] == "000001"
    assert calls[0]["days"] == 200
    assert calls[0]["start_date"]
    assert calls[0]["end_date"] == "20261201"
    assert manifest["source"]["index_source"] == "node_internal_index_kline"
    assert manifest["index_daily"]["rows"] == 3
    rows = load_index_rows(out_dir / "index_daily_000001.json")
    assert [str(r["trade_date"]) for r in rows] == ["20261126", "20261127", "20261130"]
