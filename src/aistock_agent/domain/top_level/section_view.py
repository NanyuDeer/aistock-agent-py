"""S13/F5：把四块 section 投影成前端可直接渲染的「有内容 / 缺数据」两态。

为什么只有两态：``generating``（生成中）是**运行状态**，不是判断内容。P0 的
``NodeStatus`` 只有 ``confirmed / hypothesis / insufficient / not_applicable``，
本模块不往里加任何新词——生成中的区块应该由运行侧（slot 是否跑完）表达，
judgment 里不写「正在生成」这种伪结论。

投影规则：

- 有 claim 或有已确认的内容 → ``has_content``；
- 没有内容但写了缺口 → ``no_data`` + ``missing``（缺什么必须给出）；
- 没有内容又没写缺口 → 直接报错（不许用默认文本掩盖缺口）。
"""

from __future__ import annotations

from typing import Any, Literal

from aistock_agent.schemas.top_level_contract import (
    JudgmentEnvelope,
    PricingQuestionState,
    SectionState,
)

SectionContentState = Literal["has_content", "no_data"]

# 前端第三态（生成中）的来源：运行侧，不在本模块产出。
RUNNING_SECTION_STATE = "generating"


class SectionGapError(ValueError):
    """区块既没有内容也没有缺口说明——这是「用默认文本掩盖缺口」的入口，直接拒绝。"""


def section_content_state(section: SectionState) -> SectionContentState:
    """单块的展示态：有 claim 或状态不是 insufficient → 有内容。"""
    if section.claims:
        return "has_content"
    if section.status != "insufficient":
        # not_applicable 也是一种明确结论（这块对本次判断不适用），不是缺数据。
        return "has_content"
    return "no_data"


def section_view(section: SectionState) -> dict[str, Any]:
    """单块的渲染视图：state + 内容引用 + 缺口。"""
    state = section_content_state(section)
    if state == "no_data" and not section.missing:
        raise SectionGapError("区块没有内容却没有缺口说明，不得生成默认文本")
    return {
        "state": state,
        "status": section.status,
        "questions": list(section.questions),
        "claims": list(section.claims),
        "missing": list(section.missing),
    }


def judgment_sections_view(judgment: JudgmentEnvelope) -> dict[str, dict[str, Any]]:
    """四块一起投影：每块独立判定，某块缺数据不影响其他块出内容。"""
    return {name: section_view(section) for name, section in judgment.sections.items()}


def pricing_view(judgment: JudgmentEnvelope) -> dict[str, Any]:
    """pricing 的展示视图：已含 / 未含 / 何时重定价 三个子状态必须分开。

    没有估值模型时：已含侧可以 ``confirmed``，未含与重定价侧必须 ``insufficient``，
    外层按 P0 聚合规则落到 ``hypothesis``。
    """
    pricing = judgment.questions["pricing"]
    if not isinstance(pricing, PricingQuestionState):
        raise TypeError("questions.pricing 必须是复合状态")
    return {
        "status": pricing.status,
        "priced_in": {
            "status": pricing.priced_in.status,
            "claims": list(pricing.priced_in.claims),
            "missing": list(pricing.priced_in.missing),
        },
        "not_priced_in": {
            "status": pricing.not_priced_in.status,
            "claims": list(pricing.not_priced_in.claims),
            "missing": list(pricing.not_priced_in.missing),
        },
        "repricing_trigger": {
            "status": pricing.repricing_trigger.status,
            "claims": list(pricing.repricing_trigger.claims),
            "missing": list(pricing.repricing_trigger.missing),
        },
    }
