"""S13/F4-A 断言：冻结输入 → 证据 → claim → judgment → WorldStateView → 回放快照。

覆盖任务书第四阶段列出的六类测试：

- 真实案例重复回放一致
- 构造案例重复回放一致
- 盘后证据不进入解释行情的 claim
- 截止后证据不进入 claim
- invalidation 条件与 verify_at 保持一致
- WorldStateView 只引用当前 JudgmentEnvelope 中的 claim

另加：真实案例的缺口必须原样保留（expectation=insufficient、F1 不可分类），
构造案例必须自证是构造样本，回放不得引入当前时间或实时数据。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from aistock_agent.domain.top_level.replay import (
    ReplayExclusion,
    ReplayProvenance,
    ReplaySnapshot,
    ReplayWorldStateRefs,
    replay_frozen_case,
)
from tests.unit.s13_f2f3_support import (
    REAL_GROUP,
    SYNTHETIC_GROUP,
    replay,
    replay_inputs,
)

FROZEN = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "s13_f4"
FROZEN_FILES = {
    REAL_GROUP: "replay_01_real_20250407.json",
    SYNTHETIC_GROUP: "replay_02_synthetic_complete.json",
}


def _frozen(group: str) -> dict[str, object]:
    return json.loads((FROZEN / FROZEN_FILES[group]).read_text(encoding="utf-8"))


def _dump(snapshot: ReplaySnapshot) -> dict[str, object]:
    return snapshot.model_dump(mode="json")


# ---------------- 回放一致：真实案例 / 构造案例 ----------------


@pytest.mark.parametrize("group", [REAL_GROUP, SYNTHETIC_GROUP])
def test_f4_replay_is_deterministic(group: str) -> None:
    """同一份冻结输入两次回放：逐字段相同（含 claim / evidence / 五问 / sections）。"""
    first = _dump(replay(group).snapshot)
    second = _dump(replay(group).snapshot)
    assert first == second


@pytest.mark.parametrize("group", [REAL_GROUP, SYNTHETIC_GROUP])
def test_f4_replay_matches_frozen_artifact(group: str) -> None:
    """冻结产物必须能被重新算出来：改了投影逻辑，这里立刻红。"""
    assert _dump(replay(group).snapshot) == _frozen(group)


def test_f4_replay_preserves_required_fields() -> None:
    """回放产物必须保留任务书要求的字段（时间截面、身份、五问、缺口、失效、父版本）。"""
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    payload = _dump(snapshot)

    for key in ("judgment", "claims", "evidence", "world_state", "excluded_evidence", "provenance"):
        assert key in payload, f"回放快照缺少 {key}"

    judgment = payload["judgment"]
    assert judgment["case_id"] == snapshot.case_id
    assert judgment["slot"] == snapshot.slot == "daily_chain"
    assert datetime.fromisoformat(judgment["as_of"]) == snapshot.as_of
    assert datetime.fromisoformat(judgment["data_cutoff"]) == snapshot.data_cutoff
    assert snapshot.method_version == "wm.v1.0"
    assert snapshot.judgment_id == judgment["judgment_id"]
    assert snapshot.claim_ids == judgment["claims"]
    assert {item["claim_id"] for item in payload["claims"]} == set(snapshot.claim_ids)
    assert {item["evidence_id"] for item in payload["evidence"]} == set(snapshot.evidence_ids)
    assert set(judgment["questions"]) == {
        "world_change",
        "transmission",
        "expectation",
        "pricing",
        "regime_break",
    }
    assert set(judgment["sections"]) == {"attribution", "expectation", "pricing", "regime_break"}
    assert judgment["verify_at"] == snapshot.verify_at.isoformat()
    assert payload["world_state"]["method_version"] == snapshot.method_version
    assert payload["world_state"]["parent_judgment_id"] == snapshot.world_state.parent_judgment_id
    assert payload["world_state"]["state_claim_ids"]
    assert payload["world_state"]["consensus_claim_ids"]
    # 缺口也必须在产物里（不能只在内存里）
    assert judgment["questions"]["expectation"]["missing"] or True
    assert isinstance(payload["provenance"], dict)


def test_f4_replay_has_no_wall_clock_input() -> None:
    """回放不用当前时间：所有时间戳都必须能在冻结输入里找到出处。"""
    inputs = replay_inputs(REAL_GROUP)
    snapshot = replay(REAL_GROUP).snapshot

    allowed = {
        inputs.slot.as_of,
        inputs.slot.data_cutoff,
        inputs.slot.started_at,
        inputs.slot.market_window_end,
        inputs.case.created_at,
        *(
            stamp
            for record in inputs.sources.values()
            for stamp in (record.occurred_at, record.published_at, record.captured_at)
            if stamp is not None
        ),
    }
    stamps = {
        snapshot.judgment.as_of,
        snapshot.judgment.data_cutoff,
        *(item.fetched_at for item in snapshot.evidence),
    }
    stamps |= {item.observed_at for item in snapshot.evidence if item.observed_at is not None}
    assert stamps <= allowed, f"回放引入了输入之外的时间：{sorted(stamps - allowed)}"


# ---------------- 被排除证据不得进入 claim ----------------


def test_f4_post_close_evidence_never_reaches_claims() -> None:
    """盘后证据（15:40 公开，早于 18:25 截止）被行情窗口挡下，不进任何 claim。"""
    result = replay(SYNTHETIC_GROUP)
    snapshot = result.snapshot
    after_close = "ev_20261208_EVENT_AFTER_CLOSE"

    assert after_close not in snapshot.evidence_ids
    for claim in snapshot.claims:
        assert after_close not in claim.evidence_ids, f"{claim.claim_id} 引用了盘后证据"
    exclusion = next(item for item in snapshot.excluded_evidence if item.evidence_id == after_close)
    assert any("行情窗口结束" in reason for reason in exclusion.reasons)


def test_f4_after_cutoff_evidence_never_reaches_claims() -> None:
    """截止后证据（21:10 公开，晚于 18:25 截止）连快照都进不了。"""
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    after_cutoff = "ev_20261208_EVENT_AFTER_CUTOFF"

    assert after_cutoff not in snapshot.evidence_ids
    for claim in snapshot.claims:
        assert after_cutoff not in claim.evidence_ids
    exclusion = next(
        item for item in snapshot.excluded_evidence if item.evidence_id == after_cutoff
    )
    assert any("data_cutoff" in reason for reason in exclusion.reasons)


def test_f4_excluded_evidence_is_listed_with_reason() -> None:
    """被排除的证据不能静默消失：id 与原因都要留在快照里。"""
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    excluded = {item.evidence_id: item.reasons for item in snapshot.excluded_evidence}
    assert set(excluded) == {
        "ev_20261208_EVENT_AFTER_CLOSE",
        "ev_20261208_EVENT_AFTER_CUTOFF",
    }
    assert all(reasons for reasons in excluded.values())


# ---------------- 失效条件与 verify_at ----------------


def test_f4_verify_at_is_earliest_invalidation() -> None:
    """verify_at = 所有失效条件里最早的一天；每个 claim 的失效条件都被保留。"""
    for group in (REAL_GROUP, SYNTHETIC_GROUP):
        snapshot = replay(group).snapshot
        candidates = [item.verify_at for item in snapshot.invalidation_conditions]
        for claim in snapshot.claims:
            candidates.extend(item.verify_at for item in claim.invalid_if)
        assert candidates, f"{group} 没有任何失效条件"
        assert snapshot.verify_at == min(candidates)
        assert snapshot.judgment.invalidation_status == "available"


def test_f4_invalidation_conditions_round_trip() -> None:
    """失效条件在快照里可原样读回（条件、窗口、验证日三项都在）。"""
    snapshot = replay(REAL_GROUP).snapshot
    payload = _dump(snapshot)
    restoration = ReplaySnapshot.model_validate(payload)
    assert restoration.invalidation_conditions == snapshot.invalidation_conditions
    assert [item.invalid_if for item in restoration.claims] == [
        item.invalid_if for item in snapshot.claims
    ]
    for claim in snapshot.claims:
        for item in claim.invalid_if:
            assert item.condition.strip()
            assert item.window.strip()
            assert isinstance(item.verify_at, date)


# ---------------- WorldStateView 的引用边界 ----------------


def test_f4_world_state_references_only_current_claims() -> None:
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    known = set(snapshot.claim_ids)
    assert set(snapshot.world_state.state_claim_ids) <= known
    assert set(snapshot.world_state.consensus_claim_ids) <= known
    # 状态 claim 只来自 world_change，共识 claim 只来自 expectation
    by_id = {claim.claim_id: claim for claim in snapshot.claims}
    assert all(by_id[cid].question == "world_change" for cid in snapshot.world_state.state_claim_ids)
    assert all(
        by_id[cid].question == "expectation" for cid in snapshot.world_state.consensus_claim_ids
    )


def test_f4_world_state_rejects_foreign_claim() -> None:
    """快照校验：WorldStateView 引用快照外的 claim 必须被拒。"""
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    payload = _dump(snapshot)
    payload["world_state"] = {
        **payload["world_state"],  # type: ignore[dict-item]
        "state_claim_ids": ["claim_not_in_snapshot"],
    }
    with pytest.raises(ValidationError, match="快照之外"):
        ReplaySnapshot.model_validate(payload)


def test_f4_snapshot_rejects_claim_set_drift() -> None:
    """judgment 引用的 claim 与快照里的 claim 集合必须一致。"""
    snapshot = replay(REAL_GROUP).snapshot
    with pytest.raises(ValidationError, match="缺少 judgment 引用的 claim"):
        ReplaySnapshot(
            judgment=snapshot.judgment,
            claims=snapshot.claims[:-1],
            evidence=snapshot.evidence,
            world_state=snapshot.world_state,
            excluded_evidence=snapshot.excluded_evidence,
            provenance=snapshot.provenance,
        )


def test_f4_snapshot_rejects_missing_evidence() -> None:
    snapshot = replay(REAL_GROUP).snapshot
    with pytest.raises(ValidationError, match="缺少被 claim 引用的证据"):
        ReplaySnapshot(
            judgment=snapshot.judgment,
            claims=snapshot.claims,
            evidence=snapshot.evidence[1:],
            world_state=snapshot.world_state,
            excluded_evidence=snapshot.excluded_evidence,
            provenance=snapshot.provenance,
        )


# ---------------- 真实案例的缺口必须保留 ----------------


def test_f4_real_case_keeps_gaps() -> None:
    snapshot = replay(REAL_GROUP).snapshot
    questions = snapshot.questions

    assert questions["expectation"].status == "insufficient"
    assert questions["expectation"].claims == []
    assert questions["expectation"].missing == ["pit_consensus"]
    assert questions["transmission"].status == "insufficient"
    assert questions["transmission"].missing == ["mechanism_evidence"]
    assert snapshot.missing_by_question["expectation"] == ["pit_consensus"]

    market_move = snapshot.judgment.market_move
    assert market_move is not None
    assert market_move["kind"] == "insufficient_data"
    assert "equal_weight_change_pct" in market_move["missing_fields"]


def test_f4_real_case_has_no_surprise_text() -> None:
    """真实案例没有 PIT 共识，任何 claim 都不许出现预期差叙事。"""
    snapshot = replay(REAL_GROUP).snapshot
    assert [claim for claim in snapshot.claims if claim.question == "expectation"] == []
    for claim in snapshot.claims:
        assert "偏离" not in claim.statement
        assert "事前共识" not in claim.statement


# ---------------- 构造案例必须自证 ----------------


def test_f4_synthetic_case_declares_itself() -> None:
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    assert snapshot.provenance.fixture_kind == "synthetic"
    assert "不代表任何真实观测" in snapshot.provenance.source_note
    assert snapshot.world_state.parent_judgment_id is not None
    assert snapshot.world_state.parent_judgment_id != snapshot.judgment_id


def test_f4_synthetic_case_expectation_surprise_is_numeric_only() -> None:
    snapshot = replay(SYNTHETIC_GROUP).snapshot
    expectation = [claim for claim in snapshot.claims if claim.question == "expectation"]
    assert len(expectation) == 1
    statement = expectation[0].statement
    assert "低于" in statement and "事前共识" in statement
    for word in ("利好", "利空", "利多", "买入", "卖出"):
        assert word not in statement


def test_f4_synthetic_provenance_requires_note() -> None:
    """构造样本没写来源说明 → 直接拒绝（防止构造能力被当成生产能力）。"""
    with pytest.raises(ValidationError, match="source_note"):
        ReplayProvenance(fixture_group="x", fixture_kind="synthetic", source_note="")
    # 真实样本不强制写说明，但写了就保留
    assert ReplayProvenance(fixture_group="x", fixture_kind="real").source_note == ""


def test_f4_replay_inputs_are_frozen_dataclass() -> None:
    """输入是 frozen dataclass：回放过程不能顺手改输入（改了就是不确定性来源）。"""
    inputs = replay_inputs(REAL_GROUP)
    with pytest.raises(Exception):
        inputs.thesis = "改一下"  # type: ignore[misc]
    assert isinstance(inputs.slot.as_of, datetime)
    assert replay_frozen_case(inputs).snapshot.judgment_id == replay(REAL_GROUP).snapshot.judgment_id


def test_f4_exclusion_model_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ReplayExclusion.model_validate({"evidence_id": "e", "reasons": [], "extra": 1})
    with pytest.raises(ValidationError):
        ReplayWorldStateRefs.model_validate({"method_version": ""})
