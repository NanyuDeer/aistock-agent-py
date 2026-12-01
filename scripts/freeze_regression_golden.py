"""freeze_regression_golden.py — 一次性冻结回归金标准集 CLI（P6.5 双闸门第一道）。

背景：``iterate/regression_golden.gate_case_variant`` 在没有冻结样本时 fail-open
（reason=no_golden），prediction 变体的回归闸门会一直空转。上线前必须先用本脚本
把已验证的 prediction 切片冻结成金标准，**建议 ≥30 条/层**，再打开迭代晋升。

数据来源：``data/cases/<agent>/*.json``（由 ``case_sourcers.prediction_verified_scan``
切出的已验证切片，meta 内含 target / trade_date / prediction / verification）。
只收 verification 非空的样本（无到期验证的记录评不出分，冻结进来只会稀释闸门）。

用法：
  python scripts/freeze_regression_golden.py [--agent prediction] [--limit 30] [--dry-run]

纪律：本脚本只写 ``data/regression_golden/``，不碰生产 prompt 与方法卡；``--dry-run``
只统计不落盘。**不要**在 ``case_pipeline.build_cases_for_adapter`` 里自动冻结——
迭代样本与金标准同源会造成自选择偏差。
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aistock_agent.iterate.case_builder import get_data_dir  # noqa: E402
from aistock_agent.iterate.regression_golden import freeze_golden_set  # noqa: E402

#: 每层建议冻结条数（与 regression_golden._DEFAULT_PER_LAYER 同量级）。
_DEFAULT_LIMIT = 30


def _sample_from_slice(
    payload: dict[str, Any], *, fallback_id: str
) -> dict[str, object] | None:
    """把一片 prediction 切片转成金标准样本；缺验证/缺锚点 → None（跳过）。"""
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        return None
    prediction = meta.get("prediction")
    verification = meta.get("verification")
    if not isinstance(prediction, dict) or not prediction:
        return None
    if not isinstance(verification, dict) or not verification:
        return None
    target = str(meta.get("target") or "").strip()
    trade_date = str(meta.get("trade_date") or "").strip()
    if not target or not trade_date:
        return None
    sample: dict[str, object] = {
        "id": str(payload.get("case_id") or fallback_id),
        "target": target,
        "trade_date": trade_date,
        "prediction": prediction,
        "verification": verification,
    }
    # 切片 meta 显式带分层键则沿用；缺省由 freeze_golden_set 兜底 sector×up。
    for key in ("kind", "scenario"):
        if meta.get(key):
            sample[key] = str(meta[key])
    return sample


def collect_verified_prediction_slices(
    data_dir: Path, *, agent: str = "prediction", limit: int = _DEFAULT_LIMIT
) -> list[dict[str, object]]:
    """读取已验证 prediction 切片（按文件名稳定序），最多 ``limit`` 条。"""
    case_dir = data_dir / "cases" / agent
    if not case_dir.exists():
        return []
    samples: list[dict[str, object]] = []
    for path in sorted(case_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        sample = _sample_from_slice(payload, fallback_id=path.stem)
        if sample is None:
            continue
        samples.append(sample)
        if len(samples) >= max(1, limit):
            break
    return samples


def freeze_from_prediction_slices(
    *,
    data_dir: Path | None = None,
    agent: str = "prediction",
    limit: int = _DEFAULT_LIMIT,
    dry_run: bool = False,
) -> dict[str, object]:
    """采集已验证切片 → 冻结金标准（dry-run 只统计）。返回统计摘要。"""
    base = data_dir or get_data_dir()
    samples = collect_verified_prediction_slices(base, agent=agent, limit=limit)
    if samples and not dry_run:
        freeze_golden_set(samples)
    return {
        "agent": agent,
        "collected": len(samples),
        "frozen": 0 if dry_run else len(samples),
        "dry_run": dry_run,
        "sample_ids": [str(s["id"]) for s in samples],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "冻结回归金标准集（从已验证 prediction 切片一次性采样）。"
            "上线前先冻结 ≥30 条/层，否则 prediction 变体的回归闸门会 fail-open(no_golden)。"
        )
    )
    parser.add_argument(
        "--agent",
        default="prediction",
        help="读取哪个 agent 的切片目录（默认 prediction；只有 prediction 切片含到期验证）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=_DEFAULT_LIMIT,
        help="最多采集条数（默认 30；建议 ≥30 条/层）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计不落盘")
    parser.add_argument("--data-dir", type=Path, default=None, help="iterate 数据根目录覆盖")
    return parser


def main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    summary = freeze_from_prediction_slices(
        data_dir=args.data_dir,
        agent=args.agent,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    mode = "dry-run（未落盘）" if summary["dry_run"] else "已冻结"
    print(
        f"{mode}：采集 {summary['collected']} 条 / 冻结 {summary['frozen']} 条"
        f"（agent={summary['agent']}）"
    )
    if summary["collected"] == 0:
        print(
            "warning: 未找到含 verification 的 prediction 切片，回归闸门将继续 fail-open(no_golden)",
            file=sys.stderr,
        )
        return 1
    if summary["collected"] < args.limit:
        print(
            f"warning: 已验证切片仅 {summary['collected']} 条，未达建议的 ≥{args.limit} 条/层",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
