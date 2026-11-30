"""C13 阶段 3：midday 附加 judgment（同一次 LLM 输出追加字段）。"""

import json

from langchain_core.messages import AIMessage

from aistock_agent.agents.workers.midday import _build_midday_report
from aistock_agent.projection.midday import build_midday_judgment
from aistock_agent.prompts.workers.midday import MIDDAY_PROMPT
from aistock_agent.utils.output_parser import parse_midday_output


def _ai(payload: object) -> AIMessage:
    return AIMessage(content=json.dumps(payload, ensure_ascii=False))


# ── prompt 契约 ──


def test_prompt_declares_midday_judgment_fields():
    assert "midday_judgment" in MIDDAY_PROMPT
    for field in (
        "market_view",
        "primary_cause",
        "key_drivers",
        "confidence",
        "next_steps",
    ):
        assert field in MIDDAY_PROMPT
    # 机会/风险仍由系统生成，LLM 不在 judgment 中输出
    assert "供午报播报使用" in MIDDAY_PROMPT
    assert "仅存档，无消费端" not in MIDDAY_PROMPT


# ── parse_midday_output ──


def test_parse_midday_output_valid():
    payload = {
        "display_report": {"summary": "一句话", "details": "详情", "sections": []},
        "podcast_brief": "播报",
        "midday_judgment": {"market_view": "bullish", "primary_cause": "主因"},
    }
    display, brief, judgment = parse_midday_output([_ai(payload)])
    assert display is not None
    assert display["summary"] == "一句话"
    assert brief == "播报"
    assert judgment == {"market_view": "bullish", "primary_cause": "主因"}


def test_parse_midday_output_missing_judgment():
    payload = {"display_report": {"summary": "一句话"}, "podcast_brief": "播报"}
    display, brief, judgment = parse_midday_output([_ai(payload)])
    assert display is not None
    assert brief == "播报"
    assert judgment is None


def test_parse_midday_output_non_dict_judgment():
    payload = {
        "display_report": {"summary": "一句话"},
        "podcast_brief": "播报",
        "midday_judgment": ["not", "a", "dict"],
    }
    display, brief, judgment = parse_midday_output([_ai(payload)])
    assert display is not None
    assert judgment is None


# ── build_midday_judgment ──


def test_build_midday_judgment_normalizes_valid_fields():
    judgment = build_midday_judgment(
        {
            "market_view": "bullish",
            "primary_cause": "  政策催化  ",
            "key_drivers": ["金融护盘", "金融护盘", " ", "外资回流"],
            "confidence": "high",
            "next_steps": ["观察量能", "观察量能", "跟踪政策"],
        },
        report_date="2026-08-24",
        summary="一句话",
        opportunities=["半导体"],
        risks=["高位股回调", "量能不足"],
    )

    assert judgment.kind == "midday"
    assert judgment.card_title == "盘中报"
    assert judgment.notification_prefix == "盘中"
    assert judgment.status == "ok"
    assert judgment.trade_date == "2026-08-24"
    assert judgment.primary_cause == "政策催化"
    assert judgment.confidence == "high"
    assert judgment.next_steps == ("观察量能", "跟踪政策")
    assert judgment.sources == ()
    assert judgment.extra["market_view"] == "bullish"
    assert judgment.extra["key_drivers"] == ["金融护盘", "外资回流"]
    assert judgment.extra["opportunities"] == ["半导体"]
    assert judgment.extra["risks"] == ["高位股回调", "量能不足"]
    assert judgment.extra["summary"] == "一句话"


def test_build_midday_judgment_falls_back_to_summary():
    judgment = build_midday_judgment(
        None,
        report_date="2026-08-24",
        summary="上午指数分化",
        opportunities=[],
        risks=[],
    )
    assert judgment.primary_cause == "上午指数分化"
    assert judgment.confidence == "medium"
    assert judgment.next_steps == ()
    assert judgment.extra["market_view"] == "neutral"
    assert judgment.extra["key_drivers"] == []


def test_build_midday_judgment_degrades_invalid_enum():
    judgment = build_midday_judgment(
        {"market_view": "爆炸", "confidence": "certain"},
        report_date="2026-08-24",
        summary="",
        opportunities=[],
        risks=[],
    )
    assert judgment.extra["market_view"] == "neutral"
    assert judgment.confidence == "medium"
    assert judgment.primary_cause is None


def test_build_midday_judgment_risks_become_counter_evidence():
    judgment = build_midday_judgment(
        {},
        report_date="2026-08-24",
        summary="一句话",
        opportunities=["半导体"],
        risks=["量能不足", "高位股回调"],
    )
    assert [ref.source_id for ref in judgment.counter_evidence] == [
        "midday_risk_0",
        "midday_risk_1",
    ]
    assert [ref.title for ref in judgment.counter_evidence] == ["量能不足", "高位股回调"]
    assert all(ref.provider == "" and ref.url is None for ref in judgment.counter_evidence)


# ── _build_midday_report 注入 ──


def _display() -> dict[str, object]:
    return {
        "summary": "上午指数分化，午后关注量能",
        "sections": [
            {"title": "上午盘面回顾", "conclusion": "回顾"},
            {"title": "午后前瞻", "opportunities": []},
        ],
        "details": "完整内容",
        "stocks": [],
        "risks": ["LLM风险"],
    }


def test_build_midday_report_includes_midday_judgment():
    report = _build_midday_report(
        _display(),
        "raw",
        "brief",
        opportunities=["半导体"],
        risks=["高位股回调"],
        midday_judgment={
            "market_view": "neutral",
            "primary_cause": "量能萎缩",
            "key_drivers": ["金融护盘"],
            "confidence": "low",
            "next_steps": ["观察午后量能"],
        },
        report_date="2026-08-24",
    )

    # 旧字段逐字不变
    assert report["schema_version"] == "2.1"
    assert report["display_report"]["summary"] == "上午指数分化，午后关注量能"
    assert report["podcast_brief"] == "brief"
    assert report["display_report"]["risks"] == ["高位股回调"]
    afternoon = next(
        s for s in report["display_report"]["sections"] if s["title"] == "午后前瞻"
    )
    assert afternoon["opportunities"] == ["半导体"]

    judgment = report["midday_judgment"]
    assert judgment["kind"] == "midday"
    assert judgment["trade_date"] == "2026-08-24"
    assert judgment["primary_cause"] == "量能萎缩"
    assert judgment["confidence"] == "low"
    assert judgment["opportunities"] == ["半导体"]
    assert judgment["risks"] == ["高位股回调"]
    assert judgment["next_steps"] == ["观察午后量能"]
    assert judgment["counter_evidence"][0]["title"] == "高位股回调"


def test_build_midday_report_degraded_still_has_judgment():
    report = _build_midday_report(None, "原始文本", podcast_brief="")
    assert report["schema_version"] == "1.0"
    judgment = report["midday_judgment"]
    assert judgment["kind"] == "midday"
    assert judgment["status"] == "ok"
    assert judgment["confidence"] == "medium"
    assert judgment["primary_cause"] is None
