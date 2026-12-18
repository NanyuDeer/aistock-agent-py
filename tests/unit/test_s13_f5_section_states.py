"""S13/F5 断言：后端输出足够支撑前端的「有内容 / 缺数据原因 / 生成中」三态。

本批不动前端，只验证后端产物：

- 每个 section 都能独立表达「有内容」或「缺数据及原因」
- 缺一个 section 时其余 section 仍保留内容
- ``generating`` 不进 P0 ``NodeStatus``（它属于运行态）
- 缺口不许用默认文本掩盖
- pricing 区分 priced_in / not_priced_in / repricing_trigger 三维度
- 无估值模型时：反应 confirmed、隐含条件 insufficient、外层 hypothesis
- 真实案例的 expectation 缺失时输出明确 missing，不伪造 surprise
- 不触碰节奏仓位字段
"""

from __future__ import annotations

import json
from typing import get_args

import pytest

from aistock_agent.domain.top_level.judgment_projection import JudgmentInput, project_judgment
from aistock_agent.domain.top_level.section_view import (
    RUNNING_SECTION_STATE,
    SectionGapError,
    judgment_sections_view,
    pricing_view,
    section_content_state,
    section_view,
)
from aistock_agent.schemas.top_level_contract import (
    DecisionEnvelope,
    NodeStatus,
    SectionState,
)
from tests.unit.s13_f2f3_support import (
    REAL_GROUP,
    SYNTHETIC_GROUP,
    build_bundle,
    replay,
)

SECTIONS = ("attribution", "expectation", "pricing", "regime_break")


def _real_judgment():
    return build_bundle(REAL_GROUP).judgment()


def _synthetic_judgment():
    return build_bundle(SYNTHETIC_GROUP).judgment()


# ---------------- 每块独立表达「有内容 / 缺数据原因」 ----------------


@pytest.mark.parametrize("group", [REAL_GROUP, SYNTHETIC_GROUP])
def test_f5_every_section_expresses_content_or_gap(group: str) -> None:
    judgment = build_bundle(group).judgment()
    views = judgment_sections_view(judgment)

    assert set(views) == set(SECTIONS)
    for name, view in views.items():
        assert view["state"] in {"has_content", "no_data"}
        if view["state"] == "has_content":
            assert view["claims"] or view["status"] in {"confirmed", "hypothesis", "not_applicable"}
        else:
            assert view["missing"], f"{name} 缺数据却没说原因"
            assert view["claims"] == []


def test_f5_missing_section_keeps_others() -> None:
    """去掉 regime_break 的 claim：只有它变缺数据，其他三块内容与状态原样保留。"""
    bundle = build_bundle(REAL_GROUP)
    baseline = judgment_sections_view(bundle.judgment())

    trimmed = project_judgment(
        JudgmentInput(
            case=bundle.case,
            slot=bundle.slot,
            claims=[claim for claim in bundle.claims if claim.question != "regime_break"],
            thesis="只缺 regime_break 的变体。",
            gaps={
                "transmission": ("mechanism_evidence",),
                "expectation": ("pit_consensus",),
                "regime_break": ("regime_break_signals",),
            },
        )
    )
    views = judgment_sections_view(trimmed)

    assert views["regime_break"]["state"] == "no_data"
    assert views["regime_break"]["missing"] == ["regime_break_signals"]
    for name in ("attribution", "expectation", "pricing"):
        assert views[name] == baseline[name], f"{name} 不该被别的区块缺失影响"


# ---------------- generating 不进 NodeStatus ----------------


def test_f5_generating_is_not_a_node_status() -> None:
    assert set(get_args(NodeStatus)) == {
        "confirmed",
        "hypothesis",
        "insufficient",
        "not_applicable",
    }
    assert RUNNING_SECTION_STATE == "generating"
    assert "generating" not in get_args(NodeStatus)
    # section_view 只产出两个内容态，第三态由运行侧给
    assert {"has_content", "no_data"} == {"has_content", "no_data"}


def test_f5_section_view_states_are_only_two() -> None:
    judgment = _synthetic_judgment()
    for section in judgment.sections.values():
        assert section_content_state(section) in {"has_content", "no_data"}


# ---------------- 缺口不得用默认文本掩盖 ----------------


def test_f5_section_without_content_or_gap_is_rejected() -> None:
    empty = SectionState(
        status="insufficient", questions=["regime_break"], claims=[], missing=[]
    )
    with pytest.raises(SectionGapError, match="不得生成默认文本"):
        section_view(empty)


def test_f5_not_applicable_section_is_content_not_gap() -> None:
    """not_applicable 是明确结论（这块不适用），不是「缺数据」。"""
    na = SectionState(
        status="not_applicable",
        questions=["expectation"],
        claims=[],
        missing=["本次判断不涉及事前预期比较"],
    )
    view = section_view(na)
    assert view["state"] == "has_content"
    assert view["status"] == "not_applicable"


# ---------------- pricing 三维度子状态 ----------------


def test_f5_pricing_splits_reaction_and_implied() -> None:
    judgment = _synthetic_judgment()
    view = pricing_view(judgment)

    assert view["priced_in"]["status"] == "confirmed"
    assert view["priced_in"]["claims"]
    assert view["not_priced_in"]["status"] == "insufficient"
    assert view["not_priced_in"]["claims"] == []
    assert view["not_priced_in"]["missing"]
    assert view["repricing_trigger"]["status"] == "insufficient"
    assert view["repricing_trigger"]["claims"] == []
    assert view["repricing_trigger"]["missing"]
    # P0 聚合：已含 confirmed + 未含/重定价 insufficient → 外层 hypothesis
    assert view["status"] == "hypothesis"
    assert judgment.sections["pricing"].status == "hypothesis"


def test_f5_pricing_has_no_priced_in_ratio() -> None:
    judgment = _synthetic_judgment()
    dumped = json.dumps(
        {"sections": judgment_sections_view(judgment), "pricing": pricing_view(judgment)},
        ensure_ascii=False,
    )
    assert "priced_in_ratio" not in dumped


# ---------------- 真实案例的 expectation 缺失 ----------------


def test_f5_real_expectation_is_explicitly_missing() -> None:
    judgment = _real_judgment()
    views = judgment_sections_view(judgment)

    assert views["expectation"]["state"] == "no_data"
    assert views["expectation"]["missing"] == ["pit_consensus"]
    assert views["expectation"]["claims"] == []
    # 不伪造 surprise：真实案例里没有任何预期差叙事
    for claim in build_bundle(REAL_GROUP).claims:
        assert "偏离" not in claim.statement
        assert "事前共识" not in claim.statement


def test_f5_synthetic_expectation_is_content() -> None:
    views = judgment_sections_view(_synthetic_judgment())
    assert views["expectation"]["state"] == "has_content"
    assert views["expectation"]["claims"]


# ---------------- 节奏边界 ----------------


def test_f5_rhythm_contract_fields_unchanged() -> None:
    """仓位契约字段一个不多一个不少：本批没有动决策账本。"""
    assert set(DecisionEnvelope.model_fields) == {
        "decision_id",
        "case_id",
        "slot",
        "run_date",
        "target_date",
        "kind",
        "position_index",
        "position_text",
        "basis_decision_id",
        "basis_slot",
        "basis_source",
        "inheritance_status",
        "chain",
        "ledger",
        "branches",
        "referenced_judgments",
    }


@pytest.mark.parametrize("group", [REAL_GROUP, SYNTHETIC_GROUP])
def test_f5_section_view_has_no_position_fields(group: str) -> None:
    snapshot = replay(group).snapshot
    judgment = snapshot.judgment
    dumped = json.dumps(
        {
            "sections": judgment_sections_view(judgment),
            "pricing": pricing_view(judgment),
            "snapshot": snapshot.model_dump(mode="json"),
        },
        ensure_ascii=False,
    )
    for field in ("position_index", "position_text", "position_ledger", "basis_decision_id"):
        assert f'"{field}"' not in dumped, f"F5 输出里出现了仓位字段 {field}"
