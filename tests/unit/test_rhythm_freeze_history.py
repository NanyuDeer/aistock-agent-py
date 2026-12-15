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
    for i, d in enumerate(["20261126", "20261127", "20261130", "20261201"]):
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
    assert manifest["index_daily"]["rows"] == 4
    assert manifest["index_daily"]["first_trade_date"] == "20261126"
    assert manifest["index_daily"]["last_trade_date"] == "20261201"
    saved = out_dir / "index_daily_000001.json"
    assert saved.exists()
    assert len(load_index_rows(saved)) == 4
    # 已有完整冻结包只读复用：不再触网、不改写窗口
    before_cal = (out_dir / "calendar.json").read_bytes()
    before_idx = saved.read_bytes()

    def _boom(url: str, **kw: object) -> Any:
        raise AssertionError("reusing frozen package must not touch network")

    monkeypatch.setattr(fr, "_http_get_json", _boom)
    manifest2 = fr.freeze_history(out_dir, days=3, via_node=True, sleep_seconds=0)
    assert manifest2["source"]["index_source"] == "frozen_package_reused"
    assert manifest2["index_daily"]["rows"] == 4
    assert (out_dir / "calendar.json").read_bytes() == before_cal
    assert saved.read_bytes() == before_idx
    # 改窗口（days 不同）必须使用新输出目录，不得混用新日历与旧 K 线
    with pytest.raises(fr.FrozenWindowError):
        fr.freeze_history(out_dir, days=2, via_node=False, sleep_seconds=0)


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
                for d in ("20261126", "20261127", "20261130", "20261201")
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
    assert manifest["index_daily"]["rows"] == 4
    rows = load_index_rows(out_dir / "index_daily_000001.json")
    assert [str(r["trade_date"]) for r in rows] == [
        "20261126", "20261127", "20261130", "20261201"
    ]


def test_freeze_rejects_window_mismatch_without_writing_mixed_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新目录窗口不一致：先校验再落盘，失败不留半套不一致文件。"""
    out_dir = tmp_path / "new_window"
    bad_index = tmp_path / "stale_index.json"
    payload = _legacy_index_payload()
    # 去掉最后一日 → 末日 11-30 与日历最后一日 12-01 不一致
    payload["data"]["items"] = payload["data"]["items"][:-1]
    bad_index.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        fr, "_http_get_json",
        lambda url, **kw: _fake_calendar() if "calendar" in url else _fake_card("x"),
    )
    with pytest.raises(fr.FrozenWindowError):
        fr.freeze_history(
            out_dir, days=3, index_file=bad_index, sleep_seconds=0,
        )
    assert not (out_dir / "calendar.json").exists()
    assert not (out_dir / "index_daily_000001.json").exists()


def _fixture_card(date: str) -> dict[str, Any]:
    return {"data": {"date": date, "versions": [{
        "refresh_slot": "after_close",
        "created_at": f"{date}T09:30:00Z",
        "content": {
            "target_date": date,
            "basis_date": date,
            "refresh_slot": "after_close",
            "evidence": {"stage": "ebb", "stage_reason": "收盘基准：退潮"},
            "rhythm_card": {
                "position_index": 3,
                "position_band": {"text": "建议仓位：七成~八成"},
                "position_ledger": {
                    "items": [],
                    "base_index": 2, "adjust": 1, "final_index": 3,
                    "gate_hit": False, "mainline_breakdown": False,
                    "insufficient": False, "gate_blocked": False,
                    "mainline_state": "established", "ledger_version": "1.0",
                },
            },
        },
    }]}}


def test_fixture_generator_reuses_load_index_rows_for_legacy_and_node_formats(
    tmp_path: Path,
) -> None:
    """夹具生成器复用回测 load_index_rows：旧冻结格式与新版 Node rows 格式产出同一结果。"""
    from datetime import date as date_cls
    from datetime import timedelta

    from scripts import build_rhythm_acceptance_fixtures as bf

    end = date_cls(2026, 11, 30)
    days: list[date_cls] = []
    cur = end
    while len(days) < 200:
        if cur.weekday() < 5:
            days.append(cur)
        cur -= timedelta(days=1)
    days.reverse()
    rows = []
    for i, d in enumerate(days):
        close = float(3000 + (i % 7))
        rows.append({
            "trade_date": d.strftime("%Y%m%d"),
            "open": close, "high": close + 5, "low": close - 5,
            "close": close, "pre_close": close, "change": 0.0,
            "pct_chg": 0.0, "vol": 100.0, "amount": 120000.0,
        })
    fields = list(rows[0].keys())
    legacy_payload = {
        "code": 0,
        "data": {"fields": fields, "items": [[r[f] for f in fields] for r in rows]},
    }
    node_payload = {
        "schema_version": "node_index_kline_interval.v1",
        "source": "node_internal_index_kline",
        "code": "000001",
        "rows": rows,
    }
    outputs: dict[str, dict[str, Any]] = {}
    for label, payload in (("legacy", legacy_payload), ("node", node_payload)):
        hist = tmp_path / label
        (hist / "cards").mkdir(parents=True)
        (hist / "index_daily_000001.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        (hist / "cards" / "2026-11-30.json").write_text(
            json.dumps(_fixture_card("2026-11-30"), ensure_ascii=False), encoding="utf-8"
        )
        out = bf.build_production_fixture(hist, "2026-11-30", "range.json")
        rc = out["data"]["versions"][0]["content"]["rhythm_card"]
        outputs[label] = {
            "state": rc["market_state"],
            "raw": rc["raw_position_index"],
            "final": rc["final_position_index"],
            "cap": rc["state_cap_index"],
            "capped": rc["capped_by_state"],
            "signals": len(rc["break_signals"]),
        }
    assert outputs["legacy"] == outputs["node"]
    assert outputs["legacy"]["state"] in ("range", "pending")
    assert outputs["legacy"]["raw"] == 3


def test_freeze_reuses_legacy_calendar60_archive_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """既有 60 日归档若使用历史命名 calendar60.json，也按完整冻结包只读复用。"""
    import shutil

    src = Path("docs/agent-outputs/rhythm-history-20261215")
    if not (src / "index_daily_000001.json").exists():
        return
    out_dir = tmp_path / "legacy60"
    out_dir.mkdir()
    (out_dir / "cards").mkdir()
    shutil.copy2(src / "index_daily_000001.json", out_dir / "index_daily_000001.json")
    shutil.copy2(src / "calendar60.json", out_dir / "calendar60.json")
    monkeypatch.setattr(
        fr, "_http_get_json",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must stay offline")),
    )
    manifest = fr.freeze_history(out_dir, days=60, via_node=False, sleep_seconds=0)
    assert manifest["source"]["index_source"] == "frozen_package_reused"
    assert manifest["index_daily"]["rows"] == 473
    assert manifest["window"]["first"] == "2026-09-15"
    assert manifest["window"]["last"] == "2026-12-15"
    assert not (out_dir / "calendar.json").exists()  # 不写新文件、不覆盖旧归档
