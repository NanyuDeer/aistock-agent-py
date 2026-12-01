"""榜单类输出契约（P1）：风口龙头、热点、趋势评分等。"""

from datetime import datetime
from typing import Literal

from pydantic import Field

from . import V4Contract
from .artifact import ArtifactEnvelope


class RankingItem(V4Contract):
    """单条榜单项；保留来源与 PIT，保证可追溯。"""

    rank: int = Field(ge=1)
    name: str = Field(min_length=1)
    symbol: str | None = None
    score: float | None = None
    change: float | None = None
    reason: str = Field(min_length=1)
    source: str = Field(min_length=1)
    as_of: datetime


class RankingArtifact(ArtifactEnvelope):
    """榜单 artifact；items 至少一条，match_source 标明匹配方式。"""

    method: str = Field(min_length=1)
    match_source: Literal["crawler", "constituent_rank", "fallback"]
    items: list[RankingItem] = Field(min_length=1)
