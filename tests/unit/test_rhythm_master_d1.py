"""节奏大师新链 D1（T11）测试：取数接缝 + 冻结切片回放。

四条不变量（设计 spec §7）：
1. 响应键确定性 —— 录制与回放必须算出同一个键；
2. 录制可回放 —— Live 录到的响应，Replay 能原样供给；
3. 回放零网络 —— 回放帧内 `node_api` 一次都不许被调用（否则门禁是「假绿」）；
4. 缺失显式 —— 切片没覆盖到的取数记 `misses` 并按 None 降级，不伪造数据。
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.agents.workers.rhythm_source import (
    LiveRhythmSource,
    ReplayRhythmSource,
    response_key,
    source_from_state,
)
from aistock_agent.iterate.replay_runner import _build_state

_DAY = "2026-12-01"


class _BoomClient:
    """任何属性访问即失败：用来钉住「回放不触网」。"""

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        raise AssertionError(f"回放期不应触网：node_api.{name}")


class _FakeClient:
    def __init__(self) -> None:
        self.calls = 0
        self.get_rhythm_report = self._ret(None)
        self.get_intraday_sectors = self._ret(None)
        self.get_index_kline = self._ret([])
        self.get_fear_greed = self._ret({"index": 40})
        self.get_ths_index_map = self._ret([])
        self.get_ths_daily_range = self._ret([])
        self.get_close_snapshot = self._ret(None)
        self.get_event_entities = self._ret([])
        self.get_calendar_events = self._ret([])
        self.get_economic_calendar = self._ret([])
        self.get_analysis_report_quiet = self._ret(None)
        self.save_analysis_report = self._ret({"id": 1})

    def _ret(self, value: object) -> AsyncMock:
        async def _fn(*_a: object, **_k: object) -> object:
            self.calls += 1
            return value

        return AsyncMock(side_effect=_fn)


# ---------------------------------------------------------------- 1. 键确定性


def test_response_key_is_deterministic_and_order_insensitive() -> None:
    a = response_key("get_index_kline", ("000001.SH",), {"days": 130, "end_date": "20261201"})
    b = response_key("get_index_kline", ("000001.SH",), {"end_date": "20261201", "days": 130})
    assert a == b
    # 参数不同必须不同键（否则 price 序列与情绪序列会串）
    c = response_key("get_index_kline", ("000001.SH",), {"days": 65, "end_date": "20261201"})
    assert a != c


# ---------------------------------------------------------------- 2. 录制 / 回放


@pytest.mark.asyncio
async def test_live_source_records_then_replay_serves_same_payload() -> None:
    fake = _FakeClient()
    live = LiveRhythmSource(client=fake, record=True)
    kline = [{"trade_date": "20261201", "close": 3600.0}]
    fake.get_index_kline = AsyncMock(return_value=kline)

    got = await live.get_index_kline("000001.SH", days=130, end_date="20261201")
    assert got == kline
    assert len(live.responses) == 1

    replay = ReplayRhythmSource(live.responses)
    again = await replay.get_index_kline("000001.SH", days=130, end_date="20261201")
    assert again == kline
    assert replay.misses == []


@pytest.mark.asyncio
async def test_replay_miss_is_none_and_explicit() -> None:
    replay = ReplayRhythmSource({})
    assert await replay.get_close_snapshot("20261201") is None
    assert len(replay.misses) == 1
    # 缺失不得变成 {} —— 下游靠 None 判 unavailable，{} 会被当成「有数据但为空」
    assert not isinstance(await replay.get_close_snapshot("20261201"), dict)


@pytest.mark.asyncio
async def test_replay_write_is_noop_and_counted() -> None:
    replay = ReplayRhythmSource({})
    assert await replay.save_analysis_report(report_type="rhythm_master") is None
    assert replay.writes == 1


def test_source_from_state_prefers_injection_then_replay_then_live() -> None:
    injected = ReplayRhythmSource({})
    assert source_from_state({"rhythm_source": injected}) is injected
    assert isinstance(source_from_state({"rhythm_responses": {"k": 1}}), ReplayRhythmSource)
    live = source_from_state({}, client=_FakeClient(), record=True)
    assert isinstance(live, LiveRhythmSource)
    assert live._record is True


# ---------------------------------------------------------------- 3. _build_state


def test_build_state_reads_rhythm_frame_and_responses() -> None:
    case = {
        "window_before": {
            "rhythm_frames": [
                {"slot": "midday", "run_date": _DAY, "target_date": _DAY},
            ],
            "rhythm_responses": {"get_fear_greed||{}": {"index": 40}},
        }
    }
    state = _build_state("rhythm_master", case)
    assert state["refresh_slot"] == "midday"
    assert state["report_date"] == _DAY
    assert state["target_date"] == _DAY
    assert state["rhythm_responses"] == {"get_fear_greed||{}": {"index": 40}}


# ---------------------------------------------------------------- 4. 端到端零网络


def _kline_rows() -> list[dict[str, object]]:
    rows = []
    for i in range(130):
        c = 3000.0 + i
        rows.append(
            {
                "trade_date": f"2026-08-{max(1, 28 - (129 - i)):02d}",
                "open": c - 1,
                "high": c + 2,
                "low": c - 2,
                "close": c,
                "pct_chg": 0.1,
                "vol": 100,
                "amount": 120.0,
            }
        )
    return rows


def _fake_client() -> _FakeClient:
    fake = _FakeClient()
    fake.get_index_kline = AsyncMock(return_value=_kline_rows())
    fake.get_fear_greed = AsyncMock(return_value={"index": 55.0, "indicators": []})
    fake.get_close_snapshot = AsyncMock(
        return_value={"breadth": {"total_count": 100, "advance_count": 60}}
    )
    return fake


@pytest.mark.asyncio
async def test_replay_reproduces_card_without_any_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """核心不变量：录一次 → 断网回放 → 得到同一张卡，且 node_api 零调用。"""
    monkeypatch.setattr(wm, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(wm, "validate_synthesis", AsyncMock(return_value=False))
    monkeypatch.setattr(wm.intraday_archive, "archive_dir", tmp_path / "no_intraday")

    # ① 生产路径：Live 录制（run 走完整链路，含落库）
    live = LiveRhythmSource(client=_fake_client(), record=True)
    out_live = await wm.run(
        {"refresh_slot": "after_close", "report_date": _DAY, "rhythm_source": live}
    )
    assert live.responses, "录制为空 → 回放必然全 None（正是要防的假绿）"
    live_content = json.loads(str(out_live["final_response"]))
    assert "rhythm_card" in live_content

    # ② 回放路径：node_api 换成一点就炸的替身
    monkeypatch.setattr(wm, "node_api", _BoomClient())
    replay = ReplayRhythmSource(live.responses)
    out_replay = await wm.run(
        {"refresh_slot": "after_close", "report_date": _DAY, "rhythm_source": replay}
    )

    assert out_replay["final_response"] != wm.DEGRADED_TEXT
    replay_content = json.loads(str(out_replay["final_response"]))
    # 回放不是「能跑就行」：同一份切片必须得到逐字相同的卡
    assert replay_content == live_content
    # 切片覆盖完整：一次 miss 都没有
    assert replay.misses == [], f"切片缺取数：{replay.misses}"
    # 回放写库走 no-op（不改生产库）
    assert replay.writes == 1


@pytest.mark.asyncio
async def test_shadow_flag_writes_archive_with_responses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """影子开关打开时，归档必须带 rhythm_responses（否则产片源拿不到切片）。"""
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "rhythm_master_judgment_shadow", True)
    monkeypatch.setattr(wm, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(wm, "validate_synthesis", AsyncMock(return_value=False))
    monkeypatch.setattr(wm.intraday_archive, "archive_dir", tmp_path / "no_intraday")
    # 归档根重定向到 tmp，避免污染仓库 docs/
    captured: dict[str, object] = {}

    def _fake_archive(**kwargs: object) -> str:
        captured.update(kwargs)
        return "stub.json"

    monkeypatch.setattr(wm, "write_run_archive", _fake_archive)
    monkeypatch.setattr(wm, "node_api", _fake_client())

    await wm.run({"refresh_slot": "after_close", "report_date": _DAY})

    payload = captured.get("payload")
    assert isinstance(payload, dict)
    assert payload["profile"] == "rhythm_master"
    assert payload["slot"] == "after_close"
    assert payload["rhythm_responses"], "归档缺 rhythm_responses，产片源无法工作"
    assert payload["input_schema_version"] == "rhythm_responses.v1"


def test_manifest_declares_default_off_flags() -> None:
    from pathlib import Path

    path = (
        Path(wm.__file__).parent / "rhythm_master.manifest.yaml"
    )
    text = path.read_text(encoding="utf-8")
    assert "id: rhythm_master" in text
    assert "research_kernel: none" in text
    assert "rhythm_master_judgment_enabled" in text
    assert "rhythm_master_judgment_shadow" in text
    # D1 只到 legacy + shadow：写成 active 就是「把 D1 当 D3」
    assert "status: legacy" in text


# ---------------------------------------------------------------- 5. 任务 2 日历接线


@pytest.mark.asyncio
async def test_compose_card_attaches_expected_at_from_economic_calendar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """接入点一：feature_on 时，break_signals 按未来 14 天日历补 expected_at。

    手工注入一个 with 日历的 source（真回放式断言：只验证数据流）。
    """
    from aistock_agent.config import settings
    from aistock_agent.domain.rhythm.economic_events import _EVENT_KEYWORDS
    from aistock_agent.schemas.rhythm_master import BreakSignal

    monkeypatch.setattr(settings, "rhythm_market_state_enabled", True)
    monkeypatch.setattr(wm, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(wm, "validate_synthesis", AsyncMock(return_value=False))
    monkeypatch.setattr(wm.intraday_archive, "archive_dir", tmp_path / "no_intraday")

    fomc_kw = _EVENT_KEYWORDS[0][0][0]
    evidence_date = "2026-08-28"
    fomc_date = "2026-09-05"
    signal = BreakSignal(
        direction="up", watch=f"美联储{fomc_kw}节奏明朗后，上证指数收盘站上短期压力位",
        threshold="收盘 ≥ 3400.00 点", source="indicator", expected_at=None,
        evidence_date=evidence_date,
    )
    monkeypatch.setattr(
        wm, "_compute_local_market_state",
        lambda _rows, _ev: ("range", wm.MarketStateEvidence(status="ok", state="range"),
                            [signal], None),
    )
    monkeypatch.setattr(
        wm.ms, "finalize_market_state",
        lambda st, ev, sigs, gap, cap_index=None: (st, ev, cap_index, sigs, gap),
    )
    monkeypatch.setattr(wm.ms, "state_cap_index", lambda *_a, **_k: None, raising=False)

    fake = _fake_client()
    fake.get_economic_calendar = AsyncMock(return_value=[{
        "event_key": "US_FOMC", "title_raw": "FOMC 会议", "country": "US",
        "importance": 5, "event_date": fomc_date, "time_precision": "day",
        "event_time": None, "timezone": "America/New_York", "source": "jpm_2027",
    }])
    source = LiveRhythmSource(client=fake, record=False)

    card, *_ = await wm._compose_card("2026-08-28", "after_close", src=source)

    assert len(card.evidence.break_signals) == 1
    attached = card.evidence.break_signals[0]
    assert attached.expected_at is not None and attached.expected_at.isoformat() == fomc_date
    assert "FOMC 会议" in attached.threshold
    # 日历只查 [evidence_date, +14 天]
    args = fake.get_economic_calendar.await_args.args
    assert args[0] == evidence_date and args[1] == "2026-09-11"


@pytest.mark.asyncio
async def test_compose_card_keeps_signals_when_calendar_read_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """日历接口挂掉不得影响卡片生成：break_signals 保持原样（expected_at=None）。"""
    from aistock_agent.config import settings
    from aistock_agent.schemas.rhythm_master import BreakSignal

    monkeypatch.setattr(settings, "rhythm_market_state_enabled", True)
    monkeypatch.setattr(wm, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(wm, "validate_synthesis", AsyncMock(return_value=False))
    monkeypatch.setattr(wm.intraday_archive, "archive_dir", tmp_path / "no_intraday")
    signal = BreakSignal(
        direction="up", watch="降息预期升温后，上证指数收盘站上短期压力位",
        threshold="收盘 ≥ 3400.00 点", source="indicator", expected_at=None,
        evidence_date="2026-08-28",
    )
    monkeypatch.setattr(
        wm, "_compute_local_market_state",
        lambda _rows, _ev: ("range", wm.MarketStateEvidence(status="ok", state="range"),
                            [signal], None),
    )
    monkeypatch.setattr(
        wm.ms, "finalize_market_state",
        lambda st, ev, sigs, gap, cap_index=None: (st, ev, cap_index, sigs, gap),
    )

    fake = _fake_client()
    fake.get_economic_calendar = AsyncMock(side_effect=RuntimeError("calendar down"))
    card, *_ = await wm._compose_card("2026-08-28", "after_close", src=LiveRhythmSource(
        client=fake, record=False))

    assert len(card.evidence.break_signals) == 1
    assert card.evidence.break_signals[0].expected_at is None
