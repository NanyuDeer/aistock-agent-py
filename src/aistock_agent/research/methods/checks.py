"""方法卡 check 类型 → 确定性检查函数（「人写的算子库」，B6 阶段 2）。

纪律（north-star §1.2 / B6 总纲）：

1. **确定性**：不调 LLM、不读系统时间、不触网；同一输入永远同一结果。
2. **只读**：检查函数不改 trace / snapshot（裁决只由单写者 ``judgment_writer`` 写）。
3. **算子是手写的**：``check`` 类型集合由本模块显式注册；方法卡声明未注册的类型
   只标记 ``skipped``（配置错误要可见），**不在线自动生成新类型**。
4. **不放水**：检查失败必须给出可审计的失败原因（``detail``），调用方据此降级/拒绝。

第一批 4 个检查（与阶段 1 schema 的 check 类型一一对应）：

- ``evidence_traceable``：成立中的候选至少 1 条支持证据，且 id 必须真实存在；
- ``time_order``：主因链 trigger 证据时间不得晚于现象（observable_result）时间；
- ``evidence_weight``：反证条数不得多于支持证据条数；
- ``evidence_sufficiency``：confirmed 但支持来源数不足 → 必须降级。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Protocol
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.config import settings
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)
from aistock_agent.trace.chain import CausalNode

logger = structlog.get_logger()

#: 「主张成立」的候选状态：只有这些才需要自证有证据；
#: rejected/insufficient 本就是被否/证据不足的结论，无支持证据不算违规。
_ASSERTING_STATUSES = frozenset({"supported", "weak"})

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _as_utc(value: datetime) -> datetime:
    """datetime 归一为 UTC；naive 按 UTC 解释（与项目其他时间口径一致）。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _is_date_only_utc(value: datetime) -> bool:
    """是否为「日期精度」时间：UTC 下恰为 00:00:00.000000。

    市场事实来源（market_fact 如 INDEX_*/BREADTH_ALL）的 occurred_at 常为
    ``YYYY-MM-DDT00:00:00+00:00``（UTC 午夜，只表达自然日）。这种值换算到
    上海是 08:00，直接当具体时刻比较会把同日盘中新闻误判「晚于现象」。
    """
    return _as_utc(value).time() == time(0, 0, 0)


@dataclass(frozen=True)
class CheckResult:
    """一次确定性检查的结果（passed=False 时 detail 必须说明原因）。"""

    check: str
    passed: bool
    detail: str
    #: True = 本次检查不适用（无链/无声明/未注册类型），既不算通过也不算失败
    skipped: bool = False


class CheckFn(Protocol):
    def __call__(
        self,
        trace: MarketTraceResult,
        snapshot: MarketTraceSnapshot,
        field: str | None,
        expect: str,
        *,
        extra_sources: Mapping[str, SourceRecord] | None = None,
    ) -> CheckResult: ...


def _all_sources(
    snapshot: MarketTraceSnapshot,
    extra_sources: Mapping[str, SourceRecord] | None,
) -> Mapping[str, SourceRecord]:
    """证据合法集合 = 冻结快照 ∪ 检索登记表（A2 的单一证据命名空间）。"""
    return {**snapshot.sources, **(extra_sources or {})}


def _main_candidate(trace: MarketTraceResult) -> CandidateExplanation | None:
    """主假设：primary_chain_id 指向的候选，退化为第一个 supported 候选。"""
    if trace.primary_chain_id is not None:
        found = next((c for c in trace.candidates if c.id == trace.primary_chain_id), None)
        if found is not None:
            return found
    return next((c for c in trace.candidates if c.status == "supported"), None)


def _scoped_candidates(
    trace: MarketTraceResult, field: str | None
) -> tuple[list[CandidateExplanation], bool]:
    """按声明 ``field`` 取检查范围；返回 (候选列表, 是否跳过)。

    - ``all_candidates`` / 空 → 全部「主张成立」的候选；
    - ``main_hypothesis`` → 主假设（无主假设 → 跳过）。
    """
    if field in (None, "", "all_candidates"):
        return [c for c in trace.candidates if c.status in _ASSERTING_STATUSES], False
    if field == "main_hypothesis":
        main = _main_candidate(trace)
        return ([main] if main is not None else []), main is None
    return [], True


def check_evidence_traceable(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    field: str | None,
    expect: str,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> CheckResult:
    """每条「主张成立」的候选至少 1 条支持证据，且引用 id 必须真实存在。"""
    candidates, skip = _scoped_candidates(trace, field)
    if skip:
        return CheckResult("evidence_traceable", True, "无主假设可查", skipped=True)
    valid_ids = set(_all_sources(snapshot, extra_sources))
    problems: list[str] = []
    for candidate in candidates:
        if not candidate.supporting_evidence_ids:
            problems.append(f"候选 {candidate.id} 无支持证据")
            continue
        unknown = [
            source_id
            for source_id in candidate.supporting_evidence_ids
            if source_id not in valid_ids
        ]
        if unknown:
            problems.append(f"候选 {candidate.id} 引用了未知来源 {unknown}")
    if problems:
        return CheckResult("evidence_traceable", False, "；".join(problems))
    return CheckResult(
        "evidence_traceable", True, f"{len(candidates)} 条成立候选均有可追溯证据"
    )


def _chain_candidate(
    trace: MarketTraceResult, field: str | None
) -> tuple[CandidateExplanation | None, bool]:
    """按声明 ``field`` 取要检查因果链的候选；返回 (候选, 是否跳过)。"""
    if field in (None, "", "primary_chain"):
        candidate_id = trace.primary_chain_id
    elif field == "alternative_chain":
        candidate_id = trace.alternative_chain_id
    elif field == "main_hypothesis":
        return _main_candidate(trace), False
    else:
        return None, True
    if candidate_id is None:
        return None, True
    return next((c for c in trace.candidates if c.id == candidate_id), None), False


def check_time_order(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    field: str | None,
    expect: str,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> CheckResult:
    """trigger 证据时间不得晚于 observable_result 证据时间（时间顺序矛盾即推翻）。"""
    candidate, skip = _chain_candidate(trace, field)
    if skip:
        return CheckResult("time_order", True, "无可查的因果链", skipped=True)
    if candidate is None or candidate.chain is None:
        return CheckResult("time_order", True, "无因果链可查", skipped=True)

    all_sources = _all_sources(snapshot, extra_sources)
    nodes = {node.stage: node for node in candidate.chain.nodes}
    trigger = nodes.get("trigger")
    observable = nodes.get("observable_result")
    if trigger is None or observable is None:
        return CheckResult("time_order", True, "缺少 trigger/observable_result 节点", skipped=True)

    def _times(node: CausalNode) -> list[datetime]:
        times: list[datetime] = []
        for source_id in node.evidence_ids:
            source = all_sources.get(source_id)
            if source is not None and source.occurred_at is not None:
                times.append(source.occurred_at)
        return times

    trigger_times = _times(trigger)
    observable_times = _times(observable)
    if not trigger_times or not observable_times:
        return CheckResult("time_order", True, "证据缺少发生时间", skipped=True)

    # 日期精度口径：observable 任一时间为 UTC 午夜（date-only）时，不能断言同日
    # 具体时刻先后——改按 Asia/Shanghai 自然日比较（同日通过，跨日倒序才推翻）。
    if any(_is_date_only_utc(item) for item in observable_times):
        latest_trigger_date = max(
            _as_utc(item).astimezone(_SHANGHAI).date() for item in trigger_times
        )
        earliest_observable_date = min(
            _as_utc(item).astimezone(_SHANGHAI).date() for item in observable_times
        )
        if latest_trigger_date > earliest_observable_date:
            return CheckResult(
                "time_order",
                False,
                f"trigger 最晚上海日期 {latest_trigger_date.isoformat()} 晚于 "
                f"observable_result 最早上海日期 {earliest_observable_date.isoformat()}"
                "（observable 为日期精度，按上海日期（Asia/Shanghai 自然日）比较）",
            )
        return CheckResult(
            "time_order",
            True,
            "触发不晚于现象（observable 为日期精度，按上海日期（Asia/Shanghai 自然日）比较）",
        )

    latest_trigger = max(_as_utc(item) for item in trigger_times)
    earliest_observable = min(_as_utc(item) for item in observable_times)
    if latest_trigger > earliest_observable:
        return CheckResult(
            "time_order",
            False,
            f"trigger 最晚 {latest_trigger.isoformat()} 晚于 observable_result 最早 "
            f"{earliest_observable.isoformat()}",
        )
    return CheckResult("time_order", True, "触发不晚于现象")


def check_evidence_weight(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    field: str | None,
    expect: str,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> CheckResult:
    """反证条数不得多于支持证据条数（去重后按条数比较）。"""
    del snapshot, extra_sources  # 只比候选内部的引用条数
    candidates, skip = _scoped_candidates(trace, field)
    if skip:
        return CheckResult("evidence_weight", True, "无主假设可查", skipped=True)

    problems: list[str] = []
    for candidate in candidates:
        supporting = len(set(candidate.supporting_evidence_ids))
        counter = len(set(candidate.counter_evidence_ids))
        if counter > supporting:
            problems.append(
                f"候选 {candidate.id} 反证 {counter} 条 > 支持 {supporting} 条"
            )
    if problems:
        return CheckResult("evidence_weight", False, "；".join(problems))
    return CheckResult("evidence_weight", True, "反证不强于支持证据")


def check_evidence_sufficiency(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    field: str | None,
    expect: str,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> CheckResult:
    """confirmed 但主假设去重支持来源数 < 阈值 → 证据不足，必须降级。"""
    del snapshot, extra_sources  # 只数主假设自己的支持来源
    if field not in (None, "", "confirmed"):
        return CheckResult("evidence_sufficiency", True, f"未知 field={field}", skipped=True)
    if trace.attribution_status != "confirmed":
        return CheckResult(
            "evidence_sufficiency", True, "已非 confirmed（无需再降级）", skipped=True
        )
    main = _main_candidate(trace)
    if main is None:
        return CheckResult("evidence_sufficiency", True, "无主假设可查", skipped=True)

    min_sources = settings.method_card_evidence_sufficiency_min_sources
    distinct_sources = len(set(main.supporting_evidence_ids))
    if distinct_sources < min_sources:
        return CheckResult(
            "evidence_sufficiency",
            False,
            f"confirmed 但主假设支持来源仅 {distinct_sources} 条（阈值 {min_sources}）→ 应降级",
        )
    return CheckResult(
        "evidence_sufficiency", True, f"主假设支持来源 {distinct_sources} 条 ≥ 阈值 {min_sources}"
    )


_CHECKS: dict[str, CheckFn] = {
    "evidence_traceable": check_evidence_traceable,
    "time_order": check_time_order,
    "evidence_weight": check_evidence_weight,
    "evidence_sufficiency": check_evidence_sufficiency,
}


def supported_check_types() -> tuple[str, ...]:
    """已注册的 check 类型（固定排序；新增类型必须写代码注册）。"""
    return tuple(sorted(_CHECKS))


def run_check(
    decl: object,
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> CheckResult:
    """按声明分派到检查函数。

    声明形态：``{"check": ..., "field": ..., "expect": ...}``。旧卡的自然语言
    字符串条目无法执行 → skipped；未注册类型 → skipped + 日志（配置错误可见，
    但绝不静默视为「通过了一条真实检查」）。
    """
    if not isinstance(decl, Mapping):
        return CheckResult("<legacy>", True, "自然语言停止条件无法确定性执行", skipped=True)

    check = str(decl.get("check") or "").strip()
    if not check:
        return CheckResult("<empty>", True, "声明缺少 check 类型", skipped=True)
    fn = _CHECKS.get(check)
    if fn is None:
        logger.warning("method_card_unknown_check", check=check)
        return CheckResult(check, True, f"未注册的 check 类型：{check}（需写代码补充算子）", skipped=True)

    raw_field = decl.get("field")
    field = raw_field if isinstance(raw_field, str) else None
    expect = str(decl.get("expect") or "")
    return fn(trace, snapshot, field, expect, extra_sources=extra_sources)


__all__ = [
    "CheckResult",
    "check_evidence_sufficiency",
    "check_evidence_traceable",
    "check_evidence_weight",
    "check_time_order",
    "run_check",
    "supported_check_types",
]
