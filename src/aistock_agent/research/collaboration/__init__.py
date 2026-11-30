"""协作层（分档位）—— 只用于极少数复杂场景，默认低档。

北极星 §2.2/§2.3：协作不是"有/没有"，而是"分档位"。默认低档、高冲突才升档，
不做 TradingAgents 式的"每次都跑多角色议会"。
"""

from aistock_agent.research.collaboration.router import (
    LIGHT_PROFILES,
    compute_conflict_score,
    compute_impact,
    route_collaboration,
)

__all__ = [
    "LIGHT_PROFILES",
    "compute_conflict_score",
    "compute_impact",
    "route_collaboration",
]
