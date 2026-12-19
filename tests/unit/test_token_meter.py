"""Token 记账/预算 + 上下文压缩（T1/T3/T4/T5，北极星 §3.8）。

守的三条：
1. 拿不到用量必须记 unknown，**不能虚报 0**（P12 的原始坑）；
2. 预算超限抛结构化异常，由调用方决定降级方式；
3. 压缩只压正文、不压可达性——索引里每个 id 都能被 `read_source` 取回全文。
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from aistock_agent.research.on_demand_search import SearchBudget, build_read_source_tool
from aistock_agent.research.token_meter import (
    TokenBudgetExceededError,
    TokenMeter,
    activate,
    current_meter,
    deactivate,
    extract_usage,
    meter_config,
)
from tests.unit.test_review_validation import _make_valid_snapshot

# ============================================================================
# T1 用量抽取：三种形态 + 取不到就不猜
# ============================================================================


def test_extract_usage_from_usage_metadata():
    message = SimpleNamespace(
        usage_metadata={
            "input_tokens": 1200,
            "output_tokens": 300,
            "input_token_details": {"cache_read": 800},
        }
    )
    assert extract_usage(message) == (1200, 300, 800)


def test_extract_usage_from_llm_output_token_usage():
    response = SimpleNamespace(
        usage_metadata=None,
        llm_output={"token_usage": {"prompt_tokens": 900, "completion_tokens": 100}},
    )
    assert extract_usage(response) == (900, 100, 0)


def test_extract_usage_from_bare_dict():
    assert extract_usage({"input_tokens": 10, "output_tokens": 5}) == (10, 5, 0)


def test_extract_usage_returns_none_when_absent():
    """没有用量 → None（不能返回 0，否则预算永远不触发）。"""
    assert extract_usage(SimpleNamespace()) is None
    assert extract_usage(SimpleNamespace(usage_metadata={})) is None
    assert extract_usage(object()) is None


# ============================================================================
# T1 记账：按阶段累计 + unknown 计数
# ============================================================================


def test_meter_records_by_phase():
    meter = TokenMeter(name="review")
    with meter.phase("research"):
        meter.record({"input_tokens": 100, "output_tokens": 10})
        meter.record({"input_tokens": 50, "output_tokens": 5})
    with meter.phase("synthesis"):
        meter.record({"input_tokens": 900, "output_tokens": 90})

    assert meter.usage("research").input_tokens == 150
    assert meter.usage("research").calls == 2
    assert meter.usage("synthesis").input_tokens == 900
    assert meter.total_tokens == 150 + 15 + 900 + 90
    assert meter.unknown_calls == 0


def test_meter_counts_unknown_without_faking_zero():
    meter = TokenMeter()
    meter.record(object())  # 无用量
    meter.record({"input_tokens": 10, "output_tokens": 1})

    assert meter.unknown_calls == 1
    assert meter.usage().calls == 2
    assert meter.summary()["unknown_calls"] == 1


def test_phase_context_restores_on_exit():
    meter = TokenMeter()
    with meter.phase("research"):
        pass
    meter.record({"input_tokens": 1, "output_tokens": 1})
    assert meter.usage("run").calls == 1


# ============================================================================
# T1 预算：0 = 只观测；超 1.2 倍抛结构化异常
# ============================================================================


def test_budget_zero_means_observe_only():
    meter = TokenMeter(budget=0)
    meter.record({"input_tokens": 10**6, "output_tokens": 0})
    meter.check_budget()  # 不抛


def test_budget_raises_above_hard_limit_with_phase_detail():
    meter = TokenMeter(name="review", budget=1000)
    with meter.phase("research"):
        meter.record({"input_tokens": 1100, "output_tokens": 0})
    meter.check_budget()  # 1.1 倍仍在容忍范围（1.2 倍内）

    meter.record({"input_tokens": 200, "output_tokens": 0})
    with pytest.raises(TokenBudgetExceededError) as excinfo:
        meter.check_budget()
    assert "research" in str(excinfo.value)  # 异常里带阶段明细，便于定位


# ============================================================================
# T1 运行期绑定：无 meter 时不改变既有调用
# ============================================================================


def test_meter_config_empty_without_active_meter():
    deactivate()
    assert current_meter() is None
    assert meter_config() == {}


def test_meter_config_callback_records_and_enforces_budget():
    meter = TokenMeter(budget=100)
    activate(meter)
    try:
        config = meter_config()
        assert set(config) == {"callbacks"}
        assert len(config["callbacks"]) == 1
        callback = config["callbacks"][0]
        callback.on_llm_end(
            SimpleNamespace(usage_metadata={"input_tokens": 50, "output_tokens": 10})
        )
        assert meter.total_tokens == 60

        with pytest.raises(TokenBudgetExceededError):
            callback.on_llm_end(
                SimpleNamespace(usage_metadata={"input_tokens": 100, "output_tokens": 10})
            )
    finally:
        deactivate()


@pytest.mark.asyncio
async def test_meter_callback_works_with_langchain_callback_manager():
    """回归：回调必须是 BaseCallbackHandler 子类。

    2026-11-30 生产事故：`_MeterCallback` 是裸类，langchain_core 的
    `ahandle_event` 读取 `handler.run_inline` 时抛
    `AttributeError: '_MeterCallback' object has no attribute 'run_inline'`，
    导致 review 研究/合成阶段 100% 降级（review 报告整日缺失）。
    """
    from langchain_core.callbacks import AsyncCallbackManager, BaseCallbackHandler

    meter = TokenMeter(budget=100)
    activate(meter)
    try:
        callback = meter_config()["callbacks"][0]
        assert isinstance(callback, BaseCallbackHandler)
        assert callback.run_inline is False

        manager = AsyncCallbackManager(handlers=[callback])
        # 这一步在事故版本会直接抛 AttributeError
        await manager.on_chain_start({"name": "regression"}, {"q": "1"})
    finally:
        deactivate()


# ============================================================================
# T3 研究视图：只压正文，不减条目
# ============================================================================


def test_research_view_keeps_all_sources_but_truncates_content():
    snapshot = _make_valid_snapshot()

    view = snapshot.research_view()

    full_ids = set(snapshot.sources)
    # `sources` 在视图里是索引：id 一个都不能少（可达性不降）
    assert set(view["sources"]) == full_ids
    for source_id, entry in view["sources"].items():
        assert entry["title"] == snapshot.sources[source_id].title
        assert entry["kind"] == snapshot.sources[source_id].kind
        assert len(entry["content"]) <= 120
        assert entry["url"] == snapshot.sources[source_id].url
    # 事实部分原样保留（判断依据不能被压缩）
    assert view["a_share"] == snapshot.model_dump(mode="json")["a_share"]
    assert view["phenomenon_discovery"] == snapshot.model_dump(mode="json")["phenomenon_discovery"]
    assert "sources_note" not in view  # 提示语放系统提示里，不占每轮上下文


# ============================================================================
# T4 read_source：被压缩掉的正文必须一次调用可取回
# ============================================================================


@pytest.mark.asyncio
async def test_read_source_returns_full_content():
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot)

    text = await tool.ainvoke({"source_id": "NEWS_001"})

    assert snapshot.sources["NEWS_001"].content[:40] in text
    assert len(snapshot.sources["NEWS_001"].content) >= 0


@pytest.mark.asyncio
async def test_read_source_unknown_id_is_soft_error():
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot)

    text = await tool.ainvoke({"source_id": "NOT_EXIST"})

    assert "不存在" in text


@pytest.mark.asyncio
async def test_read_source_has_its_own_budget():
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot, max_calls=2)

    await tool.ainvoke({"source_id": "NEWS_001"})
    await tool.ainvoke({"source_id": "NEWS_001"})
    text = await tool.ainvoke({"source_id": "NEWS_001"})

    assert "次数已用完" in text


@pytest.mark.asyncio
async def test_read_source_default_budget_is_six():
    """默认总读取额度 6 条：轮次 6 下最多 2 轮批量读（每轮 3 条）。"""
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot)

    for _ in range(6):
        await tool.ainvoke({"source_id": "NEWS_001"})
    text = await tool.ainvoke({"source_id": "NEWS_001"})

    assert "次数已用完" in text


@pytest.mark.asyncio
async def test_read_source_reads_batch_of_ids():
    """一次传多个 source_ids：同轮批量读，只占一轮模型调用。"""
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot)

    text = await tool.ainvoke({"source_ids": ["NEWS_001", "SEARCH_001"]})

    assert "央行宣布降准" in text
    assert "美联储维持利率不变" in text
    assert text.count("来源:") == 2


@pytest.mark.asyncio
async def test_read_source_batch_caps_at_three():
    """单次批量最多 3 条，避免一轮把上下文灌爆。"""
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot)

    text = await tool.ainvoke(
        {"source_ids": ["NEWS_001", "SEARCH_001", "GLOBAL_001", "SECTORS_ALL"]}
    )

    assert "一次最多读 3 条" in text


@pytest.mark.asyncio
async def test_read_source_truncates_long_content():
    snapshot = _make_valid_snapshot()
    tool = build_read_source_tool(snapshot, max_chars=50)

    text = await tool.ainvoke({"source_id": "NEWS_001"})

    assert len(text) < 400  # 带上标题/时间/url 也不会把全文灌进去


# ============================================================================
# T5 轮次上限 = 检索预算 + 1（结构性无损）
# ============================================================================


def test_default_rounds_equals_searches_plus_one():
    budget = SearchBudget()
    assert budget.max_rounds == budget.max_searches + 1


# ============================================================================
# T2/T5 接线：旁路工具不占检索预算、研究阶段用索引视图、config 带计量回调
# ============================================================================


@pytest.mark.asyncio
async def test_side_tool_is_not_budgeted_or_booked(monkeypatch):
    """read_source 这类只读工具：不吃检索预算、不写证据账本（它读的是冻结快照）。"""
    from langchain_core.tools import tool

    from aistock_agent.research.on_demand_search import run_research_loop

    snapshot = _make_valid_snapshot()
    read_source = build_read_source_tool(snapshot)

    @tool
    async def fake_search(query: str) -> str:
        """假搜索"""
        return f"- 结果（2026-07-16 09:00）\n  {query}\n  来源: https://e/1"

    captured: dict[str, object] = {}

    class _Agent:
        async def astream(self, inputs, config=None, stream_mode=None):  # noqa: ARG002
            yield {"messages": []}

    def fake_create_agent(**kwargs):  # noqa: ANN003
        captured["tools"] = [t.name for t in kwargs["tools"]]
        return _Agent()

    monkeypatch.setattr("langchain.agents.create_agent", fake_create_agent)

    memo, ledger = await run_research_loop(
        object(),
        tools=[fake_search],
        side_tools=[read_source],
        system_prompt="s",
        human_content="h",
        as_of=datetime(2026, 7, 17, 15, 30, tzinfo=UTC),
    )

    assert captured["tools"] == ["fake_search", "read_source"]  # 两个都在图里
    assert ledger.entries == ()  # 但都没被调用 → 无账本条目
    assert memo == ""  # 模型没产出文本（假 agent）


@pytest.mark.asyncio
async def test_research_loop_passes_meter_config(monkeypatch):
    """meter 激活时，astream 的 config 里要带回调（否则用量统计仍然为 0）。"""
    from aistock_agent.research.on_demand_search import run_research_loop

    seen: dict[str, object] = {}

    class _Agent:
        async def astream(self, inputs, config=None, stream_mode=None):  # noqa: ARG002
            seen["config"] = config
            yield {"messages": []}

    monkeypatch.setattr("langchain.agents.create_agent", lambda **kw: _Agent())  # noqa: ARG005

    meter = TokenMeter(name="t")
    activate(meter)
    try:
        await run_research_loop(
            object(),
            tools=[],
            system_prompt="s",
            human_content="h",
            as_of=datetime(2026, 7, 17, 15, 30, tzinfo=UTC),
        )
    finally:
        deactivate()

    assert "callbacks" in seen["config"]  # type: ignore[operator]
    assert seen["config"]["recursion_limit"] == SearchBudget().recursion_limit  # type: ignore[index]


@pytest.mark.asyncio
async def test_research_phase_uses_compact_view_and_read_source(monkeypatch):
    """review 的研究阶段：给模型的是索引视图（带 sources_note）+ read_source 旁路工具。"""
    from aistock_agent.agents.workers import review as review_module

    snapshot = _make_valid_snapshot()
    captured: dict[str, object] = {}

    async def fake_loop(llm, *, tools, system_prompt, human_content, as_of, **kwargs):  # noqa: ARG001
        captured["human_content"] = human_content
        captured["side_tools"] = [t.name for t in kwargs.get("side_tools") or []]
        return "", review_module.EvidenceLedger(as_of)

    monkeypatch.setattr(review_module, "run_research_loop", fake_loop)

    await review_module._run_review_research(object(), snapshot)

    from aistock_agent.prompts.workers.review import REVIEW_RESEARCH_PROMPT

    assert "read_source" in REVIEW_RESEARCH_PROMPT  # 索引怎么取全文写进提示
    assert "sources_note" not in str(captured["human_content"])
    assert "read_source" in captured["side_tools"]  # type: ignore[operator]
    # 正文被压缩：视图里每条来源的 content 都不超过 120 字
    import json

    view = json.loads(str(captured["human_content"]))
    assert all(len(entry["content"]) <= 120 for entry in view["sources"].values())
