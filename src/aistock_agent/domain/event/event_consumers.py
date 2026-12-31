"""Event Consumers -- evening_chain 事件消费者（7 个消费者，3 个消费组）。
事件流：
  review_quick -> ReviewQuickConsumer -> snapshot(quick) -> broadcast（quick 晚间播报）
  review_full  -> ReviewFullConsumer    -> snapshot(full) -> iterate -> broadcast
                                         └-> review_done（仅 status=ok）-> PredictionConsumer
  snapshot     -> SnapshotConsumer      -> quick：broadcast；full：iterate
  iterate      -> IterateConsumer       -> broadcast
  broadcast    -> BroadcastConsumer     （终点）
  review_done  -> PredictionConsumer    （独立消费组 prediction_chain）
  review_done  -> SectorTraceConsumer   （独立消费组 sector_chain，板块溯源环）

消费组：5 个既有消费者走默认组 evening_chain；PredictionConsumer 独立
group="prediction_chain"（大盘溯源后接预测独立拆分，PR-A/T2）；SectorTraceConsumer
独立 group="sector_chain"（板块溯源事件层归因，Spec D/T4）。
"""

import asyncio
import time
from abc import ABC, abstractmethod
from typing import cast

from structlog import get_logger

from aistock_agent.agents.workers import broadcast as broadcast_agent
from aistock_agent.agents.workers.review import run_review
from aistock_agent.agents.workers.sector_trace import (
    SOURCE_CANDIDATE_CLAIM,
    SOURCE_SNAPSHOT,
    SectorHit,
    SectorTraceRunResult,
    extract_primary_sectors,
    run_sector_trace,
    save_sector_trace_report,
)
from aistock_agent.config import settings
from aistock_agent.domain.attribution.attribution_chain import index_pct_from_snapshot
from aistock_agent.domain.attribution.snapshot_builder import build_snapshot
from aistock_agent.domain.event.event_bus import (
    Event,
    EventBus,
    ReportPayload,
    ReviewDonePayload,
    ReviewPayload,
    SnapshotPayload,
)
from aistock_agent.domain.prediction.prediction_service import (
    TraceUnavailableError,
    predict_from_trace,
    predict_sector,
    save_skipped_prediction,
)
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.projection.briefing import build_and_persist_brief
from aistock_agent.schemas.lineage import ConfidenceLevel
from aistock_agent.tools.data.data_client import NodeApiClient, node_api
from aistock_agent.utils.brief_contract import build_market_snapshot_brief_summary

logger = get_logger()

# 通道名称常量
CHANNEL_REVIEW_QUICK = "review_quick"
CHANNEL_REVIEW_FULL = "review_full"
CHANNEL_REVIEW_DONE = "review_done"
CHANNEL_SNAPSHOT = "snapshot"
CHANNEL_ITERATE = "iterate"
CHANNEL_BROADCAST = "broadcast"

# PredictionConsumer 消费组（独立于 evening_chain，S1/S2）
PREDICTION_CONSUMER_GROUP = "prediction_chain"

# llm_failed/parse_failed 的 retry-once 退避秒数（S2）
PREDICTION_RETRY_BACKOFF_SEC = 2

# quick review 失败重试（2026-08-26 双钩子：先重试后降级）。
# 总尝试次数含首次；退避序列长度 = MAX-1，总阻塞约 3 分钟（该通道每日一次）。
REVIEW_QUICK_MAX_RETRIES = 3
REVIEW_QUICK_RETRY_BACKOFF = (60, 120)  # 秒

# 兜底（T2/T3）补跑板块溯源的数量上限：与 extract_primary_sectors 的 max_sectors
# 默认值同值（3，该链路既有上限）。提取层已按此截断，这里再兜一道——防上游日后放宽
# 上限时弱归因日（兜底命中多）的 LLM/检索成本失控。
SECTOR_TRACE_FALLBACK_MAX_SECTORS = 3


def _fallback_level(source: str) -> str:
    """兜底来源级别标签（补跑日志用）：候选链 claim → T2，快照桶 → T3（其余原样回显）。"""
    if source == SOURCE_CANDIDATE_CLAIM:
        return "T2"
    if source == SOURCE_SNAPSHOT:
        return "T3"
    return source


def should_run_sector_prediction(
    confidence: ConfidenceLevel, *, gate_enabled: bool
) -> bool:
    """板块预见 confidence 门：gate 关 → 全跑；gate 开 → 只跑 high/medium。"""
    return (not gate_enabled) or confidence in {"high", "medium"}


def _sector_result_confidence(result: object) -> ConfidenceLevel:
    """取板块溯源结果的确定性归因置信度（缺省 low）。

    ``SectorTraceRunResult`` 本身不携带 confidence；confidence 由
    ``SectorChainResult.confidence``（Task 2 派生）随 ``trace_result`` 序列化，
    这里只做取值 + 合法性兜底，供板块预见 confidence 门使用。
    """
    trace = getattr(result, "trace_result", None)
    raw = trace.get("confidence") if isinstance(trace, dict) else None
    if raw not in ("high", "medium", "low"):
        raw = getattr(result, "confidence", None)
    return cast(ConfidenceLevel, raw) if raw in ("high", "medium", "low") else "low"


class PredictionRetryExhaustedError(Exception):
    """预测 retry-once 后仍 llm/parse 失败：事件级失败，交由 EventBus retry → DLQ。"""


class ConsumerContext:
    """消费者共享上下文。"""

    def __init__(
        self, event_bus: EventBus, node_api_client: NodeApiClient | None = None
    ) -> None:
        self.event_bus = event_bus
        self.node_api: NodeApiClient = node_api_client or node_api


class BaseConsumer(ABC):
    """消费者基类。子类实现 handle。"""

    def __init__(self, ctx: ConsumerContext) -> None:
        self.ctx = ctx

    # 消费组：None 使用 EventBus 默认组（evening_chain）；独立链路覆盖为专属组
    consumer_group: str | None = None

    @property
    @abstractmethod
    def channel(self) -> str:
        """消费的通道名。"""

    @abstractmethod
    async def handle(self, event: Event) -> None:
        """处理事件。失败时由 run_loop 统一 retry。"""


def _has_traceable_review_report(report: object) -> bool:
    """review 消费者二次确认：数据库里必须有可追溯、completed 且 content 非空的复盘。

    2026-11-20 事故后加的双保险：即使未来持久化层再次吞掉失败，也不能让
    review_done / 晚报消费到不存在的复盘。
    """
    if not isinstance(report, dict):
        return False
    report_id = report.get("id")
    has_valid_id = (
        isinstance(report_id, int) and not isinstance(report_id, bool) and report_id > 0
    ) or (isinstance(report_id, str) and bool(report_id.strip()))
    data_source = report.get("data_source")
    content = report.get("content")
    return (
        has_valid_id
        and report.get("report_type") == "review"
        and report.get("status") == "completed"
        and isinstance(data_source, str)
        and bool(data_source.strip())
        and isinstance(content, dict)
        and bool(content)
    )


async def publish_review_done(event_bus: EventBus, *, report_date: str, trace_id: str) -> None:
    """发布 review_done（幂等 event_id=review_done_{date}_{trace_id}；失败仅告警不阻断 review）。"""
    try:
        payload: ReviewDonePayload = {"report_date": report_date, "trace_id": trace_id}
        await event_bus.publish(
            CHANNEL_REVIEW_DONE,
            payload=payload,
            event_id=f"review_done_{report_date}_{trace_id}",
        )
        logger.info("review_done_published", report_date=report_date, trace_id=trace_id)
    except Exception as exc:
        logger.warning("review_done_publish_failed", error=str(exc), exc_info=True)


class ReviewQuickConsumer(BaseConsumer):
    """15:30 quick review 消费者。"""

    @property
    def channel(self) -> str:
        return CHANNEL_REVIEW_QUICK

    async def handle(self, event: Event) -> None:
        payload = cast(ReviewPayload, event.payload)
        report_date = payload["report_date"]
        trace_id = payload.get("trace_id", event.event_id)

        # 有限退避重试：review 瞬时故障（LLM/数据源抖动）自愈，持续故障降级。
        # 为什么内联 sleep 而非 EventBus.retry：该通道一天仅一次，内联最直观、不进
        # DLQ 纠缠；后退避仅在前几次尝试间生效（2026-08-26 降级钩子设计）。
        result = None
        for attempt in range(REVIEW_QUICK_MAX_RETRIES):
            result = await run_review(
                report_date=report_date,
                snapshot_kind="quick",
                trace_id=trace_id,
            )
            if result.status in ("ok", "skipped"):
                break
            # status == "degraded"：退避后重试下一轮
            if attempt < len(REVIEW_QUICK_RETRY_BACKOFF):
                await asyncio.sleep(REVIEW_QUICK_RETRY_BACKOFF[attempt])
        review_status: str = result.status if result is not None else "degraded"
        # 二次确认：status=ok 还必须能在 DB 读回可追溯的 completed 复盘，
        # 否则持久化层再次静默失败时仍会推进晚报（2026-11-20 事故双保险）。
        if review_status == "ok" and result is not None:
            persisted = await self.ctx.node_api.get_analysis_report_quiet(
                "review", result.report_date
            )
            if not _has_traceable_review_report(persisted):
                logger.error(
                    "review_report_missing_after_persist",
                    report_date=result.report_date,
                    trace_id=trace_id,
                )
                review_status = "degraded"
        review_degraded: bool = review_status != "ok"

        # 仅 status=ok 发布 review_done（与 ReviewFullConsumer 一致，硬约束 6）；
        # publish_review_done 内部吞掉发布异常，不阻断后续快照链路。
        if review_status == "ok" and result is not None:
            await publish_review_done(
                self.ctx.event_bus,
                report_date=result.report_date,
                trace_id=result.trace_id,
            )

        # quick review 完成后触发 quick snapshot。degraded 即使重试耗尽也照常发布，
        # 由 SnapshotConsumer 构造降级快照 → 广播，晚报不静默丢失（Task 2 兜底）。
        snapshot_payload: SnapshotPayload = {
            "report_date": report_date,
            "snapshot_kind": "quick",
            "review_degraded": review_degraded,
            "review_status": review_status,
        }
        await self.ctx.event_bus.publish(
            CHANNEL_SNAPSHOT,
            payload=snapshot_payload,
        )
        logger.info("review_quick_done", report_date=report_date, trace_id=trace_id)


class ReviewFullConsumer(BaseConsumer):
    """18:30 full review 消费者。"""

    @property
    def channel(self) -> str:
        return CHANNEL_REVIEW_FULL

    async def handle(self, event: Event) -> None:
        payload = cast(ReviewPayload, event.payload)
        report_date = payload["report_date"]
        trace_id = payload.get("trace_id", event.event_id)

        result = await run_review(
            report_date=report_date,
            snapshot_kind="full",
            trace_id=trace_id,
        )

        # 二次确认：status=ok 还必须能在 DB 读回可追溯的 completed 复盘。
        verified_ok = result.status == "ok"
        if verified_ok:
            persisted = await self.ctx.node_api.get_analysis_report_quiet(
                "review", report_date
            )
            verified_ok = _has_traceable_review_report(persisted)
            if not verified_ok:
                logger.error(
                    "review_report_missing_after_persist",
                    report_date=report_date,
                    trace_id=trace_id,
                )

        # 仅 verified_ok 发布 review_done（硬约束 6）：降级/跳过不发；
        # publish_review_done 内部吞掉发布异常，不阻断后续快照链路
        if verified_ok:
            await publish_review_done(
                self.ctx.event_bus,
                report_date=result.report_date,
                trace_id=result.trace_id,
            )

        # full review 完成后触发 full snapshot -> iterate -> broadcast 完整链路
        snapshot_payload: SnapshotPayload = {
            "report_date": report_date,
            "snapshot_kind": "full",
            "trace_id": trace_id,
            "review_degraded": not verified_ok,
            "review_status": "ok" if verified_ok else "degraded",
        }
        await self.ctx.event_bus.publish(
            CHANNEL_SNAPSHOT,
            payload=snapshot_payload,
        )
        logger.info(
            "review_full_done",
            report_date=report_date,
            trace_id=trace_id,
            status="ok" if verified_ok else "degraded",
        )


def _degraded_snapshot(report_date: str, reason: str) -> dict[str, object]:
    """快照构建失败时返回的降级快照（零值四维度 + error 标记）。

    保证 build_market_snapshot_brief_summary 能产出摘要（hit_rate=0.00），
    从而 brief_evening / 广播照常生成降级晚报。
    """
    return {
        "date": report_date,
        "error": reason,
        "degraded": True,
        "dimension_1_coverage": {
            "overlap_hits": [],
            "missing_in_morning": [],
            "over_focused": [],
            "hit_rate": 0.0,
            "new_coverage_rate": 0.0,
        },
        "dimension_2_direction": {
            "sectors": {},
            "direction_accuracy": 0.0,
            "mean_deviation": 0.0,
            "abs_mean_deviation": 0.0,
        },
        "dimension_3_attribution": {
            "sectors": {},
            "attribution_match_rate": 0.0,
        },
        "dimension_4_sentiment": {
            "morning_sentiment": 0.0,
            "review_sentiment": 0.0,
            "bias": 0.0,
        },
    }


class SnapshotConsumer(BaseConsumer):
    """快照消费者。quick 只存快照，full 继续触发 iterate。"""

    @property
    def channel(self) -> str:
        return CHANNEL_SNAPSHOT

    async def handle(self, event: Event) -> None:
        payload = cast(SnapshotPayload, event.payload)
        report_date = payload["report_date"]
        snapshot_kind = payload.get("snapshot_kind", "full")
        # 显式消费 quick 链路透传的降级契约（Task 1 发布、本处消费）；直接触发的
        # snapshot（如 full 链路）无该字段 → 缺省视为未降级，消除隐性耦合。
        review_degraded: bool = bool(payload.get("review_degraded", False))
        review_status: str = str(
            payload.get("review_status")
            or ("degraded" if review_degraded else "ok")
        )

        snapshot = await asyncio.to_thread(build_snapshot, report_date)
        invalid = not isinstance(snapshot, dict) or snapshot.get("error")
        # 降级判定：review 已降级（即使 build_snapshot 意外成功）或快照构建缺报告。
        # 保证 review_degraded 字段被消费——降级状态写入持久化与广播链路，而非透传不透用。
        if review_degraded or invalid:
            reason = (
                str(snapshot.get("error", "invalid_snapshot"))
                if isinstance(snapshot, dict)
                else "invalid_snapshot"
            )
            if not invalid:
                # build_snapshot 成功但 review 已降级：强制标记降级（缺 review 报告语义）。
                reason = "review_degraded"
            logger.warning(
                "snapshot_degraded_fallback",
                report_date=report_date,
                reason=reason,
            )
            # 降级快照：零值维度同样能产出 brief_summary，广播照常、不再断链。
            # 为什么不再 raise：quick 链路 review 失败时快照天然缺 review 报告，
            # 若抛错会打断广播导致晚报静默丢失（2026-08-26 双钩子设计）。
            snapshot = _degraded_snapshot(report_date, reason)

        # 持久化快照。brief_summary 由受控构造函数生成（复用 scheduler 旧链路逻辑），
        # briefing.py 对 market_snapshot 强制要求该字段，缺失则 brief_evening 降级。
        await self.ctx.node_api.save_analysis_report(
            report_type="market_snapshot",
            report_date=report_date,
            data_source="snapshot_builder",
            content={
                "brief_summary": build_market_snapshot_brief_summary(snapshot),
                "snapshot": snapshot,
                "snapshot_kind": snapshot_kind,
                "review_degraded": review_degraded,
                "review_status": review_status,
            },
        )

        # 仅 full snapshot 触发后续 iterate -> broadcast 链路
        if snapshot_kind == "full":
            iterate_payload: ReportPayload = {"report_date": report_date}
            await self.ctx.event_bus.publish(
                CHANNEL_ITERATE,
                payload=iterate_payload,
            )
        elif snapshot_kind == "quick":
            # quick snapshot 直接触发 broadcast（晚间双人播报）。
            # 为什么跳过 iterate：brief_evening 只聚合 review 报告（quick review 已生成），
            # 不依赖 iterate 分析；quick 链路补跑 iterate 是重复 LLM 消耗且无消费方。
            # 此前 quick 链路止步 snapshot 不触发 broadcast，15:30 无晚间双人播报
            # （2026-08-16 修复）。
            broadcast_payload: ReportPayload = {
                "report_date": report_date,
                "snapshot_kind": "quick",
                "review_status": review_status,
            }
            await self.ctx.event_bus.publish(
                CHANNEL_BROADCAST,
                payload=broadcast_payload,
            )

        logger.info("snapshot_done", report_date=report_date, snapshot_kind=snapshot_kind)


class IterateConsumer(BaseConsumer):
    """迭代分析消费者。

    auto：跑 A 链路写 iterate 报告；manual：跳过 LLM/写库/邮件。
    两种模式都必须发布 broadcast，否则晚报会因 A 链路跳过而断链。
    """

    @property
    def channel(self) -> str:
        return CHANNEL_ITERATE

    async def handle(self, event: Event) -> None:
        payload = cast(ReportPayload, event.payload)
        report_date = payload["report_date"]

        # 正式晚报由 review 直接生成，自动评估只能读取已持久化的成品。
        # 落库失败交由当前事件重试，避免评到旧的 quick 临时版。
        auto = settings.iterate_report_mode == "auto"
        if auto and not await build_and_persist_brief("evening", report_date):
            raise ValueError("evening brief build/persist failed before iterate")
        try:
            if auto:
                # lazy import：避免 domain.jobs 与 event_consumers 的循环依赖
                from aistock_agent.domain.jobs import run_iterate_report

                result = await run_iterate_report(report_date, force=True)
                logger.info(
                    "iterate_report_done",
                    report_date=report_date,
                    status=str(result.get("status")),
                )
            else:
                # manual：服务器不自动调 LLM、不写库、不发邮件，等本地脚本触发。
                logger.info("iterate_auto_report_skipped", report_date=report_date)
        finally:
            # 无论 iterate 跑/跳过/失败，都要发广播，避免晚报断链。
            broadcast_payload: ReportPayload = {
                "report_date": report_date,
                "snapshot_kind": "full",
                "review_status": "ok",
            }
            if auto:
                broadcast_payload["evening_brief_saved"] = True
            await self.ctx.event_bus.publish(
                CHANNEL_BROADCAST,
                payload=broadcast_payload,
            )
        logger.info("iterate_done", report_date=report_date)


class BroadcastConsumer(BaseConsumer):
    """晚间播报消费者（链路终点）。"""

    @property
    def channel(self) -> str:
        return CHANNEL_BROADCAST

    async def handle(self, event: Event) -> None:
        payload = cast(ReportPayload, event.payload)
        report_date = payload["report_date"]
        snapshot_kind = payload.get("snapshot_kind")
        review_status = payload.get("review_status")
        provisional_reason: str | None = None
        if snapshot_kind == "quick":
            provisional_reason = "quick_snapshot_only"
        elif review_status and review_status != "ok":
            provisional_reason = f"review_{review_status}"
        if provisional_reason:
            logger.warning(
                "broadcast_uses_provisional_review",
                report_date=report_date,
                snapshot_kind=snapshot_kind,
                review_status=review_status,
            )

        already_saved = (
            payload.get("evening_brief_saved") is True
            and snapshot_kind == "full" and review_status == "ok"
        )
        if not already_saved and not await build_and_persist_brief(
            "evening", report_date, provisional_reason=provisional_reason
        ):
            raise ValueError("evening brief build/persist failed")

        state = _make_consumer_state(report_date, brief_type="evening")
        await broadcast_agent.run(state)
        logger.info("broadcast_done", report_date=report_date)


class PredictionConsumer(BaseConsumer):
    """review_done 预测消费者（独立消费组 prediction_chain，S1/S2）。

    语义：
    - ok / gate_skipped：predict_from_trace 内已完成落库，直接收尾；
    - llm_failed / parse_failed：retry-once（退避 2s）后仍失败 → 抛异常，
      由 _consumer_loop 的 event_bus.retry(event) 接管（超过 max_retries 进 DLQ）；
    - TraceUnavailableError：不重试，落 skipped（硬约束 7）。
    """

    consumer_group = PREDICTION_CONSUMER_GROUP

    @property
    def channel(self) -> str:
        return CHANNEL_REVIEW_DONE

    async def handle(self, event: Event) -> None:
        payload = cast(ReviewDonePayload, event.payload)
        report_date = str(payload.get("report_date") or "")
        trace_id = str(payload.get("trace_id") or "")

        try:
            result, _ = await predict_from_trace(trace_id, report_date)
        except TraceUnavailableError as exc:
            # 溯源不可用：不重试，直接落 skipped（缓存/DB 均无法重建 trace）
            await save_skipped_prediction(f"review:{report_date}", str(exc))
            logger.warning("prediction_trace_unavailable", report_date=report_date, error=str(exc))
            return

        if result.status in {"ok", "gate_skipped"}:
            # ok 已完整落库；gate_skipped 已落 skipped（predict_from_trace 内完成）
            logger.info("prediction_done", status=result.status, report_date=report_date)
            return

        if result.status in {"llm_failed", "parse_failed"}:
            # retry-once（指数退避），仅可重试状态（S2）
            await asyncio.sleep(PREDICTION_RETRY_BACKOFF_SEC)
            result, _ = await predict_from_trace(trace_id, report_date)
            if result.status in {"llm_failed", "parse_failed"}:
                # 事件级失败 → _consumer_loop 捕获后 event_bus.retry(event) → DLQ
                raise PredictionRetryExhaustedError(
                    f"prediction retry exhausted: status={result.status}, report_date={report_date}"
                )
            logger.info("prediction_retry_succeeded", status=result.status, report_date=report_date)
            return

        raise RuntimeError(f"unexpected prediction status: {result.status}")


class SectorTraceConsumer(BaseConsumer):
    """板块溯源消费：review_done(ok) → 主因板块事件层归因（Spec D · 溯源环）。

    独立消费组 sector_chain（与 prediction_chain 并列），失败走 event_bus.retry→DLQ。
    review 无主因板块 → 跳过不产出（日志）。

    级联预判（Spec D · 预判环生产触发，spec §13.1 方案 A）：**链组装/保存之后**并行
    调 predict_sector（同一 handler 内，非新增事件/触发通道）——先有当日链，预判的
    输入组装（P2' 依据增强）才可能读到链；sector_snapshot 用溯源快照（板块行情 +
    事件证据），当日大盘结论由 predict_sector 内部 _market_trace_brief 主动拉取
    （输入组装级联）。落库 source_type="sector_prediction"（Node 按
    (source_type, source_id) 幂等 upsert，review_done quick/full 重复触发不堆积），
    status 默认 pending → 16:00 到期验证 → prediction_verified_scan → 板块预判迭代。
    预判失败仅日志不阻断（绝不因预判问题把溯源事件重试进 DLQ）；链保存与级联预判
    两个 try 相互独立（链保存失败不跳过级联，级联失败不影响已保存的链）。
    """

    consumer_group = "sector_chain"

    @property
    def channel(self) -> str:
        return CHANNEL_REVIEW_DONE

    async def handle(self, event: Event) -> None:
        payload = cast(ReviewDonePayload, event.payload or {})
        report_date = str(payload.get("report_date") or "")
        report = await node_api.get_analysis_report(report_type="review", report_date=report_date)
        sectors = extract_primary_sectors({"report": report})
        if not sectors:
            logger.info("sector_trace_skip_no_primary_sector", report_date=report_date)
            return
        index_pct = _review_index_pct(report)
        # 显式 dict[str, object]：dict 值类型不变，字面量推断出的窄联合类型无法传给
        # run_sector_trace/save_sector_trace_report 的 dict[str, object] 形参
        parent_ref: dict[str, object] = {
            "source_report_type": "review",
            "report_date": report_date,
            "index_pct": index_pct,
        }

        # 级联预判入参（板块名 + 溯源快照 + 提取来源/弱标记 + 归因置信度），链保存后再消费（P0' 时序）
        cascades: list[tuple[str, dict[str, object], str, bool, ConfidenceLevel]] = []

        async def _one(hit: SectorHit, *, fallback_level: str = "") -> SectorTraceRunResult | None:
            # 兜底命中（T2/T3）必须真跑一遍板块溯源（不是只点名入链）：fallback_level
            # 非空即代表该板块来自兜底（补跑），补跑前后各记一条留痕日志
            # （sector / 来源级别 T2|T3 / 耗时），与 T1 日志分离便于对账。
            # 返回成功结果供 gather 汇总（失败返回 None 且逐项隔离，见 except）。
            if fallback_level:
                logger.info(
                    "sector_trace_fallback_started",
                    report_date=report_date,
                    sector=hit.name,
                    fallback_level=fallback_level,
                    extraction_source=hit.source,
                )
            started = time.monotonic()
            try:
                result = await run_sector_trace(
                    report_date=report_date,
                    sector_name=hit.name,
                    sector_row=hit.row,
                    parent_trace_ref=parent_ref,
                    # 逐板块不自写报告：gather 结束后由 save_sector_trace_report 聚合写
                    # 一次（同键 upsert 下逐板块各写一次会互相覆盖，报告层只剩最后一个）
                    persist_report=False,
                )
                # Task 9.1：提取来源/弱标记随溯源结果携带（链组装 children[].extraction
                # 与 root.evidence_weak 消费）——主链命中为正常依据，T2/T3 兜底为弱依据
                result.extraction = {"source": hit.source, "weak": hit.weak}
                # R14：命中的快照行随结果携带（链组装 children[].ts_code/sector_std 消费，
                # 供前端按权威名/代码桥接角色徽）
                result.sector_row = dict(hit.row)
                cascades.append(
                    (
                        hit.name,
                        result.snapshot,
                        hit.source,
                        hit.weak,
                        _sector_result_confidence(result),
                    )
                )
                logger.info(
                    "sector_trace_done",
                    report_date=report_date,
                    sector=hit.name,
                    extraction_source=hit.source,
                    extraction_weak=hit.weak,
                )
                if fallback_level:
                    logger.info(
                        "sector_trace_fallback_done",
                        report_date=report_date,
                        sector=hit.name,
                        fallback_level=fallback_level,
                        extraction_source=hit.source,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                    )
                return result
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "sector_trace_one_failed",
                    report_date=report_date,
                    sector=hit.name,
                    error=str(exc),
                )
                if fallback_level:
                    # 逐项隔离：单板块补跑失败只留痕 + 该板块如实未确认（不入链），
                    # 其它板块与链保存不受影响。
                    logger.warning(
                        "sector_trace_fallback_failed",
                        report_date=report_date,
                        sector=hit.name,
                        fallback_level=fallback_level,
                        extraction_source=hit.source,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        error=str(exc),
                    )
                return None

        # 兜底命中（T2/T3，弱依据）与主链命中（T1）**分流**后一并并行溯源：
        # - T1 命中：fallback_level 恒为空 → 调用次数/入参/日志与既有行为逐字一致；
        # - 兜底命中：逐个真跑 run_sector_trace（复用既有实现与并发/降级策略），
        #   产物带 timeline/extraction/sector_row 入链 → 弱归因日 children 也有真实
        #   trace_summary（前端「未确认不显示」过滤后仍有内容）；
        # - 分流而非"对同一板块再跑一遍"：避免把弱归因日的 LLM/检索成本翻倍。
        primary_hits = [hit for hit in sectors if not hit.weak]
        fallback_hits = [hit for hit in sectors if hit.weak]
        if len(fallback_hits) > SECTOR_TRACE_FALLBACK_MAX_SECTORS:
            logger.info(
                "sector_trace_fallback_truncated",
                report_date=report_date,
                total=len(fallback_hits),
                kept=SECTOR_TRACE_FALLBACK_MAX_SECTORS,
                dropped=[
                    hit.name
                    for hit in fallback_hits[SECTOR_TRACE_FALLBACK_MAX_SECTORS:]
                ],
            )
            fallback_hits = fallback_hits[:SECTOR_TRACE_FALLBACK_MAX_SECTORS]

        gathered = await asyncio.gather(
            *(_one(hit) for hit in primary_hits),
            *(
                _one(hit, fallback_level=_fallback_level(hit.source))
                for hit in fallback_hits
            ),
        )
        # gather 返回顺序 = 入参顺序（T1 主链命中在前、兜底命中按提取顺序在后）→
        # 聚合报告的板块顺序确定，不随各板块完成先后漂移；失败项为 None（逐项隔离）。
        traced: list[SectorTraceRunResult] = [item for item in gathered if item is not None]
        # 链组装沿用既有 list[object] 契约（attribution_chain 按属性鸭子类型消费结果）
        results: list[object] = list(traced)

        # 写入收敛为**一次**：当天全部已溯源板块落进同一份 sector_trace 报告。
        # 此前逐板块各写一次同键 (report_type, report_date, COALESCE(user_id,'')) 报告
        # → Node upsert 互相覆盖，报告层只剩最后一个板块（生产实证全库仅 2 条、
        # display_report.sectors 长度恒为 1），app-api sector-insight 的 review_primary
        # 候选随之退化。写失败只 warning（对齐既有"单板块写失败=只留痕"语义，不把
        # review_done 事件拖进 retry/DLQ）；失败板块不在 results 中故不进 sectors。
        if traced:
            try:
                written = await save_sector_trace_report(
                    report_date=report_date,
                    results=traced,
                    parent_trace_ref=parent_ref,
                )
                logger.info(
                    "sector_trace_report_saved",
                    report_date=report_date,
                    sector_count=len(written),
                    sectors=written,
                )
            except Exception as exc:  # noqa: BLE001 — 报告写失败只留痕，不阻断链/预判
                logger.warning(
                    "sector_trace_report_save_failed",
                    report_date=report_date,
                    error=str(exc),
                )

        # P1a-3：溯源完成（results 非空）→ 组装大盘-板块归因链并 internal 保存。
        # 链保存失败只 warning 不阻断（溯源已逐板块落库，兼容降级约束）。
        if results:
            try:
                from aistock_agent.domain.attribution.attribution_chain import (
                    AttributionChainStore,
                    assemble_attribution_chain,
                    load_chain_peripheral_events,
                    load_chain_warehouse_events,
                )

                # 链事件层（spec §3.2-4）：当日中台存量事件读一次，供全部板块做
                # "中台优先"匹配（检索补漏由各板块溯源快照自带的定向检索来源承担）；
                # 外围事件单独读出，仅走 root.peripheral_events 通道（不进 children 池）。
                warehouse_events = await load_chain_warehouse_events(report_date)
                peripheral_events = await load_chain_peripheral_events(report_date)
                chain = assemble_attribution_chain(
                    report_date,
                    {"report": report},
                    results,
                    warehouse_events=warehouse_events,
                    peripheral_events=peripheral_events,
                )
                await AttributionChainStore().save(report_date, chain)
            except Exception as exc:  # noqa: BLE001 — 链保存失败不阻断（溯源已落库）
                logger.warning(
                    "attribution_chain.save_failed",
                    report_date=report_date,
                    error=str(exc),
                )

        # P0'（spec §13.1 方案 A）：级联预判**移到链组装/保存之后**——预判输入组装
        # （P2' 依据增强）需读当日链；gather 并行触发（串行 for 会让每板块一次 LLM
        # 调用线性累加）。级联失败只 warning（溯源与链已落库），与链保存 try 独立。
        # Task 9.1：兜底命中（弱依据）照常触发预判，只把来源/弱标记带进产物留痕。
        async def _cascade_one(
            sector_name: str,
            sector_snapshot: dict[str, object],
            extraction_source: str,
            attribution_weak: bool,
            confidence: ConfidenceLevel,
        ) -> None:
            try:
                await _cascade_sector_prediction(
                    report_date=report_date,
                    sector_name=sector_name,
                    sector_snapshot=sector_snapshot,
                    extraction_source=extraction_source,
                    attribution_weak=attribution_weak,
                    confidence=confidence,
                )
            except Exception as exc:  # noqa: BLE001 — 级联失败不得阻断/回滚溯源与链
                logger.warning(
                    "sector_cascade_predict_failed",
                    report_date=report_date,
                    sector=sector_name,
                    error=str(exc),
                )

        if cascades:
            await asyncio.gather(*(_cascade_one(*item) for item in cascades))


def _review_index_pct(report: dict[str, object] | None) -> float | None:
    """从 review 报告快照解析大盘指数涨跌幅（缺失返回 None）。

    解析规则与归因链共用 attribution_chain.index_pct_from_snapshot：真实快照键为
    a_share.indexes（旧四候选键仅作兼容回退），避免两处漂移导致
    parent_trace_ref.index_pct 恒 None。

    形参允许 None（get_analysis_report 可返回 None）：下方 isinstance(report, dict)
    守卫对 None 直接降级为 None，语义不变。
    """
    content = report.get("content") if isinstance(report, dict) else None
    content = content if isinstance(content, dict) else None
    mt = content.get("market_trace") if isinstance(content, dict) else None
    mt = mt if isinstance(mt, dict) else None
    snapshot = mt.get("snapshot") if isinstance(mt, dict) else None
    if not isinstance(snapshot, dict):
        return None
    return index_pct_from_snapshot(snapshot)


async def _cascade_sector_prediction(
    *,
    report_date: str,
    sector_name: str,
    sector_snapshot: dict[str, object],
    extraction_source: str = "",
    attribution_weak: bool = False,
    confidence: ConfidenceLevel = "low",
) -> None:
    """板块溯源后的级联预判（Spec D · 预判环生产触发，输入组装非事件驱动）。

    失败绝不 raise：板块溯源事件已成功，预判失败（resolve 失败 / LLM 失败 / 落库
    失败）只记日志——否则会把整个 review_done 事件拖进 retry/DLQ（错误归属）。

    Task 9.1：`extraction_source`/`attribution_weak` 为板块提取的（弱）依据标记，
    透传 predict_sector 写入预判留痕（弱归因日兜底命中时点亮），不影响预判触发本身。

    LINEAGE-01：`confidence` 为板块归因置信度；`sector_prediction_confidence_gate_enabled`
    开启时仅 high/medium 触发，low 跳过并留痕（默认关闭 = 全跑，零回归）。
    """
    if not should_run_sector_prediction(
        confidence,
        gate_enabled=settings.sector_prediction_confidence_gate_enabled,
    ):
        logger.info(
            "sector_prediction_skipped_low_confidence",
            report_date=report_date,
            sector=sector_name,
            confidence=confidence,
        )
        return
    try:
        prediction = await predict_sector(
            report_date=report_date,
            sector_name=sector_name,
            sector_snapshot=sector_snapshot,
            extraction_source=extraction_source,
            attribution_weak=attribution_weak,
        )
    except Exception as exc:  # noqa: BLE001 — 级联预判失败不阻断溯源链路
        logger.warning(
            "sector_prediction_cascade_failed",
            report_date=report_date,
            sector=sector_name,
            error=str(exc),
            exc_info=True,
        )
        return
    if prediction is None:
        logger.info(
            "sector_prediction_cascade_skipped",
            report_date=report_date,
            sector=sector_name,
        )
        return
    logger.info(
        "sector_prediction_done",
        report_date=report_date,
        sector=sector_name,
        prediction_status=prediction.prediction_status,
    )


def _make_consumer_state(
    report_date: str,
    *,
    intent: str | None = None,
    brief_type: str | None = None,
) -> AgentState:
    """构造 consumer 触发的 AgentState（trigger_source=scheduler 使报告写 DB）。"""
    state: AgentState = {
        "messages": [],
        "session_id": f"event_chain_{intent or brief_type or 'report'}_{report_date}",
        "user_id": None,
        "favorites": [],
        "intent": intent,
        "symbol": None,
        "tag_code": None,
        "analysis_reports": {},
        "trigger_source": "scheduler",
        "report_date": report_date,
        "final_response": None,
    }
    if brief_type is not None:
        state["brief_type"] = brief_type
    return state


# ============================================================================
# 消费者生命周期管理
# ============================================================================

_all_tasks: list[asyncio.Task[None]] = []


async def _dispatch_events(consumer: BaseConsumer, events: list[Event]) -> None:
    """把事件交给既有处理分支（新消息与 PEL 认领消息共用，避免复制分发逻辑）。

    处理成功才 XACK；失败走 event_bus.retry（失败的事件不 XACK，留在 PEL 等下次认领）。
    """
    for event in events:
        try:
            await consumer.handle(event)
            await consumer.ctx.event_bus.ack(
                consumer.channel, event.event_id, group=event.group
            )
        except Exception as e:
            logger.error(
                "consumer_handle_failed",
                channel=consumer.channel,
                event_id=event.event_id,
                error=str(e),
                exc_info=True,
            )
            await consumer.ctx.event_bus.retry(event)


async def _consumer_loop(
    consumer: BaseConsumer,
    consumer_name: str,
    *,
    block_ms: int = 5000,
    group: str | None = None,
) -> None:
    """单个 consumer 的消费循环。

    group：消费组名；None 使用 EventBus 默认组（evening_chain）。
    独立链路（如 prediction_chain）由 start_all_consumers 显式传入。

    每轮先认领本消费者组 PEL 中空闲超阈值的消息（进程崩溃在 XACK 前的兜底恢复），
    再读新消息；两者都走同一处理分支。
    """
    logger.info("consumer_started", channel=consumer.channel, consumer=consumer_name, group=group)
    while True:
        try:
            if settings.event_bus_pel_reclaim_enabled:
                reclaimed = await consumer.ctx.event_bus.reclaim_pending(
                    consumer.channel,
                    consumer_name,
                    group=group,
                    min_idle_ms=settings.event_bus_pel_min_idle_ms,
                    count=settings.event_bus_pel_reclaim_batch,
                )
                await _dispatch_events(consumer, reclaimed)
            events = await consumer.ctx.event_bus.consume(
                consumer.channel,
                consumer_name,
                block_ms=block_ms,
                group=group,
            )
            await _dispatch_events(consumer, events)
        except asyncio.CancelledError:
            logger.info("consumer_cancelled", channel=consumer.channel)
            raise
        except Exception as e:
            logger.error(
                "consumer_loop_error",
                channel=consumer.channel,
                error=str(e),
                exc_info=True,
            )
            await asyncio.sleep(1)


def start_all_consumers(ctx: ConsumerContext) -> list[asyncio.Task[None]]:
    """启动全部 7 个消费者。返回 Task 列表用于管理。

    消费组：PredictionConsumer 走独立组 prediction_chain；SectorTraceConsumer
    走独立组 sector_chain；其余 5 个不传 group（默认组 evening_chain），
    保持既有行为零改动。
    """
    consumers = [
        ReviewQuickConsumer(ctx),
        ReviewFullConsumer(ctx),
        SnapshotConsumer(ctx),
        IterateConsumer(ctx),
        BroadcastConsumer(ctx),
        PredictionConsumer(ctx),
        SectorTraceConsumer(ctx),
    ]
    tasks = []
    for c in consumers:
        name = f"{c.channel}_consumer"
        task = asyncio.create_task(_consumer_loop(c, name, group=c.consumer_group), name=name)
        tasks.append(task)
    _all_tasks.extend(tasks)
    return tasks


async def stop_all_consumers() -> None:
    """优雅停止全部消费者。"""
    for task in _all_tasks:
        task.cancel()
    for task in _all_tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    _all_tasks.clear()
    logger.info("all_consumers_stopped")
