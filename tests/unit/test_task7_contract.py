"""任务 7 契约单测：TB-1 ~ TB-5、V11/V17–V19 与旧格式兼容。

覆盖：
- TB-1 五问状态齐全，insufficient 必须带 missing（契约校验）；
- TB-2 Q3 insufficient 时 missing 含机器码 official_release_proof_unavailable；
- TB-3 传导深度四级规则（关键词 + 模型自评，冲突降级）；
- TB-4 flow 链至少 3 环，构造不一致 depth 必须被拒；
- TB-5 PricingQuestionState 三维度非空、PricingDetail 三句非空、V19 精确百分比拒绝；
- 旧格式 PricingDetail / PricingQuestionState 反序列化兼容。
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from aistock_agent.domain.top_level.expectation_source import (
    OFFICIAL_PROOF_BLOCKER,
    build_q3_expectation,
    parse_pit_ledger,
    unavailable_q3,
)
from aistock_agent.schemas.top_level_contract import (
    FLOW_KEYWORDS,
    JudgmentEnvelope,
    PricingDetail,
    PricingQuestionState,
    QuestionState,
    SlotEnvelope,
    TransmissionDepth,
    has_flow_keyword,
    resolve_transmission_depth,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4"
POST_HOC_FIXTURE = FIXTURES / "v1_m1" / "pit_cn_cpi_202611_post_hoc.json"


def _raw_judgment(**overrides: object) -> dict[str, object]:
    """最小合法 JudgmentEnvelope 原始 JSON（测试用构造样本）。"""
    base: dict[str, object] = {
        "judgment_id": "judgment_20261217_market_ALL_1d",
        "case_id": "case_20261217_market_insight_market_ALL_1d",
        "slot": "daily_chain",
        "as_of": "2026-12-17T16:30:00+08:00",
        "data_cutoff": "2026-12-17T16:30:00+08:00",
        "valid_for": {"target_date": "2026-12-18", "horizon": "1d"},
        "thesis": "测试研判：五问按契约投影，缺口如实写明。",
        "claims": [],
        "counter_evidence": [],
        "conflicts": [],
        "questions": {
            "world_change": {
                "status": "insufficient",
                "claims": [],
                "missing": ["缺少世界变化证据"],
            },
            "transmission": {
                "status": "insufficient",
                "claims": [],
                "missing": ["缺少传导证据"],
            },
            "expectation": {
                "status": "insufficient",
                "claims": [],
                "missing": [OFFICIAL_PROOF_BLOCKER, "官方首发证据来源尚未接入，本批不投影预期证据"],
            },
            "pricing": {
                "status": "insufficient",
                "priced_in": {
                    "status": "insufficient",
                    "claims": [],
                    "missing": ["缺少价格反应证据"],
                },
                "not_priced_in": {
                    "status": "insufficient",
                    "claims": [],
                    "missing": ["缺少估值模型与经营假设"],
                },
                "repricing_trigger": {
                    "status": "insufficient",
                    "claims": [],
                    "missing": ["缺少可验证的重新定价触发条件"],
                },
            },
            "regime_break": {
                "status": "insufficient",
                "claims": [],
                "missing": ["缺少可验证的破局条件"],
            },
        },
        "sections": {
            "attribution": {
                "status": "insufficient",
                "questions": ["world_change", "transmission"],
                "claims": [],
                "missing": ["缺少世界变化证据", "缺少传导证据"],
            },
            "expectation": {
                "status": "insufficient",
                "questions": ["expectation"],
                "claims": [],
                "missing": [OFFICIAL_PROOF_BLOCKER, "官方首发证据来源尚未接入，本批不投影预期证据"],
            },
            "pricing": {
                "status": "insufficient",
                "questions": ["pricing"],
                "claims": [],
                "missing": [
                    "缺少价格反应证据",
                    "缺少估值模型与经营假设",
                    "缺少可验证的重新定价触发条件",
                ],
            },
            "regime_break": {
                "status": "insufficient",
                "questions": ["regime_break"],
                "claims": [],
                "missing": ["缺少可验证的破局条件"],
            },
        },
        "attribution_status": "insufficient",
        "invalidation_conditions": [],
        "invalidation_status": "no_valid_invalidator",
        "verify_at": "2026-12-18",
    }
    base.update(overrides)
    return copy.deepcopy(base)


def _slot() -> SlotEnvelope:
    cutoff = datetime(2026, 12, 9, 21, 2, tzinfo=SHANGHAI)
    return SlotEnvelope.model_validate(
        {
            "case_id": "case_v1m1_cn_cpi",
            "slot": "daily_chain",
            "run_date": "2026-12-09",
            "target_date": "2026-12-10",
            "as_of": cutoff.isoformat(),
            "started_at": cutoff.isoformat(),
            "data_cutoff": cutoff.isoformat(),
            "purpose": "position_timing",
        }
    )


# ---------------- TB-1：五问状态齐全，insufficient 必带 missing ----------------


def test_tb1_valid_judgment_has_all_five_statuses() -> None:
    judgment = JudgmentEnvelope.model_validate(_raw_judgment())
    assert set(judgment.questions) == {
        "world_change",
        "transmission",
        "expectation",
        "pricing",
        "regime_break",
    }
    for key, state in judgment.questions.items():
        assert state.status in {"confirmed", "hypothesis", "insufficient", "not_applicable"}, key
    assert judgment.questions["expectation"].status == "insufficient"
    assert judgment.questions["expectation"].missing


def test_tb1_insufficient_without_missing_is_rejected() -> None:
    raw = _raw_judgment()
    raw["questions"]["transmission"] = {
        "status": "insufficient",
        "claims": [],
        "missing": [],
    }
    with pytest.raises(ValidationError, match="V11"):
        JudgmentEnvelope.model_validate(raw)


def test_tb1_expectation_insufficient_without_missing_is_rejected() -> None:
    raw = _raw_judgment()
    raw["questions"]["expectation"] = {"status": "insufficient", "claims": [], "missing": []}
    with pytest.raises(ValidationError, match="V11"):
        JudgmentEnvelope.model_validate(raw)


def test_tb1_pricing_substate_insufficient_without_missing_is_rejected() -> None:
    """TB-1 闭环：Q4 三个子状态 insufficient/not_applicable 也必须带 missing 理由。"""
    for key in ("priced_in", "not_priced_in", "repricing_trigger"):
        raw = _raw_judgment()
        raw["questions"]["pricing"][key] = {
            "status": "insufficient",
            "claims": ["claim_pricing_substate"],
            "missing": [],
        }
        with pytest.raises(ValidationError, match="V11"):
            JudgmentEnvelope.model_validate(raw)

    raw_not_applicable = _raw_judgment()
    raw_not_applicable["questions"]["pricing"]["priced_in"] = {
        "status": "not_applicable",
        "claims": ["claim_pricing_substate"],
        "missing": [],
    }
    # 外层聚合状态必须与子状态一致，避免先撞 V10
    raw_not_applicable["questions"]["pricing"]["status"] = "insufficient"
    raw_not_applicable["sections"]["pricing"]["status"] = "insufficient"
    raw_not_applicable["attribution_status"] = "insufficient"
    with pytest.raises(ValidationError, match="V11"):
        JudgmentEnvelope.model_validate(raw_not_applicable)

    # 正常带 missing 的 pricing 子状态通过
    raw_ok = _raw_judgment()
    JudgmentEnvelope.model_validate(raw_ok)


# ---------------- TB-2：Q3 missing 含机器码 ----------------


def test_tb2_unavailable_q3_missing_contains_machine_code_and_human_text() -> None:
    q3 = unavailable_q3(
        reason="expectation_ledger_not_consulted",
        extra_blockers=(OFFICIAL_PROOF_BLOCKER,),
    )
    assert OFFICIAL_PROOF_BLOCKER in q3.missing
    assert "官方首发证据来源尚未接入，本批不投影预期证据" in q3.missing
    # 去重保序
    assert len(q3.missing) == len(set(q3.missing))


def test_tb2_build_q3_expectation_missing_contains_machine_code() -> None:
    payload = json.loads(POST_HOC_FIXTURE.read_text(encoding="utf-8"))
    ledger = parse_pit_ledger(payload)
    assert ledger is not None
    q3 = build_q3_expectation(ledger, slot=_slot())
    assert q3.allowed is False
    assert q3.evidence == ()
    assert OFFICIAL_PROOF_BLOCKER in q3.missing
    assert "官方首发证据来源尚未接入，本批不投影预期证据" in q3.missing


# ---------------- TB-3 / TB-4：传导深度四级规则 ----------------


def test_flow_keywords_are_documented_and_detectable() -> None:
    assert "流动性" in FLOW_KEYWORDS
    assert has_flow_keyword("银行间流动性收紧")
    assert not has_flow_keyword("某公司更换董事长")


def test_flow_keywords_keep_legacy_terms_and_add_capital_flow_terms() -> None:
    """用户拍板扩词：保留原 11 词，并补齐常见资金面表述，避免真实链被误降级。"""
    legacy = (
        "利率路径",
        "资金面",
        "流动性",
        "北向",
        "融资余额",
        "成交量",
        "止盈止损",
        "赎回",
        "仓位",
        "汇率",
        "期限利差",
    )
    for keyword in legacy:
        assert keyword in FLOW_KEYWORDS, keyword

    added = (
        "净流入",
        "资金流入",
        "成交额",
        "换手率",
        "主力资金",
        "增量资金",
        "融资融券",
        "北向资金",
        "两融",
    )
    for keyword in added:
        assert keyword in FLOW_KEYWORDS, keyword
        assert has_flow_keyword(f"链节点包含「{keyword}」描述")


def test_real_20261210_chain_text_is_flow_when_self_assessed_and_three_links() -> None:
    """2026-12-10 真实链文本（含资金净流入/成交额放量）自评 true 且 >=3 环应判 flow。"""
    chain = [
        "政策预期与海外风险偏好回升",
        "北向资金转为资金净流入",
        "主力资金净流入234亿元、成交额放量17.29%",
        "指数放量收涨",
    ]
    assert has_flow_keyword(" ".join(chain))

    depth, warnings = resolve_transmission_depth(chain=chain, self_assessed=True)

    assert depth.depth == "flow"
    assert depth.self_assessed is True
    assert depth.chain == chain
    assert warnings == []


def test_extended_flow_keywords_still_only_downgrade_never_upgrade() -> None:
    """扩词不改变冲突规则：未自评仍降级 mechanism；不足 3 环最高 fact。"""
    chain = [
        "主力资金净流入234亿元、成交额放量17.29%",
        "指数放量收涨",
        "成长股领涨",
    ]
    downgraded, warnings = resolve_transmission_depth(chain=chain, self_assessed=False)
    assert downgraded.depth == "mechanism"
    assert warnings

    short_depth, short_warnings = resolve_transmission_depth(
        chain=["主力资金净流入234亿元", "指数放量收涨"],
        self_assessed=True,
    )
    assert short_depth.depth == "fact"
    assert short_warnings


def test_tb3_keyword_and_self_assessed_with_three_links_is_flow() -> None:
    depth, warnings = resolve_transmission_depth(
        chain=["央行回笼流动性", "资金面收紧", "成长股估值承压"],
        self_assessed=True,
    )
    assert depth.depth == "flow"
    assert depth.self_assessed is True
    assert depth.chain == ["央行回笼流动性", "资金面收紧", "成长股估值承压"]
    assert warnings == []


def test_tb3_keyword_but_not_self_assessed_downgrades_to_mechanism() -> None:
    depth, warnings = resolve_transmission_depth(
        chain=["央行回笼流动性", "资金面收紧", "成长股估值承压"],
        self_assessed=False,
    )
    assert depth.depth == "mechanism"
    assert depth.self_assessed is False
    assert warnings, "有关键词但自评 False 必须记录降级 warning"


def test_tb3_self_assessed_without_keyword_downgrades_to_mechanism() -> None:
    depth, warnings = resolve_transmission_depth(
        chain=["政策表态", "风险偏好回升", "权重股上涨"],
        self_assessed=True,
    )
    assert depth.depth == "mechanism"
    assert depth.self_assessed is True
    assert warnings, "无关键词但自评 True 必须记录降级 warning（防夸大）"


def test_tb4_chain_shorter_than_three_is_at_most_fact() -> None:
    depth, warnings = resolve_transmission_depth(
        chain=["央行回笼流动性", "成长股估值承压"],
        self_assessed=True,
    )
    assert depth.depth == "fact"
    assert warnings, "不足 3 环的降级必须记录 warning"

    # 空白环节不计入有效环数
    blank_depth, _ = resolve_transmission_depth(
        chain=["央行回笼流动性", "   ", "", "成长股估值承压"],
        self_assessed=True,
    )
    assert blank_depth.depth == "fact"


def test_resolve_transmission_depth_matches_validator_construction() -> None:
    """resolve 返回值必须与直接用同字段构造 TransmissionDepth 等价（不得 API 陷阱）。"""
    cases = [
        (["央行回笼流动性", "资金面收紧", "成长股估值承压"], True),
        (["政策表态", "风险偏好回升", "权重股上涨"], True),
        (["央行回笼流动性", "成长股估值承压"], True),
        (["央行回笼流动性", "资金面收紧", "成长股估值承压"], False),
    ]
    for chain, self_assessed in cases:
        depth, _warnings = resolve_transmission_depth(
            chain=chain, self_assessed=self_assessed
        )
        rebuilt = TransmissionDepth(
            depth=depth.depth,
            self_assessed=depth.self_assessed,
            chain=depth.chain,
        )
        assert rebuilt == depth
        # 唯一判据是 chain 文本：不存在额外的 text 覆盖入口
        with pytest.raises(TypeError):
            resolve_transmission_depth(  # type: ignore[call-arg]
                chain=chain, self_assessed=self_assessed, text="流动性宽松"
            )


def test_tb4_transmission_depth_rejects_inconsistent_declared_depth() -> None:
    with pytest.raises(ValidationError, match="V17"):
        TransmissionDepth(
            depth="flow",
            self_assessed=True,
            chain=["央行回笼流动性", "成长股估值承压"],
        )
    with pytest.raises(ValidationError, match="V17"):
        TransmissionDepth(
            depth="flow",
            self_assessed=False,
            chain=["央行回笼流动性", "资金面收紧", "成长股估值承压"],
        )
    with pytest.raises(ValidationError, match="V17"):
        TransmissionDepth(
            depth="mechanism",
            self_assessed=True,
            chain=["央行回笼流动性", "资金面收紧", "成长股估值承压"],
        )
    # 合法 flow
    ok = TransmissionDepth(
        depth="flow",
        self_assessed=True,
        chain=["央行回笼流动性", "资金面收紧", "成长股估值承压"],
    )
    assert ok.depth == "flow"


def test_transmission_depth_only_allowed_on_transmission_question() -> None:
    raw = _raw_judgment()
    raw["questions"]["world_change"]["transmission_depth"] = {
        "depth": "fact",
        "self_assessed": False,
        "chain": [],
    }
    with pytest.raises(ValidationError, match="V17"):
        JudgmentEnvelope.model_validate(raw)

    raw_ok = _raw_judgment()
    raw_ok["questions"]["transmission"]["transmission_depth"] = {
        "depth": "fact",
        "self_assessed": False,
        "chain": [],
    }
    judgment = JudgmentEnvelope.model_validate(raw_ok)
    transmission = judgment.questions["transmission"]
    assert isinstance(transmission, QuestionState)
    assert transmission.transmission_depth is not None
    assert transmission.transmission_depth.depth == "fact"


# ---------------- TB-5：Q4 三维度/三句非空 与 V19 ----------------


def _pricing_state(
    *,
    priced_in_status: str = "insufficient",
    priced_in_claims: list[str] | None = None,
    priced_in_missing: list[str] | None = None,
    not_priced_status: str = "insufficient",
    not_priced_missing: list[str] | None = None,
    repricing_status: str = "insufficient",
    repricing_missing: list[str] | None = None,
) -> PricingQuestionState:
    priced_in = QuestionState(
        status=priced_in_status,  # type: ignore[arg-type]
        claims=priced_in_claims or [],
        missing=priced_in_missing if priced_in_missing is not None else ["缺价格反应证据"],
    )
    not_priced = QuestionState(
        status=not_priced_status,  # type: ignore[arg-type]
        claims=[],
        missing=not_priced_missing if not_priced_missing is not None else ["缺估值模型"],
    )
    repricing = QuestionState(
        status=repricing_status,  # type: ignore[arg-type]
        claims=[],
        missing=repricing_missing if repricing_missing is not None else ["缺重定价触发条件"],
    )
    from aistock_agent.schemas.top_level_contract import aggregate_children_status

    return PricingQuestionState(
        status=aggregate_children_status(
            [priced_in.status, not_priced.status, repricing.status]
        ),
        priced_in=priced_in,
        not_priced_in=not_priced,
        repricing_trigger=repricing,
    )


def test_tb5_pricing_substate_without_claims_or_missing_is_rejected() -> None:
    with pytest.raises(ValidationError, match="V17"):
        _pricing_state(priced_in_missing=[])


def test_tb5_non_insufficient_substate_requires_claims() -> None:
    with pytest.raises(ValidationError, match="V17"):
        _pricing_state(
            priced_in_status="confirmed",
            priced_in_missing=["有缺口但无 claim"],
        )
    ok = _pricing_state(
        priced_in_status="confirmed",
        priced_in_claims=["claim_x"],
        priced_in_missing=[],
    )
    assert ok.priced_in.status == "confirmed"
    assert ok.status == "hypothesis"


def test_tb5_pricing_detail_requires_three_non_empty_sentences() -> None:
    with pytest.raises(ValidationError):
        PricingDetail(
            priced_in="",
            not_priced_in="尚未计入后续宽松预期",
            repricing_trigger="若流动性继续收紧则重新定价",
        )
    with pytest.raises(ValidationError):
        PricingDetail(
            priced_in="价格已体现主因线索",
            not_priced_in="",
            repricing_trigger="若流动性继续收紧则重新定价",
        )
    with pytest.raises(ValidationError):
        PricingDetail(
            priced_in="价格已体现主因线索",
            not_priced_in="尚未计入后续宽松预期",
            repricing_trigger="",
        )


def test_v19_rejects_precise_pricing_percentage() -> None:
    with pytest.raises(ValidationError, match="V19"):
        PricingDetail(
            priced_in="价格已反映 70% 的降息预期",
            not_priced_in="尚未计入后续宽松",
            repricing_trigger="若政策转向则重新定价",
        )
    with pytest.raises(ValidationError, match="V19"):
        PricingDetail(
            priced_in="当前定价 65% 的复苏预期",
            not_priced_in="尚未计入后续宽松",
            repricing_trigger="若政策转向则重新定价",
        )
    with pytest.raises(ValidationError, match="V19"):
        PricingDetail(
            priced_in="市场已 price in 40% 的降息",
            not_priced_in="尚未计入后续宽松",
            repricing_trigger="若政策转向则重新定价",
        )
    # Important #3：已计入 / 包含 / 已含 等关键词同样必须拦截（防止漏拦精确占比）
    for text in (
        "价格已计入 65% 的降息预期",
        "价格包含 65% 的利好预期",
        "价格已含 65% 的降准预期",
        "市场 priced in 55% 的复苏",
    ):
        with pytest.raises(ValidationError, match="V19"):
            PricingDetail(
                priced_in=text,
                not_priced_in="尚未计入后续宽松",
                repricing_trigger="若政策转向则重新定价",
            )


def test_v19_does_not_reject_basis_points_or_plain_facts() -> None:
    detail = PricingDetail(
        priced_in="价格已体现降息25bp的线索",
        not_priced_in="尚未计入后续二次降息",
        repricing_trigger="若资金面继续收紧则重新定价",
    )
    assert "25bp" in detail.priced_in
    # 纯行情事实中的百分比不是「定价关键词 + 精确百分比」，不得误伤
    replay_fact = PricingDetail(
        priced_in="沪深300 -7.05%、上证指数 -7.34%，全市场成交额放大 39.69%",
        not_priced_in="尚未计入后续宽松",
        repricing_trigger="若政策转向则重新定价",
    )
    assert "39.69%" in replay_fact.priced_in


# ---------------- 旧格式兼容 ----------------


def test_legacy_pricing_detail_migrates_without_crashing() -> None:
    detail = PricingDetail.model_validate(
        {
            "market_reaction": "沪深300 +1.02%、上证指数 +0.95%，成交额放大 11.8%",
            "implied_conditions": ["未入价条件"],
            "assumptions": [],
            "unrecognizable_reason": "旧版说明",
        }
    )
    assert detail.priced_in == "沪深300 +1.02%、上证指数 +0.95%，成交额放大 11.8%"
    assert detail.not_priced_in.strip()
    assert detail.repricing_trigger.strip()


def test_legacy_pricing_question_state_migrates_without_crashing() -> None:
    state = PricingQuestionState.model_validate(
        {
            "status": "hypothesis",
            "market_reaction": {
                "status": "confirmed",
                "claims": ["claim_old_pricing"],
                "missing": [],
            },
            "implied_conditions": {
                "status": "insufficient",
                "claims": [],
                "missing": ["valuation_model_and_assumptions"],
            },
        }
    )
    assert state.priced_in.status == "confirmed"
    assert state.priced_in.claims == ["claim_old_pricing"]
    assert state.not_priced_in.status == "insufficient"
    assert state.not_priced_in.missing == ["valuation_model_and_assumptions"]
    assert state.repricing_trigger.status == "insufficient"
    assert state.repricing_trigger.missing
    # 第三个子状态补齐后，外层状态按新聚合规则重算
    assert state.status == "hypothesis"
