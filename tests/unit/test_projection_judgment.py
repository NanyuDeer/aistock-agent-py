"""C13 阶段 3：通用 judgment 可复用 card/notification 投影。

review 的 ``ProjectionSource`` 与 midday/event 的 ``Judgment`` 共享同一份
``JudgmentView`` 契约；card/notification 只读契约字段，long_form 仍要求
``ProjectionSource``（长文叙事依赖 trace/snapshot）。
"""

import pytest

from aistock_agent.projection.card import CardProjector
from aistock_agent.projection.contract import EvidenceRef, build_projection_source
from aistock_agent.projection.judgment import Judgment
from aistock_agent.projection.notification import NotificationProjector
from aistock_agent.projection.registry import get_projector
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

_EXPECTED_REVIEW_CARD = (
    "【A股收盘溯源】2026-07-17\n"
    "主因：央行降准释放流动性是主因\n"
    "置信度：high\n"
    "反证：上证指数\n"
    "下一步：降准对银行净息差的长期影响尚不明确\n"
    "来源：cls｜央行宣布降准、tushare:index_daily｜上证指数、yfinance｜标普500"
)

_EXPECTED_REVIEW_NOTIFICATION = (
    "A股收盘 2026-07-17：央行降准释放流动性是主因\n"
    "置信度：high\n"
    "反证：1 条\n"
    "观察：降准对银行净息差的长期影响尚不明确"
)


def _generic_judgment() -> Judgment:
    """构造 midday 形态的通用 judgment。"""
    return Judgment(
        kind="midday",
        trade_date="2026-08-24",
        card_title="盘中报",
        notification_prefix="盘中",
        status="ok",
        primary_cause="上午量能萎缩，午后关注政策催化",
        counter_evidence=(
            EvidenceRef(source_id="midday_risk_0", provider="", title="量能不足", url=None),
        ),
        confidence="medium",
        next_steps=("观察午后量能", "跟踪政策面"),
        sources=(
            EvidenceRef(
                source_id="s1",
                provider="cls",
                title="新闻标题",
                url="https://example.com/1",
            ),
        ),
    )


@pytest.mark.asyncio
async def test_review_card_output_byte_identical():
    source = build_projection_source(_make_valid_trace(), _make_valid_snapshot())
    assert await CardProjector().render(source) == _EXPECTED_REVIEW_CARD


@pytest.mark.asyncio
async def test_review_notification_output_byte_identical():
    source = build_projection_source(_make_valid_trace(), _make_valid_snapshot())
    assert await NotificationProjector().render(source) == _EXPECTED_REVIEW_NOTIFICATION


@pytest.mark.asyncio
async def test_generic_judgment_renders_card_and_notification():
    judgment = _generic_judgment()

    card = await get_projector("card").render(judgment)
    notification = await get_projector("notification").render(judgment)

    assert card.startswith("【盘中报】2026-08-24")
    assert "主因：上午量能萎缩，午后关注政策催化" in card
    assert "反证：量能不足" in card
    assert "下一步：观察午后量能；跟踪政策面" in card
    assert "来源：cls｜新闻标题" in card

    assert notification.startswith("盘中 2026-08-24：上午量能萎缩")
    assert len(notification.splitlines()) <= 5


@pytest.mark.asyncio
async def test_long_form_rejects_generic_judgment():
    with pytest.raises(TypeError, match="long_form projector requires ProjectionSource"):
        await get_projector("long_form", llm=object()).render(_generic_judgment())
