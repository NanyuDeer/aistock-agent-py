"""V1-M4 第二批候选文件校验与逐案复跑（本地文件，只读）。

输入：操作方导出的 `m4-candidates.jsonl`（每行一个交易日：state_daily 行 + payload + exported_at）。
输出：逐案表（交易日 / 两表 computed_at / exported_at / 版本与时点缺证 / 19:00 截面复跑结果）。

用法::

    ./.venv/Scripts/python.exe scripts/v1_m4_verify_batch.py \
        --input <path>/m4-candidates.jsonl --expect-sha256 D1F9... --expect-bytes 38012
"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from aistock_agent.domain.top_level.market_insight_shadow import run_shadow
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

SH = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class CaseResult:
    trade_date: str
    state_computed_at: str
    payload_computed_at: str
    exported_at: str
    state_spec: str
    payload_spec: str
    payload_snapshot_id: str
    mode: str
    evidence: int
    claims: int
    gap: str


def _case(trade_date: date) -> CaseEnvelope:
    return CaseEnvelope.model_validate(
        {
            "case_id": f"case_{trade_date:%Y%m%d}_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": trade_date.isoformat(),
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": f"{trade_date.isoformat()}T19:00:00+08:00",
        }
    )


def _slot(trade_date: date) -> SlotEnvelope:
    target = trade_date + timedelta(days=1)
    return SlotEnvelope.model_validate(
        {
            "case_id": f"case_{trade_date:%Y%m%d}_market_insight_market_ALL_1d",
            "slot": "daily_chain",
            "run_date": trade_date.isoformat(),
            "target_date": target.isoformat(),
            "as_of": f"{trade_date.isoformat()}T19:00:00+08:00",
            "started_at": f"{trade_date.isoformat()}T19:00:30+08:00",
            "backfilled": True,
            "data_cutoff": f"{trade_date.isoformat()}T19:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": f"{trade_date.isoformat()}T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )


def _pick(mapping: Any, key: str) -> str:
    return str(mapping.get(key) or "") if isinstance(mapping, dict) else ""


def verify(path: Path, expect_sha: str | None, expect_bytes: int | None) -> dict[str, Any]:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest().upper()
    lines = [ln for ln in raw.decode("utf-8").splitlines() if ln.strip()]
    file_check = {
        "path": str(path),
        "bytes": len(raw),
        "lines": len(lines),
        "sha256": digest,
        "bytes_ok": expect_bytes is None or len(raw) == expect_bytes,
        "lines_ok": len(lines) == 12,
        "sha256_ok": expect_sha is None or digest == expect_sha.upper(),
    }

    results: list[CaseResult] = []
    for line in lines:
        rec = json.loads(line)
        trade = date.fromisoformat(rec["trade_date"])
        state = rec["state_daily"]
        insight = rec["market_insight_daily"]
        payload = insight.get("payload") or {}
        run = run_shadow(
            state,
            case=_case(trade),
            slot=_slot(trade),
            exported_at=datetime.fromisoformat(rec["exported_at"]),
        )
        results.append(
            CaseResult(
                trade_date=rec["trade_date"],
                state_computed_at=_pick(state, "computed_at"),
                payload_computed_at=_pick(insight, "computed_at"),
                exported_at=rec["exported_at"],
                state_spec=_pick(state, "spec_version"),
                payload_spec=_pick(insight, "spec_version") or _pick(payload, "spec_version"),
                payload_snapshot_id=_pick(payload, "snapshot_id"),
                mode=run.mode,
                evidence=len(run.replay.snapshot.evidence),
                claims=len(run.replay.snapshot.claim_ids),
                gap=run.availability.note if run.availability else "缺 state_daily 行",
            )
        )
    return {"file_check": file_check, "results": results}


def to_markdown(report: dict[str, Any]) -> str:
    fc = report["file_check"]
    rows = report["results"]
    head = [
        "| # | 交易日 | state_daily computed_at | payload computed_at | exported_at | spec | 19:00 判定 | 证据 | claim |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for idx, item in enumerate(rows, start=1):
        head.append(
            f"| {idx} | {item.trade_date} | {item.state_computed_at} | "
            f"{item.payload_computed_at or '—'} | {item.exported_at} | "
            f"{item.state_spec}/{item.payload_spec or '—'} | **{item.mode}** | "
            f"{item.evidence} | {item.claims} |"
        )
    body = [
        f"- 文件：`{Path(fc['path']).name}`",
        f"- 字节：{fc['bytes']}（校验 {'通过' if fc['bytes_ok'] else '不符'}）",
        f"- 行数：{fc['lines']}（校验 {'通过' if fc['lines_ok'] else '不符'}）",
        f"- 整文件 SHA-256：`{fc['sha256']}`（校验 {'通过' if fc['sha256_ok'] else '不符'}）",
        "- 逐案哈希：**未提供**（导出未随行附带单行哈希；整文件哈希不可当作逐案哈希）",
        "",
        "\n".join(head),
    ]
    blocked = sum(1 for r in rows if r.mode == "blocked")
    body.append("")
    body.append(f"- 19:00 截面判定汇总：**blocked {blocked}/{len(rows)}**")
    body.append(
        f"- 证据合计：{sum(r.evidence for r in rows)}；claim 合计：{sum(r.claims for r in rows)}"
    )
    return "\n".join(body)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, type=Path)
    ap.add_argument("--expect-sha256", default=None)
    ap.add_argument("--expect-bytes", type=int, default=None)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()
    report = verify(args.input, args.expect_sha256, args.expect_bytes)
    md = to_markdown(report)
    print(md)
    if args.out is not None:
        args.out.write_text(md + "\n", encoding="utf-8")
        print(f"\nsaved: {args.out}")
    return 0 if all(
        report["file_check"][k] for k in ("bytes_ok", "lines_ok", "sha256_ok")
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
