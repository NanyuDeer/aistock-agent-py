"""A4 方法学习闭环 CLI —— 让 S1→S5 在服务器上一条命令就能推进。

四个子命令，对应 spec §7.5.1 的开启顺序：

```
# S1 挑 A/B 名单（只读）：列出可做配对 A/B 的案例，输出可直接粘贴的 env 行
python -m aistock_agent.iterate.method_learning_cli list-ab-cases --agent review
# S2 注入自证（门禁）：退出码 0 = 可开注入，1 = 不可开
python -m aistock_agent.iterate.method_learning_cli selfcheck
# S4 手动跑一轮聚合 + A/B（不等周 job）
python -m aistock_agent.iterate.method_learning_cli run --today 2026-11-24
# S5 看人工复核待办（ab_passed → 待发布版本号）
python -m aistock_agent.iterate.method_learning_cli pending
```

设计约束：

- **只读优先**：`list-ab-cases` / `pending` / `selfcheck` 不写生产方法卡；`selfcheck` 只落一份证据 JSON。
- **退出码即结论**：`selfcheck` 用 0/1 表达门禁，可直接塞进脚本或 CI，不靠人肉读输出。
- **不在 CLI 里做判断**：所有判定复用 `method_learning` 的纯函数与门禁，CLI 只负责解析参数与打印。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from aistock_agent.config import settings
from aistock_agent.iterate.case_builder import get_data_dir
from aistock_agent.iterate.method_learning import (
    InjectionCheck,
    pending_promotions,
    run_injection_selfcheck,
    run_method_learning,
)

#: 挑名单时的默认 agent（当前唯一有静态方法路由 + 回放入口的 worker）。
_DEFAULT_AGENT = "review"
#: 默认方法卡（与 review 的静态路由一致）。
_DEFAULT_METHOD = "market_trace"
#: 每个错误轴分组默认取几条（均衡取样，避免名单全是同一类错误）。
_DEFAULT_PER_GROUP = 2


@dataclass(frozen=True)
class AbCase:
    """一个可做配对 A/B 的案例（案例 + 标准答案 + 基线评分齐备）。"""

    case_id: str
    axes: tuple[str, ...]
    score: float
    created_at: str


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def available_ab_cases(data_dir: Path | None = None, *, agent_id: str = _DEFAULT_AGENT) -> list[AbCase]:
    """列出可做配对 A/B 的案例：**案例 + 标准答案 + 基线评分**三者齐备才算。

    为什么要求基线评分：配对 A/B 是「同一批样本、新旧两版各跑一遍」，
    基线分能让名单挑选时看到错误分布；缺基线说明该案例还没进过 iterate，
    先跑一次回归再来挑更有意义。

    只读：不写任何文件。
    """
    base = data_dir or get_data_dir()
    case_dir = base / "cases" / agent_id
    if not case_dir.exists():
        return []

    baseline_by_case: dict[str, dict[str, Any]] = {}
    exp_dir = base / "experiments"
    if exp_dir.exists():
        for path in sorted(exp_dir.glob("*_r1_baseline.json")):
            payload = _read_json(path)
            if payload and isinstance(payload.get("case_id"), str):
                baseline_by_case[str(payload["case_id"])] = payload

    cases: list[AbCase] = []
    for path in sorted(case_dir.glob("*.json")):
        if path.name.endswith(".iterated.json"):
            continue
        payload = _read_json(path)
        if not payload:
            continue
        case_id = str(payload.get("case_id") or path.stem)
        gt_ref = payload.get("ground_truth_ref")
        if not isinstance(gt_ref, str) or not (base / "ground_truths" / f"{gt_ref}.json").exists():
            continue
        baseline = baseline_by_case.get(case_id)
        if baseline is None or baseline.get("is_failure") is True:
            continue
        detail = baseline.get("score_detail")
        axes_raw = detail.get("error_axes") if isinstance(detail, dict) else None
        axes = tuple(str(a) for a in axes_raw) if isinstance(axes_raw, list) else ()
        score_raw = baseline.get("score")
        cases.append(
            AbCase(
                case_id=case_id,
                axes=axes,
                score=float(score_raw) if isinstance(score_raw, int | float) else 0.0,
                created_at=str(payload.get("created_at") or baseline.get("created_at") or ""),
            )
        )
    return cases


def select_balanced(cases: list[AbCase], *, per_group: int = _DEFAULT_PER_GROUP) -> list[AbCase]:
    """按错误轴分组均衡取样：每组取最新 ``per_group`` 条。

    为什么要均衡：若名单全压在同一个错误轴（或全是有错误的样本），A/B 只在
    "都错"的样本上比，退化案例容易漏判。分组取样保证名单覆盖不同失败模式 + 干净样本。
    排序固定（组内按 created_at 倒序、组间按轴名），同输入同输出。
    """
    groups: dict[tuple[str, ...], list[AbCase]] = {}
    for case in cases:
        groups.setdefault(tuple(case.axes), []).append(case)

    picked: list[AbCase] = []
    for key in sorted(groups):
        ordered = sorted(groups[key], key=lambda c: (c.created_at, c.case_id), reverse=True)
        picked.extend(ordered[: max(1, per_group)])
    return picked


def _print_ab_cases(picked: list[AbCase], total: int) -> None:
    print(f"可用案例 {total} 条，均衡取样 {len(picked)} 条（按错误轴分组）：\n")
    print(f"{'case_id':<48} {'axes':<24} {'score':>6}  created_at")
    for case in picked:
        axes = ",".join(case.axes) or "clean"
        print(f"{case.case_id:<48} {axes:<24} {case.score:>6.3f}  {case.created_at}")
    ids = ",".join(c.case_id for c in picked)
    print("\n复制到 .env（S1 之后 S4 用）：")
    print(f"METHOD_LEARNING_AB_CASE_IDS={ids}")


async def _selfcheck(
    *,
    data_dir: Path | None,
    agent_id: str,
    method_id: str,
    case_ids: list[str] | None = None,
) -> int:
    """注入自证（S2）：退出码 0=可开注入 / 1=不可开（含未跑成）。"""
    ids = case_ids if case_ids is not None else list(settings.method_learning_ab_case_ids)
    if not ids:
        print(
            "❌ 没有固定案例集：先跑 list-ab-cases 挑名单并写入 METHOD_LEARNING_AB_CASE_IDS。\n"
            "   拿不到案例就不该开注入（不能凭感觉开）。"
        )
        return 1

    check: InjectionCheck = await run_injection_selfcheck(
        agent_id=agent_id,
        method_id=method_id,
        case_ids=ids,
        data_dir=data_dir,
    )
    if check.skipped_reason:
        print(f"❌ 自证未跑成：{check.skipped_reason}（fail-closed，不可开注入）")
        return 1

    comparison = check.comparison
    assert comparison is not None  # skipped_reason 空时必有 comparison
    print(json.dumps(
        {
            "safe_to_enable_injection": check.safe_to_enable,
            "old_mean": comparison.old_mean,
            "new_mean": comparison.new_mean,
            "degraded_case_ids": comparison.degraded_case_ids,
            "reason": comparison.reason,
            "per_case_deltas": comparison.per_case_deltas,
        },
        ensure_ascii=False,
        indent=2,
    ))
    if check.safe_to_enable:
        print("\n✅ 注入不劣于不注入 → 可以开 METHOD_CARD_INJECTION_ENABLED（S3）。")
        return 0
    print("\n❌ 注入导致退化 → 不许开 METHOD_CARD_INJECTION_ENABLED；先查退化案例。")
    return 1


async def _run(data_dir: Path | None, today: date | None) -> int:
    """手动跑一轮闭环（S4）：聚合 → 候选 → A/B。"""
    if not settings.method_learning_enabled:
        print("❌ METHOD_LEARNING_ENABLED=false：先开 S1 再跑（本命令不会自行改配置）。")
        return 1

    results = await run_method_learning(data_dir=data_dir, today=today)
    if not results:
        print("本轮没有达到阈值的错误聚簇（未生成候选）。")
        return 0
    for run in results:
        print(
            f"- {run.candidate.candidate_id}: status={run.candidate.status}"
            + (f" skipped={run.skipped_reason}" if run.skipped_reason else "")
        )
        print(f"  change_summary: {run.candidate.change_summary}")
        if run.comparison is not None:
            print(
                f"  A/B: promote={run.comparison.promote} "
                f"old={run.comparison.old_mean} new={run.comparison.new_mean} "
                f"degraded={run.comparison.degraded_case_ids}"
            )
    return 0


def _pending(data_dir: Path | None) -> int:
    """人工复核待办（S5）：ab_passed 候选 → 待发布版本号（只读）。"""
    pending = pending_promotions(data_dir)
    if not pending:
        print("无待办：没有 ab_passed 的候选需要人工复核。")
        return 0
    print("待人工复核（ab_passed 仅表示可提交复核，代码不会改生产方法卡）：")
    for method_id, version in sorted(pending.items()):
        print(f"- {method_id}: 建议版本 {version} → 人工确认后手改 prompts/methods/{method_id}.yaml")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：子命令解析 + 分派。返回进程退出码。"""
    parser = argparse.ArgumentParser(
        prog="method_learning_cli",
        description="A4 方法学习闭环：挑 A/B 名单 / 注入自证 / 跑一轮 / 看待办",
    )
    # ``--data-dir`` 挂在各子命令上（用 parent parser）：写在子命令后面更符合直觉，
    # 也避免顶层与子命令同名 dest 互相覆盖默认值。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data-dir",
        default=None,
        help="iterate 数据根目录（默认 settings.iterate_data_dir）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list-ab-cases", parents=[common], help="列出可做配对 A/B 的案例（只读）")
    p_list.add_argument("--agent", default=_DEFAULT_AGENT, help="待迭代 agent_id（默认 review）")
    p_list.add_argument("--per-group", type=int, default=_DEFAULT_PER_GROUP, help="每个错误轴取几条")

    p_check = sub.add_parser("selfcheck", parents=[common], help="注入自证（S2）：0=可开注入 / 1=不可开")
    p_check.add_argument("--agent", default=_DEFAULT_AGENT)
    p_check.add_argument("--method", default=_DEFAULT_METHOD)
    p_check.add_argument("--case-ids", default="", help="逗号分隔；缺省读 METHOD_LEARNING_AB_CASE_IDS")

    p_run = sub.add_parser("run", parents=[common], help="手动跑一轮聚合 + A/B（S4）")
    p_run.add_argument("--today", default="", help="窗口结束日 YYYY-MM-DD（缺省今天）")

    sub.add_parser("pending", parents=[common], help="人工复核待办（S5，只读）")

    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else None

    if args.command == "list-ab-cases":
        cases = available_ab_cases(data_dir, agent_id=str(args.agent))
        if not cases:
            print(
                f"没有可用案例：{args.agent} 下需要同时具备「案例 + 标准答案 + 基线评分」。\n"
                "先让 iterate 跑过这些案例（ITERATE_ENABLED=true 的每日任务），再回来挑名单。"
            )
            return 1
        _print_ab_cases(select_balanced(cases, per_group=int(args.per_group)), len(cases))
        return 0

    if args.command == "selfcheck":
        explicit = [c.strip() for c in str(args.case_ids).split(",") if c.strip()]
        return asyncio.run(
            _selfcheck(
                data_dir=data_dir,
                agent_id=str(args.agent),
                method_id=str(args.method),
                case_ids=explicit or None,
            )
        )

    if args.command == "run":
        today = date.fromisoformat(args.today) if args.today else None
        return asyncio.run(_run(data_dir, today))

    if args.command == "pending":
        return _pending(data_dir)

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
