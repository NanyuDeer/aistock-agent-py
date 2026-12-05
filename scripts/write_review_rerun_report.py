"""把 review 回放产物写成只读 `review_rerun` 报告（G13）。

背景：APP 只读 `agent_analysis_reports` 的 `review` 行；回放不能写回 review
（12-03 有真实 18:30 full 报告），因此新增独立类型 `review_rerun`。本脚本只
读取回放目录（baseline.json / candidate.json / discovery.json），构造对照内容并
POST 到 app-api `/internal/analysis-reports`，不触碰任何历史 review 行。

用法::

    python scripts/write_review_rerun_report.py \
        --rerun-dir docs/agent-outputs/reruns/2026-12-05/2026-12-02
    # 只打印 payload，不写库
    python scripts/write_review_rerun_report.py --rerun-dir ... --dry-run

环境变量：NODE_API_BASE_URL（默认 http://127.0.0.1:56790）、INTERNAL_API_TOKEN。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from aistock_agent.common.review_rerun_report import build_review_rerun_content

_SHANGHAI = timezone(timedelta(hours=8))


def _load_json(path: Path) -> dict[str, object]:
    if not path.exists():
        raise FileNotFoundError(f"缺少回放产物: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} 必须是 JSON object")
    return data


def build_payload(rerun_dir: Path) -> tuple[str, dict[str, object]]:
    discovery = _load_json(rerun_dir / "discovery.json")
    baseline = _load_json(rerun_dir / "baseline.json")
    candidate = _load_json(rerun_dir / "candidate.json")
    date = str(discovery.get("date") or "")
    if not date:
        raise ValueError("discovery.json 缺少 date")
    content = build_review_rerun_content(
        date=date,
        discovery=discovery,
        baseline=baseline,
        candidate=candidate,
        generated_at=datetime.now(_SHANGHAI).isoformat(timespec="seconds"),
    )
    duration = candidate.get("duration_ms")
    payload = {
        "report_type": "review_rerun",
        "report_date": date,
        "content": content,
        "data_source": "frozen_snapshot_rerun",
        "status": "completed",
        "generation_time_ms": duration if isinstance(duration, int) else None,
    }
    return date, payload


async def _post(api_base: str, token: str, payload: dict[str, object]) -> dict[str, object]:
    url = api_base.rstrip("/") + "/internal/analysis-reports"
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            url,
            json=payload,
            headers={"X-Internal-Token": token, "Content-Type": "application/json"},
        )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"app-api 返回非 object: {data!r}")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="写入 review_rerun 只读对照报告")
    parser.add_argument("--rerun-dir", required=True, help="单日回放目录（含 baseline/candidate/discovery）")
    parser.add_argument("--api-base", default=os.getenv("NODE_API_BASE_URL", "http://127.0.0.1:56790"))
    parser.add_argument("--dry-run", action="store_true", help="只打印 payload，不写库")
    args = parser.parse_args(argv)

    rerun_dir = Path(args.rerun_dir).resolve()
    date, payload = build_payload(rerun_dir)
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    token = os.getenv("INTERNAL_API_TOKEN", "")
    if not token:
        print("INTERNAL_API_TOKEN 未设置，拒绝写库")
        return 2
    result = asyncio.run(_post(args.api_base, token, payload))
    print(json.dumps({"date": date, "response": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
