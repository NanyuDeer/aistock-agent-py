"""C8 阶段 1：judgment_layer 状态层单写规则测试。

依据：spec ``2026-11-29-c8-state-single-writer-spec.md`` §2.1 / §2.3 / §4 / §5。
北极星 §3.4「单写者」是工程判据（非用户原话），本文件锁定的正是这条判据在
状态层的落地：首写允许，第二次及以后的非授权覆盖必须抛冲突。
"""

from datetime import UTC, datetime

import pytest
from langgraph.graph import END, START, StateGraph

from aistock_agent.memory.state.schema import (
    _REVISION_EVENT_FIELDS,
    _REVISION_EVENT_REQUIRED_FIELDS,
    AgentState,
    judgment_single_writer,
)
from aistock_agent.research.contracts.research import RevisionEvent


def _base_state() -> AgentState:
    """构造 AgentState 必填字段的最小状态（不涉及可选研究字段）。"""
    return {
        "messages": [],
        "session_id": "s_test",
        "user_id": None,
        "favorites": [],
        "intent": None,
        "symbol": None,
        "tag_code": None,
        "analysis_reports": {},
        "final_response": None,
    }


def _compile_single_node_graph(node) -> object:
    """编译一个最小图：START → node → END。"""
    graph: StateGraph = StateGraph(AgentState)
    graph.add_node("writer", node)
    graph.add_edge(START, "writer")
    graph.add_edge("writer", END)
    return graph.compile()


# ---------------------------- reducer 纯函数行为 ----------------------------


def test_first_write_none_returns_new() -> None:
    """existing=None（首写）→ 返回 new。"""
    new = {"data": 1}
    assert judgment_single_writer(None, new) == new


def test_first_write_empty_dict_returns_new() -> None:
    """existing={}（空写）按首写处理 → 返回 new。"""
    new = {"data": 1}
    assert judgment_single_writer({}, new) == new


def test_second_write_raises_conflict() -> None:
    """非授权重复覆盖 → ValueError，消息同时含「单写」和「_revision_event」。"""
    with pytest.raises(ValueError) as exc_info:
        judgment_single_writer({"data": 1}, {"data": 2})
    message = str(exc_info.value)
    assert "单写" in message
    assert "_revision_event" in message


# ------------------------------ 真实图接线验证 ------------------------------


def test_langgraph_single_write_succeeds() -> None:
    """单节点写 judgment_layer → 成功且值正确。"""

    def writer(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 1}}

    compiled = _compile_single_node_graph(writer)
    result = compiled.invoke(_base_state())
    assert result["judgment_layer"] == {"data": 1}


def test_langgraph_second_write_raises_conflict() -> None:
    """两节点连续写 → 第二次写入抛 ValueError（LangGraph 传播 reducer 冲突）。"""

    def first(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 1}}

    def second(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 2}}

    graph: StateGraph = StateGraph(AgentState)
    graph.add_node("first", first)
    graph.add_node("second", second)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    compiled = graph.compile()

    with pytest.raises(ValueError) as exc_info:
        compiled.invoke(_base_state())
    message = str(exc_info.value)
    assert "单写" in message
    assert "_revision_event" in message


def test_langgraph_node_not_writing_judgment_keeps_key_absent() -> None:
    """节点只写其他键、不写 judgment_layer → 输出中不存在该键（NotRequired）。"""

    def writer(state: AgentState) -> dict[str, object]:
        return {"final_response": "done"}

    compiled = _compile_single_node_graph(writer)
    result = compiled.invoke(_base_state())
    assert "judgment_layer" not in result
    assert result["final_response"] == "done"


# --------------------------- 现有图构建不被破坏 ---------------------------


def test_build_graph_still_constructs() -> None:
    """新注解不破坏 build_graph()（只构建，不 compile、不连数据库）。"""
    from aistock_agent.graph.builder import build_graph

    graph = build_graph()
    assert graph is not None


# --------------------------- 阶段 2：受控解锁（A1 凭证） ---------------------------

_FIXED_TIME = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _make_revision_event(revision_id: str) -> RevisionEvent:
    """用 A1 真实契约构造固定时间戳的回改凭证（不读系统时间）。"""
    return RevisionEvent(
        revision_id=revision_id,
        run_id="run_test",
        action="revise",
        target_refs=["judgment_layer:data"],
        triggering_evidence_ids=["ev_1"],
        impacted_hypothesis_refs=["hyp_1:v1"],
        impacted_claim_ids=["claim_1"],
        reason="反证触发回改",
        case_version=1,
        created_at=_FIXED_TIME,
    )


def test_unlock_with_valid_revision_event_merges_and_appends() -> None:
    """合法 RevisionEvent 解锁：覆盖 data，追加规范化 revision，旧记录在前。"""
    old_event = {"event": {"revision_id": "rev_1"}, "decision": None}
    existing = {"data": {"verdict": "old"}, "_revision_events": [old_event]}
    event = _make_revision_event("rev_2")
    new = {
        "data": {"verdict": "new"},
        "_revision_event": event.model_dump(mode="json"),
    }

    merged = judgment_single_writer(existing, new)

    assert merged["data"] == {"verdict": "new"}
    events = merged["_revision_events"]
    assert isinstance(events, list)
    assert len(events) == 2
    assert events[0] == old_event
    assert events[1] == event.model_dump(mode="json")
    assert events[1]["revision_id"] == "rev_2"
    assert "_revision_event" not in merged


def test_repeat_write_without_credential_raises() -> None:
    """existing 非空、new 无 _revision_event → 冲突。"""
    with pytest.raises(ValueError) as exc_info:
        judgment_single_writer({"data": 1}, {"data": 2})
    message = str(exc_info.value)
    assert "单写" in message
    assert "_revision_event" in message


def test_forged_credential_unknown_field_raises() -> None:
    """凭证带未知字段 → 拒绝解锁，消息能识别「不是合法 RevisionEvent」。"""
    forged = _make_revision_event("rev_forged").model_dump(mode="json")
    forged["unexpected"] = "x"
    with pytest.raises(ValueError) as exc_info:
        judgment_single_writer({"data": 1}, {"data": 2, "_revision_event": forged})
    message = str(exc_info.value)
    assert "RevisionEvent" in message
    assert "合法" in message
    assert "unexpected" in message


def test_forged_credential_missing_fields_raises() -> None:
    """凭证缺必填字段 → 拒绝解锁（不是合法 RevisionEvent）。"""
    with pytest.raises(ValueError) as exc_info:
        judgment_single_writer(
            {"data": 1}, {"data": 2, "_revision_event": {"revision_id": "x"}}
        )
    assert "RevisionEvent" in str(exc_info.value)


def test_revision_field_mirror_matches_a1_contract() -> None:
    """状态层镜像的字段集合必须与 A1 RevisionEvent 契约完全一致（防漂移）。"""
    required = {
        name for name, field in RevisionEvent.model_fields.items() if field.is_required()
    }
    assert required == set(_REVISION_EVENT_REQUIRED_FIELDS)
    assert set(RevisionEvent.model_fields) == set(_REVISION_EVENT_FIELDS)


def test_multiple_unlocks_accumulate_in_order() -> None:
    """连续三次回改：_revision_events 长度 3，revision_id 顺序保留。"""
    existing: dict[str, object] = {"data": 0, "_revision_events": []}
    revision_ids = ["rev_1", "rev_2", "rev_3"]
    for step, revision_id in enumerate(revision_ids, start=1):
        event = _make_revision_event(revision_id)
        existing = judgment_single_writer(
            existing,
            {"data": step, "_revision_event": event.model_dump(mode="json")},
        )

    events = existing["_revision_events"]
    assert isinstance(events, list)
    assert len(events) == 3
    assert [item["revision_id"] for item in events] == revision_ids


def test_unlock_without_new_data_keeps_existing_data() -> None:
    """new 只带凭证、不带 data → 解锁后 data 保持旧值（spec 原语义）。"""
    existing = {"data": {"verdict": "keep"}, "_revision_events": []}
    event = _make_revision_event("rev_only")

    merged = judgment_single_writer(
        existing, {"_revision_event": event.model_dump(mode="json")}
    )

    assert merged["data"] == {"verdict": "keep"}
    events = merged["_revision_events"]
    assert isinstance(events, list)
    assert len(events) == 1
    assert events[0]["revision_id"] == "rev_only"


# ------------------------ 阶段 2：真实 LangGraph 图接线 ------------------------


def test_langgraph_first_write_then_unlock_succeeds() -> None:
    """首写 → 带合法凭证解锁 → 图正常完成，data 被覆盖并留痕。"""
    unlocked = _make_revision_event("rev_2").model_dump(mode="json")

    def first(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 1, "_revision_events": []}}

    def second(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 2, "_revision_event": unlocked}}

    graph: StateGraph = StateGraph(AgentState)
    graph.add_node("first", first)
    graph.add_node("second", second)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    compiled = graph.compile()

    result = compiled.invoke(_base_state())
    judgment_layer = result["judgment_layer"]
    assert judgment_layer["data"] == 2
    events = judgment_layer["_revision_events"]
    assert len(events) == 1
    assert events[0]["revision_id"] == "rev_2"


def test_langgraph_write_after_unlock_without_credential_raises() -> None:
    """首写 → 解锁 → 无凭证再写：第三次抛冲突（单写未被解锁永久放开）。"""
    unlocked = _make_revision_event("rev_2").model_dump(mode="json")

    def first(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 1, "_revision_events": []}}

    def second(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 2, "_revision_event": unlocked}}

    def third(state: AgentState) -> dict[str, object]:
        return {"judgment_layer": {"data": 3}}

    graph: StateGraph = StateGraph(AgentState)
    graph.add_node("first", first)
    graph.add_node("second", second)
    graph.add_node("third", third)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", "third")
    graph.add_edge("third", END)
    compiled = graph.compile()

    with pytest.raises(ValueError) as exc_info:
        compiled.invoke(_base_state())
    message = str(exc_info.value)
    assert "单写" in message
    assert "_revision_event" in message
