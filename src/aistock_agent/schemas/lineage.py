"""跨 profile 的判断血缘：judgment id、父子关系、置信度。

只做数据契约，不读 settings / LLM / DB；各 artifact 可嵌入 ``JudgmentLineage``。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ConfidenceLevel = Literal["high", "medium", "low"]
JudgmentRelation = Literal[
    "confirm",
    "weaken",
    "revise",
    "reverse",
    "explain",
    "verify",
    "carry_forward",
]


class JudgmentLineage(BaseModel):
    """一条判断的血缘块。"""

    model_config = ConfigDict(extra="forbid")

    judgment_id: str
    profile: str
    trade_date: str
    parent_judgment_ids: list[str] = Field(default_factory=list)
    relation: JudgmentRelation | None = None
    confidence: ConfidenceLevel | None = None


def make_judgment_id(profile: str, trade_date: str, scope: str = "") -> str:
    """确定性 judgment id：``<profile>:<trade_date>[:<scope>]``。"""
    base = f"{profile}:{trade_date}"
    return f"{base}:{scope}" if scope else base
