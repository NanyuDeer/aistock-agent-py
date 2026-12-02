"""手工产片 CLI（T02-T05 用）：case_sources=() 的 worker 按输入 JSON 冻结案例。

适用：morning / midday / midday_broadcast / broadcast_evening / wind_leader
（这些 adapter 没有自动产片源；D2 需要 3 个冻结案例）。

输入 JSON（``--input``）字段::

    {
      "event_title": "午报",
      "event_time": "2026-12-01T12:15:00+08:00",
      "telegraph_records": [...],
      "market_snapshot": {...},
      "industry_graph": null,
      "meta": {"trade_date": "2026-12-01"},
      "window_extra": {
        "midday_report": {...},
        "intraday_sectors": {...}
      },
      "ground_truth": {
        "gt_version": 2,
        "confidence": "high",
        "headline": "...",
        "scenario_labels": [...],
        "invalidators": [...]
      }
    }

- ``window_extra`` 原样并入 ``window_before``（冻结字段必须由人工提供，禁止实时兜底）；
- ``ground_truth`` 可选；写入后仍需用 ``scripts/sign_ground_truth.py`` 人工签核；
- 归因型（review / sector_trace）会自动跑 ``validate_gt_against_case``，违反则退出 1。

用法::

    python scripts/build_manual_case.py --agent midday --input /tmp/midday_case.json --data-dir data
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aistock_agent.iterate.adapters import get_adapter, iterable_agent_ids  # noqa: E402
from aistock_agent.iterate.case_builder import build_case  # noqa: E402
from aistock_agent.iterate.gt_validator import validate_gt_against_case  # noqa: E402

_SH = ZoneInfo("Asia/Shanghai")


def _parse_event_time(raw: object) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("event_time 必填（ISO 时间，建议带 +08:00）")
    parsed = datetime.fromisoformat(raw)
    # 无时区输入按上海时间解释：case_builder 对 naive 时间默认 UTC，会偏移 8 小时。
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_SH)


def _as_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _as_dict(value: object) -> dict[str, object] | None:
    return value if isinstance(value, dict) else None


def _write_gt(
    data_dir: Path, case: dict[str, object], ground_truth: dict[str, object]
) -> Path:
    gt = dict(ground_truth)
    case_id = str(case["case_id"])
    gt.setdefault("gt_id", str(case.get("ground_truth_ref") or f"gt_{case_id}"))
    gt["case_id"] = case_id
    path = data_dir / "ground_truths" / f"{gt['gt_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="手工冻结 iterate 案例")
    parser.add_argument("--agent", required=True, choices=iterable_agent_ids())
    parser.add_argument("--input", required=True, type=Path, help="输入 JSON 路径")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args(argv)

    payload = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        print("输入 JSON 必须是对象", file=sys.stderr)
        return 2

    adapter = get_adapter(args.agent)
    try:
        event_time = _parse_event_time(payload.get("event_time"))
        case = await build_case(
            adapter,
            event_title=str(payload.get("event_title") or args.agent),
            event_time=event_time,
            telegraph_records=_as_list(payload.get("telegraph_records")),
            market_snapshot=_as_dict(payload.get("market_snapshot")),
            industry_graph=_as_dict(payload.get("industry_graph")),
            meta=_as_dict(payload.get("meta")),
            window_extra=_as_dict(payload.get("window_extra")),
            data_dir=args.data_dir,
        )
    except ValueError as exc:
        print(f"产片失败：{exc}", file=sys.stderr)
        return 2

    result: dict[str, object] = {"case_id": case["case_id"], "agent_id": adapter.agent_id}
    ground_truth = _as_dict(payload.get("ground_truth"))
    if ground_truth:
        gt_path = _write_gt(args.data_dir, case, ground_truth)
        result["gt_path"] = str(gt_path)
        if adapter.ground_truth_kind == "attribution":
            violations = validate_gt_against_case(ground_truth, case)
            result["gt_violations"] = violations
            if violations:
                print(json.dumps(result, ensure_ascii=False, indent=2))
                print("GT 校验未通过，请修正后重跑（或人工签核前修正）", file=sys.stderr)
                return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
