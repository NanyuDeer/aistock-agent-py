"""A2 review 按需搜索改造单元测试（spec: 2026-11-28-a2-review-on-demand-search-spec）。

覆盖 spec §4 验收标准：
1. flag 默认 false，关闭时走旧链路（单次 ainvoke）零回归；
2. 证据账本可审计（query / 结果摘要 / 来源 / 时间）+ append-only；
3. 预算内不无限循环（搜索 ≤3、总轮次 ≤6、同 query 去重、截断）；
4. 时间边界：晚于 as_of 的搜索结果不入账；
5. 循环结束后由「汇总裁决」产出完整 MarketTraceResult（schema 不变）。

测试对象：
- ``aistock_agent.research.on_demand_search``：账本 / 预算 / 工具包装 / 研究循环
- ``aistock_agent.agents.workers.review._generate_trace_entry``：两入口共用的接入点
"""

import json
from datetime import UTC, datetime

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.errors import GraphRecursionError

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.on_demand_search import (
    ENTRY_TEXT_CHARS,
    MAX_ITEMS_PER_SEARCH,
    EvidenceLedger,
    SearchBudget,
    SearchItem,
    WrapUpNudgeMiddleware,
    extract_published_date,
    run_research_loop,
    wrap_evidence_tool,
)
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

# 快照冻结时刻（上海 2026-07-17 23:30）——时间边界判据 as_of
_AS_OF = datetime(2026, 7, 17, 15, 30, tzinfo=UTC)
# 收盘时刻（上海 2026-07-17 15:00）——用于证明「同一天内、收盘后」也能被剔除
_AS_OF_CLOSE = datetime(2026, 7, 17, 7, 0, tzinfo=UTC)


def _tavily_text(*items: tuple[str, str, str]) -> str:
    """构造 tavily_finance_search 的返回文本（title 含日期 / url）。"""
    blocks = []
    for title, content, url in items:
        blocks.append(f"- {title}\n  {content}...\n  来源: {url}")
    return "\n".join(blocks)


def _entry_text(date_str: str, *, title: str = "降准落地") -> tuple[str, str, str]:
    return (f"{title}（{date_str}）", f"{title} 的正文摘要", "https://example.com/a")


# ============================================================================
# 1. feature flag 默认值（零回归前提）
# ============================================================================


def test_review_on_demand_search_defaults_false():
    """flag 默认 false：默认部署走旧单次链路，不触发任何搜索。"""
    assert settings.review_on_demand_search is False


# ============================================================================
# 2. 证据账本：append-only / 去重 / 时间边界 / 截断 / 序列化
# ============================================================================


def test_ledger_is_append_only():
    """账本只追加：后一次检索不修改前一条记录。"""
    ledger = EvidenceLedger(_AS_OF)

    first = ledger.record(
        query="降准", tool="tavily_finance_search", raw_text=_tavily_text(_entry_text("2026-07-17"))
    )
    snapshot_of_first = first.to_dict()
    second = ledger.record(
        query="半导体",
        tool="tavily_finance_search",
        raw_text=_tavily_text(_entry_text("2026-07-17")),
    )

    assert [e.seq for e in ledger.entries] == [1, 2]
    assert ledger.entries[0].to_dict() == snapshot_of_first
    assert second.seq == 2


def test_ledger_records_auditable_fields():
    """每条含 query / 结果摘要 / 来源 / 时间（acceptance 2）。"""
    ledger = EvidenceLedger(_AS_OF)
    entry = ledger.record(
        query="央行降准",
        tool="tavily_finance_search",
        raw_text=_tavily_text(_entry_text("2026-07-16", title="央行宣布降准0.5pct")),
    )

    assert entry.query == "央行降准"
    assert entry.tool == "tavily_finance_search"
    assert "降准" in entry.summary
    assert entry.sources and entry.sources[0]["url"] == "https://example.com/a"
    assert entry.published_at is not None
    assert entry.searched_at.tzinfo is not None


def test_ledger_dedupes_normalized_query():
    """同 query（忽略空白/大小写）视为已检索。"""
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="央行  降准",
        tool="tavily_finance_search",
        raw_text=_tavily_text(_entry_text("2026-07-17")),
    )

    assert ledger.find("央行 降准") is not None
    assert ledger.find("  央行 降准  ") is not None
    assert ledger.find("央行加息") is None


def test_ledger_excludes_future_dated_results():
    """时间边界：晚于 as_of 的搜索结果不入账（acceptance 4）。"""
    ledger = EvidenceLedger(_AS_OF)
    raw = _tavily_text(
        _entry_text("2026-07-16", title="前一日已发布新闻"),
        _entry_text("2026-07-20", title="收盘后才出现的新闻"),
    )

    entry = ledger.record(query="降准", tool="tavily_finance_search", raw_text=raw)

    assert entry.excluded_future == 1
    assert entry.sources and all("收盘后" not in s["title"] for s in entry.sources)
    assert "收盘后才出现" not in entry.summary


def test_ledger_date_only_uses_end_of_day():
    """只标到「天」→ 按当日 23:59:59 取 knowledge time（不假装当天 00:00 就有）。

    as_of = 2026-07-17 23:30（上海）：
    - 7-17 的纯日期结果 → 23:59:59 > as_of → 剔除（无法证明早于 as_of）
    - 7-16 的纯日期结果 → 23:59:59 < as_of → 入账，且时间记为 7-16 23:59
    """
    ledger = EvidenceLedger(_AS_OF)
    raw = _tavily_text(
        _entry_text("2026-07-16", title="前一日新闻"),
        _entry_text("2026-07-17", title="同一天但只标日期"),
    )

    entry = ledger.record(query="降准", tool="tavily_finance_search", raw_text=raw)

    assert [s["title"] for s in entry.sources] == ["前一日新闻（2026-07-16）"]
    assert entry.excluded_future == 1
    assert entry.published_at is not None and entry.published_at.date().isoformat() == "2026-07-16"
    assert "23:59" in entry.summary


def test_ledger_excludes_undated_results_strict_pit():
    """严格 PIT：没有可识别发布时间的结果一律不入账（无法证明 as_of 前存在）。"""
    ledger = EvidenceLedger(_AS_OF)
    raw = _tavily_text(
        _entry_text("2026-07-16", title="有日期的新闻"),
        ("无日期转载页", "正文也没有写日期", "https://example.com/undated"),
    )

    entry = ledger.record(query="降准", tool="tavily_finance_search", raw_text=raw)

    assert entry.excluded_undated == 1
    assert [s["title"] for s in entry.sources] == ["有日期的新闻（2026-07-16）"[:120]]
    assert "无日期转载页" not in entry.summary


def test_ledger_excludes_same_day_after_close_by_timestamp():
    """精确到时刻：同一天、但在 as_of（收盘 15:00）之后发布的结果也要剔除。"""
    ledger = EvidenceLedger(_AS_OF_CLOSE)
    raw = _tavily_text(
        ("盘前新闻", "发布于 2026-07-17 09:30 的消息", "https://example.com/pre"),
        ("收盘后新闻", "发布于 2026-07-17 21:00 的消息", "https://example.com/post"),
    )

    entry = ledger.record(query="降准", tool="tavily_finance_search", raw_text=raw)

    assert [s["url"] for s in entry.sources] == ["https://example.com/pre"]
    assert entry.excluded_future == 1


def test_ledger_truncates_items_and_text():
    """截断：单次检索入账条数与文本长度都有上限。"""
    ledger = EvidenceLedger(_AS_OF)
    many = [_entry_text("2026-07-16", title=f"新闻{i}" + "长" * 400) for i in range(10)]

    entry = ledger.record(query="宏观", tool="tavily_finance_search", raw_text=_tavily_text(*many))

    assert len(entry.sources) == MAX_ITEMS_PER_SEARCH
    assert len(entry.summary) <= ENTRY_TEXT_CHARS


def test_ledger_state_is_json_serializable():
    """账本可写入 AgentState（JSON 可序列化、append-only 顺序保留）。"""
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="降准", tool="tavily_finance_search", raw_text=_tavily_text(_entry_text("2026-07-16"))
    )

    state = ledger.to_state()

    assert isinstance(state, list) and len(state) == 1
    assert json.loads(json.dumps(state, ensure_ascii=False))[0]["query"] == "降准"
    # 纯日期结果按上海当日 00:00 入账，序列化为带时区 ISO（时刻可复核）
    assert state[0]["published_at"].startswith("2026-07-16T23:59")  # 只到天 → 当日结束
    assert state[0]["excluded_undated"] == 0


def test_extract_published_date_handles_formats():
    """日期抽取支持 ISO / 中文 / 斜杠格式；无日期返回 None。"""
    assert extract_published_date("2026-07-17 央行降准") == datetime(2026, 7, 17).date()
    assert extract_published_date("2026年7月17日 央行降准") == datetime(2026, 7, 17).date()
    assert extract_published_date("2026/07/17 央行降准") == datetime(2026, 7, 17).date()
    assert extract_published_date("央行降准但没写日期") is None


# ============================================================================
# 3. 预算：搜索 ≤3 / 同 query 去重 / 耗尽提示
# ============================================================================


def _make_search_tool(calls: list[str]):
    @tool
    async def fake_finance_search(query: str) -> str:
        """假财务搜索（测试桩）"""
        calls.append(query)
        return _tavily_text(_entry_text("2026-07-16", title=f"{query} 的检索结果"))

    return fake_finance_search


@pytest.mark.asyncio
async def test_wrapped_tool_records_ledger_and_returns_summary():
    """包装后的工具：调用真实工具 → 入账 → 只把入账摘要交回给模型。"""
    calls: list[str] = []
    ledger = EvidenceLedger(_AS_OF)
    budget = SearchBudget()
    wrapped = wrap_evidence_tool(_make_search_tool(calls), ledger, budget)

    out = await wrapped.ainvoke({"query": "央行降准"})

    assert calls == ["央行降准"]
    assert budget.searches == 1
    assert len(ledger.entries) == 1
    assert out == ledger.entries[0].summary


@pytest.mark.asyncio
async def test_wrapped_tool_stops_after_budget():
    """搜索 ≤3：第 4 次不再调用底层工具，返回预算耗尽提示。"""
    calls: list[str] = []
    ledger = EvidenceLedger(_AS_OF)
    budget = SearchBudget()
    wrapped = wrap_evidence_tool(_make_search_tool(calls), ledger, budget)

    for i in range(5):
        await wrapped.ainvoke({"query": f"关键词{i}"})

    assert len(calls) == SearchBudget().max_searches == 3
    assert len(ledger.entries) == 3


@pytest.mark.asyncio
async def test_wrapped_tool_returns_error_text_instead_of_raising():
    """检索通道整体失败时返回可读错误文本，不抛异常炸掉整轮研究。

    2026-11-30 生产事故：Tavily PIT 请求 400 → 工具抛 RuntimeError →
    ``agent.astream`` 整体失败 → 研究阶段被标记 failed 并降级 baseline，
    已花掉的 ~12 万 token 全部白费。工具层失败必须能被模型看见并继续。
    """
    ledger = EvidenceLedger(_AS_OF)
    budget = SearchBudget()

    @tool
    async def broken_search(query: str) -> str:
        """必然失败的检索（测试桩）"""
        raise RuntimeError("all search providers failed: [('tavily', 'HTTPError')]")

    wrapped = wrap_evidence_tool(broken_search, ledger, budget)

    out = await wrapped.ainvoke({"query": "央行降准"})

    assert "检索失败" in out
    assert "HTTPError" in out
    assert not ledger.entries
    # 失败也算消耗一次预算：否则 provider 全挂时模型可无限重试
    assert budget.searches == 1


@pytest.mark.asyncio
async def test_wrapped_tool_dedupes_same_query():
    """同 query 不重复搜：第二次直接复用前次结果，不再消耗预算。"""
    calls: list[str] = []
    ledger = EvidenceLedger(_AS_OF)
    budget = SearchBudget()
    wrapped = wrap_evidence_tool(_make_search_tool(calls), ledger, budget)

    first = await wrapped.ainvoke({"query": "央行降准"})
    second = await wrapped.ainvoke({"query": "央行降准"})

    assert calls == ["央行降准"]
    assert budget.searches == 1
    assert "重复" in second and first in second


@pytest.mark.asyncio
async def test_wrapped_tool_uses_structured_search_with_exact_timestamps():
    """结构化检索（Tavily 带 published_at）：按时刻精确剔除，不靠猜文本。

    同一天、同一日期串，只有「收盘后发布」那条被剔除——这正是日粒度
    （end_date=YYYY-MM-DD）做不到、必须靠 published_at 精确判定的场景。
    """
    calls: list[str] = []
    ledger = EvidenceLedger(_AS_OF_CLOSE)
    budget = SearchBudget()
    seen: list[str] = []

    async def fake_structured(query: str) -> dict[str, object]:
        seen.append(query)
        return {
            "results": [
                {
                    "title": "盘前降准落地",
                    "content": "降准 0.5 个百分点",
                    "url": "https://example.com/pre",
                    "published_at": datetime(2026, 7, 17, 6, 0, tzinfo=UTC),  # 上海 14:00
                },
                {
                    "title": "收盘后追加解读",
                    "content": "券商夜间解读",
                    "url": "https://example.com/post",
                    "published_at": datetime(2026, 7, 17, 13, 0, tzinfo=UTC),  # 上海 21:00
                },
                {
                    "title": "无日期转载",
                    "content": "转载页",
                    "url": "https://example.com/undated",
                    "published_at": None,
                },
            ]
        }

    wrapped = wrap_evidence_tool(
        _make_search_tool(calls), ledger, budget, structured_search=fake_structured
    )
    out = await wrapped.ainvoke({"query": "央行降准"})

    assert seen == ["央行降准"]  # 走结构化通道，不调底层文本工具
    assert calls == []
    entry = ledger.entries[0]
    assert [s["url"] for s in entry.sources] == ["https://example.com/pre"]
    assert entry.excluded_future == 1
    assert entry.excluded_undated == 1
    assert "收盘后追加解读" not in out
    assert "2026-07-17" in out  # 入账文本带发布时间，供裁决与审计


def test_cls_news_time_prefix_is_parsed():
    """财联社格式 `- [YYYY-MM-DD HH:MM:SS]` 是本仓库自有契约，按它精确判时间。"""
    ledger = EvidenceLedger(_AS_OF)
    raw = (
        "- [2026-07-17 14:05:00] 央行宣布降准\n  降准 0.5 个百分点...\n"
        "- [2026-07-18 09:00:00] 次日快讯\n  次日内容..."
    )

    entry = ledger.record(query="降准", tool="search_cls_news", raw_text=raw)

    assert [s["title"] for s in entry.sources] == ["央行宣布降准"]
    assert entry.excluded_future == 1


# ============================================================================
# 4. 研究循环：create_agent + 软提示 + 硬终止
# ============================================================================


class _FakeAgent:
    """模拟 create_agent 的返回值（astream 逐步产出 values 快照）。"""

    def __init__(self, snapshots: list[dict], error: Exception | None = None) -> None:
        self._snapshots = snapshots
        self._error = error
        self.config: dict | None = None

    async def astream(self, inputs, config=None, stream_mode=None):  # noqa: ARG002
        self.config = config
        for item in self._snapshots:
            yield item
        if self._error is not None:
            raise self._error


@pytest.mark.asyncio
async def test_run_research_loop_uses_recursion_limit_for_rounds(monkeypatch):
    """recursion_limit 仍作最后保险：2*max_rounds+1。"""
    agent = _FakeAgent([{"messages": [HumanMessage(content="q"), AIMessage(content="研究小结")]}])
    monkeypatch.setattr("langchain.agents.create_agent", lambda *a, **kw: agent)  # noqa: ARG005

    memo, ledger = await run_research_loop(
        object(),
        tools=[],
        system_prompt="s",
        human_content="h",
        as_of=_AS_OF,
    )

    assert memo == "研究小结"
    assert ledger.entries == ()
    assert agent.config == {"recursion_limit": SearchBudget().recursion_limit}


@pytest.mark.asyncio
async def test_run_research_loop_degrades_on_recursion_limit(monkeypatch):
    """最后保险（GraphRecursionError）不抛：保留最后一段研究产出交给汇总裁决。"""
    agent = _FakeAgent(
        [{"messages": [AIMessage(content="阶段性小结")]}],
        error=GraphRecursionError("recursion limit reached"),
    )
    monkeypatch.setattr("langchain.agents.create_agent", lambda *a, **kw: agent)  # noqa: ARG005

    memo, _ = await run_research_loop(
        object(), tools=[], system_prompt="s", human_content="h", as_of=_AS_OF
    )

    assert memo == "阶段性小结"


def test_wrap_up_nudge_injects_once_when_rounds_near_limit():
    """软提示：临近轮次上限时注入一次「请收尾」，且只注入一次（幂等）。"""
    nudge = WrapUpNudgeMiddleware(after_rounds=2)
    state = {
        "messages": [
            HumanMessage(content="快照"),
            AIMessage(content=""),
            HumanMessage(content="工具结果"),
            AIMessage(content=""),
        ]
    }

    first = nudge.before_model(state, None)  # type: ignore[arg-type]
    assert first is not None
    text = str(first["messages"][0].content)
    assert "研究小结" in text and "不要" in text

    # 已经提示过 → 不再重复注入
    state["messages"] = [*state["messages"], *first["messages"]]
    assert nudge.before_model(state, None) is None  # type: ignore[arg-type]

    # 轮次未到 → 不注入
    early = {"messages": [HumanMessage(content="快照"), AIMessage(content="")]}
    assert WrapUpNudgeMiddleware(after_rounds=5).before_model(early, None) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_run_research_loop_wires_model_call_limit(monkeypatch):
    """硬终止：create_agent 挂上 ModelCallLimitMiddleware(run_limit=max_rounds, end)。"""
    captured: dict[str, object] = {}
    agent = _FakeAgent([{"messages": [AIMessage(content="小结")]}])

    def fake_create_agent(*args: object, **kwargs: object) -> _FakeAgent:
        captured.update(kwargs)
        return agent

    monkeypatch.setattr("langchain.agents.create_agent", fake_create_agent)

    await run_research_loop(object(), tools=[], system_prompt="s", human_content="h", as_of=_AS_OF)

    middleware = captured["middleware"]
    kinds = [type(m).__name__ for m in middleware]  # type: ignore[union-attr]
    assert "WrapUpNudgeMiddleware" in kinds
    assert "ModelCallLimitMiddleware" in kinds
    limit = next(m for m in middleware if type(m).__name__ == "ModelCallLimitMiddleware")  # type: ignore[union-attr]
    assert limit.run_limit == SearchBudget().max_rounds


@pytest.mark.asyncio
async def test_run_research_loop_falls_back_to_extra_memo_call(monkeypatch):
    """被硬终止切断（最后一条是限流提示）时，补一次无工具调用把小结要回来。"""
    agent = _FakeAgent(
        [
            {
                "messages": [
                    HumanMessage(content="快照"),
                    AIMessage(content="Model call limits exceeded: run limit (6/6)"),
                ]
            }
        ]
    )
    monkeypatch.setattr("langchain.agents.create_agent", lambda *a, **kw: agent)  # noqa: ARG005

    async def fake_fallback(llm, ledger):  # noqa: ARG001
        return "兜底小结"

    monkeypatch.setattr("aistock_agent.research.on_demand_search._fallback_memo", fake_fallback)

    memo, _ = await run_research_loop(
        object(), tools=[], system_prompt="s", human_content="h", as_of=_AS_OF
    )

    assert memo == "兜底小结"


class _ToolCallingFakeLLM(GenericFakeChatModel):
    """预设消息驱动的假模型：第一轮发 tool_call，第二轮给研究小结。

    ``GenericFakeChatModel.bind_tools`` 默认 raise，这里返回 self（工具调用由预设
    消息驱动），以便在真实 ``create_react_agent`` 图里跑通「模型 → 包装工具 → 入账」。
    """

    def bind_tools(self, tools, **kwargs):  # noqa: ARG002
        return self


@pytest.mark.asyncio
async def test_run_research_loop_runs_real_react_graph():
    """端到端（真实 create_agent 图）：包装工具被调用、结果入账、小结回传。

    这条用例防的是「包装后的 StructuredTool 在 LangGraph 里根本跑不起来」这类
    只在真实图执行时才暴露的问题（单测都打桩 create_agent 是看不到的）。
    """
    calls: list[str] = []
    tool_obj = _make_search_tool(calls)
    llm = _ToolCallingFakeLLM(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": tool_obj.name,
                            "args": {"query": "央行降准"},
                            "id": "call_1",
                        }
                    ],
                ),
                AIMessage(content="研究小结：降准已被检索确认。"),
            ]
        )
    )

    memo, ledger = await run_research_loop(
        llm, tools=[tool_obj], system_prompt="你是分析师", human_content="快照", as_of=_AS_OF
    )

    assert calls == ["央行降准"]
    assert [e.query for e in ledger.entries] == ["央行降准"]
    assert "降准已被检索确认" in memo


class _AlwaysToolCallLLM(BaseChatModel):
    """永远要工具的模型（模拟停不下来的 ReAct），记录是否看到收尾提示。"""

    seen_nudge: list[bool] = []

    @property
    def _llm_type(self) -> str:
        return "always-tool"

    def bind_tools(self, tools, **kwargs):  # noqa: ARG002
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # noqa: ARG002
        _AlwaysToolCallLLM.seen_nudge.append(
            any(
                isinstance(m, HumanMessage) and "【预算提示·收尾】" in str(m.content)
                for m in messages
            )
        )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "fake_finance_search",
                                "args": {"query": f"q{len(messages)}"},
                                "id": f"c{len(messages)}",
                            }
                        ],
                    )
                )
            ]
        )


@pytest.mark.asyncio
async def test_stop_contract_nudge_then_hard_stop_in_real_graph():
    """停止契约（真实图）：软提示进模型 → 硬终止正常结束（不抛异常）→ 兜底要小结。"""
    _AlwaysToolCallLLM.seen_nudge = []
    calls: list[str] = []
    tool_obj = _make_search_tool(calls)

    memo, ledger = await run_research_loop(
        _AlwaysToolCallLLM(),
        tools=[tool_obj],
        system_prompt="你是分析师",
        human_content="快照",
        as_of=_AS_OF,
        # 缩小预算：搜 1 次、最多 3 轮，便于在一次测试里跑完「提示 → 切断」
        budget=SearchBudget(max_searches=1, max_rounds=3),
    )

    assert any(_AlwaysToolCallLLM.seen_nudge)  # 循环内模型确实看到了收尾提示
    # 3 轮循环 + 1 次兜底调用：证明不是被 recursion_limit 提前掐断的
    assert len(_AlwaysToolCallLLM.seen_nudge) == 4
    assert len(calls) == 1  # 搜索预算生效
    assert len(ledger.entries) == 1
    assert memo == ""  # 模型没写文字 → 兜底调用也拿不到（假模型）


# ============================================================================
# 5. review 接入：flag 分支（旧链路 / 汇总裁决 / 降级）
# ============================================================================


@pytest.mark.asyncio
async def test_generate_trace_entry_flag_off_is_single_shot(monkeypatch):
    """flag 关：消息仅 系统提示 + 快照（旧链路），不触发研究循环。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    captured: dict[str, object] = {}

    async def fake_validated(llm, messages, snap, **kwargs):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["extra_sources"] = kwargs.get("extra_sources")
        return trace

    async def boom(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("flag 关闭时不得触发按需搜索")

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)
    monkeypatch.setattr(review_module, "_run_review_research", boom)

    out_trace, ledger_state = await review_module._generate_trace_entry(object(), snapshot)

    assert out_trace is trace
    assert ledger_state is None
    messages = captured["messages"]
    assert isinstance(messages, list) and len(messages) == 2
    assert isinstance(messages[0], SystemMessage) and isinstance(messages[1], HumanMessage)


@pytest.mark.asyncio
async def test_generate_trace_entry_flag_on_synthesizes_with_research_memo(monkeypatch):
    """flag 开且有检索记录：汇总裁决节点带研究小结 + 账本再次生成完整 JSON。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="央行降准",
        tool="tavily_finance_search",
        raw_text=_tavily_text(_entry_text("2026-07-16", title="央行宣布降准0.5pct")),
    )
    captured: dict[str, object] = {}

    async def fake_research(llm, snap):  # noqa: ARG001
        return "研究小结：降准已被检索确认。", ledger

    async def fake_validated(llm, messages, snap, **kwargs):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["extra_sources"] = kwargs.get("extra_sources")
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)

    out_trace, out_ledger = await review_module._generate_trace_entry(object(), snapshot)

    assert out_trace is trace
    assert out_ledger is ledger
    messages = captured["messages"]
    assert len(messages) == 3
    memo_message = str(messages[-1].content)
    assert "研究小结：降准已被检索确认。" in memo_message
    assert "央行降准" in memo_message  # 账本 query 进入裁决输入
    assert "evidence_id" in memo_message  # 明确禁止把检索结果当 source_id


@pytest.mark.asyncio
async def test_generate_trace_entry_flag_on_without_search_falls_back(monkeypatch):
    """flag 开但本轮没发生检索：等价旧链路（省一次无收益的合成调用）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    captured: dict[str, object] = {}

    async def fake_research(llm, snap):  # noqa: ARG001
        return "没搜到东西", EvidenceLedger(_AS_OF)

    async def fake_validated(llm, messages, snap, **kwargs):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["extra_sources"] = kwargs.get("extra_sources")
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)

    out_trace, ledger_state = await review_module._generate_trace_entry(object(), snapshot)

    assert out_trace is trace
    assert ledger_state is None
    assert len(captured["messages"]) == 2


@pytest.mark.asyncio
async def test_generate_trace_entry_research_failure_falls_back(monkeypatch):
    """研究循环异常不得拖垮整份报告：降级回旧链路。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    async def broken_research(llm, snap):  # noqa: ARG001
        raise RuntimeError("search provider down")

    async def fake_validated(llm, messages, snap):  # noqa: ARG001
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(review_module, "_run_review_research", broken_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)

    out_trace, ledger_state = await review_module._generate_trace_entry(object(), snapshot)

    assert out_trace is trace
    assert ledger_state is None


# ============================================================================
# 6. run() 回传证据账本（AgentState.evidence_ledger）
# ============================================================================


@pytest.mark.asyncio
async def test_run_returns_evidence_ledger_in_state(monkeypatch):
    """run() 把本次 run 的证据账本回传给 AgentState（可审计）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="央行降准",
        tool="tavily_finance_search",
        raw_text=_tavily_text(_entry_text("2026-07-16", title="降准确认")),
    )

    async def fake_cached(report_date):  # noqa: ARG001
        return None

    async def fake_build(report_date):  # noqa: ARG001
        return snapshot

    async def fake_entry(llm, snap):  # noqa: ARG001
        return trace, ledger

    async def fake_scene(t, report_date):  # noqa: ARG001
        return None

    async def fake_set_cached(report_date, artifact):  # noqa: ARG001
        return True

    monkeypatch.setattr(review_module, "get_cached_review", fake_cached)
    monkeypatch.setattr(review_module, "build_market_trace_snapshot", fake_build)
    monkeypatch.setattr(review_module, "archive_market_trace_snapshot", lambda s: None)  # noqa: ARG005
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(review_module, "_generate_trace_entry", fake_entry)
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", fake_scene)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(review_module, "set_cached_review", fake_set_cached)

    result = await review_module.run({"report_date": "2026-07-17", "trigger_source": "user"})

    assert result["evidence_ledger"] == ledger.to_state()
    assert "## 归因结论" in result["final_response"]


@pytest.mark.asyncio
async def test_run_review_research_wires_structured_channels(monkeypatch):
    """研究阶段三个检索工具都走结构化通道（时间在源头归一，不解析文本）。"""
    snapshot = _make_valid_snapshot()
    captured: dict[str, object] = {}
    tavily_call: dict[str, object] = {}

    async def fake_search_finance_news(
        query: str,
        *,
        end_date: str | None = None,
        filter_by_published_date: bool = False,
        scope: str | None = None,
    ) -> dict[str, object]:
        tavily_call.update(
            query=query, end_date=end_date, filter_by_published_date=filter_by_published_date
        )
        return {"results": []}

    async def fake_loop(llm, *, tools, system_prompt, human_content, as_of, budget=None, **_kwargs):  # noqa: ARG001
        captured["structured"] = _kwargs.get("structured_searches") or {}
        captured["as_of"] = as_of
        captured["budget"] = budget
        return "", EvidenceLedger(as_of)

    # 先打桩再调用：_run_review_research 内部是函数内 import，闭包会绑定当时对象
    monkeypatch.setattr(
        "aistock_agent.tools.search_tools.search_finance_news", fake_search_finance_news
    )
    monkeypatch.setattr(review_module, "run_research_loop", fake_loop)

    await review_module._run_review_research(object(), snapshot)

    budget = captured["budget"]
    assert isinstance(budget, SearchBudget)
    assert budget.max_rounds == 6  # 3 搜索 + 2 轮批量读 + 1 小结

    structured = captured["structured"]
    assert set(structured) == {"tavily_finance_search", "search_cls_news", "get_cls_news"}  # type: ignore[arg-type]

    await structured["tavily_finance_search"](query="央行降准")  # type: ignore[index]
    assert tavily_call == {
        "query": "央行降准",
        "end_date": "2026-07-17",
        "filter_by_published_date": True,
    }


# ============================================================================
# 7. 检索证据登记表（Citation Attribution）：可引用 + 只认登记过的 ID
# ============================================================================


def _ledger_with(items: list[tuple[str, str]]) -> EvidenceLedger:
    """构造带入账证据的账本：items = [(title, content), ...]（时间用前一日，保证早于 as_of）。"""
    ledger = EvidenceLedger(_AS_OF)
    for title, content in items:
        ledger.record(
            query=f"q-{title}",
            tool="tavily_finance_search",
            items=[
                SearchItem(
                    title=title,
                    content=content,
                    url=f"https://example.com/{len(title)}",
                    published_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
                )
            ],
        )
    return ledger


def test_source_records_have_stable_ids_and_pit_origin():
    """登记表：ID 稳定可回放；origin 复用 event_origin 单一真源且失败关闭。"""
    ledger = _ledger_with(
        [
            ("央行降准落地", "人民银行宣布降准 0.5 个百分点"),  # 境内强标记 → domestic
            ("美联储暗示降息", "美联储官员讲话，纳指上涨"),  # 海外宏观 → peripheral
        ]
    )

    records = ledger.to_source_records()

    assert list(records) == ["SEARCH_01_01", "SEARCH_02_01"]
    assert records["SEARCH_01_01"].origin == "domestic"  # type: ignore[union-attr]
    assert records["SEARCH_02_01"].origin == "peripheral"  # type: ignore[union-attr]
    assert records["SEARCH_01_01"].kind == "event_evidence"  # type: ignore[union-attr,attr-defined]
    assert records["SEARCH_01_01"].provider == "search:tavily_finance_search"  # type: ignore[union-attr,attr-defined]


def test_prompt_registry_marks_origin_per_source():
    """登记表必须逐条标出境内/外围：否则模型看不到 origin，无法遵守地域约束。"""
    ledger = _ledger_with(
        [
            ("央行降准落地", "人民银行宣布降准 0.5 个百分点"),  # domestic
            ("美联储暗示降息", "美联储官员讲话，纳指上涨"),  # peripheral
        ]
    )

    registry = ledger.to_prompt_registry()

    assert "SEARCH_01_01｜境内" in registry
    assert "SEARCH_02_01｜外围" in registry


def test_validate_accepts_registered_search_source():
    """引用了登记表里的 SEARCH_* → 校验通过（不再视为「臆造 source_id」）。"""
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    snapshot = _make_valid_snapshot()
    ledger = _ledger_with([("全球风险事件", "隔夜美股大跌，VIX 飙升")])
    registry = ledger.to_source_records()
    source_id = next(iter(registry))

    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": [*c.supporting_evidence_ids, source_id]})
        if c.id == "global_risk_liquidity"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    # 有登记表 → 通过
    validate_trace_against_snapshot(trace, snapshot, extra_sources=registry)

    # 无登记表 → 同一份 trace 被判「未知来源」（证明登记表是唯一放行依据）
    with pytest.raises(ValueError, match="unknown source_id"):
        validate_trace_against_snapshot(trace, snapshot)


def test_peripheral_search_source_cannot_support_domestic_policy():
    """登记表里的外围证据仍受地域约束：不能支撑境内政策候选。"""
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    snapshot = _make_valid_snapshot()
    ledger = _ledger_with([("外媒解读", "美联储降息，纳指上涨")])  # peripheral
    registry = ledger.to_source_records()
    source_id = next(iter(registry))

    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": [*c.supporting_evidence_ids, source_id]})
        if c.id == "domestic_macro_policy"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    with pytest.raises(ValueError, match="cannot support"):
        validate_trace_against_snapshot(trace, snapshot, extra_sources=registry)


def test_render_resolves_search_source_in_evidence_list():
    """渲染的证据清单能解析 SEARCH_*（引用了却显示不出来 = 引用装饰品）。"""
    snapshot = _make_valid_snapshot()
    ledger = _ledger_with([("全球风险事件", "隔夜美股大跌")])
    registry = ledger.to_source_records()
    source_id = next(iter(registry))

    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": [*c.supporting_evidence_ids, source_id]})
        if c.id == "global_risk_liquidity"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})

    markdown = review_module.render_market_trace_markdown(trace, snapshot, extra_sources=registry)

    assert f"[{source_id}]" in markdown
    assert "全球风险事件" in markdown


@pytest.mark.asyncio
async def test_cache_hit_keeps_resolvable_search_sources(monkeypatch):
    """缓存命中路径必须带上工件自带的登记表：否则引用 SEARCH_* 会被判非法 → 弃缓存重跑。"""
    from aistock_agent.schemas.market_trace import ReviewArtifact

    snapshot = _make_valid_snapshot()
    ledger = _ledger_with([("全球风险事件", "隔夜美股大跌")])
    registry = ledger.to_source_records()
    source_id = next(iter(registry))

    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"supporting_evidence_ids": [*c.supporting_evidence_ids, source_id]})
        if c.id == "global_risk_liquidity"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={"candidates": candidates})
    markdown = review_module.render_market_trace_markdown(trace, snapshot, extra_sources=registry)
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=snapshot,
        trace=trace,
        markdown=markdown,
        trace_summary="摘要",
        sectors=[],
        search_sources=registry,
    )
    cached = artifact.model_dump(mode="json")

    async def fake_cached(report_date: str):  # noqa: ARG001
        return cached

    monkeypatch.setattr(review_module, "get_cached_review", fake_cached)

    result = await review_module.run({"report_date": "2026-07-17", "trigger_source": "user"})

    assert f"[{source_id}]" in result["final_response"]  # 缓存命中且证据可解析


def test_describe_query_prefers_query_field_over_scope():
    """工具新增 scope 参数后，账本 query 仍取 query 字段而不是 'global'。"""
    from aistock_agent.research.on_demand_search import describe_query

    got = describe_query("tavily_finance_search", {"scope": "global", "query": "央行降准"})
    assert got == "央行降准"
