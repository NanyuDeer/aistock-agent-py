"""PIT 宏观预期：共识快照、首发实际值与 surprise 的最小实现。

对应 PRD §4.4「动态市场预期契约」的 V1 子集，只做三件事：

1. **共识快照**：同一 metric/period/unit 的事前共识，带 ``published_at``（首次向市场
   公开的时间）与 ``fetched_at``（系统抓取时间，只作审计）。
2. **首发实际值**：一条独立记录；后续修订是**追加**的新记录，绝不覆盖首发值。
3. **surprise**：只描述「实际相对共识的偏差方向与幅度」。它**不**输出资产利好/利空，
   资产方向只能由 pricing claim 单独判断（PRD §4.4、§5.2）。

没有 ``published_at`` 的共识不能用于「事前共识已知」的判断：取不到公布前截面就拒判，
不用抓取时间替代（PRD §2.3 通过门槛第 2 条）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from aistock_agent.schemas.top_level_contract import (
    EvidenceAdmission,
    EvidenceEnvelope,
    SubjectRef,
)

SurpriseDirection = Literal["above", "below", "in_line", "not_comparable"]
ValueType = Literal["point", "range"]
AggregationMethod = Literal["provider_consensus", "mean", "median", "market_implied", "manual"]

# 数值比较的默认容差：V1 不做统计显著性判断，容差为 0 表示「只有完全相等才算符合」。
# 收紧而不放宽——宁可把一次「大致符合」报成偏差，也不要凭经验抹平。
DEFAULT_TOLERANCE = 0.0


@dataclass(frozen=True)
class ExpectationSnapshot:
    """事前共识快照（kind=structured 的规范化证据来源）。"""

    evidence_id: str
    subject: SubjectRef
    metric: str
    period: str
    unit: str
    expected_value: float
    aggregation_method: AggregationMethod
    published_at: datetime
    fetched_at: datetime
    source_ref: str
    value_type: ValueType = "point"
    dispersion: float | None = None


@dataclass(frozen=True)
class ActualOutcome:
    """实际值记录；``revision_of`` 非空表示这是对某条首发记录的修订。"""

    evidence_id: str
    metric: str
    period: str
    unit: str
    value: float
    published_at: datetime
    fetched_at: datetime
    source_ref: str
    revision_of: str | None = None


def _expectation_title(snapshot: ExpectationSnapshot) -> str:
    return f"{snapshot.metric} {snapshot.period} 事前共识"


def consensus_evidence(snapshot: ExpectationSnapshot) -> EvidenceEnvelope:
    """共识快照 → EvidenceEnvelope（``observed_at`` = 该共识公开的时间）。

    共识在公布前就存在，因此它的「可获得时间」是它被公开/被抓到的时刻，而不是收盘。
    """
    admission: EvidenceAdmission = "ok" if snapshot.source_ref.strip() else "partial"
    return EvidenceEnvelope(
        evidence_id=snapshot.evidence_id,
        kind="structured",
        source=f"consensus:{snapshot.aggregation_method}",
        source_ref=snapshot.source_ref,
        title=_expectation_title(snapshot),
        content=(
            f"metric={snapshot.metric}, period={snapshot.period}, "
            f"expected_value={snapshot.expected_value}, unit={snapshot.unit}, "
            f"dispersion={snapshot.dispersion}, aggregation={snapshot.aggregation_method}"
        ),
        occurred_at=None,
        published_at=snapshot.published_at,
        observed_at=snapshot.published_at,
        fetched_at=snapshot.fetched_at,
        admission=admission,
    )


def actual_evidence(outcome: ActualOutcome) -> EvidenceEnvelope:
    """实际值 → EvidenceEnvelope；修订记录带 ``supersedes`` 说明，靠 title 留痕。"""
    title = f"{outcome.metric} {outcome.period} 实际值"
    if outcome.revision_of:
        title = f"{title}（修订，替代 {outcome.revision_of}）"
    admission: EvidenceAdmission = "ok" if outcome.source_ref.strip() else "partial"
    return EvidenceEnvelope(
        evidence_id=outcome.evidence_id,
        kind="structured",
        source="release:actual",
        source_ref=outcome.source_ref,
        title=title,
        content=(
            f"metric={outcome.metric}, period={outcome.period}, "
            f"value={outcome.value}, unit={outcome.unit}"
        ),
        occurred_at=None,
        published_at=outcome.published_at,
        observed_at=outcome.published_at,
        fetched_at=outcome.fetched_at,
        admission=admission,
    )


@dataclass(frozen=True)
class SurpriseResult:
    """surprise 判定结果：只有偏差，没有资产方向。"""

    direction: SurpriseDirection
    gap: float | None
    unit: str
    statement: str
    reason: str = ""
    comparable: bool = True


def select_consensus(
    snapshots: Iterable[ExpectationSnapshot],
    *,
    before: datetime,
    metric: str,
    period: str,
    unit: str,
) -> ExpectationSnapshot | None:
    """取「公布前最后一条合格共识」：``published_at <= before`` 中最新的一条。

    同对象、同指标、同期间、同单位是硬条件；单位不同一律不比较（PRD §4.4）。
    """
    candidates = [
        snapshot
        for snapshot in snapshots
        if snapshot.metric == metric
        and snapshot.period == period
        and snapshot.unit == unit
        and snapshot.published_at <= before
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda snapshot: (snapshot.published_at, snapshot.evidence_id))


def compare_expectation(
    consensus: ExpectationSnapshot,
    first_published: ActualOutcome,
    *,
    tolerance: float = DEFAULT_TOLERANCE,
) -> SurpriseResult:
    """共识 vs 首发实际值 → surprise。

    三条拒判条件（任一成立即 ``not_comparable``）：

    - 指标 / 期间 / 单位不同对象；
    - 共识公开时间晚于实际值首发时间（事后共识，不是事前预期）；
    - ``value_type=range``：区间共识与点值实际的比较规则未定义。

    输出文本只写偏差（above / below / in_line 与幅度），**不写利好利空**。
    """
    if (
        consensus.metric != first_published.metric
        or consensus.period != first_published.period
        or consensus.unit != first_published.unit
    ):
        return SurpriseResult(
            direction="not_comparable",
            gap=None,
            unit=consensus.unit,
            statement="共识与实际值的指标、期间或单位不一致，无法计算预期差。",
            reason="metric/period/unit 不同对象",
            comparable=False,
        )
    if consensus.value_type != "point":
        return SurpriseResult(
            direction="not_comparable",
            gap=None,
            unit=consensus.unit,
            statement="共识为区间值，V1 未定义区间与点值的比较规则，不计算预期差。",
            reason="value_type=range",
            comparable=False,
        )
    if consensus.published_at > first_published.published_at:
        return SurpriseResult(
            direction="not_comparable",
            gap=None,
            unit=consensus.unit,
            statement="共识快照晚于实际值首次公开时间，不能作为事前预期使用。",
            reason="共识快照晚于首发时间",
            comparable=False,
        )

    gap = round(first_published.value - consensus.expected_value, 4)
    if abs(gap) <= tolerance:
        direction: SurpriseDirection = "in_line"
        statement = (
            f"{consensus.metric} {consensus.period} 实际 {first_published.value}{consensus.unit}，"
            f"与事前共识 {consensus.expected_value}{consensus.unit} 一致。"
        )
    else:
        direction = "above" if gap > 0 else "below"
        word = "高于" if gap > 0 else "低于"
        statement = (
            f"{consensus.metric} {consensus.period} 实际 {first_published.value}{consensus.unit}，"
            f"{word}事前共识 {consensus.expected_value}{consensus.unit} "
            f"（偏离 {abs(gap):.4f}{consensus.unit}）。"
        )
    return SurpriseResult(
        direction=direction,
        gap=gap,
        unit=consensus.unit,
        statement=statement,
    )


def first_published_actual(outcomes: Sequence[ActualOutcome]) -> ActualOutcome | None:
    """同一 metric/period/unit 的首发实际值 = ``published_at`` 最早且非修订的那条。"""
    primary = [outcome for outcome in outcomes if outcome.revision_of is None]
    if not primary:
        return None
    return min(primary, key=lambda outcome: (outcome.published_at, outcome.evidence_id))


def revisions_of(
    outcomes: Sequence[ActualOutcome], first: ActualOutcome
) -> list[ActualOutcome]:
    """首发值之后的修订记录（按公开时间排序），用于留痕而不参与 surprise。"""
    return sorted(
        (outcome for outcome in outcomes if outcome.revision_of == first.evidence_id),
        key=lambda outcome: (outcome.published_at, outcome.evidence_id),
    )
