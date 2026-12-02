"""板块溯源 worker（Spec D · 溯源环 · 事件层归因）。 · 层2编排

review_done 事件触发的板块级事件归因：对主因板块回答「今天为什么暴/大跌或
异动归因」。复用 CausalChain/ChainStage 的链结构语义；独立报告
report_type="sector_trace"。
"""
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import cast, get_args

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.sector_trace_artifact import (
    build_sector_trace_artifact,
)
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.domain.sector.sector_trace_snapshot import build_sector_snapshot
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.sector_trace import _GENERATE_SECTOR_PROMPT
from aistock_agent.research.contracts.artifact import ArtifactRelation, ParentStatus
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
    ShadowStatus,
)
from aistock_agent.research.lineage import FetchReport, ParentSpec, resolve_persisted_parents
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.schemas.sector_trace import SectorChainResult, validate_sector_chain
from aistock_agent.tools.data.data_client import node_api

logger = structlog.get_logger()

#: sector_trace 的规范上游（§5.7）：父 judgment_id 固定 ``review:<date>``。
_SECTOR_TRACE_REVIEW_PARENT = ParentSpec("review", "review")

# 板块提取来源标记（Task 9.1 三级兜底）：仅 primary_claim 为主链命中（正常依据），
# 其余为弱依据——归因链与级联预判据此标注，不把兜底当主因。
SOURCE_PRIMARY_CLAIM = "primary_claim"
SOURCE_CANDIDATE_CLAIM = "candidate_claim"
SOURCE_SNAPSHOT = "snapshot"


@dataclass
class SectorTraceRunResult:
    report_type: str = "sector_trace"
    report_date: str = ""
    sector: str = ""
    trace_result: dict[str, object] = field(default_factory=dict)
    # Spec D 级联预判：溯源快照随结果返回（SectorTraceConsumer 作为 predict_sector
    # 的 sector_snapshot 输入——板块行情 market_fact + 事件证据来源）。
    snapshot: dict[str, object] = field(default_factory=dict)
    # 父链引用（写进溯源报告 content["attribution_parent"] 的同一份）；由链组装消费
    # （Task 2.2 修"只写不读"：报告与链路同键 (report_type, report_date) 会被多板块
    # 互相覆盖，回读无法区分板块，故写入侧携带）。
    attribution_parent: dict[str, object] = field(default_factory=dict)
    # 板块提取来源/弱标记（Task 9.1）：SectorTraceConsumer 消费 extract_primary_sectors
    # 的 SectorHit 后写入（{"source": ..., "weak": ...}），归因链据此标注弱依据。
    extraction: dict[str, object] = field(default_factory=dict)
    # 命中的快照板块行（SectorHit.row：name/ts_code/pct_change/...）：R14 链组装据此
    # 写 children[].ts_code/sector_std（前端按权威名/代码桥接角色徽）。
    sector_row: dict[str, object] = field(default_factory=dict)


def _chain_claims(chain: object) -> list[str]:
    """链对象各节点 claim 文本（保持节点原序）。"""
    if not isinstance(chain, dict):
        return []
    raw_nodes = chain.get("nodes")
    nodes = raw_nodes if isinstance(raw_nodes, list) else []
    return [str(n.get("claim") or "") for n in nodes if isinstance(n, dict)]


def _candidates(trace: dict[str, object] | None) -> list[dict[str, object]]:
    if not isinstance(trace, dict):
        return []
    raw_candidates = trace.get("candidates")
    return [c for c in raw_candidates if isinstance(c, dict)] if isinstance(
        raw_candidates, list
    ) else []


def _primary_chain_claims(trace: dict[str, object] | None) -> list[str]:
    """从 MarketTraceResult 序列化提取 primary 链各节点 claim 文本。"""
    primary_id = trace.get("primary_chain_id") if isinstance(trace, dict) else None
    for candidate in _candidates(trace):
        if candidate.get("id") != primary_id:
            continue
        return _chain_claims(candidate.get("chain"))
    return []


def _candidate_chain_claims(trace: dict[str, object] | None) -> list[str]:
    """全部候选链（含 status=weak）节点 claim 文本，保持候选与节点原序（T2 输入）。"""
    claims: list[str] = []
    for candidate in _candidates(trace):
        claims.extend(_chain_claims(candidate.get("chain")))
    return claims


@dataclass(frozen=True)
class SectorHit:
    """板块提取命中项：板块名 + 快照行 + 来源标记。

    来源取值 ``primary_claim``（主链 claim 命中，正常依据）/ ``candidate_claim``
    （候选链 claim 命中）/ ``snapshot``（快照头部队列兜底）——后两者为弱依据
    （无主链时降级所得，下游须标注，见 weak）。
    """

    name: str
    row: dict[str, object]
    source: str = SOURCE_PRIMARY_CLAIM

    @property
    def weak(self) -> bool:
        """弱依据标记：非主链命中即弱（T2/T3 兜底）。"""
        return self.source != SOURCE_PRIMARY_CLAIM


def _sector_rows(
    market_trace: dict[str, object],
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """快照板块行情两桶（top_losers / top_gainers），非 list/非 dict 项一并丢弃。"""
    snapshot = market_trace.get("snapshot")
    a_share = snapshot.get("a_share") if isinstance(snapshot, dict) else None
    sectors = a_share.get("sectors") if isinstance(a_share, dict) else None

    def _rows(raw: object) -> list[dict[str, object]]:
        return [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []

    return (
        _rows(sectors.get("top_losers") if isinstance(sectors, dict) else []),
        _rows(sectors.get("top_gainers") if isinstance(sectors, dict) else []),
    )


def _claim_hits(
    claims: list[str],
    top_losers: list[dict[str, object]],
    top_gainers: list[dict[str, object]],
    *,
    source: str,
    seen: set[str],
    max_sectors: int,
) -> list[SectorHit]:
    """claim 命中板块名收集（claims 顺序优先，同一 claim 内跌市 losers 优先于涨市）。"""
    out: list[SectorHit] = []
    for claim in claims:
        for row in [*top_losers, *top_gainers]:
            name = str(row.get("name") or "")
            if name and name in claim and name not in seen:
                seen.add(name)
                out.append(SectorHit(name=name, row=row, source=source))
                if len(out) >= max_sectors:
                    return out
    return out


def _snapshot_hits(
    top_losers: list[dict[str, object]],
    top_gainers: list[dict[str, object]],
    *,
    seen: set[str],
    max_sectors: int,
) -> list[SectorHit]:
    """快照头部队列兜底（T3）：跌市 top_losers 优先，不足补涨市 top_gainers 头部。"""
    out: list[SectorHit] = []
    for row in [*top_losers, *top_gainers]:
        name = str(row.get("name") or "")
        if name and name not in seen:
            seen.add(name)
            out.append(SectorHit(name=name, row=row, source=SOURCE_SNAPSHOT))
            if len(out) >= max_sectors:
                return out
    return out


def extract_primary_sectors(payload: dict[str, object], max_sectors: int = 3) -> list[SectorHit]:
    """从 review 报告确定性提取主驱动板块集合（spec P1a-1：单→多 + Task 9.1 三级兜底）。

    输入形态同原 extract_primary_sector（payload={"report": Node行}）。仅在上一级
    无产出时降级（弱归因日 2026-09-17：primary_chain_id 为空且候选全 weak → 主链
    零命中导致溯源整链空转）：

    - T1 主链 claim 命中 → source=primary_claim（正常依据，行为逐字不变）；
    - T2 候选链（含 status=weak）claim 命中 → source=candidate_claim（弱）；
    - T3 快照头部队列兜底（losers → gainers）→ source=snapshot（弱）。

    逐级收集时跨层/跨来源按板块名去重（同名只收最先命中的来源），上限
    max_sectors；三层皆空返回 []。弱依据由调用方（SectorTraceConsumer →
    assemble_attribution_chain）标注，本函数只如实给出来源。
    """
    report = payload.get("report")
    if not isinstance(report, dict):
        return []
    content = report.get("content")
    market_trace = content.get("market_trace") if isinstance(content, dict) else None
    if not isinstance(market_trace, dict) or max_sectors <= 0:
        return []

    top_losers, top_gainers = _sector_rows(market_trace)
    trace = market_trace.get("trace")
    seen: set[str] = set()

    for claims, source in (
        (_primary_chain_claims(trace), SOURCE_PRIMARY_CLAIM),
        (_candidate_chain_claims(trace), SOURCE_CANDIDATE_CLAIM),
    ):
        hits = _claim_hits(
            claims,
            top_losers,
            top_gainers,
            source=source,
            seen=seen,
            max_sectors=max_sectors,
        )
        if hits:
            return hits
    return _snapshot_hits(
        top_losers, top_gainers, seen=seen, max_sectors=max_sectors
    )


def judge_sector_driver_relation(
    sector_pct: float | None, index_pct: float | None
) -> str:
    """板块驱动关系确定性判定（spec P1a-2，演示级；LLM/画像强化留 P2）。

    self_driven：板块与大盘反向，或同向但显著超（|sector| > 2*|index| + 0.5）。
    market_follow：同向且未显著超。数据缺失 → unknown。
    """
    if sector_pct is None or index_pct is None:
        return "unknown"
    if sector_pct > 0 >= index_pct or sector_pct < 0 <= index_pct:
        return "self_driven"
    if abs(sector_pct) > 2 * abs(index_pct) + 0.5:
        return "self_driven"
    return "market_follow"


def extract_primary_sector(
    payload: dict[str, object],
) -> tuple[str | None, dict[str, object] | None]:
    """兼容旧语义：主链（T1）命中的首个（或无）。**行为不变**——不做 T2/T3 兜底。

    Task 9.1 三级兜底只作用于多板块入口 extract_primary_sectors（溯源链路）；
    单数版是"主因板块"旧语义，claim 未命中即无（不取快照桶首行兜底，见
    test_sector_trace_worker.py 既有断言）。
    """
    report = payload.get("report")
    if not isinstance(report, dict):
        return None, None
    content = report.get("content")
    market_trace = content.get("market_trace") if isinstance(content, dict) else None
    if not isinstance(market_trace, dict):
        return None, None
    top_losers, top_gainers = _sector_rows(market_trace)
    hits = _claim_hits(
        _primary_chain_claims(market_trace.get("trace")),
        top_losers,
        top_gainers,
        source=SOURCE_PRIMARY_CLAIM,
        seen=set(),
        max_sectors=1,
    )
    if not hits:
        return None, None
    return hits[0].name, hits[0].row


def _attribution_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("sector_trace")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "sector_trace", "attribution", manifest)


def _shadow_run_id(report_date: str, sector: str, trace_result: dict[str, object]) -> str:
    """同日同板块不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    seed = json.dumps(trace_result, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"sector_trace:{report_date}:{sector}:{digest}"


def _maybe_archive_sector_trace_shadow(
    results: Sequence["SectorTraceRunResult"],
    *,
    report_date: str,
    parent_judgment_ids: list[str],
    parent_status: ParentStatus,
    relation: ArtifactRelation | None,
) -> None:
    """T08 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链 trace / candidate=AttributionArtifact），不改变
    落库 content；任何异常只告警，绝不阻断溯源主流程。
    """
    if _attribution_mode() != "shadow":
        return
    try:
        for result in results:
            if not result.sector:
                continue
            run_id = _shadow_run_id(report_date, result.sector, result.trace_result)
            artifact = build_sector_trace_artifact(
                sector=result.sector,
                trace_result=result.trace_result,
                report_date=report_date,
                run_id=run_id,
                parent_judgment_ids=parent_judgment_ids,
                parent_status=parent_status,
                relation=relation,
            )
            candidate_status: ShadowStatus = (
                "valid" if artifact.status == "ok" else "insufficient"
            )
            envelope = ShadowComparisonEnvelope(
                feature_id="sector_trace",
                report_date=report_date,
                slot=None,
                run_id=run_id,
                profile="sector_trace",
                as_of=artifact.as_of.isoformat(),
                baseline=ShadowSide(
                    variant="legacy_sector_trace",
                    content_type="json",
                    content=dict(result.trace_result),
                ),
                candidate=ShadowSide(
                    variant="sector_trace_attribution_v1",
                    content_type="json",
                    content=artifact.model_dump(mode="json"),
                    status=candidate_status,
                ),
                token=None,
                timings=None,
                evidence_count=len(artifact.evidence_ids),
                comparison={
                    "changed": True,
                    "notes": [
                        f"status={artifact.status}",
                        f"parent_status={artifact.parent_status}",
                    ],
                },
            )
            path = write_run_archive(
                profile="sector_trace",
                run_id=run_id,
                report_date=report_date,
                payload=envelope.model_dump(mode="json"),
            )
            logger.info(
                "sector_trace_judgment_shadow",
                path=str(path),
                report_date=report_date,
                sector=result.sector,
            )
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "sector_trace_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


def _lineage_fields(
    content: dict[str, object],
) -> tuple[list[str], ParentStatus, ArtifactRelation | None]:
    """从落库 content 取 lineage 三字段（缺失按 parent_missing 处理）。"""
    raw_parents = content.get("parent_judgment_ids")
    parents = [str(item) for item in raw_parents] if isinstance(raw_parents, list) else []
    raw_status = content.get("parent_status")
    status: ParentStatus = "ok" if raw_status == "ok" else "parent_missing"
    raw_relation = content.get("relation")
    relation: ArtifactRelation | None = (
        cast("ArtifactRelation", raw_relation)
        if isinstance(raw_relation, str) and raw_relation in get_args(ArtifactRelation)
        else None
    )
    return parents, status, relation


async def _generate_sector_trace_with_retry(
    snapshot: dict[str, object], *, captured_at: str
) -> SectorChainResult:
    """LLM 事件层归因；解析失败重试一次（对齐 review._generate_trace_with_retry）。

    review 先例（review.py:184-206）：get_deep_think().ainvoke → model_validate_json
    失败重试一次 → validate_trace_against_snapshot。此处等价封装为
    SectorChainResult.model_validate_json + validate_sector_chain。
    """
    async def _attempt() -> SectorChainResult | None:
        llm = get_deep_think()
        messages = [
            SystemMessage(content=_GENERATE_SECTOR_PROMPT),
            HumanMessage(content=f"快照:\n{snapshot}"),
        ]
        text = await llm.ainvoke(messages)
        raw = str(getattr(text, "content", text))
        start, end = raw.find("{"), raw.rfind("}")
        payload = raw[start : end + 1] if start >= 0 and end > start else ""
        try:
            return SectorChainResult.model_validate_json(payload)
        except Exception:
            return None

    result = await _attempt()
    if result is None:
        result = await _attempt()
        if result is None:
            raise RuntimeError("sector_trace: LLM 归因两次解析失败")
    validate_sector_chain(result, captured_at=captured_at)
    return result


async def run_sector_trace(
    *,
    report_date: str,
    sector_name: str,
    sector_row: dict[str, object] | None,
    parent_trace_ref: dict[str, object] | None = None,  # P1：大盘归因父链引用
    persist_report: bool = True,
    parent_fetch: FetchReport | None = None,
) -> SectorTraceRunResult:
    """单板块溯源（板块级事件层归因）。

    ``persist_report`` 决定是否**自写**一份该板块的 sector_trace 报告：
    - True（默认）：run()/iterate/replay 等既有单板块调用方的行为**逐字不变**
      （content 形状不变，落库一次）；
    - False：多板块调用方（SectorTraceConsumer）传——逐板块并行时只做溯源并回传
      结果，由 :func:`save_sector_trace_report` 在 gather 结束后**一次**写当天全部
      板块的报告。逐板块各写一次会因 Node upsert 键 (report_type, report_date,
      COALESCE(user_id,'')) 互相覆盖，报告层只剩最后一个板块（生产实证：全库仅 2 条、
      ``display_report.sectors`` 长度恒为 1）。
    """
    # 定向事件检索路径在 snapshot 内部走 TavilyService.search（D4.5 接线，
    # 无外部上下文注入；快照内失败静默降级语义不变）
    snapshot = await build_sector_snapshot(
        report_date=report_date,
        sector_name=sector_name,
        sector_row=sector_row,
    )
    trace_result = await _generate_sector_trace_with_retry(snapshot, captured_at=report_date)
    result = SectorTraceRunResult(
        report_date=report_date,
        sector=sector_name,
        trace_result=trace_result.model_dump(mode="json"),
        snapshot=snapshot,
        attribution_parent=dict(parent_trace_ref or {}),
    )
    if persist_report:
        content: dict[str, object] = {
            "display_report": {"summary": "", "sectors": [sector_name], "risks": []},
            "schema_version": "2.1",
            "market_trace": {
                "snapshot": snapshot,
                "trace": trace_result.model_dump(mode="json"),
            },
        }
        if parent_trace_ref:
            content["attribution_parent"] = parent_trace_ref
        content = await _attach_sector_trace_lineage(
            content, report_date, parent_fetch=parent_fetch
        )
        await node_api.save_analysis_report(
            report_type="sector_trace",
            report_date=report_date,
            data_source="sector_trace_agent",
            content=content,
        )
        parents, parent_status, relation = _lineage_fields(content)
        _maybe_archive_sector_trace_shadow(
            [result],
            report_date=report_date,
            parent_judgment_ids=parents,
            parent_status=parent_status,
            relation=relation,
        )
    return result


def build_sector_trace_report_content(
    results: Sequence[SectorTraceRunResult],
    *,
    parent_trace_ref: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """多板块聚合的 sector_trace 报告 content（无成功板块返回 None）。

    结构（对既有读取方纯加性，本次不改 app-api）：

    - ``display_report.sectors``：当天**全部已溯源**板块名（按 results 顺序去重）——
      app-api `sector-insight` 的 `review_primary` 候选集与 `sector_wind_prediction`
      的主因排除集都只读这个字符串数组，故必须一次带全（此前逐板块各写一份报告、
      同键 upsert 互相覆盖，报告层只剩 1 个板块）；**失败板块不在 results 中**（调用
      方逐项隔离后只收集成功项）→ 不进 sectors：该字段语义是"已溯源确认的板块"，
      把失败板块写进去会让 `review_primary` 出现无 trace 支撑的候选（宁缺毋滥）。
    - ``display_report.sector_traces``：**新增加性字段** ``{板块名: trace 序列化}``——
      ``market_trace.trace`` 只能承载一个板块的 trace，多板块日其余板块的
      attribution_status/stages/missing_evidence 无处安放；按板块名索引既不破坏
      既有"单 trace"形状（app-api `extractSectorTraceInfo` / `extractTraceSummary`
      读它取 summary），也便于 app-api 与前端后续**按需**消费（本次不改 app-api）。
    - ``market_trace``：首个板块（T1 主链命中在调用方入参顺序上居前）的
      snapshot+trace，保持既有单板块形状与语义。
    - ``schema_version`` 仍 ``"2.1"``：既有键类型/语义未变、仅新增键，非破坏性变更。
    - ``attribution_parent``：与单板块报告同键同值（链组装回读口径一致）。
    """
    names: list[str] = []
    seen: set[str] = set()
    sector_traces: dict[str, object] = {}
    first: SectorTraceRunResult | None = None
    for result in results:
        name = str(result.sector or "")
        if not name or name in seen:
            continue
        seen.add(name)
        names.append(name)
        sector_traces[name] = dict(result.trace_result)
        if first is None:
            first = result
    if first is None:
        return None
    content: dict[str, object] = {
        "display_report": {
            "summary": "",
            "sectors": names,
            "risks": [],
            "sector_traces": sector_traces,
        },
        "schema_version": "2.1",
        "market_trace": {
            "snapshot": dict(first.snapshot),
            "trace": dict(first.trace_result),
        },
    }
    if parent_trace_ref:
        content["attribution_parent"] = dict(parent_trace_ref)
    return content


async def _attach_sector_trace_lineage(
    content: dict[str, object],
    report_date: str,
    *,
    parent_fetch: FetchReport | None = None,
) -> dict[str, object]:
    """落库前写 sector_trace 规范 ID 与 review 父（§5.7/§5.8）。

    sector_trace 一天一份、包含多个板块，无法用单个顶层 ``judgment_id`` 表达；
    因此写 ``judgment_ids: {板块名: sector_trace:<date>:<板块>}``。父固定
    ``review:<date>``，只引用已落库且 ID 一致的 review；缺失/读取异常 →
    ``parent_missing``，不阻断报告写入。
    """
    resolution = await resolve_persisted_parents(
        report_date, (_SECTOR_TRACE_REVIEW_PARENT,), fetch=parent_fetch
    )
    parents = list(resolution.parent_judgment_ids)
    parent_status: ParentStatus = resolution.parent_status or "parent_missing"
    relation: ArtifactRelation | None = None
    if parents and parent_status == "ok":
        relation = select_relation(
            parent_judgment_ids=parents,
            current=JudgmentSnapshot(),
            parent=None,
            intent="explain",
            parent_available=True,
        ).relation

    persisted = dict(content)
    display = persisted.get("display_report")
    sectors = display.get("sectors") if isinstance(display, dict) else None
    names = [str(name) for name in sectors] if isinstance(sectors, list) else []
    persisted["judgment_ids"] = {
        name: f"sector_trace:{report_date}:{name}" for name in names if name
    }
    persisted["parent_judgment_ids"] = parents
    persisted["parent_status"] = parent_status
    persisted["relation"] = relation
    return persisted


async def save_sector_trace_report(
    *,
    report_date: str,
    results: Sequence[SectorTraceRunResult],
    parent_trace_ref: dict[str, object] | None = None,
    parent_fetch: FetchReport | None = None,
) -> list[str]:
    """聚合写入当天 sector_trace 报告（一天一份，含全部**成功**溯源板块）。

    由多板块调用方在 gather 结束后调**一次**：写入收敛到单点，避免并行逐板块
    read-modify-write 与同键 upsert 互相覆盖。返回写入的板块名清单（报告顺序、
    已去重）；无成功板块返回 ``[]`` 且**不写**（不覆盖当天已有报告）。
    """
    content = build_sector_trace_report_content(results, parent_trace_ref=parent_trace_ref)
    if content is None:
        return []
    content = await _attach_sector_trace_lineage(
        content, report_date, parent_fetch=parent_fetch
    )
    await node_api.save_analysis_report(
        report_type="sector_trace",
        report_date=report_date,
        data_source="sector_trace_agent",
        content=content,
    )
    parents, parent_status, relation = _lineage_fields(content)
    _maybe_archive_sector_trace_shadow(
        results,
        report_date=report_date,
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
    )
    display = content["display_report"]
    sectors: object = display.get("sectors") if isinstance(display, dict) else None
    return [str(name) for name in sectors] if isinstance(sectors, list) else []


async def run(state: dict[str, object]) -> dict[str, object]:
    """iterate/事件链 run_entry="run" 约定：从 state 读 report_date/sector。

    返回对齐 review.run 的迭代评分消费契约（replay_runner.run_once 归因分支读取）：
    - ``final_response``：trace_result 的 JSON 串（evaluate_attribution 的
      extract_agent_attribution 消费，从 LLM 归因链文本提取方向/驱动/板块）；
    - ``sectors``：顶层确定性板块清单（run_once 转 structured 回传，sector 维度
      优先于 LLM 文本提取，对齐 evaluate_attribution 的 agent_structured 契约）。
    回放态（REPLAY）下 node 写与定向搜索已被 replay_layer 隔离（save_analysis_report
    → no-op、TavilyService.search → 空语料），本函数无需特判。
    """
    report_date = str(state.get("report_date") or "")
    sector = state.get("sector")
    if isinstance(sector, dict):
        sector_name = str(sector.get("name") or state.get("sector_name") or "")
    else:
        sector_name = str(sector or state.get("sector_name") or "")
    res = await run_sector_trace(
        report_date=report_date,
        sector_name=sector_name,
        sector_row=sector if isinstance(sector, dict) else None,
    )
    trace_result = res.trace_result
    return {
        "report_type": res.report_type,
        "trace_result": trace_result,
        "final_response": json.dumps(trace_result, ensure_ascii=False),
        "sectors": [str(trace_result.get("sector") or sector_name)],
    }
