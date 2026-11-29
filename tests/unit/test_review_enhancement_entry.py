"""P0-RK-01：两个 review 入口必须共用同一增强调用，且带上研究上下文。"""

import inspect

import pytest

from aistock_agent.agents.workers import review as review_module


@pytest.mark.asyncio
async def test_enhance_with_context_forwards_research_context(monkeypatch):
    captured: dict[str, object] = {}
    source = object()
    sink = [{"revision_id": "rev_01"}]

    async def fake_enhance(trace, snapshot, llm, **kwargs):  # noqa: ARG001
        captured.update(kwargs)
        return trace

    monkeypatch.setattr(review_module, "_enhance_trace_v4", fake_enhance)

    trace = object()
    snapshot = object()
    out = await review_module._enhance_with_context(
        trace,
        snapshot,
        None,
        extra_sources={"SEARCH_01_01": source},
        revision_sink=sink,
    )

    assert out is trace
    assert captured["extra_sources"]["SEARCH_01_01"] is source
    assert captured["revision_sink"] is sink


def _extract_helper_call(fn) -> str:
    """截取 fn 内 ``_enhance_with_context(...)`` 这一整个调用表达式。

    只截调用本身而不在整段函数源码里搜关键字，是因为 run/run_review 后续渲染
    也会出现 ``extra_sources=search_sources``；整段搜索会漏掉“调用点丢参数”的回归。
    """
    src = inspect.getsource(fn)
    marker = "_enhance_with_context("
    assert marker in src
    start = src.index(marker)
    depth = 0
    for idx in range(start + len(marker) - 1, len(src)):
        char = src[idx]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError("_enhance_with_context 调用括号不闭合")


def test_both_entrypoints_call_shared_helper():
    """run / run_review 不得各自直调 _enhance_trace_v4，否则参数会再次漂移。"""
    for fn in (review_module.run, review_module.run_review):
        src = inspect.getsource(fn)
        assert "_enhance_with_context(" in src
        assert "_enhance_trace_v4(" not in src
        # 调用点必须显式带上研究上下文：缺参数会被外层 except 吞成降级，单测看不出来。
        call = _extract_helper_call(fn)
        assert "extra_sources=search_sources" in call, call
        assert "revision_sink=revision_sink" in call, call
