"""B5 flag 灰度门控 —— 同一冻结案例集上「flag 关 vs 开」两臂回放 + 不退化判定。

为什么单独一层（B5 spec §2.2/§2.3）：
- 灰度开 flag 前必须先证明「开了不退化」，否则线上回归无法归因是 flag 还是外部波动；
- 复用既有回放基础设施（``replay_runner`` + ``evaluate_attribution`` /
  ``evaluate_verification``）与既有晋级判据（``compare_method_ab``：逐案例容差内
  不劣 + 均值不劣），不另立一套阈值；
- **fail-closed**：无案例 / 案例或标准答案读不到 / 回放超时失败 / flag 名非法时，
  绝不给「可开」结论（``safe_to_enable`` 恒 False）。

用法（在 aistock-agent-py/ 下执行）::

    python -m aistock_agent.iterate.flag_gate gate \\
        --agent review --flag review_v4_enhancement --case-ids case_a,case_b

退出码：0 = 可开（不退化）；1 = 退化（回滚/不放行）；2 = 未跑成（fail-closed）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, get_args, get_origin

import structlog

from aistock_agent.config import Settings
from aistock_agent.iterate.adapters import get_adapter, iterable_agent_ids
from aistock_agent.iterate.artifact_scorers import (
    evaluate_briefing,
    evaluate_dual_layer,
    evaluate_position,
    evaluate_ranking,
    evaluate_report,
)
from aistock_agent.iterate.case_builder import get_data_dir, load_case
from aistock_agent.iterate.evaluator import evaluate_attribution
from aistock_agent.iterate.ground_truth import load_ground_truth
from aistock_agent.iterate.gt_signoff import d2_ground_truth_blockers
from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS
from aistock_agent.research.methods.evaluator import ABComparison, compare_method_ab
from aistock_agent.research.verification.verification_score import (
    evaluate_verification,
    verification_gt_from_case,
)

logger = structlog.get_logger()

#: 回放函数签名（与 ``variant_engine._run_replay_subprocess`` 对齐）：
#: (agent_id, case_id, variant_hash, extra_env) -> 回放输出。
ReplayFn = Callable[[str, str, str, Mapping[str, str]], Awaitable[dict[str, object]]]
#: 打分函数签名：[冻结案例, 回放输出] -> 0-1 分。
ScoreFn = Callable[["GateCase", Mapping[str, object]], Awaitable[float]]


@dataclass(frozen=True)
class GateCase:
    """一个冻结案例：切片 + 标准答案（归因型用 GT，验证型用 case.meta）。"""

    case_id: str
    case: dict[str, object]
    ground_truth: dict[str, object]


@dataclass(frozen=True)
class FlagGateRun:
    """一次门控运行的结果与证据。

    ``skipped_reason`` 非空 = 未真正跑成；此时 ``safe_to_enable`` 必须为 False，
    不许把"没跑"读成"没退化"。
    """

    flag: str
    agent_id: str
    case_ids: tuple[str, ...]
    off_scores: dict[str, float] = field(default_factory=dict)
    on_scores: dict[str, float] = field(default_factory=dict)
    comparison: ABComparison | None = None
    skipped_reason: str = ""
    evidence_path: str = ""
    eps: float = 0.0

    @property
    def safe_to_enable(self) -> bool:
        """是否可开该 flag（未跑成 / 任一案例退化 → False，fail-closed）。"""
        return bool(self.comparison is not None and self.comparison.promote)

    def to_payload(self) -> dict[str, object]:
        return {
            "flag": self.flag,
            "agent_id": self.agent_id,
            "case_ids": list(self.case_ids),
            "off_scores": self.off_scores,
            "on_scores": self.on_scores,
            "comparison": (
                self.comparison.model_dump(mode="json") if self.comparison else None
            ),
            "safe_to_enable": self.safe_to_enable,
            "skipped_reason": self.skipped_reason,
            "eps": self.eps,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }


def _literal_values(flag: str) -> list[str] | None:
    """返回 Settings 字段的 Literal 允许值；非 Literal 返回 None。"""
    field_info = Settings.model_fields.get(flag)
    if field_info is None:
        return None
    annotation = field_info.annotation
    if get_origin(annotation) is Literal:
        return [str(v) for v in get_args(annotation)]
    return None


def mode_env_name(flag: str) -> str:
    """capability 枚举/布尔字段 → 环境变量名；其他类型拒绝。"""
    field_info = Settings.model_fields.get(flag)
    if field_info is None:
        raise ValueError(f"未知 flag: {flag}（必须是 Settings 的字段名）")
    if field_info.annotation is bool or _literal_values(flag) is not None:
        return flag.upper()
    raise ValueError(
        f"{flag} 不是 bool/Literal 开关（annotation={field_info.annotation!r}），拒绝当灰度 flag"
    )


def default_arm_values(flag: str) -> tuple[str, str]:
    """布尔→false/true；枚举→off/首个 shadow（无 shadow 则第二个值）。"""
    values = _literal_values(flag)
    if values is None:
        return "false", "true"
    off = "off" if "off" in values else values[0]
    on = "shadow" if "shadow" in values else next(
        (value for value in values if value != off), off
    )
    return off, on


def _validate_arm_value(flag: str, value: str) -> None:
    values = _literal_values(flag)
    if values is not None and value not in values:
        raise ValueError(f"{flag} 不支持取值 {value!r}，允许：{values}")


def _parse_prediction_payload(raw: str) -> dict[str, object] | None:
    """回放输出 → 预判对象 dict；非 JSON/非对象返回 None（调用方按失败轮算 0 分）。"""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _default_score(
    gate_case: GateCase, output: Mapping[str, object], *, agent_id: str
) -> float:
    """默认打分：归因型走 evaluate_attribution（LLM judge），验证型走 evaluate_verification。

    归因型的评分文本优先取 ``structured.report_text``（长文报告），缺失才回退
    ``final_response``——event 的 final_response 只是 150 字播报摘要，直接评分会
    让驱动/方向维度天然偏低，误判成新链退化。
    """
    kind = get_adapter(agent_id).ground_truth_kind
    if kind == "ranking":
        return evaluate_ranking(output, gate_case.ground_truth)
    if kind == "briefing":
        return evaluate_briefing(output, gate_case.ground_truth)
    if kind == "dual_layer":
        return evaluate_dual_layer(output, gate_case.ground_truth)
    if kind == "report":
        return evaluate_report(output, gate_case.ground_truth)
    if kind == "position":
        # 节奏大师 RhythmCard.v1：档位 / 体温档 / 外力归因（确定性，不调 LLM）
        return evaluate_position(output, gate_case.ground_truth)

    structured = output.get("structured")
    structured_map = structured if isinstance(structured, dict) else None
    final_response = str(output.get("final_response", ""))
    if structured_map is not None:
        # event 等归因 worker 的 final_response 是 150 字播报摘要；长文报告在
        # structured.report_text，评分必须优先用它，否则驱动/方向维度天然偏低。
        report_text = structured_map.get("report_text")
        if isinstance(report_text, str) and report_text.strip():
            final_response = report_text
    if kind == "verification":
        prediction = _parse_prediction_payload(final_response)
        if prediction is None:
            return 0.0
        _, entries = verification_gt_from_case(gate_case.case)
        return float(evaluate_verification(prediction, entries).total)
    detail = await evaluate_attribution(
        final_response,
        gate_case.ground_truth,
        agent_structured=structured_map,
    )
    return float(detail.total)


def _default_replay(data_dir: Path) -> ReplayFn:
    """默认回放：复用 ``variant_engine._run_replay_subprocess``（含超时/失败语义）。"""

    async def _replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: Mapping[str, str]
    ) -> dict[str, object]:
        from aistock_agent.iterate.variant_engine import _run_replay_subprocess

        return await _run_replay_subprocess(
            agent_id, case_id, variant_hash, extra_env={**extra_env, "ITERATE_DATA_DIR": str(data_dir.resolve())}
        )

    return _replay


def _load_gate_case(case_id: str, base: Path, *, require_ground_truth: bool) -> GateCase:
    """读切片 +（归因型才需要的）标准答案。

    验证驱动 agent（prediction）的标准答案在 ``case.meta`` 里，产片时可能不落
    ground_truths 文件——此时强读 GT 会让门控误报 case_unavailable。
    """
    case = load_case(case_id, data_dir=base)
    ground_truth: dict[str, object] = {}
    if require_ground_truth:
        ground_truth = load_ground_truth(
            str(case.get("ground_truth_ref", "")), data_dir=base
        )
    return GateCase(case_id=case_id, case=case, ground_truth=ground_truth)


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写 JSON（tmp + os.replace，防半写；与 method_learning 同口径）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    os.replace(tmp, path)


async def run_flag_gate(
    *,
    agent_id: str,
    flag: str,
    case_ids: Sequence[str],
    data_dir: Path | None = None,
    replay: ReplayFn | None = None,
    score: ScoreFn | None = None,
    eps: float = 0.0,
    off_value: str | None = None,
    on_value: str | None = None,
) -> FlagGateRun:
    """同一冻结案例集上跑 flag 关/开两臂，判定「开」是否不劣于「关」。

    两臂唯一差异 = flag 环境变量（``<FLAG>=false`` / ``<FLAG>=true``）；其余环境
    继承父进程。判据复用 ``compare_method_ab``：逐案例容差内不劣 + 均值不劣。

    fail-closed 场景（返回 ``skipped_reason``，绝不产 ``safe_to_enable=True``）：
    - 案例集为空；
    - flag 名非法（不是 Settings 的 bool 字段）；
    - 案例或标准答案读不到；
    - GT 无人工签核（``signoff`` 缺失/非法/未 approved）或 ``confidence=low``；
    - 任一臂回放超时/子进程失败/重试后仍无有效输出；
    - flag 不是 bool/Literal 字段，或两臂取值不在枚举内。

    两臂取值：bool flag 默认 false/true；capability 枚举默认 off/shadow
    （没有 shadow 时取第一个非基线值），不会默认直接推到 active。
    """
    off_arm = off_value or ""
    on_arm = on_value or ""
    try:
        env_name = mode_env_name(flag)
        get_adapter(agent_id)  # 未注册 agent 直接 KeyError
        default_off, default_on = default_arm_values(flag)
        off_arm = off_value if off_value is not None else default_off
        on_arm = on_value if on_value is not None else default_on
        _validate_arm_value(flag, off_arm)
        _validate_arm_value(flag, on_arm)
    except (ValueError, KeyError) as e:
        return FlagGateRun(
            flag=flag,
            agent_id=agent_id,
            case_ids=tuple(case_ids),
            skipped_reason=f"invalid_target:{e}",
            eps=eps,
        )

    if agent_id not in REPLAY_READY_AGENTS:
        # adapter 已登记但回放三件套未齐（_build_state/切片读取缺失）：
        # 直接 fail-closed，绝不拿真实调用或 0==0 当门控证据。
        return FlagGateRun(
            flag=flag,
            agent_id=agent_id,
            case_ids=tuple(case_ids),
            skipped_reason=f"replay_unsupported:{agent_id}",
            eps=eps,
        )

    case_list = [c for c in case_ids if c]
    if not case_list:
        return FlagGateRun(
            flag=flag, agent_id=agent_id, case_ids=(), skipped_reason="no_cases", eps=eps
        )

    alert_card = get_adapter(agent_id).ground_truth_kind == "alert_card"
    stock_trace = agent_id == "stock_trace"
    if (alert_card or stock_trace) and (flag, off_arm, on_arm) != ("attribution_mode", "off", "shadow"):
        return FlagGateRun(
            flag=flag, agent_id=agent_id, case_ids=tuple(case_list),
            skipped_reason=f"{agent_id}_requires_attribution_off_shadow", eps=eps,
        )
    if (alert_card or stock_trace) and (len(case_list) < 3 or len(set(case_list)) != len(case_list)):
        return FlagGateRun(
            flag=flag,
            agent_id=agent_id,
            case_ids=tuple(case_list),
            skipped_reason=f"{agent_id}_requires_three_distinct_cases",
            eps=eps,
        )

    base = data_dir or get_data_dir()
    from aistock_agent.iterate.variant_engine import _needs_replay_retry

    require_gt = get_adapter(agent_id).ground_truth_kind != "verification"

    replay_fn = replay or _default_replay(base)

    async def _score_fn(gate_case: GateCase, output: Mapping[str, object]) -> float:
        return await _default_score(gate_case, output, agent_id=agent_id)

    score_fn = score or _score_fn

    off_scores: dict[str, float] = {}
    on_scores: dict[str, float] = {}
    events: set[str] = set()
    has_supported_attribution = False
    check_length = not (alert_card or stock_trace)
    for case_id in case_list:
        try:
            gate_case = _load_gate_case(case_id, base, require_ground_truth=require_gt)
        except Exception as e:  # noqa: BLE001 - 读不到就必须 fail-closed
            logger.warning("flag_gate_case_unavailable", case_id=case_id, error=str(e))
            return FlagGateRun(
                flag=flag,
                agent_id=agent_id,
                case_ids=tuple(case_list),
                skipped_reason=f"case_unavailable:{case_id}",
                eps=eps,
            )

        if require_gt:
            # D2 硬门槛（§9.1/§18.1）：GT 必须人工签核且非低置信，否则不给「可开」。
            blockers = d2_ground_truth_blockers(gate_case.ground_truth)
            if blockers:
                logger.warning(
                    "flag_gate_ground_truth_invalid",
                    case_id=case_id,
                    blockers=blockers,
                )
                return FlagGateRun(
                    flag=flag,
                    agent_id=agent_id,
                    case_ids=tuple(case_list),
                    skipped_reason=f"ground_truth_invalid:{case_id}:{'; '.join(blockers)}",
                    eps=eps,
                )

        stock_evaluation = None
        if stock_trace:
            from aistock_agent.iterate.stock_trace_scorer import prepare_stock_trace_evaluation

            try:
                stock_evaluation = prepare_stock_trace_evaluation(gate_case.case, gate_case.ground_truth, base)
                event_id = stock_evaluation.frozen.event_id
                if event_id in events:
                    raise ValueError("duplicate_authoritative_event")
                events.add(event_id)
            except ValueError as exc:
                return FlagGateRun(
                    flag=flag, agent_id=agent_id, case_ids=tuple(case_list),
                    skipped_reason=f"stock_trace_case_invalid:{case_id}:{exc}", eps=eps,
                )

        alert_evaluation = None
        if alert_card:
            from aistock_agent.iterate.alert_scorer import prepare_alert_evaluation

            try:
                alert_evaluation = prepare_alert_evaluation(gate_case.case, gate_case.ground_truth)
                binding = alert_evaluation.frozen.inputs.event
                assert binding is not None  # prepare_alert_evaluation requires an authority
                if binding.event_id in events:
                    raise ValueError("duplicate_authoritative_event")
                events.add(binding.event_id)
            except ValueError as exc:
                return FlagGateRun(
                    flag=flag, agent_id=agent_id, case_ids=tuple(case_list),
                    skipped_reason=f"alert_case_invalid:{case_id}:{exc}", eps=eps,
                )

        for arm, value, bucket in (
            ("off", off_arm, off_scores),
            ("on", on_arm, on_scores),
        ):
            variant_hash = f"flag_{arm}:{flag}"
            output = await replay_fn(agent_id, case_id, variant_hash, {env_name: value})
            if check_length and _needs_replay_retry(output):
                # LLM 波动容忍：重试一次（与 iterate 基线/变体轮同口径）
                logger.warning(
                    "flag_gate_replay_retry", case_id=case_id, arm=arm, flag=flag
                )
                output = await replay_fn(
                    agent_id, case_id, variant_hash, {env_name: value}
                )
            if (
                output.get("timed_out")
                or output.get("subprocess_failed")
                or (check_length and _needs_replay_retry(output))
            ):
                logger.warning(
                    "flag_gate_replay_failed", case_id=case_id, arm=arm, flag=flag
                )
                return FlagGateRun(
                    flag=flag,
                    agent_id=agent_id,
                    case_ids=tuple(case_list),
                    off_scores=off_scores,
                    on_scores=on_scores,
                    skipped_reason=f"replay_failed:{case_id}:{arm}",
                    eps=eps,
                )
            if stock_evaluation is not None:
                bucket[case_id] = stock_evaluation.score(output, candidate=arm == "on")
                # 正确弃答按单例得分，但整组都弃答不能证明影子归因可用。
                if arm == "on" and bucket[case_id] > 0 and stock_evaluation.status in {"ok", "partial"}:
                    has_supported_attribution = True
                if bucket[case_id] == 0 and (
                    arm == "on"
                    or output.get("structured") != stock_evaluation.frozen.baseline
                    or output.get("final_response") != stock_evaluation.frozen.result.primary_phrase
                ):
                    return FlagGateRun(
                        flag=flag, agent_id=agent_id, case_ids=tuple(case_list),
                        off_scores=off_scores, on_scores=on_scores,
                        skipped_reason=f"stock_trace_{arm}_invalid:{case_id}", eps=eps,
                    )
            elif alert_evaluation is None:
                bucket[case_id] = await score_fn(gate_case, output)
            else:
                bucket[case_id] = alert_evaluation.score(output, candidate=arm == "on")
                if arm == "on" and bucket[case_id] == 0:
                    return FlagGateRun(
                        flag=flag, agent_id=agent_id, case_ids=tuple(case_list),
                        off_scores=off_scores, on_scores=on_scores,
                        skipped_reason=f"alert_candidate_not_supported:{case_id}", eps=eps,
                    )

    # 退化证据保护：两臂对每个案例都是 0 分（典型原因：回放切片未接通 /
    # 输出全 insufficient）→ 没有可比信号，必须 fail-closed，不能因 0==0 放行。
    degenerate = [
        case_id
        for case_id in case_list
        if off_scores.get(case_id, 0.0) <= 0 and on_scores.get(case_id, 0.0) <= 0
    ]
    if len(degenerate) == len(case_list) or (stock_trace and not has_supported_attribution):
        logger.warning("flag_gate_degenerate_evidence", flag=flag, agent_id=agent_id)
        return FlagGateRun(
            flag=flag,
            agent_id=agent_id,
            case_ids=tuple(case_list),
            off_scores=off_scores,
            on_scores=on_scores,
            skipped_reason="degenerate_evidence",
            eps=eps,
        )

    comparison = compare_method_ab(
        case_ids=case_list, old_scores=off_scores, new_scores=on_scores, eps=eps
    )
    run = FlagGateRun(
        flag=flag,
        agent_id=agent_id,
        case_ids=tuple(case_list),
        off_scores=off_scores,
        on_scores=on_scores,
        comparison=comparison,
        eps=eps,
    )
    evidence_path = (
        base
        / "flag_gates"
        / f"{flag}_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    )
    _write_json(evidence_path, run.to_payload())
    logger.info(
        "flag_gate_done",
        flag=flag,
        agent_id=agent_id,
        safe_to_enable=run.safe_to_enable,
        old_mean=comparison.old_mean,
        new_mean=comparison.new_mean,
        degraded=comparison.degraded_case_ids,
    )
    return replace(run, evidence_path=str(evidence_path))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aistock_agent.iterate.flag_gate",
        description="B5 flag 灰度门控：同一冻结案例集上 flag 关/开两臂回放，不退化才放行",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("gate", help="跑两臂回放并判定是否可开")
    gate.add_argument("--agent", required=True, choices=iterable_agent_ids())
    gate.add_argument("--flag", required=True, help="Settings 字段名，如 review_v4_enhancement")
    gate.add_argument("--case-ids", required=True, help="逗号分隔的冻结案例 ID")
    gate.add_argument("--data-dir", default="", help="iterate 数据根目录（默认 settings.iterate_data_dir）")
    gate.add_argument(
        "--eps",
        type=float,
        default=0.0,
        help="单案例容差（默认 0：低于基线即不放行；LLM 抖动大时可放宽，需在 runbook 留痕）",
    )
    gate.add_argument(
        "--off-value",
        default=None,
        help="基线臂取值；bool flag 默认 false，枚举 flag 默认 off",
    )
    gate.add_argument(
        "--on-value",
        default=None,
        help="开启臂取值；bool flag 默认 true，枚举 flag 默认 shadow",
    )
    args = parser.parse_args(argv)

    if args.command != "gate":  # pragma: no cover - argparse 已拦截
        return 2
    case_ids = [c.strip() for c in str(args.case_ids).split(",") if c.strip()]
    run = asyncio.run(
        run_flag_gate(
            agent_id=args.agent,
            flag=args.flag,
            case_ids=case_ids,
            data_dir=Path(args.data_dir) if args.data_dir else None,
            eps=args.eps,
            off_value=args.off_value,
            on_value=args.on_value,
        )
    )
    print(json.dumps(run.to_payload(), ensure_ascii=False, indent=2))
    if run.skipped_reason:
        print(f"未跑成（fail-closed）：{run.skipped_reason}", file=sys.stderr)
        return 2
    if not run.safe_to_enable:
        print("不通过：存在退化案例，禁止开启该 flag", file=sys.stderr)
        return 1
    print("通过：flag 开启后不劣于基线，可进入观察期", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
