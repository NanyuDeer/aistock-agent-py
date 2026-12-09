"""S13/F2 断言：冻结行情与候选证据 → P0 Evidence / Claim 投影。

对应任务书第五步的 10 项测试里属于 F2 的部分：

- ① 时间完整、证据充分的正常案例（真实 2025-04-07 + 构造完整组）
- ② ``published_at`` 缺失的 partial 案例
- ③ partial 证据不能生成 confirmed
- ④ 行情结束后、slot 截止前首次公开的证据（按行情窗口排除）
- ⑤ slot 截止后首次公开的证据（按数据截止排除）
- ⑧ 同一输入重复回放得到相同 claim（确定性）
- ⑩ 现有节奏路径没有被改变（F2 不碰仓位字段）

每条都断言「算出来的状态」，不是「Pydantic 能不能解析」。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from aistock_agent.domain.top_level.evidence_projection import (
    ClaimDraft,
    DraftSupport,
    assert_drafts_consistent,
    project_claim,
    project_evidence,
    slots_with_purpose,
)
from aistock_agent.schemas.top_level_contract import (
    ClaimEnvelope,
    EvidenceEnvelope,
    reason_is_specific,
)
from tests.unit.s13_f2f3_support import (
    REAL_GROUP,
    SYNTHETIC_GROUP,
    build_bundle,
    load_case,
    load_drafts,
    load_expected,
    load_slot,
    load_sources,
    project_single,
    single_claim,
)

# ---------------- ① 正常案例：时间完整、证据充分 ----------------


def test_f2_real_case_confirmed_claims_have_ok_direct_support() -> None:
    """真实 2025-04-07：三条主体 claim 全部由当日行情事实支撑。"""
    bundle = build_bundle(REAL_GROUP)
    expected = load_expected(REAL_GROUP)

    assert {claim.claim_id: claim.status for claim in bundle.claims} == expected["claim_status"]
    for claim in bundle.claims:
        if claim.status != "confirmed":
            continue
        assert claim.evidence_ids, f"{claim.claim_id} 被确认却没有引用证据"
        for evidence_id in claim.evidence_ids:
            evidence = bundle.evidence[evidence_id]
            assert evidence.admission == "ok", f"{claim.claim_id} 引用了非 ok 证据 {evidence_id}"
        assert any(
            support.relation == "direct" and reason_is_specific(support.reason)
            for support in claim.evidence_support
        )


def test_f2_real_case_keeps_business_time_of_evidence() -> None:
    """证据保留原始业务时间：fetched_at 是抓取时间，observed_at 是当日收盘。"""
    bundle = build_bundle(REAL_GROUP)
    breadth = bundle.evidence["ev_20250407_BREADTH_ALL"]
    assert breadth.observed_at == datetime.fromisoformat("2025-04-07T15:00:00+08:00")
    assert breadth.fetched_at == datetime.fromisoformat("2025-04-07T08:00:00+00:00")
    assert breadth.published_at is None, "结构化事实不得凭空长出 published_at"
    # occurred_at 是来源给的交易日时间，原样保留，不被改写成抓取时间
    assert breadth.occurred_at == datetime.fromisoformat("2025-04-07T00:00:00+00:00")


def test_f2_synthetic_complete_case_all_questions_have_claims() -> None:
    """构造完整组：五问都有 claim，且没有证据被意外丢弃。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    assert bundle.dropped == ()
    assert {claim.question for claim in bundle.claims} == {
        "world_change",
        "transmission",
        "expectation",
        "pricing",
        "regime_break",
    }


# ---------------- ② published_at 缺失 → partial ----------------


def test_f2_missing_published_at_yields_partial() -> None:
    sources = load_sources(SYNTHETIC_GROUP)
    sources["EVENT_INTRADAY_POLICY"] = sources["EVENT_INTRADAY_POLICY"].model_copy(
        update={"published_at": None}
    )
    case = load_case(SYNTHETIC_GROUP)
    projection = project_evidence(
        sources, trade_date=case.anchor_date, slot=load_slot(SYNTHETIC_GROUP)
    )

    envelope = projection.by_id["ev_20261208_EVENT_INTRADAY_POLICY"]
    assert envelope.admission == "partial"
    # 抓取时间不能顶替首次公开时间
    assert envelope.published_at is None
    assert envelope.fetched_at is not None


def test_f2_partial_evidence_cannot_confirm_claim() -> None:
    """③ 同一份草稿：证据时间齐全时 confirmed，抹掉发布时间就掉到 hypothesis。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    evidence = bundle.evidence
    draft = ClaimDraft(
        claim_id="claim_partial_probe",
        question="world_change",
        statement="盘中稳增长表态之后市场同向上涨。",
        supports=(
            DraftSupport(
                evidence_id="ev_20261208_EVENT_INTRADAY_POLICY",
                relation="direct",
                reason="表态发布于当日 13:40，早于收盘，属于窗口内可核验的公开信息",
            ),
        ),
    )

    confirmed = project_claim(
        draft, case_id=bundle.case.case_id, slot=bundle.slot, evidence=evidence
    )
    assert confirmed.claim.status == "confirmed"

    weakened = dict(evidence)
    weakened["ev_20261208_EVENT_INTRADAY_POLICY"] = evidence[
        "ev_20261208_EVENT_INTRADAY_POLICY"
    ].model_copy(update={"admission": "partial", "published_at": None})

    downgraded = project_claim(
        draft, case_id=bundle.case.case_id, slot=bundle.slot, evidence=weakened
    )
    assert downgraded.claim.status == "hypothesis"
    assert downgraded.claim.evidence_ids == ["ev_20261208_EVENT_INTRADAY_POLICY"]


def test_f2_confirmed_claim_citing_partial_evidence_is_downgraded() -> None:
    """V16 的另一半：只要引用了非 ok 证据，confirmed 必须降级，不能靠一条 ok 硬撑。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    evidence = dict(bundle.evidence)
    evidence["ev_20261208_EVENT_AFTER_CLOSE"] = EvidenceEnvelope(
        evidence_id="ev_20261208_EVENT_AFTER_CLOSE",
        kind="news",
        source="财联社",
        source_ref="https://example.invalid/after_close",
        published_at=datetime.fromisoformat("2026-12-08T15:40:00+08:00"),
        occurred_at=datetime.fromisoformat("2026-12-08T15:40:00+08:00"),
        fetched_at=datetime.fromisoformat("2026-12-08T15:50:00+08:00"),
        admission="partial",
    )
    draft = ClaimDraft(
        claim_id="claim_mixed_support",
        question="world_change",
        statement="当日全市场同向上涨，收盘后有发布会补充说明。",
        supports=(
            DraftSupport(
                evidence_id="ev_20261208_BREADTH_ALL",
                relation="direct",
                reason="全市场涨跌家数给出上涨 4016 家，是同向上涨的直接计数",
            ),
            DraftSupport(
                evidence_id="ev_20261208_EVENT_AFTER_CLOSE",
                relation="context",
                reason="收盘后的发布会只补充背景，不进入盘中窗口判断",
            ),
        ),
    )

    claim = project_claim(
        draft, case_id=bundle.case.case_id, slot=bundle.slot, evidence=evidence
    ).claim
    assert claim.status == "hypothesis"


# ---------------- ④⑤ 两道时间闸门：窗口结束 vs 契约截止 ----------------


def test_f2_post_close_news_excluded_by_market_window() -> None:
    """④ 15:40 公开、早于 18:25 截止：能进 PIT，但不能解释当日盘中行情。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    exclusions = {item.evidence_id: item for item in bundle.projection.exclusions}

    after_close = exclusions["ev_20261208_EVENT_AFTER_CLOSE"]
    assert any("行情窗口结束" in reason for reason in after_close.reasons)
    assert not any("data_cutoff" in reason for reason in after_close.reasons)
    assert "ev_20261208_EVENT_AFTER_CLOSE" not in bundle.projection.by_id


def test_f2_post_close_news_is_admissible_for_position_timing_slot() -> None:
    """同一条证据换用途（无行情窗口）就变得可用——证明排除是窗口不是时间真空。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    timing_slot = slots_with_purpose(bundle.slot, "position_timing")
    projection = project_evidence(
        load_sources(SYNTHETIC_GROUP), trade_date=bundle.case.anchor_date, slot=timing_slot
    )
    assert projection.by_id["ev_20261208_EVENT_AFTER_CLOSE"].admission == "ok"


def test_f2_after_cutoff_news_excluded_by_data_cutoff() -> None:
    """⑤ 21:10 公开、晚于 18:25 截止：连 PIT 都进不了，原因必须与窗口排除区分。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    exclusions = {item.evidence_id: item for item in bundle.projection.exclusions}
    after_cutoff = exclusions["ev_20261208_EVENT_AFTER_CUTOFF"]
    assert any("data_cutoff" in reason for reason in after_cutoff.reasons)


def test_f2_exclusion_reasons_are_distinguishable() -> None:
    """两条被排除的证据必须给出不同原因，否则「为什么被挡」不可审计。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    reasons = {
        item.evidence_id: " ".join(item.reasons) for item in bundle.projection.exclusions
    }
    assert set(reasons) == {
        "ev_20261208_EVENT_AFTER_CLOSE",
        "ev_20261208_EVENT_AFTER_CUTOFF",
    }
    assert reasons["ev_20261208_EVENT_AFTER_CLOSE"] != reasons["ev_20261208_EVENT_AFTER_CUTOFF"]


# ---------------- ⑧ 确定性回放 ----------------


def test_f2_replay_is_deterministic() -> None:
    first = build_bundle(SYNTHETIC_GROUP)
    second = build_bundle(SYNTHETIC_GROUP)
    assert [claim.model_dump() for claim in first.claims] == [
        claim.model_dump() for claim in second.claims
    ]
    assert {
        key: value.model_dump() for key, value in first.projection.by_id.items()
    } == {key: value.model_dump() for key, value in second.projection.by_id.items()}


# ---------------- A4 去重与引用完整性 ----------------


def test_f2_duplicate_claims_rejected() -> None:
    drafts = load_drafts(SYNTHETIC_GROUP)
    with pytest.raises(ValueError, match="A4"):
        assert_drafts_consistent([*drafts, drafts[0]])


def test_f2_unknown_evidence_reference_is_dropped_not_swallowed() -> None:
    """引用不存在的证据时不能静默当「有支持」：claim 掉到 insufficient 并记录丢弃。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    draft = ClaimDraft(
        claim_id="claim_dangling_ref",
        question="regime_break",
        statement="某条并不存在的证据支持了断点判断。",
        supports=(
            DraftSupport(
                evidence_id="ev_does_not_exist",
                relation="direct",
                reason="这条引用指向未投影的证据，必须被记录为丢弃",
            ),
        ),
    )
    projection = project_single(bundle, draft)
    assert projection.claim.status == "insufficient"
    assert projection.claim.evidence_ids == []
    assert [item.evidence_id for item in projection.dropped] == ["ev_does_not_exist"]


def test_f2_pricing_claim_requires_pricing_detail() -> None:
    """价格反应与隐含条件必须分开写：缺 pricing_detail 的 pricing claim 直接拒绝。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    draft = ClaimDraft(
        claim_id="claim_pricing_without_detail",
        question="pricing",
        statement="当日指数收涨。",
        supports=(
            DraftSupport(
                evidence_id="ev_20261208_INDEX_000300_SH",
                relation="direct",
                reason="指数收盘涨跌幅直接记录当日价格反应幅度",
            ),
        ),
    )
    with pytest.raises(ValueError, match="pricing_detail"):
        project_single(bundle, draft)


# ---------------- ⑩ 节奏边界：claim 投影不产生仓位字段 ----------------


def test_f2_claim_projection_does_not_touch_position_fields() -> None:
    """ClaimEnvelope 是判断账本，不含 position_index / ledger；F2 无权改仓位。"""
    bundle = build_bundle(REAL_GROUP)
    dumped = ClaimEnvelope.model_fields.keys()
    for field in ("position_index", "position_text", "ledger", "branches"):
        assert field not in dumped
    for claim in bundle.claims:
        payload = claim.model_dump()
        assert "position_index" not in payload
        assert "priced_in_ratio" not in payload


def test_f2_real_case_claim_ids_are_stable() -> None:
    """evidence_id 必须带交易日：同一 source_id 跨日不能撞成同一条证据。"""
    bundle = build_bundle(REAL_GROUP)
    assert set(bundle.projection.by_id) == {
        "ev_20250407_BREADTH_ALL",
        "ev_20250407_INDEX_000300_SH",
        "ev_20250407_INDEX_000001_SH",
        "ev_20250407_LIMITS_ALL",
        "ev_20250407_SECTORS_ALL",
        "ev_20250407_TURNOVER_ALL",
    }
    assert single_claim(bundle, "claim_20250407_real_world_change").status == "confirmed"
