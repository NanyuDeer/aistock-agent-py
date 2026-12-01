"""风口龙头 → RankingArtifact 确定性适配器（WIND-01 / 1 档-A）。

只做字段映射：payload 为唯一事实源，不反解析 markdown、不调 LLM、不新增事实。
缺失字段按契约降级（status=partial / 返回 None），绝不编造归因或排名。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aistock_agent.research.contracts.artifact import ArtifactStatus, ParentStatus
from aistock_agent.research.contracts.ranking import RankingArtifact, RankingItem
from aistock_agent.research.relation_selector import (
    JudgmentSnapshot,
    RelationIntent,
    select_relation,
)
from aistock_agent.utils.report_parser import is_dual_layer_valid

_SH = ZoneInfo("Asia/Shanghai")

#: 风口榜单唯一来源（Node.js WindLeaderService 的爬虫结果）
SECTOR_SOURCE = "internal/wind-leaders"
#: method 常量：payload 映射，便于影子对比与门控识别
METHOD = "wind_leaders_payload"


def _text(value: object) -> str | None:
    """仅接受非空字符串；其他类型按缺失处理。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _num(value: object) -> float | None:
    """宽松数值：int/float/数字字符串；bool 与非法值按缺失处理。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().rstrip("%"))
        except ValueError:
            return None
    return None


def _parse_update_time(payload: Mapping[str, object] | None) -> datetime | None:
    """payload.update_time → Asia/Shanghai 时间；缺失/格式不符返回 None。"""
    raw = _text((payload or {}).get("update_time"))
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=_SH)
        except ValueError:
            continue
    return None


def _sector_rows(payload: Mapping[str, object] | None) -> list[Mapping[str, object]]:
    """提取 hot_sectors 中的 dict 行；结构异常按空列表处理。"""
    rows = (payload or {}).get("hot_sectors")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, Mapping)]


def _reason(row: Mapping[str, object]) -> str:
    """板块理由：优先 ai_analysis 的既有研判，缺失时用 payload 事实拼确定性说明。"""
    ai = row.get("ai_analysis")
    if isinstance(ai, Mapping):
        for key in ("long_reason", "short_reason"):
            text = _text(ai.get(key))
            if text:
                return text

    # 无 LLM 研判时不编造归因：只列 payload 里客观存在的字段
    facts: list[str] = []
    cycle = _text(row.get("cycle"))
    if cycle:
        facts.append(f"cycle={cycle}")
    freq20 = _num(row.get("freq20"))
    if freq20 is not None:
        facts.append(f"freq20={freq20:g}")
    change = _num(row.get("today_change"))
    if change is not None:
        facts.append(f"今日涨幅 {change:g}%")
    return "；".join(facts) or "风口榜单在列（payload 未提供理由字段）"


def _sort_key(row: Mapping[str, object]) -> tuple[float, float, str]:
    """确定性排序：score desc → freq20 desc → code asc；缺失值排最后。"""
    score = _num(row.get("score"))
    freq20 = _num(row.get("freq20"))
    code = _text(row.get("code")) or ""
    return (
        -(score if score is not None else float("-inf")),
        -(freq20 if freq20 is not None else float("-inf")),
        code,
    )


def build_wind_leader_ranking_artifact(
    *,
    payload: Mapping[str, object] | None,
    dual_layer_content: Mapping[str, object] | None,
    report_date: str,
    run_started_at: datetime,
    run_id: str,
    dual_layer_degraded: bool = False,
    parent_judgment_ids: Sequence[str] = (),
    parent_snapshot: JudgmentSnapshot | None = None,
    current_snapshot: JudgmentSnapshot | None = None,
    relation_intent: RelationIntent | None = None,
) -> RankingArtifact | None:
    """payload + 旧链双层输出 → RankingArtifact。

    Args:
        parent_judgment_ids: 可选上游（sector/event）；wind 无强制父。
        parent_snapshot/current_snapshot/relation_intent: 有父时交给
            ``select_relation`` 确定性推导 relation；无父一律空列表 + relation=None，
            不伪造 ``parent_missing``（§5.7 规则 9）。
        dual_layer_degraded: 旧链结构 repair 失败降级标记（→ status=partial）。

    Returns:
        无可用板块时返回 None（调用方写 candidate.status=insufficient，
        不得用空列表或占位条目伪造榜单）。
    """
    rows = _sector_rows(payload)
    if not rows:
        return None

    update_time = _parse_update_time(payload)
    as_of = update_time or run_started_at
    day = date.fromisoformat(report_date)

    items: list[RankingItem] = []
    for row in sorted(rows, key=_sort_key):
        name = _text(row.get("name")) or _text(row.get("code"))
        if not name:
            continue
        items.append(
            RankingItem(
                rank=len(items) + 1,
                name=name,
                symbol=_text(row.get("code")),
                score=_num(row.get("score")),
                change=_num(row.get("today_change")),
                reason=_reason(row),
                source=SECTOR_SOURCE,
                as_of=as_of,
            )
        )
    if not items:
        return None

    # 旧链结构有效且数据时点可解析才算 ok；结构修复失败/时点缺失降级 partial
    dual_layer_ok = (
        dual_layer_content is not None
        and is_dual_layer_valid(dual_layer_content)
        and not dual_layer_degraded
    )
    status: ArtifactStatus = "ok" if dual_layer_ok and update_time is not None else "partial"

    # 可选父：有父才走 select_relation（禁止自写规则）；无父保持空列表 + None
    parents = [pid for pid in parent_judgment_ids if pid]
    parent_status: ParentStatus = "ok"
    relation = None
    if parents:
        decision = select_relation(
            parent_judgment_ids=parents,
            current=current_snapshot or JudgmentSnapshot(),
            parent=parent_snapshot,
            intent=relation_intent,
        )
        parent_status = decision.parent_status
        relation = decision.relation

    return RankingArtifact(
        artifact_id=f"ranking_wind_leader:{day.isoformat()}",
        profile="wind_leader",
        report_date=day,
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence="medium" if status == "ok" else "low",
        evidence_ids=[],
        render_targets=["list", "card"],
        judgment_id=f"wind_leader:{day.isoformat()}",
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
        method=METHOD,
        match_source="crawler",
        items=items,
    )
