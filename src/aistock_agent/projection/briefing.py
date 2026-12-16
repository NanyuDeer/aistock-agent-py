"""由已持久化分析报告聚合的 Brief v1。"""

from __future__ import annotations

import hashlib
import json
from datetime import date as date_cls
from datetime import timedelta
from typing import Literal, Protocol, cast

import structlog

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.evening_briefing import (
    build_evening_envelope,
    evening_body_missing_fields,
)
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.contracts.briefing import BriefingRelation, EveningBody
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
    ShadowStatus,
)
from aistock_agent.research.lineage import (
    FetchReport,
    ParentSpec,
    resolve_persisted_parents,
)
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.schemas.lineage import make_judgment_id
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.utils.brief_contract import extract_controlled_brief_summary
from aistock_agent.utils.report_parser import extract_podcast_brief

logger = structlog.get_logger()

BriefType = Literal["morning", "evening"]

#: evening 的规范上游（§5.7 表）：父 judgment_id 固定 ``review:<date>``。
_EVENING_REVIEW_PARENT = ParentSpec("review", "review")
_BRIEFING_RELATIONS = frozenset(
    {"confirm", "weaken", "revise", "reverse", "explain", "verify", "carry_forward"}
)

_REQUIRED_TYPES: dict[BriefType, tuple[str, ...]] = {
    "morning": ("morning", "wind_leader", "hot_burst", "trend_score"),
    # 晚报三条均从 review 报告的不同部分提取（现象摘要/板块行情/主因链），
    # 在 build_brief 中特化处理，不遍历本元组。
    "evening": ("review",),
}
_TITLES = {
    "morning": "晨间市场展望",
    "wind_leader": "风口龙头",
    "hot_burst": "机构调研热点",
    "trend_score": "趋势股评分",
    "event_conduction": "事件传导分析",
    "review": "收盘复盘",
    "market_snapshot": "市场快照",
    "iterate": "迭代分析",
}
# 晚报各条目的标题（review 报告按展示维度拆分）
_ITEM_TITLES: dict[tuple[str, str], str] = {
    ("review", "sectors"): "市场快照",
    ("review", "attribution"): "归因结论",
}


class BriefingClient(Protocol):
    async def get_analysis_report(
        self, report_type: str, report_date: str, user_id: str | None = None
    ) -> dict[str, object] | None: ...

    async def list_analysis_reports(
        self, report_type: str, report_date: str
    ) -> list[dict[str, object]]: ...

    async def save_analysis_report(
        self,
        *,
        report_type: str,
        report_date: str,
        content: object,
        user_id: str | None = None,
        data_source: str | None = None,
        status: str = "completed",
        generation_time_ms: int | None = None,
        model_version: str | None = None,
        error_message: str | None = None,
    ) -> dict[str, object] | None: ...

    async def get_economic_calendar(
        self, date_from: str, date_to: str, *, importance_min: int | None = None
    ) -> list[dict[str, object]] | None: ...


def _content_conclusion(
    report_type: str, content: object, variant: str = "default"
) -> str | None:
    if not isinstance(content, dict):
        return None
    if report_type in {"market_snapshot", "iterate"}:
        return extract_controlled_brief_summary(report_type, content.get("brief_summary"))
    if report_type == "event_conduction":
        analysis_reports = content.get("analysis_reports")
        if not isinstance(analysis_reports, dict):
            return None
        event_brief = analysis_reports.get("event_podcast_brief")
        if not isinstance(event_brief, str):
            return None
        cleaned_event_brief = event_brief.strip()
        return None if _looks_like_raw_json(cleaned_event_brief) else cleaned_event_brief or None
    if report_type == "review" and variant == "attribution":
        return _review_attribution_conclusion(content)
    if report_type == "review" and variant == "sectors":
        return _review_sector_changes_conclusion(content)

    display_report = content.get("display_report")
    if isinstance(display_report, dict):
        summary = display_report.get("summary")
        if isinstance(summary, str) and summary.strip():
            cleaned_summary = summary.strip()
            if not _looks_like_raw_json(cleaned_summary):
                return cleaned_summary
    podcast = extract_podcast_brief(content)
    if podcast:
        cleaned_podcast = podcast.strip()
        if not _looks_like_raw_json(cleaned_podcast):
            return cleaned_podcast
    # details 是 schema 2.0 的合法字段，当 summary 和 podcast_brief 均空时读取
    if isinstance(display_report, dict):
        details = display_report.get("details")
        if isinstance(details, str) and details.strip():
            cleaned_details = details.strip()
            if not _looks_like_raw_json(cleaned_details):
                return cleaned_details[:200] if len(cleaned_details) > 200 else cleaned_details
    return None


def _review_attribution_conclusion(content: dict[str, object]) -> str | None:
    """从 review 报告的 market_trace.trace 提取主因链，拼成一句无冒号结论。

    只消费已验证的归因结果：attribution_status 为 confirmed/hypothesis 且
    存在主因候选时，把因果链节点（claim）去掉阶段标签与冒号，用逗号连成
    一句话总结（30-40 字，符合晚报结论展示规范）；其余情况返回"证据不足"
    降级文案。
    """
    market_trace = content.get("market_trace")
    if not isinstance(market_trace, dict):
        return None
    trace = market_trace.get("trace")
    if not isinstance(trace, dict):
        return None
    # 优先使用复盘 Agent 生成的归因摘要——它才是当天的核心洞见。
    # 旧逻辑只看 attribution_status/candidates，摘要已存在但状态为 insufficient 时
    # 会被降级成「证据不足」，导致晚报播报与 App 大盘洞见卡缺洞见。
    summary = trace.get("attribution_summary")
    if isinstance(summary, str):
        cleaned_summary = summary.strip()
        if 8 <= len(cleaned_summary) <= 120 and not _looks_like_raw_json(cleaned_summary):
            return cleaned_summary
    status = trace.get("attribution_status")
    candidates = trace.get("candidates")
    primary_id = trace.get("primary_chain_id")
    if status not in {"confirmed", "hypothesis"} or not isinstance(candidates, list):
        return "今日证据不足，未确认主因"
    primary: dict[str, object] | None = None
    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get("id") == primary_id:
            primary = candidate
            break
    if primary is None:
        return "今日证据不足，未确认主因"
    chain = primary.get("chain")
    nodes = chain.get("nodes") if isinstance(chain, dict) else None
    claims: list[str] = []
    if isinstance(nodes, list) and nodes:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            claim = node.get("claim")
            if isinstance(claim, str) and claim.strip():
                claims.append(claim.strip())
    if not claims:
        verdict = primary.get("verdict")
        return (
            verdict
            if isinstance(verdict, str) and verdict.strip()
            else "今日证据不足，未确认主因"
        )
    # 去掉"触发：/传导：/结果："式冒号与阶段标签，连成一句话；
    # confirmed 加"主因是"前缀、hypothesis 用"或受…等因素影响"句式，凑足 30-40 字
    if status == "confirmed":
        return f"今日市场主因是{'，'.join(claims)}"
    return f"今日市场可能受{'、'.join(claims)}等因素影响"


def _review_sector_changes_conclusion(content: dict[str, object]) -> str | None:
    """从 review 报告的 market_trace.snapshot.a_share.sectors 提取领涨/领跌板块。

    sectors 结构（Node 收盘/腾讯快照）：
      {"top_gainers": [{"name", "pct_change", ...}, ...],
       "top_losers":  [{"name", "pct_change", ...}, ...]}
    拼成一句无冒号的行情快照（30-40 字，符合晚报结论展示规范）。
    """
    market_trace = content.get("market_trace")
    if not isinstance(market_trace, dict):
        return None
    snapshot = market_trace.get("snapshot")
    if not isinstance(snapshot, dict):
        return None
    a_share = snapshot.get("a_share")
    if not isinstance(a_share, dict):
        return None
    sectors = a_share.get("sectors")
    if not isinstance(sectors, dict):
        return None

    def _format_sectors(items: object, verb: str, limit: int = 2) -> list[str]:
        parts: list[str] = []
        if not isinstance(items, list):
            return parts
        for item in items:
            if len(parts) >= limit:
                break
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            pct = item.get("pct_change")
            if (
                isinstance(name, str)
                and name.strip()
                and isinstance(pct, int | float)
                and not isinstance(pct, bool)
            ):
                parts.append(f"{name.strip()}{verb}{abs(pct):.2f}%")
        return parts

    gainers = _format_sectors(sectors.get("top_gainers"), "涨")
    losers = _format_sectors(sectors.get("top_losers"), "跌")
    if not gainers and not losers:
        return None
    if gainers and losers:
        return f"今日{'、'.join(gainers)}，{'、'.join(losers)}"
    if gainers:
        return f"今日{'、'.join(gainers)}，无显著领跌板块"
    return f"今日{'、'.join(losers)}，无显著领涨板块"


def _looks_like_raw_json(text: str) -> bool:
    """识别原始 JSON/repr/大对象：以 { 或 [ 开头且可被 json.loads 解析。

    Brief conclusion 只接受可读、受控的结论文本。当上游误把完整 JSON
    （如 market_snapshot/iterate 的原始 payload）写入 text 字段时，
    本函数返回 True，调用方据此返回 None，使 Brief 进入降级路径并声明
    缺失来源，而不是把原始 JSON 当作结论展示给用户。
    """
    if not text:
        return False
    stripped = text.lstrip()
    if not (stripped.startswith("{") or stripped.startswith("[")):
        return False
    try:
        json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return False
    return True


def _created_at(report: dict[str, object]) -> str | None:
    created_at = report.get("created_at")
    return created_at if isinstance(created_at, str) and created_at else None


def _is_valid_report_id(report_id: object) -> bool:
    return (isinstance(report_id, int) and not isinstance(report_id, bool) and report_id > 0) or (
        isinstance(report_id, str) and bool(report_id.strip())
    )


def _to_item(
    report_type: str, report: dict[str, object], variant: str = "default"
) -> dict[str, object] | None:
    report_id = report.get("id")
    persisted_type = report.get("report_type")
    status = report.get("status")
    created_at = _created_at(report)
    conclusion = _content_conclusion(report_type, report.get("content"), variant)
    source = report.get("data_source")
    if (
        not _is_valid_report_id(report_id)
        or persisted_type != report_type
        or status != "completed"
        or not created_at
        or not conclusion
        or not isinstance(source, str)
        or not source.strip()
    ):
        return None

    return {
        "title": _ITEM_TITLES.get((report_type, variant), _TITLES.get(report_type, report_type)),
        "conclusion": conclusion,
        "evidence": [{
            "report_type": report_type,
            "id": str(report_id),
            "data_source": source,
            "created_at": created_at,
        }],
        "as_of": created_at,
        "confidence": "unknown",
        "uncertainty": "upstream confidence unavailable",
    }


async def _upcoming_events_for_brief(
    report_date: str,
    api: BriefingClient,
) -> list[dict[str, object]]:
    """晨报「本周关注」：未来 7 天内 importance>=4 的宏观事件（最多 5 条）。

    数据来自 044 表 ``economic_calendar``；**只是预告**（time_precision 多为 day，
    不得当精确时刻用）。读取失败/无表一律返回空列表，不阻断 Brief 聚合，
    也不把日历缺失计入 ``missing_sources``（否则会把正常晨报误判成 degraded）。
    """
    try:
        upcoming = await api.get_economic_calendar(
            report_date,
            (date_cls.fromisoformat(report_date) + timedelta(days=7)).isoformat(),
        )
    except Exception:  # noqa: BLE001 — 日历读取失败不得影响 Brief 主链路
        logger.warning("brief_economic_calendar_unavailable", report_date=report_date)
        return []
    if not upcoming:
        return []
    from aistock_agent.domain.rhythm.economic_events import (  # noqa: PLC0415
        economic_events_from_rows,
        upcoming_this_week,
    )

    picked = upcoming_this_week(
        date_cls.fromisoformat(report_date),
        economic_events_from_rows(upcoming),
    )
    return [
        {
            "event_key": e.event_key,
            "title": e.title,
            "country": e.country,
            "importance": e.importance,
            "event_date": e.event_date.isoformat(),
            "time_precision": e.time_precision,
            "event_time": e.event_time if e.time_precision == "exact" else None,
            "timezone": e.timezone,
            "source": e.source,
        }
        for e in picked
    ]


async def build_brief(
    brief_type: BriefType,
    report_date: str,
    *,
    api: BriefingClient = node_api,
) -> dict[str, object]:
    """仅从指定交易日的持久化报告构造可追溯 Brief。"""
    items: list[dict[str, object]] = []
    missing_sources: list[str] = []

    if brief_type == "evening":
        # 晚报三条均来自 review 报告的不同展示维度，
        # 归因结论（主因链）作为头条放在第一条：
        #   归因结论 / 市场快照（板块行情）/ 收盘复盘（现象摘要）
        review_report = await api.get_analysis_report("review", report_date)
        if review_report is None:
            missing_sources.append("review")
        else:
            for variant in ("attribution", "sectors", "summary"):
                item = _to_item("review", review_report, variant=variant)
                if item is None:
                    missing_sources.append(f"review.{variant}")
                else:
                    items.append(item)
    else:
        for report_type in _REQUIRED_TYPES["morning"]:
            report = await api.get_analysis_report(report_type, report_date)
            item = _to_item(report_type, report) if report else None
            if item is None:
                missing_sources.append(report_type)
            else:
                items.append(item)

        events = await api.list_analysis_reports("event_conduction", report_date)
        ordered_events = sorted(
            events,
            key=lambda report: _created_at(report) or "",
            reverse=True,
        )
        for report in ordered_events:
            item = _to_item("event_conduction", report)
            if item is not None:
                items.append(item)
                if len(items) >= 5:
                    break

    brief: dict[str, object] = {
        "schema_version": "brief.v1",
        "brief_type": brief_type,
        "as_of": f"{report_date}T00:00:00+08:00",
        "items": items,
        "degraded": bool(missing_sources) or len(items) < 3,
        "missing_sources": missing_sources,
    }
    if brief_type == "morning":
        # 任务 2 接入点二：晨报「本周关注」（≤5 条、importance>=4）。
        # 只是预告，不进 items（items 契约限 5 条且有 evidence 强校验）。
        brief["upcoming_events"] = await _upcoming_events_for_brief(report_date, api)
    return brief


async def attach_evening_lineage(
    brief: dict[str, object],
    report_date: str,
    *,
    parent_fetch: FetchReport | None = None,
) -> dict[str, object]:
    """解析 review 父并返回带 §5.7 血缘的 evening 落库副本。

    - ``judgment_id`` / ``artifact_id`` 按 §5.7 固定命名（规则 13 两字段都写）；
    - evening 的父是必填项：resolver 返回 ``None``（review 报告确实不存在）也归一为
      ``parent_missing``，不省略字段、不伪造父 ID；
    - ``relation`` 只由 ``select_relation`` 推导（晚报是解释当日复盘结论，
      intent=``explain``）；父缺失时为 ``None``（规则 5）；
    - 父血缘不可信时把 brief 显式降级（规则 9 的 ``brief.v1`` 等价物），
      但不伪造 ``missing_sources``（源内容可能仍然完整）。

    返回副本，不污染 ``build_brief`` 的投影输出/缓存/影子基线。
    """
    resolution = await resolve_persisted_parents(
        report_date, (_EVENING_REVIEW_PARENT,), fetch=parent_fetch
    )
    parents = list(resolution.parent_judgment_ids)
    parent_status = resolution.parent_status or "parent_missing"
    relation: str | None = None
    if parents and parent_status == "ok":
        relation = select_relation(
            parent_judgment_ids=parents,
            current=JudgmentSnapshot(),
            parent=None,
            intent="explain",
            parent_available=True,
        ).relation
    persisted = dict(brief)
    persisted["judgment_id"] = make_judgment_id("evening", report_date)
    persisted["artifact_id"] = f"briefing_evening:{report_date}"
    persisted["parent_judgment_ids"] = parents
    persisted["parent_status"] = parent_status
    persisted["relation"] = relation
    if parent_status != "ok":
        persisted["degraded"] = True
    return persisted


def _briefing_contract_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("evening")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "evening", "briefing_contract", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"evening:{report_date}:{digest}"


def _parent_status(value: object) -> ParentStatus | None:
    if value == "ok" or value == "parent_missing":
        return cast(ParentStatus, value)
    return None


def _relation(value: object) -> BriefingRelation | None:
    return cast(BriefingRelation, value) if value in _BRIEFING_RELATIONS else None


async def maybe_archive_evening_shadow(
    *,
    brief: dict[str, object],
    persisted_content: dict[str, object],
    report_date: str,
    api: BriefingClient = node_api,
) -> None:
    """EVENING-ENVELOPE-01 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链 brief.v1 / candidate=BriefingEnvelope），不改变
    落库 content 与旧链输出；任何异常只告警，绝不阻断 brief 持久化。父/relation
    直接取落库副本里 ``attach_evening_lineage`` 的结果，不重复解析。
    """
    mode = _briefing_contract_mode()
    if mode == "active":
        logger.warning(
            "evening_briefing_contract_active_unsupported", report_date=report_date
        )
        return
    if mode != "shadow":
        return
    try:
        review_report = await api.get_analysis_report("review", report_date)
        raw_parents = persisted_content.get("parent_judgment_ids")
        parents = (
            [item for item in raw_parents if isinstance(item, str)]
            if isinstance(raw_parents, list)
            else []
        )
        envelope = build_evening_envelope(
            brief=brief,
            review_report=review_report,
            report_date=report_date,
            parent_judgment_ids=parents,
            parent_status=_parent_status(persisted_content.get("parent_status")),
            relation=_relation(persisted_content.get("relation")),
        )
        missing = evening_body_missing_fields(cast(EveningBody, envelope.body))
        notes = [
            f"parent_status={envelope.parent_status or 'none'}",
            f"relation={envelope.relation or 'none'}",
        ]
        if missing:
            notes.append(f"missing={','.join(missing)}")
        seed = json.dumps(
            {"brief": brief, "review": (review_report or {}).get("content")},
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = _shadow_run_id(report_date, seed)
        candidate_status: ShadowStatus = "insufficient" if missing else "valid"
        container = ShadowComparisonEnvelope(
            feature_id="evening",
            report_date=report_date,
            slot="post",
            run_id=run_id,
            profile="briefing_evening",
            as_of=envelope.as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_evening_brief",
                content_type="json",
                content=persisted_content,
            ),
            candidate=ShadowSide(
                variant="evening_briefing_v1",
                content_type="briefing_v1",
                content=envelope.model_dump(mode="json"),
                status=candidate_status,
            ),
            token=None,
            timings=None,
            evidence_count=len(envelope.evidence_ids),
            comparison={"changed": True, "notes": notes},
        )
        path = write_run_archive(
            profile="evening",
            run_id=run_id,
            report_date=report_date,
            payload=container.model_dump(mode="json"),
        )
        logger.info("evening_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "evening_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


async def build_and_persist_brief(
    brief_type: BriefType,
    report_date: str,
    *,
    api: BriefingClient = node_api,
    parent_fetch: FetchReport | None = None,
    provisional_reason: str | None = None,
) -> bool:
    """聚合并持久化 Brief，供公开读取与播报消费。

    evening 落库副本额外携带 §5.7 血缘（judgment/artifact ID + review 父解析）；
    morning 输出保持原样。``parent_fetch`` 仅用于测试注入父读取，生产走 ``node_api``。

    ``provisional_reason``（R03）：quick 快照/降级 review 生成晚报时显式标记
    ``provisional=true``，避免把 15:30 quick 当成收盘 full 权威。
    """
    brief = await build_brief(brief_type, report_date, api=api)
    content: dict[str, object] = brief
    if brief_type == "evening":
        content = await attach_evening_lineage(
            brief, report_date, parent_fetch=parent_fetch
        )
    if provisional_reason:
        content["provisional"] = True
        content["provisional_reason"] = provisional_reason
    saved = await api.save_analysis_report(
        report_type=f"brief_{brief_type}",
        report_date=report_date,
        content=content,
        data_source="brief_aggregator",
        status="completed",
    )
    if brief_type == "evening":
        await maybe_archive_evening_shadow(
            brief=brief,
            persisted_content=content,
            report_date=report_date,
            api=api,
        )
    return saved is not None
