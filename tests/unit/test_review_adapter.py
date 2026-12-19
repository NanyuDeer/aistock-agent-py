"""任务 7 review_adapter 单测：确定性投影 + 五问 payload。

样本说明：以下 snapshot / trace 是**构造单测样本**（不是真实历史数据），
用于锁定契约投影规则：V1–V19 全过、Q3 缺口含机器码、Q2 深度规则、
Q4 三句非空且无精确百分比、冲突推导、未知 evidence_id 过滤与确定性。
"""

from __future__ import annotations

import json
from datetime import datetime
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

from aistock_agent.domain.top_level.review_adapter import (
    build_five_questions_payload,
    trace_to_judgment,
)
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    DataReadiness,
    DetectedPhenomenon,
    MarketTraceResult,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
    SourceRecord,
)
from aistock_agent.schemas.top_level_contract import (
    JudgmentEnvelope,
    validate_claim_evidence,
)
from aistock_agent.trace.chain import CausalChain, CausalNode

SHANGHAI = ZoneInfo("Asia/Shanghai")
DATE = "2026-12-17"
CAPTURED_AT = datetime(2026, 12, 17, 16, 30, tzinfo=SHANGHAI)

EXPECTED_TITLES = [
    ("world_change", "世界在变什么"),
    ("transmission", "怎么影响经济-产业-公司"),
    ("expectation", "市场形成了什么预期"),
    ("pricing", "价格里反映多少"),
    ("regime_break", "什么会打破平衡"),
]


def _source(source_id: str, *, kind: str = "market_fact", **overrides: object) -> SourceRecord:
    defaults: dict[str, object] = {
        "source_id": source_id,
        "kind": kind,
        "provider": "tushare:index_daily" if kind == "market_fact" else "cls",
        "title": f"构造来源 {source_id}",
        "content": f"构造来源 {source_id} 的内容，用于单测投影规则",
        "url": None,
        "occurred_at": datetime(2026, 12, 17, 0, 0, tzinfo=ZoneInfo("UTC")),
        "captured_at": datetime(2026, 12, 17, 15, 30, tzinfo=SHANGHAI),
        "source_level": "market_data" if kind == "market_fact" else "reporting",
        "quality": "high" if kind == "market_fact" else "medium",
    }
    defaults.update(overrides)
    return SourceRecord(**defaults)  # type: ignore[arg-type]


def _search_source() -> SourceRecord:
    return _source(
        "SEARCH_001",
        kind="event_evidence",
        provider="search:tavily",
        title="检索来源：流动性相关报道",
        content="检索来源内容（发布时间精度未经核验）",
        url="https://example.com/search/1",
        occurred_at=datetime(2026, 12, 17, 10, 0, tzinfo=SHANGHAI),
        published_at=datetime(2026, 12, 17, 10, 0, tzinfo=SHANGHAI),
        captured_at=datetime(2026, 12, 17, 11, 0, tzinfo=SHANGHAI),
        source_level="reporting",
        quality="medium",
    )


def _snapshot(*, sources: dict[str, SourceRecord] | None = None) -> MarketTraceSnapshot:
    if sources is None:
        sources = {
            "INDEX_000300_SH": _source("INDEX_000300_SH", title="沪深300"),
            "TURNOVER_ALL": _source("TURNOVER_ALL", title="全市场成交额"),
            "NEWS_001": _source(
                "NEWS_001",
                kind="event_evidence",
                title="央行公开市场净回笼",
                content="央行当日公开市场操作净回笼流动性",
                url="https://example.com/news/1",
                occurred_at=datetime(2026, 12, 17, 11, 30, tzinfo=SHANGHAI),
                published_at=datetime(2026, 12, 17, 11, 30, tzinfo=SHANGHAI),
                captured_at=datetime(2026, 12, 17, 12, 0, tzinfo=SHANGHAI),
            ),
        }
    return MarketTraceSnapshot(
        snapshot_id="trace-20261217",
        trade_date=DATE,
        captured_at=CAPTURED_AT,
        a_share={},
        sources=sources,
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="detected",
            primary=DetectedPhenomenon(
                kind="broad_rally",
                summary="核心指数分化，成长板块承压，资金面偏紧",
                fact_ids=["INDEX_000300_SH", "TURNOVER_ALL"],
                tags=[],
                severity="medium",
            ),
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="complete",
                causal_evidence="ready",
            ),
            diagnostics=[],
        ),
    )


def _empty_snapshot() -> MarketTraceSnapshot:
    return MarketTraceSnapshot(
        snapshot_id="trace-20261217-empty",
        trade_date=DATE,
        captured_at=CAPTURED_AT,
        a_share={},
        sources={},
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="no_phenomenon",
            primary=None,
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="missing",
                causal_evidence="not_ready",
            ),
            diagnostics=[],
        ),
    )


def _primary_candidate() -> CandidateExplanation:
    return CandidateExplanation(
        id="liquidity_driver",
        category="market_positioning_liquidity",
        status="supported",
        verdict="资金面收紧与成交缩量主导当日回调",
        chain=CausalChain(
            nodes=[
                CausalNode(
                    stage="structural_root",
                    claim="资金面偏紧，风险偏好受到约束",
                    evidence_ids=["TURNOVER_ALL"],
                ),
                CausalNode(
                    stage="trigger",
                    claim="央行公开市场回笼流动性",
                    evidence_ids=["NEWS_001"],
                ),
                CausalNode(
                    stage="transmission",
                    claim="银行间流动性收紧传导至权益风险偏好",
                    evidence_ids=["NEWS_001"],
                ),
                CausalNode(
                    stage="exposure",
                    claim="高估值成长板块对流动性更敏感",
                    evidence_ids=["INDEX_000300_SH"],
                ),
                CausalNode(
                    stage="repricing",
                    claim="成长股估值重新定价",
                    evidence_ids=["INDEX_000300_SH"],
                ),
                CausalNode(
                    stage="observable_result",
                    claim="指数收跌且成交缩量",
                    evidence_ids=["INDEX_000300_SH", "TURNOVER_ALL"],
                ),
            ]
        ),
        supporting_evidence_ids=["INDEX_000300_SH", "NEWS_001", "MISSING_EVID"],
        counter_evidence_ids=[],
    )


def _alternative_candidate() -> CandidateExplanation:
    return CandidateExplanation(
        id="external_risk",
        category="global_risk_liquidity",
        status="weak",
        verdict="外围风险偏好回落对成长板块形成情绪压制",
        chain=None,
        supporting_evidence_ids=["NEWS_001"],
        counter_evidence_ids=[],
    )


def _trace() -> MarketTraceResult:
    return MarketTraceResult(
        schema_version="1.1",
        attribution_status="hypothesis",
        candidates=[_primary_candidate(), _alternative_candidate()],
        primary_chain_id="liquidity_driver",
        alternative_chain_id="external_risk",
        confidence="medium",
        unresolved_questions=["降息幅度是否已经被市场充分计入"],
        invalidation_conditions=["北向资金连续两日净流出且成交额跌破前低"],
        observation_items=["成交额是否持续放大"],
        attribution_summary="资金面收紧与成交缩量主导当日回调",
    )


def _empty_trace() -> MarketTraceResult:
    return MarketTraceResult(
        schema_version="1.1",
        attribution_status="insufficient",
        candidates=[],
        primary_chain_id=None,
        alternative_chain_id=None,
        confidence="low",
        unresolved_questions=[],
        invalidation_conditions=[],
        observation_items=[],
    )


class _TraceProxy:
    """给旧 schema 的 trace 挂 Task 3 才加的加性字段（测试 getattr 兼容）。"""

    def __init__(self, base: MarketTraceResult, **extras: object) -> None:
        self._base = base
        self._extras = extras

    def __getattr__(self, name: str) -> Any:
        if name in self._extras:
            return self._extras[name]
        return getattr(self._base, name)


class _FakeLedger:
    entries = (object(), object(), object())

    def to_source_records(self) -> dict[str, SourceRecord]:
        return {"SEARCH_001": _search_source()}


# ---------------- 基本投影：V1–V19、五问、深度、冲突、来源 ----------------


def test_trace_to_judgment_passes_all_contract_validators() -> None:
    judgment, claims, evidence = trace_to_judgment(_trace(), _snapshot())

    restored = JudgmentEnvelope.model_validate(judgment.model_dump(mode="json"))
    assert restored == judgment
    assert judgment.case_id == "case_20261217_market_insight_market_ALL_1d"
    assert judgment.judgment_id == "judgment_20261217_market_ALL_1d"
    assert set(judgment.questions) == {
        "world_change",
        "transmission",
        "expectation",
        "pricing",
        "regime_break",
    }

    evidence_by_id = {item.evidence_id: item for item in evidence}
    assert {"INDEX_000300_SH", "TURNOVER_ALL", "NEWS_001"} <= set(evidence_by_id)
    assert len({claim.claim_id for claim in claims}) == len(claims)
    for claim in claims:
        validate_claim_evidence(claim, evidence_by_id)
        assert claim.produced_by == "review_adapter"
        assert claim.case_id == judgment.case_id
        assert claim.slot == "daily_chain"
        assert all(eid in evidence_by_id for eid in claim.evidence_ids)
        assert "MISSING_EVID" not in claim.evidence_ids

    expectation = judgment.questions["expectation"]
    assert expectation.status == "insufficient"
    assert "official_release_proof_unavailable" in expectation.missing
    assert "官方首发证据来源尚未接入，本批不投影预期证据" in expectation.missing

    transmission = judgment.questions["transmission"]
    assert transmission.status in {"confirmed", "hypothesis"}
    assert transmission.claims
    assert transmission.transmission_depth is not None
    assert transmission.transmission_depth.depth == "mechanism"
    assert transmission.transmission_depth.self_assessed is False
    assert len(transmission.transmission_depth.chain) >= 3

    pricing = judgment.questions["pricing"]
    assert pricing.status in {"hypothesis", "insufficient"}
    assert pricing.priced_in.claims or pricing.priced_in.missing
    assert pricing.not_priced_in.claims or pricing.not_priced_in.missing
    assert pricing.repricing_trigger.claims or pricing.repricing_trigger.missing


def test_world_change_and_transmission_claims_are_built_from_trace() -> None:
    judgment, claims, _ = trace_to_judgment(_trace(), _snapshot())
    by_id = {claim.claim_id: claim for claim in claims}

    phenomenon_claims = [
        claim for claim in claims if claim.question == "world_change" and "phenomenon" in claim.claim_id
    ]
    assert phenomenon_claims
    assert "核心指数分化" in phenomenon_claims[0].statement
    assert set(phenomenon_claims[0].evidence_ids) <= {"INDEX_000300_SH", "TURNOVER_ALL"}

    candidate_world = [
        claim
        for claim in claims
        if claim.question == "world_change" and "liquidity_driver" in claim.claim_id
    ]
    assert candidate_world
    assert candidate_world[0].statement == "资金面收紧与成交缩量主导当日回调"

    transmission_claims = [claim for claim in claims if claim.question == "transmission"]
    assert transmission_claims
    statement = transmission_claims[0].statement
    assert "央行公开市场回笼流动性" in statement
    assert "成长股估值重新定价" in statement

    transmission_state = judgment.questions["transmission"]
    assert set(transmission_state.claims) <= set(by_id)
    for claim_id in transmission_state.claims:
        assert by_id[claim_id].question == "transmission"


def test_pricing_claim_has_three_sentences_and_no_precise_percentage() -> None:
    judgment, claims, _ = trace_to_judgment(_trace(), _snapshot())
    pricing_claims = [claim for claim in claims if claim.question == "pricing"]
    assert pricing_claims
    pricing_claim = pricing_claims[0]
    assert pricing_claim.pricing_detail is not None
    detail = pricing_claim.pricing_detail
    assert detail.priced_in.strip()
    assert detail.not_priced_in.strip()
    assert detail.repricing_trigger.strip()
    assert "尚未计入" in detail.not_priced_in or "降息幅度" in detail.not_priced_in
    assert "北向资金连续两日净流出" in detail.repricing_trigger
    for text in (detail.priced_in, detail.not_priced_in, detail.repricing_trigger):
        assert "%" not in text

    pricing_state = judgment.questions["pricing"]
    assert pricing_state.priced_in.claims or pricing_state.priced_in.missing
    assert pricing_state.not_priced_in.claims or pricing_state.not_priced_in.missing
    assert pricing_state.repricing_trigger.claims or pricing_state.repricing_trigger.missing


def test_regime_break_claims_from_invalidation_and_observation() -> None:
    judgment, claims, _ = trace_to_judgment(_trace(), _snapshot())
    regime_claims = [claim for claim in claims if claim.question == "regime_break"]
    assert len(regime_claims) >= 2
    statements = " ".join(claim.statement for claim in regime_claims)
    assert "北向资金连续两日净流出" in statements
    assert "成交额是否持续放大" in statements
    regime_state = judgment.questions["regime_break"]
    assert regime_state.status != "insufficient"
    assert regime_state.claims


# ---------------- payload 结构 ----------------


def test_payload_shape_titles_order_sources_and_determinism() -> None:
    trace = _trace()
    snapshot = _snapshot()
    first = build_five_questions_payload(
        trace,
        snapshot,
        extra_sources={"SEARCH_001": _search_source()},
        parent_judgment_ids=["morning:2026-12-17"],
        report_date="2026-12-17",
    )
    second = build_five_questions_payload(
        trace,
        snapshot,
        extra_sources={"SEARCH_001": _search_source()},
        parent_judgment_ids=["morning:2026-12-17"],
        report_date="2026-12-17",
    )
    assert json.dumps(first, ensure_ascii=False, sort_keys=True) == json.dumps(
        second, ensure_ascii=False, sort_keys=True
    )

    assert first["schema_version"] == "five_questions.v1"
    assert first["date"] == "2026-12-17"
    assert first["judgment_id"] == "judgment_20261217_market_ALL_1d"
    assert first["parent_judgment_ids"] == ["morning:2026-12-17"]
    assert first["conflicts"]
    assert first["refutation"] is None
    assert first["refutation_note"] == "本日未运行独立反证"
    assert first["evidence_ledger"] == {"entries": 0, "source_ids": []}
    assert first["cross_period"] is None
    assert first["stop_check"] is None
    assert first["notification"] is None
    assert first["shadow_audit"] is None

    JudgmentEnvelope.model_validate(first["judgment"])

    view = first["questions_view"]
    assert [(item["key"], item["title"]) for item in view] == EXPECTED_TITLES
    by_key = {item["key"]: item for item in view}
    for item in view:
        assert "status" in item
        assert isinstance(item["claims"], list)
        assert isinstance(item["missing"], list)
        assert isinstance(item["sources"], list)
        if item["status"] == "insufficient":
            assert item["missing"], f"{item['key']} insufficient 必须带 missing"
        assert ("transmission_depth" in item) == (item["key"] == "transmission")
        assert ("pricing" in item) == (item["key"] == "pricing")

    expectation = by_key["expectation"]
    assert expectation["status"] == "insufficient"
    assert "official_release_proof_unavailable" in expectation["missing"]
    assert expectation["claims"] == []
    assert expectation["sources"] == []

    transmission = by_key["transmission"]
    depth = transmission["transmission_depth"]
    assert depth["depth"] == "mechanism"
    assert depth["self_assessed"] is False
    assert len(depth["chain"]) >= 3
    assert transmission["sources"]

    pricing = by_key["pricing"]
    assert set(pricing["pricing"]) == {"priced_in", "not_priced_in", "repricing_trigger"}
    for value in pricing["pricing"].values():
        assert isinstance(value, str) and value.strip()
        assert "%" not in value

    sources = {item["evidence_id"]: item for item in first["sources"]}
    assert "SEARCH_001" in sources
    assert sources["SEARCH_001"]["admission"] in {"partial", "failed"}
    assert sources["INDEX_000300_SH"]["kind"] == "structured"
    assert sources["INDEX_000300_SH"]["admission"] == "ok"
    assert sources["INDEX_000300_SH"]["provider"] == "tushare:index_daily"
    assert sources["NEWS_001"]["kind"] == "news"
    assert sources["NEWS_001"]["published_at"] is not None
    for item in first["sources"]:
        assert set(item) == {
            "evidence_id",
            "kind",
            "provider",
            "title",
            "url",
            "occurred_at",
            "published_at",
            "fetched_at",
            "admission",
            "quality",
        }

    # 所有 questions_view 引用的 sources 都必须存在于 sources 列表
    known = set(sources)
    for item in view:
        assert set(item["sources"]) <= known
        assert all(claim["claim_id"] for claim in item["claims"])


def test_payload_attribution_metadata_reflects_trace_for_three_statuses() -> None:
    """加性顶层 attribution：详情/预览用权威结论元数据（不改 judgment 契约）。"""
    for status in ("confirmed", "hypothesis", "not_applicable"):
        trace = _trace().model_copy(update={"attribution_status": status})
        payload = build_five_questions_payload(
            trace, _snapshot(), report_date="2026-12-17"
        )

        assert payload["attribution"] == {
            "status": status,
            "confidence": "medium",
            "primary_chain_id": "liquidity_driver",
            "alternative_chain_id": "external_risk",
            "primary_verdict": "资金面收紧与成交缩量主导当日回调",
        }
        JudgmentEnvelope.model_validate(payload["judgment"])


def test_payload_attribution_metadata_handles_missing_candidates_and_verdicts() -> None:
    """主因候选缺失/空 trace：不编造，null/"" 如实返回。"""
    trace = _trace().model_copy(
        update={
            "attribution_status": "insufficient",
            "confidence": "low",
            "primary_chain_id": "missing_primary",
            "alternative_chain_id": None,
        }
    )
    payload = build_five_questions_payload(trace, _snapshot(), report_date="2026-12-17")
    assert payload["attribution"] == {
        "status": "insufficient",
        "confidence": "low",
        "primary_chain_id": "missing_primary",
        "alternative_chain_id": None,
        "primary_verdict": "",
    }

    empty = build_five_questions_payload(
        _empty_trace(), _empty_snapshot(), report_date="2026-12-17"
    )
    assert empty["attribution"] == {
        "status": "insufficient",
        "confidence": "low",
        "primary_chain_id": None,
        "alternative_chain_id": None,
        "primary_verdict": "",
    }


def test_payload_conflicts_include_competing_hypotheses() -> None:
    payload = build_five_questions_payload(_trace(), _snapshot())
    kinds = {(item["kind"], tuple(item["parties"])) for item in payload["conflicts"]}
    assert ("competing_hypotheses", ("world_change", "transmission")) in kinds
    for item in payload["conflicts"]:
        assert item["resolution"].strip()
        # parties 只能使用五问 key 词表，不得暴露候选英文 id（前端 FB-8 直接渲染）
        assert set(item["parties"]) <= {
            "world_change",
            "transmission",
            "expectation",
            "pricing",
            "regime_break",
        }
    competing = next(
        item for item in payload["conflicts"] if item["kind"] == "competing_hypotheses"
    )
    assert "liquidity_driver" in competing["reason"]
    assert "external_risk" in competing["reason"]


def test_payload_ledger_and_refutation_passthrough() -> None:
    refutation = {
        "overall_verdict": "upheld",
        "coverage": {"total": 5, "admitted": 3, "excluded": 2},
    }
    cross_period = {"label": "trend", "window": 5, "dates": ["2026-12-16"]}
    stop_check = {"passed": True, "checked": 2, "failures": []}
    shadow_audit = {"shadow_status": "valid", "gap_rounds": 1}
    payload = build_five_questions_payload(
        _trace(),
        _snapshot(),
        ledger=_FakeLedger(),
        refutation=refutation,
        cross_period=cross_period,
        stop_check=stop_check,
        notification="【收盘溯源】2026-12-17：测试",
        shadow_audit=shadow_audit,
    )

    assert payload["evidence_ledger"] == {
        "entries": 3,
        "source_ids": ["SEARCH_001"],
    }
    assert payload["refutation"] == refutation
    assert payload["refutation"] is not refutation
    assert "3 条自有证据" in str(payload["refutation_note"])
    assert "搜索结果" in str(payload["refutation_note"])
    assert payload["cross_period"] == cross_period
    assert payload["stop_check"] == stop_check
    assert payload["notification"] == "【收盘溯源】2026-12-17：测试"
    assert payload["shadow_audit"] == shadow_audit


# ---------------- 空 trace 占位 ----------------


def test_empty_trace_still_produces_all_five_questions_with_missing() -> None:
    payload = build_five_questions_payload(_empty_trace(), _empty_snapshot())
    JudgmentEnvelope.model_validate(payload["judgment"])
    view = payload["questions_view"]
    assert [(item["key"], item["title"]) for item in view] == EXPECTED_TITLES
    for item in view:
        assert item["status"] == "insufficient", item["key"]
        assert item["missing"], f"{item['key']} 缺省占位必须写明 missing"
    transmission = next(item for item in view if item["key"] == "transmission")
    assert transmission["transmission_depth"] == {
        "depth": "fact",
        "self_assessed": False,
        "chain": [],
    }
    pricing = next(item for item in view if item["key"] == "pricing")
    for value in pricing["pricing"].values():
        assert value.strip()
    assert payload["conflicts"] == []
    assert payload["sources"] == []


# ---------------- 检索证据不得支撑 confirmed ----------------


def test_precision_unverified_search_evidence_cannot_confirm() -> None:
    snapshot = _empty_snapshot()
    trace = MarketTraceResult(
        schema_version="1.1",
        attribution_status="hypothesis",
        candidates=[
            CandidateExplanation(
                id="search_only",
                category="custom",
                status="supported",
                verdict="检索报道认为流动性将改善",
                chain=None,
                supporting_evidence_ids=["SEARCH_001"],
                counter_evidence_ids=[],
            )
        ],
        primary_chain_id="search_only",
        alternative_chain_id=None,
        confidence="low",
        unresolved_questions=[],
    )
    payload = build_five_questions_payload(
        trace, snapshot, extra_sources={"SEARCH_001": _search_source()}
    )
    claims = {item["claim_id"]: item for item in payload["claims"]}
    search_claim = next(
        item for item in claims.values() if "search_only" in item["claim_id"]
    )
    assert search_claim["evidence_ids"] == ["SEARCH_001"]
    assert search_claim["status"] == "hypothesis"

    sources = {item["evidence_id"]: item for item in payload["sources"]}
    assert sources["SEARCH_001"]["admission"] == "partial"


# ---------------- 模型自评/定价三句/问题冲突（Task 3 字段，getattr 兼容） ----------------


def test_model_assessment_and_pricing_statements_are_preferred() -> None:
    trace = _TraceProxy(
        _trace(),
        transmission_assessment={
            "self_assessed": True,
            "chain": ["资金流入放缓", "流动性收紧", "成长股资金流出"],
        },
        pricing_statements={
            "priced_in": "价格已反映主要利空线索",
            "not_priced_in": "尚未计入后续宽松预期",
            "repricing_trigger": "若流动性继续收紧则重新定价",
        },
        question_conflicts=[
            {
                "kind": "scope_conflict",
                "parties": ["world_change", "pricing"],
                "resolution": "保留两种解读并标注证据边界",
                "reason": "两问引用的证据窗口不同",
            },
            {
                "kind": "bad_parties",
                "parties": ["not_a_question"],
                "resolution": "非法 parties 应被丢弃",
            },
        ],
    )
    payload = build_five_questions_payload(trace, _snapshot())
    view = {item["key"]: item for item in payload["questions_view"]}

    assert view["transmission"]["transmission_depth"] == {
        "depth": "flow",
        "self_assessed": True,
        "chain": ["资金流入放缓", "流动性收紧", "成长股资金流出"],
    }
    assert view["pricing"]["pricing"] == {
        "priced_in": "价格已反映主要利空线索",
        "not_priced_in": "尚未计入后续宽松预期",
        "repricing_trigger": "若流动性继续收紧则重新定价",
    }

    conflicts = {(item["kind"], tuple(item["parties"])) for item in payload["conflicts"]}
    assert ("scope_conflict", ("world_change", "pricing")) in conflicts
    assert all(kind != "bad_parties" for kind, _ in conflicts)
    # Q2 含资金流入类词 + Q4 含"已反映" → transmission_vs_pricing 冲突
    assert ("transmission_vs_pricing", ("transmission", "pricing")) in conflicts


def test_model_self_assessed_without_keyword_is_downgraded() -> None:
    trace = _TraceProxy(
        _trace(),
        transmission_assessment={
            "self_assessed": True,
            "chain": ["政策表态", "风险偏好回升", "权重股上涨"],
        },
    )
    payload = build_five_questions_payload(trace, _snapshot())
    transmission = next(
        item for item in payload["questions_view"] if item["key"] == "transmission"
    )
    depth = transmission["transmission_depth"]
    assert depth["depth"] == "mechanism"
    assert depth["self_assessed"] is True


def test_model_precise_percentage_pricing_statement_is_dropped() -> None:
    trace = _TraceProxy(
        _trace(),
        pricing_statements={
            "priced_in": "价格已反映 70% 的降息预期",
            "not_priced_in": "尚未计入后续宽松预期",
            "repricing_trigger": "若流动性继续收紧则重新定价",
        },
    )
    payload = build_five_questions_payload(trace, _snapshot())
    pricing = next(item for item in payload["questions_view"] if item["key"] == "pricing")
    assert "70%" not in pricing["pricing"]["priced_in"]
    assert "已反映 70%" not in pricing["pricing"]["priced_in"]
    for value in pricing["pricing"].values():
        assert value.strip()


def test_repeated_projection_is_byte_identical_with_model_fields() -> None:
    def _run() -> str:
        payload = build_five_questions_payload(_trace(), _snapshot())
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    assert _run() == _run()


# ---------------- 映射形式的 trace 字段兼容（model_construct 场景） ----------------


def test_mapping_like_trace_extra_fields_are_supported() -> None:
    class _MappingTrace(_TraceProxy):
        pass

    proxy = _MappingTrace(
        _trace(),
        transmission_assessment=MappingProxyType(
            {
                "self_assessed": False,
                "chain": ["流动性收紧", "资金面偏紧", "成长股承压"],
            }
        ),
    )
    payload = build_five_questions_payload(proxy, _snapshot())
    transmission = next(
        item for item in payload["questions_view"] if item["key"] == "transmission"
    )
    assert transmission["transmission_depth"]["depth"] == "mechanism"
    assert transmission["transmission_depth"]["chain"] == [
        "流动性收紧",
        "资金面偏紧",
        "成长股承压",
    ]
