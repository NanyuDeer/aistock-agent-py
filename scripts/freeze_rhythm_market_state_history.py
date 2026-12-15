"""任务 5：只读保全节奏历史卡 + 指数 K 线冻结包（不写生产库）。

要点（2026-12-15 组长裁决）：
- 历史卡走公开只读详情接口逐日抓取完整 JSON（四时点 versions 原样保全）；
- 指数日 K 用 **start_date + end_date 一次取足回测区间及预热期**（Tushare index_daily
  全窗口一次返回；避免只传 end_date 时「先取最新窗口再过滤」导致历史日无数据）；
- 冻结包落盘后回放/重建阶段一律按 `basis_date` **离线截断**，禁止再触网；
- 缺 TUSHARE_TOKEN 或网络失败时保留已得文件并列出缺口，不伪造数据。

用法（本地/生产只读）：
    TUSHARE_TOKEN=... python -m scripts.freeze_rhythm_market_state_history \
        --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD --days 60

注意：本脚本只读、不保存任何 analysis_reports；回放脚本使用 ReplayRhythmSource。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any

DEFAULT_API_BASE = "https://gupiao-api.yaozhineng.com/api"
INDEX_TS_CODE = "000001.SH"
# 预热：状态判定需 140 根完成 K 线（20 日波动 + 120 日分位窗）；
# 提前 260 个自然日抓取（约 170+ 交易日），确保 60 日回放首日窗口完整。
WARMUP_CALENDAR_DAYS = 260


def _http_get_json(url: str, *, timeout: int = 30) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "aistock-rhythm-freeze/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _tushare_index_daily(
    *, token: str, start_date: str, end_date: str, timeout: int = 40
) -> dict[str, Any]:
    body = {
        "api_name": "index_daily",
        "token": token,
        "params": {
            "ts_code": INDEX_TS_CODE,
            "start_date": start_date,
            "end_date": end_date,
        },
        "fields": (
            "ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount"
        ),
    }
    req = urllib.request.Request(
        "https://api.tushare.pro",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
    if payload.get("code") != 0:
        raise RuntimeError(f"Tushare index_daily failed: {payload.get('msg')}")
    return payload


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def freeze_history(
    out_dir: Path,
    *,
    days: int = 60,
    api_base: str = DEFAULT_API_BASE,
    tushare_token: str | None = None,
    sleep_seconds: float = 0.25,
) -> dict[str, Any]:
    """只读保全历史卡（全部时点）+ 日历 + 指数 K 线全窗口，返回 manifest。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    cards_dir = out_dir / "cards"
    cards_dir.mkdir(exist_ok=True)

    cal_url = f"{api_base.rstrip('/')}/agent/rhythm-master/calendar?days={days}"
    cal = _http_get_json(cal_url)
    if cal.get("code") != 0:
        raise RuntimeError(f"calendar fetch failed: {cal}")
    cal_path = out_dir / "calendar.json"
    cal_path.write_text(json.dumps(cal, ensure_ascii=False, indent=2), encoding="utf-8")
    dates = [str(d["date"]) for d in cal["data"]["days"]]
    if not dates:
        raise RuntimeError("calendar returned empty days")
    earliest, latest = min(dates), max(dates)

    card_files: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for d in dates:
        path = cards_dir / f"{d}.json"
        if path.exists() and path.stat().st_size > 100:
            card_files.append({"date": d, "file": str(path), "sha256": _sha256_bytes(path.read_bytes())})
            continue
        url = f"{api_base.rstrip('/')}/agent/rhythm-master/{d}"
        try:
            obj = _http_get_json(url)
        except Exception as exc:  # noqa: BLE001
            failures.append({"date": d, "reason": f"fetch_error:{exc}"})
            continue
        if obj.get("code") == 0 and obj.get("data", {}).get("versions"):
            path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            card_files.append({"date": d, "file": str(path), "sha256": _sha256_bytes(path.read_bytes())})
        else:
            # 接口正常返回空 versions（该日生产无卡，例如 2026-09-15/16）→ 原样留痕
            path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            failures.append({"date": d, "reason": "empty_versions"})
        time.sleep(sleep_seconds)

    kline_meta: dict[str, Any] = {}
    kline_path = out_dir / "index_daily_000001.json"
    token = tushare_token or os.environ.get("TUSHARE_TOKEN", "")
    start_dt = date.fromisoformat(earliest) - timedelta(days=WARMUP_CALENDAR_DAYS)
    start_ymd = start_dt.strftime("%Y%m%d")
    end_ymd = date.fromisoformat(latest).strftime("%Y%m%d")
    if token and (not kline_path.exists() or kline_path.stat().st_size < 100):
        payload = _tushare_index_daily(
            token=token, start_date=start_ymd, end_date=end_ymd
        )
        kline_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    if kline_path.exists():
        data = json.loads(kline_path.read_text(encoding="utf-8")).get("data", {})
        items = data.get("items") or []
        trade_dates = [str(row[1]) for row in items] if data.get("fields") and "trade_date" in data["fields"] else []
        kline_meta = {
            "file": str(kline_path),
            "sha256": _sha256_bytes(kline_path.read_bytes()),
            "rows": len(items),
            "first_trade_date": min(trade_dates) if trade_dates else None,
            "last_trade_date": max(trade_dates) if trade_dates else None,
            "fetch_rule": "start_date+end_date 全窗口一次取足；回放按 basis_date 离线截断",
            "requested_window": {"start_date": start_ymd, "end_date": end_ymd},
        }
    else:
        failures.append({"date": "*", "reason": "index_daily_missing"})

    manifest = {
        "schema_version": "rhythm_market_state_history.v1",
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": {"api_base": api_base, "index_api": "Tushare index_daily"},
        "days_requested": days,
        "window": {"first": earliest, "last": latest},
        "cards": card_files,
        "missing_or_empty_dates": [f for f in failures if f["date"] != "*"],
        "index_daily": kline_meta,
        "warnings": [f["reason"] for f in failures],
        "note": (
            "只读保全：历史卡为公开详情 JSON 原样；指数日线已含预热期，"
            "回放/重建时不得再用 end_date-only 现取。"
        ),
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--days", type=int, default=60)
    parser.add_argument("--api-base", default=DEFAULT_API_BASE)
    parser.add_argument("--sleep", type=float, default=0.25)
    args = parser.parse_args()
    manifest = freeze_history(
        args.out_dir, days=args.days, api_base=args.api_base, sleep_seconds=args.sleep
    )
    print(
        json.dumps(
            {
                "window": manifest["window"],
                "cards": len(manifest["cards"]),
                "missing": manifest["missing_or_empty_dates"],
                "index_rows": manifest["index_daily"].get("rows"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
