"""政策催化关键词判定（2026-11-30 spec §4.4）。

样本取自生产 event_scrape 的真实文本。
"""

from aistock_agent.domain.rhythm.rhythm_policy import detect_policy_catalyst

# 11-27 真实抓取（节选）：主体词 + 主题词双命中
GOV_MEETING = {
    "title": "新华时评｜稳市场才能更好稳预期强信心",
    "summary": "",
    "payload": {
        "content": (
            "11月27日召开的国务院常务会议就持续深化资本市场投融资综合改革作出系列部署。"
            "会议明确提出“资本市场事关经济发展大局”，要实施好存量政策，谋划出台增量政策，"
            "加力发挥“国家队”稳市作用。"
        )
    },
}

# 反例：只命中主体词，无主题词
SAFETY_MEETING = {
    "title": "国常会研究安全生产隐患排查治理",
    "summary": "会议审议通过安全生产事故隐患排查治理条例草案",
    "payload": {"content": "国务院常务会议研究进一步加强和规范安全生产隐患排查治理工作。"},
}


def test_hits_when_both_subject_and_theme_present():
    facts = detect_policy_catalyst([GOV_MEETING], hit_date="2026-11-27")
    assert facts.active is True
    assert "国常会" in facts.matched_subject or "国务院常务会议" in facts.matched_subject
    assert "资本市场" in facts.matched_theme
    assert facts.hit_date == "2026-11-27"


def test_rejects_subject_only():
    """只命中「国常会」但无资本市场相关主题词 → 不算政策催化。"""
    facts = detect_policy_catalyst([SAFETY_MEETING])
    assert facts.active is False


def test_empty_records_is_inactive_not_error():
    facts = detect_policy_catalyst([])
    assert facts.active is False
    assert facts.matched_subject == []
    assert facts.matched_theme == []


def test_none_records_is_inactive():
    assert detect_policy_catalyst(None).active is False


def test_scans_multiple_records_and_returns_first_hit():
    facts = detect_policy_catalyst([SAFETY_MEETING, GOV_MEETING], hit_date="2026-11-27")
    assert facts.active is True
    assert facts.headline.startswith("新华时评")


def test_theme_word_in_content_not_title_is_enough():
    """财联社标题常不含「国常会」，正文才有——必须扫 content。"""
    record = {
        "title": "稳预期强信心",
        "summary": "",
        "payload": {"content": "国务院常务会议部署资本市场增量政策"},
    }
    assert detect_policy_catalyst([record]).active is True
