"""V1-M1：把 Node 的宏观预期 PIT 台账接成 Q3（expectation）的缺口与证据。

三条纪律（对应 2026-12-09 V1-M1 方案 v3 的评审裁决）：

1. **台账 ≠ 证据**。`projection.allowed=false` 时**不构造任何证据对象**（共识也不造）：
   观测数值只留在审计里，Q3 输出 `insufficient` + 具体缺口。
   理由：一条只有「我方看到时刻」的共识，进不了「事前共识已知」的判定；
   硬塞一个 `partial` 证据只会让下游误以为有预期基准（PRD §4.4）。
2. **禁止把 `observed_at` 填进 `published_at`**。前者是「我方可见」，后者是
   「市场公开」。共识的首次公开时刻我们并不掌握 → `published_at=None`，
   准入上限自然是 `partial`；实际值的 `published_at` 只取可复核来源给出的公布时刻。
3. **缺口必须机器可读 + 人可读**。`blockers` 是稳定码（进审计与测试），
   `missing` 是中文缺口句（进 Q3 `QuestionState.missing`），两者由同一张表派生。

本模块只做解析与映射：取数在 `NodeApiClient.get_macro_expectation_pit`，
判定在 Node 侧（`projectPit`），这里不重新实现时间比较逻辑。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog

from aistock_agent.domain.top_level.derive import check_evidence_admission
from aistock_agent.schemas.top_level_contract import EvidenceEnvelope, SlotEnvelope
from aistock_agent.tools.data.data_client import NodeApiClient, node_api

logger = structlog.get_logger()

#: 阻塞原因码 → 人可读缺口句。**唯一一份**：`missing` 与审计共用此表。
BLOCKER_TEXT: dict[str, str] = {
    "no_visible_rows": "cutoff 前没有任何宏观预期观测",
    "no_consensus_before_public_date": "没有公布前的共识观测",
    "no_first_observed_actual": "没有实际值观测",
    "actual_release_time_unproven": "实际公布时刻未获可复核来源证实",
    "first_actual_unverified": "首发实际值未经可复核来源证实",
    "unit_missing": "指标单位缺失，不能跨单位比较",
    "unit_mismatch": "同一期间的指标单位不一致",
    "period_mismatch": "观测的统计期与研判对象不一致",
    "mapping_drift": "同一条目的指标映射发生变化，不能跨该点配对",
    "cross_item_not_paired": "共识与实际值不属于同一次发布",
    "metric_mismatch": "台账指标与研判对象不匹配",
    "pit_unavailable": "宏观预期台账不可用（取数失败）",
    "evidence_after_cutoff": "证据可用时间晚于本次 cutoff",
}

#: 缺省指标键与单位：V1 本批只接中国 CPI 同比。
DEFAULT_METRIC = "CN_CPI_YOY"
DEFAULT_UNIT = "%"


def _dt(value: object) -> datetime | None:
    """宽松解析 ISO 时间；无法解析返回 None（不抛，缺字段要降级不要炸）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int | None:
    """兼容 JSON 数字与 PG bigint 的字符串形态；非整数（如 '1.5'）返回 None。"""
    parsed = _float(value)
    if parsed is None or not parsed.is_integer():
        return None
    return int(parsed)


def _text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class PitObservation:
    """一条观测（同一次发布在不同时刻被看到，就是多条）。"""

    item_id: int | None
    observed_at: datetime | None
    public_date: datetime | None
    public_date_changed: bool
    public_date_drift_sec: int | None
    forecast: float | None
    actual: float | None
    revised: float | None
    unit: str | None
    mapping_drift: bool
    source_ref: str | None


@dataclass(frozen=True)
class ConsensusView:
    value: float
    observed_at: datetime
    item_id: int | None
    source_ref: str | None


@dataclass(frozen=True)
class FirstActualView:
    value: float
    observed_at: datetime
    item_id: int | None
    source_ref: str | None


@dataclass(frozen=True)
class ActualChange:
    field: str
    value: float
    previous_value: float | None
    observed_at: datetime | None
    item_id: int | None


@dataclass(frozen=True)
class CalendarChange:
    item_id: int | None
    from_public_date: datetime | None
    to_public_date: datetime | None
    drift_sec: int | None
    observed_at: datetime | None


@dataclass(frozen=True)
class ReleaseProof:
    """可复核来源给的首发证据。两条都真才允许构造 `ActualOutcome`。"""

    actual_release_time: datetime | None = None
    first_published_value: float | None = None
    proof_source: str | None = None
    actual_release_time_proven: bool = False
    first_value_proven: bool = False

    @property
    def complete(self) -> bool:
        return (
            self.actual_release_time_proven
            and self.first_value_proven
            and self.actual_release_time is not None
            and self.proof_source is not None
        )


@dataclass(frozen=True)
class MacroPitLedger:
    """Node PIT 读数的本地表示。全字段可缺省，缺了就按缺处理。"""

    indicator: str
    period: str
    cutoff: datetime | None
    unit: str | None
    series_key: str | None
    visible_rows: int
    observations: tuple[PitObservation, ...] = ()
    consensus: ConsensusView | None = None
    first_observed_actual: FirstActualView | None = None
    actual_changes: tuple[ActualChange, ...] = ()
    calendar_changes: tuple[CalendarChange, ...] = ()
    declared_public_date: datetime | None = None
    release_proof: ReleaseProof = field(default_factory=ReleaseProof)
    post_hoc: bool = False
    allowed: bool = False
    blockers: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> MacroPitLedger:
        """解析 Node 响应。缺字段/类型不符一律降级，不抛异常。"""
        projection = payload.get("projection")
        blockers_raw = projection.get("blockers") if isinstance(projection, Mapping) else None
        blockers = tuple(
            str(item) for item in (blockers_raw or []) if isinstance(item, str | int | float)
        )
        allowed = bool(projection.get("allowed")) if isinstance(projection, Mapping) else False

        consensus_raw = payload.get("consensus")
        consensus = None
        if isinstance(consensus_raw, Mapping):
            value = _float(consensus_raw.get("value"))
            observed_at = _dt(consensus_raw.get("observed_at"))
            if value is not None and observed_at is not None:
                consensus = ConsensusView(
                    value=value,
                    observed_at=observed_at,
                    item_id=_int(consensus_raw.get("item_id")),
                    source_ref=_text(consensus_raw.get("source_ref")),
                )

        actual_raw = payload.get("first_observed_actual")
        first_actual = None
        if isinstance(actual_raw, Mapping):
            value = _float(actual_raw.get("value"))
            observed_at = _dt(actual_raw.get("observed_at"))
            if value is not None and observed_at is not None:
                first_actual = FirstActualView(
                    value=value,
                    observed_at=observed_at,
                    item_id=_int(actual_raw.get("item_id")),
                    source_ref=_text(actual_raw.get("source_ref")),
                )

        changes: list[ActualChange] = []
        for item in payload.get("actual_changes") or ():
            if not isinstance(item, Mapping):
                continue
            value = _float(item.get("value"))
            if value is None:
                continue
            changes.append(
                ActualChange(
                    field=str(item.get("field") or "actual"),
                    value=value,
                    previous_value=_float(item.get("previous_value")),
                    observed_at=_dt(item.get("observed_at")),
                    item_id=_int(item.get("item_id")),
                )
            )

        calendar = payload.get("calendar")
        calendar_changes: list[CalendarChange] = []
        declared_public_date = None
        if isinstance(calendar, Mapping):
            declared_public_date = _dt(calendar.get("declared_public_date"))
            for item in calendar.get("changes") or ():
                if not isinstance(item, Mapping):
                    continue
                calendar_changes.append(
                    CalendarChange(
                        item_id=_int(item.get("item_id")),
                        from_public_date=_dt(item.get("from")),
                        to_public_date=_dt(item.get("to")),
                        drift_sec=_int(item.get("drift_sec")),
                        observed_at=_dt(item.get("observed_at")),
                    )
                )

        proof_raw = payload.get("release_proof")
        proof = ReleaseProof()
        if isinstance(proof_raw, Mapping):
            proof = ReleaseProof(
                actual_release_time=_dt(proof_raw.get("actual_release_time")),
                first_published_value=_float(proof_raw.get("first_published_value")),
                proof_source=_text(proof_raw.get("proof_source")),
                actual_release_time_proven=bool(proof_raw.get("actual_release_time_proven")),
                first_value_proven=bool(proof_raw.get("first_value_proven")),
            )

        observations: list[PitObservation] = []
        for item in payload.get("observations") or ():
            if not isinstance(item, Mapping):
                continue
            observations.append(
                PitObservation(
                    item_id=_int(item.get("item_id")),
                    observed_at=_dt(item.get("observed_at")),
                    public_date=_dt(item.get("public_date")),
                    public_date_changed=bool(item.get("public_date_changed")),
                    public_date_drift_sec=_int(item.get("public_date_drift_sec")),
                    forecast=_float(item.get("forecast")),
                    actual=_float(item.get("actual")),
                    revised=_float(item.get("revised")),
                    unit=_text(item.get("unit")),
                    mapping_drift=bool(item.get("mapping_drift")),
                    source_ref=_text(item.get("source_ref")),
                )
            )

        return cls(
            indicator=str(payload.get("indicator") or DEFAULT_METRIC),
            period=str(payload.get("period") or ""),
            cutoff=_dt(payload.get("cutoff")),
            unit=_text(payload.get("unit")),
            series_key=_text(payload.get("series_key")),
            visible_rows=_int(payload.get("visible_rows")) or 0,
            observations=tuple(observations),
            consensus=consensus,
            first_observed_actual=first_actual,
            actual_changes=tuple(changes),
            calendar_changes=tuple(calendar_changes),
            declared_public_date=declared_public_date,
            release_proof=proof,
            post_hoc=bool(payload.get("post_hoc")),
            allowed=allowed,
            blockers=blockers,
            payload=dict(payload),
        )


def parse_pit_ledger(payload: object) -> MacroPitLedger | None:
    """非 mapping（取数失败/形状异常）→ None，由调用方记 insufficient。"""
    if not isinstance(payload, Mapping):
        return None
    return MacroPitLedger.from_payload(payload)


@dataclass(frozen=True)
class Q3Expectation:
    """Q3（预期问）的投影结果：要么零证据 + 缺口，要么两条证据。"""

    allowed: bool
    blockers: tuple[str, ...]
    missing: tuple[str, ...]
    evidence: tuple[EvidenceEnvelope, ...] = ()
    post_hoc: bool = False
    audit: Mapping[str, Any] = field(default_factory=dict)

    def to_gap_mapping(self) -> dict[str, tuple[str, ...]]:
        """接到 `JudgmentInput.gaps` 的形状：`{"expectation": (...)}`。"""
        return {"expectation": self.missing}


def _missing_of(blockers: Sequence[str]) -> tuple[str, ...]:
    """blockers → 中文缺口句（去重保序）。未知码原样透出，不吞。"""
    seen: list[str] = []
    for code in blockers:
        text = BLOCKER_TEXT.get(code, code)
        if text not in seen:
            seen.append(text)
    return tuple(seen)


def build_q3_expectation(
    ledger: MacroPitLedger,
    *,
    slot: SlotEnvelope,
    metric: str = DEFAULT_METRIC,
    period: str | None = None,
    unit: str = DEFAULT_UNIT,
    evidence_prefix: str = "ev_macro_pit",
) -> Q3Expectation:
    """台账 → Q3 缺口/证据。

    - 对象不一致（指标/期间/单位）直接补 blocker，**不借用**别期的数值；
    - `allowed=false` → 零证据，`missing` 由 blockers 派生；
    - `allowed=true` → 构造两条证据并逐条过 slot 准入，越界即作废并记 blocker。
    """
    blockers: list[str] = list(ledger.blockers)
    target_period = period if period is not None else ledger.period

    if metric != ledger.indicator:
        blockers.append("metric_mismatch")
    if ledger.period and target_period != ledger.period:
        blockers.append("period_mismatch")
    if ledger.unit is None:
        if "unit_missing" not in blockers:
            blockers.append("unit_missing")
    elif unit != ledger.unit:
        blockers.append("unit_mismatch")

    allowed = ledger.allowed and not any(
        code in blockers
        for code in ("metric_mismatch", "period_mismatch", "unit_missing", "unit_mismatch")
    )

    evidence: list[EvidenceEnvelope] = []
    if allowed:
        consensus = ledger.consensus
        first_actual = ledger.first_observed_actual
        proof = ledger.release_proof
        if consensus is None or first_actual is None or not proof.complete:
            # 理论上 allowed 已经保证齐备；这里做一次防御，绝不半成品投影。
            allowed = False
            for code in (
                "no_consensus_before_public_date" if consensus is None else "",
                "no_first_observed_actual" if first_actual is None else "",
                "first_actual_unverified" if not proof.complete else "",
            ):
                if code and code not in blockers:
                    blockers.append(code)
        else:
            consensus_envelope = EvidenceEnvelope(
                evidence_id=f"{evidence_prefix}_{target_period}_consensus",
                kind="structured",
                source="consensus:provider",
                source_ref=consensus.source_ref,
                title=f"{metric} {target_period} 事前共识",
                content=(
                    f"metric={metric}, period={target_period}, "
                    f"expected_value={consensus.value}, unit={unit}, "
                    "aggregation=provider_consensus, published_at=（未获证）"
                ),
                occurred_at=None,
                # 我们只掌握「我方看到它的时刻」，不掌握共识首次公开时刻。
                published_at=None,
                observed_at=consensus.observed_at,
                fetched_at=consensus.observed_at,
                admission="partial",
            )
            actual_envelope = EvidenceEnvelope(
                evidence_id=f"{evidence_prefix}_{target_period}_actual",
                kind="structured",
                source="release:verified",
                source_ref=proof.proof_source,
                title=f"{metric} {target_period} 首发实际值",
                content=(
                    f"metric={metric}, period={target_period}, "
                    f"value={first_actual.value}, unit={unit}, "
                    f"release_time={proof.actual_release_time.isoformat() if proof.actual_release_time else '?'}"
                ),
                occurred_at=None,
                # 这里可以放真实公布时刻：它来自可复核来源，不是 observed_at。
                published_at=proof.actual_release_time,
                observed_at=first_actual.observed_at,
                fetched_at=first_actual.observed_at,
                admission="ok" if proof.proof_source else "partial",
            )
            admitted: list[EvidenceEnvelope] = []
            failed = False
            for envelope in (consensus_envelope, actual_envelope):
                admission, reasons = check_evidence_admission(envelope, slot)
                if admission == "failed":
                    failed = True
                    logger.warning(
                        "v1_m1_evidence_failed_admission",
                        evidence_id=envelope.evidence_id,
                        reasons=reasons,
                    )
                    continue
                admitted.append(envelope.model_copy(update={"admission": admission}))
            if failed or len(admitted) != 2:
                # 不构造半成品：一条越界就让这一对整体作废，避免下游把孤立共识当基准。
                if "evidence_after_cutoff" not in blockers:
                    blockers.append("evidence_after_cutoff")
                evidence = []
                allowed = False
            else:
                evidence = admitted

    audit = {
        "blockers": list(blockers),
        "post_hoc": ledger.post_hoc,
        "visible_rows": ledger.visible_rows,
        "series_key": ledger.series_key,
        "release_proof": {
            "actual_release_time_proven": ledger.release_proof.actual_release_time_proven,
            "first_value_proven": ledger.release_proof.first_value_proven,
            "proof_source": ledger.release_proof.proof_source,
        },
        "calendar_changes": [
            {
                "item_id": change.item_id,
                "from": change.from_public_date.isoformat() if change.from_public_date else None,
                "to": change.to_public_date.isoformat() if change.to_public_date else None,
                "drift_sec": change.drift_sec,
            }
            for change in ledger.calendar_changes
        ],
        # 台账数值只进审计，不进 claim/evidence 之外的契约字段。
        "consensus_value": None if ledger.consensus is None else ledger.consensus.value,
        "first_observed_actual_value": (
            None if ledger.first_observed_actual is None else ledger.first_observed_actual.value
        ),
        "actual_changes": [
            {
                "field": change.field,
                "value": change.value,
                "previous_value": change.previous_value,
                "observed_at": change.observed_at.isoformat() if change.observed_at else None,
            }
            for change in ledger.actual_changes
        ],
    }

    return Q3Expectation(
        allowed=allowed,
        blockers=tuple(blockers),
        missing=_missing_of(blockers),
        evidence=tuple(evidence),
        post_hoc=ledger.post_hoc,
        audit=audit,
    )


def unavailable_q3(*, reason: str = "pit_unavailable") -> Q3Expectation:
    """取数失败时的 Q3：零证据 + 明确缺口（不编造、不静默）。"""
    return Q3Expectation(allowed=False, blockers=(reason,), missing=_missing_of((reason,)))


async def fetch_q3_expectation(
    *,
    slot: SlotEnvelope,
    period: str,
    metric: str = DEFAULT_METRIC,
    unit: str = DEFAULT_UNIT,
    api: NodeApiClient | None = None,
) -> Q3Expectation:
    """经 `node_api` 拉 PIT 并投影成 Q3。取数失败 → `pit_unavailable`。"""
    client = api or node_api
    payload = await client.get_macro_expectation_pit(
        indicator=metric, period=period, cutoff=slot.data_cutoff
    )
    ledger = parse_pit_ledger(payload)
    if ledger is None:
        logger.warning(
            "v1_m1_pit_unavailable",
            metric=metric,
            period=period,
            cutoff=slot.data_cutoff.isoformat(),
        )
        return unavailable_q3()
    return build_q3_expectation(ledger, slot=slot, metric=metric, period=period, unit=unit)
