"""V1-M4 评审包生成器（开发回归 / 正式盲测共用）。

只做三件事：冻结哈希 → 生成匿名 A/B 与共用事实卡 → 生成评分表骨架。
**A/B 映射与答案写到 ``_private/``，不进交付包**。

用法::

    ./.venv/Scripts/python.exe scripts/v1_m4_review_package.py \
        --fixture tests/fixtures/brain_v4/v1_m2/2026-12-09 \
        --out docs/planning/m4-dev-2026-12-09 \
        --label 开发回归
"""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from aistock_agent.domain.top_level.market_insight_shadow import (
    compare_with_market_insight,
    run_shadow,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

INPUT_FILES = (
    "state_daily.json",
    "market_insight_daily.json",
    "case.json",
    "slot.json",
    "fixture_meta.json",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load(fixture: Path, name: str) -> dict[str, Any]:
    return json.loads((fixture / name).read_text(encoding="utf-8"))


def freeze_manifest(fixture: Path, label: str) -> dict[str, Any]:
    meta = _load(fixture, "fixture_meta.json")
    return {
        "label": label,
        "trade_date": meta["trade_date"],
        "nominal_cutoff": "19:00",
        "market_window_end": "15:00",
        "computed_at": meta["computed_at"],
        "exported_at": meta["exported_at"],
        "source": meta["source"],
        "files": {name: _sha256(fixture / name) for name in INPUT_FILES},
    }


def _ab_order(sample_id: str) -> tuple[str, str]:
    """确定性 A/B 顺序：sha1 决定谁在前，可复现。"""
    digest = hashlib.sha1(sample_id.encode()).hexdigest()
    return ("v1_shadow", "baseline") if int(digest[0], 16) % 2 == 0 else ("baseline", "v1_shadow")


def _shadow_side(snapshot: Any) -> str:
    lines = []
    for key in ("world_change", "transmission", "expectation", "pricing", "regime_break"):
        state = snapshot.questions[key]
        if hasattr(state, "market_reaction"):
            lines.append(
                f"- {key}: **{state.status}**（反应 {state.market_reaction.status}"
                f" / 隐含 {state.implied_conditions.status}）"
            )
        else:
            note = "；".join(state.missing) if state.missing else "—"
            lines.append(f"- {key}: **{state.status}**（缺口：{note}）")
    return "\n".join(lines)


def _baseline_side(payload: dict[str, Any]) -> str:
    regime = payload.get("regime") or {}
    return "\n".join(
        [
            f"- 现象：{payload.get('phenomenon') or '未覆盖'}",
            f"- 位置：{(payload.get('position') or {}).get('summary') or '未覆盖'}",
            f"- 局面：{regime.get('label') or '未覆盖'}（{regime.get('id')}，第 {regime.get('days')} 天）",
            "- 基线：" + (
                "；".join(
                    f"{item.get('cell')}（P(涨)={item.get('prob_up')}，n_eff={item.get('n_eff')}）"
                    for item in payload.get("baseline") or []
                    if isinstance(item, dict)
                )
                or "未覆盖"
            ),
            f"- 约束：{payload.get('constraint') or '未覆盖'}",
            f"- 失效：{payload.get('invalidation') or '未覆盖'}",
            f"- 降级：{payload.get('degraded') or []}",
        ]
    )


def build(fixture: Path, out: Path, label: str, private_dir: Path | None = None) -> dict[str, Any]:
    raw = _load(fixture, "state_daily.json")
    payload = _load(fixture, "market_insight_daily.json")
    meta = _load(fixture, "fixture_meta.json")
    case = CaseEnvelope.model_validate(_load(fixture, "case.json"))
    slot = SlotEnvelope.model_validate(_load(fixture, "slot.json"))
    run = run_shadow(
        raw,
        case=case,
        slot=slot,
        exported_at=datetime.fromisoformat(meta["exported_at"]),
    )
    snapshot = run.replay.snapshot
    comparison = compare_with_market_insight(run, payload)
    sample_id = f"{meta['trade_date']}:{run.artifact_id}"
    order = _ab_order(sample_id)

    out.mkdir(parents=True, exist_ok=True)
    # 映射与答案另存：默认放到交付目录之外，避免随评审包一起外发
    private = private_dir if private_dir is not None else out.parent / ".m4-private" / out.name
    private.mkdir(parents=True, exist_ok=True)

    manifest = freeze_manifest(fixture, label)
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    sides = {"v1_shadow": _shadow_side(snapshot), "baseline": _baseline_side(payload)}
    seed = hashlib.sha1(sample_id.encode()).hexdigest()[:8]
    ab = [
        f"# 匿名 A/B 对照（{label}）",
        "",
        f"- 样本：{sample_id}",
        # 只暴露种子，不暴露 A/B 与来源的对应关系（映射在 _private 里）
        f"- 顺序种子：{seed}（揭盲前不公开映射）",
        "",
    ]
    for idx, side in enumerate(order, start=1):
        tag = "X" if idx == 1 else "Y"
        ab += [f"## 输出 {tag}", "", sides[side], ""]
    (out / "ab_package.md").write_text("\n".join(ab), encoding="utf-8")

    facts = [
        f"# 共用事实与证据卡（{label}）",
        "",
        f"- 交易日：{meta['trade_date']}",
        f"- 名义 cutoff：19:00；行情窗口终点：15:00",
        f"- computed_at：{meta['computed_at']}",
        f"- exported_at：{meta['exported_at']}",
        f"- 行版本：`{run.replay.snapshot.provenance.row_version}`",
        f"- 回放模式：**{run.mode}**（admitted={run.admitted}）",
        f"- 证据：{', '.join(snapshot.evidence_ids)}（admission={snapshot.evidence[0].admission}）",
        f"- claim：{', '.join(snapshot.claim_ids)}",
        "",
        "## 关键事实",
        "",
        "| 指标 | 值 |",
        "|---|---|",
    ]
    for key, val in (
        ("traded_count", raw.get("traded_count")),
        ("breadth_up_ratio", raw.get("breadth_up_ratio")),
        ("limit_up_count", raw.get("limit_up_count")),
        ("limit_down_count", raw.get("limit_down_count")),
        ("ew_ret", raw.get("ew_ret")),
        ("bucket_breadth", raw.get("bucket_breadth")),
        ("bucket_margin", raw.get("bucket_margin")),
    ):
        facts.append(f"| {key} | {val} |")
    (out / "facts_card.md").write_text("\n".join(facts) + "\n", encoding="utf-8")

    rows = [
        f"# 评分表（{label}）",
        "",
        "> 机械列由脚本生成，**人评列留空**（替代解释质量、结论是否过强）。",
        "",
        "| 问题 | 影子状态 | 证据 | 时点 | 替代解释 | 缺口 | 基线回答 | 一致性 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in comparison.rows:
        q = row.question
        shadow = snapshot.questions[
            {"Q1": "world_change", "Q2": "transmission", "Q3": "expectation",
             "Q4": "pricing", "Q5": "regime_break"}[q.split()[0]]
        ]
        evidence = "有支持" if getattr(shadow, "claims", []) or hasattr(shadow, "market_reaction") else "无"
        on_time = "≤ cutoff" if shadow.status != "insufficient" else "—"
        rows.append(
            f"| {q} | {row.shadow_status} | {evidence} | {on_time} | 待评 | "
            f"{'；'.join(row.shadow_missing) or '—'} | {row.existing[:40]}… | {row.consistency} |"
        )
    rows += [
        "",
        "## 两项独立门禁",
        "",
        f"- **G-Q3 PIT 可用性**：{snapshot.questions['expectation'].status}"
        f"（缺口：{'；'.join(snapshot.questions['expectation'].missing)}）",
        f"- **G-Q4 不过度声称**：反应 {snapshot.questions['pricing'].market_reaction.status}"
        f" / 隐含 {snapshot.questions['pricing'].implied_conditions.status}",
    ]
    (out / "scoring.md").write_text("\n".join(rows) + "\n", encoding="utf-8")

    mapping = {
        "sample_id": sample_id,
        "order": list(order),
        "X": order[0],
        "Y": order[1],
        "artifact_id": run.artifact_id,
        "mode": run.mode,
        "label": label,
    }
    (private / "ab_mapping.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (private / "answers.json").write_text(
        json.dumps(
            {
                "sample_id": sample_id,
                "gates": {
                    "G-Q3": snapshot.questions["expectation"].status,
                    "G-Q4": {
                        "reaction": snapshot.questions["pricing"].market_reaction.status,
                        "implied": snapshot.questions["pricing"].implied_conditions.status,
                    },
                },
                "判定规则": "五问 × 四列；两项门禁独立，不与其它问题等权",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {"manifest": manifest, "mapping": mapping, "mode": run.mode}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--label", default="开发回归")
    parser.add_argument("--private-dir", type=Path, default=None)
    args = parser.parse_args()
    result = build(args.fixture, args.out, args.label, args.private_dir)
    print(json.dumps(result["mapping"], ensure_ascii=False))
    print("mode:", result["mode"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
