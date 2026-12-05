"""S13/F1：定义当日行情现象 —— 先分三类，再谈归因。

为什么先做这一步：F2–F4 的候选比较必须先知道「谁贡献了行情」。
如果连指数下跌是全市场普跌、少数权重拖累，还是板块轮动都没分开，
后面的证据裁决就会拿板块消息去解释一个权重问题。

口径（2026-12-05 裁决，方案 A）：
- 权重贡献用「指数 − 等权」差值代理，不引市值权重、不做个股贡献分解；
- 基准优先沪深300（权重效应最敏感），缺失时退回上证指数；
- 等权/中位涨跌幅由 app-api 收盘快照的 ``breadth`` 冻结提供，不在发现时查库；
- 数据不足时明确 ``insufficient_data``，不硬凑三类之一。

输出与 ``MarketTraceSnapshot.market_move`` 一起冻结，回放只读这份快照。
"""

from __future__ import annotations

from collections.abc import Mapping
from statistics import fmean

from aistock_agent.config import settings
from aistock_agent.schemas.market_trace import MarketMoveProfile, SourceRecord


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _count(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _has_market_fact(sources: Mapping[str, SourceRecord], source_id: str) -> bool:
    record = sources.get(source_id)
    return record is not None and record.kind == "market_fact" and record.source_id == source_id


def _index_returns(
    a_share: Mapping[str, object],
    sources: Mapping[str, SourceRecord],
) -> dict[str, float]:
    """只认「有对应 market_fact 证据」的指数，避免拿没有进快照的裸字段。"""
    indexes = _mapping(a_share.get("indexes"))
    result: dict[str, float] = {}
    for item in indexes.values():
        if not isinstance(item, Mapping):
            continue
        ts_code = item.get("ts_code")
        if not isinstance(ts_code, str):
            continue
        change_pct = _number(item.get("change_pct", item.get("pct_chg")))
        if change_pct is None:
            continue
        if _has_market_fact(sources, f"INDEX_{ts_code.replace('.', '_')}"):
            result[ts_code] = change_pct
    return result


def _sector_changes(value: object) -> list[float]:
    if not isinstance(value, list):
        return []
    result: list[float] = []
    for item in value:
        if isinstance(item, Mapping):
            change = _number(item.get("pct_change"))
            if change is not None:
                result.append(change)
    return result


def _sector_dispersion(sectors: Mapping[str, object]) -> float | None:
    """涨幅前五均值 − 跌幅前五均值（pp）。两端缺一端就返回 None。"""
    gainers = _sector_changes(sectors.get("top_gainers"))
    losers = _sector_changes(sectors.get("top_losers"))
    if not gainers or not losers:
        return None
    return round(fmean(gainers) - fmean(losers), 3)


def _classify(
    *,
    index_pct: float,
    equal_weight_pct: float,
    advance_ratio: float | None,
    sector_dispersion: float | None,
) -> tuple[str, str, str, list[str]]:
    """返回 (kind, direction, confidence, reasons)。

    顺序即优先级：方向相反的权重效应 > 广度极端的同向行情 > 同向小差额 >
    板块轮动 > 兜底。兜底必须低置信，不能把「没认出来」说成「认出来了」。
    """
    gap = round(index_pct - equal_weight_pct, 3)
    gap_threshold = settings.market_move_weight_gap_pct
    breadth_up = settings.market_move_broad_advance_ratio_up
    breadth_down = settings.market_move_broad_advance_ratio_down
    rotation_index = settings.market_move_rotation_index_abs_pct
    rotation_eqw = settings.market_move_rotation_eqw_abs_pct
    rotation_dispersion = settings.market_move_rotation_sector_dispersion_pct

    reasons = [
        f"指数 {index_pct:+.2f}%，等权 {equal_weight_pct:+.2f}%，差 {gap:+.2f}pp",
    ]
    direction = "up" if index_pct > 0.05 else ("down" if index_pct < -0.05 else "flat")

    # 1) 权重效应：指数与等权方向相反。指数跌、等权涨 = 权重拖累；
    #    指数涨、等权跌 = 权重拉抬。幅度差必须过门槛。
    if gap <= -gap_threshold and index_pct < 0 and equal_weight_pct > 0:
        confidence = (
            "high"
            if abs(gap) >= gap_threshold * 2 and abs(index_pct) >= 0.3
            else "low"
            if abs(index_pct) < 0.3
            else "medium"
        )
        reasons.append("指数与等权方向相反且差额过门槛 → 少数权重拖累指数，个股并未普跌")
        return "weight_effect", direction, confidence, reasons
    if gap >= gap_threshold and index_pct > 0 and equal_weight_pct < 0:
        confidence = (
            "high"
            if abs(gap) >= gap_threshold * 2 and abs(index_pct) >= 0.3
            else "low"
            if abs(index_pct) < 0.3
            else "medium"
        )
        reasons.append("指数与等权方向相反且差额过门槛 → 少数权重拉抬指数，个股并未普涨")
        return "weight_effect", direction, confidence, reasons

    # 2) 广度极端的同向行情。先看广度，避免 12-04 那种「小盘杀跌、权重抗跌」
    #    被差额误判成权重效应（那天差额是 +2.69pp，但下跌是全面的）。
    if advance_ratio is not None and advance_ratio <= breadth_down and index_pct <= 0:
        reasons.append(
            f"上涨占比 {advance_ratio:.1%} ≤ {breadth_down:.0%} → 全市场同向下跌"
        )
        return "broad_same_direction", "down", "high", reasons
    if advance_ratio is not None and advance_ratio >= breadth_up and index_pct >= 0:
        reasons.append(
            f"上涨占比 {advance_ratio:.1%} ≥ {breadth_up:.0%} → 全市场同向上涨"
        )
        return "broad_same_direction", "up", "high", reasons

    # 3) 同向且差额不足以认定权重主导。
    same_sign = (index_pct > 0 and equal_weight_pct > 0) or (
        index_pct < 0 and equal_weight_pct < 0
    )
    if same_sign and abs(gap) < gap_threshold:
        reasons.append(
            f"指数与等权同向，差额 {abs(gap):.2f}pp < {gap_threshold:.2f}pp → 全市场同向"
        )
        return "broad_same_direction", direction, "medium", reasons

    # 4) 板块轮动：两边都接近平、广度中性、板块首尾拉开。
    if (
        abs(index_pct) <= rotation_index
        and abs(equal_weight_pct) <= rotation_eqw
        and advance_ratio is not None
        and 0.30 <= advance_ratio <= 0.70
        and sector_dispersion is not None
        and sector_dispersion >= rotation_dispersion
    ):
        confidence = "high" if sector_dispersion >= rotation_dispersion * 1.5 else "medium"
        reasons.append(
            f"指数/等权均接近平（{index_pct:+.2f}% / {equal_weight_pct:+.2f}%），"
            f"板块首尾差 {sector_dispersion:.2f}pp，广度 {advance_ratio:.1%} → 板块轮动"
        )
        return "sector_rotation", "flat", confidence, reasons

    # 5) 兜底：按差额方向归到权重效应，但显式标低置信。
    if abs(gap) >= gap_threshold:
        reasons.append(
            f"未形成明确的三类特征，按差额 {gap:+.2f}pp 降级归入权重效应（低置信）"
        )
        return "weight_effect", direction, "low", reasons
    reasons.append("未形成明确的三类特征，按同向行情降级归类（低置信）")
    return "broad_same_direction", direction, "low", reasons


def build_market_move_profile(
    a_share: Mapping[str, object],
    sources: Mapping[str, SourceRecord],
    trade_date: str,
) -> MarketMoveProfile:
    """从冻结的 a_share + sources 生成行情现象定义（纯函数，不查库）。"""
    missing: list[str] = []
    evidence: list[str] = []

    returns = _index_returns(a_share, sources)
    benchmark = (
        settings.market_move_benchmark
        if settings.market_move_benchmark in returns
        else settings.market_move_fallback_benchmark
        if settings.market_move_fallback_benchmark in returns
        else None
    )
    if benchmark is None:
        missing.append("index_change_pct")
    else:
        evidence.append(f"INDEX_{benchmark.replace('.', '_')}")

    breadth_present = _has_market_fact(sources, "BREADTH_ALL")
    limits_present = _has_market_fact(sources, "LIMITS_ALL")
    sectors_present = _has_market_fact(sources, "SECTORS_ALL")
    turnover_present = _has_market_fact(sources, "TURNOVER_ALL")
    breadth = _mapping(a_share.get("breadth")) if breadth_present else {}
    limits = _mapping(a_share.get("limits")) if limits_present else {}
    sectors = _mapping(a_share.get("sectors")) if sectors_present else {}
    turnover = _mapping(a_share.get("turnover")) if turnover_present else {}

    for source_id, label, present in (
        ("BREADTH_ALL", "breadth", breadth_present),
        ("LIMITS_ALL", "limits", limits_present),
        ("SECTORS_ALL", "sectors", sectors_present),
        ("TURNOVER_ALL", "turnover", turnover_present),
    ):
        if present:
            evidence.append(source_id)
        else:
            missing.append(label)

    equal_weight_pct = _number(breadth.get("equal_weight_change_pct"))
    if equal_weight_pct is None:
        missing.append("equal_weight_change_pct")
    median_pct = _number(breadth.get("median_change_pct"))
    advance_ratio = _number(breadth.get("advance_ratio"))
    advance_count = _count(breadth.get("advance_count"))
    decline_count = _count(breadth.get("decline_count"))
    limit_up = _count(limits.get("up_count"))
    limit_down = _count(limits.get("down_count"))
    turnover_change = _number(turnover.get("change_pct"))
    dispersion = _sector_dispersion(sectors)

    index_pct = returns.get(benchmark) if benchmark is not None else None
    if index_pct is None or equal_weight_pct is None:
        return MarketMoveProfile(
            as_of=trade_date,
            kind="insufficient_data",
            direction="unknown",
            benchmark=benchmark,
            index_change_pct=index_pct,
            equal_weight_change_pct=equal_weight_pct,
            median_change_pct=median_pct,
            advance_ratio=advance_ratio,
            advance_count=advance_count,
            decline_count=decline_count,
            limit_up_count=limit_up,
            limit_down_count=limit_down,
            sector_dispersion_pct=dispersion,
            turnover_change_pct=turnover_change,
            confidence="low",
            evidence_ids=evidence,
            reasons=["缺少同日等权涨跌幅或基准指数，无法区分普跌与权重拖累"],
            missing_fields=missing,
        )

    kind, direction, confidence, reasons = _classify(
        index_pct=index_pct,
        equal_weight_pct=equal_weight_pct,
        advance_ratio=advance_ratio,
        sector_dispersion=dispersion,
    )
    return MarketMoveProfile(
        as_of=trade_date,
        kind=kind,  # type: ignore[arg-type]
        direction=direction,  # type: ignore[arg-type]
        benchmark=benchmark,
        index_change_pct=round(index_pct, 3),
        equal_weight_change_pct=round(equal_weight_pct, 3),
        median_change_pct=round(median_pct, 3) if median_pct is not None else None,
        weight_gap_pct=round(index_pct - equal_weight_pct, 3),
        advance_ratio=round(advance_ratio, 4) if advance_ratio is not None else None,
        advance_count=advance_count,
        decline_count=decline_count,
        limit_up_count=limit_up,
        limit_down_count=limit_down,
        sector_dispersion_pct=dispersion,
        turnover_change_pct=turnover_change,
        confidence=confidence,  # type: ignore[arg-type]
        evidence_ids=evidence,
        reasons=reasons,
        missing_fields=missing,
    )
