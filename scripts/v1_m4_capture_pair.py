"""V1-M4 首对样本采集与准入（生产只读）。

一次性完成：同一次只读查询取当日 `state_daily` + `market_insight_daily` 原始行 →
留档 + 记 read_at（带时区）+ 逐文件 SHA-256 → 本地核验版本链与可读凭证 → 跑影子。

只读：SELECT 而已；不写生产。任何一步不通过就不产出正式包，只留原始记录与拒绝原因。

用法::

    ./.venv/Scripts/python.exe scripts/v1_m4_capture_pair.py --date 2026-12-14
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from aistock_agent.domain.top_level.market_insight_shadow import (
    StateFacts,
    row_version,
    run_shadow,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

SH = ZoneInfo("Asia/Shanghai")
HOST = "aistock@121.37.46.229"
OUT_ROOT = Path("tests/fixtures/brain_v4/v1_m4")


def _query(date_str: str) -> dict[str, Any]:
    """一次查询同时取两表原始行（同一次读取，不拼接两次结果）。"""
    sql = (
        "SELECT json_build_object("
        "'state_daily', (SELECT row_to_json(t) FROM (SELECT * FROM state_daily "
        f"WHERE trade_date = '{date_str}') t),"
        "'market_insight_daily', (SELECT row_to_json(m) FROM (SELECT * FROM market_insight_daily "
        f"WHERE trade_date = '{date_str}') m)"
        ")::text"
    )
    cmd = ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", HOST,
           f"docker exec pg psql -U root -d aistock -t -A -c \"{sql}\""]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise SystemExit(f"查询失败：{out.stderr.strip()[:300]}")
    raw = out.stdout.strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else {}


def _write(path: Path, payload: Any) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _slot(date_str: str) -> SlotEnvelope:
    day = datetime.fromisoformat(date_str).date()
    return SlotEnvelope.model_validate(
        {
            "case_id": f"case_{day:%Y%m%d}_market_insight_market_ALL_1d",
            "slot": "daily_chain",
            "run_date": day.isoformat(),
            "target_date": (day + timedelta(days=1)).isoformat(),
            "as_of": f"{day.isoformat()}T19:00:00+08:00",
            "started_at": f"{day.isoformat()}T19:00:30+08:00",
            "backfilled": True,
            "data_cutoff": f"{day.isoformat()}T19:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": f"{day.isoformat()}T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    args = ap.parse_args(argv)
    date_str = args.date

    data = _query(date_str)
    # read_at 代表读取成功并解析完成的时刻：必须在查询返回之后生成，
    # 不能在 SSH 查询前预先生成（否则会把连接失败/耗时空转伪装成截止前读取）。
    read_at = datetime.now(SH).isoformat(timespec="microseconds")
    state = data.get("state_daily")
    insight = data.get("market_insight_daily")
    if not state or not insight:
        print(json.dumps({
            "date": date_str, "status": "not_ready", "read_at": read_at,
            "state_daily": bool(state), "market_insight_daily": bool(insight),
            "note": "日链尚未产出当日两表；采集窗口为产出后至 19:00 前",
        }, ensure_ascii=False, indent=2))
        return 2

    out = OUT_ROOT / date_str
    out.mkdir(parents=True, exist_ok=True)
    payload = insight.get("payload") or {}
    sha_state = _write(out / "state_daily.json", state)
    sha_insight = _write(out / "market_insight_daily.json", insight)

    facts = StateFacts.from_payload(state)
    actual = row_version(facts) if facts is not None else ""
    declared = str(((payload.get("provenance") or {}).get("state") or {}).get("row_version_id") or "")

    meta = {
        "trade_date": date_str,
        "read_at": read_at,
        "state_computed_at": str(state.get("computed_at") or ""),
        "payload_computed_at": str(insight.get("computed_at") or ""),
        "state_spec": str(state.get("spec_version") or ""),
        "payload_spec": str(insight.get("spec_version") or payload.get("spec_version") or ""),
        "state_row_version": actual,
        "baseline_row_version_id": declared,
        "source": "生产只读导出（单次 SELECT，两表同行）",
        "files": {"state_daily.json": sha_state, "market_insight_daily.json": sha_insight},
        # 同一次读取即两份产物的可读时刻：早于 cutoff 才算数
        "cutoff_readable_proof": read_at,
        "baseline_readable_proof": read_at,
        "readability_note": "两份产物由同一次 SELECT 读出，read_at 即二者共同的可读时刻",
    }
    (out / "fixture_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    slot = _slot(date_str)
    (out / "slot.json").write_text(
        json.dumps(slot.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    case = CaseEnvelope.model_validate(
        {
            "case_id": f"case_{datetime.fromisoformat(date_str):%Y%m%d}_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": date_str,
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": f"{date_str}T19:00:00+08:00",
        }
    )
    (out / "case.json").write_text(
        json.dumps(case.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    run = run_shadow(
        state, case=case, slot=slot,
        exported_at=datetime.now(SH),
    )
    result = {
        "date": date_str, "read_at": read_at,
        "state_computed_at": meta["state_computed_at"],
        "payload_computed_at": meta["payload_computed_at"],
        "state_row_version": actual, "baseline_row_version_id": declared,
        "version_match": bool(actual) and actual == declared,
        "sha256": meta["files"],
        "mode": run.mode, "admitted": run.admitted,
        "availability_note": run.availability.note if run.availability else "",
        "evidence": len(run.replay.snapshot.evidence),
        "claims": len(run.replay.snapshot.claim_ids),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["version_match"] and run.admitted else 3


if __name__ == "__main__":
    raise SystemExit(main())
