"""Langfuse 观测接入测试（2026-12-01）。

锁定五件事：
1. 默认关闭时是严格 no-op（不 import langfuse、不改 langchain 配置上下文）；
2. 开关打开但缺 key 时降级为关闭，不得抛异常打断业务；
3. run 作用域把 callbacks 与 trace 元数据写进 ``var_child_runnable_config``，
   图 / agent / 直调 LLM 都能继承；嵌套作用域退出后恢复外层；
4. 显式 config 带 callbacks 的调用点（ws 图、review 研究 agent）用
   ``with_langfuse_callbacks`` 合并，且同一 handler 不重复挂载；
5. 业务元数据键（feature_id / run_id / profile / as_of）原样透传。
"""

from __future__ import annotations

from contextlib import nullcontext

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables.config import var_child_runnable_config

from aistock_agent.config import settings
from aistock_agent.observability import langfuse_tracing as lt


class _SentinelHandler(BaseCallbackHandler):
    """测试替身：只用于断言回调是否被挂载。"""


@pytest.fixture()
def enabled(monkeypatch: pytest.MonkeyPatch):
    """打开开关并注入假 handler（不触碰真实 Langfuse 服务）。"""
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-test")
    handler = _SentinelHandler()
    monkeypatch.setattr(lt, "_build_handler", lambda: handler)
    # 不触达真实 SDK：属性传播替换为空上下文
    monkeypatch.setattr(lt, "_propagate_attributes", lambda **kwargs: nullcontext())
    lt.reset_state_for_tests()
    yield handler
    lt.reset_state_for_tests()


@pytest.fixture()
def disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "langfuse_enabled", False)
    lt.reset_state_for_tests()
    yield
    lt.reset_state_for_tests()


def test_disabled_scope_is_strict_noop(disabled: None) -> None:
    assert lt.is_enabled() is False
    assert lt.get_handler() is None

    with lt.run_scope(feature_id="review", run_id="r1"):
        assert var_child_runnable_config.get() is None

    assert var_child_runnable_config.get() is None
    assert lt.with_langfuse_callbacks([]) == []


def test_enabled_without_keys_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")
    lt.reset_state_for_tests()

    assert lt.is_enabled() is False
    assert lt.get_handler() is None
    with lt.run_scope(feature_id="review", run_id="r1"):
        assert var_child_runnable_config.get() is None
    lt.reset_state_for_tests()


def test_scope_injects_callbacks_and_metadata(
    enabled: _SentinelHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    def fake_propagate(**kwargs: object):
        calls.append(kwargs)
        return nullcontext()

    monkeypatch.setattr(lt, "_propagate_attributes", fake_propagate)

    with lt.run_scope(
        feature_id="review",
        run_id="run-1",
        profile="review",
        as_of="2026-12-01",
    ):
        cfg = var_child_runnable_config.get()
        assert cfg is not None
        assert cfg["callbacks"] == [enabled]
        metadata = cfg["metadata"]
        assert metadata["feature_id"] == "review"
        assert metadata["run_id"] == "run-1"
        assert metadata["profile"] == "review"
        assert metadata["as_of"] == "2026-12-01"

    # trace 级属性走 SDK 官方口径（trace_name / session_id），不是手写元数据键
    assert len(calls) == 1
    assert calls[0]["trace_name"] == "review"
    assert calls[0]["session_id"] == "run-1"
    assert calls[0]["tags"] == ["review"]
    assert var_child_runnable_config.get() is None


def test_nested_scope_restores_outer(enabled: _SentinelHandler) -> None:
    with lt.run_scope(feature_id="review", run_id="outer", as_of="2026-12-01"):
        with lt.run_scope(feature_id="chat", run_id="inner"):
            inner = var_child_runnable_config.get()
            assert inner is not None
            assert inner["metadata"]["feature_id"] == "chat"
            # 元数据按上下文合并：内层继承外层的 as_of
            assert inner["metadata"]["as_of"] == "2026-12-01"
        outer = var_child_runnable_config.get()
        assert outer is not None
        assert outer["metadata"]["feature_id"] == "review"
        assert outer["metadata"]["run_id"] == "outer"

    assert var_child_runnable_config.get() is None


def test_with_langfuse_callbacks_appends_once(enabled: _SentinelHandler) -> None:
    base: list[BaseCallbackHandler] = [BaseCallbackHandler()]
    merged = lt.with_langfuse_callbacks(base)
    assert merged == [base[0], enabled]
    # 幂等：同一 handler 不重复挂载（重复会把每个事件记两遍）
    assert lt.with_langfuse_callbacks(merged) == merged


def test_handler_build_failure_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "pk")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk")

    def _boom() -> BaseCallbackHandler:
        raise RuntimeError("sdk import failed")

    monkeypatch.setattr(lt, "_build_handler", _boom)
    lt.reset_state_for_tests()

    assert lt.get_handler() is None
    with lt.run_scope(feature_id="review", run_id="r1"):
        assert var_child_runnable_config.get() is None
    base: list[BaseCallbackHandler] = []
    assert lt.with_langfuse_callbacks(base) == []
    lt.reset_state_for_tests()


def test_meter_config_merges_handler(enabled: _SentinelHandler) -> None:
    from aistock_agent.research.token_meter import TokenMeter, activate, deactivate, meter_config

    meter = TokenMeter(name="review", budget=0)
    activate(meter)
    try:
        cfg = meter_config()
        callbacks = cfg["callbacks"]
        assert isinstance(callbacks, list)
        assert enabled in callbacks
        # 原有预算回调必须保留（Langfuse 是叠加，不替代）
        assert len(callbacks) == 2
    finally:
        deactivate()


def test_run_scope_opens_root_span(enabled: _SentinelHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    """一次 run 必须有 root span：否则每个 LLM 调用各成一条独立 trace，丢失节点层级。"""
    opened: list[dict[str, object]] = []

    class _Client:
        def start_as_current_observation(self, **kwargs: object):
            opened.append(kwargs)
            return nullcontext()

    monkeypatch.setattr(lt, "_client", _Client())

    with lt.run_scope(feature_id="review", run_id="run-1", profile="review"):
        cfg = var_child_runnable_config.get()
        assert cfg is not None

    assert len(opened) == 1
    assert opened[0]["name"] == "review"
    assert opened[0]["as_type"] == "span"
    span_metadata = opened[0]["metadata"]
    assert isinstance(span_metadata, dict)
    assert span_metadata["feature_id"] == "review"
    assert span_metadata["run_id"] == "run-1"


def test_run_scope_survives_span_failure(enabled: _SentinelHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    """观测层建 span 失败不得打断业务：仍要下发 callbacks / metadata。"""

    class _BrokenClient:
        def start_as_current_observation(self, **_kwargs: object):
            raise RuntimeError("otel exporter down")

    monkeypatch.setattr(lt, "_client", _BrokenClient())

    with lt.run_scope(feature_id="review", run_id="run-1"):
        cfg = var_child_runnable_config.get()
        assert cfg is not None
        assert enabled in cfg["callbacks"]


def test_meter_config_names_phase_when_enabled(enabled: _SentinelHandler) -> None:
    """阶段名要进 observation 名称：dashboard 才能按「研究/合成」看 token 成本。"""
    from aistock_agent.research.token_meter import (
        TokenMeter,
        activate,
        deactivate,
        meter_config,
        phase_scope,
    )

    meter = TokenMeter(name="review", budget=0)
    activate(meter)
    try:
        with phase_scope("research"):
            cfg = meter_config()
        assert cfg["run_name"] == "review.research"
        assert cfg["metadata"] == {"phase": "research", "meter": "review"}
    finally:
        deactivate()


def test_meter_config_unchanged_when_disabled(disabled: None) -> None:
    from aistock_agent.research.token_meter import TokenMeter, activate, deactivate, meter_config

    meter = TokenMeter(name="review", budget=0)
    activate(meter)
    try:
        cfg = meter_config()
        assert isinstance(cfg["callbacks"], list)
        assert len(cfg["callbacks"]) == 1
        # 关闭观测时不得给业务 config 增加 run_name / metadata（零回归）
        assert "run_name" not in cfg
        assert "metadata" not in cfg
    finally:
        deactivate()


def test_feature_from_path_maps_known_triggers() -> None:
    assert lt.feature_from_path("/api/agent/admin/trigger/review_quick") == "review"
    assert lt.feature_from_path("/api/agent/admin/trigger/review_full") == "review"
    assert lt.feature_from_path("/api/agent/admin/trigger/morning") == "morning"
    assert lt.feature_from_path("/api/agent/briefing/rhythm-master/trigger") == "rhythm"
    assert lt.feature_from_path("/chat/stream/messages") == "chat"
    assert lt.feature_from_path("/health/ready") is None


@pytest.mark.asyncio
async def test_jobs_run_agent_enters_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """调度入口是所有定时 agent 任务的唯一汇聚点：必须带 feature/run/as_of。"""
    import aistock_agent.agents.task_runner as task_runner_module
    from aistock_agent.domain import jobs

    recorded: dict[str, object] = {}

    def fake_scope(**kwargs: object):
        class _Ctx:
            def __enter__(self) -> None:
                recorded.update(kwargs)

            def __exit__(self, *exc: object) -> None:
                return None

        return _Ctx()

    class _Result:
        result: dict[str, object] = {}

    async def fake_run(*args: object, **kwargs: object) -> _Result:
        return _Result()

    monkeypatch.setattr(jobs, "run_scope", fake_scope)
    monkeypatch.setattr(jobs, "_use_task_runner", lambda job_id: True)
    monkeypatch.setattr(task_runner_module, "run_agent_task", fake_run)

    out = await jobs._run_agent("review_full", "review", {"report_date": "2026-12-01"})
    assert out == {}
    assert recorded == {
        "feature_id": "review",
        "run_id": "review_full:2026-12-01",
        "profile": "review",
        "as_of": "2026-12-01",
    }
