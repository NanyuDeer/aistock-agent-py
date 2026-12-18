"""任务 5：只读保全节奏历史卡 + 指数 K 线冻结包（不写生产库）。

数据来源约束（遵循根目录 AGENTS.md）：
- Python 侧**不得**直连第三方 A 股数据源，也不接收独立 Token；
- 指数 K 线只走两条合规路径之一：
  1) **消费负责人导出的冻结文件**（`--index-file`，或新建输出目录后走 Node 区间接口）；
  2) **复用 Node 指数区间接口** `node_api.get_index_kline(..., start_date=, end_date=)`
     （经 `/internal/index/000001/kline`，由 Node 统一取数与鉴权）；
- 指数区间一次取足回测区间及预热期（`start_date + end_date`），落盘后回放/重建按
  `basis_date` 离线截断，禁止再触网；
- 历史卡走公开只读详情接口逐日抓取完整 JSON（四时点 versions 原样保全）。

窗口一致性（2026-12-16 收口）：
- 输出目录已有**完整冻结包**（`calendar.json` + `index_daily_000001.json`）时，默认只读复用
  （不触网、不覆盖），并校验日历交易日与指数 K 线窗口一致（K 线须含足够预热、覆盖首个
  日历交易日、末日与日历最后一日一致、覆盖全部日历交易日）；
- 需要刷新窗口（新日期范围/新 `--days`）时**必须使用新的输出目录**；在同一已有完整
  冻结包目录上改窗口/刷新会直接报错，避免新日历配旧 K 线；
- 输出目录已有不完整冻结文件时拒绝混写；新建目录时先校验窗口再落盘，失败不留下
  半套不一致文件；
- 无指数冻结数据时保留已得文件并列出缺口，不伪造数据。

用法（沿用已冻结 60 日证据时只读复用）：
    python -m scripts.freeze_rhythm_market_state_history \
        --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD --days 60
    python -m scripts.freeze_rhythm_market_state_history \
        --out-dir docs/agent-outputs/rhythm-history-NEW \
        --index-file <负责人导出的冻结指数K线.json>

注意：本脚本只读、不保存任何 analysis_reports；回放脚本使用 ReplayRhythmSource。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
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


class FrozenWindowError(RuntimeError):
    """日历与 K 线窗口不一致，或试图在已有冻结包目录刷新窗口。"""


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
        raw_rows: list[object] = payload
    elif isinstance(payload, dict):
        rows_obj = payload.get("rows")
        if isinstance(rows_obj, list):
            raw_rows = list(rows_obj)
        else:
            data = payload.get("data")
            fields = data.get("fields") if isinstance(data, dict) else None
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(fields, list) or not isinstance(items, list):
                return []
            raw_rows = [dict(zip(fields, item, strict=False)) for item in items]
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


def _calendar_dates(cal: object) -> list[str]:
    if not isinstance(cal, dict):
        return []
    data = cal.get("data")
    if not isinstance(data, dict):
        return []
    days = data.get("days")
    if not isinstance(days, list):
        return []
    out: list[str] = []
    for item in days:
        if isinstance(item, dict) and item.get("date"):
            out.append(str(item["date"]))
    out.sort()
    return out


def _window_consistency_errors(
    calendar_dates: list[str], index_rows: list[dict[str, Any]]
) -> list[str]:
    """校验日历与指数 K 线属于同一冻结窗口。"""
    if not calendar_dates:
        return ["calendar_dates_empty"]
    if not index_rows:
        return ["index_rows_empty"]
    cal_ymd = [d.replace("-", "") for d in calendar_dates]
    cal_first, cal_last = cal_ymd[0], cal_ymd[-1]
    row_dates = [str(r["trade_date"]).replace("-", "") for r in index_rows]
    row_set = set(row_dates)
    errors: list[str] = []
    if row_dates[0] >= cal_first:
        errors.append(
            f"指数K线缺少日历首日前预热（first={row_dates[0]} >= calendar_first={cal_first}）"
        )
    missing = [d for d in cal_ymd if d not in row_set]
    if missing:
        errors.append(f"指数K线缺少日历交易日 {len(missing)} 天（如 {missing[:3]}）")
    if row_dates[-1] != cal_last:
        errors.append(
            f"指数K线末日与日历最后一日不一致（last={row_dates[-1]} vs calendar_last={cal_last}）"
        )
    return errors


def _find_calendar_path(out_dir: Path) -> Path | None:
    """已有冻结包的日历文件：新命名为 calendar.json，历史归档兼容 calendar60.json。"""
    for name in ("calendar.json", "calendar60.json"):
        p = out_dir / name
        if p.exists():
            return p
    return None


def _existing_package_state(out_dir: Path) -> str:
    if not out_dir.exists():
        return "new"
    cal_path = _find_calendar_path(out_dir)
    idx_path = out_dir / "index_daily_000001.json"
    cards_dir = out_dir / "cards"
    has_cards = cards_dir.exists() and any(cards_dir.iterdir())
    has_cal = cal_path is not None
    has_idx = idx_path.exists()
    if has_cal and has_idx:
        return "complete"
    if has_cal or has_idx or has_cards:
        return "partial"
    return "new"


def _fetch_index_rows_via_node(
    client: NodeKlineClient,
    *,
    start_ymd: str,
    end_ymd: str,
    manage_pool: bool = False,
) -> list[dict[str, Any]]:
    """复用 Node 指数区间接口（start_date + end_date 一次取足含预热期窗口）。"""
    async def _run() -> list[dict[str, Any]]:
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

    return asyncio.run(_run())


def _resolve_index_bytes(
    *,
    index_file: Path | None,
    via_node: bool,
    node_client: NodeKlineClient | None,
    start_ymd: str,
    end_ymd: str,
    failures: list[dict[str, str]],
) -> tuple[str | None, bytes | None, dict[str, Any]]:
    """在内存中解析指数冻结字节（先校验窗口，通过后再落盘）。"""
    if index_file is not None:
        if not index_file.exists():
            failures.append({"date": "*", "reason": f"index_file_missing:{index_file}"})
            return None, None, {}
        data = index_file.read_bytes()
        meta, err = _index_meta_from_bytes(data)
        if err is not None or meta is None:
            failures.append({"date": "*", "reason": f"index_file_invalid:{err}"})
            return None, None, {}
        return "owner_exported_frozen_file", data, {
            **meta,
            "source_file": str(index_file),
            "fetch_rule": "消费负责人导出冻结文件（不触网）；回放按 basis_date 离线截断",
        }

    if not via_node:
        failures.append({"date": "*", "reason": "index_frozen_missing_and_node_fetch_disabled"})
        return None, None, {}
    try:
        custom_client = node_client is not None
        client: NodeKlineClient = node_client if node_client is not None else node_api
        rows = _fetch_index_rows_via_node(
            client,
            start_ymd=start_ymd,
            end_ymd=end_ymd,
            manage_pool=not custom_client,
        )
    except Exception as exc:  # noqa: BLE001
        failures.append({"date": "*", "reason": f"node_index_fetch_failed:{exc}"})
        return None, None, {}
    payload = {
        "schema_version": "node_index_kline_interval.v1",
        "source": "node_internal_index_kline",
        "code": INDEX_CODE,
        "start_date": start_ymd,
        "end_date": end_ymd,
        "rows": rows,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    meta, err = _index_meta_from_bytes(data)
    if err is not None or meta is None:
        failures.append({"date": "*", "reason": f"node_index_payload_invalid:{err}"})
        return None, None, {}
    return "node_internal_index_kline", data, {
        **meta,
        "fetch_rule": "Node 指数区间接口 start_date+end_date 一次取足；回放按 basis_date 离线截断",
        "requested_window": {"start_date": start_ymd, "end_date": end_ymd},
    }


def _reuse_complete_package(
    out_dir: Path,
    *,
    cal_path: Path,
    kline_path: Path,
    requested_days: int,
    api_base: str,
) -> dict[str, Any]:
    """只读复用已有完整冻结包：不触网、不覆盖，并校验日历与 K 线窗口一致。"""
    cal = json.loads(cal_path.read_text(encoding="utf-8"))
    dates = _calendar_dates(cal)
    if not dates:
        raise FrozenWindowError("已有冻结包 calendar.json 无有效交易日，无法复用")
    if requested_days != len(dates):
        raise FrozenWindowError(
            f"检测到已有冻结包为 {len(dates)} 个交易日窗口，请求 days={requested_days} 属刷新窗口；"
            "请在新的输出目录生成，禁止在同一目录混用新日历与旧 K 线"
        )
    data = kline_path.read_bytes()
    payload = json.loads(data.decode("utf-8"))
    rows = _extract_index_rows(payload)
    meta, err = _index_meta_from_bytes(data)
    if err is not None or meta is None:
        raise FrozenWindowError(f"已有冻结包指数K线不可用：{err}")
    errors = _window_consistency_errors(dates, rows)
    if errors:
        raise FrozenWindowError(
            "已有冻结包日历与指数K线窗口不一致：" + "；".join(errors)
            + "；刷新窗口请使用新的输出目录"
        )
    cards_dir = out_dir / "cards"
    card_files: list[dict[str, Any]] = []
    for p in sorted(cards_dir.glob("*.json")) if cards_dir.exists() else []:
        card_files.append({
            "date": p.stem,
            "file": str(p),
            "sha256": _sha256_bytes(p.read_bytes()),
        })
    present_dates = {c["date"] for c in card_files}
    missing_dates = [d for d in dates if d not in present_dates]
    return {
        "schema_version": "rhythm_market_state_history.v1",
        "frozen_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": {"api_base": api_base, "index_source": "frozen_package_reused"},
        "days_requested": requested_days,
        "window": {"first": dates[0], "last": dates[-1]},
        "cards": card_files,
        "missing_or_empty_dates": missing_dates,
        "index_daily": {
            **meta,
            "file": str(kline_path),
            "fetch_rule": "复用既有完整冻结包（只读、不触网）；回放按 basis_date 离线截断",
        },
        "warnings": [],
        "note": (
            "复用既有完整冻结包：未触网、未改写任何冻结文件；已校验日历与指数K线窗口一致。"
        ),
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
    """只读保全历史卡（全部时点）+ 日历 + 指数 K 线冻结包，返回 manifest。

    已有完整冻结包 → 只读复用并校验窗口（不改窗口/不覆盖）；
    已有不完整冻结包 → 拒绝混写；新建目录 → 先校验日历与 K 线窗口一致再落盘；
    刷新窗口（新日期范围/新 days）必须使用新的输出目录。
    """
    state = _existing_package_state(out_dir)
    existing_cal = _find_calendar_path(out_dir)
    cal_path = existing_cal if existing_cal is not None else out_dir / "calendar.json"
    kline_path = out_dir / "index_daily_000001.json"
    if state == "complete":
        return _reuse_complete_package(
            out_dir, cal_path=cal_path, kline_path=kline_path,
            requested_days=days, api_base=api_base,
        )
    if state == "partial":
        raise FrozenWindowError(
            "输出目录已有不完整冻结文件（仅部分日历/K线/卡片），拒绝混写；"
            "请使用新的输出目录重新生成或补齐冻结包"
        )

    cal_url = f"{api_base.rstrip('/')}/agent/rhythm-master/calendar?days={days}"
    cal = _http_get_json(cal_url)
    if cal.get("code") != 0:
        raise RuntimeError(f"calendar fetch failed: {cal}")
    dates = _calendar_dates(cal)
    if not dates:
        raise RuntimeError("calendar returned empty days")
    earliest, latest = dates[0], dates[-1]

    start_dt = date.fromisoformat(earliest) - timedelta(days=WARMUP_CALENDAR_DAYS)
    start_ymd = start_dt.strftime("%Y%m%d")
    end_ymd = date.fromisoformat(latest).strftime("%Y%m%d")
    failures: list[dict[str, str]] = []
    index_source, index_bytes, kline_meta = _resolve_index_bytes(
        index_file=index_file,
        via_node=via_node,
        node_client=node_client,
        start_ymd=start_ymd,
        end_ymd=end_ymd,
        failures=failures,
    )
    if index_bytes is not None:
        payload = json.loads(index_bytes.decode("utf-8"))
        rows = _extract_index_rows(payload)
        errors = _window_consistency_errors(dates, rows)
        if errors:
            raise FrozenWindowError(
                "日历与指数K线窗口不一致：" + "；".join(errors)
                + "；刷新窗口请使用新的输出目录，或导出与日历窗口匹配的冻结文件"
            )

    # 窗口一致性校验通过后才落盘，避免留下半套不一致文件
    out_dir.mkdir(parents=True, exist_ok=True)
    cards_dir = out_dir / "cards"
    cards_dir.mkdir(exist_ok=True)
    cal_path.write_text(json.dumps(cal, ensure_ascii=False, indent=2), encoding="utf-8")

    card_files: list[dict[str, Any]] = []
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
            # 接口正常返回空 versions（该日生产无卡）→ 原样留痕
            path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
            failures.append({"date": d, "reason": "empty_versions"})
        time.sleep(sleep_seconds)

    if index_bytes is not None and index_source is not None:
        kline_path.write_bytes(index_bytes)
        kline_meta = {**kline_meta, "file": str(kline_path)}
    else:
        failures.append({"date": "*", "reason": "index_frozen_missing"})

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
            "落盘前已校验日历与K线窗口一致；回放/重建按 basis_date 离线截断。"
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
    try:
        manifest = freeze_history(
            args.out_dir,
            days=args.days,
            api_base=args.api_base,
            index_file=args.index_file,
            via_node=args.via_node,
            sleep_seconds=args.sleep,
        )
    except FrozenWindowError as exc:
        print(f"冻结窗口校验失败：{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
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
