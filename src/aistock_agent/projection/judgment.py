"""通用附加判断（midday / event）：结构化 judgment 的投影契约载体。

与 review 的 ``ProjectionSource`` 不同，midday/event 的主产物是既有报告
（display_report / analysis_reports），judgment 只作为**附加字段**存在，
因此这里只承载投影层需要的契约字段 + 各形态自有扩展字段（``extra``）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from aistock_agent.projection.contract import EvidenceRef
from aistock_agent.schemas.lineage import JudgmentLineage

# 保留键：extra 不允许覆盖，保证下游读取契约字段时语义稳定
_RESERVED_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "trade_date",
        "status",
        "primary_cause",
        "confidence",
        "next_steps",
        "counter_evidence",
        "sources",
        "lineage",
    }
)

_JUDGMENT_SCHEMA_VERSION = "1.0"


def evidence_to_dict(ref: EvidenceRef) -> dict[str, object]:
    """证据引用 → JSON 可序列化 dict（字段与 EvidenceRef 一一对应）。"""
    return {
        "source_id": ref.source_id,
        "provider": ref.provider,
        "title": ref.title,
        "url": ref.url,
    }


@dataclass(frozen=True)
class Judgment:
    """附加判断：满足 ``JudgmentView`` 契约，可被 card/notification 直接渲染。"""

    kind: str  # "midday" | "event"
    trade_date: str
    card_title: str
    notification_prefix: str
    status: str  # "ok"
    primary_cause: str | None
    counter_evidence: tuple[EvidenceRef, ...]
    confidence: str
    next_steps: tuple[str, ...]
    sources: tuple[EvidenceRef, ...]
    extra: Mapping[str, object] = field(default_factory=dict)
    lineage: JudgmentLineage | None = None

    def to_dict(self) -> dict[str, object]:
        """JSON 可序列化 payload；保留键优先于 extra 同名键。"""
        payload: dict[str, object] = {
            "schema_version": _JUDGMENT_SCHEMA_VERSION,
            "kind": self.kind,
            "trade_date": self.trade_date,
            "status": self.status,
            "primary_cause": self.primary_cause,
            "confidence": self.confidence,
            "next_steps": list(self.next_steps),
            "counter_evidence": [
                evidence_to_dict(ref) for ref in self.counter_evidence
            ],
            "sources": [evidence_to_dict(ref) for ref in self.sources],
        }
        if self.lineage is not None:
            payload["lineage"] = self.lineage.model_dump(mode="json")
        for key, value in self.extra.items():
            if key not in _RESERVED_KEYS:
                payload[key] = value
        return payload
