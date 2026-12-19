"""review 独立反证适配器（节点 07）。

把 ``MarketTraceResult + MarketTraceSnapshot`` 适配到通用独立反证引擎
``research.refutation.engine.review``：

- **证据只取自冻结快照 ``snapshot.sources``**（不把检索结果纳入反证，与任务 6 的
  ``stock_trace.py`` 同口径；``extra_sources`` 仅为签名兼容保留，不进入证据集合）；
- 任意字段含 ``published_at_precision_unverified`` 的来源、缺 ``occurred_at`` /
  ``occurred_at > captured_at`` / 缺 ``captured_at`` 或空内容的来源一律
  ``eligible=False``，由引擎 ``admit`` 计入 ``coverage.excluded``（不造时间、不假证据）；
- 原判断的候选结论作为 ``claims``，主因取 ``trace.primary_chain_id``（找不到主因
  时引擎 abstain 为 ``inconclusive``）；
- 任何异常（LLM 超时/网络/解析失败）都收敛为 ``inconclusive`` + 原因，记录 warning，
  **绝不阻塞主链**。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime

from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.config import settings
from aistock_agent.research.refutation.engine import (
    Claim,
    Contract,
    Coverage,
    Evidence,
    Question,
    RefutationResult,
    admit,
    review,
)
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)

LOG = logging.getLogger(__name__)

_PRECISION_UNVERIFIED = "published_at_precision_unverified"
_CONTENT_LIMIT = 1600
#: 模型输出未通过引擎一致性校验（如 primary verdict mismatch / invalid citation）时的最大尝试次数。
#: 1 次首次 + 2 次带纠正提示重试（与任务收尾「重试 2 次后跳过」口径一致）。
_MAX_ATTEMPTS = 3
#: 重试时追加给模型的纠正提示（不改 engine.py 的公共规则）；拼接上一轮具体校验错误便于自愈。
_CORRECTIVE_HINT = (
    "【纠正提示】上一轮输出未通过确定性校验。请重新核对并严格遵守："
    "独立发现/对比阶段的所有 evidence_ids 只能引用输入或本轮独立发现中已出现的证据 ID；"
    "主因 claim_id 若列为 verdict=unknown，overall_verdict 必须是 inconclusive；"
    "若主因列为 weakened 或 overturned，overall_verdict 必须与主因 verdict 一致；"
    "claim_refutations 的 claim_id 不得重复且只能来自原判断 claims；"
    "整体非 inconclusive 时至少引用一个证据 ID。"
)


def _ensure_aware(value: datetime | None) -> datetime | None:
    """统一成带时区时间：naive 时间按 UTC 处理（与 review_adapter 同惯例）。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _has_precision_marker(record: SourceRecord) -> bool:
    """检查来源任意字段是否带未核验发布时间标记。

    任务 6 口径：检索结果的 ``published_at_precision_unverified`` 不参与独立反证。
    ``SourceRecord`` 没有 payload 槽位（默认 extra=ignore），故检查序列化后的全部
    已声明字段；若未来模型允许 extra，一并检查 ``model_extra``。
    """
    try:
        if _PRECISION_UNVERIFIED in record.model_dump_json():
            return True
    except Exception:  # pragma: no cover - 防御非标准对象
        pass
    extra = getattr(record, "model_extra", None)
    return isinstance(extra, Mapping) and _PRECISION_UNVERIFIED in str(extra)


def _to_evidence(
    source_id: str,
    record: SourceRecord,
    *,
    snapshot_captured_at: datetime,
) -> Evidence:
    """单条 ``SourceRecord`` → 引擎 ``Evidence``（不改写来源，只做准入判定）。"""
    raw_captured = _ensure_aware(record.captured_at)
    captured_at = raw_captured or snapshot_captured_at
    occurred_at = _ensure_aware(record.occurred_at)
    content = f"{record.title} {record.content}".strip()[:_CONTENT_LIMIT]

    eligible = True
    if not content:
        eligible = False
    if _has_precision_marker(record):
        eligible = False
    if raw_captured is None:
        eligible = False
    if occurred_at is None:
        eligible = False
    elif occurred_at > captured_at:
        eligible = False

    # occurred_at 为契约必填：缺失时用 captured_at 占位但 eligible=False（前面已判），
    # 绝不伪造一个看起来合理的业务时间。
    return Evidence(
        source_id=source_id,
        content=content,
        captured_at=captured_at,
        occurred_at=occurred_at if occurred_at is not None else captured_at,
        window_end=None,
        eligible=eligible,
    )


def _build_question(trace: MarketTraceResult, snapshot: MarketTraceSnapshot) -> Question:
    as_of = _ensure_aware(snapshot.captured_at)
    if as_of is None:  # pragma: no cover - captured_at 为必填字段
        raise ValueError("review snapshot captured_at 缺失")
    evidence = [
        _to_evidence(source_id, snapshot.sources[source_id], snapshot_captured_at=as_of)
        for source_id in sorted(snapshot.sources)
    ]
    return Question(
        question=f"{snapshot.trade_date} A股行情现象的可能原因",
        as_of=as_of,
        data_cutoff=as_of,
        frozen_at=as_of,
        evidence=evidence,
    )


def _build_claims(trace: MarketTraceResult) -> list[Claim]:
    """候选结论 → 引擎 claims；空结论/重复 id 跳过（避免整批校验失败）。"""
    claims: list[Claim] = []
    seen: set[str] = set()
    for candidate in trace.candidates:
        verdict = (candidate.verdict or "").strip()
        if not verdict or candidate.id in seen:
            continue
        seen.add(candidate.id)
        claims.append(Claim(claim_id=candidate.id, statement=verdict))
    return claims


def _make_infer(
    llm: object,
    *,
    corrective: bool = False,
    error_detail: str = "",
) -> Callable[[str, str, type[Contract]], Awaitable[object]]:
    """用模型输出的结构化 schema 契约包装 ``with_structured_output``。

    与 ``stock_trace.infer`` 同口径（``settings.stock_trace_structured_output_method``），
    但模型实例由调用方传入（review 复用其已配置的 deep_think 实例）。
    ``corrective=True``（重试轮）时对两个阶段都追加纠正提示（上一轮错误可能是
    独立发现引用未知 evidence_id，也可能是对比 verdict 不一致），并带上具体错误摘要。
    """

    detail = error_detail.strip()[:300]
    suffix = f"{_CORRECTIVE_HINT}\n上轮具体错误：{detail}" if detail else _CORRECTIVE_HINT

    async def _infer(system: str, data: str, schema: type[Contract]) -> object:
        system_content = f"{system}\n\n{suffix}" if corrective else system
        structured = llm.with_structured_output(  # type: ignore[attr-defined]
            schema, method=settings.stock_trace_structured_output_method
        )
        return await structured.ainvoke(
            [SystemMessage(content=system_content), HumanMessage(content=data)]
        )

    return _infer


async def refute_review(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    llm: object,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> RefutationResult:
    """对 review 归因结论跑一次独立反证（节点 07）。

    Args:
        trace: review 产出的归因结论（只读）。
        snapshot: 冻结快照；证据只来自 ``snapshot.sources``。
        llm: 支持 ``with_structured_output`` 的模型实例。
        extra_sources: 检索证据登记表；**不纳入反证证据**（与任务 6 口径一致），
            仅为调用方签名兼容保留。

    Returns:
        ``RefutationResult``；任何异常或证据不足都返回 ``inconclusive``（不抛）。
    """
    del extra_sources  # 明确：检索证据不参与独立反证（见模块 docstring）
    try:
        question = _build_question(trace, snapshot)
    except Exception as exc:  # pragma: no cover - 防御快照畸形
        LOG.warning("review_refutation_prepare_failed %s", type(exc).__name__)
        cutoff = _ensure_aware(snapshot.captured_at) or datetime.fromtimestamp(0, UTC)
        return RefutationResult(
            overall_verdict="inconclusive",
            overall_reason=f"独立反证失败：{type(exc).__name__}",
            evidence_ids=[],
            claim_refutations=[],
            coverage=Coverage(
                total=0,
                admitted=0,
                excluded={},
                start=None,
                end=None,
                cutoff=cutoff,
            ),
        )

    claims = _build_claims(trace)
    primary = trace.primary_chain_id
    attempts = 0
    last_error: Exception | None = None
    error_detail = ""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        attempts = attempt
        try:
            # 引擎的 ValueError 属于「模型输出未通过确定性校验」（如 primary verdict
            # mismatch / invalid citation / unknown source），带上一轮错误摘要重试；
            # 非 ValueError（网络/超时等）不重试，直接降级。
            return await review(
                question,
                claims,
                primary,
                _make_infer(
                    llm,
                    corrective=attempt > 1,
                    error_detail=error_detail,
                ),
            )
        except ValueError as exc:
            last_error = exc
            error_detail = str(exc)
            if attempt < _MAX_ATTEMPTS:
                LOG.warning(
                    "review_refutation_validation_retry %s attempt=%d/%d %s error=%s",
                    snapshot.snapshot_id,
                    attempt,
                    _MAX_ATTEMPTS,
                    type(exc).__name__,
                    error_detail,
                )
                continue
        except Exception as exc:  # noqa: BLE001 - 反证是附加链路，任何失败都不得阻塞主链
            last_error = exc
            break
    assert last_error is not None
    error_type = type(last_error).__name__
    LOG.warning(
        "review_refutation_failed %s attempts=%d/%d %s error=%s",
        snapshot.snapshot_id,
        attempts,
        _MAX_ATTEMPTS,
        error_type,
        str(last_error),
        exc_info=(type(last_error), last_error, last_error.__traceback__),
    )
    try:
        _admitted, coverage = admit(question)
    except Exception:  # pragma: no cover - 防御 admit 自身异常
        coverage = Coverage(
            total=len(question.evidence),
            admitted=0,
            excluded={},
            start=None,
            end=None,
            cutoff=question.as_of,
        )
    reason = (
        "独立反证未通过一致性校验，暂记为无法判断"
        if isinstance(last_error, ValueError)
        else "独立反证调用失败，暂记为无法判断"
    )
    return RefutationResult(
        overall_verdict="inconclusive",
        overall_reason=reason,
        evidence_ids=[],
        claim_refutations=[],
        coverage=coverage,
    )


__all__ = ["refute_review"]
