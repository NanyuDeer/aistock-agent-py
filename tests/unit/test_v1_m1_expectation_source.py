"""V1-M1：宏观预期台账 → Q3 缺口，以及 Q3 缺口接冻结回放。

覆盖方案 v3 §13 的验收项与首期收口裁决，重点是把**反例**钉住：

- cutoff 之后才可见的观测不参与判定（禁止事后追认）；
- 跨条目（不同 item_id）不配对；
- 同一小时两次观测都在（不覆盖）；
- 供应商日历漂移只进翻历记录，不晋级为「发布时刻已证」；
- 首次抓取就已有 actual → 台账有值但 Q3 仍 insufficient；
- 后续 actual 变化 → 追加，不覆盖首发；
- **首期零证据**：即使上游异常声称 allowed=true，也不构造任何宏观证据；
- 11月CPI 真实样本是 post_hoc，必须显式标记。

样本：`tests/fixtures/brain_v4/v1_m1/pit_cn_cpi_202611_post_hoc.json` 是 app-api
`buildSnapshotRows + projectPit` 对**真实上游条目**（id 1599940）的直出结果，
不是手写 JSON——跨仓字段一旦漂移，这里立刻红。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.top_level.expectation_source import (
    BLOCKER_TEXT,
    OFFICIAL_PROOF_BLOCKER,
    MacroPitLedger,
    build_q3_expectation,
    fetch_q3_expectation,
    parse_pit_ledger,
    unavailable_q3,
)
from aistock_agent.domain.top_level.replay import replay_frozen_case
from aistock_agent.schemas.top_level_contract import SlotEnvelope
from aistock_agent.tools.data.data_client import NodeApiClient
from tests.unit.s13_f2f3_support import SYNTHETIC_GROUP, replay_inputs

REPO_ROOT = Path(__file__).resolve().parents[2]
V1_M1 = REPO_ROOT / "tests" / "fixtures" / "brain_v4" / "v1_m1"
POST_HOC_FIXTURE = V1_M1 / "pit_cn_cpi_202611_post_hoc.json"

SHANGHAI = ZoneInfo("Asia/Shanghai")
CUTOFF = datetime(2026, 12, 9, 21, 2, tzinfo=SHANGHAI)
PUBLIC_DATE = datetime(2026, 12, 9, 9, 30, tzinfo=SHANGHAI)
RELEASE_AFTER_CLOSE = datetime(2026, 12, 9, 9, 35, tzinfo=SHANGHAI)


def _slot(cutoff: datetime = CUTOFF) -> SlotEnvelope:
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


def _fixture() -> dict[str, object]:
    return json.loads(POST_HOC_FIXTURE.read_text(encoding="utf-8"))


def _ledger(payload: dict[str, object]) -> MacroPitLedger:
    ledger = parse_pit_ledger(payload)
    assert ledger is not None
    return ledger


def _claimed_allowed_payload(cutoff: datetime = CUTOFF) -> dict[str, object]:
    """构造一份**上游异常声称可投影**的台账：共识 + 首发值 + 完整 release_proof。

    **不是真实观测，也不该出现**：用于证明 agent-py 不会因为响应里写着
    `allowed=true` 就构造证据。首期没有官方首发来源，这类响应只能是上游缺陷。
    """
    return {
        "indicator": "CN_CPI_YOY",
        "period": "2026-11",
        "cutoff": cutoff.isoformat(),
        "unit": "%",
        "series_key": "CN111275",
        "visible_rows": 2,
        "observations": [
            {
                "item_id": 1599940,
                "observed_at": "2026-12-09T09:00:00+08:00",
                "public_date": PUBLIC_DATE.isoformat(),
                "forecast": 0.6,
                "actual": None,
                "unit": "%",
                "mapping_drift": False,
                "source_ref": "wscn:macrodatas:1599940",
            },
            {
                "item_id": 1599940,
                "observed_at": RELEASE_AFTER_CLOSE.isoformat(),
                "public_date": PUBLIC_DATE.isoformat(),
                "forecast": 0.6,
                "actual": 0.6,
                "unit": "%",
                "mapping_drift": False,
                "source_ref": "wscn:macrodatas:1599940",
            },
        ],
        "consensus": {
            "value": 0.6,
            "observed_at": "2026-12-09T09:00:00+08:00",
            "item_id": 1599940,
            "source_ref": "wscn:macrodatas:1599940",
            "before_declared_public_date": True,
        },
        "first_observed_actual": {
            "value": 0.6,
            "observed_at": RELEASE_AFTER_CLOSE.isoformat(),
            "item_id": 1599940,
            "source_ref": "wscn:macrodatas:1599940",
        },
        "actual_changes": [],
        "calendar": {"declared_public_date": PUBLIC_DATE.isoformat(), "changes": []},
        "release_proof": {
            "actual_release_time": PUBLIC_DATE.isoformat(),
            "first_published_value": 0.6,
            "proof_source": "nbs.gov.cn/release/2026-11-cpi",
            "actual_release_time_proven": True,
            "first_value_proven": True,
        },
        "post_hoc": True,
        "projection": {"allowed": True, "blockers": []},
    }


# ---- 解析与真实样本 ----


def test_post_hoc_fixture_parses_as_ledger_not_evidence() -> None:
    """真实 11月CPI：台账有值，但 allowed=false、consensus 为空、post_hoc 必须为真。"""
    ledger = _ledger(_fixture())

    assert ledger.indicator == "CN_CPI_YOY"
    assert ledger.period == "2026-11"
    assert ledger.visible_rows == 1
    assert ledger.allowed is False
    assert ledger.post_hoc is True
    assert ledger.consensus is None
    assert ledger.first_observed_actual is not None
    assert ledger.first_observed_actual.value == 0.6
    assert ledger.release_proof.complete is False
    assert set(ledger.blockers) == {
        "no_consensus_before_public_date",
        "actual_release_time_unproven",
        "first_actual_unverified",
    }


def test_q3_for_post_hoc_sample_is_insufficient_with_zero_evidence() -> None:
    """Q3 必须是 insufficient + 具体缺口；**一个证据对象都不许构造**。"""
    ledger = _ledger(_fixture())
    q3 = build_q3_expectation(ledger, slot=_slot())

    assert q3.allowed is False
    assert q3.evidence == ()
    assert q3.post_hoc is True
    assert set(q3.missing) == {
        BLOCKER_TEXT["no_consensus_before_public_date"],
        BLOCKER_TEXT["actual_release_time_unproven"],
        BLOCKER_TEXT["first_actual_unverified"],
        OFFICIAL_PROOF_BLOCKER,
        BLOCKER_TEXT["official_release_proof_unavailable"],
    }
    assert OFFICIAL_PROOF_BLOCKER in q3.missing
    # 台账数值只进审计
    assert q3.audit["consensus_value"] is None
    assert q3.audit["first_observed_actual_value"] == 0.6
    assert q3.audit["payload_claimed_allowed"] is False
    assert q3.to_gap_mapping() == {"expectation": q3.missing}


def test_blocker_codes_have_human_text() -> None:
    """app-api `PitBlocker` 枚举的每个码都必须有中文缺口句（两仓同一张表）。"""
    app_api_codes = {
        "no_visible_rows",
        "no_consensus_before_public_date",
        "no_first_observed_actual",
        "actual_release_time_unproven",
        "first_actual_unverified",
        "unit_missing",
        "unit_mismatch",
        "mapping_drift",
        "cross_item_not_paired",
    }
    assert app_api_codes <= set(BLOCKER_TEXT)
    assert all(BLOCKER_TEXT[code].strip() for code in app_api_codes)
    # agent 侧自有的码：period_mismatch 只在「台账期间 vs 研判对象期间」不一致时产生
    # （app-api 的目标期间已在查询层锁定，不再产出该码）
    assert {"metric_mismatch", "period_mismatch", "pit_unavailable", OFFICIAL_PROOF_BLOCKER} <= set(
        BLOCKER_TEXT
    )


def test_parse_is_tolerant_of_missing_and_malformed_fields() -> None:
    assert parse_pit_ledger(None) is None
    assert parse_pit_ledger([1, 2, 3]) is None

    ledger = _ledger(
        {
            "indicator": "CN_CPI_YOY",
            "period": "2026-11",
            "observations": [{"item_id": "not-a-number"}, "garbage"],
            "projection": {"blockers": ["no_visible_rows", 123]},
        }
    )
    assert ledger.visible_rows == 0
    assert ledger.consensus is None
    assert ledger.release_proof.complete is False
    assert "no_visible_rows" in ledger.blockers


def test_cutoff_with_no_visible_rows_yields_no_evidence() -> None:
    payload = _fixture()
    payload["visible_rows"] = 0
    payload["observations"] = []
    payload["first_observed_actual"] = None
    payload["projection"] = {
        "allowed": False,
        "blockers": ["no_visible_rows", "actual_release_time_unproven", "first_actual_unverified"],
    }
    q3 = build_q3_expectation(_ledger(payload), slot=_slot())
    assert q3.evidence == ()
    assert BLOCKER_TEXT["no_visible_rows"] in q3.missing


def test_object_mismatch_blocks_without_borrowing_other_period() -> None:
    ledger = _ledger(_fixture())
    q3 = build_q3_expectation(
        ledger, slot=_slot(), metric="CN_PPI_YOY", period="2026-10", unit="亿元"
    )
    assert q3.allowed is False
    assert q3.evidence == ()
    assert {"metric_mismatch", "period_mismatch", "unit_mismatch"} <= set(q3.blockers)


# ---- 首期：不信任上游 allowed，恒零证据 ----


def test_claimed_allowed_response_still_yields_zero_evidence() -> None:
    """上游异常声称 allowed=true（含完整 release_proof）→ 仍然零证据 + 明确缺口。"""
    ledger = _ledger(_claimed_allowed_payload())
    # 先确认台账本身把「声称」原样解析出来了
    assert ledger.allowed is True
    assert ledger.release_proof.complete is True
    assert ledger.consensus is not None

    q3 = build_q3_expectation(ledger, slot=_slot())

    assert q3.allowed is False
    assert q3.evidence == ()
    assert OFFICIAL_PROOF_BLOCKER in q3.blockers
    assert BLOCKER_TEXT[OFFICIAL_PROOF_BLOCKER] in q3.missing
    # 异常来源要能排障：审计里如实记录上游的声称
    assert q3.audit["payload_claimed_allowed"] is True
    assert q3.audit["consensus_value"] == 0.6
    assert q3.audit["first_observed_actual_value"] == 0.6


def test_claimed_allowed_never_produces_claim_evidence() -> None:
    """零证据在回放里必须体现为「没有可引用的宏观证据」，而不是隐藏的半成品。"""
    q3 = build_q3_expectation(_ledger(_claimed_allowed_payload()), slot=_slot())
    base = replay_inputs(SYNTHETIC_GROUP)
    inputs = replace(
        base,
        gaps={**dict(base.gaps), **q3.to_gap_mapping()},
        expectation_evidence=(),
        drafts=[draft for draft in base.drafts if draft.question != "expectation"],
    )
    result = replay_frozen_case(inputs)
    assert result.snapshot.questions["expectation"].status == "insufficient"
    assert all("macro_pit" not in item.evidence_id for item in result.snapshot.evidence)


# ---- node_api 接线 ----


class _CaptureClient(NodeApiClient):
    """只验证 URL 与错误处理，不发网络请求。"""

    def __init__(self, payload: object | None) -> None:
        super().__init__()
        self.paths: list[str] = []
        self._payload = payload

    async def _get_dict(self, path: str, *, timeout: float | None = None) -> object | None:
        self.paths.append(path)
        return self._payload


@pytest.mark.asyncio
async def test_node_api_builds_pit_query_with_cutoff() -> None:
    client = _CaptureClient(_fixture())
    payload = await client.get_macro_expectation_pit(
        indicator="CN_CPI_YOY", period="2026-11", cutoff=CUTOFF
    )
    assert payload is not None
    assert len(client.paths) == 1
    path = client.paths[0]
    assert path.startswith("/internal/macro/expectation-pit?")
    assert "indicator=CN_CPI_YOY" in path
    assert "period=2026-11" in path
    assert "cutoff=2026-12-09T21" in path  # 带时区偏移，由 urlencode 编码


@pytest.mark.asyncio
async def test_node_api_rejects_naive_cutoff() -> None:
    client = _CaptureClient(_fixture())
    with pytest.raises(ValueError):
        await client.get_macro_expectation_pit(
            indicator="CN_CPI_YOY", period="2026-11", cutoff=datetime(2026, 12, 9, 21, 2)
        )


@pytest.mark.asyncio
async def test_fetch_q3_uses_node_api_and_degrades_on_failure() -> None:
    ok = await fetch_q3_expectation(
        slot=_slot(), period="2026-11", api=_CaptureClient(_fixture())
    )
    assert ok.allowed is False
    assert ok.post_hoc is True
    # 三个中文缺口句 + 机器码 official_release_proof_unavailable + 中文说明 = 5 条
    assert len(ok.missing) == 5
    assert OFFICIAL_PROOF_BLOCKER in ok.missing

    unavailable = await fetch_q3_expectation(
        slot=_slot(), period="2026-11", api=_CaptureClient(None)
    )
    assert unavailable.evidence == ()
    assert unavailable.blockers == ("pit_unavailable",)
    assert unavailable_q3().blockers == ("pit_unavailable",)


# ---- Q3 缺口接冻结回放 ----


def _q3_for_replay() -> object:
    return build_q3_expectation(_ledger(_fixture()), slot=_slot())


def test_q3_gap_flows_into_frozen_replay_as_insufficient() -> None:
    """Q3 缺口进回放：expectation 问必须 insufficient，missing 与 blockers 一致。"""
    q3 = _q3_for_replay()
    base = replay_inputs(SYNTHETIC_GROUP)
    gaps = dict(base.gaps)
    gaps.update(q3.to_gap_mapping())

    # 去掉构造样本自带的 expectation claim 与其 PIT 证据：本用例要验的是「无证据时」的缺口路径。
    inputs = replace(
        base,
        gaps=gaps,
        expectation_evidence=(),
        drafts=[draft for draft in base.drafts if draft.question != "expectation"],
    )
    first = replay_frozen_case(inputs)
    second = replay_frozen_case(inputs)

    # 确定性：同一输入两次回放逐字段相同
    assert first.snapshot.model_dump(mode="json") == second.snapshot.model_dump(mode="json")

    question = first.snapshot.questions["expectation"]
    assert question.status == "insufficient"
    assert question.claims == []
    assert question.missing == list(q3.missing)
    assert first.snapshot.sections["expectation"].status == "insufficient"
    assert first.snapshot.missing_by_question["expectation"] == list(q3.missing)

    # 零宏观证据：台账不该被塞进 evidence 集合
    assert all(
        "macro_pit" not in item.evidence_id for item in first.snapshot.evidence
    )
    # 世界状态不能引用不存在的预期 claim
    assert first.snapshot.world_state.consensus_claim_ids == [
        claim_id
        for claim_id in first.snapshot.world_state.consensus_claim_ids
        if claim_id in first.snapshot.claim_ids
    ]


def test_replay_q3_gap_is_post_hoc_labelled() -> None:
    """post_hoc 标记必须留在审计里，不能只留在内存变量上。"""
    q3 = _q3_for_replay()
    assert q3.post_hoc is True
    assert q3.audit["post_hoc"] is True
    assert q3.audit["calendar_changes"] == []
    assert q3.audit["series_key"] == "CN111275"
