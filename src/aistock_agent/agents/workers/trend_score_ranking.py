"""趋势股评分 → RankingArtifact 确定性适配器（T19 / 1 档）。

只做字段映射：payload（Node `/internal/trend/top` 行）为唯一事实源，
不反解析 markdown、不调 LLM、不新增事实。缺失字段按契约降级
（status=partial / 返回 None），绝不编造评分或排名。

切片契约提案（规范 §5.9.3「RankingArtifact · trend_score · 待定义」行，
2026-12-03 由 owner 林晓研提交，待平台 owner 批准）：
- 字段名：``window_before.trend_ranking``
- 结构：``{"as_of": ISO8601, "items": [trend/top 行], "total": int, "complete": bool}``
- 数据来源：``GET /internal/trend/top?limit=50``（trend_scores 表最新评分日，
  排除 D 级与 60 日线剔除行）
- 时间边界：行内 ``scoreDate``（评分日，上海时区）；as_of 取批次评分日，
  回放只认切片，绝不回退实时数据。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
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

#: 趋势榜单唯一来源（Node TrendBatchService 每日预计算）
TREND_SOURCE = "internal/trend/top"
#: 回放切片字段名（window_before 下，见模块 docstring 的切片契约提案）
SLICE_FIELD = "trend_ranking"
#: method 常量：payload 映射，便于影子对比与门控识别
METHOD = "trend_top_payload"
#: 榜单条目上限（对齐 Node 端 LIMIT 上限 50）
MAX_ITEMS = 50

#: 切片只冻结 PIT 可溯源字段（industry/dimScores 属衍生明细，不进切片防膨胀）
SNAPSHOT_FIELDS = (
    "symbol",
    "name",
    "score",
    "label",
    "expectedMultiple",
    "scoreDate",
    "description",
)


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


def parse_score_date(value: object) -> datetime | None:
    """scoreDate（``YYYY-MM-DD`` 或 ISO 时间串）→ 上海时区 datetime；非法返回 None。"""
    raw = _text(value)
    if not raw:
        return None
    try:
        parsed_date = date.fromisoformat(raw[:10])
    except ValueError:
        return None
    return datetime.combine(parsed_date, datetime.min.time(), tzinfo=_SH)


def parse_timestamp(value: object) -> datetime | None:
    """ISO8601 字符串 → 带时区 datetime；naive/非法返回 None。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _rows(payload: object) -> list[Mapping[str, object]]:
    """trend/top 响应是行列表；结构异常按空列表处理。"""
    if not isinstance(payload, Sequence) or isinstance(payload, str | bytes):
        return []
    return [row for row in payload if isinstance(row, Mapping)][:MAX_ITEMS]


def _reason(row: Mapping[str, object]) -> str:
    """条目理由：优先 description 既有研判，缺失时用 payload 事实拼确定性说明。"""
    description = _text(row.get("description"))
    if description:
        return description
    facts: list[str] = []
    label = _text(row.get("label"))
    if label:
        facts.append(f"评级 {label}")
    score = _num(row.get("score"))
    if score is not None:
        facts.append(f"总分 {score:g}")
    expected = _text(row.get("expectedMultiple"))
    if expected:
        facts.append(f"预期倍数 {expected}")
    return "；".join(facts) or "趋势评分榜单在列（payload 未提供理由字段）"


def freeze_trend_snapshot(rows: object, as_of: datetime) -> dict[str, object]:
    """实时 payload → 切片快照 JSON（只留 SNAPSHOT_FIELDS，附批次时点与完整性）。"""
    items = [
        {key: row[key] for key in SNAPSHOT_FIELDS if key in row}
        for row in _rows(rows)
        if _text(row.get("symbol"))
    ]
    return {
        "as_of": as_of.astimezone(UTC).isoformat(),
        "items": items,
        "total": len(items),
        "complete": True,
    }


def snapshot_is_valid(snapshot: Mapping[str, object]) -> bool:
    """切片最小校验：as_of 可解析、items 为对象列表且 total 一致。"""
    as_of = parse_timestamp(snapshot.get("as_of"))
    items = snapshot.get("items")
    total = snapshot.get("total")
    return (
        as_of is not None
        and isinstance(items, list)
        and all(isinstance(row, Mapping) for row in items)
        and type(total) is int
        and total == len(items)
    )


def build_trend_score_ranking_artifact(
    *,
    payload: object,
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
    """payload + 旧链双层输出 → RankingArtifact（§5.7：trend_score:<date> / scorecard_trend:<date>）。

    Returns:
        无可用条目时返回 None（调用方写 candidate.status=insufficient，
        不得用空列表或占位条目伪造榜单）。
    """
    rows = _rows(payload)
    if not rows:
        return None

    day = date.fromisoformat(report_date)
    items: list[RankingItem] = []
    batch_score_date: datetime | None = None
    for row in rows:
        symbol = _text(row.get("symbol"))
        if not symbol:
            continue
        name = _text(row.get("name")) or symbol
        score_dt = parse_score_date(row.get("scoreDate"))
        if score_dt is not None and (batch_score_date is None or score_dt > batch_score_date):
            batch_score_date = score_dt
        items.append(
            RankingItem(
                rank=len(items) + 1,
                name=name,
                symbol=symbol,
                score=_num(row.get("score")),
                change=None,
                reason=_reason(row),
                source=TREND_SOURCE,
                as_of=score_dt or run_started_at,
            )
        )
    if not items:
        return None

    as_of = batch_score_date or run_started_at
    # 旧链结构有效且评分日可解析才算 ok；结构修复失败/评分日缺失降级 partial
    dual_layer_ok = (
        dual_layer_content is not None
        and is_dual_layer_valid(dual_layer_content)
        and not dual_layer_degraded
    )
    status: ArtifactStatus = "ok" if dual_layer_ok and batch_score_date is not None else "partial"

    # 可选父（sector/review，§5.7）：有父才走 select_relation；无父一律空 + None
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
        artifact_id=f"scorecard_trend:{day.isoformat()}",
        profile="trend_score",
        report_date=day,
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence="medium" if status == "ok" else "low",
        evidence_ids=[],
        render_targets=["list", "card"],
        judgment_id=f"trend_score:{day.isoformat()}",
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
        method=METHOD,
        match_source="crawler",
        items=items,
    )
