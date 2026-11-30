"""MORNING-T1 契约扩展：Scenario.evidence_ids / MorningBody.insufficient_evidence。

只验证新增字段默认空、保持向后兼容；不改变既有校验口径。
"""

from aistock_agent.research.contracts.briefing import MorningBody, Scenario


def test_scenario_evidence_ids_default_empty() -> None:
    scenario = Scenario(
        scenario_id="s1",
        label="高开低走",
        trigger_conditions=["开盘涨超1%"],
        expected_path="冲高回落",
        invalidator="放量突破前高",
    )
    assert scenario.evidence_ids == []


def test_morning_body_insufficient_evidence_default_empty() -> None:
    body = MorningBody(
        today_baseline="盘前基线",
        scenarios=[
            Scenario(
                scenario_id="s1",
                label="情景A",
                trigger_conditions=["条件A"],
                expected_path="路径A",
                invalidator="失效A",
            )
        ],
        invalidators=["失效A"],
    )
    assert body.insufficient_evidence == []
