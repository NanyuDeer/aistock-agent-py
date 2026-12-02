"""档位路由 —— 确定性（不用 LLM），按「冲突程度 + 影响度 + 深度需求」决定协作档位。

四档（north-star §2.3 / 总纲 §7.9 P3）：
- 0 不协作：轻量 profile（chat/alert/hot_burst/broadcast/rhythm），秒级，只走
  evidence→判断→投影，永不上协作。
- 1 单人深研 + 反证：深度 profile 默认（P0 的 debate_gate + judgment_writer）。
- 2 轻量协作：主假设与最强竞争假设接近（conflict_score >= 阈值）→ spawn 1-2
  并行 analyst 独立判断 → 单写者收敛。
- 3 红队：高影响（impact=high）+ 高置信（confidence=high）→ 挑战击穿条件 + 替代解释。

路由是纯函数：同输入同档位（可回放），不依赖 LLM、不读网络。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from aistock_agent.schemas.market_trace import MarketTraceResult, MarketTraceSnapshot

#: 轻量 profile：恒档位 0，永不上协作（总纲 7.10 / P3 spec 第 4 节）。
LIGHT_PROFILES = frozenset(
    {"chat", "alert", "hot_burst", "broadcast", "rhythm", "rhythm_master", "general"}
)

# 候选 status → 确定性置信强度（MarketTraceResult 无逐候选数值置信度，
# 用 status 作为代理：supported=1.0 / weak=0.5 / rejected/insufficient=0.0）。
_STATUS_STRENGTH: dict[str, float] = {
    "supported": 1.0,
    "weak": 0.5,
    "rejected": 0.0,
    "insufficient": 0.0,
}

Impact = Literal["high", "medium", "low"]
Confidence = Literal["high", "medium", "low"]


def compute_conflict_score(trace: MarketTraceResult) -> float:
    """主假设与最强竞争假设的「接近度」→ 0(悬殊) ~ 1(并列)。

    确定性代理（无逐候选数值置信度）：
    - 主假设 = primary_chain_id 候选；无 primary 时退化到首个 supported 候选。
    - 最强竞争 = alternative_chain_id 候选；无 alternative 时取次强非主候选。
    - conflict = 竞争强度 / 主强度（主强度恒 1.0，因为主假设必为 supported）。

    结果语义：
    - 1.0：主假设与竞争假设同为 supported（并列，真正需要协作）。
    - 0.5：竞争假设为 weak（中等接近，默认不触发）。
    - 0.0：无有效竞争假设（rejected / insufficient / 无候选）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return 0.0

    main_id = trace.primary_chain_id
    if main_id is None:
        # hypothesis 无 primary：取首个 supported（不应存在，但保守处理）
        for c in trace.candidates:
            if c.status == "supported":
                main_id = c.id
                break
    if main_id is None:
        return 0.0

    competitor_id = trace.alternative_chain_id
    competitor: Any | None = None
    if competitor_id is not None:
        competitor = next((c for c in trace.candidates if c.id == competitor_id), None)
    if competitor is None:
        # 无显式 alternative：取除主假设外强度最高的候选
        competitor = max(
            (c for c in trace.candidates if c is not None and c.id != main_id),
            # getattr：候选集合元素类型为 Any | None，lambda 无形参标注，
            # 直接 .status 会被 mypy 判成 union-attr（None 上取属性）
            key=lambda c: _STATUS_STRENGTH.get(getattr(c, "status", ""), 0.0),
            default=None,
        )

    if competitor is None:
        return 0.0
    competitor_strength = _STATUS_STRENGTH.get(competitor.status, 0.0)
    # 主假设必为 supported（强度 1.0），接近度 = 竞争强度 / 1.0
    return competitor_strength


def compute_impact(snapshot: MarketTraceSnapshot) -> Impact:
    """影响度 = 冻结快照主导现象的严重度（severity：high/medium/low）。"""
    discovery = snapshot.phenomenon_discovery
    primary = discovery.primary
    if primary is not None and primary.severity in {"high", "medium", "low"}:
        return primary.severity
    return "low"


def route_collaboration(
    profile: str,
    *,
    conflict_score: float,
    impact: Impact,
    depth: bool,
    confidence: Confidence = "medium",
    conflict_threshold: float = 1.0,
) -> int:
    """确定性协作路由，返回档位 0/1/2/3。

    顺序（高优先先判）：
    1. 轻量 profile 或非深度 → 0（不协作，秒级）。
    2. 高影响 + 高置信 → 3（红队）。
    3. 竞争假设接近（conflict_score >= conflict_threshold）→ 2（轻量协作）。
    4. 其余深度 profile → 1（单人 + 反证，P0 默认）。

    默认 conflict_threshold=1.0：只有「并列 supported」才升档 2，保守
    （北极星：默认低档、高冲突才升档）。
    """
    if profile in LIGHT_PROFILES or not depth:
        return 0
    if impact == "high" and confidence == "high":
        return 3
    if conflict_score >= conflict_threshold:
        return 2
    return 1
