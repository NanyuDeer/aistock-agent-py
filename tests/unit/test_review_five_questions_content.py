"""任务 7 Task 3：review 报告写入 ``content.five_questions`` 加性字段。

覆盖：
- ``_build_review_report`` 旧键值逐项不变（仅新增 ``five_questions``），markdown 原样进入 details；
- ``five_questions`` 满足 ``five_questions.v1`` 契约：固定五问顺序、Q3 insufficient +
  ``official_release_proof_unavailable``、Q4 三句非空、Q2 传导深度、claims/sources/conflicts 形状；
- 无 lineage 的旧式 artifact 也能生成 payload（日期回退到 snapshot.trade_date）；
- LLM JSON 归一化解析：三组新字段合法保留、非法/精确百分比整组丢弃并 warning；
- V11 运行时生效：篡改 expectation 的 missing=[] 会被 ``JudgmentEnvelope.model_validate`` 拒绝，
  正常 paths 产出的 payload 通过校验；
- stop_check 确定性结果进入 payload；notification 由 ``_persist_review_report`` 计算并传入。
"""

from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from pydantic import ValidationError

from aistock_agent.agents.workers import review
from aistock_agent.config import settings
from aistock_agent.domain.top_level.review_adapter import FIVE_QUESTIONS
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    PricingStatements,
    QuestionConflict,
    ReviewArtifact,
    TransmissionAssessment,
)
from aistock_agent.schemas.top_level_contract import JudgmentEnvelope
from tests.unit.test_review_validation import (
    _VALID_TRACE_DICT,
    _make_valid_snapshot,
    _make_valid_trace,
)

REPORT_DATE = "2026-07-17"
EXPECTED_TITLES = [
    ("world_change", "世界在变什么"),
    ("transmission", "怎么影响经济-产业-公司"),
    ("expectation", "市场形成了什么预期"),
    ("pricing", "价格里反映多少"),
    ("regime_break", "什么会打破平衡"),
]


def _artifact(*, attach_lineage: bool = True) -> ReviewArtifact:
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    if attach_lineage:
        review.attach_review_lineage(
            trace,
            REPORT_DATE,
            parent_judgment_ids=["morning:2026-07-17"],
            parent_status="ok",
        )
    markdown = review.render_market_trace_markdown(trace, snapshot)
    return ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown=markdown,
        trace_summary=review._extract_trace_summary(markdown),
        sectors=review._extract_review_sectors(markdown),
    )


def _disable_method_card(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)


# ============================================================================
# 1. 旧键值不变 + 加性 five_questions
# ============================================================================


def test_build_review_report_keeps_old_keys_and_adds_five_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    artifact = _artifact()
    report = review._build_review_report(artifact)

    expected_display = {
        "summary": artifact.trace_summary,
        "details": artifact.markdown,
        "stocks": [],
        "sectors": artifact.sectors,
        "risks": artifact.trace.unresolved_questions,
    }
    assert report["display_report"] == expected_display
    assert report["podcast_brief"] == ""
    assert report["schema_version"] == "2.0"
    assert report["snapshot_id"] == artifact.snapshot.snapshot_id
    assert report["judgment_id"] == "review:2026-07-17"
    assert report["artifact_id"] == "review_artifact:2026-07-17"
    assert report["parent_judgment_ids"] == ["morning:2026-07-17"]
    assert report["relation"] == "verify"
    assert report["parent_status"] == "ok"
    assert report["market_trace"] == {
        "snapshot": artifact.snapshot.model_dump(mode="json"),
        "trace": artifact.trace.model_dump(mode="json"),
    }
    # 仅新增加性键，旧顶层键集合不变
    assert set(report) == {
        "display_report",
        "podcast_brief",
        "schema_version",
        "snapshot_id",
        "judgment_id",
        "artifact_id",
        "parent_judgment_ids",
        "relation",
        "parent_status",
        "market_trace",
        "five_questions",
    }
    # markdown 原样进入 details（渲染出口未改动）
    assert report["display_report"]["details"] == artifact.markdown
    assert report["display_report"]["details"] == review.render_market_trace_markdown(
        artifact.trace, artifact.snapshot
    )


# ============================================================================
# 2. five_questions.v1 契约形状
# ============================================================================


def test_five_questions_payload_matches_v1_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    artifact = _artifact()
    content = review._build_review_report(artifact)

    payload = content["five_questions"]
    assert isinstance(payload, dict)
    assert payload["schema_version"] == "five_questions.v1"
    assert payload["date"] == REPORT_DATE
    assert payload["judgment_id"] == "judgment_20260717_market_ALL_1d"
    assert payload["parent_judgment_ids"] == ["morning:2026-07-17"]
    # 加性顶层 attribution：权威结论元数据（status/confidence/主备链/主因 verdict）
    assert payload["attribution"] == {
        "status": "confirmed",
        "confidence": "high",
        "primary_chain_id": "domestic_macro_policy",
        "alternative_chain_id": "global_risk_liquidity",
        "primary_verdict": "央行降准释放流动性是主因",
    }

    # 五问固定 5 条、固定顺序与中文标题
    view = payload["questions_view"]
    assert [(item["key"], item["title"]) for item in view] == EXPECTED_TITLES
    assert [(key, title) for key, title in FIVE_QUESTIONS] == EXPECTED_TITLES

    by_key = {item["key"]: item for item in view}
    for item in view:
        assert isinstance(item["claims"], list)
        assert isinstance(item["missing"], list)
        assert isinstance(item["sources"], list)
        if item["status"] == "insufficient":
            assert item["missing"]

    # Q3 始终 insufficient + 机器码缺口（TB-2/V11 运行时）
    expectation = by_key["expectation"]
    assert expectation["status"] == "insufficient"
    assert "official_release_proof_unavailable" in expectation["missing"]
    assert expectation["claims"] == []
    assert expectation["sources"] == []

    # Q2 传导深度存在（depth/self_assessed/chain）
    transmission = by_key["transmission"]
    depth = transmission["transmission_depth"]
    assert depth["depth"] in {"fact", "mechanism", "flow"}
    assert isinstance(depth["self_assessed"], bool)
    assert isinstance(depth["chain"], list)
    assert depth["self_assessed"] is False
    assert depth["depth"] == "mechanism"
    assert len(depth["chain"]) >= 3

    # Q4 三句非空且无精确百分比
    pricing = by_key["pricing"]
    assert set(pricing["pricing"]) == {
        "priced_in",
        "not_priced_in",
        "repricing_trigger",
    }
    for text in pricing["pricing"].values():
        assert isinstance(text, str) and text.strip()
        assert "%" not in text

    # claims / sources / conflicts 形状
    claims = payload["claims"]
    assert isinstance(claims, list) and claims
    for claim in claims:
        assert {"claim_id", "question", "status", "statement", "evidence_ids"} <= set(claim)
    sources = payload["sources"]
    assert isinstance(sources, list) and sources
    for source in sources:
        assert {
            "evidence_id",
            "kind",
            "provider",
            "title",
            "url",
            "admission",
            "quality",
        } <= set(source)
    assert isinstance(payload["conflicts"], list)
    assert payload["conflicts"], "主因 + 备选并存应推导出竞争假设冲突"
    for conflict in payload["conflicts"]:
        assert {"kind", "parties", "resolution"} <= set(conflict)
        assert conflict["parties"]

    # 嵌入的 judgment 满足 V1–V19（V11 在正常路径生效且通过）
    restored = JudgmentEnvelope.model_validate(payload["judgment"])
    assert restored.questions["expectation"].status == "insufficient"


# ============================================================================
# 3. 无 lineage 的旧式 artifact 兼容
# ============================================================================


def test_build_review_report_without_lineage_uses_snapshot_trade_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    artifact = _artifact(attach_lineage=False)
    assert artifact.trace.lineage is None

    content = review._build_review_report(artifact)

    assert content["judgment_id"] is None
    assert content["parent_judgment_ids"] == []
    payload = content["five_questions"]
    assert payload["date"] == artifact.snapshot.trade_date
    assert payload["parent_judgment_ids"] == []
    JudgmentEnvelope.model_validate(payload["judgment"])


# ============================================================================
# 4. 解析路径：LLM 输出三组新字段
# ============================================================================


def _llm_trace_dict(**overrides: object) -> dict[str, object]:
    data = copy.deepcopy(_VALID_TRACE_DICT)
    data.update(overrides)
    return data


def test_normalize_parses_valid_new_fields_and_keeps_validation_passing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    data = _llm_trace_dict(
        transmission_assessment={
            "self_assessed": True,
            "chain": [
                "降准释放流动性",
                "银行间资金面转松",
                "融资余额回升",
                "权益估值修复",
            ],
        },
        pricing_statements={
            "priced_in": "价格大体已反映降准带来的流动性宽松",
            "not_priced_in": "尚未计入后续政策继续加码的情形",
            "repricing_trigger": "若后续降准落空或资金面重新收紧则重定价",
        },
        question_conflicts=[
            {
                "kind": "transmission_vs_pricing",
                "parties": ["transmission", "pricing"],
                "resolution": "保留分歧并降级定价判断",
                "reason": "传导问与定价问对资金面是否已反映存在分歧",
            }
        ],
    )

    normalized = json.loads(
        review._normalize_llm_trace_json(json.dumps(data, ensure_ascii=False))
    )
    assert normalized["transmission_assessment"] == {
        "self_assessed": True,
        "chain": [
            "降准释放流动性",
            "银行间资金面转松",
            "融资余额回升",
            "权益估值修复",
        ],
    }
    assert normalized["pricing_statements"] == data["pricing_statements"]
    assert normalized["question_conflicts"] == data["question_conflicts"]

    trace = MarketTraceResult.model_validate_json(json.dumps(normalized, ensure_ascii=False))
    assert isinstance(trace.transmission_assessment, TransmissionAssessment)
    assert trace.transmission_assessment.self_assessed is True
    assert isinstance(trace.pricing_statements, PricingStatements)
    assert len(trace.pricing_statements.priced_in) > 0
    assert isinstance(trace.question_conflicts[0], QuestionConflict)
    assert trace.question_conflicts[0].parties == ["transmission", "pricing"]

    # 加性字段不影响既有确定性校验
    snapshot = _make_valid_snapshot()
    review.validate_trace_against_snapshot(trace, snapshot)

    # 运行时接线：新字段进入 review_adapter 投影（flow 深度 / Q4 三句 / 冲突）
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown="md",
        trace_summary="s",
        sectors=[],
    )
    payload = review._build_review_report(artifact)["five_questions"]
    by_key = {item["key"]: item for item in payload["questions_view"]}
    assert by_key["transmission"]["transmission_depth"]["depth"] == "flow"
    assert by_key["transmission"]["transmission_depth"]["self_assessed"] is True
    assert by_key["pricing"]["pricing"] == data["pricing_statements"]
    assert any(
        conflict["kind"] == "transmission_vs_pricing"
        and conflict["parties"] == ["transmission", "pricing"]
        for conflict in payload["conflicts"]
    )


def test_normalize_drops_pricing_statements_with_precise_percentage() -> None:
    data = _llm_trace_dict(
        pricing_statements={
            "priced_in": "价格已反映 70% 的降准预期",
            "not_priced_in": "尚未计入后续政策加码",
            "repricing_trigger": "资金面重新收紧时重定价",
        }
    )
    with structlog.testing.capture_logs() as logs:
        normalized = json.loads(review._normalize_llm_trace_json(json.dumps(data)))

    assert "pricing_statements" not in normalized
    assert any(
        entry.get("event") == "review_llm_pricing_statements_dropped"
        and entry.get("reason") == "precise_percentage"
        for entry in logs
    )


def test_normalize_drops_incomplete_pricing_statements() -> None:
    data = _llm_trace_dict(
        pricing_statements={
            "priced_in": "价格大体已反映宽松预期",
            "not_priced_in": "   ",
            "repricing_trigger": "资金面重新收紧时重定价",
        }
    )
    with structlog.testing.capture_logs() as logs:
        normalized = json.loads(review._normalize_llm_trace_json(json.dumps(data)))

    assert "pricing_statements" not in normalized
    assert any(
        entry.get("event") == "review_llm_pricing_statements_dropped"
        and entry.get("field") == "not_priced_in"
        for entry in logs
    )


def test_normalize_drops_invalid_transmission_assessment_with_warning() -> None:
    data = _llm_trace_dict(
        transmission_assessment={"self_assessed": "true", "chain": ["a", "b", "c"]}
    )
    with structlog.testing.capture_logs() as logs:
        normalized = json.loads(review._normalize_llm_trace_json(json.dumps(data)))

    assert "transmission_assessment" not in normalized
    assert any(
        entry.get("event") == "review_llm_transmission_assessment_dropped"
        for entry in logs
    )


def test_normalize_transmission_assessment_defaults_missing_keys() -> None:
    data = _llm_trace_dict(transmission_assessment={"chain": ["环1", "环2", "环3"]})
    normalized = json.loads(review._normalize_llm_trace_json(json.dumps(data)))

    assert normalized["transmission_assessment"] == {
        "self_assessed": False,
        "chain": ["环1", "环2", "环3"],
    }


def test_normalize_filters_invalid_question_conflicts_with_warning() -> None:
    valid = {
        "kind": "transmission_vs_pricing",
        "parties": ["transmission", "pricing"],
        "resolution": "保留分歧并降级定价判断",
        "reason": "传导与定价口径不一致",
    }
    data = _llm_trace_dict(
        question_conflicts=[
            valid,
            {
                "kind": "bad_party",
                "parties": ["transmission", "unknown_question"],
                "resolution": "丢弃非法 parties 条目",
            },
            {
                "kind": "empty_resolution",
                "parties": ["pricing", "expectation"],
                "resolution": "   ",
            },
            {
                "kind": "",
                "parties": ["pricing", "expectation"],
                "resolution": "丢弃空 kind 条目",
            },
            "not-a-dict",
        ]
    )
    with structlog.testing.capture_logs() as logs:
        normalized = json.loads(review._normalize_llm_trace_json(json.dumps(data)))

    assert normalized["question_conflicts"] == [valid]
    dropped = [
        entry
        for entry in logs
        if entry.get("event") == "review_llm_question_conflict_dropped"
    ]
    assert len(dropped) >= 4


# ============================================================================
# 5. V11 运行时校验：错配 payload 必被拒绝，正常路径不抛
# ============================================================================


def test_v11_rejects_insufficient_expectation_without_missing_and_normal_path_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    artifact = _artifact()
    payload = review._build_review_report(artifact)["five_questions"]

    # 正常路径产出的 payload 通过 V1–V19
    assert JudgmentEnvelope.model_validate(payload["judgment"])

    bad = copy.deepcopy(payload["judgment"])
    bad["questions"]["expectation"]["status"] = "insufficient"
    bad["questions"]["expectation"]["missing"] = []
    with pytest.raises(ValidationError, match="V11"):
        JudgmentEnvelope.model_validate(bad)


# ============================================================================
# 6. stop_check 进入 payload；notification 由 _persist_review_report 传入
# ============================================================================


def test_stop_check_result_enters_payload_when_method_card_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = {
        "method_id": "review-test",
        "stop_conditions": [
            {
                "check": "evidence_sufficiency",
                "field": "confirmed",
                "expect": "证据不足则降级",
            }
        ],
    }
    monkeypatch.setattr(review, "_drive_method_card", lambda: card)
    # 主假设支持来源 2 条；把阈值抬到 3 强迫检查失败
    monkeypatch.setattr(settings, "method_card_evidence_sufficiency_min_sources", 3)

    payload = review._build_review_report(_artifact())["five_questions"]

    stop = payload["stop_check"]
    assert isinstance(stop, dict)
    assert stop["passed"] is False
    assert stop["checked"] == 1
    assert stop["failures"] and stop["failures"][0]["check"] == "evidence_sufficiency"
    assert stop["downgrade_hint"]
    assert isinstance(stop["failures"][0]["detail"], str)


def test_stop_check_is_none_when_no_method_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    payload = review._build_review_report(_artifact())["five_questions"]

    assert payload["stop_check"] is None


def test_build_review_report_without_extra_has_null_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    payload = review._build_review_report(_artifact())["five_questions"]

    assert payload["notification"] is None


@pytest.mark.asyncio
async def test_persist_review_report_passes_notification_into_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _disable_method_card(monkeypatch)
    artifact = _artifact()
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value={"id": 1}),
    ) as save:
        ok = await review._persist_review_report(REPORT_DATE, artifact)

    assert ok is True
    content = save.call_args.kwargs["content"]
    notification = content["five_questions"]["notification"]
    assert isinstance(notification, str) and notification.strip()
    assert "2026-07-17" in notification
    assert content["five_questions"]["stop_check"] is None
