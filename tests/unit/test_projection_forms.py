"""C13 阶段 2：同一判断 → 长文 / 卡片 / 通知三形态。

card / notification 均为代码模板确定性渲染，只读 ``ProjectionSource``：
- 不调 LLM、不改 source（``trace.model_dump`` 前后相等）
- 同一 source 连续 render 结果完全一致
- 字段缺失时降级为占位文案，通知永不超 5 行
"""

import pytest

from aistock_agent.projection.card import CardProjector
from aistock_agent.projection.contract import build_projection_source
from aistock_agent.projection.long_form import LongFormProjector
from aistock_agent.projection.notification import NotificationProjector
from aistock_agent.projection.registry import get_projector
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _ExplodingLLM:
    """任何调用都直接失败：用于证明 summary 已存在时不会触发 LLM。"""

    async def ainvoke(self, messages, **kwargs):  # noqa: ARG002
        raise AssertionError("should not call llm")


def _build_source(summary: str | None = "央行降准释放流动性"):
    """基于既有 fixture 构造三形态共享的 source。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(update={"attribution_summary": summary})
    return trace, snapshot, build_projection_source(trace, snapshot)


# ============================================================================
# 1. 注册中心：card / notification 无需额外依赖
# ============================================================================


def test_get_projector_card_and_notification():
    assert isinstance(get_projector("card"), CardProjector)
    assert isinstance(get_projector("notification"), NotificationProjector)


# ============================================================================
# 2. 同一 MarketTraceResult → 三形态：内容一致、形态不同
# ============================================================================


@pytest.mark.asyncio
async def test_same_trace_renders_three_forms():
    trace, snapshot, source = _build_source()

    long_form = await get_projector("long_form", llm=_ExplodingLLM()).render(source)
    card = await get_projector("card").render(source)
    notification = await get_projector("notification").render(source)

    # 三种形态都携带同一主因与置信度
    for text in (long_form, card, notification):
        assert "央行降准释放流动性" in text
        assert "high" in text

    # 形态互不相同（模板各异）
    assert len({long_form, card, notification}) == 3
    # 通知永不超过 5 行
    assert len(notification.splitlines()) <= 5

    # 卡片反证行来自 INDEX_000001_SH 对应 SourceRecord 的 title（"上证指数"）
    counter_line = next(
        line for line in card.splitlines() if line.startswith("反证：")
    )
    assert "上证指数" in counter_line

    # 卡片来源行优先展示主因候选的证据（NEWS_001 / INDEX_000001_SH），再列其他来源
    sources_line = next(
        line for line in card.splitlines() if line.startswith("来源：")
    )
    assert "cls｜央行宣布降准" in sources_line
    assert "tushare:index_daily｜上证指数" in sources_line
    assert "yfinance｜标普500" in sources_line

    # 长文列出全部来源
    assert "cls｜央行宣布降准" in long_form


# ============================================================================
# 3. 确定性：连续 render 一致，且不修改 trace
# ============================================================================


@pytest.mark.asyncio
async def test_card_notification_are_deterministic_and_readonly():
    trace, snapshot, source = _build_source()
    before = trace.model_dump(mode="json")

    card = get_projector("card")
    notification = get_projector("notification")

    card_first = await card.render(source)
    card_second = await card.render(source)
    notification_first = await notification.render(source)
    notification_second = await notification.render(source)

    assert card_first == card_second
    assert notification_first == notification_second
    assert trace.model_dump(mode="json") == before


# ============================================================================
# 4. 空字段降级：无候选 / 无未解问题 / 无观察项仍可渲染
# ============================================================================


@pytest.mark.asyncio
async def test_forms_degrade_on_empty_fields():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(
        update={
            "unresolved_questions": [],
            "observation_items": [],
            "candidates": [],
        }
    )
    source = build_projection_source(trace, snapshot)

    card = await CardProjector().render(source)
    notification = await NotificationProjector().render(source)

    assert "证据不足，未确认主因" in card
    assert "证据不足，未确认主因" in notification
    assert "反证：" not in card
    assert "下一步：" not in card
    assert len(notification.splitlines()) <= 5


# ============================================================================
# 5. 长文：summary 已存在时不触发 LLM（fake LLM 直接失败仍成功渲染）
# ============================================================================


@pytest.mark.asyncio
async def test_long_form_render_skips_llm_when_summary_present():
    trace, snapshot, source = _build_source()
    before = trace.model_dump(mode="json")

    text = await LongFormProjector(_ExplodingLLM()).render(source)

    assert "央行降准释放流动性" in text
    assert trace.model_dump(mode="json") == before
