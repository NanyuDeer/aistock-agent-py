"""Morning Agent — 晨报宏观分析（最高优先级） · 层2编排

模式：create_react_agent，LLM 自主决定搜索策略
工具集：tavily_finance_search, get_global_markets, get_cls_news
缓存：Redis TTL=2小时（通过 services.cache → RedisPool 单例）
归档：docs/agent-outputs/morning/YYYY-MM-DD-HHMM-briefing.md
持久化：Node.js /internal/analysis-reports（公共报告，user_id=null）

双层输出：display_report（summary/details/stocks/risks）+ podcast_brief + schema_version
读取侧兼容：缓存中的旧纯文本自动包装为 schema_version="1.0" 双层结构。

流式：由 graph 层 ``astream_events(v2)`` 自动提供，agent 不关心传输协议。
"""

import asyncio
import hashlib
import json
import re
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import structlog
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.workers.morning_briefing import build_morning_envelope
from aistock_agent.agents.workers.morning_t1 import (
    Searcher,
    Writer,
    parse_writer_json,
    run_morning_t1,
)
from aistock_agent.common.archiver import archive_morning
from aistock_agent.common.run_archive import run_archive_path, write_run_archive
from aistock_agent.config import settings
from aistock_agent.domain.briefing.morning_persister import persist_morning_report
from aistock_agent.domain.market.sentiment_temp import (
    build_morning_sentiment_context,
    load_latest_sentiment,
)
from aistock_agent.memory.cache.cache import (
    get_cached_briefing,
    release_cached_market_push_sent,
    set_cached_briefing,
    try_set_cached_market_push_sent,
)
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.projection.dual_layer import (
    build_dual_layer_report,
    ensure_dual_layer,
    is_degraded_report,
    report_details,
)
from aistock_agent.prompts.workers.morning import (
    MAJOR_EVENTS_CONTEXT_PLACEHOLDER,
    MORNING_PROMPT,
    SENTIMENT_ICE_CONTEXT_PLACEHOLDER,
)
from aistock_agent.prompts.workers.morning_t1 import T1_WRITER_SYSTEM_PROMPT
from aistock_agent.research.contracts.artifact import ArtifactRelation, ParentStatus
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
)
from aistock_agent.research.lineage import (
    ParentSpec,
    extract_judgment_id,
    resolve_persisted_parents,
)
from aistock_agent.research.on_demand_search import as_of_date
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.research.token_meter import meter_kwargs
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.market_tools import get_global_markets
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.tools.registry import get_tools
from aistock_agent.tools.search_tools import search_finance_news
from aistock_agent.utils.date import (
    is_trading_day,
    prev_trading_day,
    resolve_report_date,
)
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.output_parser import extract_major_events, parse_event_output

logger = structlog.get_logger()

# C11 阶段 2：按能力维度声明工具集（与 morning category 取交集）。
# 外盘行情 + 新闻资讯；阶段 1 的 morning 全集恰好覆盖这两类能力。
TOOL_CAPABILITIES: tuple[str, ...] = ("news", "quote")

# 双层输出（ensure_dual_layer / report_details / validate_podcast_brief /
# build_dual_layer_report / is_degraded_report）+ 日期解析（resolve_report_date）
# 已抽离到 services/dual_layer.py 与 utils/date.py（P1 共享逻辑抽离，零行为变化）。


async def _run_agent_once(
    system_prompt: str,
    recursion_limit: int,
) -> dict[str, object]:
    """单次执行 morning agent 并构建双层报告。

    封装 create_react_agent 调用、parse_event_output 解析、build_dual_layer_report 构建。
    参数化 recursion_limit 供 _invoke_morning_agent 重试时调整。

    Args:
        system_prompt: 系统提示词（已替换 {{DATE}} 等占位符）。
        recursion_limit: LangGraph recursion_limit。

    Returns:
        标准化双层报告 dict。
    """
    llm = get_deep_think()
    tools = get_tools("morning", capabilities=TOOL_CAPABILITIES)
    agent = create_react_agent(llm, tools)

    # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
    with tool_policy_scope("morning_agent"):
        result = await agent.ainvoke(
            {"messages": [SystemMessage(content=system_prompt)]},
            config={"recursion_limit": recursion_limit},
        )

    display_report, podcast_brief = parse_event_output(result.get("messages", []))
    raw_text = extract_final_ai_response(result.get("messages", []))
    return build_dual_layer_report(display_report, podcast_brief, raw_text)


async def _invoke_morning_agent(system_prompt: str) -> dict[str, object]:
    """调用 morning agent，降级时重试一次。

    策略：
    1. 首次 recursion_limit=50（与原逻辑一致）
    2. 若 is_degraded_report 判定降级，重试 recursion_limit=80
    3. 重试仍降级则返回降级报告（由 run() 决定是否 persist/cache）

    morning agent 每天仅 1 次调度，重试增加的 LLM 成本可接受。

    Args:
        system_prompt: 系统提示词（已替换 {{DATE}} 等占位符）。

    Returns:
        标准化双层报告 dict（首次成功 / 重试成功 / 重试仍降级）。
    """
    # 首次尝试：recursion_limit=50
    report = await _run_agent_once(system_prompt, recursion_limit=50)
    if not is_degraded_report(report):
        logger.info("morning_agent_success_first_try")
        return report

    logger.warning("morning_agent_degraded_first_try", reason="retrying with higher limit")

    # 重试：recursion_limit=80
    report = await _run_agent_once(system_prompt, recursion_limit=80)
    if not is_degraded_report(report):
        logger.info("morning_agent_success_on_retry")
        return report

    logger.warning("morning_agent_degraded_after_retry")
    return report


# ─── 市场事件推送模块 ────────────────────────────────────────────

_MARKET_EVENT_MARKER_RE = re.compile(
    r"<!--MARKET_EVENT_PUSHES_START-->\s*(.*?)\s*<!--MARKET_EVENT_PUSHES_END-->",
    re.DOTALL,
)

_REQUIRED_EVENT_FIELDS = {"market", "direction", "indices", "cause"}


def _parse_market_event_pushes(details: str) -> list[dict[str, object]]:
    """从晨报 details 中解析 MARKET_EVENT_PUSHES 结构化事件。

    Returns:
        解析成功返回事件字典列表；标记缺失或解析失败返回空列表。
    """
    match = _MARKET_EVENT_MARKER_RE.search(details)
    if not match:
        return []

    try:
        events = json.loads(match.group(1))
    except (json.JSONDecodeError, TypeError):
        logger.warning("market_event_pushes_parse_failed")
        return []

    if not isinstance(events, list):
        return []

    result: list[dict[str, object]] = []
    for e in events:
        if not isinstance(e, dict):
            continue
        # 必须包含核心字段
        if not _REQUIRED_EVENT_FIELDS.issubset(e.keys()):
            continue
        # cause 不能为空
        if not str(e.get("cause", "")).strip():
            continue
        result.append(e)

    return result


def _filter_market_events(
    events: list[dict[str, object]],
    up_threshold: float,
    down_threshold: float,
    max_pushes: int,
) -> list[dict[str, object]]:
    """程序侧过滤：阈值 + 来源证据 + confidence + 数量上限。

    仅保留同时满足以下条件的事件：
    1. indices 中 max(|change_pct|) >= up_threshold(涨) 或 <= down_threshold(跌)
    2. evidence_url 或 evidence_summary 至少有一个不为空
    3. cause 不为空
    4. confidence == "high"
    """
    filtered: list[dict[str, object]] = []

    for event in events:
        indices = event.get("indices")
        if not isinstance(indices, list):
            continue

        direction = str(event.get("direction", "")).lower()
        # 非 up/down → 过滤
        if direction not in ("up", "down"):
            continue

        # 按 direction 方向取对应的极值
        if direction == "up":
            # 涨 → 取最大正数
            pct = 0.0
            for idx in indices:
                if isinstance(idx, dict):
                    v = idx.get("change_pct")
                    if isinstance(v, int | float):
                        pct = max(pct, float(v))
            if pct < up_threshold:
                continue
        else:  # down
            # 跌 → 取最小负数（绝对值最大）
            pct = 0.0
            for idx in indices:
                if isinstance(idx, dict):
                    v = idx.get("change_pct")
                    if isinstance(v, int | float):
                        pct = min(pct, float(v))
            if pct > down_threshold:  # down_threshold 为负数，如 -1.5
                continue

        # 来源证据：url 或 summary 至少有一个不为空
        evidence_url = str(event.get("evidence_url", "")).strip()
        evidence_summary = str(event.get("evidence_summary", "")).strip()
        if not evidence_url and not evidence_summary:
            continue

        # cause 不能为空
        if not str(event.get("cause", "")).strip():
            continue

        # confidence 必须是 high
        confidence = str(event.get("confidence", "")).lower()
        if confidence != "high":
            continue

        filtered.append(event)

    return filtered[:max_pushes]


def _make_event_hash(market: str, title: str, cause: str) -> str:
    """生成事件幂等哈希（MD5 前 12 位），基于 market + title + cause。"""
    raw = f"{market}|{title}|{cause}"
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def _build_indices_str(indices: object) -> str:
    """将 indices 列表转换为逗号分隔的名称字符串，如 "纳斯达克,标普500"。"""
    if not isinstance(indices, list):
        return ""
    names = []
    for idx in indices:
        if isinstance(idx, dict):
            name = idx.get("name")
            if name:
                names.append(str(name))
    return ",".join(names)


def _max_change_pct(indices: object, direction: object) -> float:
    """从 indices 中提取与 direction 方向一致的 max |change_pct|。"""
    if not isinstance(indices, list):
        return 0.0
    pcts = []
    for idx in indices:
        if isinstance(idx, dict):
            pct = idx.get("change_pct")
            if isinstance(pct, int | float):
                pcts.append(float(pct))
    if not pcts:
        return 0.0
    # 涨 → 取最大正数；跌 → 取最小负数
    if str(direction).lower() == "up":
        return max(pcts)
    return min(pcts)


async def _dispatch_market_event_push(
    event: dict[str, object],
    event_hash: str,
) -> None:
    """分发单条市场事件推送到 Node.js Internal API（fire-and-forget）。

    幂等流程：调用方已通过 SET NX 预占 → 此处分发
    → 成功：保留预占键
    → 失败（返回 None 或异常）：释放预占键，允许缓存命中补发。

    推送失败不影响晨报主链路。
    """
    market = str(event.get("market", ""))
    title = str(event.get("title", ""))

    try:
        indices_str = _build_indices_str(event.get("indices"))
        change_pct = _max_change_pct(
            event.get("indices"),
            event.get("direction"),
        )

        payload: dict[str, object] = {
            "market": market,
            "direction": event.get("direction", ""),
            "indices": indices_str,
            "change_pct": change_pct,
            "cause": event.get("cause", ""),
            "evidence_url": event.get("evidence_url", ""),
            "evidence_summary": event.get("evidence_summary", ""),
            "title": title,
            "event_time": event.get("event_time", ""),
        }

        result = await node_api.post("/internal/push/market-event", payload)
        # result.get("ok") 为 True 表示至少一个通道成功投递
        if result is not None and result.get("ok") is True:
            logger.info(
                "market_event_push_sent",
                market=market,
                title=title[:50],
                event_hash=event_hash,
            )
        else:
            # 两个通道均失败或 Node API 拒绝 → 释放预占，允许后续补发
            await release_cached_market_push_sent(market, event_hash)
            logger.warning(
                "market_event_push_rejected_by_api",
                market=market,
                title=title[:50],
            )
    except Exception:
        # 推送异常 → 释放预占，允许后续补发
        await release_cached_market_push_sent(market, event_hash)
        logger.warning(
            "market_event_push_failed",
            market=market,
            title=title[:50],
            exc_info=True,
        )


async def _process_market_event_pushes(details: str) -> None:
    """晨报生成后处理市场事件推送（解析 → 过滤 → SET NX 幂等 → 分发）。

    用 Redis SET NX 原子操作避免并发重复发送；SET NX 成功后才分发。
    推送失败不影响晨报主链路。
    """
    events = _parse_market_event_pushes(details)
    if not events:
        return

    filtered = _filter_market_events(
        events,
        up_threshold=settings.market_event_up_threshold,
        down_threshold=settings.market_event_down_threshold,
        max_pushes=settings.market_event_max_pushes,
    )

    for event in filtered:
        event_hash = _make_event_hash(
            str(event.get("market", "")),
            str(event.get("title", "")),
            str(event.get("cause", "")),
        )
        market = str(event.get("market", ""))

        # 原子 SET NX：并发场景下只有一个调用者能获得 True
        acquired = await try_set_cached_market_push_sent(market, event_hash)
        if not acquired:
            continue

        try:
            await _dispatch_market_event_push(event, event_hash)
        except asyncio.CancelledError:
            # 超时取消 → 释放预占键，允许后续补发
            await release_cached_market_push_sent(market, event_hash)
            raise


_PUSH_TIMEOUT_SECONDS = 15.0


async def _safe_process_market_push(details: str) -> None:
    """市场事件推送的安全包装：超时保护 + 异常捕获。

    推送超时或失败均不抛出异常，不影响晨报主链路。
    使用 asyncio.wait_for 限制总耗时上限。
    """
    try:
        await asyncio.wait_for(
            _process_market_event_pushes(details),
            timeout=_PUSH_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning("market_event_push_timeout", timeout_seconds=_PUSH_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("market_event_push_unexpected_error", exc_info=True)


def _event_records_to_major_events(
    events: list[dict[str, object]],
) -> list[dict[str, object]]:
    """将事件库 EventRecord 转换为 major_events 结构（缓存命中路径消费）。

    事件库字段（event_id/title/summary/url/impact_score/direction/
    involved_keywords）与 MAJOR_EVENTS 标记块字段对齐；无 title 的条目跳过。

    过滤语义：仅保留重大事件（impact_score >= MAJOR_IMPACT_THRESHOLD），
    过滤 event_triggered 分支豁免入库的 impact=1 普通证据（stock_trace 溯源用），
    对齐注入路径（事件库注入 {{MAJOR_EVENTS_CONTEXT}} 时的同款过滤语义）——
    否则缓存命中时 analysis_reports major_events 混入普通证据，手动晨报端点
    major_event_count 诊断计数失真。
    """
    # 函数级 import：与 run() 内 load_event_scrape 的引入方式一致（避免顶层
    # import 引入 event_store 的隐式依赖；MAJOR_IMPACT_THRESHOLD 阈值常量）
    from aistock_agent.domain.event.event_store import MAJOR_IMPACT_THRESHOLD  # noqa: PLC0415

    result: list[dict[str, object]] = []
    for ev in events:
        title = ev.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        impact_score = ev.get("impact_score")
        # 类型收窄：dict[str, object] 的 get 返回 object，需先 isinstance 再 int()
        score = (
            int(impact_score)
            if isinstance(impact_score, int | float) and not isinstance(impact_score, bool)
            else 0
        )
        if score < MAJOR_IMPACT_THRESHOLD:
            continue
        keywords = ev.get("involved_keywords")
        item: dict[str, object] = {
            "event_id": str(ev.get("event_id", "")),
            "title": title,
            "summary": str(ev.get("summary", "")),
            "url": str(ev.get("url", "")),
            "impact_score": score,
            "direction": str(ev.get("direction", "neutral")),
            "involved_keywords": (
                [str(k) for k in keywords if isinstance(k, str)]
                if isinstance(keywords, list)
                else []
            ),
            # 第三阶段：透传 event_scope（缺失默认 UNKNOWN），使 scheduler I4 兜底
            # 路径经 run_single_event_conduction 统一防护点过滤 STOCK 事件
            "event_scope": str(ev.get("event_scope", "UNKNOWN") or "UNKNOWN"),
        }
        # 重大事件时间线（缺陷B修复，2026-10-02）：缓存命中从事件库重放时，
        # 条件透传权威 app_event_id/app_event_status（与 _trigger_conduction 同款，
        # 非空才落键，保持既有 dict 形状断言不破）。否则传导拿不到权威 id → 报告
        # 退回 evt_md5 键 → 时间线 occurred 准入两侧 id 不等 → 事件被静默丢弃。
        app_event_id = str(ev.get("app_event_id") or "").strip()
        if app_event_id:
            item["app_event_id"] = app_event_id
        app_event_status = str(ev.get("app_event_status") or "").strip()
        if app_event_status:
            item["app_event_status"] = app_event_status
        result.append(item)
    return result


#: 晨报的规范上游（§5.7）：review 走统一 resolver；prediction 需先验证可读。
_MORNING_REVIEW_PARENT = ParentSpec("review", "review")


async def _resolve_morning_parents(
    report_date: str,
) -> tuple[list[str], ParentStatus, list[str]]:
    """解析晨报父判断，返回 ``(parent_ids, parent_status, unverified)``。

    - review：只引用前一交易日已落库报告，判定统一在 ``research/lineage.py``；
    - prediction：读 ``/internal/predictions?source_id=review:<prev>`` 的 prediction
      记录，校验 ``lineage.judgment_id``；读不到/不一致就不引用并标
      ``parent_missing``；读取异常额外记 UNVERIFIED（诊断，不阻断晨报）；
    - 全部缺失 → 空列表 + ``parent_missing``（§5.7 规则 9，不写占位字符串）。
    """
    prev_date = prev_trading_day(date.fromisoformat(report_date)).isoformat()
    resolution = await resolve_persisted_parents(prev_date, (_MORNING_REVIEW_PARENT,))
    parents = list(resolution.parent_judgment_ids)
    status: ParentStatus = resolution.parent_status or "parent_missing"

    prediction_id = f"prediction:{prev_date}:market"
    unverified: list[str] = []
    try:
        # prediction 落 prediction_records（/internal/predictions），不在 analysis-reports；
        # 按 source_id=review:<date> 读记录，再校验 lineage.judgment_id。
        rows = await node_api.list_predictions(f"review:{prev_date}")
    except Exception:  # noqa: BLE001 - 血缘是附加动作，读取失败不得阻断主流程
        rows = []
        unverified.append(prediction_id)
        logger.warning("morning_parent_unverified", parent=prediction_id, exc_info=True)
    # 「记录存在」不等于 judgment 已落库：必须读到一致的 prediction judgment_id
    if any(extract_judgment_id(row) == prediction_id for row in rows):
        parents.append(prediction_id)
    else:
        status = "parent_missing"
        if not unverified:
            unverified.append(prediction_id)
    return parents, status, unverified


def _morning_relation(
    parents: list[str],
) -> tuple[ParentStatus, ArtifactRelation | None]:
    """有父才写 carry_forward；父快照未知时只表达跨期继承，不推断方向。"""
    decision = select_relation(
        parent_judgment_ids=parents,
        current=JudgmentSnapshot(),
        parent=None,
        intent="carry_forward",
        parent_available=bool(parents),
    )
    return decision.parent_status, decision.relation


async def _maybe_archive_morning_shadow(
    report: dict[str, object],
    state: AgentState,
    report_date: str,
    major_events: list[dict[str, object]],
) -> None:
    """P1-3a 影子归档：flag 关闭直接返回；任何异常只告警，不阻断晨报。

    只写审计 JSON（baseline=旧报告 / candidate=契约信封），不改变返回给用户的
    report，也不触发任何 LLM/检索调用。父判断只引用已落库上游（§5.7）。
    """
    if not settings.morning_judgment_shadow:
        return
    # 降级报告没有可信结论，写入会让 baseline/candidate 对比样本失真。
    if is_degraded_report(report):
        return
    try:
        parents, parent_status, unverified = await _resolve_morning_parents(report_date)
        relation_status, relation = _morning_relation(parents)
        # select_relation 只在有父时返回 ok；prediction 不可读时上游已降级。
        effective_status: ParentStatus = (
            "ok" if parent_status == "ok" and relation_status == "ok" else "parent_missing"
        )
        envelope = build_morning_envelope(
            report=report,
            report_date=report_date,
            major_events=major_events,
            parent_judgment_ids=parents,
            parent_status=effective_status,
            relation=relation,
        )
        # 内容摘要进 run_id：同日重跑/不同报告不互相覆盖档案。
        digest = hashlib.sha1(
            json.dumps(report, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:8]
        run_id = f"morning:{report_date}:{digest}"
        as_of = datetime.fromisoformat(f"{report_date}T08:30:00+08:00")
        payload = ShadowComparisonEnvelope(
            feature_id="morning",
            report_date=report_date,
            slot="pre",
            run_id=run_id,
            profile="morning",
            as_of=as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_morning",
                content_type="dual_layer",
                content=report,
                status="valid",
            ),
            candidate=ShadowSide(
                variant="morning_contract_v1",
                content_type="briefing_v1",
                content=envelope.model_dump(mode="json"),
                status="valid",
            ),
            comparison={
                "parent_status": effective_status,
                "relation": relation,
                "parent_unverified": unverified,
            },
        ).model_dump(mode="json")
        path = write_run_archive(
            profile="morning",
            run_id=run_id,
            report_date=report_date,
            payload=payload,
        )
        logger.info("morning_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001
        logger.warning(
            "morning_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


# ─── T1 研究影子生产依赖（模块级，便于测试 patch）─────────────────

_MORNING_T1_DEFAULT_DEADLINE = "08:58"
# L3 事实账本单次最多注入的条目数：T1 证据阶段只做参考，不追求全量回放。
_MORNING_T1_FACTS_LIMIT = 30
# 隔夜快照预取上限：预取发生在 T1 wait_for 之外，必须有独立超时，
# 否则网络挂起会无限拖延晨报返回（影子链不得影响用户可见输出）。
_MORNING_T1_OVERNIGHT_TIMEOUT_SECONDS = 15.0
# 工具体降级文本：这些不是证据，不能当隔夜行情写进账本。
_MORNING_T1_DEGRADED_MARKERS = (
    "实时连接受限",
    "全球市场数据获取失败",
    "全球市场数据暂不可用",
    "工具调用被拒绝",
)


async def _load_morning_t1_overnight_text() -> str:
    """T1 影子用的隔夜快照文本；失败、超时或降级文本返回空串，不阻断晨报。"""
    try:
        with tool_policy_scope("morning_agent"):
            raw = await asyncio.wait_for(
                get_global_markets.ainvoke({}),
                timeout=_MORNING_T1_OVERNIGHT_TIMEOUT_SECONDS,
            )
    except TimeoutError:
        logger.warning(
            "morning_t1_overnight_timeout",
            timeout_seconds=_MORNING_T1_OVERNIGHT_TIMEOUT_SECONDS,
        )
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("morning_t1_overnight_failed", error=str(exc))
        return ""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if text and any(marker in text for marker in _MORNING_T1_DEGRADED_MARKERS):
        logger.warning("morning_t1_overnight_degraded", text=text[:80])
        return ""
    return text


async def _load_morning_t1_facts(report_date: str) -> list[dict[str, object]]:
    """读取前一交易日 L3 FACT 账本并转成 dict；flag 关闭/异常返回空列表。

    与隔夜快照一样属于影子链依赖：任何失败只告警，绝不阻断用户可见晨报。
    """
    if not settings.morning_t1_facts_enabled:
        return []
    try:
        # 函数内 import：避免模块加载期把 memory 账本依赖拉进 agents 层。
        from aistock_agent.memory.facts import list_facts  # noqa: PLC0415

        prev = prev_trading_day(date.fromisoformat(report_date)).isoformat()
        facts = list_facts(prev)
        return [fact.model_dump(mode="json") for fact in facts[:_MORNING_T1_FACTS_LIMIT]]
    except Exception as exc:  # noqa: BLE001
        logger.warning("morning_t1_facts_failed", report_date=report_date, error=str(exc))
        return []


def _morning_t1_searcher(as_of: datetime) -> Searcher:
    """构造 T1 定向补搜依赖：把 as_of 上界下推，严格 PIT 只收已发布时间。"""
    end_date = as_of_date(as_of).isoformat()

    async def searcher(query: str) -> list[dict[str, object]]:
        try:
            response = await search_finance_news(
                query,
                end_date=end_date,
                filter_by_published_date=True,
                max_results=5,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("morning_t1_search_failed", query=query, error=str(exc))
            return []
        results = response.get("results") if isinstance(response, dict) else None
        if not isinstance(results, list):
            return []
        return [item for item in results if isinstance(item, dict)]

    return searcher


def _morning_t1_writer() -> Writer:
    """构造 T1 单写者依赖：真 LLM 调用 + 严格 JSON 解析。"""

    async def writer(payload: dict[str, object]) -> dict[str, object]:
        llm = get_deep_think()
        message = await llm.ainvoke(
            [
                SystemMessage(content=T1_WRITER_SYSTEM_PROMPT),
                HumanMessage(content=json.dumps(payload, ensure_ascii=False)),
            ],
            **meter_kwargs(),  # type: ignore[arg-type]
        )
        content = getattr(message, "content", "")
        text = content if isinstance(content, str) else str(content)
        return parse_writer_json(text)

    return writer


def _morning_t1_deadline(report_date: str) -> datetime:
    """解析配置的 HH:MM 硬截止（Asia/Shanghai）；非法值告警并回退 08:58。"""
    raw = settings.morning_t1_deadline
    text = raw.strip() if isinstance(raw, str) else ""
    hour_text, _sep, minute_text = text.partition(":")
    try:
        hour = int(hour_text)
        minute = int(minute_text)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        logger.warning("morning_t1_deadline_invalid", value=raw)
        fallback_hour, fallback_minute = _MORNING_T1_DEFAULT_DEADLINE.split(":")
        hour, minute = int(fallback_hour), int(fallback_minute)
    return datetime.fromisoformat(f"{report_date}T{hour:02d}:{minute:02d}:00+08:00")


def _t1_archive_has_ok_shadow(path: Path) -> bool:
    """已有 T1 归档成功时，后续超时/失败重放不得覆盖。

    缓存命中的晨报重跑（如 09:00 播报链）会复用同一 ``run_id``；此时已过
    T1 截止，run_morning_t1 直接返回 timeout，若照常写回退信封会把 08:52
    的成功候选覆盖成薄兜底。这里只在「已有成功归档 + 本次非 ok」时跳过。
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    comparison = raw.get("comparison") if isinstance(raw, dict) else None
    return isinstance(comparison, dict) and comparison.get("shadow_status") == "ok"


async def _maybe_archive_morning_t1_shadow(
    report: dict[str, object],
    report_date: str,
    major_events: list[dict[str, object]],
    event_records: list[dict[str, object]],
) -> None:
    """P1 T1 影子归档：flag 关闭或降级报告直接返回；任何异常只告警。

    旧链产出用户可见晨报逐字不变；本函数只额外把 T1 候选写入 RunArchive：
    成功 → ``morning_t1`` 信封；超时/失败 → 回退 ``morning_contract_v1`` 确定性
    适配器信封，并记录 ``shadow_status`` / ``shadow_error``。
    """
    if not settings.morning_t1_shadow:
        return
    if is_degraded_report(report):
        return
    try:
        as_of = datetime.fromisoformat(f"{report_date}T08:30:00+08:00")
        parents, parent_status, unverified = await _resolve_morning_parents(report_date)
        relation_status, relation = _morning_relation(parents)
        effective_status: ParentStatus = (
            "ok" if parent_status == "ok" and relation_status == "ok" else "parent_missing"
        )
        overnight_text = await _load_morning_t1_overnight_text()
        fact_records = await _load_morning_t1_facts(report_date)
        result = await run_morning_t1(
            report_date=report_date,
            as_of=as_of,
            event_records=event_records,
            fact_records=fact_records,
            searcher=_morning_t1_searcher(as_of),
            writer=_morning_t1_writer(),
            overnight_text=overnight_text,
            deadline=_morning_t1_deadline(report_date),
            token_budget=settings.morning_t1_token_budget,
            max_searches=settings.morning_t1_max_searches,
            parent_judgment_ids=parents,
            parent_status=effective_status,
            relation=relation,
        )

        if result.status == "ok" and result.envelope is not None:
            variant = "morning_t1"
            candidate_envelope = result.envelope
        else:
            candidate_envelope = build_morning_envelope(
                report=report,
                report_date=report_date,
                major_events=major_events,
                parent_judgment_ids=parents,
                parent_status=effective_status,
                relation=relation,
            )
            variant = "morning_contract_v1"

        digest = hashlib.sha1(
            json.dumps(report, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:8]
        # 与契约影子（无后缀）分开：两个 flag 同时开启时不得同名覆盖（§12.6 #8）
        run_id = f"morning:{report_date}:{digest}:t1"
        archive_path = run_archive_path(profile="morning", run_id=run_id, report_date=report_date)
        if result.status != "ok" and _t1_archive_has_ok_shadow(archive_path):
            logger.info(
                "morning_t1_shadow_skip_degraded_overwrite",
                path=str(archive_path),
                report_date=report_date,
                status=result.status,
            )
            return
        t1_state = result.state
        evidence = t1_state.evidence
        # 统一影子外层（§16.1 #4）：诊断字段只能进 comparison，不得平铺
        container = ShadowComparisonEnvelope(
            feature_id="morning",
            report_date=report_date,
            slot="pre",
            run_id=run_id,
            profile="morning",
            as_of=as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_morning",
                content_type="dual_layer",
                content=report,
                status="valid",
            ),
            candidate=ShadowSide(
                variant=variant,
                content_type="briefing_v1",
                content=candidate_envelope.model_dump(mode="json"),
                status="valid",
            ),
            token=result.tokens,
            timings=None,
            evidence_count=len(evidence.items) if evidence is not None else None,
            comparison={
                "shadow_status": result.status,
                "shadow_error": result.error,
                "ambiguities": [asdict(item) for item in t1_state.ambiguities],
                "sufficiency": [asdict(item) for item in t1_state.sufficiency],
                "flags": {
                    "morning_t1_shadow": True,
                    "morning_t1_token_budget": settings.morning_t1_token_budget,
                    "morning_t1_facts_enabled": settings.morning_t1_facts_enabled,
                },
                "parent_status": effective_status,
                "relation": relation,
                "parent_unverified": unverified,
            },
        )
        payload = container.model_dump(mode="json")
        path = write_run_archive(
            profile="morning",
            run_id=run_id,
            report_date=report_date,
            payload=payload,
        )
        logger.info(
            "morning_t1_shadow",
            path=str(path),
            report_date=report_date,
            status=result.status,
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "morning_t1_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


def _attach_persist_ids(report: dict[str, object], report_date: str) -> dict[str, object]:
    """落库前加性写入规范 judgment/artifact ID（§5.7 规则 2/13）。

    「报告存在」不再等于「judgment 已落库」：下游 resolver 会校验这里的
    ``judgment_id``。不改 display_report / podcast_brief 等用户可见字段；
    返回副本，避免持久化元数据污染缓存/影子用的内存报告。
    """
    persisted = dict(report)
    persisted.setdefault("judgment_id", f"morning:{report_date}")
    persisted.setdefault("artifact_id", f"briefing_morning:{report_date}")
    return persisted


async def run(state: AgentState) -> dict[str, object]:
    """晨报分析：cache → create_react_agent → parse_event_output → cache+archive+persist

    双层输出：display_report（summary/details/stocks/risks）+ podcast_brief + schema_version
    公共报告持久化：report_type=morning, user_id=null

    市场事件推送：晨报生成后自动解析 MARKET_EVENT_PUSHES 标记，
    阈值过滤后通过 Node.js Internal API 触发微信+飞书推送。
    """
    try:
        report_date = resolve_report_date(state.get("report_date"))
        today = date.fromisoformat(report_date).strftime("%Y年%m月%d日")

        # 统一事件抓取中台：事件来源改为"事件库优先、自主抓取兜底"（2026-08-12）。
        # 读取放在缓存检查之前，非缓存（注入 prompt）与缓存命中（major_events
        # 优先事件库）两条路径共用同一份数据。
        event_store_events: list[dict[str, object]] = []
        try:
            from aistock_agent.domain.event.event_store import (  # noqa: PLC0415
                MAJOR_IMPACT_THRESHOLD,
                load_event_scrape,
            )

            event_store_events = [dict(ev) for ev in await load_event_scrape(report_date)]
            logger.info(
                "morning_event_store_loaded",
                count=len(event_store_events),
            )
        except Exception as exc:  # noqa: BLE001
            # 读库异常不阻断晨报主链路，降级为自主检索
            logger.warning("morning_event_store_load_failed", error=str(exc))
            event_store_events = []

        # 检查缓存
        cached = await get_cached_briefing()
        if cached:
            report = ensure_dual_layer(cached)
            details = report_details(report)
            # 缓存命中：major_events 也优先从事件库读取（统一事件源），
            # 缺库时降级回 details 提取（既有行为不变）
            major_events = _event_records_to_major_events(event_store_events)
            if not major_events:
                major_events = extract_major_events(details)
            if major_events:
                logger.info(
                    "morning_major_events_extracted",
                    count=len(major_events),
                    titles=[str(e.get("title", ""))[:30] for e in major_events],
                )

            # 缓存命中时也解析市场事件推送（补发未成功事件）
            await _safe_process_market_push(details)

            # 幂等补写：缓存命中不假设已持久化，执行真实落库并用结果返回状态
            morning_persisted = await persist_morning_report(
                _attach_persist_ids(report, report_date), report_date
            )

            # 两个影子 flag 各自独立：关 T1 不得静默关掉契约影子（§12.6 #8）
            await _maybe_archive_morning_shadow(report, state, report_date, major_events)
            if settings.morning_t1_shadow:
                await _maybe_archive_morning_t1_shadow(
                    report, report_date, major_events, event_store_events
                )

            return {
                "final_response": json.dumps(report, ensure_ascii=False),
                "analysis_reports": {
                    **state.get("analysis_reports", {}),
                    "major_events": major_events,
                    "cached": True,
                    "morning_generated": True,
                    "morning_persisted": morning_persisted,
                },
            }

        # 构建提示词
        system_prompt = MORNING_PROMPT.replace("{{DATE}}", today)
        if not is_trading_day(date.fromisoformat(report_date)):
            system_prompt += (
                "\n\n注意：今日为非交易日（周末或节假日），"
                "请在报告开头注明，分析可聚焦于下一交易日前瞻。"
            )

        # 事件库有数据 → 注入 prompt；为空 → 保持自主抓取（缺库降级）
        if event_store_events:
            # M4：注入前按 is_major_event 过滤——event_triggered 分支豁免入库的
            # impact_score=1 普通证据（stock_trace 溯源用）不进晨报上下文，
            # 仅重大事件（>= MAJOR_IMPACT_THRESHOLD）作为当日市场事件背景
            major_context = []
            for ev in event_store_events:
                if not ev.get("title"):
                    continue
                impact_score = ev.get("impact_score")
                # 类型收窄：dict[str, object] 的 get 返回 object，需先 isinstance
                # 再 int()（对齐 _event_records_to_major_events 同款模式）
                score = (
                    int(impact_score)
                    if isinstance(impact_score, int | float) and not isinstance(impact_score, bool)
                    else 0
                )
                if score >= MAJOR_IMPACT_THRESHOLD:
                    major_context.append(ev)
            if major_context:
                system_prompt = system_prompt.replace(
                    MAJOR_EVENTS_CONTEXT_PLACEHOLDER,
                    "\n".join(
                        f"- {ev.get('title', '')}（{ev.get('summary', '')}）"
                        for ev in major_context
                    ),
                )
            else:
                # 有数据但全为普通证据 → 仍按缺库降级（避免注入空列表）
                system_prompt = system_prompt.replace(
                    MAJOR_EVENTS_CONTEXT_PLACEHOLDER,
                    "（事件库为空，请自行通过工具检索当日重大事件并输出 MAJOR_EVENTS 标记块）",
                )
        else:
            # 缺库降级：保留原自主检索指令
            system_prompt = system_prompt.replace(
                MAJOR_EVENTS_CONTEXT_PLACEHOLDER,
                "（事件库为空，请自行通过工具检索当日重大事件并输出 MAJOR_EVENTS 标记块）",
            )

        # 短线情绪温度注入（冰点次日引用预判）：文件缺失/异常 → 空串，行为零变化。
        sentiment_ctx = build_morning_sentiment_context(
            await load_latest_sentiment(settings.sentiment_output_dir),
            extreme_days=settings.sentiment_ice_consecutive_days,
        )
        system_prompt = system_prompt.replace(
            SENTIMENT_ICE_CONTEXT_PLACEHOLDER,
            sentiment_ctx,
        )

        # 调用 morning agent（含降级重试逻辑）
        report = await _invoke_morning_agent(system_prompt)

        # 提取 major_events（供 event agent 消费）
        details = str(report["display_report"]["details"])  # type: ignore[index]
        major_events = extract_major_events(details)
        if major_events:
            logger.info(
                "morning_major_events_extracted",
                count=len(major_events),
                titles=[str(e.get("title", ""))[:30] for e in major_events],
            )

        # 缓存 + 归档（仅正常报告写入；降级内容不污染缓存/归档）
        report_json = json.dumps(report, ensure_ascii=False)
        if not is_degraded_report(report):
            await set_cached_briefing(report_json)
            archive_morning(details, report_date=report_date)
        else:
            logger.warning("morning_cache_skipped_degraded", date=report_date)

        # 持久化到 Node.js /internal/analysis-reports（公共报告，user_id=null）
        morning_persisted = await persist_morning_report(
            _attach_persist_ids(report, report_date), report_date
        )

        # 市场事件推送（不阻塞主链路，超时/失败均不抛异常）
        await _safe_process_market_push(details)

        # 两个影子 flag 各自独立：关 T1 不得静默关掉契约影子（§12.6 #8）
        await _maybe_archive_morning_shadow(report, state, report_date, major_events)
        if settings.morning_t1_shadow:
            await _maybe_archive_morning_t1_shadow(
                report, report_date, major_events, event_store_events
            )

        return {
            "final_response": report_json,
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                "major_events": major_events,
                "cached": False,
                "morning_generated": True,
                "morning_persisted": morning_persisted,
            },
        }
    except Exception as e:
        # agent 层最后防线：捕获 LLM/Graph 框架异常（工具异常已被 safe_tool_call 降级）
        logger.error(
            "agent_run_failed",
            agent="morning",
            error=str(e),
            exc_info=True,
        )
        return {
            "final_response": "晨报生成暂时不可用，请稍后重试",
            "analysis_reports": {
                "morning_generated": False,
                "cached": False,
                "morning_persisted": False,
            },
        }
