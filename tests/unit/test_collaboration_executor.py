"""P3 协作执行器单元测试：spawn 并行分析师 + 单写收敛。"""

import json
from types import SimpleNamespace

import pytest

from aistock_agent.research.analyst_kernel import AnalystResult
from aistock_agent.research.collaboration import executor as collab
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _FakeLLM:
    def __init__(self, payload: dict):
        self._payload = payload

    async def ainvoke(self, messages):  # noqa: ARG002
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


class _FailingLLM:
    async def ainvoke(self, messages):  # noqa: ARG002
        raise RuntimeError("boom")


def _analyst(role: str, claim: str = "判断", confidence: float = 0.8) -> AnalystResult:
    return AnalystResult(role=role, claim=claim, confidence=confidence)


# ── spawn_analysts ──


@pytest.mark.asyncio
async def test_spawn_analysts_runs_in_parallel(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    seen_roles: list[str] = []

    async def fake_run_analyst(**kwargs):
        seen_roles.append(kwargs["role"])
        return _analyst(kwargs["role"])

    monkeypatch.setattr(collab, "run_analyst_async", fake_run_analyst)

    results = await collab.spawn_analysts(trace, snapshot, object(), n=2)
    assert len(results) == 2
    assert {r.role for r in results} == {"independent_0", "independent_1"}


@pytest.mark.asyncio
async def test_spawn_analysts_red_team_prompt(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    prompts: list[str] = []

    async def fake_run_analyst(**kwargs):
        prompts.append(kwargs["system_prompt"])
        return _analyst(kwargs["role"])

    monkeypatch.setattr(collab, "run_analyst_async", fake_run_analyst)

    await collab.spawn_analysts(trace, snapshot, object(), n=1, red_team=True)
    assert "红队" in prompts[0]


@pytest.mark.asyncio
async def test_spawn_analysts_drops_failed_seats(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    async def fake_run_analyst(**kwargs):
        if kwargs["role"] == "independent_0":
            raise RuntimeError("boom")
        return _analyst(kwargs["role"])

    monkeypatch.setattr(collab, "run_analyst_async", fake_run_analyst)

    results = await collab.spawn_analysts(trace, snapshot, object(), n=2)
    assert [r.role for r in results] == ["independent_1"]


# ── converge_with_analysts ──


@pytest.mark.asyncio
async def test_converge_updates_summary_and_projection():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM(
        {
            "attribution_summary": "央行降准释放流动性，金融板块领涨",
            "scenarios": ["基准：震荡上行"],
            "invalidation_conditions": ["降准被证伪"],
            "observation_items": ["北向资金流向"],
        }
    )
    out = await collab.converge_with_analysts(
        trace, snapshot, llm, [_analyst("independent_0"), _analyst("independent_1")]
    )
    assert out.attribution_summary == "央行降准释放流动性，金融板块领涨"
    assert out.scenarios == ["基准：震荡上行"]
    assert out.invalidation_conditions == ["降准被证伪"]
    assert out.observation_items == ["北向资金流向"]


@pytest.mark.asyncio
async def test_converge_skips_without_analysts():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    original = trace.attribution_summary
    out = await collab.converge_with_analysts(trace, snapshot, _FakeLLM({}), [])
    assert out is trace
    assert out.attribution_summary == original


@pytest.mark.asyncio
async def test_converge_skips_insufficient():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    out = await collab.converge_with_analysts(
        trace, snapshot, _FakeLLM({"attribution_summary": "不应出现"}), [_analyst("x")]
    )
    assert out.attribution_summary != "不应出现"


@pytest.mark.asyncio
async def test_converge_llm_failure_returns_original():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    original = trace.attribution_summary
    out = await collab.converge_with_analysts(trace, snapshot, _FailingLLM(), [_analyst("x")])
    assert out is trace
    assert out.attribution_summary == original


# ── run_collaboration ──


@pytest.mark.asyncio
async def test_run_collaboration_tier_below_2_returns_trace(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    called = False

    async def fake_spawn(*args, **kwargs):  # noqa: ARG001
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(collab, "spawn_analysts", fake_spawn)

    out = await collab.run_collaboration(trace, snapshot, object(), tier=1)
    assert out is trace
    assert called is False


@pytest.mark.asyncio
async def test_run_collaboration_tier3_spawns_red_team(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    spawn_kwargs: dict = {}

    async def fake_spawn(trace_, snapshot_, model, *, n, red_team):  # noqa: ARG001
        spawn_kwargs["n"] = n
        spawn_kwargs["red_team"] = red_team
        return [_analyst("red_team_0")]

    async def fake_converge(trace_, snapshot_, llm, analysts):  # noqa: ARG001
        return trace_

    monkeypatch.setattr(collab, "spawn_analysts", fake_spawn)
    monkeypatch.setattr(collab, "converge_with_analysts", fake_converge)

    await collab.run_collaboration(trace, snapshot, object(), tier=3)
    assert spawn_kwargs["red_team"] is True
    assert spawn_kwargs["n"] == 2
