"""账本读侧最小消费示例 —— 三分钟看到「历史基线怎么说」。

## 为什么单独一个脚本，而不是直接改 data_client
接入包要能独立运行、独立验证，不碰主链路。等研判层决定接的时候，把 `fetch_claims`
搬进 `DataClient` 只是搬二十行代码的事；现在改主链路反而增加一次不必要的风险。

## 它做什么
`GET /internal/claims` → 按 `as_of` 倒序打印，标注每条的格子与了结状态。

## 用法
    PYTHONPATH=src python scripts/show_claims.py
    PYTHONPATH=src python scripts/show_claims.py --before 2026-12-01 --limit 10
    PYTHONPATH=src python scripts/show_claims.py --json

## 口径提醒（详见 specs/2026-11-30-judgment-claims-integration.md）
- `before` 是**排他**上界：回放到交易日 T，传 T 的次一交易日
- `verification` 为 null = 未到期，不是失败
- `confidence` 是「该格子的历史胜率」，不是校准概率，别拿它做阈值分档
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aistock_agent.config import settings  # noqa: E402


def fetch_claims(
    base_url: str,
    token: str,
    before: str | None = None,
    limit: int = 10,
    timeout: float = 10.0,
) -> list[dict]:
    params: dict[str, str] = {"limit": str(limit)}
    if before:
        params["before"] = before
    url = f"{base_url.rstrip('/')}/internal/claims?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"x-internal-token": token})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:200]
        raise SystemExit(f"HTTP {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"连不上 {url}：{exc.reason}")
    if payload.get("code") != 200:
        raise SystemExit(f"接口返回异常：{payload}")
    return payload["data"]["items"]


def cell_of(claim: dict) -> str:
    """`frd:limit|0|20|ALL|ew_all|v1` → `limit0/ew_all/h20`；不可追溯时标注。"""
    ref = claim.get("source_ref") or ""
    if not ref.startswith("frd:"):
        return "未标注"
    parts = ref[4:].split("|")
    if len(parts) < 5:
        return "未标注"
    dim, bucket, horizon, _segment, caliber = parts[:5]
    return f"{dim}{bucket}/{caliber}/h{horizon}"


def status_of(claim: dict) -> tuple[str, str]:
    verification = claim.get("verification")
    if verification is None:
        return "未到期", "—"
    actual = f"{verification['actual_ret'] * 100:+.2f}%"
    return ("方向✓" if verification["is_up"] else "方向✗"), actual


def render(items: list[dict]) -> str:
    if not items:
        return "（该日期之前没有 claim）"
    lines = [f"{'as_of':<12}{'cell':<26}{'conf':>7}  {'状态':<8}{'实际':>9}"]
    for claim in items:
        state, actual = status_of(claim)
        confidence = f"{claim['confidence'] * 100:.1f}%"
        lines.append(f"{claim['as_of']:<12}{cell_of(claim):<26}{confidence:>7}  {state:<8}{actual:>9}")
        lines.append(f"    {claim['statement']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="打印 /internal/claims（账本读侧）")
    parser.add_argument("--before", help="排他上界 YYYY-MM-DD；回放到 T 日传 T 的次一交易日")
    parser.add_argument("--limit", type=int, default=10, help="1~100，默认 10")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    parser.add_argument("--base-url", default=settings.node_api_base_url)
    parser.add_argument("--token", default=settings.internal_api_token)
    args = parser.parse_args()

    items = fetch_claims(args.base_url, args.token, args.before, args.limit)
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    print(f"共 {len(items)} 条（before={args.before or '不限'}，limit={args.limit}）")
    print(render(items))


if __name__ == "__main__":
    main()
