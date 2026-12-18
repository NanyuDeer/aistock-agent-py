"""节点 14：judgment 验证记录（确定性、无 IO、不读时钟）。

把一份 ``JudgmentEnvelope`` 与「次日观测结果」比对，产出可审计的
``JudgmentVerificationRecord``。**核心纪律是诚实**：拿不到可判定的观测或预期
判据时一律 ``not_verifiable`` + 具体原因，绝不编造。

确定性规则（已由单测锁定）：

1. ``observed is None`` 或 ``observed.observed_direction == "unknown"`` → ``not_verifiable``
   （缺观测/方向未知，不判定）；
2. 观测日（``next_trade_date``，缺省取 ``observed_at`` 的自然日）早于
   ``judgment.verify_at`` → ``not_verifiable``（观测早于验证日，不能验证该研判）；
3. 研判 ``attribution_status`` 为 ``insufficient`` / ``not_applicable`` → ``not_verifiable``
   （研判未给出可证伪的归因结论）；
4. 预期判据（均保守提取，提取不到即 ``None``，不猜）：
   - 预期方向：``judgment.market_move["direction"]``（``up``/``down``/``flat``）；
   - 预期主因类别：从 ``judgment.thesis`` 按固定词表做确定性关键词匹配
     （类别 id 或明确中文词，未命中即 ``None``）；
   - ``direction_match``：预期方向可用时比较观测方向；
   - ``cause_match``：预期类别与 ``observed_primary_category`` 均可用时比较是否相等；
5. 两个维度都不可比较 → ``not_verifiable``；
6. 判定：
   - 可比较维度全部命中 → ``correct``；但若 ``expected_status == "hypothesis"``
     （假设级判断）则封顶为 ``partially_correct``（不把假设当成已证实）；
   - 可比较维度部分命中（含只有单一维度命中）→ ``partially_correct``；
   - 可比较维度全部未命中 → ``wrong``。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from aistock_agent.schemas.top_level_contract import JudgmentEnvelope, NodeStatus

VerifyVerdict = Literal["correct", "partially_correct", "wrong", "not_verifiable"]
ObservedDirection = Literal["up", "down", "flat", "unknown"]

_KNOWN_DIRECTIONS = frozenset({"up", "down", "flat"})
_NO_CLAIM_STATUSES = frozenset({"insufficient", "not_applicable"})

#: thesis → 主因类别的固定词表（顺序即优先级；只认明确信号，未命中返回 None）。
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "domestic_macro_policy",
        (
            "domestic_macro_policy",
            "降准",
            "降息",
            "货币政策",
            "财政政策",
            "国内政策",
            "央行",
        ),
    ),
    (
        "global_risk_liquidity",
        (
            "global_risk_liquidity",
            "美联储",
            "海外流动性",
            "全球风险",
            "美债",
            "外围市场",
            "风险偏好",
        ),
    ),
    (
        "industry_technology_supply",
        (
            "industry_technology_supply",
            "产业供给",
            "半导体",
            "芯片",
            "技术供给",
            "行业景气",
        ),
    ),
    (
        "market_positioning_liquidity",
        (
            "market_positioning_liquidity",
            "北向资金",
            "融资余额",
            "仓位",
            "交易拥挤",
            "资金面",
            "成交额",
        ),
    ),
)


class ObservedMarketOutcome(BaseModel):
    """次日可观测的市场结果（外部注入；本模块不读取任何行情来源）。"""

    model_config = ConfigDict(extra="forbid")

    observed_at: datetime
    next_trade_date: date | None = None
    observed_direction: ObservedDirection = "unknown"
    observed_primary_category: str | None = None


class JudgmentVerificationRecord(BaseModel):
    """一份研判的验证记录（落库/审计用）。"""

    model_config = ConfigDict(extra="forbid")

    judgment_id: str
    verify_at: date
    next_trade_date: date | None = None
    expected_status: NodeStatus
    expected_primary_category: str | None = None
    observed_direction: str = "unknown"
    observed_primary_category: str | None = None
    direction_match: bool | None = None
    cause_match: bool | None = None
    verdict: VerifyVerdict
    reason: str = ""
    observed_at: datetime | None = None


def _extract_expected_category(thesis: str) -> str | None:
    text = thesis or ""
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(keyword in text for keyword in keywords):
            return category
    return None


def _extract_expected_direction(judgment: JudgmentEnvelope) -> str | None:
    move = judgment.market_move
    if not isinstance(move, Mapping):
        return None
    direction = move.get("direction")
    if isinstance(direction, str) and direction in _KNOWN_DIRECTIONS:
        return direction
    return None


def verify_five_questions(
    judgment: JudgmentEnvelope,
    *,
    observed: ObservedMarketOutcome | None,
) -> JudgmentVerificationRecord:
    """按模块 docstring 的确定性规则验证一份研判（无 IO、不读时钟）。"""
    expected_status = judgment.attribution_status
    verify_at = judgment.verify_at
    expected_category = _extract_expected_category(judgment.thesis)
    expected_direction = _extract_expected_direction(judgment)

    def _record(
        *,
        direction_match: bool | None,
        cause_match: bool | None,
        verdict: VerifyVerdict,
        reason: str,
    ) -> JudgmentVerificationRecord:
        return JudgmentVerificationRecord(
            judgment_id=judgment.judgment_id,
            verify_at=verify_at,
            next_trade_date=(
                observed.next_trade_date if observed is not None else None
            ),
            expected_status=expected_status,
            expected_primary_category=expected_category,
            observed_direction=(
                observed.observed_direction if observed is not None else "unknown"
            ),
            observed_primary_category=(
                observed.observed_primary_category if observed is not None else None
            ),
            direction_match=direction_match,
            cause_match=cause_match,
            verdict=verdict,
            reason=reason,
            observed_at=observed.observed_at if observed is not None else None,
        )

    def _not_verifiable(reason: str) -> JudgmentVerificationRecord:
        return _record(
            direction_match=None,
            cause_match=None,
            verdict="not_verifiable",
            reason=reason,
        )

    if observed is None:
        return _not_verifiable("缺少次日行情观测，无法验证该研判")
    if observed.observed_direction == "unknown":
        return _not_verifiable("观测方向为 unknown，缺少可判定的行情方向")

    observed_day = (
        observed.next_trade_date
        if observed.next_trade_date is not None
        else observed.observed_at.date()
    )
    if observed_day < verify_at:
        return _not_verifiable(
            f"观测日期 {observed_day.isoformat()} 早于验证日 "
            f"{verify_at.isoformat()}，无法验证该研判"
        )
    if expected_status in _NO_CLAIM_STATUSES:
        return _not_verifiable(
            "研判未给出可验证的归因结论（insufficient/not_applicable）"
        )

    direction_match = (
        observed.observed_direction == expected_direction
        if expected_direction is not None
        else None
    )
    observed_category = (observed.observed_primary_category or "").strip() or None
    cause_match = (
        observed_category == expected_category
        if observed_category is not None and expected_category is not None
        else None
    )
    if direction_match is None and cause_match is None:
        return _not_verifiable(
            "缺少可比较的预期方向或预期主因分类，无法判定该研判"
        )

    matched = [value for value in (direction_match, cause_match) if value is not None]
    if all(matched):
        if expected_status == "hypothesis":
            return _record(
                direction_match=direction_match,
                cause_match=cause_match,
                verdict="partially_correct",
                reason="方向/主因命中，但研判状态为 hypothesis（仅假设级），按部分正确记录",
            )
        return _record(
            direction_match=direction_match,
            cause_match=cause_match,
            verdict="correct",
            reason="预期方向与主因分类均与观测一致",
        )
    if any(matched):
        return _record(
            direction_match=direction_match,
            cause_match=cause_match,
            verdict="partially_correct",
            reason="预期方向与主因分类仅部分与观测一致",
        )
    return _record(
        direction_match=direction_match,
        cause_match=cause_match,
        verdict="wrong",
        reason="预期方向与主因分类均与观测不一致",
    )


__all__ = [
    "JudgmentVerificationRecord",
    "ObservedMarketOutcome",
    "verify_five_questions",
]
