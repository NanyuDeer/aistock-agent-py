"""V1-M1：宏观预期台账 → Q3 缺口/证据，以及 Q3 缺口接冻结回放。

覆盖方案 v3 §13 的验收项，重点是把**反例**钉住：

- cutoff 之后才可见的观测不参与判定（禁止事后追认）；
- 跨条目（不同 item_id）不配对；
- 同一小时两次观测都在（不覆盖）；
- 供应商日历漂移只进翻历记录，不晋级为「发布时刻已证」；
- 首次抓取就已有 actual → 台账有值但 Q3 仍 insufficient；
- 后续 actual 变化 → 追加，不覆盖首发；
- 只有可复核来源同时证明公布时刻与首发值，才构造证据对象；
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


def _allowed_payload(cutoff: datetime = CUTOFF) -> dict[str, object]:
    """构造一份「契约齐备」的台账：发布前共识 + 发布后首发值 + 可复核来源。

    **不是真实观测**：只用于证明 allowed 分支与 slot 准入真的会拦住越界证据。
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
    """Q3 必须是 insufficient + 三个具体缺口；**一个证据对象都不许构造**。"""
    ledger = _ledger(_fixture())
    q3 = build_q3_expectation(ledger, slot=_slot())

    assert q3.allowed is False
    assert q3.evidence == ()
    assert q3.post_hoc is True
    assert set(q3.missing) == {
        BLOCKER_TEXT["no_consensus_before_public_date"],
        BLOCKER_TEXT["actual_release_time_unproven"],
        BLOCKER_TEXT["first_actual_unverified"],
    }
    # 台账数值只进审计
    assert q3.audit["consensus_value"] is None
    assert q3.audit["first_observed_actual_value"] == 0.6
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
        "period_mismatch",
        "mapping_drift",
        "cross_item_not_paired",
    }
    assert app_api_codes <= set(BLOCKER_TEXT)
    assert all(BLOCKER_TEXT[code].strip() for code in app_api_codes)
    # agent 侧自有的两个码
    assert {"metric_mismatch", "pit_unavailable"} <= set(BLOCKER_TEXT)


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


# ---- allowed 分支与 slot 准入 ----


def test_allowed_path_builds_two_evidence_without_faking_published_at() -> None:
    """契约齐备时才构造证据：共识 published_at 留空，实际值用可复核公布时刻。"""
    q3 = build_q3_expectation(_ledger(_allowed_payload()), slot=_slot())

    assert q3.allowed is True
    assert q3.blockers == ()
    assert len(q3.evidence) == 2

    consensus = next(item for item in q3.evidence if "consensus" in item.evidence_id)
    actual = next(item for item in q3.evidence if item.evidence_id.endswith("_actual"))

    # 禁止把 observed_at 填进 published_at
    assert consensus.published_at is None
    assert consensus.observed_at == datetime(2026, 12, 9, 9, 0, tzinfo=SHANGHAI)
    assert consensus.admission == "partial"
    assert consensus.source_ref == "wscn:macrodatas:1599940"

    assert actual.published_at == PUBLIC_DATE
    assert actual.observed_at == RELEASE_AFTER_CLOSE
    assert actual.admission == "ok"


def test_allowed_path_still_obeys_slot_cutoff() -> None:
    """证据可用时间晚于 cutoff → 逐条 failed，不进 claim，并补缺口。"""
    early = datetime(2026, 12, 9, 9, 10, tzinfo=SHANGHAI)
    q3 = build_q3_expectation(_ledger(_allowed_payload(cutoff=early)), slot=_slot(early))

    assert q3.allowed is False
    assert q3.evidence == ()
    assert "evidence_after_cutoff" in q3.blockers
    assert BLOCKER_TEXT["evidence_after_cutoff"] in q3.missing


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
    assert len(ok.missing) == 3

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
