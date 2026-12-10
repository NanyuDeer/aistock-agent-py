"""V1-M2 市场洞见影子：冻结回放、可得性闸门、五问与对照。

样本：`tests/fixtures/brain_v4/v1_m2/2026-12-09/`，**真实生产只读导出**
（`state_daily` 原行 + `market_insight_daily.payload` + 导出元数据）。
`payload` 只进对照函数，**从不进证据集**——本文件专门有一条断言守住这点。

覆盖裁决四条：
1. 只做两个试点状态；未命中时状态集合留空但保留 Q1 行情事实；阈值取自 `params.breadth.high`
2. 19:00 名义截面可回放；16:00 严格截面必须排除 18:25:32 才算出来的行；三段时间分开记录
3. Q5 insufficient（缺可验证破局条件）、Q3 复用 M1 缺口、Q4 分开表达
4. 复用 P0 + F2–F5，保留方法版本与证据引用，重复回放一致
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.top_level.market_insight_shadow import (
    PILOT_STATES,
    compare_with_market_insight,
    match_pilot_states,
    run_shadow,
    state_evidence_id,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _json(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _case() -> CaseEnvelope:
    return CaseEnvelope.model_validate(_json("case.json"))


def _slot(name: str = "slot.json") -> SlotEnvelope:
    return SlotEnvelope.model_validate(_json(name))


def _exported_at() -> datetime:
    return datetime.fromisoformat(str(_json("fixture_meta.json")["exported_at"]))


def _run(slot_name: str = "slot.json", raw: dict[str, object] | None = None):
    return run_shadow(
        raw if raw is not None else _json("state_daily.json"),
        case=_case(),
        slot=_slot(slot_name),
        exported_at=_exported_at(),
    )


# ---- 样本本身 ----


def test_fixture_is_real_export_and_carries_provenance() -> None:
    meta = _json("fixture_meta.json")
    raw = _json("state_daily.json")
    assert meta["trade_date"] == "2026-12-09"
    assert "只读导出" in str(meta["source"])
    # 真实行：计算时间 18:25:32(+08)，晚于收盘 15:00 与日链惯例 16:00 —— 这正是要处理的 PIT 事实
    assert raw["trade_date"] == "2026-12-09"
    computed = datetime.fromisoformat(str(raw["computed_at"]))
    assert computed.astimezone(_SHANGHAI) == datetime.fromisoformat("2026-12-09T18:25:32.931009+08:00")
    assert raw["bucket_breadth"] == 0 and raw["bucket_margin"] == 0


# ---- 裁决 4：确定性与引用 ----


def test_replay_is_deterministic() -> None:
    first = _run().replay.snapshot.model_dump(mode="json")
    second = _run().replay.snapshot.model_dump(mode="json")
    assert first == second


def test_world_state_keeps_version_and_evidence_refs() -> None:
    run = _run()
    snapshot = run.replay.snapshot
    world = run.world_state

    assert world is not None
    assert world.scope == "cn_market"
    assert world.method_version == "wm.v1.0"
    assert world.parent_judgment_id is None  # 首版显式无父版本
    assert world.judgment.judgment_id == snapshot.judgment_id

    # 证据引用完整：judgment → claim → evidence，且状态引用只指向状态 claim
    assert snapshot.evidence_ids == [state_evidence_id(run.trade_date)]
    assert world.state_claim_ids == ["claim_20261209_state_cn_delever_selloff"]
    assert set(world.state_claim_ids) <= set(snapshot.claim_ids)
    assert world.consensus_claim_ids == []  # Q3 无证据 → 不伪造共识 claim

    # 时间截面与口径
    assert snapshot.as_of == datetime.fromisoformat("2026-12-09T19:00:00+08:00")
    assert snapshot.data_cutoff == datetime.fromisoformat("2026-12-09T19:00:00+08:00")
    assert snapshot.slot == "daily_chain"


# ---- 裁决 1：两个试点状态 ----


def test_only_two_pilot_states_are_defined() -> None:
    assert set(PILOT_STATES) == {"cn_breadth_expansion", "cn_delever_selloff"}


def test_1209_matches_delever_selloff_state() -> None:
    run = _run()
    assert run.state_keys == ("cn_delever_selloff",)

    world_change = run.replay.snapshot.questions["world_change"]
    assert world_change.status == "confirmed"
    assert "claim_20261209_state_cn_delever_selloff" in world_change.claims
    # 状态 claim 只表达规则归类，不预测方向
    state_claim = run.replay.snapshot.claim("claim_20261209_state_cn_delever_selloff")
    assert state_claim.statement.startswith("状态归类：")
    assert "上涨" not in state_claim.statement.replace("上涨占比", "")


def test_state_claim_evidence_is_admitted_ok() -> None:
    run = _run()
    evidence = run.replay.snapshot.evidence[0]
    assert evidence.admission == "ok"
    # market_fact 的可获得时间按收盘派生，不是抓取时间
    assert evidence.observed_at == datetime.fromisoformat("2026-12-09T15:00:00+08:00")
    assert evidence.fetched_at == datetime.fromisoformat("2026-12-09T18:25:32.931009+08:00")


def _constructed_row(**overrides: object) -> dict[str, object]:
    """构造一行（**非真实观测**）：只用于覆盖未命中/阈值来源等分支。"""
    row = copy.deepcopy(_json("state_daily.json"))
    row.update(overrides)
    return row


def test_unmatched_state_keeps_q1_facts_and_empty_state_set() -> None:
    # 广度档位 1 = 分化震荡，本批不在试点集合里
    row = _constructed_row(
        bucket_breadth=1, bucket_margin=1, breadth_up_ratio=0.72, ew_ret=0.004
    )
    assert match_pilot_states(_to_facts(row)) == ()

    run = run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot

    assert run.state_keys == ()
    assert run.world_state is not None and run.world_state.state_claim_ids == []
    # Q1 仍保留有证据支持的行情事实
    assert snapshot.questions["world_change"].status == "confirmed"
    assert snapshot.claim_ids == ["claim_20261209_facts", "claim_20261209_pricing_reaction"]
    assert "未命中试点状态" in " ".join(snapshot.questions["world_change"].missing)


def test_breadth_expansion_threshold_comes_from_state_row_params() -> None:
    base = dict(bucket_breadth=2, bucket_margin=2, breadth_up_ratio=0.72, ew_ret=0.011)

    # 默认阈值 0.65：0.72 ≥ 0.65 → 命中
    hit = _to_facts(_constructed_row(**base))
    assert "cn_breadth_expansion" in {h.state_key for h in match_pilot_states(hit)}

    # 把同一行的 params.breadth.high 提到 0.80 → 同一事实不再命中（阈值同源，不另设常量）
    row = _constructed_row(**base)
    row["params"] = copy.deepcopy(row["params"])  # type: ignore[index]
    row["params"]["breadth"]["high"] = 0.80  # type: ignore[index]
    miss = _to_facts(row)
    assert "cn_breadth_expansion" not in {h.state_key for h in match_pilot_states(miss)}


def _to_facts(row: dict[str, object]):
    from aistock_agent.domain.top_level.market_insight_shadow import StateFacts

    facts = StateFacts.from_payload(row)
    assert facts is not None
    return facts


# ---- 裁决 2：可得性与严格 PIT ----


def test_availability_records_three_times_and_marks_reconstruction() -> None:
    run = _run()
    avail = run.availability
    assert avail is not None
    assert avail.computed_at == datetime.fromisoformat("2026-12-09T18:25:32.931009+08:00")
    assert avail.available_at == avail.computed_at  # 可核验的最早可得时间只有它
    assert avail.exported_at == _exported_at()
    assert avail.cutoff == datetime.fromisoformat("2026-12-09T19:00:00+08:00")
    assert avail.status == "available"
    # 19:00 晚于日链惯例 16:00 → 这是事后重建，必须写在溯源里
    assert avail.post_hoc_reconstruction is True
    assert "事后重建" in avail.note
    assert "事后重建" in run.replay.snapshot.provenance.source_note


def test_strict_1600_cutoff_excludes_row_computed_at_1825() -> None:
    run = _run("slot_strict_1600.json")
    snapshot = run.replay.snapshot
    avail = run.availability

    assert avail is not None
    assert avail.status == "after_cutoff"
    assert avail.available_before_cutoff is False
    # 整条不投影：无证据、无 claim、状态集合空
    assert snapshot.evidence == []
    assert snapshot.claim_ids == []
    assert run.world_state is not None and run.world_state.state_claim_ids == []
    # 缺口要说清楚是哪一秒对不上
    missing = snapshot.questions["world_change"].missing
    assert any("18:25:32" in item and "16:00" in item for item in missing)


def test_unavailable_row_never_silently_reuses_facts() -> None:
    """严格 PIT 下不允许「用晚到的行补早截面」：pricing 也必须留缺口而不是拿旧值。"""
    snapshot = _run("slot_strict_1600.json").replay.snapshot
    pricing = snapshot.questions["pricing"]
    assert pricing.market_reaction.status == "insufficient"
    assert pricing.market_reaction.missing
    assert pricing.implied_conditions.status == "insufficient"


def test_missing_state_row_is_a_gap_not_a_crash() -> None:
    run = run_shadow({}, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot
    assert run.availability is None
    assert snapshot.evidence == []
    assert snapshot.questions["world_change"].status == "insufficient"
    assert "缺 state_daily 行" in " ".join(snapshot.questions["world_change"].missing)


# ---- 裁决 3：五问 ----


def test_q3_is_insufficient_with_m1_gaps_and_zero_expectation_evidence() -> None:
    snapshot = _run().replay.snapshot
    q3 = snapshot.questions["expectation"]

    assert q3.status == "insufficient"
    assert q3.claims == []
    assert any("宏观预期台账" in item for item in q3.missing)
    assert any("官方首发证据来源尚未接入" in item for item in q3.missing)
    # 预期问没有证据对象
    assert all("consensus" not in eid and "macro_pit" not in eid for eid in snapshot.evidence_ids)


def test_q4_splits_price_reaction_and_implied_conditions() -> None:
    snapshot = _run().replay.snapshot
    pricing = snapshot.questions["pricing"]

    assert pricing.market_reaction.status == "confirmed"
    assert pricing.market_reaction.claims == ["claim_20261209_pricing_reaction"]
    assert pricing.implied_conditions.status == "insufficient"
    assert pricing.implied_conditions.missing == ["valuation_model_and_assumptions"]
    assert pricing.implied_conditions.claims == []
    # 外层按聚合规则：confirmed + insufficient → hypothesis
    assert pricing.status == "hypothesis"
    assert snapshot.sections["pricing"].status == "hypothesis"


def test_q5_is_insufficient_for_missing_break_conditions() -> None:
    snapshot = _run().replay.snapshot
    q5 = snapshot.questions["regime_break"]
    assert q5.status == "insufficient"
    assert q5.claims == []
    assert any("破局条件" in item for item in q5.missing)


def test_q2_is_insufficient_for_missing_transmission_evidence() -> None:
    q2 = _run().replay.snapshot.questions["transmission"]
    assert q2.status == "insufficient"
    assert any("传导证据" in item for item in q2.missing)


# ---- 裁决 4：与现有市场洞见逐问对照 ----


def test_comparison_covers_five_questions_without_using_payload_as_evidence() -> None:
    run = _run()
    payload = _json("market_insight_daily.json")
    report = compare_with_market_insight(run, payload)

    assert report.existing_regime == "selloff_delever"
    assert report.shadow_regime == ("cn_delever_selloff",)
    assert [row.question for row in report.rows] == [
        "Q1 世界发生什么",
        "Q2 如何传导",
        "Q3 预期差",
        "Q4 价格反应 / 隐含条件",
        "Q5 局面是否破",
    ]
    consistency = {row.question: row.consistency for row in report.rows}
    assert consistency["Q1 世界发生什么"] == "consistent"
    assert consistency["Q4 价格反应 / 隐含条件"] == "partial"
    assert consistency["Q5 局面是否破"] == "shadow_stricter"

    assert report.rows[0].existing.startswith("regime=selloff_delever")
    assert "P(涨)" in report.rows[3].existing
    assert len(report.missing_fields) == 5

    # payload 只用于对照：换掉它不会改变任何 claim / 证据
    tampered = copy.deepcopy(payload)
    tampered["regime"]["id"] = "euphoria"
    report2 = compare_with_market_insight(run, tampered)
    assert run.replay.snapshot.claim_ids == _run().replay.snapshot.claim_ids
    assert report2.rows[0].consistency == "partial"  # 对照结论会变，但回放产物不变


@pytest.mark.parametrize("slot_name", ["slot.json", "slot_strict_1600.json"])
def test_snapshot_survives_json_roundtrip(slot_name: str) -> None:
    """快照要能直接冻结成 JSON（交付物之一）。"""
    dump = _run(slot_name).replay.snapshot.model_dump(mode="json")
    again = json.loads(json.dumps(dump))
    assert again["judgment"]["as_of"] == dump["judgment"]["as_of"]
    assert again["world_state"]["method_version"] == "wm.v1.0"
