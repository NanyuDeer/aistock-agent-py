"""任务 5：只读保全节奏历史卡 + 指数 K 线冻结包（不写生产库）。

数据来源约束（遵循根目录 AGENTS.md）：
- Python 侧**不得**直连第三方 A 股数据源，也不接收独立 Token；
- 指数 K 线只走两条合规路径之一：
  1) **消费负责人导出的冻结文件**（`--index-file`，或输出目录已有 `index_daily_000001.json`）；
  2) **复用 Node 指数区间接口** `node_api.get_index_kline(..., start_date=, end_date=)`
     （经 `/internal/index/000001/kline`，由 Node 统一取数与鉴权）；
- 指数区间一次取足回测区间及预热期（`start_date + end_date`），落盘后回放/重建按
  `basis_date` 离线截断，禁止再触网；
- 历史卡走公开只读详情接口逐日抓取完整 JSON（四时点 versions 原样保全）；已有冻结卡
  自动复用、不重抓；
- 无法获得指数冻结数据时保留已得文件并列出缺口，不伪造数据。

用法（沿用已冻结 60 日证据时优先只读消费，不重新拉取）：
    python -m scripts.freeze_rhythm_market_state_history \
        --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD --days 60
    python -m scripts.freeze_rhythm_market_state_history \
        --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD \
        --index-file <负责人导出的冻结指数K线.json>

注意：本脚本只读、不保存任何 analysis_reports；回放脚本使用 ReplayRhythmSource。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import time
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

from aistock_agent.common.http_client import HttpClientPool
from aistock_agent.config import settings
from aistock_agent.tools.data.data_client import node_api

DEFAULT_API_BASE = "https://gupiao-api.yaozhineng.com/api"
INDEX_CODE = "000001"
# 预热：状态判定需 140 根完成 K 线（20 日波动 + 120 日分位窗）；
# 提前 260 个自然日抓取（约 170+ 交易日），确保 60 日回放首日窗口完整。
WARMUP_CALENDAR_DAYS = 260
# Node 区间接口 days 参数上限 200；实际区间由 start_date/end_date 决定。
NODE_INDEX_DAYS = 200


class NodeKlineClient(Protocol):
    async def get_index_kline(
        self,
        code: str,
        days: int = 200,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, object]] | None: ...


def _http_get_json(url: str, *, timeout: int = 30) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "aistock-rhythm-freeze/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extract_index_rows(payload: object) -> list[dict[str, Any]]:
    """兼容三种冻结载体：既有冻结文件（data.fields/items）/ Node rows 封装 / 裸 rows 列表。"""
    if isinstance(payload, list):
        raw_rows = payload
    elif isinstance(payload, dict):
        rows_obj = payload.get("rows")
        if isinstance(rows_obj, list):
            raw_rows = rows_obj
        else:
            data = payload.get("data")
            fields = data.get("fields") if isinstance(data, dict) else None
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(fields, list) or not isinstance(items, list):
                return []
            raw_rows = [
                dict(zip(fields, item, strict=False)) for item in items
            ]
    else:
        return []
    rows = [
        r for r in raw_rows
        if isinstance(r, dict) and r.get("trade_date") and r.get("close") is not None
    ]
    rows.sort(key=lambda r: str(r["trade_date"]))
    return rows


def _index_meta_from_bytes(data: bytes) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"invalid_json:{exc}"
    rows = _extract_index_rows(payload)
    if not rows:
        return None, "index_rows_empty"
    dates = [str(r["trade_date"]) for r in rows]
    return {
        "rows": len(rows),
        "first_trade_date": min(dates),
        "last_trade_date": max(dates),
        "sha256": _sha256_bytes(data),
    }, None


async def _fetch_index_via_node(
    client: NodeKlineClient,
    *,
    start_ymd: str,
    end_ymd: str,
    manage_pool: bool = False,
) -> list[dict[str, Any]]:
    """复用 Node 指数区间接口（start_date + end_date 一次取足含预热期窗口）。"""
    if manage_pool:
        await HttpClientPool.init(timeout=settings.http_timeout_seconds)
    try:
        rows = await client.get_index_kline(
            INDEX_CODE, days=NODE_INDEX_DAYS, start_date=start_ymd, end_date=end_ymd
        )
    finally:
        if manage_pool:
            await HttpClientPool.close()
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("node index range interface returned no rows")
    cleaned = [r for r in rows if isinstance(r, dict)]
    if not cleaned:
        raise RuntimeError("node index range interface returned invalid rows")
    return cleaned


def _resolve_index_source(
    *,
    out_dir: Path,
    kline_path: Path,
    index_file: Path | None,
    via_node: bool,
    node_client: NodeKlineClient | None,
    start_ymd: str,
    end_ymd: str,
    failures: list[dict[str, str]],
) -> tuple[str | None, dict[str, Any]]:
    """返回 (index_source_kind, meta)；优先消费冻结文件，其次走 Node 区间接口。"""
    chosen = index_file if index_file is not None else (
        kline_path if kline_path.exists() and kline_path.stat().st_size > 0 else None
    )
    if chosen is not None:
        if not chosen.exists():
            failures.append({"date": "*", "reason": f"index_file_missing:{chosen}"})
            return None, {}
        data = chosen.read_bytes()
        meta, err = _index_meta_from_bytes(data)
        if err is not None or meta is None:
            failures.append({"date": "*", "reason": f"index_file_invalid:{err}"})
            return None, {}
        if chosen.resolve() != kline_path.resolve():
            kline_path.write_bytes(data)
        kind = "owner_exported_frozen_file" if index_file is not None else "frozen_file_reused"
        return kind, {
            **meta,
            "file": str(kline_path),
            "source_file": str(chosen),
            "fetch_rule": "消费冻结文件（不触网）；回放按 basis_date 离线截断",
        }

    if not via_node:
        failures.append({"date": "*", "reason": "index_frozen_missing_and_node_fetch_disabled"})
        return None, {}
    try:
        custom_client = node_client is not None
        client: NodeKlineClient = node_client if node_client is not None else node_api
        rows = asyncio.run(_fetch_index_via_node(
            client,
            start_ymd=start_ymd,
            end_ymd=end_ymd,
            manage_pool=not custom_client,
        ))
    except Exception as exc:  # noqa: BLE001
        failures.append({"date": "*", "reason": f"node_index_fetch_failed:{exc}"})
        return None, {}
    payload = {
        "schema_version": "node_index_kline_interval.v1",
        "source": "node_internal_index_kline",
        "code": INDEX_CODE,
        "start_date": start_ymd,
        "end_date": end_ymd,
        "rows": rows,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    kline_path.write_bytes(data)
    meta, err = _index_meta_from_bytes(data)
    if err is not None or meta is None:
        failures.append({"date": "*", "reason": f"node_index_payload_invalid:{err}"})
        return None, {}
    return "node_internal_index_kline", {
        **meta,
        "file": str(kline_path),
        "fetch_rule": "Node 指数区间接口 start_date+end_date 一次取足；回放按 basis_date 离线截断",
        "requested_window": {"start_date": start_ymd, "end_date": end_ymd},
    }


def freeze_history(
    out_dir: Path,
    *,
    days: int = 60,
    api_base: str = DEFAULT_API_BASE,
    index_file: Path | None = None,
    via_node: bool = True,
    node_client: NodeKlineClient | None = None,
    sleep_seconds: float = 0.25,
) -> dict[str, Any]:
    """只读保全历史卡（全部时点）+ 日历 + 指数 K 线冻结包，返回 manifest。"""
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
            card_files.append({
                "date": d, "file": str(path), "sha256": _sha256_bytes(path.read_bytes())
            })
            continue
        url = f"{api_base.rstrip('/')}/agent/rhythm-master/{d}"
        try:
            obj = _http_get_json(url)
        except Exception as exc:  # noqa: BLE001
            failures.append({"date": d, "reason": f"fetch_error:{exc}"})
            continue
        if obj.get("code") == 0 and obj.get("data", {}).get("versions"):
            path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            card_files.append({
                "date": d, "file": str(path), "sha256": _sha256_bytes(path.read_bytes())
            })
        else:
            # 接口正常返回空 versions（该日生产无卡，例如 2026-09-15/16）→ 原样留痕
            path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            failures.append({"date": d, "reason": "empty_versions"})
        time.sleep(sleep_seconds)

    kline_path = out_dir / "index_daily_000001.json"
    start_dt = date.fromisoformat(earliest) - timedelta(days=WARMUP_CALENDAR_DAYS)
    start_ymd = start_dt.strftime("%Y%m%d")
    end_ymd = date.fromisoformat(latest).strftime("%Y%m%d")
    index_source, kline_meta = _resolve_index_source(
        out_dir=out_dir,
        kline_path=kline_path,
        index_file=index_file,
        via_node=via_node,
        node_client=node_client,
        start_ymd=start_ymd,
        end_ymd=end_ymd,
        failures=failures,
    )

    manifest = {
        "schema_version": "rhythm_market_state_history.v1",
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": {"api_base": api_base, "index_source": index_source},
        "days_requested": days,
        "window": {"first": earliest, "last": latest},
        "cards": card_files,
        "missing_or_empty_dates": [f for f in failures if f["date"] != "*"],
        "index_daily": kline_meta,
        "warnings": [f["reason"] for f in failures],
        "note": (
            "只读保全：历史卡为公开详情 JSON 原样；指数 K 线消费负责人冻结文件或走 Node "
            "指数区间接口（start_date+end_date），Python 不直连第三方数据源；"
            "回放/重建按 basis_date 离线截断。"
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
    parser.add_argument(
        "--index-file",
        type=Path,
        default=None,
        help="负责人导出的冻结指数K线文件（存在时优先消费，不调用 Node 也不触网）",
    )
    parser.add_argument(
        "--via-node",
        action="store_true",
        default=True,
        help="无冻结文件时走 Node /internal 指数区间接口（默认开启）",
    )
    parser.add_argument("--sleep", type=float, default=0.25)
    args = parser.parse_args()
    manifest = freeze_history(
        args.out_dir,
        days=args.days,
        api_base=args.api_base,
        index_file=args.index_file,
        via_node=args.via_node,
        sleep_seconds=args.sleep,
    )
    print(
        json.dumps(
            {
                "window": manifest["window"],
                "cards": len(manifest["cards"]),
                "missing": manifest["missing_or_empty_dates"],
                "index_rows": manifest["index_daily"].get("rows"),
                "index_source": manifest["source"].get("index_source"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
