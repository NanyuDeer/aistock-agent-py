"""D2 标准答案人工签核 CLI（T01 模板）。

用法（仓库根目录，服务器/沙盒）::

    # 列出所有 GT 的签核状态
    python scripts/sign_ground_truth.py --list --data-dir data

    # 人工核对快照/语料后签核
    python scripts/sign_ground_truth.py --gt gt_case_20261201_review_xxx \\
        --reviewer 尹辰 --decision approved --data-dir data --notes "已核对快照与语料"

签核只改 ``signoff`` 字段，不改 attribution；``confidence=low`` 的 GT 即使签核也
不会被 ``flag_gate`` 放行（§18.1 第 5 条）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aistock_agent.iterate.gt_signoff import (  # noqa: E402
    SIGNOFF_DECISIONS,
    d2_ground_truth_blockers,
    sign_ground_truth,
)


def _resolve_gt_path(raw: str, data_dir: Path) -> Path:
    """--gt 既接受 gt_id，也接受 .json 路径；否则按 data_dir/ground_truths 解析。"""
    candidate = Path(raw)
    if candidate.suffix == ".json" and candidate.is_file():
        return candidate
    name = raw if raw.endswith(".json") else f"{raw}.json"
    return data_dir / "ground_truths" / name


def _list_status(data_dir: Path) -> int:
    root = data_dir / "ground_truths"
    if not root.is_dir():
        print(f"ground_truths 目录不存在：{root}", file=sys.stderr)
        return 2
    rows: list[dict[str, object]] = []
    for path in sorted(root.glob("gt_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        blockers = d2_ground_truth_blockers(payload)
        rows.append(
            {
                "gt": path.stem,
                "case_id": payload.get("case_id"),
                "confidence": payload.get("confidence"),
                "signed_off": not blockers,
                "blockers": blockers,
            }
        )
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="D2 标准答案人工签核")
    parser.add_argument("--gt", help="gt_id 或 GT JSON 路径")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--reviewer", default="", help="签核人姓名")
    parser.add_argument(
        "--decision",
        default="approved",
        choices=list(SIGNOFF_DECISIONS),
        help="签核结论（默认 approved）",
    )
    parser.add_argument("--reviewed-at", default=None, help="ISO 时间；缺省取当前上海时间")
    parser.add_argument("--notes", default="", help="可选备注（核对依据）")
    parser.add_argument("--list", action="store_true", help="只列出 GT 签核状态")
    args = parser.parse_args(argv)

    if args.list:
        return _list_status(args.data_dir)
    if not args.gt:
        parser.error("--gt 必填（或用 --list 查看全部）")
    if not args.reviewer:
        parser.error("--reviewer 必填")

    path = _resolve_gt_path(args.gt, args.data_dir)
    if not path.is_file():
        print(f"GT 不存在：{path}", file=sys.stderr)
        return 2
    try:
        signed = sign_ground_truth(
            path,
            reviewer=args.reviewer,
            decision=args.decision,
            reviewed_at=args.reviewed_at,
            notes=args.notes,
        )
    except ValueError as exc:
        print(f"签核失败：{exc}", file=sys.stderr)
        return 2

    blockers = d2_ground_truth_blockers(signed)
    print(
        json.dumps(
            {
                "gt": path.stem,
                "signoff": signed.get("signoff"),
                "d2_blockers": blockers,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if not blockers else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
