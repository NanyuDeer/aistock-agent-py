"""顶层研判派生 — 只做投影与聚合，不产结论，不改仓位。

纯函数：无 IO、无时钟、无随机；不调用 LLM，不读写数据库。
函数只消费 ``aistock_agent.schemas.top_level_contract`` 的契约对象，
不反向依赖 agents / workers / tools / llm / graph。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from aistock_agent.schemas.top_level_contract import (
    EvidenceAdmission,
    EvidenceEnvelope,
    EvidenceSupport,
    JudgmentRead,
    JudgmentReadStatus,
    JudgmentRef,
    NodeStatus,
    Profile,
    SlotEnvelope,
    SlotName,
    SubjectRef,
    ValidFor,
    aggregate_children_status,
    reason_is_specific,
)

# P0 的 horizon 词表为 Nd；未知粒度按单日保守处理。
_HORIZON_DAYS_RE = re.compile(r"^(\d+)d$")


@dataclass(frozen=True)
class JudgmentCandidate:
    """resolve_judgment_reads 的轻量输入，避免依赖完整 JudgmentEnvelope。"""

    judgment_id: str
    profile: Profile
    subject: SubjectRef
    anchor_date: date
    horizon: str
    valid_for: ValidFor


@dataclass(frozen=True)
class SlotReadContext:
    """构造 SlotEnvelope 之前的读取上下文。

    SlotEnvelope 的 V4 要求 reads 与 refs 数量相等，因此「尚未读取」的
    状态无法通过完整信封表达；F4 需要这个轻量上下文来先产出 reads。
    """

    target_date: date
    expected_judgment_refs: Sequence[JudgmentRef]


def aggregate_status(children: Sequence[NodeStatus]) -> NodeStatus:
    """F1：按 spec §4.1 聚合子状态。

    委托 ``schemas.top_level_contract.aggregate_children_status``：
    规则只有一份，避免 schemas 的校验副本与这里漂移。
    """
    return aggregate_children_status(list(children))


def derive_claim_status(
    *,
    supports: Sequence[EvidenceSupport],
    admitted_ids: Collection[str],
    unknowns: Sequence[str],
    alternatives: Sequence[str],
    reason_checker: Callable[[str], bool] = reason_is_specific,
) -> NodeStatus:
    """F2：按 spec §3 派生 claim 状态。

    - 没有通过准入的支持证据 → insufficient；
    - 至少一条准入且 relation=direct、reason 具体，且无未知/替代解释 → confirmed；
    - 其余有有效支持的情况 → hypothesis。
    ``not_applicable`` 由调用方按 profile 适用性直接判定，不在本函数输入内。
    """
    admitted = set(admitted_ids)
    usable = [support for support in supports if support.evidence_id in admitted]
    if not usable:
        return "insufficient"
    has_direct_specific = any(
        support.relation == "direct" and reason_checker(support.reason) for support in usable
    )
    if has_direct_specific and not list(unknowns) and not list(alternatives):
        return "confirmed"
    return "hypothesis"


def check_evidence_admission(
    evidence: EvidenceEnvelope, slot: SlotEnvelope
) -> tuple[EvidenceAdmission, list[str]]:
    """F3：按 spec §5 判定证据在给定 slot 的准入状态，并返回原因。

    判定顺序：
    1. 证据自身 admission=failed，或可用时间晚于 slot.data_cutoff → failed；
    2. purpose=explain_market_window 且可用时间晚于 market_window_end → failed；
    3. 消息类缺 published_at 或结构化类缺 observed_at → partial；
    4. 证据自身 admission=partial（时间齐全）→ partial，作为状态上限；
    5. 否则 ok。
    可用时间：消息类取 published_at，结构化类取 observed_at。
    """
    reasons: list[str] = []
    if evidence.admission == "failed":
        reasons.append("证据自身 admission=failed，不准入")
        return "failed", reasons

    usable_at = evidence.published_at if evidence.kind == "news" else evidence.observed_at
    if usable_at is not None and usable_at > slot.data_cutoff:
        reasons.append(
            f"证据可用时间 {usable_at.isoformat()} 晚于 slot.data_cutoff "
            f"{slot.data_cutoff.isoformat()}"
        )
        return "failed", reasons
    if (
        slot.purpose == "explain_market_window"
        and slot.market_window_end is not None
        and usable_at is not None
        and usable_at > slot.market_window_end
    ):
        reasons.append(
            f"证据可用时间 {usable_at.isoformat()} 晚于行情窗口结束 "
            f"{slot.market_window_end.isoformat()}"
        )
        return "failed", reasons
    if evidence.kind == "news" and evidence.published_at is None:
        reasons.append("消息类证据缺 published_at，无法确认公开时间")
        return "partial", reasons
    if evidence.kind == "structured" and evidence.observed_at is None:
        reasons.append("结构化证据缺 observed_at，无法确认观察时间")
        return "partial", reasons
    # spec §5：partial 限制状态上限；时间齐全时也保留生产者声明的准入上限。
    if evidence.admission == "partial":
        reasons.append("证据自身 admission=partial，准入状态上限为 partial")
        return "partial", reasons
    return "ok", reasons


def _normalize_code(code: str) -> str:
    return code.strip().upper()


def _subject_matches(left: SubjectRef, right: SubjectRef) -> bool:
    # name 只用于展示，不参与标的匹配。
    return left.type == right.type and _normalize_code(left.code) == _normalize_code(right.code)


def _horizon_days(horizon: str) -> int:
    matched = _HORIZON_DAYS_RE.match(horizon.strip().lower())
    if matched is None:
        return 1
    return max(1, int(matched.group(1)))


def _make_read(
    ref: JudgmentRef,
    status: JudgmentReadStatus,
    judgment_id: str | None,
    reason: str,
) -> JudgmentRead:
    return JudgmentRead(
        ref_id=ref.ref_id,
        profile=ref.profile,
        subject=ref.subject,
        anchor_date=ref.anchor_date,
        horizon=ref.horizon,
        valid_for=ref.valid_for,
        status=status,
        judgment_id=judgment_id,
        reason=reason,
    )


def resolve_judgment_reads(
    slot: SlotEnvelope | SlotReadContext,
    candidates: Sequence[JudgmentCandidate],
) -> list[JudgmentRead]:
    """F4：每个 expected_judgment_ref 产出恰好一条 JudgmentRead。

    ``slot`` 可以是完整的 SlotEnvelope，也可以是 SlotReadContext：
    后者用于「reads 尚未产出」的构造前阶段（完整信封受 V4 约束，
    不能带 refs 却没有 reads）。

    判定顺序（写死，防止实现分歧）：
    1. 没有与引用匹配（profile/标的/anchor_date/horizon）的候选 → not_yet_produced；
    2. 有匹配候选，但目标日都晚于 slot.target_date → no_judgment_for_target；
    3. 目标日已到但超出 horizon 窗口 → stale；
    4. 否则 → available。

    有效窗口：``[valid_for.target_date, valid_for.target_date + horizon_days - 1]``。
    因此 1d 研判不能被次日 slot 复用（R3：不能因刚好早一天就推定可用）。
    """
    reads: list[JudgmentRead] = []
    for ref in slot.expected_judgment_refs:
        matches = [
            candidate
            for candidate in candidates
            if candidate.profile == ref.profile
            and candidate.anchor_date == ref.anchor_date
            and candidate.horizon == ref.horizon
            and _subject_matches(candidate.subject, ref.subject)
        ]
        if not matches:
            reads.append(
                _make_read(ref, "not_yet_produced", None, "尚未产出与该引用匹配的研判版本")
            )
            continue

        reached = [
            candidate
            for candidate in matches
            if candidate.valid_for.target_date <= slot.target_date
        ]
        if not reached:
            nearest = min(matches, key=lambda candidate: candidate.valid_for.target_date)
            reads.append(
                _make_read(
                    ref,
                    "no_judgment_for_target",
                    None,
                    f"现有研判面向 {nearest.valid_for.target_date}，"
                    f"未覆盖目标日 {slot.target_date}",
                )
            )
            continue

        best = max(
            reached,
            key=lambda candidate: (candidate.valid_for.target_date, candidate.judgment_id),
        )
        delta = (slot.target_date - best.valid_for.target_date).days
        if delta >= _horizon_days(best.valid_for.horizon):
            reads.append(
                _make_read(
                    ref,
                    "stale",
                    None,
                    f"研判目标日 {best.valid_for.target_date}"
                    f"（horizon={best.valid_for.horizon}）已超出 {slot.target_date} 的有效窗口",
                )
            )
        else:
            reads.append(_make_read(ref, "available", best.judgment_id, ""))
    return reads


def bind_rhythm_case_slot(
    slot_name: SlotName,
    run_date: date,
    prev_anchor: date | None = None,
    next_trading_day: date | None = None,
) -> tuple[date, date]:
    """F5：返回节奏 case 的 ``(anchor_date, target_date)``。

    after_close：``(run_date, next_trading_day)``，缺 next_trading_day 抛 ValueError；
    morning / midday / tail：``(prev_anchor, run_date)``，缺 prev_anchor 抛 ValueError。
    daily_chain 不是节奏 slot，直接抛 ValueError。
    """
    if slot_name == "after_close":
        if next_trading_day is None:
            raise ValueError("after_close 必须提供 next_trading_day")
        return run_date, next_trading_day
    if slot_name in ("morning", "midday", "tail"):
        if prev_anchor is None:
            raise ValueError(f"{slot_name} 必须提供 prev_anchor")
        return prev_anchor, run_date
    raise ValueError(f"slot={slot_name} 不是节奏 slot，不能绑定 rhythm case")


def assert_single_active_version(records: Sequence[Mapping[str, object]]) -> None:
    """F6：A5 的形式化 — 同 (profile, case_id, slot) 活动版本不得多于一条。

    记录需含 ``profile`` / ``case_id`` / ``slot``；``active`` 缺省视为 True。
    """
    groups: dict[tuple[str, str, str], list[str]] = {}
    for record in records:
        for field in ("profile", "case_id", "slot"):
            if field not in record:
                raise ValueError(f"版本记录缺少字段 {field}：{dict(record)!r}")
        if not bool(record.get("active", True)):
            continue
        key = (
            str(record["profile"]),
            str(record["case_id"]),
            str(record["slot"]),
        )
        version = str(
            record.get("version_id")
            or record.get("judgment_id")
            or record.get("decision_id")
            or "?"
        )
        groups.setdefault(key, []).append(version)

    violations = {key: versions for key, versions in groups.items() if len(versions) > 1}
    if violations:
        detail = "；".join(
            f"{profile}/{case_id}/{slot} 有 {len(versions)} 个活动版本：{', '.join(versions)}"
            for (profile, case_id, slot), versions in violations.items()
        )
        raise ValueError(f"同一 (profile, case_id, slot) 只能有一个活动版本：{detail}")
