"""A1 review 局部回改单元测试（spec: 2026-11-28-a1-review-local-revision-spec）。

覆盖 spec §4 验收标准：
1. flag 默认 false；开启后反证 → 局部回改，只改受影响候选；
2. 留痕：RevisionEvent（触发证据 + 原因）+ RevisionDecision（改口前后）；
3. 振荡保护：A→B→A 标 unstable；
4. 预算：单假设 ≤2、run ≤4；
5. 回改后必跑 validate_trace_against_snapshot；flag 关闭零回归。

映射层（CandidateExplanation ↔ Hypothesis、chain ↔ CausalEdge）单独覆盖：
映射错一步，后面全是错的。
"""

import json
from datetime import UTC, datetime

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.local_revision import (
    LocalRevisionOutcome,
    apply_local_revision,
    build_contradiction,
    candidate_to_hypothesis,
    chain_to_edges,
)
from aistock_agent.trace.chain import TRACE_CHAIN_STAGES
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

_PRIMARY = "domestic_macro_policy"


def _trace_with_counter(
    counter: tuple[str, ...] = ("NEWS_001",),
    *,
    candidate_id: str = _PRIMARY,
):
    """给指定候选挂反证证据（模拟 debate_gate 产出）。"""
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"counter_evidence_ids": list(counter)})
        if c.id == candidate_id
        else c
        for c in trace.candidates
    ]
    return trace.model_copy(update={"candidates": candidates})


def _candidate(trace, candidate_id: str = _PRIMARY):
    return next(c for c in trace.candidates if c.id == candidate_id)


# ============================================================================
# 1. feature flag 默认值（零回归前提）
# ============================================================================


def test_review_local_revision_defaults_false():
    assert settings.review_local_revision is False


# ============================================================================
# 2. 映射层：CandidateExplanation → Hypothesis
# ============================================================================


def test_candidate_to_hypothesis_maps_required_fields():
    """候选 → 假设：陈述取自 verdict、反证条件非空（契约 min_length=1）、scope 取 category。"""
    trace = _trace_with_counter()
    candidate = _candidate(trace)

    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence=trace.confidence)

    assert hypothesis.hypothesis_id == _PRIMARY
    assert hypothesis.version == 1
    assert hypothesis.ref == f"{_PRIMARY}:v1"
    assert hypothesis.statement == candidate.verdict
    assert hypothesis.status == "supported"          # supported → supported
    assert hypothesis.scope == candidate.category
    assert hypothesis.disconfirmers                    # 契约要求非空
    assert "NEWS_001" in hypothesis.disconfirmers[0]
    assert 0.0 <= hypothesis.prior_confidence <= 1.0


def test_candidate_to_hypothesis_status_mapping():
    """weak→open / rejected→rejected / insufficient→open（HypothesisStatus 值域）。"""
    trace = _make_valid_trace()
    mapping = {"weak": "open", "rejected": "rejected", "insufficient": "open", "supported": "supported"}
    for candidate in trace.candidates:
        h = candidate_to_hypothesis(candidate, version=1, confidence="medium")
        assert h.status == mapping[candidate.status]


def test_candidate_without_counter_evidence_still_has_disconfirmers():
    """无反证也要满足契约：disconfirmers 用占位说明，不编造反证。"""
    trace = _make_valid_trace()
    candidate = _candidate(trace)  # counter_evidence_ids 为空

    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence="low")

    assert hypothesis.disconfirmers == ["尚无明确反证条件（需在分析中补充）"]


# ============================================================================
# 3. 映射层：候选链 → CausalEdge（局部影响分析的前提）
# ============================================================================


def test_chain_to_edges_builds_downstream_only_graph():
    """链 → 边：从假设 ref 起逐级连到六阶段，只向下，不反向触达上游。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    candidate = _candidate(trace)  # 有链

    edges = chain_to_edges(
        candidate, version=1, confidence="high", valid_time=snapshot.captured_at
    )

    assert len(edges) == len(candidate.chain.nodes) == len(TRACE_CHAIN_STAGES)
    assert edges[0].from_node == f"{_PRIMARY}:v1"
    assert edges[0].to_node == f"{_PRIMARY}:structural_root"
    assert [e.to_node for e in edges] == [f"{_PRIMARY}:{s}" for s in TRACE_CHAIN_STAGES]
    assert all(e.valid_time == snapshot.captured_at for e in edges)
    assert all(e.magnitude_check and e.counterfactual_check for e in edges)


def test_chain_to_edges_without_chain_is_empty():
    """无链候选（insufficient/rejected）不产生边，回改不会波及别人。"""
    trace = _make_valid_trace()
    candidate = next(c for c in trace.candidates if c.chain is None)

    assert chain_to_edges(
        candidate, version=1, confidence="low", valid_time=datetime(2026, 7, 17, tzinfo=UTC)
    ) == []


# ============================================================================
# 4. 矛盾构造：新陈述必须来自反证证据（不得凭空编造）
# ============================================================================


def test_contradiction_statement_is_grounded_in_counter_evidence():
    """新陈述 = 原陈述 + 触发证据标题 + 确定性降级措辞，不含任何编造内容。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    candidate = _candidate(trace)
    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence=trace.confidence)

    contradiction = build_contradiction(candidate, hypothesis, sources=snapshot.sources)

    assert contradiction.target_ref == f"{_PRIMARY}:v1"
    assert contradiction.triggering_evidence_ids == ["NEWS_001"]
    assert hypothesis.statement in contradiction.suggested_statement
    assert snapshot.sources["NEWS_001"].title in contradiction.suggested_statement
    assert contradiction.reason


def test_contradiction_ignores_unknown_evidence_ids():
    """反证 id 必须在 snapshot.sources（或检索登记表）里，否则不作为触发证据。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter(counter=("NEWS_001", "FAKE_999"))
    candidate = _candidate(trace)
    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence="high")

    contradiction = build_contradiction(candidate, hypothesis, sources=snapshot.sources)

    assert contradiction.triggering_evidence_ids == ["NEWS_001"]


# ============================================================================
# 5. 回改主流程
# ============================================================================


@pytest.mark.asyncio
async def test_no_counter_evidence_means_no_revision():
    """无反证 → 不回改，trace 原样返回，无事件（不硬造矛盾）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    assert outcome.events == ()
    assert outcome.decisions == ()
    assert outcome.trace.model_dump() == before


@pytest.mark.asyncio
async def test_revision_weakens_primary_and_flips_to_hypothesis():
    """主因被反证 → 局部降级：候选 weak、清 primary、状态翻 hypothesis、置信下调。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original_verdict = _candidate(trace).verdict
    original_confidence = trace.confidence

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")
    revised = outcome.trace

    assert len(outcome.events) == 1
    primary = _candidate(revised)
    assert primary.status == "weak"
    assert original_verdict in primary.verdict and "反证" in primary.verdict
    assert revised.primary_chain_id is None
    assert revised.attribution_status == "hypothesis"
    assert revised.confidence != original_confidence  # 降级

    # 回改后必跑确定性校验（不通过会抛，能跑通即合规）
    review_module.validate_trace_against_snapshot(revised, snapshot)


@pytest.mark.asyncio
async def test_revision_only_touches_target_candidate():
    """局部性：其余候选一字不改（不是整篇重写）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    before = {c.id: c.model_dump() for c in trace.candidates if c.id != _PRIMARY}

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    after = {c.id: c.model_dump() for c in outcome.trace.candidates if c.id != _PRIMARY}
    assert after == before


@pytest.mark.asyncio
async def test_revision_records_events_with_before_after():
    """留痕：RevisionEvent 记触发证据/原因；RevisionDecision 记改口前后。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original_verdict = _candidate(trace).verdict  # apply 就地改，先存原值

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")
    event = outcome.events[0]
    decision = outcome.decisions[0]

    assert event.action == "revise"
    assert event.run_id == "run-1"
    assert f"{_PRIMARY}:v1" in event.target_refs
    assert f"{_PRIMARY}:v2" in event.target_refs
    assert event.triggering_evidence_ids == ["NEWS_001"]
    assert event.reason
    assert event.created_at == snapshot.captured_at  # 不读系统时间，可回放

    assert decision.revision_no == 1
    assert decision.from_statement != decision.to_statement
    assert decision.from_statement == original_verdict
    assert "NEWS_001" in decision.triggering_evidence_ids


@pytest.mark.asyncio
async def test_decision_carries_impacted_downstream_claims():
    """局部影响落到决策里：受影响的是链上阶段（下游 claim），不是别的候选。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    decision = outcome.decisions[0]
    assert set(decision.impacted_claim_ids) == {
        f"{_PRIMARY}:{stage}" for stage in TRACE_CHAIN_STAGES
    }
    assert decision.impacted_hypothesis_refs == []  # review 的候选之间没有因果边


# ============================================================================
# 6. 预算与振荡
# ============================================================================


@pytest.mark.asyncio
async def test_run_level_budget_caps_revisions():
    """run 级 ≤4（含被拒的）——超出的候选不再回改。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    # 给每条 supported/weak 候选都挂反证
    trace = trace.model_copy(
        update={
            "candidates": [
                c.model_copy(update={"counter_evidence_ids": ["NEWS_001"]})
                if c.status in {"supported", "weak"}
                else c
                for c in trace.candidates
            ]
        }
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", max_run_revisions=1)

    assert len(outcome.decisions) == 1
    assert len(outcome.events) == 1
    assert outcome.skipped_by_budget > 0


@pytest.mark.asyncio
async def test_history_is_threaded_for_oscillation_detection():
    """把历史决策喂进 revise()：改回原陈述会被标 oscillation（A→B→A）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    candidate = _candidate(trace)
    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence=trace.confidence)
    contradiction = build_contradiction(candidate, hypothesis, sources=snapshot.sources)

    from aistock_agent.research.controller.revision import RevisionDecision

    # 构造「上一次回改正是从本次的目标陈述出发」的历史 → 应判振荡
    prior = RevisionDecision(
        action="revise_hypothesis",
        target_ref=hypothesis.ref,
        reason="上一轮改口",
        revision_no=1,
        from_statement=contradiction.suggested_statement,
        to_statement=hypothesis.statement,
        triggering_evidence_ids=["NEWS_001"],
    )

    outcome = await apply_local_revision(
        trace, snapshot, run_id="run-1", history=[prior]
    )

    assert outcome.decisions[0].oscillation is True
    assert outcome.decisions[0].revision_no == 2


@pytest.mark.asyncio
async def test_per_hypothesis_budget_rejects_third_revision():
    """单假设 ≤2：历史已有 2 次 → 第三次 reject，不改任何结构。"""
    from aistock_agent.research.controller.revision import RevisionDecision

    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    candidate = _candidate(trace)
    hypothesis = candidate_to_hypothesis(candidate, version=1, confidence=trace.confidence)

    priors = [
        RevisionDecision(
            action="revise_hypothesis",
            target_ref=hypothesis.ref,
            reason=f"第 {i} 次",
            revision_no=i,
            from_statement=f"旧陈述{i}",
            to_statement=f"中间陈述{i}",
        )
        for i in (1, 2)
    ]

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", history=priors)

    assert outcome.decisions[0].action == "reject"
    assert outcome.events == ()                       # 被拒不产生回改事件
    assert _candidate(outcome.trace).status == "supported"  # 结构未动


# ============================================================================
# 7. 回滚：回改若破坏校验，必须撤回（增强不阻断主链路）
# ============================================================================


@pytest.mark.asyncio
async def test_revision_rolls_back_when_validation_would_break():
    """主因降级后若还剩别的 supported 候选 → hypothesis 不合法 → 撤回本次回改。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    # 再造一个 supported 候选（review 里极少见，但校验不允许 hypothesis 含 supported）
    candidates = [
        c.model_copy(update={"status": "supported"}) if c.id == "global_risk_liquidity" else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})
    before = trace.model_dump()

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    assert outcome.rollback_count == 1
    assert outcome.events == ()
    assert outcome.trace.model_dump() == before


# ============================================================================
# 8. 接入 _enhance_trace_v4：反证 → 回改 → 裁决
# ============================================================================


@pytest.mark.asyncio
async def test_enhance_v4_flag_off_keeps_old_order(monkeypatch):
    """flag 关：debate → judgment → risk_override，与 A2 后完全一致（零回归）。"""
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm, **kwargs):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    def fake_risk(t):
        calls.append("risk")
        return t

    monkeypatch.setattr(settings, "review_local_revision", False)
    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "risk_override", fake_risk)

    def boom(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("flag 关闭时不得触发局部回改")

    monkeypatch.setattr(review_module, "apply_local_revision", boom)

    await review_module._enhance_trace_v4(trace, snapshot, None)

    assert calls == ["debate", "judgment", "risk"]


@pytest.mark.asyncio
async def test_enhance_v4_flag_on_revises_between_debate_and_judgment(monkeypatch):
    """flag 开：debate → revision → judgment，且回改留痕被塞进 sink。"""
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []
    sink: list[dict[str, object]] = []

    async def fake_debate(t, s, llm, **kwargs):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    def fake_risk(t):
        calls.append("risk")
        return t

    async def fake_revision(t, s, *, run_id, extra_sources=None, max_run_revisions=4, validate=None, llm=None):  # noqa: ARG001
        calls.append("revision")
        return LocalRevisionOutcome(
            trace=t,
            events=(),
            decisions=(),
            state=[{"event": {"action": "revise"}, "decision": {"revision_no": 1}}],
        )

    monkeypatch.setattr(settings, "review_local_revision", True)
    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "risk_override", fake_risk)
    monkeypatch.setattr(review_module, "apply_local_revision", fake_revision)

    await review_module._enhance_trace_v4(trace, snapshot, None, revision_sink=sink)

    assert calls == ["debate", "revision", "judgment", "risk"]
    assert sink == [{"event": {"action": "revise"}, "decision": {"revision_no": 1}}]


@pytest.mark.asyncio
async def test_enhance_v4_revision_failure_does_not_block_judgment(monkeypatch):
    """回改是加分项：它抛异常也不能阻断裁决（否则整份增强丢失）。"""
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm, **kwargs):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    def broken_revision(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("revision boom")

    monkeypatch.setattr(settings, "review_local_revision", True)
    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "risk_override", lambda t: t)
    monkeypatch.setattr(review_module, "apply_local_revision", broken_revision)

    out = await review_module._enhance_trace_v4(trace, snapshot, None)

    assert calls == ["debate", "judgment"]
    assert out is trace


# ============================================================================
# 9. run() 端到端：flag 开启时回改在真实链路里生效并落库
# ============================================================================


@pytest.mark.asyncio
async def test_run_applies_revision_and_persists_trail(monkeypatch):
    """反证 → 回改 → 裁决 全链路：state 回传留痕，artifact 落库。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    captured: dict[str, object] = {}

    async def fake_cached(report_date: str):  # noqa: ARG001
        return None

    async def fake_build(report_date: str):  # noqa: ARG001
        return snapshot

    async def fake_entry(llm, snap):  # noqa: ARG001
        return trace, None

    async def fake_debate(t, s, llm, **kwargs):  # noqa: ARG001
        for candidate in t.candidates:
            if candidate.id == _PRIMARY:
                candidate.counter_evidence_ids = ["NEWS_001"]
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        return t

    async def fake_scene(t, report_date):  # noqa: ARG001
        return None

    async def fake_set_cached(report_date, artifact):  # noqa: ARG001
        captured["artifact"] = artifact
        return True

    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    monkeypatch.setattr(settings, "review_local_revision", True)
    monkeypatch.setattr(review_module, "get_cached_review", fake_cached)
    monkeypatch.setattr(review_module, "build_market_trace_snapshot", fake_build)
    monkeypatch.setattr(review_module, "archive_market_trace_snapshot", lambda s: None)  # noqa: ARG005
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(review_module, "_generate_trace_entry", fake_entry)
    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "risk_override", lambda t: t)
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", fake_scene)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(review_module, "set_cached_review", fake_set_cached)

    result = await review_module.run({"report_date": "2026-07-17", "trigger_source": "user"})

    trail = result["revision_events"]
    assert trail and trail[0]["event"]["action"] == "revise"  # type: ignore[index]
    assert trail[0]["decision"]["from_statement"] != trail[0]["decision"]["to_statement"]  # type: ignore[index]

    artifact = captured["artifact"]
    assert artifact["local_revisions"]  # type: ignore[index]
    assert artifact["local_revisions"][0]["event"]["triggering_evidence_ids"] == ["NEWS_001"]  # type: ignore[index]
    # 回改后主因降级 → 落库的 trace 也必须是降级后的形态
    stored = next(c for c in artifact["trace"]["candidates"] if c["id"] == _PRIMARY)  # type: ignore[index]
    assert stored["status"] == "weak"


# ============================================================================
# 10. 下游重推（LLM 定点重写，对齐 LLM-MapRepair 的 targeted repair + VC）
# ============================================================================


class _FakeLLM:
    """返回固定 JSON 的假模型（不触网）。"""

    def __init__(self, content: str) -> None:
        self._content = content
        self.calls = 0

    async def ainvoke(self, messages):  # noqa: ANN001, ARG002
        from langchain_core.messages import AIMessage

        self.calls += 1
        return AIMessage(content=self._content)


def _claims_json(claims: dict[str, str]) -> str:
    import json

    return json.dumps({"claims": claims}, ensure_ascii=False)


def _stages_after_revision() -> list[str]:
    """受影响且允许重写的阶段（observable_result 是冻结事实，不重写）。"""
    return [s for s in TRACE_CHAIN_STAGES if s != "observable_result"]


@pytest.mark.asyncio
async def test_rewrite_updates_only_affected_stages_keeping_evidence():
    """定点重写：只改受影响阶段的话术，evidence_ids / 阶段顺序 / 冻结阶段都不动。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    before_nodes = {n.stage: n for n in _candidate(trace).chain.nodes}

    new_claims = {stage: f"重写后的{stage}陈述" for stage in _stages_after_revision()}
    llm = _FakeLLM(_claims_json(new_claims))

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    nodes = {n.stage: n for n in _candidate(outcome.trace).chain.nodes}
    assert llm.calls == 1
    for stage in _stages_after_revision():
        assert nodes[stage].claim == f"重写后的{stage}陈述"
        assert nodes[stage].evidence_ids == before_nodes[stage].evidence_ids  # 不引入新事实
    assert nodes["observable_result"].claim == before_nodes["observable_result"].claim
    assert [n.stage for n in _candidate(outcome.trace).chain.nodes] == list(TRACE_CHAIN_STAGES)


@pytest.mark.asyncio
async def test_rewrite_trail_records_before_and_after():
    """版本控制：留痕里保留改前/改后 claim（可审计、可回滚）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}
    llm = _FakeLLM(_claims_json({s: f"新{s}" for s in _stages_after_revision()}))

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    item = outcome.state[0]
    claims = item["claims"]
    assert claims["status"] == "rewritten"
    assert claims["before"]["trigger"] == original["trigger"]
    assert claims["after"]["trigger"] == "新trigger"
    assert "observable_result" not in claims["after"]  # 冻结阶段不重写


@pytest.mark.asyncio
async def test_rewrite_ignores_unknown_or_missing_stages():
    """模型多给的阶段丢弃、少给的阶段保留原文 —— 不允许越界改写。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}
    llm = _FakeLLM(_claims_json({"trigger": "新的触发描述", "bogus_stage": "越界"}))

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    nodes = {n.stage: n for n in _candidate(outcome.trace).chain.nodes}
    assert nodes["trigger"].claim == "新的触发描述"
    assert nodes["transmission"].claim == original["transmission"]
    assert "bogus_stage" not in nodes
    assert outcome.state[0]["claims"]["status"] == "partial"


@pytest.mark.asyncio
async def test_rewrite_clips_overlong_claim():
    """超长 claim 截断（防把整段证据塞进链节点）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    llm = _FakeLLM(_claims_json({"trigger": "长" * 500}))

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    node = next(n for n in _candidate(outcome.trace).chain.nodes if n.stage == "trigger")
    assert len(node.claim) <= 120


@pytest.mark.asyncio
async def test_rewrite_failure_keeps_claims_and_marks_deferred():
    """重写失败不得影响回改本身：claim 保留原文，留痕标 deferred。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()

    class _Broken:
        async def ainvoke(self, messages):  # noqa: ANN001, ARG002
            raise RuntimeError("llm down")

    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=_Broken())

    nodes = {n.stage: n for n in _candidate(outcome.trace).chain.nodes}
    # 原文保留（不腰斩），但打上〔待重推〕：报告里不能看起来仍然自洽
    for stage, text in original.items():
        if stage == "observable_result":
            assert nodes[stage].claim == text
        else:
            assert nodes[stage].claim == f"〔待重推〕{text}"
    assert len(outcome.events) == 1                          # 回改仍然生效
    assert outcome.state[0]["claims"]["status"] == "deferred"


@pytest.mark.asyncio
async def test_no_llm_means_no_rewrite_fetch():
    """未注入 llm（纯确定性调用）→ 不重写，受影响阶段标〔待重推〕+ deferred。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    nodes = {n.stage: n for n in _candidate(outcome.trace).chain.nodes}
    for stage, text in original.items():
        expected = text if stage == "observable_result" else f"〔待重推〕{text}"
        assert nodes[stage].claim == expected
    assert outcome.state[0]["claims"]["status"] == "deferred"


# ============================================================================
# 11. 检索账本直接触发回改（debate_gate 认识登记表 + counter 豁免地域）
# ============================================================================


def _search_registry():
    """构造一条检索证据登记（SEARCH_01_01）。"""
    from aistock_agent.schemas.market_trace import SourceRecord

    return {
        "SEARCH_01_01": SourceRecord(
            source_id="SEARCH_01_01",
            kind="event_evidence",
            provider="search:tavily_finance_search",
            title="外媒：降准力度低于预期",
            content="路透社报道，市场普遍预期降准 1 个百分点，实际仅 0.5。",
            url="https://example.com/reuters",
            occurred_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
            captured_at=datetime(2026, 7, 17, 15, 30, tzinfo=UTC),
            source_level="reporting",
            origin="peripheral",
        )
    }


@pytest.mark.asyncio
async def test_debate_gate_accepts_registered_search_evidence():
    """登记表里的 SEARCH_* 可以作反证（单一证据命名空间，不再按来源类型过滤）。"""
    from aistock_agent.research.debate_gate import debate_gate

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM(
        '{"counter_evidence_ids": ["SEARCH_01_01"], "counter_note": "外媒称力度不及预期", "confidence": "medium"}'
    )

    out = await debate_gate(trace, snapshot, llm, extra_sources=_search_registry())

    primary = _candidate(out)
    assert "SEARCH_01_01" in primary.counter_evidence_ids


@pytest.mark.asyncio
async def test_debate_gate_drops_unregistered_search_id():
    """没登记过的 SEARCH_* 仍被拒（不能凭空引用）。"""
    from aistock_agent.research.debate_gate import debate_gate

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM('{"counter_evidence_ids": ["SEARCH_09_09"], "counter_note": "x", "confidence": "medium"}')

    out = await debate_gate(trace, snapshot, llm)

    assert "SEARCH_09_09" not in _candidate(out).counter_evidence_ids


@pytest.mark.asyncio
async def test_revision_triggers_from_search_evidence():
    """检索证据作反证 → 能触发回改，触发证据 id 落进事件（A2 与 A1 打通）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"counter_evidence_ids": ["SEARCH_01_01"]})
        if c.id == _PRIMARY
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    outcome = await apply_local_revision(
        trace, snapshot, run_id="run-1", extra_sources=_search_registry()
    )

    assert len(outcome.events) == 1
    assert outcome.events[0].triggering_evidence_ids == ["SEARCH_01_01"]
    assert "外媒：降准力度低于预期" in outcome.decisions[0].to_statement


def test_origin_consumption_allows_peripheral_counter_evidence():
    """反证不受地域限制：peripheral 可以反证境内政策候选（反证≠支撑）。"""
    from aistock_agent.agents.workers.review import _validate_origin_consumption

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    # 单独造一条外围证据，只作反证（不碰链节点里已有的 NEWS_001）
    from aistock_agent.schemas.market_trace import SourceRecord

    peripheral = SourceRecord(
        source_id="EXT_001",
        kind="event_evidence",
        provider="reuters",
        title="外媒：降准力度低于预期",
        content="路透称实际降准幅度低于市场预期",
        url="https://example.com/reuters",
        occurred_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
        captured_at=snapshot.captured_at,
        source_level="reporting",
        origin="peripheral",
    )
    snapshot = snapshot.model_copy(
        update={"sources": {**snapshot.sources, "EXT_001": peripheral}}
    )
    candidates = [
        c.model_copy(update={"counter_evidence_ids": ["EXT_001"]})
        if c.id == _PRIMARY
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    _validate_origin_consumption(trace, snapshot)  # 不应抛


def test_origin_consumption_still_blocks_peripheral_support():
    """支撑仍受地域限制（护栏没被放宽）。"""
    from aistock_agent.agents.workers.review import _validate_origin_consumption

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": ["NEWS_001"]})
        if c.id == _PRIMARY
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})
    sources = {
        sid: src.model_copy(update={"origin": "peripheral"}) if sid == "NEWS_001" else src
        for sid, src in snapshot.sources.items()
    }
    snapshot = snapshot.model_copy(update={"sources": sources})

    with pytest.raises(ValueError, match="cannot support"):
        _validate_origin_consumption(trace, snapshot)


# ============================================================================
# 12. 对齐北极星 §1.2「矫正思路」：陈述由 LLM 真改写（不是拼接），但必须落地
# ============================================================================


@pytest.mark.asyncio
async def test_statement_is_llm_drafted_not_mechanically_spliced():
    """回改陈述来自模型对证据的重新表述，而不是「原句+『但…等反证』」的机械拼接。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    drafted = "降准力度不及预期，主因应由政策驱动降为触发因素"
    llm = _FakeLLM(json.dumps({"revised_statement": drafted, "claims": {}}, ensure_ascii=False))

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    assert outcome.decisions[0].to_statement == drafted
    assert "等反证显示该归因需降级为待验证" not in outcome.decisions[0].to_statement


@pytest.mark.asyncio
async def test_ungrounded_statement_falls_back_to_deterministic_version():
    """陈述里出现证据中不存在的数字 → 整条陈述弃用，退回确定性版本（不编数字）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    # 证据里是 0.5 个百分点，模型编成 3 个百分点
    llm = _FakeLLM('{"revised_statement": "央行降准3个百分点，力度超预期", "claims": {}}')

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    statement = outcome.decisions[0].to_statement
    assert "3个百分点" not in statement
    assert "反证" in statement  # 退回确定性版本
    assert outcome.state[0]["statement_status"] == "fallback_ungrounded"


@pytest.mark.asyncio
async def test_grounded_statement_with_evidence_number_is_kept():
    """陈述引用的数字确实在证据里出现 → 保留（合格的"矫正思路"）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    llm = _FakeLLM('{"revised_statement": "实际仅降准0.5个百分点，低于市场预期", "claims": {}}')

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    assert outcome.decisions[0].to_statement == "实际仅降准0.5个百分点，低于市场预期"
    assert outcome.state[0]["statement_status"] == "drafted"


# ============================================================================
# 13. claim 校验：类型化落地（数字/日期）+ 句读截断，不硬砍
# ============================================================================


@pytest.mark.asyncio
async def test_claim_with_ungrounded_number_is_rejected():
    """新 claim 里的数字不在该节点证据里 → 该阶段保留原文（只拒这一条，不连坐）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}
    llm = _FakeLLM(
        _claims_json(
            {
                "trigger": "降准释放长期资金约2.3万亿元",  # 证据里没有 2.3
                "transmission": "银行负债成本下降，信贷投放意愿改善",
            }
        )
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    nodes = {n.stage: n for n in _candidate(outcome.trace).chain.nodes}
    assert nodes["trigger"].claim == original["trigger"]          # 编数字 → 拒
    assert nodes["transmission"].claim == "银行负债成本下降，信贷投放意愿改善"
    assert outcome.state[0]["claims"]["status"] == "partial"
    assert "trigger" in outcome.state[0]["claims"]["rejected"]


@pytest.mark.asyncio
async def test_long_claim_clipped_at_sentence_boundary():
    """超长 claim 在句读处截断（不是腰斩），仍保留可读的完整句子。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    long_text = "降准释放流动性，改善银行负债结构。" * 12  # 240 字，含句号

    llm = _FakeLLM(_claims_json({"trigger": long_text}))
    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    claim = next(n for n in _candidate(outcome.trace).chain.nodes if n.stage == "trigger").claim
    assert len(claim) <= 200
    assert claim.endswith("。")  # 落在句读边界


@pytest.mark.asyncio
async def test_long_claim_without_boundary_keeps_original():
    """没有句读可依 → 保留原文，而不是硬砍一半。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    original = {n.stage: n.claim for n in _candidate(trace).chain.nodes}

    llm = _FakeLLM(_claims_json({"trigger": "长" * 300}))
    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)

    node = next(n for n in _candidate(outcome.trace).chain.nodes if n.stage == "trigger")
    # 不腰斩：原文完整保留，只是被标成"待重推"
    assert node.claim == f"〔待重推〕{original['trigger']}"


# ============================================================================
# 14. 不能用 LLM 时：不能让链条「看着仍然自洽」
# ============================================================================


@pytest.mark.asyncio
async def test_deferred_rewrite_marks_affected_claims():
    """无 LLM / 重写失败 → 受影响阶段打上〔待重推〕，避免报告呈现虚假自洽。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    nodes = [n for n in _candidate(outcome.trace).chain.nodes if n.stage != "observable_result"]
    assert all(n.claim.startswith("〔待重推〕") for n in nodes)
    observable = next(
        n for n in _candidate(outcome.trace).chain.nodes if n.stage == "observable_result"
    )
    assert "〔待重推〕" not in observable.claim  # 冻结事实不加标记
    assert outcome.state[0]["claims"]["status"] == "deferred"


# ============================================================================
# 15. 回滚也要留痕（审计「为什么这条反证没改结论」）
# ============================================================================


@pytest.mark.asyncio
async def test_rollback_is_recorded_in_state():
    """回改被校验打回时，state 里要有一条 rollback 记录（原因 + 候选）。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    candidates = [
        c.model_copy(update={"status": "supported"}) if c.id == "global_risk_liquidity" else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1")

    assert outcome.rollback_count == 1
    rollback_items = [item for item in outcome.state if item.get("rollback")]
    assert rollback_items and rollback_items[0]["rollback"]["candidate"] == _PRIMARY
    assert rollback_items[0]["rollback"]["reason"]


# ============================================================================
# 16. 反证强度分流：只有「推翻性」反证才降级；「限定性」反证保留主因
# ============================================================================


@pytest.mark.asyncio
async def test_qualifying_counter_keeps_supported_primary():
    """2026-07-16 回归：反证只限定主因适用范围时，不得把 supported 主因降成 hypothesis。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    llm = _FakeLLM(
        json.dumps(
            {
                "severity": "qualifies",
                "revised_statement": "降准实际幅度低于市场预期，但政策底仍是主因",
                "claims": {},
            },
            ensure_ascii=False,
        )
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)
    revised = outcome.trace

    primary = _candidate(revised)
    assert primary.status == "supported"          # 主因保留
    assert revised.primary_chain_id == _PRIMARY   # 选链不被回改清空
    assert revised.attribution_status == "confirmed"
    assert revised.confidence == "medium"         # medium/high 只降一档
    assert primary.verdict == "降准实际幅度低于市场预期，但政策底仍是主因"
    assert outcome.state[0]["severity"] == "qualifies"
    review_module.validate_trace_against_snapshot(revised, snapshot)


@pytest.mark.asyncio
async def test_qualifying_counter_with_ungrounded_statement_keeps_primary():
    """限定性反证但模型陈述编了数字：退回确定性限定措辞，仍保留主因。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    llm = _FakeLLM(
        json.dumps(
            {
                "severity": "qualifies",
                "revised_statement": "央行降准3个百分点，力度超预期但仍是主因",
                "claims": {},
            },
            ensure_ascii=False,
        )
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)
    revised = outcome.trace

    primary = _candidate(revised)
    assert primary.status == "supported"
    assert revised.primary_chain_id == _PRIMARY
    assert "3个百分点" not in primary.verdict
    assert outcome.state[0]["severity"] == "qualifies"
    assert outcome.state[0]["statement_status"] == "fallback_ungrounded"


@pytest.mark.asyncio
async def test_missing_severity_defaults_to_refuting_downgrade():
    """旧模型输出没有 severity：保持原行为（按推翻性反证降级），不静默改语义。"""
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter()
    llm = _FakeLLM(
        json.dumps(
            {"revised_statement": "降准力度不及预期，主因应由政策驱动降为触发因素"},
            ensure_ascii=False,
        )
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)
    revised = outcome.trace

    assert _candidate(revised).status == "weak"
    assert revised.primary_chain_id is None
    assert revised.attribution_status == "hypothesis"
    assert outcome.state[0]["severity"] == "refutes"


@pytest.mark.asyncio
async def test_market_fact_counter_cannot_refute_supported_primary():
    """市场事实是现象/观测结果，只能限定主因，不能单独把 supported 主因推翻。

    2026-07-16/12-03 回归：把「纳指收高」「国证2000 走强」这类市场事实当推翻性
    反证，导致正确主因被降成 hypothesis。
    """
    snapshot = _make_valid_snapshot()
    trace = _trace_with_counter(counter=("INDEX_000001_SH",))
    llm = _FakeLLM(
        json.dumps(
            {
                "severity": "refutes",
                "revised_statement": "指数反证显示主因不成立",
                "claims": {},
            },
            ensure_ascii=False,
        )
    )

    outcome = await apply_local_revision(trace, snapshot, run_id="run-1", llm=llm)
    revised = outcome.trace

    assert _candidate(revised).status == "supported"
    assert revised.primary_chain_id == _PRIMARY
    assert revised.attribution_status == "confirmed"
    assert "限定" in _candidate(revised).verdict
    assert llm.calls == 0  # 纯市场事实反证不花 LLM 调用
    assert outcome.state[0]["severity"] == "qualifies"
    assert outcome.state[0]["claims"]["status"] == "skipped_qualifies"
