"""统一事件抓取中台 — 条件边路由入口。

按 scrape_mode 路由到不同采集方案：
    - full_daily      ：按日全量（晨报/大盘溯源/收盘汇总）
    - intraday        ：盘中增量（徐思云盘中每小时任务）
    - event_triggered ：事件触发（stock_trace 价格异动证据采集）

路由条件由调度器/调用方注入（确定性代码路由，非 LLM 决策）。
采集层确定性调用，仅重大度筛选依赖 LLM 评分（本文件只做 impact_score 过滤）。

注意：采集函数与 save_event_scrape 一律经模块引用调用（``event_scrape_sources.`` /
``event_store.``），不用 from-import 绑定 —— 测试按模块属性 patch，
from-import 会让 patch 失效（from-import 绑定陷阱，对齐 Task 4 备注2 先例）。
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog

from aistock_agent.config import settings
from aistock_agent.domain.event import (
    event_scoring_llm,
    event_scrape_sources,
    event_store,
    forward_event_sources,
)
from aistock_agent.domain.event.event_origin import is_peripheral
from aistock_agent.memory.cache.redis_pool import RedisPool
from aistock_agent.memory.cache.search_cache import SearchCache
from aistock_agent.utils.date import normalize_score_date, shanghai_now, shanghai_today

logger = structlog.get_logger()

VALID_MODES = frozenset({"full_daily", "intraday", "event_triggered"})

# L3 前瞻捕捉（§4.3）：full_daily 采集完成后的 best-effort 附加通道；
# 模块级复用 SearchCache（当日去重 + 空结果负缓存），进程内跨调度共享
_L3_CACHE = SearchCache()

# 保持 fire-and-forget 传导 task 的强引用，避免被 GC 回收导致传导分析静默丢失
# （对齐 morning 时代 scheduler._pending_event_tasks 先例；AGENTS.md 明确警告
# "fire-and-forget task 若不保存引用会被 GC 在执行前取消"）。
_pending_conduction_tasks: set[asyncio.Task[Any]] = set()


def _spawn_conduction(events: list[event_store.EventRecord]) -> None:
    """fire-and-forget 触发事件传导（失败不阻断抓取结果返回）。"""
    task = asyncio.create_task(_trigger_conduction(events))
    _pending_conduction_tasks.add(task)
    task.add_done_callback(_pending_conduction_tasks.discard)


async def _materialize_events(events: list[event_store.EventRecord]) -> None:
    """把本批事件物化到 Event Entity（开关内短路，失败只打标不阻断主链路）。

    必须在校验/落库**之前**调用：权威 event_id 要随本次落库写进事件库，
    否则「从事件库重放再传导」的路径拿不到 app_event_id，传导报告会退回
    evt_md5 键，而时间线的 occurred 准入要求两侧 id 相等 → 事件被静默丢弃。
    物化按 canonical_event_key 幂等 upsert，重复物化只更新同一行。

    事件对象在此被**原地回填**（app_event_id/app_event_status 写进同一 dict），随后
    save_event_scrape 落库的就是同一批对象，权威 id 一并持久化（缺陷A修复）。
    """
    if not settings.event_entity_enabled:
        return
    _now_iso = shanghai_now().isoformat()
    for _ev in events:
        _info = await event_scrape_sources._materialize_event_entity(_ev, _now_iso)
        if _info:
            _ev["app_event_id"] = _info["event_id"]
            _ev["app_event_status"] = _info["event_status"]
        else:
            # 未物化/失败 → 守卫兜底走旧路径。此处不再补日志：跳过/失败原因
            # 由 _materialize_event_entity 内部分别落 info（STOCK 设计性跳过）
            # 与 warning（真实失败），避免对设计性跳过误报告警。
            _ev["event_entity_unfilled"] = True


def _today() -> str:
    """上海时区自然日（作为报告交易日，对齐 utils/date.py 惯例）。"""
    return shanghai_today().isoformat()


async def _mark_conduction_triggered(score_date: str) -> None:
    """设置当日传导已触发标记（防 I4 晨报兜底与中台触发双跑）。

    TTL 6h（覆盖盘中到收盘窗口）；Redis 不可用时静默降级（不阻断传导）。
    """
    try:
        client = await RedisPool.get_client()
        await client.setex(f"conduction_triggered:{score_date}", 21600, "1")
    except Exception:  # noqa: BLE001
        logger.debug("event_scrape_conduction_mark_failed", date=score_date)


async def _trigger_conduction(events: list[event_store.EventRecord]) -> None:
    """对新增重大事件触发事件传导分析（fire-and-forget，失败不阻断）。

    从 aistock_agent.domain.event.event_analysis_pipeline import run_event_analysis_pipeline
    （函数内 import 避免循环依赖：pipeline 依赖 event_conduction，本模块被 scheduler 引用）。
    H7（2026-08-13）：消费 pipeline 返回值——error 非空或抛异常时重试 1 次；
    两次失败记 error 级日志（不静默），避免"await 后丢弃返回值只留日志"的现状。
    import 与映射推导式均置于 try 内：fire-and-forget task 的任何异常都必须被吞掉记日志，
    避免以 "Task exception was never retrieved" 形式暴露（task 仅由 done_callback 移除引用）。
    """
    if not events:
        return
    # H7 防双跑标记：中台触发即标记当日，晨报 I4 兜底据此避免重复触发
    await _mark_conduction_triggered(str(events[0].get("score_date", "")))

    # 第三阶段：event_scope 过滤 —— STOCK 事件不进入事件传导。
    # 事件仍保留在事件库（event_scrape），event_scope 继续作为个股情报标记；
    # UNKNOWN（含缺失默认）一律放行——可能含行业/市场/产业链事件，不能过滤。
    allowed_events: list[event_store.EventRecord] = []
    for ev in events:
        # S5 旁支：peripheral（外围资讯）不进 event_agent/GI；事件仍保留在事件库
        # dict(ev)：is_peripheral 形参为 dict[str, Any]，EventRecord(TypedDict) 需转换
        # （对齐 attribution_chain 既有惯例；谓词只读，浅拷贝无副作用）。
        if is_peripheral(dict(ev)):
            logger.info(
                "EVENT_CONDUCTION_FILTER",
                event_id=ev.get("event_id", ""),
                title=str(ev.get("title", ""))[:50],
                event_scope=str(ev.get("event_scope", "")),
                action="skip_conduction",
                reason="peripheral_event",
            )
            continue
        event_scope = str(ev.get("event_scope", "UNKNOWN") or "UNKNOWN")
        if event_scope == "STOCK":
            logger.info(
                "EVENT_CONDUCTION_FILTER",
                event_id=ev.get("event_id", ""),
                title=str(ev.get("title", ""))[:50],
                event_scope=event_scope,
                action="skip_conduction",
                reason="stock_event",
            )
            continue
        allowed_events.append(ev)
    if not allowed_events:
        logger.info(
            "EVENT_CONDUCTION_FILTER",
            event_scope="STOCK",
            action="skip_conduction",
            reason="stock_event_all_skipped",
            skipped_count=len(events),
        )
        return

    try:
        from aistock_agent.domain.event.event_analysis_pipeline import (  # noqa: PLC0415
            run_event_analysis_pipeline,
        )

        major_events = [
            {
                "event_id": ev["event_id"],
                "title": ev["title"],
                "summary": ev["summary"],
                "url": ev["url"],
                "impact_score": ev["impact_score"],
                "direction": ev["direction"],
                "involved_keywords": ev["involved_keywords"],
                # 第三阶段：透传 event_scope，供下游统一防护点（run_single_event_conduction）校验
                "event_scope": str(ev.get("event_scope", "UNKNOWN") or "UNKNOWN"),
            }
            for ev in allowed_events
        ]
        # 重大事件时间线（spec §5A.3 P0）：条件透传 app-api event_id 供传导链消费；
        # 缺省不落键——major_events 形状与既有行为逐字节不变（既有单测精确断言）。
        for ev, item in zip(allowed_events, major_events, strict=True):
            app_event_id = str(ev.get("app_event_id") or "").strip()
            if app_event_id:
                item["app_event_id"] = app_event_id
            # spec §6.2：条件透传 event_status（物化回填），驱动传导 pre/post 守卫
            app_event_status = str(ev.get("app_event_status") or "").strip()
            if app_event_status:
                item["app_event_status"] = app_event_status
        for attempt in (1, 2):
            try:
                result = await run_event_analysis_pipeline(major_events)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "event_scrape_conduction_failed", attempt=attempt, error=str(exc)
                )
                continue
            if not isinstance(result, dict) or result.get("error"):
                logger.error(
                    "event_scrape_conduction_errored",
                    attempt=attempt,
                    error=result.get("error") if isinstance(result, dict) else "unknown",
                )
                continue
            logger.info(
                "event_scrape_conduction_done",
                event_count=len(events),
                error=result.get("error"),
            )
            return
    except Exception as exc:  # noqa: BLE001
        logger.exception("event_scrape_conduction_failed", error=str(exc))


async def scrape_full_daily(score_date: str) -> dict[str, Any]:
    """按日全量采集：电报 + 东财公告/新闻 + 同花顺原创 + Tavily + 外盘。"""
    tasks = [
        event_scrape_sources.collect_cls_telegraph(score_date),
        event_scrape_sources.collect_eastmoney_judgements(score_date),
        event_scrape_sources.collect_ths_original(score_date),
        event_scrape_sources.collect_tavily(score_date),
    ]
    if score_date == _today():
        tasks.append(event_scrape_sources.collect_global_markets())
        tasks.append(event_scrape_sources.collect_jin10(score_date))

    results = await asyncio.gather(*tasks, return_exceptions=True)
    events: list[event_store.EventRecord] = []
    for res in results:
        if isinstance(res, BaseException):
            logger.warning("scrape_source_failed", error=str(res))
            continue
        events.extend(res)

    # Phase-2 LLM 精评（2026-08-13）：重大筛选前对规则候选做 LLM 评分，
    # 开关关闭时零调用（函数内部兜底，失败不阻断抓取）
    if settings.event_scoring_llm_enabled:
        events = await event_scoring_llm.score_events_llm(events, score_date=score_date)

    major = [ev for ev in events if event_store.is_major_event(ev)]
    logger.info("event_scrape_full_daily", total=len(events), major=len(major))
    # 批内近重复先吸收再物化（2026-11-06 回归）：cls/jin10 对同一条公告的措辞差异
    # 会让两条事件各自物化成 Event Entity 并各自触发传导（事件传导页重复卡片）。
    major = event_store.dedupe_batch_events(major)
    # 重大事件时间线（spec §5A.3/§6.2 P0.5 收口）：新增事件物化必须在落库**之前**
    # （缺陷A修复，2026-10-02）：权威 app_event_id 要随本批落库写进事件库，否则
    # 「从事件库重放再传导」拿不到权威 id → 时间线 occurred 准入两侧 id 不等被丢弃。
    # 开关内短路，失败不阻断抓取/传导主链路；原地回填同一批对象供落库并持久化。
    await _materialize_events(major)
    result = await event_store.save_event_scrape(major, score_date)
    # 落库成功且有新增重大事件 → 触发事件传导（Task 5：传导统一由中台负责，
    # 晨报/scheduler 不再直接触发）。I3：守卫用 added（本批真正新增数）而非
    # persisted（合并后库中总数）——07:30 全量后每小时全去重批次 persisted>0
    # 但 added=0，若用 persisted 会对整批重复触发传导（LLM 成本浪费）；
    # 且只传 added_events（新增子集）给 _trigger_conduction。
    # fire-and-forget：传导失败不阻断抓取结果返回。
    if major and result.get("added", 0) > 0:
        _spawn_conduction(result.get("added_events") or [])
    # L3 前瞻捕捉（§4.3）：best-effort 辅助，主通道 L1/L2/L4 不受影响；失败不 fail 链。
    # 当日门控：对齐上方 collect_global_markets 先例（score_date == _today() 才挂载），
    # 历史回补日不写"下周前瞻"，避免把前瞻事件写进过去日期。
    # 2026-09（Task 9 方案 A 迁出）：L3 前瞻迁至 forward_event_sources，中台回归当日已发生事件。
    if score_date == _today():
        try:
            await forward_event_sources.collect_l3_forward(score_date, _L3_CACHE)
        except Exception:  # noqa: BLE001
            logger.warning("event_scrape_l3.skipped", exc_info=True)
    return result


async def scrape_intraday(
    score_date: str,
    *,
    allow_latest_fallback: bool = True,
) -> dict[str, Any]:
    """盘中增量采集：仅电报 + 东财新增，去重后落库（供传导更新）。

    Args:
        score_date: 归属日期（YYYY-MM-DD）。
        allow_latest_fallback: 财联社当日电报为空/降级时是否允许回退
            /internal/news/latest（跨日最新）。交易日默认 True（保持原行为）；
            非交易日 Job 传 False，避免上一交易日消息被当作非交易日事件入库。
    """
    cls_events = await event_scrape_sources.collect_cls_telegraph(
        score_date, allow_latest_fallback=allow_latest_fallback
    )
    em_events = await event_scrape_sources.collect_eastmoney_judgements(score_date)
    jin10_events = await event_scrape_sources.collect_jin10(score_date)
    events = [
        ev for ev in (cls_events + em_events + jin10_events) if event_store.is_major_event(ev)
    ]
    # Phase-2 LLM 精评（2026-08-13）：同上，盘中增量同样接入
    if settings.event_scoring_llm_enabled:
        events = await event_scoring_llm.score_events_llm(events, score_date=score_date)
    logger.info("event_scrape_intraday", total=len(events))
    # 批内近重复先吸收再物化（同 full_daily：避免重复 Event Entity 与传导双跑）
    events = event_store.dedupe_batch_events(events)
    # 重大事件时间线（缺陷A修复，2026-10-02）：物化先于落库，
    # 权威 app_event_id 随本批落库写进事件库（供「从库重放」路径消费）
    await _materialize_events(events)
    result = await event_store.save_event_scrape(events, score_date)
    # 同上（I3）：守卫用 added>0 且只传新增子集（全去重批次不重复触发传导）
    if events and result.get("added", 0) > 0:
        _spawn_conduction(result.get("added_events") or [])
    return result


async def scrape_event_triggered(event: dict[str, Any]) -> dict[str, Any]:
    """事件触发采集：stock_trace 价格异动窗口的证据（新闻+公告）。

    证据全量入库（用户裁决：stock_trace 溯源需普通事件作证据，
    豁免 is_major_event 筛选，本分支不做 impact_score 过滤）。
    只保留与标的关联的事件：symbol 命中 payload.symbol 或 involved_keywords
    （与 load_event_scrape_by_symbol 双匹配语义一致）。
    """
    symbol = str(event.get("symbol", "")).strip()
    if not symbol:
        # M5 守卫：无 symbol 时无法关联标的，采集结果无意义；返回错误不落库
        # （避免把全部东财事件无条件写入事件库污染当日证据源）
        return {
            "persisted": 0,
            "deduped": 0,
            "added": 0,
            "added_events": [],
            "error": "symbol required",
        }
    score_date = str(event.get("score_date") or _today())
    events = await event_scrape_sources.collect_eastmoney_judgements(score_date)
    # 只保留与标的关联的事件（symbol 命中 payload.symbol / involved_keywords）
    lowered = symbol.lower()
    events = [
        ev
        for ev in events
        if lowered in str(ev.get("payload", {}).get("symbol", "")).lower()
        or any(
            lowered in str(k).lower()
            for k in ev.get("involved_keywords", [])
        )
    ]
    logger.info("event_scrape_triggered", symbol=symbol, count=len(events))
    return await event_store.save_event_scrape(events, score_date)


async def run_event_scrape(
    scrape_mode: str,
    *,
    score_date: str | None = None,
    event: dict[str, Any] | None = None,
    allow_latest_fallback: bool = True,
) -> dict[str, Any]:
    """条件边路由入口。

    Args:
        scrape_mode: full_daily / intraday / event_triggered。
        score_date: 交易日（YYYY-MM-DD），默认今天。
        event: event_triggered 模式的事件载荷（含 symbol 等）。
        allow_latest_fallback: intraday 模式下当日电报为空/降级时是否允许回退
            /internal/news/latest（跨日最新）。默认 True（保持交易日行为不变）；
            非交易日 Job 传 False，禁止跨日 latest 降级。

    Returns:
        {"scrape_mode", "persisted", "deduped", "error"}。
    """
    if scrape_mode not in VALID_MODES:
        raise ValueError(f"unknown scrape_mode: {scrape_mode!r}")

    day = normalize_score_date(score_date) or _today()
    if scrape_mode == "full_daily":
        result = await scrape_full_daily(day)
    elif scrape_mode == "intraday":
        result = await scrape_intraday(
            day, allow_latest_fallback=allow_latest_fallback
        )
    else:
        result = await scrape_event_triggered(event or {})

    logger.info("event_scrape_done", scrape_mode=scrape_mode, **result)
    return {"scrape_mode": scrape_mode, **result}
