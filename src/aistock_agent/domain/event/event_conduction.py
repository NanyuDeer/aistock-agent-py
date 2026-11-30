"""事件传导分析执行服务

提供可复用的事件执行函数，供 scheduler 和手动 Morning 入口共同调用。
不依赖 scheduler 的私有函数，也不让 API route 复制整段 state 构造。

核心函数：
- ``run_single_event_conduction``：执行单个事件的传导分析
- ``run_event_conduction_batch``：并行执行多个事件，单个失败不阻断其他
"""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import date
from typing import cast

import structlog

from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState

logger = structlog.get_logger()

# 已知的降级/空消息文案——出现这些则视为失败
_DEGRADED_RESPONSES: frozenset[str] = frozenset({
    "事件分析暂时不可用，请稍后重试",
    "请提供需要分析的事件描述。",
})


@dataclass
class AnalysisReportPayload:
    """事件传导分析内容载体 — 供 GI 使用。

    仅包含 event_conduction Agent 已生成的分析内容字段，
    不包含 success/cached/persisted/error 等任务状态字段。
    """

    event_id: str
    summary: str
    original_event: str
    impact_industries: list[str]
    impact_chain: list[dict[str, object]]
    key_variables: list[dict[str, object]]
    mechanism: str
    investment_rating: str
    investment_conclusion: str


@dataclass
class EventConductionResult:
    """单个事件传导分析的状态结果。"""

    success: bool
    event_id: str
    title: str
    event_generated: bool
    persisted: bool = False
    cached: bool = False
    error: str | None = None
    error_type: str | None = None
    # 第三阶段：event_scope=STOCK 被入口过滤（未执行 event_agent.run），
    # 与"真实失败"区分——不进入 GI、不计入传导失败统计的语义由调用方按需处理。
    event_conduction_skipped: bool = False
    # 重大事件时间线（spec §6.2）：传导阶段标记（"pre"/"post"）；未来事件守卫置 "pre"
    event_conduction_phase: str | None = None


@dataclass
class EventConductionOutput:
    """事件传导分析的完整输出：状态 + 分析内容。

    status: 任务状态（success/persisted/cached/error 等）。
    analysis_report: 分析内容（仅成功时有值），供 GI 等下游消费。
    """

    status: EventConductionResult
    analysis_report: AnalysisReportPayload | None = None


def _build_event_message(event: dict[str, object]) -> str:
    """从 major_event dict 构建用户消息文本。"""
    title = str(event.get("title", "未知事件"))
    summary = str(event.get("summary", ""))
    url = str(event.get("url", ""))
    # 数据源显式来源名（如"外盘行情"）：拼入消息文本，LLM 理解阶段直接沿用，
    # 避免外盘等无 URL 行情事件判不出媒体名恒显示"未知来源"（2026-09-24）。
    source_name = str(event.get("source_name") or "").strip()

    user_message = f"请分析以下重大事件：{title}"
    if source_name:
        user_message += f"\n\n事件来源：{source_name}"
    if summary:
        user_message += f"\n\n事件概述：{summary}"
    if url:
        user_message += f"\n\n原文链接：{url}"
    return user_message


def _is_degraded(final_response: str, analysis_reports: dict[str, object]) -> bool:
    """判断 event_agent.run() 返回是否为降级/失败。

    优先使用显式状态 ``event_generated``，仅在缺失时回退到文案检查。
    """
    # 显式状态优先
    if "event_generated" in analysis_reports:
        return not bool(analysis_reports["event_generated"])
    # 回退检查（兼容旧版缓存）
    if final_response in _DEGRADED_RESPONSES:
        return True
    if not analysis_reports:
        return True
    return False


async def run_single_event_conduction(
    event: dict[str, object],
) -> EventConductionOutput:
    """执行单个事件的传导分析。

    构建事件消息 → 调用 event_agent.run() → 返回结构化结果。
    供 scheduler 和手动 Morning 入口共同调用。

    只读取 event_agent 返回的显式状态字段（event_generated/event_persisted/event_id），
    **禁止**通过 final_response 非空或虚构字段推断成功。

    Args:
        event: major_event dict，含 title/summary/url

    Returns:
        EventConductionOutput（status + analysis_report）
    """
    title = str(event.get("title", "")).strip()
    if not title:
        return EventConductionOutput(
            status=EventConductionResult(
                success=False,
                event_id="",
                title="",
                event_generated=False,
                persisted=False,
                error="event has empty title, skipped",
            ),
        )

    # ── 第三阶段：event_scope 入口保护（多入口统一防护点）──
    # scraper/pipeline/scheduler 兜底/routes 手动触发都汇聚到本函数；
    # 进入 event_agent.run() 之前检查 event_scope：STOCK 事件不执行传导，
    # 事件仍保留在事件库（event_scrape），event_scope 继续作为个股情报标记。
    # event_scope 缺失（历史数据/手动触发无此字段）→ 默认 UNKNOWN 放行，不阻断未知事件。
    event_scope = str(event.get("event_scope", "UNKNOWN") or "UNKNOWN")
    if event_scope == "STOCK":
        event_id = str(event.get("event_id", ""))
        logger.info(
            "EVENT_CONDUCTION_FILTER",
            event_id=event_id,
            title=title[:50],
            event_scope=event_scope,
            action="skip_conduction",
            reason="stock_event",
        )
        return EventConductionOutput(
            status=EventConductionResult(
                success=False,
                event_id=event_id,
                title=title,
                event_generated=False,
                persisted=False,
                error="stock event conduction skipped",
                error_type="stock_event_skipped",
                event_conduction_skipped=True,
            ),
        )

    logger.info("event_conduction_start", title=title[:50])

    # ── 重大事件时间线（spec §6.2 红线，design-debate A6 裁决）：未来事件守卫 ──
    # scheduled/upcoming 事件绝不被当作已发生事件传导（Pre 双套分析属 P2 未落地），
    # 标记 event_conduction_phase="pre" 后跳过（success=False + skipped=True，
    # _to_gi_events 过滤不进入 GI）。status 仅由物化回填（开关开启时才有），
    # 缺省 None = 未物化 → 走旧路径（翻转前行为逐字节不变）。
    app_event_status = str(event.get("app_event_status") or "").strip()
    if app_event_status in ("scheduled", "upcoming"):
        pre_event_id = str(event.get("app_event_id") or "").strip()
        logger.info(
            "EVENT_CONDUCTION_FILTER",
            event_id=pre_event_id or title[:30],
            title=title[:50],
            action="skip_conduction",
            reason="future_event_pre_phase",
            event_status=app_event_status,
        )
        return EventConductionOutput(
            status=EventConductionResult(
                success=False,
                event_id=pre_event_id,
                title=title,
                event_generated=False,
                persisted=False,
                error="future event pre-conduction phase (P2 双套未落地，跳过已发生传导)",
                error_type="future_event_pre_phase",
                event_conduction_skipped=True,
                event_conduction_phase="pre",
            ),
        )

    user_message = _build_event_message(event)
    # 重大事件时间线（spec §4.2/§5A.3）：app-api 权威 event_id 优先作传导隔离键；
    # 缺省回退既有 evt_md5（execution_id 语义），历史行为逐字节不变。
    app_event_id = str(event.get("app_event_id") or "").strip()
    event_id = app_event_id or f"evt_{hashlib.md5(user_message.encode()).hexdigest()[:8]}"

    # 来源元数据：从 major_events 的 url 字段提取，通过 state.analysis_reports.event_source
    # 传递给 event agent，使后者能在 event_meta.source 中落库真实来源 URL。
    event_source = str(event.get("url", ""))

    state: AgentState = {
        "messages": [{"role": "user", "content": user_message}],
        "session_id": f"event_{date.today().isoformat()}_{title[:20]}",
        "user_id": None,
        "favorites": [],
        "intent": "event",
        "symbol": None,
        "tag_code": None,
        "analysis_reports": {
            # 来源元数据 + P0.5 收口：把 app-api 权威 id/status 注入 state，供 worker
            # 持久化时优先消费（spec §4.3 全链贯穿；worker event_meta.eventId 优先读此）
            "event_source": event_source,
            "event_id": event_id,
            "event_status": app_event_status,
        },
        "final_response": None,
    }

    try:
        # 延迟 import 避免循环依赖
        from aistock_agent.agents.workers import event as event_agent

        result = await event_agent.run(state)
        analysis_reports = result.get("analysis_reports", {})
        if not isinstance(analysis_reports, dict):
            analysis_reports = {}

        # ── 第四阶段：Agent 内部判定纯个股事件并跳过传导 → 显式 skip 输出 ──
        # 不当作异常/失败：success=true（run 完成，非错误），但 event_conduction_skipped=true，
        # analysis_report=None（不提取 payload）→ 下游 _to_gi_events 过滤，不进 GI。
        if bool(analysis_reports.get("event_conduction_skipped", False)):
            skip_event_id = str(analysis_reports.get("event_id", event_id))
            logger.info(
                "EVENT_CONDUCTION_FILTER",
                event_id=skip_event_id,
                title=title[:50],
                action="skip_conduction",
                reason="stock_only_event",
            )
            return EventConductionOutput(
                status=EventConductionResult(
                    success=True,
                    event_id=skip_event_id,
                    title=title,
                    event_generated=False,
                    persisted=False,
                    cached=False,
                    error="stock only event conduction skipped",
                    error_type="stock_only_event_skipped",
                    event_conduction_skipped=True,
                ),
            )

        # 只读显式状态字段，不推断
        event_generated = bool(analysis_reports.get("event_generated", False))
        persisted = bool(analysis_reports.get("event_persisted", False))
        cached = bool(analysis_reports.get("event_cached", False))
        # event_id 优先从 agent 返回获取（缓存命中时可能不同）
        agent_event_id = str(analysis_reports.get("event_id", event_id))
        # P1-2：GI 输入 = 已确认落库事件 —— 落库失败的事件不计成功
        success = event_generated and persisted

        event_error = analysis_reports.get("event_error")
        persist_error = analysis_reports.get("event_persist_error")
        error_msg: str | None = None
        error_type: str | None = None
        if not success:
            if persist_error:
                error_msg = str(persist_error)
                error_type = "persist_failed"
            elif isinstance(event_error, dict):
                error_msg = str(event_error)
                error_type = f"{event_error.get('stage', 'unknown')}_failed"
            else:
                error_msg = "event agent did not generate a valid report"

        logger.info(
            "event_conduction_done",
            title=title[:50],
            event_generated=event_generated,
            persisted=persisted,
            cached=cached,
            success=success,
        )

        status = EventConductionResult(
            success=success,
            event_id=agent_event_id,
            title=title,
            event_generated=event_generated,
            persisted=persisted,
            cached=cached,
            error=error_msg,
            error_type=error_type,
        )

        # ── 提取分析内容供 GI 使用 ──
        analysis_report = _extract_analysis_payload(analysis_reports, agent_event_id, user_message)

        return EventConductionOutput(status=status, analysis_report=analysis_report)
    except Exception as e:
        logger.error(
            "event_conduction_failed",
            title=title[:50],
            error=str(e),
            exc_info=True,
        )
        return EventConductionOutput(
            status=EventConductionResult(
                success=False,
                event_id=event_id,
                title=title,
                event_generated=False,
                persisted=False,
                error=str(e),
                error_type=type(e).__name__,
            ),
        )


async def run_event_conduction_batch(
    major_events: list[dict[str, object]],
    *,
    per_event_timeout: float | None = None,
    max_parallel: int | None = None,
) -> list[EventConductionOutput]:
    """并行执行多个事件的传导分析（P0-2：单事件超时隔离，不再整批取消）。

    使用 asyncio.gather(return_exceptions=True) — 单事件失败/异常被隔离：
    1. 正常路径：run_single_event_conduction 内部 try-catch 捕获业务异常，
       返回 EventConductionOutput(status=EventConductionResult(success=False))。
    2. per_event_timeout（秒）：每个事件独立超时，超时只取消该事件，
       error_type="TimeoutError"；**不取消其他事件**，已完成事件正常进入 persist。
    3. 防御路径：gather 的 return_exceptions=True 兜底任何未被内部捕获的异常
       （如取消、意外的非业务异常），保证不会因单个事件中断整个批次。
    4. 最终结果统一映射为 EventConductionOutput（异常→success=False），
       顺序与输入事件一一对应。

    Args:
        major_events: major_event dict 列表
        per_event_timeout: 单事件超时秒数；None 表示不设超时（兼容手动入口）
        max_parallel: 同时在跑的事件数上限；None 时取
            ``settings.event_conduction_max_parallel``（默认 6）。
            每个事件内部还要串行跑 5 个 LLM 调用，不设上限时收盘全量 100+ 事件
            会在同一秒把数百个请求打到上游 relay，触发 "No available channel"
            503 并让整批事件永久丢弃（2026-11-30 事故）。

    Returns:
        与输入等长的 EventConductionOutput 列表，顺序对应输入事件；
        success=True 表示分析完成且已确认落库。
    """
    if not major_events:
        return []

    limit = max_parallel if max_parallel is not None else settings.event_conduction_max_parallel
    semaphore = asyncio.Semaphore(max(1, limit))

    async def _run_one(event: dict[str, object]) -> EventConductionOutput:
        async with semaphore:
            if per_event_timeout is None:
                return await run_single_event_conduction(event)
            try:
                return await asyncio.wait_for(
                    run_single_event_conduction(event),
                    timeout=per_event_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "event_conduction_item_timeout",
                    title=str(event.get("title", ""))[:50],
                    timeout_seconds=per_event_timeout,
                )
                return EventConductionOutput(
                    status=EventConductionResult(
                        success=False,
                        event_id="",
                        title=str(event.get("title", "")),
                        event_generated=False,
                        persisted=False,
                        error=f"event conduction timed out after {per_event_timeout}s",
                        error_type="TimeoutError",
                    ),
                )

    tasks = [_run_one(event) for event in major_events]
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)
    return [_as_result(r, event) for r, event in zip(raw_results, major_events)]


def _as_result(raw: object, event: dict[str, object]) -> EventConductionOutput:
    """将 gather 原始结果（EventConductionOutput 或异常）统一映射为 EventConductionOutput。"""
    if isinstance(raw, EventConductionOutput):
        return raw
    if isinstance(raw, BaseException):
        logger.warning(
            "event_conduction_item_unexpected_exception",
            title=str(event.get("title", ""))[:50],
            error=str(raw),
        )
        return EventConductionOutput(
            status=EventConductionResult(
                success=False,
                event_id="",
                title=str(event.get("title", "")),
                event_generated=False,
                persisted=False,
                error=f"unexpected exception: {raw}",
                error_type=type(raw).__name__,
            ),
        )
    # 理论不可达：run_single_event_conduction 恒返回 EventConductionOutput
    return EventConductionOutput(
        status=EventConductionResult(
            success=False,
            event_id="",
            title=str(event.get("title", "")),
            event_generated=False,
            persisted=False,
            error=f"unexpected result type: {type(raw).__name__}",
            error_type="UnexpectedResultType",
        ),
    )


# ── 分析内容提取 ──


def _extract_analysis_payload(
    analysis_reports: dict[str, object],
    event_id: str,
    user_message: str,
) -> AnalysisReportPayload:
    """从 agent 返回的 analysis_reports 中提取 GI 所需的完整分析字段。

    对应 _extract_event_input() 的 DB 路径提取逻辑，
    但数据来源为 event_agent.run() 返回的内存 analysis_reports，
    而非 PostgreSQL 落库后的 content JSONB。
    """
    understanding = analysis_reports.get("event_understanding")
    transmission = analysis_reports.get("event_transmission")
    investment = analysis_reports.get("event_investment")

    # summary: event_understanding.summary
    summary = ""
    if isinstance(understanding, dict):
        summary = str(understanding.get("summary", ""))

    # mechanism: event_transmission.mechanism
    mechanism = ""
    if isinstance(transmission, dict):
        mechanism = str(transmission.get("mechanism", ""))

    # impact_chain: event_transmission.chain[] → [{industry, direction, impact_strength}]
    impact_chain: list[dict[str, object]] = []
    impact_industries: list[str] = []
    if isinstance(transmission, dict):
        raw_chain = transmission.get("chain", [])
        if isinstance(raw_chain, list):
            for item in raw_chain:
                if not isinstance(item, dict):
                    continue
                industry = str(item.get("industry", ""))
                if not industry:
                    continue
                impact_chain.append({
                    "industry": industry,
                    "direction": str(item.get("direction", "")),
                    "impact_strength": (
                        float(item.get("impactStrength", 0))
                        if item.get("impactStrength") is not None
                        else 0.0
                    ),
                })
            # 从 chain[] 提取行业名称去重
            impact_industries = list({
                cast(str, c["industry"]) for c in impact_chain if isinstance(c, dict)
            })

    # key_variables: event_transmission.variables[] → [{name, direction, strength}]
    key_variables: list[dict[str, object]] = []
    if isinstance(transmission, dict):
        raw_vars = transmission.get("variables", [])
        if isinstance(raw_vars, list):
            for v in raw_vars:
                if not isinstance(v, dict):
                    continue
                key_variables.append({
                    "name": str(v.get("name", "")),
                    "direction": str(v.get("direction", "")),
                    "strength": (
                        float(v.get("strength", 0))
                        if v.get("strength") is not None
                        else 0.0
                    ),
                })

    # investment_rating: event_investment.rating
    investment_rating = ""
    if isinstance(investment, dict):
        investment_rating = str(investment.get("rating", ""))

    # investment_conclusion: event_investment.conclusion
    investment_conclusion = ""
    if isinstance(investment, dict):
        investment_conclusion = str(investment.get("conclusion", ""))

    return AnalysisReportPayload(
        event_id=event_id,
        summary=summary,
        original_event=user_message,
        impact_industries=impact_industries,
        impact_chain=impact_chain,
        key_variables=key_variables,
        mechanism=mechanism,
        investment_rating=investment_rating,
        investment_conclusion=investment_conclusion,
    )
