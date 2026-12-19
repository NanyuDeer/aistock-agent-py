"""Review Agent — 收盘溯源归因（受限 JSON 推理） · 层2编排

模式：get_deep_think().ainvoke，输入系统提示词 + JSON 快照；
LLM 输出解析失败时重试一次（_generate_trace_with_retry，2026-08-18）
校验：MarketTraceResult.model_validate_json + validate_trace_against_snapshot
缓存：Redis TTL=2小时（briefing:review:YYYY-MM-DD）
归档：docs/agent-outputs/review/YYYY-MM-DD-HHMM-review.md

不再使用 ReAct 模式或工具调用。事实来自
build_market_trace_snapshot 冻结的 MarketTraceSnapshot，LLM 只做归因推理。
"""

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime
from functools import partial
from typing import Literal, cast

import structlog
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from aistock_agent.common.archiver import (
    archive_fact_entries,
    archive_market_trace_snapshot,
    archive_review,
)
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.domain.attribution.market_trace_snapshot import build_market_trace_snapshot
from aistock_agent.domain.attribution.phenomenon_discovery import discover_market_phenomenon
from aistock_agent.domain.market.anomaly_detection import AnomalyAssessment, assess_anomaly
from aistock_agent.domain.target_profile import make_target
from aistock_agent.domain.top_level.cross_period import (
    cross_period_point_for_trace,
    gather_cross_period_for_review,
)
from aistock_agent.domain.top_level.judgment_verification import (
    observe_market_outcome,
    verify_five_questions,
)
from aistock_agent.domain.top_level.review_adapter import build_five_questions_payload
from aistock_agent.memory.cache.cache import get_cached_review, set_cached_review
from aistock_agent.memory.facts import (
    FactEntry,
    facts_from_evidence_ledger,
    list_facts,
    list_facts_by_source,
)
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.projection.base import TraceProjector
from aistock_agent.projection.contract import build_projection_source
from aistock_agent.projection.notification import NotificationProjector
from aistock_agent.projection.registry import get_projector
from aistock_agent.prompts.workers.review import (
    REVIEW_PROMPT,
    REVIEW_RESEARCH_PROMPT,
    REVIEW_SYNTHESIS_MEMO_TEMPLATE,
)
from aistock_agent.research.collaboration.executor import run_collaboration
from aistock_agent.research.collaboration.router import (
    compute_conflict_score,
    compute_impact,
    route_collaboration,
)
from aistock_agent.research.contracts import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.research.debate_gate import debate_gate
from aistock_agent.research.judgment_writer import judgment_writer
from aistock_agent.research.kernel import Stage, StageContext, run_profile
from aistock_agent.research.lineage import ParentSpec, resolve_persisted_parents
from aistock_agent.research.local_revision import apply_local_revision
from aistock_agent.research.methods.card_interpreter import (
    failed_declarations,
    interpret_declarations,
    summarize_failures,
)
from aistock_agent.research.on_demand_search import (
    EvidenceLedger,
    SearchBudget,
    as_of_date,
    run_research_loop,
)
from aistock_agent.research.refutation.review import refute_review
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.research.risk_override import risk_override
from aistock_agent.research.stop_check import StopCheckReport, stop_check
from aistock_agent.research.token_meter import (
    TokenMeter,
    activate,
    current_meter,
    deactivate,
    meter_kwargs,
    phase_scope,
)
from aistock_agent.schemas.lineage import JudgmentLineage, make_judgment_id
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    DetectedPhenomenon,
    MarketTraceResult,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
    ReviewArtifact,
    SourceRecord,
)
from aistock_agent.schemas.target import Target
from aistock_agent.schemas.top_level_contract import (
    JudgmentEnvelope,
    contains_precise_pricing_percentage,
)
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.trace.chain import (
    TRACE_CHAIN_STAGES,
    PredictionConfirmation,
)
from aistock_agent.trace.chain import (
    validate_chain_stages as _validate_chain_stages,
)
from aistock_agent.utils.date import prev_trading_day, shanghai_today

logger = structlog.get_logger()


@dataclass(frozen=True)
class ReviewRunResult:
    """run_review 的返回值。

    前 5 个字段是既有契约（正常路径逐字节不变）；后 7 个字段为任务 7 回放模式
    （``persist=False``）新增的可选产物，正常路径保持默认空值，不改变旧调用方行为。
    """

    status: Literal["ok", "degraded", "skipped"]
    report_date: str
    snapshot_kind: Literal["quick", "full"]
    trace_id: str
    markdown: str
    # ---- 回放模式产物（persist=False 时填充，供脚本落盘；正常路径保持 None/0）----
    five_questions: dict[str, object] | None = None
    trace: dict[str, object] | None = None
    snapshot: dict[str, object] | None = None
    shadow_audit: dict[str, object] | None = None
    refutation: dict[str, object] | None = None
    ledger_entries: int = 0
    tokens: dict[str, object] | None = None


# ============================================================================
# 常量
# ============================================================================

# 4 个固定候选类别 — CandidateExplanation.id 必须与 category 同名
REQUIRED_CANDIDATE_CATEGORIES: set[str] = {
    "global_risk_liquidity",
    "domestic_macro_policy",
    "industry_technology_supply",
    "market_positioning_liquidity",
}

# 研究内核 P0：允许的第 5 个候选类别——4 类之外的具体原因出口（如"量化踩踏"）。
# 保守：custom 不加入 _OVERSEAS_MACRO_ALLOWED_CATEGORIES，外围证据不能支撑 custom 候选。
CUSTOM_CATEGORY = "custom"
# 候选类别合法集合 = 4 个固定类别 + 可选 custom（custom 最多 1 条，校验在
# validate_trace_against_snapshot 里约束 len<=5 + categories 为超集）。
_ALLOWED_CANDIDATE_CATEGORIES: set[str] = REQUIRED_CANDIDATE_CATEGORIES | {CUSTOM_CATEGORY}

# primary/alternative chain 必须按顺序包含的 6 个阶段（共享事实源 trace.chain）
REQUIRED_CHAIN_STAGES: list[str] = list(TRACE_CHAIN_STAGES)

# 降级文本 — 校验失败、LLM 异常、快照构建失败时返回
DEGRADED_RESPONSE = "收盘溯源生成暂时不可用，请稍后重试"

# MarketTraceResult 生成 max_tokens（2026-08-13 事故：默认 4000 下 deepseek
# thinking 模式 reasoning_content 占用 token，JSON 截断 → 整份降级）。
# 与变体生成 _MAX_VARIANT_OUTPUT_TOKENS(12000) 同量级，含完整 sources 结构。
_REVIEW_TRACE_MAX_TOKENS = 16000

# 代码围栏剥离 — 防御性处理 LLM 可能包裹的 ```json ... ```
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


# 大盘溯源渠道B探针 target（对齐 Spec B _enrich_market_predict_input 绑定的上证指数）
_INDEX_TARGET: Target = make_target("上证指数") or Target(
    kind="index", internal_id="000001.SH", code="000001.SH", name="上证指数"
)


def attach_review_lineage(
    trace: MarketTraceResult,
    report_date: str,
    *,
    parent_judgment_ids: Sequence[str] = (),
    parent_status: Literal["ok", "parent_missing"] | None = None,
) -> None:
    """写入复盘判断血缘：judgment_id 固定为 ``review:<date>``。

    REVIEW-03：父 ID 只能由 ``_resolve_review_parents`` 按「上游已落库」判定后传入，
    禁止在这里硬编码；relation 由 ``relation_selector.select_relation`` 确定性推导，
    不再固定写 ``verify``（§18.4 P3 / §5.7 规则 10）。

    测试/兼容 stub 可能没有 ``confidence`` 字段，缺失时 lineage.confidence 留空，
    不影响 lineage 的 id/parent/relation。
    """
    raw_confidence = getattr(trace, "confidence", None)
    confidence = raw_confidence if raw_confidence in {"high", "medium", "low"} else None
    parents = list(parent_judgment_ids)
    if parent_status == "parent_missing":
        # 上游缺失（含部分缺失）：不声明关系，避免伪造 verify。
        resolved_status: Literal["ok", "parent_missing"] = "parent_missing"
        relation = None
    else:
        # review 只拿到父 judgment_id，没有父判断的结构化方向/条件字段；
        # relation 是 profile 语义（复盘用于验证盘前/盘中判断），显式传 intent +
        # parent_available，不用空快照占位。
        decision = select_relation(
            parent_judgment_ids=parents,
            current=JudgmentSnapshot(),
            parent=None,
            intent="verify",
            parent_available=True,
        )
        resolved_status = decision.parent_status
        relation = decision.relation

    trace.lineage = JudgmentLineage(
        judgment_id=make_judgment_id("review", report_date),
        profile="review",
        trade_date=report_date,
        parent_judgment_ids=parents,
        relation=relation,
        confidence=confidence,
        parent_status=resolved_status,
    )


#: review 的规范上游（§5.7 表）：judgment_id 统一为 ``<profile>:<date>``。
#: 只按「当天该类型报告是否已落库」决定是否引用，不解析报告内部字段。
_REVIEW_PARENT_SPECS: tuple[ParentSpec, ...] = (
    ParentSpec("morning", "morning"),
    ParentSpec("midday", "midday"),
)


async def _resolve_review_parents(
    report_date: str,
) -> tuple[list[str], Literal["ok", "parent_missing"] | None]:
    """解析 review 的父 judgment_id；实现统一在 ``research/lineage.py``。"""
    resolution = await resolve_persisted_parents(report_date, _REVIEW_PARENT_SPECS)
    return list(resolution.parent_judgment_ids), resolution.parent_status


def _attach_replay_lineage(artifact: ReviewArtifact, report_date: str) -> None:
    """回放模式（persist=False）的确定性血缘：不触网解析上游已落库父报告。

    回放不读生产 Node API 也能产出五问 payload：``parent_status="parent_missing"``
    如实声明未引用上游，不伪造父 judgment_id。
    """
    artifact.artifact_id = f"review_artifact:{report_date}"
    if getattr(artifact.trace, "lineage", None) is not None:
        return
    attach_review_lineage(
        artifact.trace,
        report_date,
        parent_judgment_ids=[],
        parent_status="parent_missing",
    )


def _replay_tokens(generation: "_ReviewGenerationResult | None") -> dict[str, object] | None:
    """回放模式汇总各段真实 token 计量（采不到写 None，不写 0 冒充）。"""
    if generation is None:
        return None
    sufficiency_tokens = generation.shadow_audit.get("sufficiency_tokens")
    return {
        "baseline": generation.baseline_tokens,
        "shadow": generation.shadow_tokens or None,
        "shadow_chain": generation.shadow_chain_tokens or None,
        "shadow_sufficiency": sufficiency_tokens if isinstance(sufficiency_tokens, dict) else None,
    }


async def _ensure_review_lineage(artifact: ReviewArtifact, report_date: str) -> None:
    """artifact 落缓存/落库前补齐 lineage 与 artifact_id（幂等）。

    - ``artifact_id``：§5.6 外层必填，旧缓存/旧 artifact 可能没有，必须无条件补齐；
    - lineage：已有则不重复解析父。

    用 ``getattr`` 兼容测试里的轻量 artifact 替身（无 lineage 属性）。
    """
    artifact.artifact_id = f"review_artifact:{report_date}"
    if getattr(artifact.trace, "lineage", None) is not None:
        return
    parents, parent_status = await _resolve_review_parents(report_date)
    attach_review_lineage(
        artifact.trace,
        report_date,
        parent_judgment_ids=parents,
        parent_status=parent_status,
    )


def attach_confirmations_to_trace(
    trace: MarketTraceResult,
    confirmations: list[PredictionConfirmation],
) -> bool:
    """把采集到的渠道B确认写回归因结论层（root）——不依赖 primary 链存在。

    2026-10-06：大盘 primary_chain_id 长期为空（attribution_status=hypothesis 时系统强制
    清空），旧实现要求 primary 链非空才回填 → 渠道B 从未生效。改为「结论层必写 + primary
    链存在时双写」，保持既有链语义的同时让回路真正闭合。

    返回是否发生了回填（供调用方判断是否值得打日志）。
    """
    if not confirmations:
        return False
    trace.confirmed_prediction = list(confirmations)
    if trace.primary_chain_id is None:
        return True
    for candidate in trace.candidates:
        if candidate.id == trace.primary_chain_id and candidate.chain is not None:
            candidate.chain.confirmed_prediction = list(confirmations)
            break
    return True


def _trace_conclusion_summary(trace: MarketTraceResult) -> str:
    """取归因结论文本：优先 attribution_summary，None 时退化到 primary 链 observable_result。"""
    if trace.attribution_summary:
        return trace.attribution_summary
    if trace.primary_chain_id is None:
        return ""
    for candidate in trace.candidates:
        if candidate.id == trace.primary_chain_id and candidate.chain is not None:
            for node in candidate.chain.nodes:
                if node.stage == "observable_result":
                    return node.claim
    return ""


async def _attach_scene_confirmations(trace: MarketTraceResult, report_date: str) -> None:
    """Spec Cbis：溯源归因结论产出后，顺手核对大盘历史预判场景，回填渠道B确认.

    2026-10-06：改为不依赖 primary 链——只要归因结论非空即可核对（结论取值走
    ``_trace_conclusion_summary``，其本身已支持无 primary 链时退化为 attribution_summary）。
    探针失败降级为无确认，不阻断后续步骤/不向调用方抛异常。
    """
    if not _trace_conclusion_summary(trace):
        return
    # 函数内 import 避免与 aistock_agent.skills（→ evidence_resolver → review）
    # 形成循环依赖，与 _publish_review_done_if_available 的延迟 import 同模式。
    from aistock_agent.skills.scene_probe import probe_scene_confirmation

    try:
        confirmations = await probe_scene_confirmation(
            target=_INDEX_TARGET,
            trace_id=f"review:{report_date}",
            conclusion=_trace_conclusion_summary(trace),
        )
        attach_confirmations_to_trace(trace, confirmations)
    except Exception:
        logger.debug("review_cbis_probe_failed", report_date=report_date, exc_info=True)


def _strip_code_fences(text: str) -> str:
    """剥离 LLM 可能包裹的 ```json ... ``` 代码围栏。"""
    m = _CODE_FENCE_RE.match(text.strip())
    if m:
        return m.group(1).strip()
    return text.strip()


def _build_trace_llm() -> object:
    """构建复盘溯源 LLM：统一 run/run_review 两入口的配置。

    2026-08-13 服务器事故：默认 max_tokens 4000 下 deepseek thinking 模式
    reasoning_content 占用大量 token，MarketTraceResult JSON（含完整 sources）
    被截断或输出为空 → model_validate_json EOF → 整份降级"收盘溯源生成暂时
    不可用"。显式禁用 thinking + 加大 max_tokens（_REVIEW_TRACE_MAX_TOKENS，
    与变体生成同量级）。run_review 曾遗漏本配置（get_deep_think() 默认参数）
    导致偶发空输出降级（2026-08-18）——所有入口必须走本 helper。
    """
    base_url = (settings.deep_think_base_url or settings.openai_base_url).lower()
    extra_body = {"thinking": {"type": "disabled"}} if "deepseek" in base_url else None
    return get_deep_think(
        max_tokens=_REVIEW_TRACE_MAX_TOKENS,
        extra_body=extra_body,
    )


async def _generate_trace_with_retry(
    llm: object,
    messages: Sequence[object],
) -> MarketTraceResult:
    """单次 LLM 推理生成 MarketTraceResult，输出解析失败时重试一次。

    线上复盘多次因单次 LLM 输出不合规整份降级（2026-08-18：15:30 空响应 → JSON EOF；
    手动补跑 event_hits[].result 越界枚举 → literal_error），本函数在解析失败时
    重试一次，二次仍失败抛最后一次异常（调用方降级为"生成暂时不可用"）。
    仅重试 LLM 输出解析；确定性语义校验（validate_trace_against_snapshot）的
    重试由 ``_generate_validated_trace`` 负责（带错误反馈、最多一次）。
    """
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            ai_message = await llm.ainvoke(messages, **meter_kwargs())  # type: ignore[attr-defined]
            raw_text = (
                ai_message.content
                if isinstance(ai_message.content, str)
                else str(ai_message.content)
            )
            cleaned = _strip_code_fences(raw_text)
            return MarketTraceResult.model_validate_json(_normalize_llm_trace_json(cleaned))
        except Exception as e:  # noqa: BLE001
            last_error = e
            if attempt == 0:
                logger.warning(
                    "review_trace_llm_retry",
                    retry_index=attempt,
                    error=str(e),
                    exc_info=True,
                )
                continue
    assert last_error is not None
    raise last_error


_VALIDATION_RETRY_INSTRUCTION = """上一条 MarketTraceResult 未通过确定性校验：{error}

请重新输出完整 JSON（schema 不变），并确保：
- 所有 evidence_ids / supporting_evidence_ids / counter_evidence_ids 必须来自输入
  snapshot.sources 的 key，或【检索证据登记表】里列出的 SEARCH_* id；
  两侧都不存在的 id 一律拒绝，禁止臆造或改写 source_id；
- origin="peripheral" 的 event_evidence 只能**支撑** global_risk_liquidity、
  market_positioning_liquidity 或 industry_technology_supply 候选（supporting 与链节点）；
  它仍可放进 counter_evidence_ids 作反证（反证不受地域限制）；
- 四个固定 category 各一条候选，链阶段、primary_chain_id/alternative_chain_id、
  attribution_status 等均需满足校验约束。
只输出 JSON，不要 Markdown 或解释。"""


async def _generate_validated_trace(
    llm: object,
    messages: Sequence[object],
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    card: Mapping[str, object] | None = None,
) -> MarketTraceResult:
    """LLM 生成 + 确定性校验；校验失败带错误反馈重试一次。

    2026-11-08 事故：模型连续违反已明示的确定性约束（外围证据写进境内类目、
    臆造 source_id）→ 校验拒绝 → 整份报告降级、当日无归因链。此类错误模型可
    按反馈自我纠正，失败即无报告，成本远高于一次重试；重试仍失败则照常降级。

    B6：flag 开启时 ``card`` 非空，校验同时包含方法卡声明式证据要求——
    模型违规同样获得一次带反馈的重试机会（不放水）。
    """
    trace = await _generate_trace_with_retry(llm, messages)
    try:
        validate_trace_against_snapshot(trace, snapshot, extra_sources=extra_sources, card=card)
        return trace
    except ValueError as e:
        logger.warning("review_trace_validation_retry", error=str(e))
        retry_messages = [
            *messages,
            HumanMessage(content=_VALIDATION_RETRY_INSTRUCTION.format(error=str(e))),
        ]
        trace = await _generate_trace_with_retry(llm, retry_messages)
        validate_trace_against_snapshot(trace, snapshot, extra_sources=extra_sources, card=card)
        return trace


# 研究阶段使用的工具名 —— 从 advisor 组里挑「检索/资讯」类，不新增工具、不改 registry。
# 为什么不含 get_quote / get_capital_flow / get_leader_stocks 等行情工具：这些事实
# 已冻结在 snapshot.sources 里，实时再查一次可能拿到与冻结事实不一致的数字，
# 破坏「事实源唯一 + 可回放」（北极星 §3.1），也让汇总裁决对不上账。
_RESEARCH_TOOL_NAMES: tuple[str, ...] = (
    "tavily_finance_search",
    "search_cls_news",
    "get_cls_news",
)


def _with_method_section(base_prompt: str) -> str:
    """把方法卡小节追加到 prompt 之后（A4 注入通道）。

    默认（无 env、flag 关）返回**原样** prompt——逐字节相同，零回归。开启时返回
    ``base + "\\n\\n" + 方法卡小节``；无卡可注入（如无静态路由的 worker）同样原样返回。
    方法卡是分析约束（研究步骤/证据要求/反证条件/停止条件/失败案例），与 prompt 正文
    分离渲染，便于离线 A/B 只替换卡片、不动 prompt。
    """
    from aistock_agent.research.methods.method_prompt import method_section_for

    section = method_section_for("review")
    if not section:
        return base_prompt
    return f"{base_prompt}\n\n{section}"


def _drive_method_card() -> dict[str, object] | None:
    """B6：flag 开启时加载 review 的生产方法卡，供节点按硬约束声明驱动。

    关闭（默认）→ None，节点行为与改造前完全一致（零回归）。卡缺失/写错时
    ``load_method_card`` 已降级为空 dict → 这里也返回 None（写死规则继续兜底）。
    """
    if not settings.method_card_drive_enabled:
        return None
    from aistock_agent.research.methods.method_selector import (
        load_method_card,
        select_method,
    )

    return load_method_card(select_method("review")) or None


def _sufficiency_gate_enabled() -> bool:
    """P0-RK-04：充分性门总开关 = A2 按需搜索 AND 门控 flag（默认关）。

    两个 flag 缺一不可：门控依赖 A2 产出的账本与研究小结；A2 先灰度，门控再
    影子/灰度观察后开启，避免默认部署改变主链路（零回归）。
    """
    return settings.review_on_demand_search and settings.review_sufficiency_gate_enabled


#: 门控只对「仍可能被补证影响」的候选有意义（与 review_sufficiency 的
#: ``_LIVE_STATUSES`` 口径一致）：rejected/insufficient 已判定不成立，补证它们
#: 只会产生目标为空、永远补不齐的缺口。
_LIVE_CANDIDATE_STATUSES: frozenset[str] = frozenset({"supported", "weak"})


def _enhancement_search_sources(
    ledger: EvidenceLedger | None,
) -> dict[str, SourceRecord] | None:
    """只有 A2 完整开启时，检索账本才允许进入增强链。

    影子模式（review_research_shadow）的账本只用于审计/FACT，不得作为
    debate/revision 的合法证据源，否则影子会改变最终 trace。
    """
    if ledger is None or not settings.review_on_demand_search:
        return None
    return ledger.to_source_records()


def _build_synthesis_messages(
    base_messages: Sequence[BaseMessage],
    memo: str,
    ledger: EvidenceLedger,
    *,
    fallback_memo: str,
) -> list[BaseMessage]:
    """构造「研究小结 + 账本」汇总裁决消息（A2 首裁与定向补证重裁共用）。

    抽成单一实现：两处若各写一份，任何模板字段调整都会悄悄分叉（一处改了、
    另一处忘改），且重复代码本身会掩盖「两处输入不一致」这类真问题。
    """
    return [
        *base_messages,
        HumanMessage(
            content=REVIEW_SYNTHESIS_MEMO_TEMPLATE.format(
                search_count=len(ledger.entries),
                memo=memo or fallback_memo,
                ledger=ledger.to_prompt_text(),
                search_sources=ledger.to_prompt_registry(),
            )
        ),
    ]


def format_facts_context(facts: Sequence[FactEntry], *, max_facts: int = 20) -> str:
    """把 FACT 账本渲染成研究上下文块；只保留 high/medium，超长截断。

    规则（确定性、无 LLM）：按 ``occurred_at`` 降序；丢弃 low/None 质量；
    最多 ``max_facts`` 条；每条正文截断 200 字符。空列表返回空串。
    """
    ordered = sorted(facts, key=lambda fact: fact.occurred_at, reverse=True)
    kept = [fact for fact in ordered if fact.quality in {"high", "medium"}][:max_facts]
    return "\n".join(
        f"- [{fact.quality}] {fact.occurred_at.isoformat()} {fact.provider}｜{fact.content[:200]}"
        for fact in kept
    )


def _build_research_content(
    snapshot: MarketTraceSnapshot,
    human_content: str | None,
) -> str:
    """默认研究内容 + 可选 FACT 上下文（flag 关闭时逐字返回原内容）。"""
    base = (
        human_content
        if human_content is not None
        else json.dumps(snapshot.research_view(), ensure_ascii=False, indent=2)
    )
    if not settings.review_facts_context_enabled:
        # 默认关：prompt 字节必须与改造前完全一致（零回归）。
        return base

    prev = prev_trading_day(as_of_date(snapshot.captured_at)).isoformat()
    try:
        facts = list_facts(prev)
    except Exception as exc:  # noqa: BLE001
        # 事实账本只是加分项：读取失败回退原研究内容，不阻断研究链。
        logger.warning("review_facts_context_failed", fact_date=prev, error=str(exc))
        return base
    # PIT 上界（§PIT）：即使账本文件里混入未来时间戳，也不得注入 as_of 之后的事实。
    facts = [fact for fact in facts if fact.captured_at <= snapshot.captured_at]

    block = format_facts_context(facts)
    if not block:
        return base
    return f"{base}\n\n[长期事实账本 {prev}]\n{block}"


def _trace_evidence_ids(trace: MarketTraceResult) -> set[str]:
    """收集 trace 引用的全部证据 id（支持/反证/链节点），用于跨期回查。"""
    ids: set[str] = set()
    for candidate in trace.candidates:
        ids.update(candidate.supporting_evidence_ids)
        ids.update(candidate.counter_evidence_ids)
        if candidate.chain is not None:
            for node in candidate.chain.nodes:
                ids.update(node.evidence_ids)
    return ids


def _fact_to_source_record(fact: FactEntry) -> SourceRecord:
    """把长期事实转成校验器可识别的 SourceRecord（无 title/url 字段时降级）。"""
    if fact.source_level == "primary":
        level: Literal["primary", "reporting", "market_data"] = "primary"
    elif fact.source_level == "market_data":
        level = "market_data"
    else:
        level = "reporting"
    return SourceRecord(
        source_id=fact.source_id,
        kind="event_evidence",
        provider=fact.provider,
        title=fact.content[:80],
        content=fact.content,
        url=None,
        occurred_at=fact.occurred_at,
        captured_at=fact.captured_at,
        source_level=level,
        quality=fact.quality,
    )


def _cross_period_fact_sources(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    known_sources: Mapping[str, SourceRecord],
) -> dict[str, SourceRecord]:
    """回改阶段跨期来源回查（B2）：补齐当前快照/账本里缺失的历史证据。

    只读长期 FACT 账本；与 FACT 注入共用 ``review_facts_context_enabled``，
    默认关时零行为变化。必须遵守 PIT：只接受 ``captured_at <= snapshot.captured_at``
    的事实，防止未来证据回灌。
    """
    if not settings.review_facts_context_enabled:
        return {}

    found: dict[str, SourceRecord] = {}
    for source_id in _trace_evidence_ids(trace):
        if source_id in known_sources:
            continue
        try:
            facts = list_facts_by_source(source_id)
        except Exception as exc:  # noqa: BLE001 - 回查是加分项，失败不阻断回改
            logger.warning(
                "review_cross_period_fact_lookup_failed",
                source_id=source_id,
                error=str(exc),
            )
            continue
        eligible = [fact for fact in facts if fact.captured_at <= snapshot.captured_at]
        if not eligible:
            continue
        latest = max(eligible, key=lambda fact: fact.captured_at)
        found[source_id] = _fact_to_source_record(latest)
    return found


async def _run_review_research(
    llm: object,
    snapshot: MarketTraceSnapshot,
    *,
    human_content: str | None = None,
    ledger: EvidenceLedger | None = None,
    budget: SearchBudget | None = None,
) -> tuple[str, EvidenceLedger]:
    """研究阶段：多轮 ReAct + 按需搜索，产出「研究小结 + 证据账本」。

    工具复用 advisor 组（A2 spec 决策 4）；预算（搜索 ≤3、轮次 ≤6、去重、截断）
    与账本（append-only、严格 PIT 时间边界）在 ``research.on_demand_search`` 里强制。

    时间边界（A2 限制 1 修复）：Tavily 通道把 ``end_date=as_of`` +
    ``filter_by_published_date`` 下推到请求层（服务端按发布时间截断，连无发布时间的
    也丢），再按 ``published_at`` 精确到时刻复核——不再靠猜正文日期。

    Args:
        human_content: 研究提示（默认：冻结快照的 research_view）；定向补证轮传
            缺口提示块（P0-RK-04）。
        ledger: 已有账本（定向补证轮复用本 run 账本，append-only）；默认新建。
        budget: 本轮检索预算；默认 ``SearchBudget()``。
    """
    # 函数内 import：避免 review（agents 层）与 tools 注册表在模块加载期互相牵制
    from aistock_agent.research.on_demand_search import build_read_source_tool
    from aistock_agent.tools.news_tools import latest_news, search_stock_news
    from aistock_agent.tools.registry import get_tools
    from aistock_agent.tools.search_tools import search_finance_news

    tools = [tool for tool in get_tools("advisor") if tool.name in _RESEARCH_TOOL_NAMES]
    # 研究阶段上下文用「事实全量 + 来源索引」省 token；read_source 让被压缩的正文
    # 一次调用可取回（不占检索预算，也不进账本——它读的是冻结快照）
    read_source = build_read_source_tool(snapshot)
    window_end = as_of_date(snapshot.captured_at).isoformat()
    content = _build_research_content(snapshot, human_content)

    async def _tavily_pit(**kwargs: object) -> dict[str, object]:
        """搜索通道：as-of 上界下推到 provider（严格 PIT）。

        模型可按内容类型传 ``scope``：国内政策/产业 → domestic（anysearch 优先），
        海外市场/美联储/汇率 → global（Tavily 优先）；"auto"/缺省保持配置链序。
        """
        raw_scope = kwargs.get("scope")
        scope = str(raw_scope) if raw_scope not in (None, "", "auto") else None
        return await search_finance_news(
            str(kwargs.get("query", "")),
            end_date=window_end,
            filter_by_published_date=True,
            scope=scope,
        )

    async def _cls_stock_news(**kwargs: object) -> dict[str, object]:
        """财联社个股新闻：结构化取数，时间在源头归一（不再解析文本）。"""
        return await search_stock_news(str(kwargs.get("symbol", "")))

    async def _cls_latest(**kwargs: object) -> dict[str, object]:
        """财联社最新快讯：结构化取数，时间在源头归一。"""
        limit = kwargs.get("limit", 10)
        return await latest_news(int(limit) if isinstance(limit, int | str) else 10)

    # 轮次预算：3 搜索 + 2 轮批量读 + 1 小结 = 6（settings 可调，成本随轮次线性增长）。
    budget = budget or SearchBudget(max_rounds=settings.review_research_max_rounds)

    # C11 阶段 3：研究阶段是 review 唯一真正执行外部工具的地方（汇总裁决无工具）。
    # 在此声明 agent，供工具执行前做「agent × 工具」授权检查；嵌套同 agent 无害。
    with tool_policy_scope("review_agent"):
        return await run_research_loop(
            llm,
            tools=tools,
            system_prompt=_with_method_section(REVIEW_RESEARCH_PROMPT),
            human_content=content,
            side_tools=[read_source],
            as_of=snapshot.captured_at,
            structured_searches={
                "tavily_finance_search": _tavily_pit,
                "search_cls_news": _cls_stock_news,
                "get_cls_news": _cls_latest,
            },
            ledger=ledger,
            budget=budget,
        )


# ============================================================================
# 研究链 Stage（P1-1c）：把 _generate_trace_entry_inner 的「研究 → 汇总裁决 →
# 充分性门」三段拆成可编排阶段；prompt / 节点实现 / flag 语义保持逐字节一致。
# ============================================================================


@dataclass
class _ReviewGenerationResult:
    """研究链生成结果：baseline trace/ledger + 可选影子 candidate。

    保留 ``__iter__``（yield trace、ledger）：既有调用点/测试用
    ``trace, ledger = await _generate_trace_entry(...)`` 解包，改造后仍成立，
    零回归。影子候选只存在于本结果里，由 ``_archive_review_shadow`` 落盘，
    **不写回** ``state.trace``、不写 DB/事件。
    """

    trace: MarketTraceResult
    ledger: EvidenceLedger | None
    shadow_trace: MarketTraceResult | None = None
    shadow_status: str = "skipped"
    shadow_error: str | None = None
    shadow_tokens: dict[str, int] = dataclass_field(default_factory=dict)
    # 全链路影子：增强段的回改留痕与独立 token（不进入 baseline 的任何出口）。
    shadow_revision_events: list[dict[str, object]] = dataclass_field(default_factory=list)
    shadow_chain_tokens: dict[str, int] = dataclass_field(default_factory=dict)
    # 任务 7 Task 4（节点 06/07/11）影子全链审计：补证轮次/充分性/反证/stop_check/单写者。
    shadow_audit: dict[str, object] = dataclass_field(default_factory=dict)
    shadow_refutation: dict[str, object] | None = None
    shadow_gap_rounds: int = 0
    shadow_sufficiency_passed: bool | None = None
    shadow_stop_check: dict[str, object] | None = None
    shadow_writer_applied: bool = False
    # 影子 candidate 的独立账本（baseline ledger 的隔离副本 + 影子补证条目）；
    # 绝不与 baseline ledger 共享可变状态（None = 未产生影子账本，旧行为回退）。
    shadow_ledger: EvidenceLedger | None = None
    # 真实 baseline token 汇总（由 _generate_trace_entry 的父 meter 填）；None 表示
    # 未采集到，archive 里写 null，绝不用 0 冒充。
    baseline_tokens: dict[str, int] | None = None

    def __iter__(self) -> Iterator[MarketTraceResult | EvidenceLedger | None]:
        yield self.trace
        yield self.ledger


def _coerce_generation(raw: object) -> _ReviewGenerationResult:
    """兼容以 ``(trace, ledger)`` 裸 tuple 返回的入口替身。

    生产链路 ``_generate_trace_entry`` 返回 ``_ReviewGenerationResult``；既有单测
    把该入口替换成返回 tuple 的替身。这里统一归一化，既不改变生产契约，也不破坏
    既有调用点。
    """
    if isinstance(raw, _ReviewGenerationResult):
        return raw
    trace, ledger = cast(tuple[MarketTraceResult, EvidenceLedger | None], raw)
    return _ReviewGenerationResult(trace=trace, ledger=ledger)


@dataclass
class _ReviewResearchState:
    """研究链跨阶段共享的状态（放在 ``StageContext.metadata["state"]``）。

    与增强链不同：研究链产出的是「新生成的 trace + 账本」，不是对既有 trace
    的原地修正，故用独立 state 对象承载，而不是复用 metadata 的裸字段。
    """

    llm: object
    snapshot: MarketTraceSnapshot
    messages: list[BaseMessage]
    generate: Callable[..., Awaitable[MarketTraceResult]]
    memo: str | None = None
    ledger: EvidenceLedger | None = None
    trace: MarketTraceResult | None = None
    search_sources: Mapping[str, SourceRecord] | None = None
    research_failed: bool = False
    # P1-6a 影子完整 candidate：影子 trace/状态/错误 + 独立 token。
    shadow_trace: MarketTraceResult | None = None
    shadow_status: str = "skipped"
    shadow_error: str | None = None
    shadow_tokens: dict[str, int] = dataclass_field(default_factory=dict)
    shadow_revision_events: list[dict[str, object]] = dataclass_field(default_factory=list)
    shadow_chain_tokens: dict[str, int] = dataclass_field(default_factory=dict)
    # 任务 7 Task 4：影子全链审计与反证（默认值兼容旧构造）。
    shadow_audit: dict[str, object] = dataclass_field(default_factory=dict)
    shadow_refutation: dict[str, object] | None = None
    shadow_gap_rounds: int = 0
    shadow_sufficiency_passed: bool | None = None
    shadow_stop_check: dict[str, object] | None = None
    shadow_writer_applied: bool = False
    # 影子 candidate 独立账本（baseline ledger 深拷贝 + 影子补证），不写回 state.ledger。
    shadow_ledger: EvidenceLedger | None = None


def _stage_research_state(context: StageContext) -> _ReviewResearchState:
    """收窄 metadata 里的研究链状态（kernel 骨架刻意不依赖业务类型）。"""
    return cast(_ReviewResearchState, context.metadata["state"])


@dataclass(frozen=True)
class _ReviewStagePlan:
    """REVIEW-02：把三个 rollout 布尔解析成显式 stage 开关。

    为什么不让各 stage 直接读 ``settings``：``review_shadow_full_report`` 单独开启时
    依赖 ``review_research_shadow`` 才能产出 candidate；分散读取会让「master 开了、
    子能力静默失效」（team-integration-spec §6.2.5）。这里一次性解析，依赖显式化：
    full ⇒ research shadow；A2 完整开关（on_demand）优先于两者。
    """

    on_demand: bool
    research_shadow: bool
    shadow_full: bool
    shadow_full_chain: bool


def _review_stage_plan() -> _ReviewStagePlan:
    """解析 review 研究链的 stage 开关；默认全 false 与改造前逐字节一致。"""
    on_demand = settings.review_on_demand_search
    shadow_full = settings.review_shadow_full_report and not on_demand
    research_shadow = (
        settings.review_research_shadow or settings.review_shadow_full_report
    ) and not on_demand
    return _ReviewStagePlan(
        on_demand=on_demand,
        research_shadow=research_shadow,
        shadow_full=shadow_full,
        shadow_full_chain=settings.review_shadow_full_chain and shadow_full,
    )


class _ReviewResearchStage:
    """A2 研究阶段：多轮 ReAct + 按需搜索，产出研究小结与证据账本。

    异常不向上抛：搜索是加分项，不是产出前提，交回合成阶段降级为 base 链路。
    """

    name = "review_research"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _stage_research_state(context)
        plan = _review_stage_plan()
        # 三个 flag 都关 → 不做任何研究，合成阶段走与改造前一致的单次链路。
        if not (plan.on_demand or plan.research_shadow):
            return context

        try:
            if plan.research_shadow and not plan.on_demand:
                # 影子观察期：研究照跑，但 token 必须记到独立 meter——影子检索若计入
                # base review_generate 预算，会把正式合成长文挤出 REVIEW_TOKEN_BUDGET，
                # 让影子模式产生真实的行为变化（违背「零行为观察」前提）。
                parent_meter = current_meter()
                shadow_meter = TokenMeter(
                    name="review_shadow", budget=settings.review_shadow_token_budget
                )
                activate(shadow_meter)
                try:
                    with phase_scope("research"):
                        memo, ledger = await _run_review_research(state.llm, state.snapshot)
                finally:
                    logger.info("review_shadow_tokens", **shadow_meter.summary())
                    deactivate()
                    if parent_meter is not None:
                        activate(parent_meter)
            else:
                with phase_scope("research"):
                    memo, ledger = await _run_review_research(state.llm, state.snapshot)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "review_on_demand_research_failed",
                error=str(e),
                exc_info=True,
            )
            state.research_failed = True
            return context

        state.memo = memo
        state.ledger = ledger
        return context


class _ReviewSynthesisStage:
    """汇总裁决：按研究结果选择 base 单次链 / 研究小结+账本合成。"""

    name = "review_synthesis"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _stage_research_state(context)
        plan = _review_stage_plan()
        research_enabled = plan.on_demand or plan.research_shadow
        if state.research_failed or not research_enabled:
            with phase_scope("synthesis"):
                state.trace = await state.generate(state.messages)
            state.ledger = None
            return context

        # 影子模式（P0-RK-06）：研究照跑、账本照落，但输出必须与关闭 A2 时逐字节
        # 一致（同一 base synthesis，不拼接研究小结），用于零行为变化的观察期。
        # A2 完整开关优先：review_on_demand_search=True 时不走本分支。
        if plan.research_shadow and not plan.on_demand:
            ledger = state.ledger
            assert ledger is not None
            logger.info(
                "review_research_shadow",
                searches=len(ledger.entries),
                citable_sources=len(ledger.to_source_records()),
            )
            with phase_scope("synthesis"):
                state.trace = await state.generate(state.messages)
            return context

        ledger = state.ledger
        assert ledger is not None
        if not ledger.entries:
            logger.info("review_on_demand_search_no_search")
            if not _sufficiency_gate_enabled():
                with phase_scope("synthesis"):
                    state.trace = await state.generate(state.messages)
                state.ledger = None
                return context
            # 门控开启：即使本轮没发生检索，也要用快照证据评估充分性（可能触发定向
            # 补证）。先产出基础裁决作为门禁输入，再交给充分性阶段统一处理。
            with phase_scope("synthesis"):
                state.trace = await state.generate(state.messages)
            return context

        # 证据登记表：检索证据拿到稳定 ID（SEARCH_xx_yy），汇总裁决可**引用**它们，
        # 校验按登记表核对（模型只能选，不能造）；快照本身不被改写。
        search_sources = ledger.to_source_records()
        synthesis_messages = _build_synthesis_messages(
            state.messages,
            state.memo or "",
            ledger,
            fallback_memo="（研究阶段未产出小结）",
        )
        with phase_scope("synthesis"):
            trace = await state.generate(synthesis_messages, extra_sources=search_sources)
        state.trace = trace
        state.search_sources = search_sources
        logger.info(
            "review_on_demand_search_applied",
            searches=len(ledger.entries),
            citable_sources=len(search_sources),
            attribution_status=trace.attribution_status,
        )
        return context


def _flat_token_summary(summary: Mapping[str, object]) -> dict[str, int]:
    """把 ``TokenMeter.summary()`` 压平成 ``{prompt, completion, total}``（archive 用）。"""
    prompt = completion = 0
    phases = summary.get("phases")
    if isinstance(phases, Mapping):
        for usage in phases.values():
            if isinstance(usage, Mapping):
                input_tokens = usage.get("input")
                output_tokens = usage.get("output")
                if isinstance(input_tokens, int):
                    prompt += input_tokens
                if isinstance(output_tokens, int):
                    completion += output_tokens
    total = summary.get("total_tokens")
    total_int = total if isinstance(total, int) else prompt + completion
    return {"prompt": prompt, "completion": completion, "total": total_int}


async def _shadow_gap_supplement(
    state: _ReviewResearchState,
    candidate: MarketTraceResult,
    ledger: EvidenceLedger,
) -> tuple[MarketTraceResult, EvidenceLedger, int, bool]:
    """节点 06 影子充分性补证：仅对影子 candidate + 账本，不动 baseline/state.trace。

    与 ``_ReviewSufficiencyStage`` 复用同一套评估/补证/重裁决闭包，但作用对象是
    candidate 而不是 baseline trace，且不依赖 A2/门控开关（由 ``review_shadow_full_chain``
    门控）。异常由调用方捕获并保留补证前 candidate。
    """
    from aistock_agent.research.controller.sufficiency import SufficiencyReport
    from aistock_agent.research.gap_loop import MAX_GAP_ROUNDS, run_gap_search_loop
    from aistock_agent.research.review_sufficiency import evaluate_review_sufficiency

    snapshot_view = json.dumps(state.snapshot.research_view(), ensure_ascii=False, indent=2)

    def _evaluate(
        candidate_: MarketTraceResult, current_ledger: EvidenceLedger
    ) -> SufficiencyReport:
        return evaluate_review_sufficiency(
            candidate_,
            state.snapshot,
            extra_sources=current_ledger.to_source_records(),
        )

    async def _research_round(
        block: str, current_ledger: EvidenceLedger
    ) -> tuple[str, EvidenceLedger]:
        human = (
            "【本轮预算】最多 2 次检索，超出会被硬终止。\n\n"
            f"{block}\n\n【冻结快照事实（只读）】\n{snapshot_view}"
        )
        with phase_scope("research"):
            return await _run_review_research(
                state.llm,
                state.snapshot,
                human_content=human,
                ledger=current_ledger,
                budget=SearchBudget(max_searches=2, max_rounds=3),
            )

    async def _synthesize(
        gap_memo: str, current_ledger: EvidenceLedger
    ) -> MarketTraceResult:
        current_sources = current_ledger.to_source_records()
        current_messages = _build_synthesis_messages(
            state.messages,
            gap_memo,
            current_ledger,
            fallback_memo="（定向补证未产出小结）",
        )
        with phase_scope("synthesis"):
            return await state.generate(current_messages, extra_sources=current_sources)

    outcome = await run_gap_search_loop(
        candidate,
        ledger,
        evaluate=_evaluate,
        research_round=_research_round,
        synthesize=_synthesize,
        max_rounds=MAX_GAP_ROUNDS,
    )
    return outcome.trace, outcome.ledger, outcome.rounds, outcome.report.passed


class _ReviewShadowCandidateStage:
    """P1-6a 影子完整 candidate：用影子 memo+账本再合成一份完整 trace。

    只写 ``state.shadow_trace``，绝不写 ``state.trace``；合成/校验异常全部吞咽为
    ``status="invalid"``，不阻断 baseline（影子是观察项，不是产出前提）。
    """

    name = "review_shadow_candidate"

    def enabled(self, context: StageContext) -> bool:
        # A2 完整开启时输出已走研究汇总裁决，影子 candidate 失去对照意义（且会重复
        # 一次 LLM），故与 A2 互斥；full 隐含 research shadow（REVIEW-02）。
        plan = _review_stage_plan()
        return plan.shadow_full and not plan.on_demand

    async def run(self, context: StageContext) -> StageContext:
        state = _stage_research_state(context)
        # 无研究证据（研究失败 / 无账本 / 无小结）→ 标 insufficient，不白跑 LLM。
        if state.research_failed or state.ledger is None or state.memo is None:
            state.shadow_status = "insufficient"
            state.shadow_error = "no_research_evidence"
            return context

        # 整个 candidate 构建过程都不得把异常抛给 runner（否则会中断 baseline 后续
        # 阶段）：任何失败都收敛为 status=invalid + error_type，baseline 不受影响。
        try:
            ledger = state.ledger
            search_sources = ledger.to_source_records()
            # 复用与 baseline A2 同一套汇总裁决消息与 fallback（避免 prompt 分叉）。
            synthesis_messages = _build_synthesis_messages(
                state.messages,
                state.memo,
                ledger,
                fallback_memo="（研究阶段未产出小结）",
            )
            parent_meter = current_meter()
            meter = TokenMeter(
                name="review_shadow_full_report",
                budget=settings.review_shadow_token_budget,
            )
            activate(meter)
            try:
                candidate = await state.generate(synthesis_messages, extra_sources=search_sources)
            finally:
                state.shadow_tokens = _flat_token_summary(meter.summary())
                logger.info(
                    "review_shadow_full_report",
                    searches=len(ledger.entries),
                    citable_sources=len(search_sources),
                    **meter.summary(),
                )
                deactivate()
                if parent_meter is not None:
                    activate(parent_meter)
            if _review_stage_plan().shadow_full_chain:
                # 节点 06：影子充分性补证必须在**账本副本**上运行——EvidenceLedger.record
                # 是原地 append，直接传 baseline ledger 会污染 generation.ledger /
                # 五问 evidence_ledger / _persist_fact_ledger；shadow_ledger 独立保存，
                # 不写回 state.ledger（基线账本全程只读）。
                shadow_ledger = copy.deepcopy(ledger)
                state.shadow_ledger = shadow_ledger
                gap_parent = current_meter()
                gap_meter = TokenMeter(
                    name="review_shadow_sufficiency",
                    budget=settings.review_shadow_token_budget,
                )
                activate(gap_meter)
                gap_error: Exception | None = None
                gap_rounds = 0
                sufficiency_passed: bool | None = None
                supplemented = candidate
                supplemented_ledger = shadow_ledger
                try:
                    (
                        supplemented,
                        supplemented_ledger,
                        gap_rounds,
                        sufficiency_passed,
                    ) = await _shadow_gap_supplement(state, candidate, shadow_ledger)
                except Exception as e:  # noqa: BLE001 - 补证是加分项，不阻断影子链
                    gap_error = e
                finally:
                    gap_summary = _flat_token_summary(gap_meter.summary())
                    if gap_parent is not None:
                        activate(gap_parent)
                    else:
                        deactivate()
                if gap_error is None:
                    candidate = supplemented
                    shadow_ledger = supplemented_ledger
                    search_sources = shadow_ledger.to_source_records()
                    state.shadow_ledger = shadow_ledger
                    state.shadow_gap_rounds = gap_rounds
                    state.shadow_sufficiency_passed = sufficiency_passed
                    state.shadow_audit["gap_rounds"] = gap_rounds
                    state.shadow_audit["sufficiency_passed"] = sufficiency_passed
                else:
                    # 补证中途可能已原地追加：丢弃脏副本，重建干净影子账本副本；
                    # baseline ledger 未被触碰，异常路径也保持隔离。
                    shadow_ledger = copy.deepcopy(ledger)
                    state.shadow_ledger = shadow_ledger
                    search_sources = shadow_ledger.to_source_records()
                    state.shadow_gap_rounds = 0
                    state.shadow_sufficiency_passed = None
                    state.shadow_audit["gap_rounds"] = 0
                    state.shadow_audit["sufficiency_passed"] = None
                    state.shadow_audit["sufficiency_error"] = type(gap_error).__name__
                    logger.warning(
                        "review_shadow_sufficiency_failed",
                        error=str(gap_error),
                        exc_info=True,
                    )
                state.shadow_audit["sufficiency_tokens"] = gap_summary
                logger.info(
                    "review_shadow_sufficiency_done",
                    rounds=state.shadow_gap_rounds,
                    passed=state.shadow_sufficiency_passed,
                    tokens=gap_summary,
                )

                # 全链路影子：candidate 再跑反证/回改/协作/单写/投影；baseline 仍用
                # 全局 plan（默认全 off），用户报告逐字节不变。
                shadow_plan = _EnhancementPlan(
                    debate=True,
                    revision=True,
                    collaboration=True,
                    projection=True,
                    stop_check=settings.method_card_drive_enabled,
                    risk_override=True,
                    judgment=True,
                )
                shadow_sink: list[dict[str, object]] = []
                chain_parent = current_meter()
                chain_meter = TokenMeter(
                    name="review_shadow_full_chain",
                    budget=settings.review_shadow_token_budget,
                )
                activate(chain_meter)
                try:
                    candidate = await _enhance_trace_v4_inner(
                        candidate,
                        state.snapshot,
                        state.llm,
                        extra_sources=search_sources,
                        revision_sink=shadow_sink,
                        plan=shadow_plan,
                        audit_sink=state.shadow_audit,
                    )
                finally:
                    state.shadow_revision_events = shadow_sink
                    state.shadow_chain_tokens = _flat_token_summary(chain_meter.summary())
                    stop_payload = state.shadow_audit.get("stop_check")
                    state.shadow_stop_check = (
                        cast(dict[str, object], stop_payload)
                        if isinstance(stop_payload, dict)
                        else None
                    )
                    state.shadow_writer_applied = bool(
                        state.shadow_audit.get("writer_applied", False)
                    )
                    logger.info(
                        "review_shadow_full_chain_tokens", **chain_meter.summary()
                    )
                    deactivate()
                    if chain_parent is not None:
                        activate(chain_parent)
            state.shadow_trace = candidate
            state.shadow_status = "valid"
            return context
        except Exception as e:  # noqa: BLE001
            state.shadow_status = "invalid"
            state.shadow_error = type(e).__name__
            logger.warning(
                "review_shadow_full_report_failed",
                error=str(e),
                exc_info=True,
            )
            return context


class _ReviewSufficiencyStage:
    """P0-RK-04 充分性门：有高重要性缺口且预算未尽时，定向补证后重裁决。"""

    name = "review_sufficiency"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _stage_research_state(context)
        ledger = state.ledger
        trace = state.trace
        if not _sufficiency_gate_enabled() or ledger is None or trace is None:
            return context

        live_candidates = [
            candidate
            for candidate in trace.candidates
            if candidate.status in _LIVE_CANDIDATE_STATUSES
        ]
        gate_ready = trace.attribution_status not in {"insufficient", "not_applicable"} and bool(
            live_candidates
        )
        if not gate_ready:
            # 非因果 / 无活候选的 trace（典型：insufficient 只产出 target 为空的
            # alternative 缺口）没有可补证对象，强跑门控只会浪费两轮空检索。
            logger.info(
                "review_sufficiency_gate_skipped",
                status=trace.attribution_status,
                live_candidates=len(live_candidates),
            )
            return context

        # P0-RK-04：首次汇总裁决后跑充分性门；有高重要性缺口且预算未尽时，
        # 定向补证最多 MAX_GAP_ROUNDS 轮再重裁决。异常时保留**补证前的 trace**；
        # ledger 仅保证 append-only（补证可能已追加、是最终 trace 的超集），
        # 不阻断主链路（搜索是加分项，不是产出前提）。
        from aistock_agent.research.controller.sufficiency import SufficiencyReport
        from aistock_agent.research.gap_loop import MAX_GAP_ROUNDS, run_gap_search_loop
        from aistock_agent.research.review_sufficiency import evaluate_review_sufficiency

        # 补证轮不能只给缺口块：模型仍需冻结快照的事实上下文才能判断新证据是否
        # 真的补上缺口（只给缺口 = 让它在真空里搜）。
        snapshot_view = json.dumps(state.snapshot.research_view(), ensure_ascii=False, indent=2)

        def _evaluate(
            candidate: MarketTraceResult, current_ledger: EvidenceLedger
        ) -> SufficiencyReport:
            """确定性门禁：以快照来源 ∪ 已登记检索来源为证据集合（不新增事实源）。"""
            return evaluate_review_sufficiency(
                candidate,
                state.snapshot,
                extra_sources=current_ledger.to_source_records(),
            )

        async def _research_round(
            block: str, current_ledger: EvidenceLedger
        ) -> tuple[str, EvidenceLedger]:
            """一轮定向补证：缺口 + 冻结快照事实，复用本 run 账本，小预算硬约束。"""
            human = (
                "【本轮预算】最多 2 次检索，超出会被硬终止。\n\n"
                f"{block}\n\n【冻结快照事实（只读）】\n{snapshot_view}"
            )
            # 补证消耗的 token 记到 research 阶段（与首次研究同口径）。
            with phase_scope("research"):
                return await _run_review_research(
                    state.llm,
                    state.snapshot,
                    human_content=human,
                    ledger=current_ledger,
                    budget=SearchBudget(max_searches=2, max_rounds=3),
                )

        async def _synthesize(gap_memo: str, current_ledger: EvidenceLedger) -> MarketTraceResult:
            """带补证小结与最新账本重新裁决（schema 不变，走同一套确定性校验）。"""
            current_sources = current_ledger.to_source_records()
            current_messages = _build_synthesis_messages(
                state.messages,
                gap_memo,
                current_ledger,
                fallback_memo="（定向补证未产出小结）",
            )
            with phase_scope("synthesis"):
                return await state.generate(current_messages, extra_sources=current_sources)

        try:
            outcome = await run_gap_search_loop(
                trace,
                ledger,
                evaluate=_evaluate,
                research_round=_research_round,
                synthesize=_synthesize,
                max_rounds=MAX_GAP_ROUNDS,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("review_gap_search_failed", error=str(e), exc_info=True)
        else:
            state.trace, state.ledger = outcome.trace, outcome.ledger
            logger.info(
                "review_gap_search_done",
                rounds=outcome.rounds,
                passed=outcome.report.passed,
            )
        return context


async def _generate_trace_entry(
    llm: object,
    snapshot: MarketTraceSnapshot,
) -> _ReviewGenerationResult:
    """计量外壳：一次 run 的研究 + 裁决合并记账（北极星 §3.8 按阶段记账）。"""
    meter = TokenMeter(name="review_generate", budget=settings.review_token_budget)
    activate(meter)
    try:
        result = await _generate_trace_entry_inner(llm, snapshot)
        # 父 meter 真实采集的 baseline 用量（压平成 prompt/completion/total）；
        # 采不到时由 _flat_token_summary 给出 0，是「真实观测值」而非硬编码假数据。
        result.baseline_tokens = _flat_token_summary(meter.summary())
        return result
    finally:
        deactivate()
        logger.info("review_tokens", **meter.summary())


async def _generate_trace_entry_inner(
    llm: object,
    snapshot: MarketTraceSnapshot,
) -> _ReviewGenerationResult:
    """review 两入口共用的「生成归因结论」入口（含 A2 按需搜索分支）。

    - flag ``review_on_demand_search`` 关闭 → 与改造前完全一致：一次
      ``llm.ainvoke`` 生成完整 MarketTraceResult（零回归）；
    - flag 开启 → 先跑研究循环（边搜边分析），再造「研究小结 + 账本」让同一个
      模型在汇总裁决节点产出完整 JSON（schema 不变，复用同一套确定性校验）；
    - 影子模式 ``review_research_shadow``（P0-RK-06）→ 研究循环照跑、账本照落，
      但输出仍走与关闭 A2 时完全一致的 base synthesis（零行为变化观察期）。

    研究阶段的任何异常都不得拖垮整份报告：异常或「本轮没发生检索」时降级回
    单次链路（搜索是加分项，不是产出前提）。

    Returns:
        ``(trace, ledger)``。A2 关闭且影子模式关闭时 ledger 为 None（旧链路语义：
        无检索即无账本）；影子模式开启时研究照跑，返回本次账本供 C7 FACT 落盘与
        审计，但输出仍是 base synthesis；A2 开启但本轮零检索时返回**空
        EvidenceLedger**——门控仍需用它评估快照证据（不是 None）。
        返回账本对象而非序列化结果，是因为上层既要写 ``AgentState.evidence_ledger``，
        又要用它构造**证据登记表**（``to_source_records``）落进 artifact。
    """
    snapshot_json = snapshot.model_dump_json(indent=2)
    messages: list[BaseMessage] = [
        SystemMessage(content=_with_method_section(REVIEW_PROMPT)),
        HumanMessage(content=snapshot_json),
    ]
    card = _drive_method_card()
    # 异动闸门放行「未分类异动」时，把确定性诊断显式交给模型：现象分类虽然判
    # no_phenomenon，但当日确有异常，模型必须归因而非只复述涨跌幅（11-05 事故）。
    anomaly = _anomaly_gate_assessment(snapshot)
    if anomaly is not None:
        messages.append(HumanMessage(content=_unclassified_anomaly_instruction(anomaly)))

    async def _generate(
        messages_: Sequence[object],
        *,
        extra_sources: Mapping[str, SourceRecord] | None = None,
    ) -> MarketTraceResult:
        """调用生成+校验；flag 关闭时保持旧调用形态（不传 card，替身零改动）。"""
        if card is not None:
            return await _generate_validated_trace(
                llm, messages_, snapshot, extra_sources=extra_sources, card=card
            )
        if extra_sources is not None:
            return await _generate_validated_trace(
                llm, messages_, snapshot, extra_sources=extra_sources
            )
        return await _generate_validated_trace(llm, messages_, snapshot)

    state = _ReviewResearchState(
        llm=llm,
        snapshot=snapshot,
        messages=messages,
        generate=_generate,
    )
    context = StageContext(
        run_id=snapshot.snapshot_id,
        profile="review",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        snapshot_id=snapshot.snapshot_id,
        metadata={"state": state},
    )
    # REVIEW-02：完整 candidate 报告依赖影子研究；stage plan 已把依赖显式化，
    # 这里只留一条结构化日志，便于灰度时确认「full-only」配置按预期生效。
    if settings.review_shadow_full_report and not settings.review_research_shadow:
        logger.info("review_shadow_full_implies_research_shadow")
    stages: list[Stage] = [
        _ReviewResearchStage(),
        _ReviewSynthesisStage(),
        _ReviewShadowCandidateStage(),
        _ReviewSufficiencyStage(),
    ]
    context = await run_profile(stages, context)
    final_state = _stage_research_state(context)
    assert final_state.trace is not None
    if anomaly is not None:
        # 诊断同时写进 unresolved_questions：即使模型未自觉提及，报告也能留下
        # 「这是未分类异动」的确定性痕迹（不依赖 LLM 是否照做）。
        question = _unclassified_anomaly_question(anomaly)
        if question not in final_state.trace.unresolved_questions:
            final_state.trace.unresolved_questions.append(question)
    if _review_stage_plan().shadow_full_chain:
        # 节点 07：主链 trace 上跑一次独立反证（与五问投影对象一致，避免页面反证
        # 对不上主判断）。best-effort：异常只 warning，不影响主链与五问落库。
        try:
            refutation = await refute_review(
                final_state.trace,
                snapshot,
                llm=final_state.llm,
                extra_sources=(
                    final_state.ledger.to_source_records()
                    if final_state.ledger is not None
                    else None
                ),
            )
            final_state.shadow_refutation = refutation.model_dump(mode="json")
            final_state.shadow_audit["refutation_overall"] = refutation.overall_verdict
        except Exception as e:  # noqa: BLE001 - 反证是附加链路，失败不阻塞
            logger.warning(
                "review_shadow_refutation_failed",
                error=str(e),
                exc_info=True,
            )
    return _ReviewGenerationResult(
        trace=final_state.trace,
        ledger=final_state.ledger,
        shadow_trace=final_state.shadow_trace,
        shadow_status=final_state.shadow_status,
        shadow_error=final_state.shadow_error,
        shadow_tokens=final_state.shadow_tokens,
        shadow_revision_events=final_state.shadow_revision_events,
        shadow_chain_tokens=final_state.shadow_chain_tokens,
        shadow_audit=final_state.shadow_audit,
        shadow_refutation=final_state.shadow_refutation,
        shadow_gap_rounds=final_state.shadow_gap_rounds,
        shadow_sufficiency_passed=final_state.shadow_sufficiency_passed,
        shadow_stop_check=final_state.shadow_stop_check,
        shadow_writer_applied=final_state.shadow_writer_applied,
        shadow_ledger=final_state.shadow_ledger,
    )


def _persist_fact_ledger(
    ledger: EvidenceLedger | None,
    *,
    report_date: str,
    as_of: datetime,
) -> int:
    """C7/C9：run 结束时把 A2 证据账本落到长期事实账本。

    附加动作：flag 关闭 / 无账本 / 任何异常都返回 0，不阻断主链路。
    """
    if not settings.review_fact_ledger_enabled or ledger is None:
        return 0
    try:
        facts = facts_from_evidence_ledger(
            ledger.to_state(),
            as_of=as_of,
            fresh_hours=settings.fact_quality_fresh_hours,
            stale_hours=settings.fact_quality_stale_hours,
        )
        written = archive_fact_entries(
            [fact.model_dump(mode="json") for fact in facts],
            report_date=report_date,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "review_fact_ledger_persist_failed",
            report_date=report_date,
            error=str(e),
        )
        return 0
    logger.info(
        "review_fact_ledger_persisted",
        report_date=report_date,
        facts=len(facts),
        written=written,
    )
    return written


#: 置信度数值rank（archive comparison.confidence_delta 用；确定性、零 LLM）。
_CONFIDENCE_RANK: dict[str, float] = {"high": 1.0, "medium": 0.5, "low": 0.0}

#: 影子 candidate 状态 → 信封允许的状态（skipped 不归档，故不在表内）。
_SHADOW_STATUS: dict[str, Literal["valid", "invalid", "insufficient"]] = {
    "valid": "valid",
    "invalid": "invalid",
    "insufficient": "insufficient",
}


def _shadow_evidence_rows(
    sources: Mapping[str, SourceRecord] | None,
) -> list[dict[str, object]]:
    """把检索证据登记表转成 archive 的证据表行（source_id/title/url/...）。"""
    if not sources:
        return []
    rows: list[dict[str, object]] = []
    for source_id, record in sources.items():
        rows.append(
            {
                "source_id": source_id,
                "title": record.title,
                "url": record.url,
                "captured_at": record.captured_at.isoformat(),
                "quality": record.quality,
                "used_in": "candidate",
            }
        )
    return rows


def _shadow_comparison(
    baseline: MarketTraceResult,
    candidate: MarketTraceResult | None,
) -> dict[str, object]:
    """baseline vs candidate 的确定性差异摘要（主因/状态/置信度/证据数）。

    candidate 缺失（invalid/insufficient）时**不可比**：三处差异写 null 而不是
    False/0.0，避免把「没有候选」误读成「候选与基线不同」。
    """
    if candidate is None:
        return {
            "comparable": False,
            "primary_cause_same": None,
            "status_same": None,
            "confidence_delta": None,
            "candidate_evidence_count": 0,
        }
    evidence_ids: set[str] = set()
    for item in candidate.candidates:
        evidence_ids.update(item.supporting_evidence_ids)
        evidence_ids.update(item.counter_evidence_ids)
    return {
        "comparable": True,
        "primary_cause_same": baseline.primary_chain_id == candidate.primary_chain_id,
        "status_same": baseline.attribution_status == candidate.attribution_status,
        "confidence_delta": _CONFIDENCE_RANK.get(candidate.confidence, 0.0)
        - _CONFIDENCE_RANK.get(baseline.confidence, 0.0),
        "candidate_evidence_count": len(evidence_ids),
    }


def _archive_review_shadow(
    generation: _ReviewGenerationResult,
    *,
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    baseline_markdown: str,
    report_date: str,
    search_sources: Mapping[str, SourceRecord] | None,
) -> None:
    """把 baseline + 影子 candidate 成对写入 RunArchive（附加动作，永不阻断）。

    只在 ``review_shadow_full_report`` 开启且 candidate 非 skipped 时落盘；任何
    异常都记 ``review_shadow_full_report_archive_failed`` 并返回，不影响用户报告。
    """
    if not settings.review_shadow_full_report:
        return
    if generation.shadow_status == "skipped":
        return
    try:
        # 全链路影子补证后的 candidate 证据表来自隔离副本 shadow_ledger；
        # 无该字段（旧路径）时沿用旧回退：search_sources → generation.ledger。
        resolved_sources = search_sources
        if generation.shadow_ledger is not None:
            resolved_sources = generation.shadow_ledger.to_source_records()
        elif not resolved_sources and generation.ledger is not None:
            resolved_sources = generation.ledger.to_source_records()

        candidate_markdown = ""
        candidate_trace_dump: dict[str, object] = {}
        if generation.shadow_trace is not None:
            candidate_markdown = render_market_trace_markdown(
                generation.shadow_trace, snapshot, extra_sources=resolved_sources
            )
            candidate_trace_dump = generation.shadow_trace.model_dump(mode="json")

        digest = hashlib.sha1((baseline_markdown + candidate_markdown).encode("utf-8")).hexdigest()[
            :8
        ]
        run_id = f"review:{report_date}:{digest}"
        # 真实指标：baseline 来自父 meter，shadow 来自影子 meter；采不到就是 null，
        # 绝不写 0 冒充（否则离线对比会把「未知」当成「零成本」）。
        baseline_token_payload = generation.baseline_tokens
        shadow_token_payload = generation.shadow_tokens or None
        as_of = snapshot.captured_at.isoformat()
        evidence_rows = _shadow_evidence_rows(resolved_sources)
        comparison = _shadow_comparison(trace, generation.shadow_trace)
        comparison["candidate_revision_count"] = len(generation.shadow_revision_events)
        # 信封外层强约束（extra=forbid），role/snapshot_id/flags 没有独立槽位；
        # 作为运行上下文暂存在 comparison.run_context，保证审计信息不丢。
        comparison["run_context"] = {
            "role": "shadow",
            "snapshot_id": snapshot.snapshot_id,
            "data_cutoff": as_of,
            "flags": {
                "review_research_shadow": settings.review_research_shadow,
                "review_shadow_full_report": settings.review_shadow_full_report,
                "review_shadow_full_chain": settings.review_shadow_full_chain,
                "review_on_demand_search": settings.review_on_demand_search,
                "review_v4_enhancement": settings.review_v4_enhancement,
            },
        }
        envelope = ShadowComparisonEnvelope(
            feature_id="review",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="review",
            as_of=as_of,
            baseline=ShadowSide(
                variant="legacy_review",
                content_type="markdown",
                content={
                    "markdown": baseline_markdown,
                    "trace": trace.model_dump(mode="json"),
                },
            ),
            candidate=ShadowSide(
                variant="review_shadow_full",
                content_type="markdown",
                content={
                    "markdown": candidate_markdown,
                    "trace": candidate_trace_dump or None,
                    "evidence_ledger": evidence_rows,
                    "revision_events": generation.shadow_revision_events,
                    "enhance_tokens": generation.shadow_chain_tokens or None,
                    # 任务 7 Task 4：节点 06/07/11 审计字段（缺失写 None/0，不伪造）。
                    "refutation": generation.shadow_refutation,
                    "stop_check": generation.shadow_audit.get("stop_check"),
                    "gap_rounds": generation.shadow_gap_rounds,
                    "sufficiency_passed": generation.shadow_sufficiency_passed,
                    "writer_applied": generation.shadow_writer_applied,
                    "shadow_audit": dict(generation.shadow_audit),
                },
                status=_SHADOW_STATUS.get(generation.shadow_status),
            ),
            token={
                "baseline": baseline_token_payload,
                "shadow": shadow_token_payload,
            },
            timings={},
            evidence_count=len(evidence_rows),
            comparison=comparison,
        )
        payload = envelope.model_dump(mode="json")
        path = write_run_archive(
            profile="review",
            run_id=run_id,
            report_date=report_date,
            payload=payload,
        )
        logger.info("review_shadow_full_report_archived", path=str(path))
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "review_shadow_full_report_archive_failed",
            report_date=report_date,
            error=str(e),
            exc_info=True,
        )


async def _maybe_collaborate(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> MarketTraceResult:
    """P3 分档位协作：debate_gate 之后按「冲突 + 影响度」确定性升档（默认低档）。

    - 档位 0/1：不协作（轻量 / 单人+反证），直接返回原 trace。
    - 档位 2：竞争假设接近（conflict_score >= 阈值）→ spawn 1-2 并行 analyst 独立判断
      → 单写收敛。
    - 档位 3：高影响（impact=high）+ 高置信（confidence=high）→ 红队挑战。

    仅 feature flag ``review_collaboration_enabled`` 开启时生效；失败降级返回原 trace
    （协作是加分项，不阻断主链路）。
    """
    conflict = compute_conflict_score(trace)
    impact = compute_impact(snapshot)
    tier = route_collaboration(
        "review",
        conflict_score=conflict,
        impact=impact,
        depth=True,
        confidence=trace.confidence,
        conflict_threshold=settings.review_collaboration_conflict_threshold,
    )
    if tier < 2:
        return trace
    logger.info(
        "review_collaboration_escalated",
        tier=tier,
        conflict=conflict,
        impact=impact,
    )
    try:
        return await run_collaboration(trace, snapshot, llm, tier=tier, model=llm)
    except Exception as e:  # noqa: BLE001
        logger.warning("review_collaboration_failed", error=str(e))
        return trace


@dataclass(frozen=True)
class _EnhancementPlan:
    """把一组独立子 flag 解析成节点开关（P0-RK-02）。"""

    debate: bool
    revision: bool
    collaboration: bool
    projection: bool
    stop_check: bool
    risk_override: bool
    judgment: bool


def _enhancement_plan() -> _EnhancementPlan | None:
    """把一组独立子 flag 解析成节点开关；全关返回 None。

    为什么不再用 review_v4_enhancement 单闸：子 flag 写在 inner 里，
    外层只看 master，会导致「打开 A1/P3/C13 但没有任何效果」的静默失效。
    """
    master = settings.review_v4_enhancement
    revision = settings.review_local_revision
    collaboration = settings.review_collaboration_enabled
    projection = settings.projection_layer_enabled
    stop_check = settings.method_card_drive_enabled
    if not (master or revision or collaboration or projection or stop_check):
        return None
    return _EnhancementPlan(
        debate=master,
        revision=revision,
        collaboration=collaboration,
        projection=projection,
        stop_check=stop_check,
        # 纯投影只负责长文叙事，不改判断：risk_override 会降置信，必须留给 master。
        risk_override=master,
        judgment=master or projection,
    )


# ============================================================================
# 增强链 Stage（P1-1b）：把原 _enhance_trace_v4_inner 的巨型函数拆成可编排阶段
# ============================================================================

# StageContext.metadata 是 ``dict[str, object]``（内核骨架刻意不依赖业务类型），
# 这里集中做一次收窄，避免每个 Stage 重复手写 cast。


def _stage_trace(context: StageContext) -> MarketTraceResult:
    return cast(MarketTraceResult, context.metadata["trace"])


def _stage_snapshot(context: StageContext) -> MarketTraceSnapshot:
    return cast(MarketTraceSnapshot, context.metadata["snapshot"])


def _stage_extra_sources(context: StageContext) -> Mapping[str, SourceRecord] | None:
    return cast(Mapping[str, SourceRecord] | None, context.metadata["extra_sources"])


def _stage_card(context: StageContext) -> dict[str, object] | None:
    return cast(dict[str, object] | None, context.metadata["card"])


def _stage_revision_sink(context: StageContext) -> list[dict[str, object]] | None:
    return cast(list[dict[str, object]] | None, context.metadata["revision_sink"])


def _stage_audit_sink(context: StageContext) -> dict[str, object] | None:
    """影子全链审计出口（节点 11/10）：可选；baseline 增强调用时为 None。"""
    raw = context.metadata.get("audit_sink")
    return cast(dict[str, object], raw) if isinstance(raw, dict) else None


class _ReviewDebateStage:
    """反证门：按方法卡/检索登记表的有无选择调用形态（与拆分前完全一致）。"""

    name = "debate"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.debate

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        llm = context.metadata["llm"]
        extra_sources = _stage_extra_sources(context)
        card = _stage_card(context)
        # 没有检索登记表时保持旧调用形态（既有 monkeypatch/替身零改动）
        if card is not None:
            trace = await debate_gate(trace, snapshot, llm, extra_sources=extra_sources, card=card)
        elif extra_sources:
            trace = await debate_gate(trace, snapshot, llm, extra_sources=extra_sources)
        else:
            trace = await debate_gate(trace, snapshot, llm)
        context.metadata["trace"] = trace
        return context


class _ReviewRevisionStage:
    """A1 局部回改：反证发现矛盾 → 只改受影响候选 → 重跑校验。

    回改是加分项，自身异常不阻断裁决（否则整份增强会因一次改口失败而丢失）。
    """

    name = "revision"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.revision

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        llm = context.metadata["llm"]
        extra_sources = _stage_extra_sources(context)
        card = _stage_card(context)
        revision_sink = _stage_revision_sink(context)
        try:
            # B2：回改前对当前快照/账本缺失的证据做跨期 FACT 回查
            # （PIT 过滤在 helper 内；回查失败也只影响本次回改，不阻断主链）
            cross_period = _cross_period_fact_sources(
                trace,
                snapshot,
                {**snapshot.sources, **(extra_sources or {})},
            )
            if cross_period:
                extra_sources = {**(extra_sources or {}), **cross_period}
            outcome = await apply_local_revision(
                trace,
                snapshot,
                run_id=snapshot.snapshot_id,
                extra_sources=extra_sources,
                max_run_revisions=settings.review_local_revision_max_per_run,
                # 回改后的校验同样按方法卡声明执行（回改不能绕过硬约束）
                validate=(
                    partial(validate_trace_against_snapshot, card=card)
                    if card is not None
                    else validate_trace_against_snapshot
                ),
                llm=llm,  # 下游 claim 定点重写
            )
            trace = outcome.trace
            if revision_sink is not None:
                revision_sink.extend(outcome.state)
            logger.info(
                "review_local_revision_done",
                applied=len(outcome.events),
                rolled_back=outcome.rollback_count,
                skipped=outcome.skipped_by_budget,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("review_local_revision_failed", error=str(e), exc_info=True)
        context.metadata["trace"] = trace
        return context


class _ReviewCollaborationStage:
    """P3 分档位协作：debate_gate 之后按「冲突 + 影响度」确定性升档。"""

    name = "collaboration"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.collaboration

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        llm = context.metadata["llm"]
        context.metadata["trace"] = await _maybe_collaborate(trace, snapshot, llm)
        return context


class _ReviewWriterStage:
    """单写者裁决：投影层（master 裁决）或 judgment_writer，二选一。"""

    name = "writer"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.judgment

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        llm = context.metadata["llm"]
        if self._plan.projection:
            # 只有 master（plan.debate）才允许投影层裁决；projection-only
            # 必须保持叙事模式，否则关闭 enhancement 时投影层会改写判断。
            projector = cast(
                TraceProjector,
                get_projector("long_form", llm=llm, adjudicate=self._plan.debate),
            )
            trace = await projector.apply(build_projection_source(trace, snapshot))
        else:
            trace = await judgment_writer(trace, snapshot, llm)
        context.metadata["trace"] = trace
        audit_sink = _stage_audit_sink(context)
        if audit_sink is not None:
            # 单写者成功写完才标记（节点 10 留痕；不改变单写者约束本身）
            audit_sink["writer_applied"] = True
        return context


class _ReviewStopCheckStage:
    """B6 stop_conditions 确定性检查（禁 LLM）：只产报告/告警，不改写 trace。

    裁决只由单写者 judgment_writer 写，故本阶段不替换 trace。
    """

    name = "stop_check"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.stop_check and _stage_card(context) is not None

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        report = stop_check(
            trace,
            snapshot,
            card=_stage_card(context),
            extra_sources=_stage_extra_sources(context),
        )
        # 节点 11：结构化留痕供调用方/审计读取（仍只报不改、裁决仍归单写者）。
        context.metadata["stop_check_report"] = report
        audit_sink = _stage_audit_sink(context)
        if audit_sink is not None:
            audit_sink["stop_check"] = _stop_check_report_payload(report)
        return context


class _ReviewRiskStage:
    """裁决后保守风险覆盖（只降置信，不抬高）。"""

    name = "risk"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return self._plan.risk_override

    async def run(self, context: StageContext) -> StageContext:
        context.metadata["trace"] = risk_override(_stage_trace(context))
        return context


class _ReviewValidateStage:
    """尾部确定性校验：增强链路任何环节产出语义非法的 trace 都不能逃出去。"""

    name = "validate"

    def __init__(self, plan: _EnhancementPlan) -> None:
        self._plan = plan

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        trace = _stage_trace(context)
        snapshot = _stage_snapshot(context)
        validate_trace_against_snapshot(
            trace,
            snapshot,
            extra_sources=_stage_extra_sources(context),
            card=_stage_card(context),
        )
        return context


async def _enhance_trace_v4(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    revision_sink: list[dict[str, object]] | None = None,
    plan: _EnhancementPlan | None = None,
    audit_sink: dict[str, object] | None = None,
) -> MarketTraceResult:
    """计量外壳：反证 / 回改 / 协作 / 裁决各阶段的用量单独记账（北极星 §3.8）。"""
    meter = TokenMeter(name="review_enhance", budget=settings.review_token_budget)
    activate(meter)
    try:
        with meter.phase("enhance"):
            return await _enhance_trace_v4_inner(
                trace,
                snapshot,
                llm,
                extra_sources=extra_sources,
                revision_sink=revision_sink,
                plan=plan,
                audit_sink=audit_sink,
            )
    finally:
        deactivate()
        logger.info("review_tokens", **meter.summary())


async def _enhance_with_context(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    extra_sources: Mapping[str, SourceRecord] | None,
    revision_sink: list[dict[str, object]] | None,
) -> MarketTraceResult:
    """两个入口共用的增强调用：强制带上检索证据与回改留痕。"""
    return await _enhance_trace_v4(
        trace,
        snapshot,
        llm,
        extra_sources=extra_sources,
        revision_sink=revision_sink,
    )


async def _enhance_trace_v4_inner(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    revision_sink: list[dict[str, object]] | None = None,
    plan: _EnhancementPlan | None = None,
    audit_sink: dict[str, object] | None = None,
) -> MarketTraceResult:
    """研究内核增强：debate_gate（反证）→[A1 局部回改]→ 协作 → judgment_writer（单写者）。

    - debate_gate 之后按冲突+影响度确定性升档（档位 2/3 才 spawn 并行 analyst）。
    - A1：``review_local_revision`` 开启时，在反证与裁决之间插入局部回改——
      反证发现矛盾 → 只改受影响的候选（陈述/状态/选链/置信）→ 重跑校验。
      回改是加分项，自身异常不阻断裁决（否则整份增强会因一次改口失败而丢失）。
    - B6：``method_card_drive_enabled`` 开启时，裁决后按方法卡 ``stop_conditions``
      做确定性检查（禁 LLM），失败只告警/给降级提示，不改写 trace。
    - 失败降级返回原 trace；增强后重新跑确定性校验，防止破坏 schema 语义。

    Args:
        extra_sources: 检索证据登记表（A2）——回改与校验都要能解析 SEARCH_* 引用。
        revision_sink: 留痕出口：回改的 RevisionEvent + RevisionDecision 追加到这里，
            由调用方写进 AgentState / artifact（默认 None 表示不需要留痕）。
        audit_sink: 影子全链审计出口（节点 11/10）：stop_check 报告与 writer_applied
            写入这里；默认 None 表示不采集（旧调用零改动）。
    """
    plan = plan or _enhancement_plan()
    if plan is None:
        return trace
    # 安全网：增强链路任何环节产出语义非法的 trace，都不能让它逃出本函数。
    # 校验失败时回滚到进入增强前的深拷贝；非校验异常保留旧的「返回当前 trace」语义。
    original_trace = trace.model_copy(deep=True)
    # card 加载与上下文构建都在 try 内：拆分前 _drive_method_card() 就在 try 里，
    # 它若抛错必须走同一套 ValueError/Exception 兜底，而不是逃出本函数。
    context: StageContext | None = None
    try:
        card = _drive_method_card()
        context = StageContext(
            run_id=snapshot.snapshot_id,
            profile="review",
            as_of=snapshot.captured_at,
            data_cutoff=snapshot.captured_at,
            snapshot_id=snapshot.snapshot_id,
            metadata={
                "trace": trace,
                "snapshot": snapshot,
                "llm": llm,
                "card": card,
                "extra_sources": extra_sources,
                "revision_sink": revision_sink,
                "audit_sink": audit_sink,
            },
        )
        stages: list[Stage] = [
            _ReviewDebateStage(plan),
            _ReviewRevisionStage(plan),
            _ReviewCollaborationStage(plan),
            _ReviewWriterStage(plan),
            _ReviewStopCheckStage(plan),
            _ReviewRiskStage(plan),
            _ReviewValidateStage(plan),
        ]
        context = await run_profile(stages, context)
    except ValueError as e:
        logger.warning("review_v4_enhancement_validation_failed", error=str(e))
        # 回滚后原 trace 是唯一可信状态：回滚前追加的反证/回改留痕不能再对外
        # 报告为「已发生的修改」，否则 artifact 与 trace 会互相矛盾。
        if revision_sink is not None:
            revision_sink.clear()
        if audit_sink is not None:
            # 回滚后 stop_check/writer 的留痕不再代表最终 trace，必须清掉。
            audit_sink.pop("stop_check", None)
            audit_sink.pop("writer_applied", None)
            audit_sink["enhancement_rolled_back"] = True
        return original_trace
    except Exception as e:  # noqa: BLE001
        logger.warning("review_v4_enhancement_failed", error=str(e))
    if context is None:
        # card 加载失败：上下文尚未建立，当前 trace 仍是输入 trace。
        return trace
    return _stage_trace(context)


# ============================================================================
# LLM 输出字段名归一化 — prompt 强化的兜底
# ============================================================================

# LLM 常见错误字段名 → schema 正确字段名
_SECTOR_HIT_FIELD_MAP: dict[str, str] = {
    "predicted_direction": "morning_direction",
    "expected_direction": "morning_direction",
}

_EVENT_HIT_FIELD_MAP: dict[str, str] = {
    "event": "event_title",
    "title": "event_title",
    "predicted_direction": "morning_direction",
    "expected_direction": "morning_direction",
    "verification": "result",
    "actual_effect": "actual_impact",
    "impact": "actual_impact",
}

# 需要删除的多余字段
_FIELDS_TO_REMOVE: set[str] = {"evidence_ids"}

# 合法方向值
_DIRECTION_VALUES: set[str] = {"bullish", "bearish", "neutral"}
# SectorHit result 合法值
_SECTOR_RESULT_VALUES: set[str] = {"hit", "miss"}

# 相反方向映射（用于从 result=miss 推断 actual_direction）
_OPPOSITE_DIRECTION: dict[str, str] = {
    "bullish": "bearish",
    "bearish": "bullish",
    "neutral": "neutral",
}

# EventHit.result 合法值（LLM 常把 PredictionValidation.status 的合法值如
# partial 填进来，越界取值须归一化，防整份报告降级，2026-08-18 线上事故）
_EVENT_RESULT_VALUES: set[str] = {"hit", "miss", "unverifiable"}


def _normalize_sector_hit(hit: dict[str, object]) -> dict[str, object]:
    """归一化单个 SectorHit 字段名。"""
    nh = dict(hit)
    # 删除多余字段
    for f in _FIELDS_TO_REMOVE:
        nh.pop(f, None)
    # 字段名映射
    for wrong, correct in _SECTOR_HIT_FIELD_MAP.items():
        if wrong in nh:
            if correct not in nh:
                nh[correct] = nh[wrong]
            nh.pop(wrong)
    # 修正 actual_direction 被填入 result 值的情况（LLM 常犯错误）
    actual = nh.get("actual_direction")
    if actual and actual not in _DIRECTION_VALUES:
        # actual_direction 被填成了 hit/miss，移动到 result
        if actual in _SECTOR_RESULT_VALUES and "result" not in nh:
            nh["result"] = actual
        nh.pop("actual_direction", None)
    # 如果 actual_direction 缺失但有 result，从 morning_direction + result 推断
    if "result" in nh and "actual_direction" not in nh:
        morning_val = nh.get("morning_direction", "neutral")
        morning = morning_val if isinstance(morning_val, str) else "neutral"
        if nh["result"] == "hit":
            nh["actual_direction"] = morning
        elif nh["result"] == "miss":
            nh["actual_direction"] = _OPPOSITE_DIRECTION.get(morning, "neutral")
        else:
            nh["actual_direction"] = "neutral"
    # 确保 deviation_note 存在
    nh.setdefault("deviation_note", "")
    return nh


def _normalize_event_hit(evt: dict[str, object]) -> dict[str, object]:
    """归一化单个 EventHit 字段名。"""
    ne = dict(evt)
    # 删除多余字段
    for f in _FIELDS_TO_REMOVE:
        ne.pop(f, None)
    # 字段名映射
    for wrong, correct in _EVENT_HIT_FIELD_MAP.items():
        if wrong in ne:
            if correct not in ne:
                ne[correct] = ne[wrong]
            ne.pop(wrong)
    # 确保 actual_impact 存在
    ne.setdefault("actual_impact", "")
    # 确保 note 存在
    ne.setdefault("note", "")
    # 值归一化：LLM 常把 status 的合法值（如 partial）填进 EventHit.result，
    # 越界取值兜底为 unverifiable（防 literal 校验失败拖垮整份报告，2026-08-18）
    if ne.get("result") not in _EVENT_RESULT_VALUES:
        ne["result"] = "unverifiable"
    return ne


def _normalize_prediction_validation(raw_pv: dict[str, object]) -> dict[str, object]:
    """归一化 LLM 输出的 prediction_validation 字段名和值。

    LLM 经常用 predicted_direction/event/verification 等字段名，
    而非 schema 要求的 morning_direction/event_title/result。
    此函数在 model_validate 前做字段名映射，作为 prompt 强化的兜底。
    """
    pv = dict(raw_pv)

    # 归一化 sector_hits
    raw_hits = pv.get("sector_hits", [])
    if isinstance(raw_hits, list):
        pv["sector_hits"] = [_normalize_sector_hit(h) for h in raw_hits if isinstance(h, dict)]

    # 归一化 event_hits
    raw_events = pv.get("event_hits", [])
    if isinstance(raw_events, list):
        pv["event_hits"] = [_normalize_event_hit(e) for e in raw_events if isinstance(e, dict)]

    return pv


#: 任务 7：五问 key 的合法集合（与 review_adapter.FIVE_QUESTIONS 保持同一词表）。
_FIVE_QUESTION_KEYS: frozenset[str] = frozenset(
    {"world_change", "transmission", "expectation", "pricing", "regime_break"}
)


def _normalize_transmission_assessment(value: object) -> dict[str, object] | None:
    """校验并归一化 LLM 输出的 ``transmission_assessment``。

    返回 None 表示该字段类型不合法，调用方应整组丢弃（不阻断主解析）。
    ``self_assessed`` 必须严格 bool（不接受字符串/数字），chain 必须是非空 str 列表。
    """
    if not isinstance(value, dict):
        logger.warning(
            "review_llm_transmission_assessment_dropped", reason="not_object"
        )
        return None
    self_assessed = value.get("self_assessed", False)
    if not isinstance(self_assessed, bool):
        logger.warning(
            "review_llm_transmission_assessment_dropped",
            reason="invalid_self_assessed",
        )
        return None
    raw_chain = value.get("chain", [])
    if raw_chain is None:
        raw_chain = []
    if not isinstance(raw_chain, list) or any(
        not isinstance(item, str) for item in raw_chain
    ):
        logger.warning(
            "review_llm_transmission_assessment_dropped", reason="invalid_chain"
        )
        return None
    chain = [item.strip() for item in raw_chain if item.strip()]
    return {"self_assessed": self_assessed, "chain": chain}


def _normalize_pricing_statements(value: object) -> dict[str, str] | None:
    """校验并归一化 LLM 输出的 ``pricing_statements``（三句必填 + 禁精确百分比）。

    任意一句缺失/为空，或命中 V19 精确百分比（如"已反映 70%"）→ 整组丢弃，
    由 review_adapter 的确定性 fallback 补齐非空三句。
    """
    if not isinstance(value, dict):
        logger.warning("review_llm_pricing_statements_dropped", reason="not_object")
        return None
    sentences: dict[str, str] = {}
    for field_name in ("priced_in", "not_priced_in", "repricing_trigger"):
        raw = value.get(field_name)
        if not isinstance(raw, str) or not raw.strip():
            logger.warning(
                "review_llm_pricing_statements_dropped",
                reason="missing_or_invalid_sentence",
                field=field_name,
            )
            return None
        text = raw.strip()
        if contains_precise_pricing_percentage(text):
            logger.warning(
                "review_llm_pricing_statements_dropped",
                reason="precise_percentage",
                field=field_name,
            )
            return None
        sentences[field_name] = text
    return sentences


def _normalize_question_conflicts(value: object) -> list[dict[str, object]]:
    """校验并过滤 LLM 输出的 ``question_conflicts``（非法条目逐条丢弃）。"""
    if value is None:
        return []
    if not isinstance(value, list):
        logger.warning("review_llm_question_conflicts_dropped", reason="not_list")
        return []
    result: list[dict[str, object]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            logger.warning(
                "review_llm_question_conflict_dropped", index=index, reason="not_object"
            )
            continue
        kind = item.get("kind")
        resolution = item.get("resolution")
        parties_raw = item.get("parties")
        reason = item.get("reason", "")
        if not isinstance(kind, str) or not kind.strip():
            logger.warning(
                "review_llm_question_conflict_dropped", index=index, reason="empty_kind"
            )
            continue
        if not isinstance(resolution, str) or not resolution.strip():
            logger.warning(
                "review_llm_question_conflict_dropped",
                index=index,
                reason="empty_resolution",
            )
            continue
        if not isinstance(parties_raw, list) or not parties_raw:
            logger.warning(
                "review_llm_question_conflict_dropped", index=index, reason="invalid_parties"
            )
            continue
        parties: list[str] = []
        parties_valid = True
        for party in parties_raw:
            if not isinstance(party, str) or party.strip() not in _FIVE_QUESTION_KEYS:
                parties_valid = False
                break
            parties.append(party.strip())
        if not parties_valid:
            logger.warning(
                "review_llm_question_conflict_dropped", index=index, reason="invalid_parties"
            )
            continue
        reason_text = reason.strip() if isinstance(reason, str) else ""
        result.append(
            {
                "kind": kind.strip(),
                "parties": parties,
                "resolution": resolution.strip(),
                "reason": reason_text,
            }
        )
    return result


def _normalize_llm_trace_json(raw_json: str) -> str:
    """解析 LLM 输出的 JSON，归一化字段名与归因形态后返回。

    如果解析失败或无 prediction_validation，原样返回。
    除字段名归一化外，还兜底修正 hypothesis 归因的非法形态：
    - attribution_status="hypothesis" 时强制清空 primary_chain_id
      （hypothesis 表示证据不足、未确认主因，禁止选择主链）
    - hypothesis 时把 supported 候选降为 weak
      （hypothesis 只允许 weak 备选；LLM 可能在证据未闭环时误标 supported）
    否则 LLM 输出自相矛盾会被 validate_trace_against_snapshot 拒绝，
    导致整份报告降级为"生成暂时不可用"。

    任务 7：同时解析/清洗五问加性字段（transmission_assessment /
    pricing_statements / question_conflicts），非法字段整组或逐条丢弃并 warning，
    不阻断主 JSON 解析（由 review_adapter 确定性 fallback 补齐）。
    """
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return raw_json

    if not isinstance(data, dict):
        return raw_json

    pv = data.get("prediction_validation")
    if isinstance(pv, dict) and pv.get("status") != "no_forecast":
        data["prediction_validation"] = _normalize_prediction_validation(pv)

    if "transmission_assessment" in data:
        normalized_assessment = _normalize_transmission_assessment(
            data["transmission_assessment"]
        )
        if normalized_assessment is None:
            data.pop("transmission_assessment", None)
        else:
            data["transmission_assessment"] = normalized_assessment

    if "pricing_statements" in data:
        normalized_pricing = _normalize_pricing_statements(data["pricing_statements"])
        if normalized_pricing is None:
            data.pop("pricing_statements", None)
        else:
            data["pricing_statements"] = normalized_pricing

    if "question_conflicts" in data:
        data["question_conflicts"] = _normalize_question_conflicts(
            data["question_conflicts"]
        )

    if data.get("attribution_status") == "hypothesis":
        if data.get("primary_chain_id") is not None:
            data["primary_chain_id"] = None
        candidates = data.get("candidates")
        if isinstance(candidates, list):
            for candidate in candidates:
                if isinstance(candidate, dict) and candidate.get("status") == "supported":
                    candidate["status"] = "weak"

    return json.dumps(data, ensure_ascii=False)


# ============================================================================
# 跨对象校验 — 在 model_validate_json 之后做结构性检查
# ============================================================================


def validate_selected_chain_ids(trace: MarketTraceResult) -> None:
    """检查 primary_chain_id / alternative_chain_id 指向的候选存在且 status 符合要求。

    - 存在 supported 候选时，primary_chain_id 必须指向其中之一，不得为 null
    - 无 supported 候选时（全部 insufficient/rejected），primary_chain_id 必须为 null
    - alternative_chain_id 必须指向不同的 supported 或 weak 候选；null 允许
    - primary 与 alternative 不得相同

    修复：无论 primary 是否为 null，非空 alternative 都必须验证 ID 存在 + status
    合法（supported/weak）。旧实现 primary=null 时直接 return，跳过 alternative
    校验，导致 alternative 指向 rejected/insufficient 候选且链条完整时仍能通过。
    """
    candidate_by_id = {c.id: c for c in trace.candidates}
    has_supported = any(c.status == "supported" for c in trace.candidates)

    if trace.primary_chain_id is None:
        if has_supported:
            raise ValueError("primary_chain_id must not be null when supported candidates exist")
        # 无 supported 候选（全部 insufficient/rejected）：primary_chain_id=null 正确
        # 不再 return —— alternative 仍需校验（下方统一处理）
    else:
        primary = candidate_by_id.get(trace.primary_chain_id)
        if primary is None:
            raise ValueError(f"unknown primary_chain_id: {trace.primary_chain_id}")
        if primary.status != "supported":
            raise ValueError(
                f"primary_chain_id points to non-supported candidate: "
                f"{primary.id} ({primary.status})"
            )

    # 无论 primary 是否为 null，非空 alternative 都必须验证：
    # - ID 存在；status 只能是 supported 或 weak；不得与 primary 相同。
    if trace.alternative_chain_id is not None:
        if trace.alternative_chain_id == trace.primary_chain_id:
            raise ValueError("alternative_chain_id equals primary_chain_id")
        alternative = candidate_by_id.get(trace.alternative_chain_id)
        if alternative is None:
            raise ValueError(f"unknown alternative_chain_id: {trace.alternative_chain_id}")
        if alternative.status not in {"supported", "weak"}:
            raise ValueError(
                f"alternative_chain_id points to invalid status: "
                f"{alternative.id} ({alternative.status})"
            )


def validate_chain_stages(trace: MarketTraceResult) -> None:
    """primary 和非空 alternative 指向的 chain 必须恰好包含 6 个阶段（按顺序）。

    rejected/insufficient 候选可以没有 chain（chain=None）。
    无论 primary 是否为 null，非空 alternative 都必须通过 6 阶段校验：
    - primary_chain_id=None 时跳过 primary chain 校验；
    - alternative_chain_id 非空时仍校验 alternative chain 的 6 阶段顺序。
    """
    candidate_by_id = {c.id: c for c in trace.candidates}

    if trace.primary_chain_id is not None:
        primary = candidate_by_id.get(trace.primary_chain_id)
        if primary is None or primary.chain is None:
            raise ValueError("primary candidate has no chain")
        _validate_chain_stages(primary.chain.nodes)

    # 无论 primary 是否为 null，非空 alternative 都必须通过 6 阶段校验。
    # 修复前：primary_chain_id=None 时直接 return，跳过 alternative 校验，
    # 导致 primary=null + alternative 链条不完整的非法 trace 通过校验。
    if trace.alternative_chain_id is not None:
        alt = candidate_by_id.get(trace.alternative_chain_id)
        if alt is None or alt.chain is None:
            raise ValueError("alternative candidate has no chain")
        _validate_chain_stages(alt.chain.nodes)


def _normalize_discovery_for_comparison(
    discovery: PhenomenonDiscoveryResult,
) -> tuple[object, ...]:
    """Canonicalize discovery references that JSONB may reorder."""

    def normalize_phenomenon(
        phenomenon: DetectedPhenomenon | None,
    ) -> tuple[object, ...] | None:
        if phenomenon is None:
            return None
        return (
            phenomenon.kind,
            phenomenon.summary,
            tuple(sorted(phenomenon.fact_ids)),
            tuple(phenomenon.tags),
            phenomenon.severity,
        )

    diagnostics: list[tuple[str, bool, tuple[str, ...]]] = []
    for diagnostic in discovery.diagnostics:
        evidence_ids = diagnostic.evidence_ids
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError(f"duplicate diagnostic evidence ID: {diagnostic.rule}")
        diagnostics.append((diagnostic.rule, diagnostic.matched, tuple(sorted(evidence_ids))))

    return (
        discovery.status,
        normalize_phenomenon(discovery.primary),
        tuple(normalize_phenomenon(item) for item in discovery.concurrent_phenomena),
        (
            discovery.data_readiness.market_data,
            discovery.data_readiness.attribution_inputs,
            discovery.data_readiness.causal_evidence,
        ),
        tuple(diagnostics),
    )


def validate_snapshot_discovery(snapshot: MarketTraceSnapshot) -> None:
    """重算冻结 discovery，并校验所有事实引用都是真实 market_fact。"""
    for source_id, record in snapshot.sources.items():
        if source_id != record.source_id:
            raise ValueError(f"source map key mismatch: {source_id} != {record.source_id}")
    recomputed = discover_market_phenomenon(
        snapshot.a_share,
        snapshot.sources,
        snapshot.captured_at,
        snapshot.missing_fields,
        # 罕见度必须取自快照本身：它是闸门的输入，从别处取会让重算与冻结结果不一致
        rarity=snapshot.phenomenon_rarity,
    )
    if _normalize_discovery_for_comparison(recomputed) != _normalize_discovery_for_comparison(
        snapshot.phenomenon_discovery
    ):
        raise ValueError("snapshot phenomenon discovery does not match recomputation")
    phenomena = []
    if snapshot.phenomenon_discovery.primary is not None:
        phenomena.append(snapshot.phenomenon_discovery.primary)
    phenomena.extend(snapshot.phenomenon_discovery.concurrent_phenomena)
    fact_ids = [fact_id for item in phenomena for fact_id in item.fact_ids]
    fact_ids.extend(
        fact_id
        for diagnostic in snapshot.phenomenon_discovery.diagnostics
        for fact_id in diagnostic.evidence_ids
    )
    for fact_id in fact_ids:
        source = snapshot.sources.get(fact_id)
        if source is None or source.kind != "market_fact":
            raise ValueError(f"discovery fact_id is not a market_fact: {fact_id}")


#: 「未分类异动」诊断标签：模型提示与未解问题共用同一前缀，便于检索与断言。
_UNCLASSIFIED_ANOMALY_LABEL = "未分类异动"


def _unclassified_anomaly_instruction(assessment: AnomalyAssessment) -> str:
    return (
        f"【{_UNCLASSIFIED_ANOMALY_LABEL}】冻结快照的现象分类未命中任何已知形态"
        f"（no_phenomenon），但确定性异动检测判定今日确有异常："
        f"kind={assessment.anomaly_kind}，magnitude={assessment.magnitude}"
        "（实际值/阈值的倍数，>=1 表示越过阈值）。"
        "请把它当作需要归因的异动继续分析：不得因为现象为 no_phenomenon 就只复述涨跌幅，"
        "也不得判定为无需归因；确实找不到原因时按未证实原则说明缺口。"
    )


def _unclassified_anomaly_question(assessment: AnomalyAssessment) -> str:
    return (
        f"{_UNCLASSIFIED_ANOMALY_LABEL}：{assessment.anomaly_kind}"
        f"（magnitude={assessment.magnitude}），现象分类未覆盖，需按异动归因"
    )


def _anomaly_gate_assessment(snapshot: MarketTraceSnapshot) -> AnomalyAssessment | None:
    """异动闸门：flag 开启时对 no_phenomenon 做三态复核。

    为什么需要：``phenomenon_discovery`` 只认识五个已知桶，桶都不匹配时
    「今天确实动了、只是不认识」会被误判成「今天没事」（11-05 事故）。
    这里用与现象分类解耦的 ``assess_anomaly`` 兜底：

    - 返回 None → 维持短路（flag 关闭 / 非 no_phenomenon / 闸门判 no_anomaly）；
    - 返回评估结果 → 继续走 LLM 归因（unclassified_anomaly / attributable）。

    只在 no_phenomenon 上介入：insufficient_data 是数据不足，不该被异动闸门放行。
    """
    if not settings.review_anomaly_gate_enabled:
        return None
    if snapshot.phenomenon_discovery.status != "no_phenomenon":
        return None
    assessment = assess_anomaly(snapshot.a_share, matched_phenomenon=False)
    if assessment.gate == "no_anomaly":
        return None
    return assessment


def _readiness_questions(
    discovery: PhenomenonDiscoveryResult,
    missing_fields: list[str],
) -> list[str]:
    """把确定性 discovery 的就绪状态转换为 QA 可见的未解问题。"""
    questions: list[str] = []
    if discovery.status == "no_phenomenon":
        questions.append("未检测到明确的市场主导现象")
    elif discovery.status == "insufficient_data":
        questions.append("市场数据不足以支撑归因分析")
    if discovery.data_readiness.causal_evidence != "ready":
        questions.append("因果证据充分性不足，依赖 partial 或 not_ready 来源")
    if missing_fields:
        questions.append(f"快照缺少 {len(missing_fields)} 个字段")
    return questions if questions else ["无需归因分析"]


def validate_trace_against_snapshot(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    card: Mapping[str, object] | None = None,
) -> None:
    """校验 discovery、来源引用、归因状态、选链与六阶段链。

    Args:
        extra_sources: 本次 run 的**检索证据登记表**（A2，Citation Attribution）。
            引用合法性 = ``snapshot.sources ∪ extra_sources``；两侧都没有的 id
            一律拒绝（模型只能选登记过的证据，不能造）。冻结快照本身不被改写，
            故「事实源唯一 + 可回放」不受影响。
        card: B6 方法卡；提供时在写死规则之后追加 ``evidence_requirements`` 的
            声明式检查（失败即拒绝）。写死规则永远先跑——卡缺失/写错时不放水。
    """
    validate_snapshot_discovery(snapshot)
    discovery = snapshot.phenomenon_discovery
    # 异动闸门放行「未分类异动」时，no_phenomenon 不再等价「无需归因」：
    # 必须允许完整归因 trace 通过校验，否则闸门放行 → 校验拒绝 → 整份降级。
    gate_override = _anomaly_gate_assessment(snapshot) is not None
    if discovery.status in {"no_phenomenon", "insufficient_data"} and not gate_override:
        expected = "not_applicable" if discovery.status == "no_phenomenon" else "insufficient"
        if (
            trace.attribution_status != expected
            or trace.candidates
            or trace.primary_chain_id is not None
            or trace.alternative_chain_id is not None
            or trace.confidence != "low"
            or trace.unresolved_questions
            != _readiness_questions(discovery, snapshot.missing_fields)
        ):
            raise ValueError("deterministic empty trace shape mismatch")
        return
    if trace.attribution_status == "not_applicable":
        raise ValueError("detected phenomenon cannot be not_applicable")

    categories = {candidate.category for candidate in trace.candidates}
    if (
        not (4 <= len(trace.candidates) <= 5)
        or not (REQUIRED_CANDIDATE_CATEGORIES <= categories <= _ALLOWED_CANDIDATE_CATEGORIES)
        or {candidate.id for candidate in trace.candidates} != categories
    ):
        raise ValueError("candidate categories are incomplete")

    if trace.attribution_status == "confirmed":
        if discovery.data_readiness.causal_evidence != "ready":
            raise ValueError("confirmed attribution requires ready causal evidence")
        if trace.primary_chain_id is None:
            raise ValueError("confirmed attribution requires a supported primary chain")
    elif trace.attribution_status == "hypothesis":
        if trace.primary_chain_id is not None:
            raise ValueError("hypothesis must not select a primary chain")
        if any(candidate.status == "supported" for candidate in trace.candidates):
            raise ValueError("hypothesis cannot contain supported candidates")
        if trace.alternative_chain_id is not None:
            alternative = next(
                (c for c in trace.candidates if c.id == trace.alternative_chain_id), None
            )
            if alternative is None or alternative.status != "weak":
                raise ValueError("hypothesis alternative must be weak")
    elif trace.attribution_status == "insufficient":
        if trace.primary_chain_id is not None or trace.alternative_chain_id is not None:
            raise ValueError("insufficient attribution cannot select chains")
        if any(
            candidate.status not in {"insufficient", "rejected"} for candidate in trace.candidates
        ):
            raise ValueError("insufficient attribution has invalid candidate status")

    # 3. 每个候选的证据引用必须存在；每个非空 chain 节点必须有至少 1 个证据
    all_sources: Mapping[str, SourceRecord] = {**snapshot.sources, **(extra_sources or {})}
    ids = set(all_sources)
    for candidate in trace.candidates:
        for source_id in candidate.supporting_evidence_ids + candidate.counter_evidence_ids:
            if source_id not in ids:
                raise ValueError(f"unknown source_id: {source_id}")
        if candidate.chain is not None:
            for node in candidate.chain.nodes:
                if not node.evidence_ids:
                    raise ValueError(
                        f"candidate {candidate.id} node {node.stage} has empty evidence_ids"
                    )
                for source_id in node.evidence_ids:
                    if source_id not in ids:
                        raise ValueError(f"unknown source_id: {source_id}")

    candidate_by_id = {c.id: c for c in trace.candidates}
    chains_to_check: list[tuple[str, CandidateExplanation]] = []
    if trace.primary_chain_id is not None:
        primary = candidate_by_id.get(trace.primary_chain_id)
        if primary is not None and primary.chain is not None:
            chains_to_check.append(("primary", primary))
    if trace.alternative_chain_id is not None:
        alt = candidate_by_id.get(trace.alternative_chain_id)
        if alt is not None and alt.chain is not None:
            chains_to_check.append(("alternative", alt))
    validate_selected_chain_ids(trace)
    validate_chain_stages(trace)

    primary_phenomenon = discovery.primary
    if primary_phenomenon is None and not gate_override:
        raise ValueError("detected discovery has no primary phenomenon")
    # 异动闸门放行时没有现象 primary（未分类异动），跳过依赖现象 fact_ids 的对齐检查；
    # 证据合法性、链阶段、选链等其余确定性校验照常执行。
    if primary_phenomenon is not None:
        primary_fact_ids = set(primary_phenomenon.fact_ids)
        for label, candidate in chains_to_check:
            chain = candidate.chain
            if chain is None:
                continue
            trigger = next(node for node in chain.nodes if node.stage == "trigger")
            if label == "primary" and trace.attribution_status == "confirmed":
                valid_trigger = any(
                    (source := all_sources[source_id]).kind == "event_evidence"
                    and bool(source.url and source.url.strip())
                    and source.occurred_at is not None
                    and source.occurred_at <= snapshot.captured_at
                    for source_id in trigger.evidence_ids
                )
                if not valid_trigger:
                    raise ValueError("confirmed trigger requires traceable event evidence")
            observable = next(node for node in chain.nodes if node.stage == "observable_result")
            if not any(
                source_id in primary_fact_ids and snapshot.sources[source_id].kind == "market_fact"
                for source_id in observable.evidence_ids
            ):
                raise ValueError(
                    f"{label} observable_result must reference primary phenomenon fact_ids"
                )

    # ── prediction_validation 校验 ──
    morning_forecast = snapshot.morning_forecast
    pv = trace.prediction_validation

    if morning_forecast is not None:
        if pv is None:
            raise ValueError(
                "prediction_validation 不得为 None：snapshot.morning_forecast "
                "非空时必须输出预判对照"
            )
        if pv.status == "no_forecast":
            raise ValueError(
                "prediction_validation.status 不得为 no_forecast：morning_forecast 非空"
            )
        if pv.status in {"hit", "partial", "miss"} and len(pv.sector_hits) == 0:
            raise ValueError(f"prediction_validation.status={pv.status} 时 sector_hits 不得为空")
    else:
        # morning_forecast 为空时，pv 必须为 None 或 status=no_forecast
        if pv is not None and pv.status != "no_forecast":
            raise ValueError(
                "prediction_validation.status 必须为 no_forecast：snapshot.morning_forecast 为空"
            )
        if pv is not None and (len(pv.sector_hits) > 0 or len(pv.event_hits) > 0):
            raise ValueError(
                "prediction_validation.status=no_forecast 时 sector_hits/event_hits 必须为空"
            )

    _validate_origin_consumption(trace, snapshot, extra_sources=extra_sources)

    # ── B6：方法卡声明式证据要求（增量检查；写死规则已先跑，兜底不放水）──
    if card:
        reports = interpret_declarations(
            card,
            "evidence_requirements",
            trace,
            snapshot,
            extra_sources=extra_sources,
        )
        failures = failed_declarations(reports)
        if failures:
            raise ValueError(
                "declared evidence requirements failed: " + summarize_failures(failures)
            )


# 外围事件可支撑的类目：全球风险/流动性、市场定位/流动性，以及产业技术供给。
# 产业链与科技供给天然跨境（2026-11-08 事故：亚洲 AI 抛售、台股半导体暴跌是
# A 股科技走弱的合法 trigger，旧集合只放行前两类 → 模型两次违规 → 当日降级）。
# domestic_macro_policy 仍严格禁止：境内政策只能由境内证据支撑。
_OVERSEAS_MACRO_ALLOWED_CATEGORIES = frozenset(
    {
        "global_risk_liquidity",
        "market_positioning_liquidity",
        "industry_technology_supply",
    }
)


def _validate_origin_consumption(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> None:
    """外围证据不得支撑非外盘类别（违反 → ValueError → 反馈重试/降级）。

    ``extra_sources``：本次检索证据登记表（与 snapshot.sources 一起参与判定）。
    """
    from aistock_agent.domain.event.event_origin import resolve_record_origin

    merged: Mapping[str, SourceRecord] = {**snapshot.sources, **(extra_sources or {})}
    for candidate in trace.candidates:
        cited: dict[str, list[str]] = {}
        # 只查「支撑」：反证是削弱结论、不是主张境内事实，故不受地域限制
        # （北极星 §3.3 要求必须找反证；外媒报道常是境内事件的主要反证来源）。
        # 2026-11-28 A1：counter 从本校验中移出，护栏只保留 supporting / 链节点。
        for field, source_ids in (("supporting", candidate.supporting_evidence_ids),):
            for sid in source_ids:
                cited.setdefault(sid, []).append(field)
        if candidate.chain is not None:
            for node in candidate.chain.nodes:
                for sid in node.evidence_ids:
                    cited.setdefault(sid, []).append(f"chain:{node.stage}")
        for sid, locations in cited.items():
            src = merged.get(sid)
            if src is None or src.kind != "event_evidence":
                continue
            # 存量 origin 可能是旧版整源白名单写的 peripheral；混合源（jin10/
            # tavily/anysearch）必须按标题+正文读时重算，否则境内政策证据会被误拒。
            origin = resolve_record_origin(src.provider, src.title, src.content, src.origin)
            if origin != "peripheral":
                continue
            if candidate.category not in _OVERSEAS_MACRO_ALLOWED_CATEGORIES:
                raise ValueError(
                    f"peripheral evidence {sid} cannot support {candidate.category}"
                    f" (candidate={candidate.id}, status={candidate.status},"
                    f" cited_in={','.join(locations)})"
                )


# ============================================================================
# Markdown 渲染 — 从已验证的 JSON 工件渲染展示层
# ============================================================================


def _extract_sectors_from_snapshot(snapshot: MarketTraceSnapshot) -> list[str]:
    """从 snapshot.a_share.sectors 提取板块名（去重保序）。

    a_share.sectors 结构：
      {"top_gainers": [{"name": "...", ...}, ...],
       "top_losers":  [{"name": "...", ...}, ...],
       "top_inflows":  [{"name": "...", ...}, ...],
       "top_outflows": [{"name": "...", ...}, ...]}
    """
    sectors_raw = snapshot.a_share.get("sectors")
    if not isinstance(sectors_raw, dict):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for key in ("top_gainers", "top_losers", "top_inflows", "top_outflows"):
        items = sectors_raw.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if isinstance(name, str) and name and name not in seen:
                seen.add(name)
                result.append(name)
    return result


def _format_source_time(source: SourceRecord) -> str:
    """格式化 SourceRecord.occurred_at 为可读时间。"""
    if source.occurred_at is None:
        return "未知时间"
    try:
        return source.occurred_at.strftime("%Y-%m-%d %H:%M")
    except (AttributeError, ValueError):
        return str(source.occurred_at)


def _render_candidate(candidate: CandidateExplanation, indent: str = "") -> list[str]:
    """渲染单个 CandidateExplanation 为 Markdown 行列表。"""
    lines: list[str] = []
    lines.append(f"{indent}### {candidate.category}（{candidate.status}）")
    lines.append(f"{indent}- 结论：{candidate.verdict}")
    if candidate.chain:
        for node in candidate.chain.nodes:
            lines.append(f"{indent}- **{node.stage}**：{node.claim}")
            if node.evidence_ids:
                lines.append(f"{indent}  - 证据：{', '.join(node.evidence_ids)}")
    if candidate.supporting_evidence_ids:
        lines.append(f"{indent}- 支持证据：{', '.join(candidate.supporting_evidence_ids)}")
    if candidate.counter_evidence_ids:
        lines.append(f"{indent}- 反证：{', '.join(candidate.counter_evidence_ids)}")
    return lines


def _collect_referenced_source_ids(trace: MarketTraceResult) -> list[str]:
    """收集 trace 中所有引用过的 source_id（按出现顺序去重）。"""
    referenced: list[str] = []
    seen: set[str] = set()
    for candidate in trace.candidates:
        for sid in candidate.supporting_evidence_ids + candidate.counter_evidence_ids:
            if sid not in seen:
                seen.add(sid)
                referenced.append(sid)
        if candidate.chain:
            for node in candidate.chain.nodes:
                for sid in node.evidence_ids:
                    if sid not in seen:
                        seen.add(sid)
                        referenced.append(sid)
    return referenced


def render_market_trace_markdown(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> str:
    """从已验证的 trace + snapshot 渲染展示层 Markdown。

    Markdown 是展示层，不是事实源。固定章节来自 brief Step 4。
    """
    candidate_by_id = {candidate.id: candidate for candidate in trace.candidates}
    primary_candidate = candidate_by_id.get(trace.primary_chain_id or "")
    # 证据清单要能解析检索证据（SEARCH_*），否则引用了却显示不出来
    all_sources: Mapping[str, SourceRecord] = {**snapshot.sources, **(extra_sources or {})}
    lines: list[str] = []
    lines.append(f"# A股收盘溯源｜{snapshot.trade_date}")
    lines.append(f"快照编号：{snapshot.snapshot_id}")
    lines.append("")

    lines.append("## 确认的市场现象")
    discovery = snapshot.phenomenon_discovery
    if discovery.status == "detected" and discovery.primary is not None:
        phenomenon = discovery.primary
        lines.append(f"- 类型：{phenomenon.kind}")
        lines.append(f"- 摘要：{phenomenon.summary}")
        lines.append(f"- 严重度：{phenomenon.severity}")
        lines.append(f"- 事实 ID：{', '.join(phenomenon.fact_ids)}")
    elif discovery.status == "no_phenomenon":
        lines.append("- 行情完整，未发现显著市场现象")
    else:
        lines.append("- 行情数据不足，无法可靠判断市场现象")
    lines.append("")

    lines.append("## 归因结论")
    if trace.attribution_status == "confirmed" and primary_candidate is not None:
        lines.extend(_render_candidate(primary_candidate))
    elif trace.attribution_status == "not_applicable":
        lines.append("- 不适用因果归因。")
    elif discovery.status == "insufficient_data":
        lines.append("- 行情数据不足，无法可靠判断市场现象")
    else:
        lines.append("- 证据不足，未确认主因。")
    lines.append("")

    # 预判对照章节
    pv = trace.prediction_validation
    lines.append("## 预判对照")
    if pv is None or pv.status == "no_forecast":
        lines.append("无晨报预测可对照。")
    else:
        status_map = {"hit": "全部命中", "partial": "部分命中", "miss": "全部偏离"}
        lines.append(f"- 对照状态：{status_map.get(pv.status, pv.status)}")
        if pv.sector_hits:
            lines.append("- 板块方向对照：")
            for hit in pv.sector_hits:
                result_text = "命中" if hit.result == "hit" else "偏离"
                line = (
                    f"  - {hit.sector}：晨报看{hit.morning_direction}，"
                    f"实际{hit.actual_direction}，{result_text}"
                )
                if hit.result == "miss" and hit.deviation_note:
                    line += f"（原因：{hit.deviation_note}）"
                lines.append(line)
        if pv.event_hits:
            lines.append("- 事件影响对照：")
            for evt in pv.event_hits:
                lines.append(
                    f"  - {evt.event_title}：预期{evt.morning_direction}，"
                    f"实际{evt.actual_impact}，{evt.result}"
                )
        if pv.overall_note:
            lines.append(f"- 整体结论：{pv.overall_note}")
    lines.append("")

    lines.append("## 候选解释与反证")
    if trace.candidates:
        for candidate in trace.candidates:
            lines.extend(_render_candidate(candidate))
    else:
        lines.append("- 无。")
    lines.append("")

    lines.append("## 缺失证据")
    if snapshot.missing_fields:
        for field in snapshot.missing_fields:
            lines.append(f"- {field}")
    else:
        lines.append("- 无。")
    lines.append("")

    lines.append("## 证据索引")
    referenced_ids = _collect_referenced_source_ids(trace)
    if discovery.primary is not None:
        referenced_ids = list(dict.fromkeys(discovery.primary.fact_ids + referenced_ids))
    if referenced_ids:
        for sid in referenced_ids:
            source = all_sources.get(sid)
            if source:
                occurred = _format_source_time(source)
                url = source.url or "无 URL"
                lines.append(f"- [{sid}] {source.provider}｜{source.title}｜{occurred}｜{url}")
    else:
        lines.append("- 无引用证据。")
    lines.append("")

    lines.append("## 未解问题")
    if trace.unresolved_questions:
        for q in trace.unresolved_questions:
            lines.append(f"- {q}")
    else:
        lines.append("- 无。")
    lines.append("")

    # 板块列表（保留 SECTOR_LIST 标记，供 _build_review_report 提取）
    lines.append("<!--SECTOR_LIST_START-->")
    for name in _extract_sectors_from_snapshot(snapshot):
        lines.append(f"- {name}")
    lines.append("<!--SECTOR_LIST_END-->")

    return "\n".join(lines)


# ============================================================================
# 持久化辅助 — Task 5：先归档事实，再缓存/持久化
# ============================================================================

# --- markdown 解析辅助：纯文本正则，不引入 LLM 调用 ---
# 主导现象（新 markdown 格式：render_market_trace_markdown 产出的 ## 主导现象 段，
# 标题行之后到下一个 '## ' 标题前的内容作为摘要来源）
_DOMINANT_PHENOMENON_RE = re.compile(
    r"##\s*(?:确认的市场现象|主导现象)[^\n]*\n(.*?)(?=\n##\s|\Z)",
    re.DOTALL,
)
# 步骤4：输出核心结论（旧 markdown 格式，保留以兼容已缓存的旧报告）
_STEP_FOUR_RE = re.compile(
    r"##\s*步骤?\s*4[：:：]?\s*输出核心结论[^\n]*\n(.*?)(?=\n##\s|\Z)",
    re.DOTALL,
)
# 步骤5 内显式标记的板块列表
_SECTOR_LIST_RE = re.compile(
    r"<!--\s*SECTOR_LIST_START\s*-->(.*?)<!--\s*SECTOR_LIST_END\s*-->",
    re.DOTALL,
)
# 附录B 板块表现矩阵：跳过表头与分隔行，取数据行第一列（板块名称）
_APPENDIX_B_RE = re.compile(
    r"##\s*附录\s*B[：:：]?\s*板块表现矩阵[^\n]*\n"
    r"(?:\|[^\n]*\|\n)?"  # 可选的表头行
    r"(?:\s*\|?\s*[-: ]+\s*\|[^\n]*\n)?"  # 分隔行（|---|---|...）
    r"((?:\|[^\n]+\n?)+)",
)


def _first_effective_line(text: str) -> str:
    """从一段文本中取首个非空、非markdown符号的有效行作为摘要。"""
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*#>").strip()
        if line:
            return line
    return ""


def _extract_trace_summary(markdown: str) -> str:
    """从复盘 markdown 提取摘要（主导现象段的可读摘要）。

    摘要提取顺序：
    1. ``## 确认的市场现象`` 段落中 ``- 摘要：xxx`` 行的内容（新 markdown 格式，
       render_market_trace_markdown 产出；该行是 LLM 生成的现象描述，易读中文，
       约 15-30 字，符合晨报结论字数参考）
    2. 回退：``## 主导现象`` 段落的首个有效行（旧格式或摘要行缺失）
    3. ``## 步骤4`` 段落的首个有效行（旧 markdown 格式，兼容已缓存的旧报告）
    4. 整段 markdown 的首个有效行（兜底，避免下游拿到空字符串）
    """
    summary = ""
    m = _DOMINANT_PHENOMENON_RE.search(markdown)
    if m:
        section = m.group(1)
        # 优先取 "- 摘要：xxx" 行内容（LLM 生成的现象描述，避免取到
        # "- 类型：broad_rally" 这类内部字段行）
        summary_match = re.search(r"^\s*-\s*摘要[：:]\s*(.+)$", section, re.MULTILINE)
        if summary_match:
            summary = _first_effective_line(summary_match.group(1))
        if not summary:
            summary = _first_effective_line(section)
    if not summary:
        m = _STEP_FOUR_RE.search(markdown)
        if m:
            summary = _first_effective_line(m.group(1))
    if not summary:
        summary = _first_effective_line(markdown)
    return summary


def _extract_review_sectors(markdown: str) -> list[str]:
    """从 markdown 提取板块列表：优先 SECTOR_LIST 标记；退化到附录B 表格第一列。"""
    m = _SECTOR_LIST_RE.search(markdown)
    if m:
        sectors: list[str] = []
        for line in m.group(1).splitlines():
            name = line.strip().lstrip("-*").strip()
            if name:
                sectors.append(name)
        if sectors:
            return sectors

    m = _APPENDIX_B_RE.search(markdown)
    if m:
        sectors = []
        for row in m.group(1).splitlines():
            # 表格行形如 "| 黄金 | +3.5% | ..."
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            if cells and cells[0] and cells[0] != "板块名称":
                sectors.append(cells[0])
        if sectors:
            return sectors

    return []


async def _render_review_card(artifact: ReviewArtifact) -> str | None:
    """B5：确定性卡片投影，写入 ``display_report.card``。

    只读 trace/snapshot，不调 LLM、不改判断；投影失败不阻断复盘落库。
    """
    try:
        projector = get_projector("card")
        return await projector.render(build_projection_source(artifact.trace, artifact.snapshot))
    except Exception:  # noqa: BLE001 - 卡片是附加形态，失败降级为无卡片
        logger.warning("review_card_projection_failed", exc_info=True)
        return None


async def _render_review_notification(artifact: ReviewArtifact) -> str | None:
    """任务 7：确定性通知模板投影（无 LLM），写入 ``five_questions.notification``。

    失败降级 None，不阻断复盘落库。
    """
    try:
        projector = NotificationProjector()
        return await projector.render(
            build_projection_source(artifact.trace, artifact.snapshot)
        )
    except Exception:  # noqa: BLE001 - 通知是加性字段，失败降级为 null
        logger.warning("review_notification_projection_failed", exc_info=True)
        return None


def _stop_check_report_payload(report: StopCheckReport) -> dict[str, object]:
    """把 ``StopCheckReport`` 转成结构化审计 dict（节点 11 / five_questions 共用）。"""
    return {
        "passed": report.passed,
        "checked": report.checked,
        "failures": [
            {"check": failure.check, "detail": failure.detail}
            for failure in report.failures
        ],
        "downgrade_hint": report.downgrade_hint,
    }


def _stop_check_payload(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None,
) -> dict[str, object] | None:
    """任务 7：方法卡 stop_conditions 确定性检查（禁 LLM）转 payload 字段。

    无方法卡（默认关闭）/ 检查异常 → None，不阻断报告落库。
    """
    try:
        card = _drive_method_card()
        if not card:
            return None
        report = stop_check(trace, snapshot, card=card, extra_sources=extra_sources)
    except Exception:  # noqa: BLE001 - 附加审计字段，失败降级为 null
        logger.warning("review_five_questions_stop_check_failed", exc_info=True)
        return None
    return _stop_check_report_payload(report)


async def _compute_cross_period(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
) -> dict[str, object] | None:
    """节点 15：shadow full chain 下 best-effort 计算跨期溯源（失败 None，不阻断）。

    只在 ``review_shadow_full_chain`` 开启时读取历史归档（短超时），关闭时零 IO、
    保证默认/测试环境行为不变。
    """
    if not settings.review_shadow_full_chain:
        return None
    try:
        current = cross_period_point_for_trace(
            trace, snapshot, trade_date=snapshot.trade_date
        )
        previous_day = prev_trading_day(as_of_date(snapshot.captured_at)).isoformat()
        async with asyncio.timeout(5):
            result = await gather_cross_period_for_review(
                current=current, end_date=previous_day, window=5
            )
    except Exception as e:  # noqa: BLE001 - 跨期溯源是加性字段，失败降级为 None
        logger.warning("review_cross_period_failed", error=str(e))
        return None
    return result.model_dump(mode="json")


def _report_content_mapping(report: object) -> Mapping[str, object] | None:
    """从落库报告取 content mapping（兼容 DB 里以 JSON 字符串存储的旧行）。"""
    if not isinstance(report, Mapping):
        return None
    content = report.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return None
    return content if isinstance(content, Mapping) else None


def _extract_prev_judgment(report: object) -> JudgmentEnvelope | None:
    """从上一交易日 review 报告提取 ``content.five_questions.judgment``。"""
    content = _report_content_mapping(report)
    if content is None:
        return None
    five_questions = content.get("five_questions")
    if not isinstance(five_questions, Mapping):
        return None
    raw_judgment = five_questions.get("judgment")
    if isinstance(raw_judgment, JudgmentEnvelope):
        return raw_judgment
    if not isinstance(raw_judgment, Mapping):
        return None
    try:
        return JudgmentEnvelope.model_validate(raw_judgment)
    except ValueError:
        return None


async def _compute_judgment_verification(
    report_date: str,
    snapshot: MarketTraceSnapshot,
    trace: MarketTraceResult,
) -> dict[str, object] | None:
    """节点 14：持久化前验证「上一交易日 review 研判」（best-effort）。

    只读上一交易日已落库 review 的 ``five_questions.judgment``，用当前快照 +
    trace 作为次日观测调用 ``verify_five_questions``。任何缺失/非法/网络异常
    只记录日志并返回 None（省略加性字段），绝不阻断本次复盘落库。
    """
    try:
        current_day = date.fromisoformat(report_date)
    except ValueError:
        logger.warning(
            "review_judgment_verification_bad_report_date", report_date=report_date
        )
        return None
    prev_day = prev_trading_day(current_day).isoformat()
    try:
        prev_report = await node_api.get_analysis_report_quiet("review", prev_day)
    except Exception as e:  # noqa: BLE001 - 附加审计字段，读取失败不得阻断落库
        logger.warning(
            "review_judgment_verification_fetch_failed",
            report_date=report_date,
            prev_report_date=prev_day,
            error=str(e),
        )
        return None
    if prev_report is None:
        logger.info(
            "review_judgment_verification_prev_missing",
            report_date=report_date,
            prev_report_date=prev_day,
        )
        return None
    prev_judgment = _extract_prev_judgment(prev_report)
    if prev_judgment is None:
        logger.info(
            "review_judgment_verification_prev_unusable",
            report_date=report_date,
            prev_report_date=prev_day,
        )
        return None
    try:
        observed = observe_market_outcome(snapshot, trace, report_date=report_date)
        record = verify_five_questions(prev_judgment, observed=observed)
    except Exception as e:  # noqa: BLE001 - 附加审计字段，验证失败不得阻断落库
        logger.warning(
            "review_judgment_verification_failed",
            report_date=report_date,
            prev_report_date=prev_day,
            error=str(e),
        )
        return None
    return record.model_dump(mode="json")


def _shadow_audit_summary(
    generation: _ReviewGenerationResult | None,
    ledger: EvidenceLedger | None,
) -> dict[str, object] | None:
    """把影子全链审计汇总为 ``five_questions.shadow_audit``（未跑影子 → None）。"""
    if generation is None:
        return None
    if generation.shadow_status == "skipped" and not generation.shadow_audit:
        return None
    audit: dict[str, object] = dict(generation.shadow_audit)
    refutation = generation.shadow_refutation
    refutation_overall: object = None
    if isinstance(refutation, Mapping):
        refutation_overall = refutation.get("overall_verdict")
    stop_check_report = generation.shadow_stop_check
    stop_check_passed: object = None
    if isinstance(stop_check_report, Mapping):
        stop_check_passed = stop_check_report.get("passed")
    audit["shadow_status"] = generation.shadow_status
    audit["evidence_ledger_entries"] = len(ledger.entries) if ledger is not None else 0
    audit["shadow_ledger_entries"] = (
        len(generation.shadow_ledger.entries)
        if generation.shadow_ledger is not None
        else None
    )
    audit["revision_events"] = len(generation.shadow_revision_events)
    audit["gap_rounds"] = generation.shadow_gap_rounds
    audit["sufficiency_passed"] = generation.shadow_sufficiency_passed
    audit["refutation_overall"] = refutation_overall
    audit["stop_check_passed"] = stop_check_passed
    audit["writer_applied"] = generation.shadow_writer_applied
    return audit


def _report_five_questions_payload(
    artifact: ReviewArtifact,
    *,
    five_questions_extra: Mapping[str, object] | None = None,
    ledger: EvidenceLedger | None = None,
    shadow_audit: Mapping[str, object] | None = None,
    cross_period: Mapping[str, object] | None = None,
) -> dict[str, object] | None:
    """任务 7：为 review content 生成 ``five_questions`` 加性字段。

    - artifact.five_questions 已有非空 dict 时直接沿用（回放/缓存场景）；
    - 否则实时调用 review_adapter 确定性投影；
    - 任何异常降级返回 None（旧报告字段仍照常落库）。
    """
    extra = five_questions_extra or {}
    raw_notification = extra.get("notification")
    notification = raw_notification if isinstance(raw_notification, str) else None

    existing = getattr(artifact, "five_questions", None)
    if isinstance(existing, dict) and existing:
        payload = dict(existing)
        if notification is not None and payload.get("notification") is None:
            payload["notification"] = notification
        return payload

    try:
        trace = artifact.trace
        snapshot = artifact.snapshot
        lineage = getattr(trace, "lineage", None)
        raw_report_date = (
            getattr(lineage, "trade_date", None) if lineage is not None else None
        ) or getattr(snapshot, "trade_date", None)
        report_date = str(raw_report_date) if raw_report_date else None
        parent_ids = (
            [str(item) for item in (getattr(lineage, "parent_judgment_ids", []) or [])]
            if lineage is not None
            else []
        )
        raw_sources = getattr(artifact, "search_sources", None)
        extra_sources: Mapping[str, SourceRecord] | None = (
            raw_sources if isinstance(raw_sources, Mapping) else None
        )
        raw_refutation = getattr(artifact, "refutation", None)
        refutation: Mapping[str, object] | None = (
            raw_refutation if isinstance(raw_refutation, Mapping) else None
        )
        stop_check_payload = _stop_check_payload(
            trace, snapshot, extra_sources=extra_sources
        )
        return build_five_questions_payload(
            trace,
            snapshot,
            extra_sources=extra_sources,
            ledger=ledger,
            refutation=refutation,
            parent_judgment_ids=parent_ids,
            cross_period=cross_period,
            report_date=report_date,
            stop_check=stop_check_payload,
            notification=notification,
            shadow_audit=shadow_audit,
        )
    except Exception:  # noqa: BLE001 - 加性字段失败不得阻断旧报告落库
        logger.warning("review_five_questions_build_failed", exc_info=True)
        return None


def _build_review_report(
    artifact: ReviewArtifact,
    *,
    card: str | None = None,
    five_questions_extra: Mapping[str, object] | None = None,
    ledger: EvidenceLedger | None = None,
    shadow_audit: Mapping[str, object] | None = None,
    cross_period: Mapping[str, object] | None = None,
    judgment_verification: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """把已验证的 ReviewArtifact 封装成 schema v2 的持久化结构。

    schema v2：display_report 提供前端直接消费的字段，details 保留原始 markdown，
    market_trace 提供完整的事实快照与归因 trace，供下游快照构建器复用。
    不触发任何 LLM 调用——所有摘要/板块均从 artifact 中直接取值。
    REVIEW-03：lineage 同时镜像到 content 顶层，下游无需深入
    ``market_trace.trace.lineage`` 即可取到 judgment_id / parent。
    B5：``card`` 非空时加性写入 ``display_report.card``，旧字段不变。
    任务 7：加性写入顶层 ``five_questions``（旧键与顺序不变；生成失败降级为省略）。
    """
    lineage = artifact.trace.lineage
    artifact_id = artifact.artifact_id or (
        f"review_artifact:{lineage.trade_date}" if lineage is not None else None
    )
    display_report: dict[str, object] = {
        "summary": artifact.trace_summary,
        "details": artifact.markdown,
        "stocks": [],
        "sectors": artifact.sectors,
        "risks": artifact.trace.unresolved_questions,
    }
    if card:
        display_report["card"] = card
    content: dict[str, object] = {
        "display_report": display_report,
        "podcast_brief": "",
        "schema_version": "2.0",
        "snapshot_id": artifact.snapshot.snapshot_id,
        "judgment_id": lineage.judgment_id if lineage is not None else None,
        "artifact_id": artifact_id,
        "parent_judgment_ids": (list(lineage.parent_judgment_ids) if lineage is not None else []),
        "relation": lineage.relation if lineage is not None else None,
        "parent_status": lineage.parent_status if lineage is not None else None,
        "market_trace": {
            "snapshot": artifact.snapshot.model_dump(mode="json"),
            "trace": artifact.trace.model_dump(mode="json"),
        },
    }
    five_questions = _report_five_questions_payload(
        artifact,
        five_questions_extra=five_questions_extra,
        ledger=ledger,
        shadow_audit=shadow_audit,
        cross_period=cross_period,
    )
    if five_questions is not None:
        if judgment_verification is not None:
            # 任务 7 收尾（节点 14）：加性写入上一交易日研判验证记录；
            # 复制一份避免改到 artifact.five_questions 引用的缓存对象。
            five_questions = dict(five_questions)
            five_questions["judgment_verification"] = dict(judgment_verification)
        content["five_questions"] = five_questions
    return content


_REVIEW_PERSIST_ATTEMPTS = 2


async def _persist_review_report(
    report_date: str,
    artifact: ReviewArtifact,
    *,
    data_source: str = "review_agent",
    ledger: EvidenceLedger | None = None,
    shadow_audit: Mapping[str, object] | None = None,
    cross_period: Mapping[str, object] | None = None,
    judgment_verification: Mapping[str, object] | None = None,
) -> bool:
    """把复盘写入 Node 端 analysis_reports；返回是否确认写库成功。

    失败重试一次（Node 端偶发 5xx/网络抖动），仍失败只打 error 并返回 False，
    不向上抛——复盘 markdown 仍要交付。调用方必须用返回值决定是否发布
    review_done / 返回 status=ok，禁止把「未写库」当成功（2026-11-20 事故：
    晚报因此读不到 review，降级为空壳）。
    """
    await _ensure_review_lineage(artifact, report_date)
    card = await _render_review_card(artifact)
    notification = await _render_review_notification(artifact)
    content = _build_review_report(
        artifact,
        card=card,
        five_questions_extra={"notification": notification},
        ledger=ledger,
        shadow_audit=shadow_audit,
        cross_period=cross_period,
        judgment_verification=judgment_verification,
    )
    for attempt in range(1, _REVIEW_PERSIST_ATTEMPTS + 1):
        try:
            saved = await node_api.save_analysis_report(
                report_type="review",
                report_date=report_date,
                data_source=data_source,
                content=content,
            )
            if saved is not None:
                return True
            logger.error(
                "review_persist_failed",
                report_date=report_date,
                attempt=attempt,
                reason="save_analysis_report returned None",
            )
        except Exception as e:  # noqa: BLE001
            logger.error(
                "review_persist_failed",
                report_date=report_date,
                attempt=attempt,
                error=str(e),
                exc_info=True,
            )
    return False


async def _publish_review_done_if_available(report_date: str) -> None:
    """双保险：review 成功持久化后补发 review_done，供 PredictionConsumer 消费。

    旧串行链路（run() 内联预测）已退役（PR-A/T4），预测改由 review_done
    事件驱动；无默认总线时显式告警（旧串行断链可观测，验收 3）。函数体内
    import 避免与 event_consumers（顶层 import review）形成循环依赖。
    发布失败仅告警不阻断 review（永不 500）。
    """
    from aistock_agent.domain.event.event_bus import get_default_bus
    from aistock_agent.domain.event.event_consumers import publish_review_done

    bus = get_default_bus()
    if bus is None:
        logger.warning("review_done_skipped_no_event_bus", report_date=report_date)
        return
    # 同一天重复触发时 event_id 幂等，publish_review_done 内部吞掉发布异常
    await publish_review_done(
        bus,
        report_date=report_date,
        trace_id=f"legacy-{report_date}",
    )


# ============================================================================
# 主入口
# ============================================================================


async def run(state: AgentState) -> dict[str, object]:
    """收盘溯源：冻结事实 → 归档事实 → 单次 LLM 推理 → 校验 → 渲染 → 归档/缓存/持久化。

    严格顺序（未命中路径）：
    1. build_market_trace_snapshot(report_date) 冻结事实
    2. archive_market_trace_snapshot(snapshot) 归档不可变 facts.json
    3. get_deep_think().ainvoke → 解析 → 跨对象校验
    4. render_market_trace_markdown 渲染展示层
    5. archive_review(markdown, snapshot_id) 归档复盘报告（返回 bool）
    6. set_cached_review(report_date, artifact) 缓存完整工件（返回 bool）
    7. save_analysis_report 持久化到 DB

    缓存命中路径：除 ReviewArtifact.model_validate 外，还要重新执行
    validate_trace_against_snapshot 跨对象校验，并校验缓存日期与快照日期一致；
    任一不通过视为未命中，走完整路径。缓存命中时不请求 yfinance、财联社、
    Tavily 或 LLM。命中后基于 artifact.trace + artifact.snapshot 重新调用
    render_market_trace_markdown 重建展示层（markdown / trace_summary / sectors），
    不直接使用缓存里的展示层文本，避免旧缓存或污染缓存绕过冻结快照渲染。

    任一前置步骤失败都返回降级文本，不跳到后一步。
    """
    report_date = state.get("report_date") or shanghai_today().isoformat()

    # 1. 缓存检查（命中则校验工件 + 跨对象校验 + 日期一致、持久化、返回）
    # state.skip_cache 为真时跳过缓存，强制完整流水线（管理员手动触发用）
    if not state.get("skip_cache"):
        cached = await get_cached_review(report_date)
    else:
        cached = None
        logger.info("review_skip_cache", report_date=report_date)
    if cached is not None:
        artifact: ReviewArtifact | None = None
        try:
            artifact = ReviewArtifact.model_validate(cached)
        except Exception:
            logger.debug("cached_review_artifact_invalid", exc_info=True)
            artifact = None
        # 缓存命中后必须重新执行语义校验 + 校验缓存日期与快照日期一致，
        # 防止缓存里存了旧日期/非法语义的 artifact 被当作今日报告返回。
        if artifact is not None:
            try:
                if artifact.snapshot.trade_date != report_date:
                    raise ValueError(
                        f"cached snapshot trade_date {artifact.snapshot.trade_date} "
                        f"!= report_date {report_date}"
                    )
                # 缓存工件可能引用检索证据（SEARCH_*）：必须带上工件自带的登记表，
                # 否则会被误判为「未知来源」→ 缓存被弃用、整条链路重跑
                validate_trace_against_snapshot(
                    artifact.trace,
                    artifact.snapshot,
                    extra_sources=artifact.search_sources,
                )
            except Exception:
                logger.warning(
                    "cached_review_artifact_semantic_invalid",
                    report_date=report_date,
                    exc_info=True,
                )
                artifact = None
        if artifact is not None:
            # P1：缓存命中不得绕过冻结快照渲染。
            # artifact.markdown / trace_summary / sectors 是缓存里的展示层文本，
            # 可能被旧缓存或污染缓存改写。这里基于 artifact.trace + artifact.snapshot
            # 重新调用 render_market_trace_markdown，以冻结 snapshot 为事实来源重建
            # 展示层字段，再传给 _persist_review_report 并返回。
            # 该路径禁止请求 Node 收盘数据、yfinance、财联社、Tavily 或 LLM；
            # 也不重写 Redis 缓存（命中即用，重写无收益且会增加风险）。
            # 预测已退役（PR-A/T4）：prediction 一律置 None，markdown 不再拼接
            # 预测章节（前端已改读 records）。
            rendered_markdown = render_market_trace_markdown(
                artifact.trace,
                artifact.snapshot,
                extra_sources=artifact.search_sources,
            )
            rebuilt_artifact = ReviewArtifact(
                schema_version=artifact.schema_version,
                snapshot=artifact.snapshot,
                trace=artifact.trace,
                markdown=rendered_markdown,
                trace_summary=_extract_trace_summary(rendered_markdown),
                sectors=_extract_review_sectors(rendered_markdown),
                prediction=None,
                search_sources=artifact.search_sources,
                local_revisions=artifact.local_revisions,
                refutation=artifact.refutation,
                five_questions=artifact.five_questions,
            )
            # 与完整路径（步骤 8）保持一致：只有 scheduler / manual 触发才写公共报告。
            # 普通用户访问命中缓存时不得写库——否则用户的每次浏览都会覆盖当日复盘，
            # 而这份复盘的 data_source 和触发来源都不可控。
            persisted = False
            if state.get("trigger_source") in {"scheduler", "manual"}:
                # 旧缓存可能没有 lineage：落库前补齐（幂等；读取失败只标 parent_missing）。
                await _ensure_review_lineage(rebuilt_artifact, report_date)
                persisted = await _persist_review_report(report_date, rebuilt_artifact)
            # 双保险：缓存命中且确认写库后才补发 review_done
            if persisted and state.get("trigger_source") in {"scheduler", "manual"}:
                await _publish_review_done_if_available(report_date)
            # A-5 N2：缓存命中路径同样附带结构化 sectors
            return {
                "final_response": rendered_markdown,
                "sectors": _extract_review_sectors(rendered_markdown),
            }
        # 缓存内容无效（如旧纯文本、日期不一致或语义非法），视为未命中，继续走完整路径

    # 2. 冻结事实快照（必须在 LLM 调用前）
    try:
        snapshot = await build_market_trace_snapshot(report_date)
    except Exception as e:
        logger.error(
            "review_snapshot_failed",
            agent="review",
            error=str(e),
            exc_info=True,
        )
        return {"final_response": DEGRADED_RESPONSE}

    # 3. 先校验冻结快照，再归档不可变事实（保证非法来源映射不落盘）
    try:
        validate_snapshot_discovery(snapshot)
    except ValueError as e:
        logger.error("review_discovery_validation_failed", error=str(e), exc_info=True)
        return {"final_response": DEGRADED_RESPONSE}

    try:
        archive_market_trace_snapshot(snapshot)
    except Exception as e:
        logger.error(
            "review_archive_snapshot_failed",
            agent="review",
            error=str(e),
            exc_info=True,
        )
        return {"final_response": DEGRADED_RESPONSE}

    discovery_status = snapshot.phenomenon_discovery.status
    # 异动闸门（flag 默认关，零回归）：no_phenomenon 只说明「五个桶都不认识」，
    # 不等于「今天没事」。闸门判出未分类异动时继续归因，只有 no_anomaly 才短路。
    anomaly_assessment = _anomaly_gate_assessment(snapshot)
    if discovery_status in {"no_phenomenon", "insufficient_data"} and anomaly_assessment is None:
        trace = MarketTraceResult(
            schema_version="1.1",
            attribution_status=(
                "not_applicable" if discovery_status == "no_phenomenon" else "insufficient"
            ),
            candidates=[],
            primary_chain_id=None,
            alternative_chain_id=None,
            confidence="low",
            unresolved_questions=_readiness_questions(
                snapshot.phenomenon_discovery,
                snapshot.missing_fields,
            ),
        )
    else:
        trace = None

    # 4. detected 时 LLM 生成 + 解析 + 跨对象校验
    #    A2：flag 开启时先跑按需搜索研究循环，再由汇总裁决产出完整 JSON；
    #    flag 关闭时与改造前一致（单次 ainvoke，零回归）。
    ledger: EvidenceLedger | None = None
    # A1 局部回改留痕（RevisionEvent + 改口前后）；A2 登记表供回改/校验解析 SEARCH_*
    revision_sink: list[dict[str, object]] = []
    search_sources: dict[str, SourceRecord] | None = None
    generation: _ReviewGenerationResult | None = None
    try:
        if trace is None:
            # _build_trace_llm 统一 run/run_review 的 LLM 配置（2026-08-13
            # 事故：deepseek thinking 占满 max_tokens → 输出为空/截断 → EOF，
            # 显式禁用 thinking + 加大 max_tokens，见 _build_trace_llm 注释）。
            llm = _build_trace_llm()
            generation = _coerce_generation(await _generate_trace_entry(llm, snapshot))
            trace = generation.trace
            ledger = generation.ledger
            # 证据源（增强 + 渲染/工件共用）：仅 A2 完整开启才放行；影子模式的账本
            # 只进 evidence_ledger 供 C7 FACT/审计，不得进 artifact/markdown，否则
            # 影子输出会偏离 A2 关闭基线。
            search_sources = _enhancement_search_sources(ledger)
            if _enhancement_plan() is not None:
                trace = await _enhance_with_context(
                    trace,
                    snapshot,
                    llm,
                    extra_sources=search_sources,
                    revision_sink=revision_sink,
                )
        else:
            validate_trace_against_snapshot(trace, snapshot)
    except Exception as e:
        logger.error(
            "review_trace_validation_failed",
            agent="review",
            error=str(e),
            exc_info=True,
        )
        return {"final_response": DEGRADED_RESPONSE}

    # 5. 渲染 Markdown + 构造 ReviewArtifact
    #    预测已退役（PR-A/T4）：内联 run_predict 删除，prediction 一律置 None，
    #    预测改由 review_done 事件驱动 PredictionConsumer 完成。
    #    Spec Cbis：校验通过后附着渠道B场景确认（探针失败降级，不阻断渲染）。
    await _attach_scene_confirmations(trace, report_date)
    markdown = render_market_trace_markdown(trace, snapshot, extra_sources=search_sources)
    if generation is not None:
        _archive_review_shadow(
            generation,
            trace=trace,
            snapshot=snapshot,
            baseline_markdown=markdown,
            report_date=report_date,
            search_sources=search_sources,
        )
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown=markdown,
        trace_summary=_extract_trace_summary(markdown),
        sectors=_extract_review_sectors(markdown),
        prediction=None,
        search_sources=search_sources,
        local_revisions=revision_sink or None,
        # 任务 7 Task 4：独立反证结果挂到主链 artifact（影子全链门控，默认 None）。
        refutation=generation.shadow_refutation if generation is not None else None,
    )

    # 5.5 REVIEW-03：lineage 必须在写缓存前附着，否则缓存里丢 judgment_id。
    await _ensure_review_lineage(artifact, report_date)

    # 6. 归档复盘报告（仅在 facts.json 存在时创建 Markdown）
    #    严格失败顺序：归档失败 → 返回降级，不写 Redis / DB。
    if not archive_review(markdown, snapshot.snapshot_id, report_date=report_date):
        logger.error(
            "review_archive_review_failed",
            agent="review",
            snapshot_id=snapshot.snapshot_id,
        )
        return {"final_response": DEGRADED_RESPONSE}

    # 7. 缓存完整工件（model_dump(mode="json") 保证 JSON 可序列化）
    #    严格失败顺序：缓存失败 → 返回降级，不写 DB。
    if not await set_cached_review(report_date, artifact.model_dump(mode="json")):
        logger.error(
            "review_cache_set_failed",
            agent="review",
            report_date=report_date,
        )
        return {"final_response": DEGRADED_RESPONSE}

    # 8. 持久化到 DB（仅 scheduler/manual 触发；普通用户访问不写公共报告）
    persisted = False
    if state.get("trigger_source") in {"scheduler", "manual"}:
        persisted = await _persist_review_report(
            report_date,
            artifact,
            ledger=ledger,
            shadow_audit=_shadow_audit_summary(generation, ledger),
            cross_period=await _compute_cross_period(trace, snapshot),
        )
    # 双保险：确认写库后才补发 review_done，预测由 PredictionConsumer 独立消费；
    # 旧串行断链（无总线）由 helper 显式告警。
    if persisted and state.get("trigger_source") in {"scheduler", "manual"}:
        await _publish_review_done_if_available(report_date)

    # C7/C9：run 结束把本次证据账本落到长期事实账本（附加动作，flag 关闭零回归）
    _persist_fact_ledger(ledger, report_date=report_date, as_of=snapshot.captured_at)

    # A-5 N2：附带结构化结果（sectors 确定性提取，供迭代评估端优先使用）
    # A2：发生了按需检索则回传证据账本（append-only），无检索不写空账本。
    # 例外：影子模式（review_research_shadow）即使本轮零检索也会返回空
    # EvidenceLedger，供 C7 FACT 落盘与审计；输出仍为 base synthesis。
    result: dict[str, object] = {
        "final_response": markdown,
        "sectors": _extract_review_sectors(markdown),
        # D14 口径1：agent 自报置信度（供迭代评估端判定 overconfidence，
        # 不用 GT 置信度——GT 置信度是标准答案可信度，非 agent 自报）。
        "confidence": trace.confidence,
    }
    if ledger is not None:
        result["evidence_ledger"] = ledger.to_state()
    if revision_sink:
        result["revision_events"] = revision_sink
    return result


# ============================================================================
# run_review — 事件驱动直接调用入口（Gap 2）
# ============================================================================


async def run_review(
    *,
    report_date: str,
    snapshot_kind: Literal["quick", "full"],
    trace_id: str,
    snapshot_override: MarketTraceSnapshot | None = None,
    persist: bool = True,
) -> ReviewRunResult:
    """收盘溯源直接调用入口（供 scheduler 和 trigger 端点使用）。

    与 run(state) 的区别：
    - run(state) 是 LangGraph 节点入口，返回 {"final_response": markdown}
    - run_review 是直接调用入口，返回 ReviewRunResult（含 status/metadata）

    snapshot_kind 决定使用 quick 还是 full 快照：
    - quick: 调用 build_quick_snapshot（腾讯实时行情，15:30 可用）
    - full:  调用 build_market_trace_snapshot（Tushare 完整数据；cron 18:30 触发，
      2026-09-03 组长裁决 20:30→18:30——若当日数据未全由既有降级/兜底处理）

    覆盖逻辑：snapshot_kind="quick" 时先检查是否已有 full 报告。
    如果已有 full，跳过持久化（quick 不覆盖 full），返回 status="skipped"。

    任务 7 Task 5 回放入口（向后兼容可选参数，默认值保持旧行为逐字节不变）：
    - ``snapshot_override``：用已归档的 ``MarketTraceSnapshot`` 代替实时 build_fn 与
      大盘取数（仍执行 ``validate_snapshot_discovery``）；
    - ``persist=False``：回放模式，跳过既有报告查询、快照/复盘归档、缓存写入、
      Node 写库、生产影子归档、scene 探针与长期事实落盘；仍跑 LLM/研究/影子全链，
      并返回可落盘的 ``five_questions`` / ``trace`` / ``snapshot`` / ``shadow_audit`` 等。
      用于历史回放与服务器端真实 LLM 影子全链验证，不写生产 DB/缓存/归档。

    B11/G11 修复：本函数体内有 `from ... import build_market_trace_snapshot` 等
    运行时 from-import，会绕过 iterate replay 的模块属性 patch；迭代闭环
    （iterate/run_case）回放必须显式拒绝本入口，防止未来接入时静默泄漏。
    """
    from aistock_agent.common.replay_mode import is_replay_mode

    if is_replay_mode():
        raise RuntimeError("run_review 禁止在 iterate 回放模式调用：请使用 run() 入口")

    logger.info(
        "run_review_start",
        report_date=report_date,
        snapshot_kind=snapshot_kind,
        trace_id=trace_id,
    )

    # 覆盖检查：quick 时如果已有 full 报告，跳过
    # 用 quiet 版：报告不存在(404)是常态（quick 先于 full 生成），静默返回 None，不打 error 噪音
    # 回放模式（persist=False）不查询生产已有报告，避免 Node API 依赖与只读干扰。
    if persist and snapshot_kind == "quick":
        existing = await node_api.get_analysis_report_quiet("review", report_date)
        if _is_full_report(existing):
            logger.info(
                "run_review_skipped_quick_overridden_by_full",
                report_date=report_date,
                trace_id=trace_id,
            )
            return ReviewRunResult(
                status="skipped",
                report_date=report_date,
                snapshot_kind=snapshot_kind,
                trace_id=trace_id,
                markdown="",
            )

    # 选择快照构建函数
    if snapshot_kind == "quick":
        from aistock_agent.domain.attribution.market_trace_snapshot import (
            build_quick_snapshot,
        )

        build_fn = build_quick_snapshot
    else:
        from aistock_agent.domain.attribution.market_trace_snapshot import (
            build_market_trace_snapshot,
        )

        build_fn = build_market_trace_snapshot

    # 冻结事实快照：回放模式直接使用归档快照（不触网 build / 大盘取数）
    if snapshot_override is not None:
        snapshot = snapshot_override
    else:
        try:
            snapshot = await build_fn(report_date)
        except Exception as e:
            logger.error(
                "run_review_snapshot_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return ReviewRunResult(
                status="degraded",
                report_date=report_date,
                snapshot_kind=snapshot_kind,
                trace_id=trace_id,
                markdown=DEGRADED_RESPONSE,
            )

    # 校验 + 归档
    try:
        validate_snapshot_discovery(snapshot)
    except ValueError as e:
        logger.error(
            "run_review_discovery_validation_failed",
            error=str(e),
            exc_info=True,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=DEGRADED_RESPONSE,
        )

    # 归档只针对「本次新构建的快照」：facts 文件用 open("x") 不可覆盖，
    # 重跑/回填传入 snapshot_override 时该快照本就来自归档（文件已存在），
    # 再次写入会抛 FileExistsError 把整次重跑误判为 degraded（2026-12-19 生产事故）。
    if persist and snapshot_override is None:
        try:
            archive_market_trace_snapshot(snapshot)
        except Exception as e:
            logger.error(
                "run_review_archive_snapshot_failed",
                error=str(e),
                exc_info=True,
                trace_id=trace_id,
            )
            return ReviewRunResult(
                status="degraded",
                report_date=report_date,
                snapshot_kind=snapshot_kind,
                trace_id=trace_id,
                markdown=DEGRADED_RESPONSE,
            )

    # discovery 为空时构造空 trace；异动闸门放行未分类异动时继续走 LLM 归因。
    discovery_status = snapshot.phenomenon_discovery.status
    anomaly_assessment = _anomaly_gate_assessment(snapshot)
    if discovery_status in {"no_phenomenon", "insufficient_data"} and anomaly_assessment is None:
        trace = MarketTraceResult(
            schema_version="1.1",
            attribution_status=(
                "not_applicable" if discovery_status == "no_phenomenon" else "insufficient"
            ),
            candidates=[],
            primary_chain_id=None,
            alternative_chain_id=None,
            confidence="low",
            unresolved_questions=_readiness_questions(
                snapshot.phenomenon_discovery,
                snapshot.missing_fields,
            ),
        )
    else:
        trace = None

    # LLM 推理 + 校验（A2：flag 开启时先按需搜索，再汇总裁决；关闭时单次生成）
    ledger: EvidenceLedger | None = None
    revision_sink: list[dict[str, object]] = []
    search_sources: dict[str, SourceRecord] | None = None
    generation: _ReviewGenerationResult | None = None
    try:
        if trace is None:
            # 统一配置见 _build_trace_llm（8-13 事故：deepseek thinking 占满
            # max_tokens → 空输出 → EOF → 整份降级，run_review 曾遗漏此配置）。
            llm = _build_trace_llm()
            generation = _coerce_generation(await _generate_trace_entry(llm, snapshot))
            trace = generation.trace
            ledger = generation.ledger
            # 证据源（增强 + 渲染/工件共用）：仅 A2 完整开启才放行；影子模式的账本
            # 只进 evidence_ledger 供 C7 FACT/审计，不得进 artifact/markdown，否则
            # 影子输出会偏离 A2 关闭基线。
            search_sources = _enhancement_search_sources(ledger)
            if _enhancement_plan() is not None:
                trace = await _enhance_with_context(
                    trace,
                    snapshot,
                    llm,
                    extra_sources=search_sources,
                    revision_sink=revision_sink,
                )
        else:
            validate_trace_against_snapshot(trace, snapshot)
    except Exception as e:
        logger.error(
            "run_review_trace_validation_failed",
            error=str(e),
            exc_info=True,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=DEGRADED_RESPONSE,
        )

    # 渲染 + 构造 artifact（预测已退役：run_review 不再内联 run_predict，
    # 由 ReviewFullConsumer 在 status=ok 时发布 review_done 驱动预测，T2 已实现）
    # Spec Cbis：校验通过后附着渠道B场景确认（探针失败降级，不阻断渲染）。
    # 回放模式跳过 scene 探针（可能触网），不让回放依赖生产 Node API。
    if persist:
        await _attach_scene_confirmations(trace, report_date)
    markdown = render_market_trace_markdown(trace, snapshot, extra_sources=search_sources)
    # 回放模式不写生产 RunArchive（影子产物由回放脚本自行落盘）。
    if persist and generation is not None:
        _archive_review_shadow(
            generation,
            trace=trace,
            snapshot=snapshot,
            baseline_markdown=markdown,
            report_date=report_date,
            search_sources=search_sources,
        )
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown=markdown,
        trace_summary=_extract_trace_summary(markdown),
        sectors=_extract_review_sectors(markdown),
        prediction=None,
        search_sources=search_sources,
        local_revisions=revision_sink or None,
        # 任务 7 Task 4：独立反证结果挂到主链 artifact（影子全链门控，默认 None）。
        refutation=generation.shadow_refutation if generation is not None else None,
    )

    # REVIEW-03：lineage 必须在写缓存前附着，否则缓存里丢 judgment_id。
    # 回放模式不触网解析上游父报告，使用确定性本地血缘（parent_status=parent_missing）。
    if persist:
        await _ensure_review_lineage(artifact, report_date)
    else:
        _attach_replay_lineage(artifact, report_date)

    # ---- 回放模式（persist=False）：不归档/不缓存/不写库，直接产出可落盘内容 ----
    if not persist:
        shadow_audit = _shadow_audit_summary(generation, ledger)
        cross_period = await _compute_cross_period(trace, snapshot)
        card = await _render_review_card(artifact)
        notification = await _render_review_notification(artifact)
        content = _build_review_report(
            artifact,
            card=card,
            five_questions_extra={"notification": notification},
            ledger=ledger,
            shadow_audit=shadow_audit,
            cross_period=cross_period,
        )
        raw_five_questions = content.get("five_questions")
        five_questions: dict[str, object] | None = (
            raw_five_questions if isinstance(raw_five_questions, dict) else None
        )
        refutation_payload = (
            generation.shadow_refutation if generation is not None else None
        )
        logger.info(
            "run_review_replay_done",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            local_revisions=len(revision_sink),
            evidence_searches=len(ledger.entries) if ledger is not None else 0,
        )
        return ReviewRunResult(
            status="ok",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=markdown,
            five_questions=five_questions,
            trace=trace.model_dump(mode="json"),
            snapshot=snapshot.model_dump(mode="json"),
            shadow_audit=shadow_audit,
            refutation=refutation_payload if isinstance(refutation_payload, dict) else None,
            ledger_entries=len(ledger.entries) if ledger is not None else 0,
            tokens=_replay_tokens(generation),
        )

    # 归档 + 缓存
    if not archive_review(markdown, snapshot.snapshot_id, report_date=report_date):
        logger.error(
            "run_review_archive_review_failed",
            snapshot_id=snapshot.snapshot_id,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=DEGRADED_RESPONSE,
        )

    if not await set_cached_review(report_date, artifact.model_dump(mode="json")):
        logger.error(
            "run_review_cache_set_failed",
            report_date=report_date,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=DEGRADED_RESPONSE,
        )

    # 节点 14（任务 7 收尾）：验证上一交易日 review 研判；读取/校验失败只省略
    # 加性字段，绝不阻断本次复盘落库。
    judgment_verification = await _compute_judgment_verification(
        report_date, snapshot, trace
    )
    # 持久化到 DB：未确认写库不得返回 ok，否则 ReviewFullConsumer 会发布
    # review_done，晚报/预测读到不存在的复盘（2026-11-20 事故）。
    persisted = await _persist_review_report(
        report_date,
        artifact,
        data_source=f"review_agent_{snapshot_kind}",
        ledger=ledger,
        shadow_audit=_shadow_audit_summary(generation, ledger),
        cross_period=await _compute_cross_period(trace, snapshot),
        judgment_verification=judgment_verification,
    )
    if not persisted:
        logger.error(
            "run_review_persist_failed_status_degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=markdown,
        )

    # 预测记录落库已退役（PR-A/T4）：run_review 不再内联写预测，
    # 由 ReviewFullConsumer 发布 review_done → PredictionConsumer 完成（T2 已实现）。
    # run_review 自身不发布 review_done（ReviewFullConsumer status=ok 时发布）。

    # C7/C9：run 结束把本次证据账本落到长期事实账本（附加动作，flag 关闭零回归）
    _persist_fact_ledger(ledger, report_date=report_date, as_of=snapshot.captured_at)

    logger.info(
        "run_review_done",
        status="ok",
        report_date=report_date,
        snapshot_kind=snapshot_kind,
        trace_id=trace_id,
        # A2：本入口无 AgentState 回传通道，账本以结构化日志留痕（query/时间见 each entry）
        local_revisions=len(revision_sink),
        evidence_searches=len(ledger.entries) if ledger is not None else 0,
        evidence_queries=[e.query for e in (ledger.entries if ledger is not None else ())],
    )
    return ReviewRunResult(
        status="ok",
        report_date=report_date,
        snapshot_kind=snapshot_kind,
        trace_id=trace_id,
        markdown=markdown,
    )


def _is_full_report(report: dict[str, object] | None) -> bool:
    """检查已存在的 review 报告是否为 full 版（data_source 含 'full'）。"""
    if not report or not isinstance(report, dict):
        return False
    data_source = str(report.get("data_source") or "")
    return "full" in data_source
