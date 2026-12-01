"""C11 阶段 3：工具权限硬门禁（policy gate）测试。

spec：``docs/archive/2026-11/specs/2026-11-29-c11-tool-capability-tags-spec.md`` §9。

原则（默认拒绝 / fail-closed）：
- ``AGENT_TOOL_POLICY`` 是「agent × 精确工具名」白名单，不再声明即拒绝；
- 上下文由 ``tool_policy_scope(agent)`` 用 ContextVar 设置，包住 agent 执行入口；
- 拦截点在 ``safe_tool_call`` 统一 wrapper + 动态工具（read_source / wrap_evidence_tool）。

注意：全部用例默认 flag 关闭（零回归）；只在需要时 monkeypatch 打开。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.prebuilt import create_react_agent

from aistock_agent.config import settings
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.tools.base import safe_tool_call

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "aistock_agent"

# 策略表逐字快照（漂移即失败）：工具名必须与 @tool 的 name 完全一致
EXPECTED_POLICY: dict[str, set[str]] = {
    "morning_agent": {"get_cls_news", "get_global_markets", "tavily_finance_search"},
    "midday_agent": {"get_cls_news", "get_global_markets", "tavily_finance_search"},
    "stock_analyst": {
        "get_quote",
        "get_capital_flow",
        "get_profit_forecast",
        "search_cls_news",
        "get_performance_report",
    },
    "event_analyst": {
        "search_cls_news",
        "get_news_fulltext",
        "get_quote",
        "tavily_finance_search",
        "match_industry_by_keywords",
        "get_industry_chain",
    },
    "sector_analyst": {
        "get_capital_flow",
        "get_leader_stocks",
        "get_wind_leaders",
        "predict_sector_trend",
    },
    "alert_news": {"search_cls_news", "tavily_finance_search"},
    "alert_risk": {"get_quote", "get_capital_flow"},
    "alert_graph": {"get_concepts", "get_graph_by_concept"},
    "wind_leader_agent": {"get_wind_leaders"},
    "trend_score_agent": {
        "get_trend_score",
        "get_trend_score_detail",
        "get_trend_top_stocks",
    },
    "review_agent": {
        "tavily_finance_search",
        "search_cls_news",
        "get_cls_news",
        "read_source",
    },
    "prediction_foresight": {
        "get_hot_burst",
        "get_hot_burst_history",
        "get_cls_news",
        "search_cls_news",
        "read_historical_market_traces",
        "get_leader_stocks",
        "tavily_finance_search",
        "get_global_markets",
        "get_quote",
        "get_capital_flow",
        "get_profit_forecast",
    },
    "general_agent": {
        "get_quote",
        "get_performance_report",
        "get_latest_performance_reports",
        "tavily_finance_search",
    },
    "hot_burst_agent": {"get_hot_burst_history"},
    "chat_skill_executor": {
        "get_quote",
        "get_capital_flow",
        "search_cls_news",
        "get_leader_stocks",
        "get_global_markets",
        "tavily_finance_search",
        "match_industry_by_keywords",
    },
}


@pytest.fixture
def gate_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开门禁（默认关，零回归；用例需要时才显式开）。"""
    monkeypatch.setattr(settings, "tool_policy_gate_enabled", True)


# ============================================================================
# 1. 策略表快照
# ============================================================================


def test_agent_tool_policy_matches_expected_snapshot() -> None:
    """策略表逐字等于设计口径（键/值任何漂移都要显式更新两份）。"""
    from aistock_agent.tools.policy import AGENT_TOOL_POLICY

    assert {agent: set(tools) for agent, tools in AGENT_TOOL_POLICY.items()} == (
        EXPECTED_POLICY
    )


# ============================================================================
# 2. 策略里的工具名真实存在
# ============================================================================


def test_policy_tool_names_exist_in_registry() -> None:
    """白名单里的工具名必须能对上真实工具（read_source 是动态工具，单列豁免）。"""
    from aistock_agent.tools.policy import AGENT_TOOL_POLICY
    from aistock_agent.tools.registry import get_all_tools

    real_names = {t.name for t in get_all_tools()}
    missing: dict[str, set[str]] = {}
    for agent, tools in AGENT_TOOL_POLICY.items():
        assert tools, f"{agent} 授权集合不得为空"
        unknown = {name for name in tools if name != "read_source"} - real_names
        if unknown:
            missing[agent] = unknown
    assert not missing, f"策略表引用了不存在的工具: {missing}"


# ============================================================================
# 3. 函数名 → 工具名归一（@tool("name") 重命名的工具必须补别名）
# ============================================================================


def test_function_name_to_tool_name_round_trip() -> None:
    """每个工具的 coroutine 函数名归一后必须等于工具名。

    未来若有人再用 ``@tool("新名字")`` 重命名工具而不补别名，此用例会红。
    """
    from aistock_agent.tools.policy import resolve_tool_name
    from aistock_agent.tools.registry import get_all_tools

    mismatched: list[tuple[str, str]] = []
    for tool_obj in get_all_tools():
        coroutine = tool_obj.coroutine
        if coroutine is None:
            continue
        func_name = getattr(coroutine, "__name__", "")
        if resolve_tool_name(func_name) != tool_obj.name:
            mismatched.append((func_name, tool_obj.name))
    assert not mismatched, f"函数名归一失败（需补别名）: {mismatched}"


def test_resolve_tool_name_aliases_hot_burst_report_history() -> None:
    """hot_burst_tools 里 ``get_hot_burst_report_history`` 用 ``@tool("get_hot_burst_history")``
    重命名；safe_tool_call 看到 Python 函数名，必须归一后才能命中策略表。"""
    from aistock_agent.tools.policy import resolve_tool_name

    assert resolve_tool_name("get_hot_burst_report_history") == "get_hot_burst_history"
    assert resolve_tool_name("get_quote") == "get_quote"


# ============================================================================
# 4. 默认拒绝（flag 开）
# ============================================================================


def test_deny_without_context(gate_on: None) -> None:
    """无上下文（agent=None）→ 一律拒绝（fail-closed）。"""
    from aistock_agent.tools.policy import TOOL_POLICY_DENIED, enforce_tool_policy

    assert enforce_tool_policy("get_quote") == TOOL_POLICY_DENIED


def test_deny_unknown_agent(gate_on: None) -> None:
    """未在策略表声明的 agent → 拒绝。"""
    from aistock_agent.tools.policy import (
        TOOL_POLICY_DENIED,
        enforce_tool_policy,
        tool_policy_scope,
    )

    with tool_policy_scope("undeclared_agent"):
        assert enforce_tool_policy("get_quote") == TOOL_POLICY_DENIED


def test_deny_tool_not_authorized_for_agent(gate_on: None) -> None:
    """已声明 agent 调用未授权工具 → 拒绝。"""
    from aistock_agent.tools.policy import (
        TOOL_POLICY_DENIED,
        enforce_tool_policy,
        tool_policy_scope,
    )

    with tool_policy_scope("morning_agent"):
        assert enforce_tool_policy("get_capital_flow") == TOOL_POLICY_DENIED


def test_allow_authorized_combination(gate_on: None) -> None:
    """授权组合返回 None（放行）。"""
    from aistock_agent.tools.policy import enforce_tool_policy, tool_policy_scope

    with tool_policy_scope("stock_analyst"):
        assert enforce_tool_policy("get_quote") is None


# ============================================================================
# 5. flag 关：零回归
# ============================================================================


def test_gate_default_off() -> None:
    """配置默认必须是关（生产零回归的前提；开启需显式 env）。"""
    from aistock_agent.config import Settings

    assert Settings.model_fields["tool_policy_gate_enabled"].default is False


def test_flag_off_skips_check_even_without_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """flag 关 → 无上下文也返回 None（与改造前行为逐字一致）。"""
    from aistock_agent.tools.policy import enforce_tool_policy

    monkeypatch.setattr(settings, "tool_policy_gate_enabled", False)
    assert enforce_tool_policy("get_quote") is None


# ============================================================================
# 6. safe_tool_call 端到端（deny 时原函数不执行 / allow 时执行）
# ============================================================================

_SPY = {"calls": 0}


@tool
@safe_tool_call
async def _spy_tool(symbol: str) -> str:
    """测试用探针工具（计入调用次数）"""
    _SPY["calls"] += 1
    return f"real:{symbol}"


@pytest.mark.asyncio
async def test_safe_tool_call_deny_does_not_execute(
    gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """错误 agent 下：返回拒绝文本，且原函数一次都没执行。"""
    from aistock_agent.tools.policy import TOOL_POLICY_DENIED, tool_policy_scope

    _SPY["calls"] = 0
    with tool_policy_scope("morning_agent"):
        out = await _spy_tool.ainvoke({"symbol": "600519"})

    assert out == TOOL_POLICY_DENIED
    assert _SPY["calls"] == 0


@pytest.mark.asyncio
async def test_safe_tool_call_allow_executes(
    gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """正确 agent 下：原函数执行并返回真实值。"""
    from aistock_agent.tools import policy

    _SPY["calls"] = 0
    monkeypatch.setitem(
        policy.AGENT_TOOL_POLICY,
        "stock_analyst",
        policy.AGENT_TOOL_POLICY["stock_analyst"] | {"_spy_tool"},
    )
    with policy.tool_policy_scope("stock_analyst"):
        out = await _spy_tool.ainvoke({"symbol": "600519"})

    assert out == "real:600519"
    assert _SPY["calls"] == 1


# ============================================================================
# 7. scope 嵌套 / 复位
# ============================================================================


def test_scope_resets_after_exit() -> None:
    from aistock_agent.tools.policy import _current_agent, tool_policy_scope

    assert _current_agent.get() is None
    with tool_policy_scope("morning_agent"):
        assert _current_agent.get() == "morning_agent"
        with tool_policy_scope("stock_analyst"):
            assert _current_agent.get() == "stock_analyst"
        assert _current_agent.get() == "morning_agent"
    assert _current_agent.get() is None


# ============================================================================
# 8. 上下文穿透（真实 create_react_agent 图）
# ============================================================================


class _ToolCallingFakeLLM(BaseChatModel):
    """按序列返回预置 AIMessage 的假模型（bind_tools 返回 self 以跑真实 ReAct 图）。"""

    responses: list[AIMessage]

    @property
    def _llm_type(self) -> str:
        return "policy-fake-tool-calling"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ToolCallingFakeLLM:  # noqa: ARG002
        return self

    def _generate(
        self,
        messages: Any,  # noqa: ARG002
        stop: Any = None,  # noqa: ARG002
        run_manager: Any = None,  # noqa: ARG002
        **kwargs: Any,  # noqa: ARG002
    ) -> ChatResult:
        message = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return ChatResult(generations=[ChatGeneration(message=message)])


_SEEN_AGENT: list[str | None] = []
_REAL_CALLS = {"n": 0}


@tool
@safe_tool_call
async def _context_probe(payload: str) -> str:
    """上下文穿透探针（记录工具执行时看到的 agent）"""
    _SEEN_AGENT.append(_current_agent_value())
    _REAL_CALLS["n"] += 1
    return f"probe:{payload}"


def _current_agent_value() -> str | None:
    from aistock_agent.tools.policy import _current_agent

    return _current_agent.get()


def _tool_call_sequence(tool_name: str) -> list[AIMessage]:
    return [
        AIMessage(
            content="",
            tool_calls=[{"name": tool_name, "args": {"payload": "x"}, "id": "c1"}],
        ),
        AIMessage(content="最终答复"),
    ]


@pytest.mark.asyncio
async def test_context_var_pierces_real_react_graph_allow(
    gate_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 ReAct 图内，工具能看到 scope 设置的 agent；允许时返回真实值。"""
    from aistock_agent.tools import policy

    _SEEN_AGENT.clear()
    _REAL_CALLS["n"] = 0
    monkeypatch.setitem(
        policy.AGENT_TOOL_POLICY,
        "stock_analyst",
        policy.AGENT_TOOL_POLICY["stock_analyst"] | {"_context_probe"},
    )
    llm = _ToolCallingFakeLLM(responses=_tool_call_sequence("_context_probe"))
    agent = create_react_agent(llm, [_context_probe])

    with policy.tool_policy_scope("stock_analyst"):
        result = await agent.ainvoke({"messages": [HumanMessage(content="查 600519")]})

    assert _SEEN_AGENT == ["stock_analyst"]
    assert _REAL_CALLS["n"] == 1
    contents = [
        str(m.content)
        for m in result["messages"]
        if m.__class__.__name__ == "ToolMessage"
    ]
    assert contents == ["probe:x"]


@pytest.mark.asyncio
async def test_context_var_pierces_real_react_graph_deny(
    gate_on: None,
) -> None:
    """真实 ReAct 图内，未授权工具返回拒绝文本且原函数未执行。"""
    from aistock_agent.tools.policy import TOOL_POLICY_DENIED, tool_policy_scope

    _SEEN_AGENT.clear()
    _REAL_CALLS["n"] = 0
    llm = _ToolCallingFakeLLM(responses=_tool_call_sequence("_context_probe"))
    agent = create_react_agent(llm, [_context_probe])

    with tool_policy_scope("morning_agent"):
        result = await agent.ainvoke({"messages": [HumanMessage(content="查 600519")]})

    assert _REAL_CALLS["n"] == 0
    assert _SEEN_AGENT == []
    contents = [
        str(m.content)
        for m in result["messages"]
        if m.__class__.__name__ == "ToolMessage"
    ]
    assert contents == [TOOL_POLICY_DENIED]


# ============================================================================
# 9. read_source 特例（review 动态工具）
# ============================================================================


class _FakeSnapshot:
    """只需 sources 映射的最小快照替身（build_read_source_tool 只读它）。"""

    def __init__(self) -> None:
        self.sources = {
            "NEWS_001": SourceRecord(
                source_id="NEWS_001",
                kind="event_evidence",
                provider="test",
                title="测试新闻",
                content="正文内容",
                url="https://example.com/a",
                occurred_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
                captured_at=datetime(2026, 7, 17, 15, 30, tzinfo=UTC),
                source_level="reporting",
            )
        }


@pytest.mark.asyncio
async def test_read_source_allowed_for_review_agent(gate_on: None) -> None:
    from aistock_agent.research.on_demand_search import build_read_source_tool
    from aistock_agent.tools.policy import tool_policy_scope

    read_tool = build_read_source_tool(_FakeSnapshot())  # type: ignore[arg-type]
    with tool_policy_scope("review_agent"):
        out = await read_tool.ainvoke({"source_id": "NEWS_001"})

    assert "正文内容" in out


@pytest.mark.asyncio
async def test_read_source_denied_for_wrong_agent(gate_on: None) -> None:
    from aistock_agent.research.on_demand_search import build_read_source_tool
    from aistock_agent.tools.policy import TOOL_POLICY_DENIED, tool_policy_scope

    read_tool = build_read_source_tool(_FakeSnapshot())  # type: ignore[arg-type]
    with tool_policy_scope("morning_agent"):
        out = await read_tool.ainvoke({"source_id": "NEWS_001"})

    assert out == TOOL_POLICY_DENIED


@pytest.mark.asyncio
async def test_wrap_evidence_tool_denied_for_wrong_agent(gate_on: None) -> None:
    """structured_search 分支会绕过底层 safe_tool_call，包装层必须自己查策略。"""
    from aistock_agent.research.on_demand_search import (
        EvidenceLedger,
        SearchBudget,
        wrap_evidence_tool,
    )
    from aistock_agent.tools.policy import TOOL_POLICY_DENIED, tool_policy_scope

    @tool
    async def search_cls_news(symbol: str) -> str:  # noqa: ARG001
        """假搜索工具（不应被执行）"""
        raise AssertionError("被拒绝的工具不得执行")

    wrapped = wrap_evidence_tool(
        search_cls_news,
        EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC)),
        SearchBudget(),
    )
    with tool_policy_scope("morning_agent"):
        out = await wrapped.ainvoke({"symbol": "600519"})

    assert out == TOOL_POLICY_DENIED


# ============================================================================
# 10. 范围守卫：A~E 入口都包了 tool_policy_scope（简单字符串断言）
# ============================================================================

_SCOPE_CASES: list[tuple[str, str]] = [
    ("agents/workers/morning.py", "morning_agent"),
    ("agents/workers/midday.py", "midday_agent"),
    ("agents/workers/stock.py", "stock_analyst"),
    ("agents/workers/event.py", "event_analyst"),
    ("agents/workers/sector.py", "sector_analyst"),
    ("agents/workers/wind_leader.py", "wind_leader_agent"),
    ("agents/workers/trend_score.py", "trend_score_agent"),
    ("agents/general/node.py", "general_agent"),
    ("agents/general/chat.py", "general_agent"),
    ("agents/workers/hot_burst.py", "hot_burst_agent"),
    ("domain/prediction/prediction_service.py", "prediction_foresight"),
    ("agents/workers/review.py", "review_agent"),
    ("graph/nodes/skill_executor.py", "chat_skill_executor"),
]


@pytest.mark.parametrize(("rel_path", "agent"), _SCOPE_CASES, ids=[c[0] for c in _SCOPE_CASES])
def test_entry_file_declares_tool_policy_scope(rel_path: str, agent: str) -> None:
    text = (_SRC_ROOT / rel_path).read_text(encoding="utf-8")
    assert f'tool_policy_scope("{agent}")' in text, f"{rel_path} 缺少 {agent} 的 scope"


def test_alert_sub_agents_map_names_to_scopes() -> None:
    """alert 的三个子 agent 在 _run_sub_agent 内按中文名映射到各自 scope。"""
    text = (_SRC_ROOT / "agents/workers/alert.py").read_text(encoding="utf-8")
    assert "tool_policy_scope" in text
    for name, agent in {
        "资讯情报": "alert_news",
        "盘口风控": "alert_risk",
        "图谱发散": "alert_graph",
    }.items():
        assert f'"{name}": "{agent}"' in text, f"alert 子 agent 映射缺少 {name}→{agent}"


def test_on_demand_search_checks_read_source_policy() -> None:
    text = (_SRC_ROOT / "research/on_demand_search.py").read_text(encoding="utf-8")
    assert 'enforce_tool_policy("read_source")' in text
