"""C8 阶段 1：judgment_layer 状态层单写规则测试。

依据：spec ``2026-11-29-c8-state-single-writer-spec.md`` §2.1 / §2.3 / §4 / §5。
北极星 §3.4「单写者」是工程判据（非用户原话），本文件锁定的正是这条判据在
状态层的落地：首写允许，第二次及以后的非授权覆盖必须抛冲突。
"""

import pytest
from langgraph.graph import END, START, StateGraph

from aistock_agent.memory.state.schema import AgentState, judgment_single_writer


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
