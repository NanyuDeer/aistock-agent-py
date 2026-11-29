"""C13 阶段 3：午报播报优先消费结构化 midday_judgment。"""

from aistock_agent.agents.workers import midday_broadcast as mb


def _report(content: dict[str, object]) -> dict[str, object]:
    return {"id": 1, "report_type": "midday", "content": content}


def test_prefers_structured_judgment() -> None:
    content: dict[str, object] = {
        "midday_judgment": {
            "primary_cause": "量能萎缩",
            "key_drivers": ["金融护盘", "外资回流"],
            "opportunities": ["半导体", "低空经济"],
            "risks": ["高位股回调"],
        },
        "display_report": {"details": "很长的详情"},
        "podcast_brief": "摘要",
    }
    assert mb._extract_midday_brief(_report(content)) == (
        "主因：量能萎缩；"
        "驱动：金融护盘、外资回流；"
        "机会：半导体、低空经济；"
        "风险：高位股回调"
    )


def test_falls_back_to_podcast_brief_when_judgment_missing() -> None:
    content: dict[str, object] = {
        "display_report": {"details": "很长的详情"},
        "podcast_brief": "摘要",
        "schema_version": "2.1",
    }
    assert mb._extract_midday_brief(_report(content)) == "摘要"


def test_falls_back_to_details_when_judgment_and_brief_missing() -> None:
    content: dict[str, object] = {
        "display_report": {"details": "X" * 600},
        "podcast_brief": "",
        "schema_version": "2.1",
    }
    assert len(mb._extract_midday_brief(_report(content))) == mb._MIDDAY_BRIEF_CAP


def test_empty_judgment_falls_back() -> None:
    content: dict[str, object] = {
        "midday_judgment": {"primary_cause": "", "key_drivers": []},
        "display_report": {"details": "详情"},
        "podcast_brief": "摘要",
        "schema_version": "2.1",
    }
    assert mb._extract_midday_brief(_report(content)) == "摘要"
