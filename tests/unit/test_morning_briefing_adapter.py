"""P1-3a 晨报契约适配器单元测试（确定性映射，不调用 LLM）。

覆盖：
- summary → headline（首行 + 80 字截断）/ summary / today_baseline
- risks → invalidators + risk_flags（含空列表 fallback）
- stocks → style_sector_hypotheses
- major_events → key_event_ids / evidence_ids（event_id / id / source_id，跳过空值）
- 无结构化情景 → 单一显式「无有效情景」
- 信封元数据固定口径（briefing_id / trading_date / profile / as_of / run_id 等）
- 缺失 display_report 不抛异常，返回带显式 fallback 的合法信封
"""

from datetime import date, datetime

from aistock_agent.agents.workers.morning_briefing import build_morning_envelope
from aistock_agent.research.contracts.briefing import BriefingEnvelope, MorningBody

REPORT_DATE = "2026-11-28"


def _report(**display_overrides: object) -> dict[str, object]:
    """构造晨报双层 dict（display_report 字段可覆盖）。"""
    display: dict[str, object] = {
        "summary": "隔夜美股走弱，A股开盘承压。\n第二行不进入标题。",
        "details": "完整晨报正文" * 30,
        "stocks": ["600519", "000858"],
        "risks": ["海外利率超预期", "成交量不足"],
    }
    display.update(display_overrides)
    return {
        "display_report": display,
        "podcast_brief": "播报摘要",
        "schema_version": "2.0",
    }


def test_maps_summary_to_headline_and_baseline() -> None:
    """headline 取 summary 首行；summary/today_baseline 保留完整摘要。"""
    report = _report()
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert isinstance(envelope, BriefingEnvelope)
    assert isinstance(envelope.body, MorningBody)
    assert envelope.headline == "隔夜美股走弱，A股开盘承压。"
    assert envelope.summary == "隔夜美股走弱，A股开盘承压。\n第二行不进入标题。"
    assert envelope.body.today_baseline == envelope.summary


def test_headline_clips_to_80_chars() -> None:
    """超长 summary 首行截断到 80 字。"""
    report = _report(summary="一" * 200)
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert len(envelope.headline) == 80
    assert envelope.headline == "一" * 80


def test_risks_map_to_risk_flags_only() -> None:
    """risks 只进 risk_flags；invalidators 来自情景失效条件，不是风险复述。"""
    report = _report(risks=["海外利率超预期", "成交量不足"])
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.risk_flags == ["海外利率超预期", "成交量不足"]
    assert envelope.body.invalidators == ["出现新的盘前事件或数据"]


def test_invalidators_derived_from_scenario_invalidators_deduped() -> None:
    """invalidators 取情景 invalidator 的非空去重值。"""
    report = _report(
        risks=[],
        scenarios=[
            {
                "label": "情景A",
                "trigger_conditions": ["条件A"],
                "expected_path": "路径A",
                "invalidator": "失效条件A",
            },
            {
                "label": "情景B",
                "trigger_conditions": ["条件B"],
                "expected_path": "路径B",
                "invalidator": "失效条件A",
            },
            {
                "label": "情景C",
                "trigger_conditions": ["条件C"],
                "expected_path": "路径C",
                "invalidator": "   ",
            },
        ],
    )
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.invalidators == ["失效条件A"]
    assert envelope.risk_flags == []


def test_invalidators_fallback_when_scenarios_lack_invalidator() -> None:
    """情景 invalidator 全为空 → invalidators 使用显式 fallback。"""
    report = _report(
        risks=[],
        scenarios=[
            {
                "label": "情景A",
                "trigger_conditions": ["条件A"],
                "expected_path": "路径A",
                "invalidator": "",
            }
        ],
    )
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.invalidators == ["盘前数据不足或出现新事件"]
    assert envelope.risk_flags == []


def test_plain_stock_codes_do_not_become_hypotheses() -> None:
    """股票代码字符串不是名称，不得写入 style_sector_hypotheses。"""
    report = _report(stocks=["600519", "", "000858"])
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.style_sector_hypotheses == []


def test_named_stock_dicts_map_to_hypotheses() -> None:
    """仅 dict 且 name 非空的股票项进入风格/板块假设。"""
    report = _report(
        stocks=[
            {"name": "贵州茅台"},
            {"code": "600519"},
            {"name": ""},
            {"name": "   "},
        ]
    )
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.style_sector_hypotheses == ["贵州茅台"]


def test_major_events_map_to_key_event_and_evidence_ids() -> None:
    """major_events 的 event_id / id / source_id 依次取第一个非空值。"""
    major_events: list[dict[str, object]] = [
        {"event_id": "e1"},
        {"id": "e2"},
        {"source_id": "e3"},
        {"event_id": ""},
        {"title": "无 id 事件"},
    ]
    report = _report()
    envelope = build_morning_envelope(
        report=report,
        report_date=REPORT_DATE,
        major_events=major_events,
    )

    assert envelope.body.key_event_ids == ["e1", "e2", "e3"]
    assert envelope.evidence_ids == ["e1", "e2", "e3"]


def test_no_structured_scenarios_falls_back_to_single_explicit_scenario() -> None:
    """无结构化情景 → 恰好一个显式「无有效情景」。"""
    report = _report()
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert len(envelope.body.scenarios) == 1
    scenario = envelope.body.scenarios[0]
    assert scenario.label == "无有效情景"
    assert scenario.trigger_conditions == ["盘前数据不足，无法形成可证伪判断"]
    assert scenario.expected_path == "不交易，等待盘中确认"
    assert scenario.invalidator == "出现新的盘前事件或数据"
    assert envelope.body.invalidators == ["出现新的盘前事件或数据"]


def test_default_scenario_records_insufficient_evidence() -> None:
    """走「无有效情景」兜底时必须写证据不足原因，否则契约自相矛盾。"""
    report = _report()
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.scenarios[0].label == "无有效情景"
    assert envelope.body.insufficient_evidence == ["盘前数据不足，无法形成可证伪判断"]


def test_structured_scenarios_keep_insufficient_evidence_empty() -> None:
    """有结构化情景时不得凭空补证据不足项。"""
    report = _report(
        scenarios=[
            {
                "label": "高开低走",
                "trigger_conditions": ["开盘涨超1%"],
                "expected_path": "冲高回落",
                "invalidator": "放量突破前高",
            }
        ]
    )
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.body.insufficient_evidence == []


def test_structured_scenarios_are_mapped_conservatively() -> None:
    """报告自带结构化情景时按字段映射，不额外编造。"""
    report = _report(
        scenarios=[
            {
                "label": "高开低走",
                "trigger_conditions": ["开盘涨超1%"],
                "expected_path": "冲高回落",
                "invalidator": "放量突破前高",
            }
        ]
    )
    envelope = build_morning_envelope(report=report, report_date=REPORT_DATE)

    assert len(envelope.body.scenarios) == 1
    scenario = envelope.body.scenarios[0]
    assert scenario.label == "高开低走"
    assert scenario.trigger_conditions == ["开盘涨超1%"]
    assert scenario.expected_path == "冲高回落"
    assert scenario.invalidator == "放量突破前高"


def test_envelope_metadata_is_fixed() -> None:
    """信封元数据口径固定，便于 RunArchive 跨日对比。"""
    envelope = build_morning_envelope(report=_report(), report_date=REPORT_DATE)

    assert envelope.briefing_id == "briefing_morning:2026-11-28"
    assert envelope.trading_date == date(2026, 11, 28)
    assert envelope.profile == "briefing_morning"
    assert envelope.as_of == datetime.fromisoformat("2026-11-28T08:30:00+08:00")
    assert envelope.data_cutoff == envelope.as_of
    assert envelope.run_id == "morning:2026-11-28"
    assert envelope.render_targets == ["app", "web", "podcast"]
    assert envelope.schema_version == "briefing.v1"
    assert envelope.body.overnight_changes == []


def test_missing_display_report_returns_valid_envelope() -> None:
    """缺失 display_report 不抛异常，返回带显式 fallback 的合法信封。"""
    envelope = build_morning_envelope(report={}, report_date=REPORT_DATE)

    assert isinstance(envelope, BriefingEnvelope)
    assert envelope.summary == ""
    assert envelope.body.today_baseline == ""
    assert envelope.body.invalidators == ["出现新的盘前事件或数据"]
    assert envelope.headline  # 非空 fallback，避免空标题信封
