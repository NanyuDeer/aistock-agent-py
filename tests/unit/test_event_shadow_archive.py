"""EVENT-D1-01：影子归档与回放 state 形状单测。

覆盖：
- ``ATTRIBUTION_MODE`` 非 shadow 时不写归档（零行为变化）；
- shadow 时写出 ``ShadowComparisonEnvelope``，candidate 为 ``ReportArtifact``；
- 回放态一律不写归档（§5.9.8 第 5 条）；
- 回放 ``_build_state`` 还原生产 state（event_source / app event_id），
  不再落进只喂 ``event_title`` 的兜底形状。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.agents.workers import event as event_mod
from aistock_agent.iterate.replay_runner import _build_state

_MOD = "aistock_agent.agents.workers.event"
_NOW = datetime(2026, 12, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
_REPORT_TEXT = "## 标题\n\n摘要\n\n### 事件理解\n摘要\n\n### 传导路径\n- 机制"


def _reports() -> dict[str, object]:
    return {
        "event_understanding": {"summary": "摘要", "title": "标题"},
        "event_transmission": {"mechanism": "机制", "chain": []},
        "event_history": [],
        "event_investment": {"conclusion": "结论", "keyPoints": []},
        "event_podcast_brief": "播报摘要",
    }


def _artifact():
    from aistock_agent.projection.event import build_event_report_artifact

    return build_event_report_artifact(
        _reports(),
        event_meta={"eventId": "evt_abc", "title": "标题"},
        report_date=date(2026, 12, 2),
        run_started_at=_NOW,
        run_id="event:2026-12-02:evt_abc",
    )


@pytest.mark.asyncio
async def test_no_archive_when_attribution_off(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(event_mod, "_attribution_mode", lambda: "off")
    monkeypatch.setattr(event_mod, "is_replay_mode", lambda: False)
    monkeypatch.setattr(
        event_mod, "write_run_archive", lambda **kw: calls.append(kw) or "x"
    )

    await event_mod._maybe_archive_event_shadow(
        final_response="播报摘要",
        analysis_reports=_reports(),
        report_artifact=_artifact(),
        report_text=_REPORT_TEXT,
        event_id="evt_abc",
        report_date="2026-12-02",
    )

    assert calls == []


@pytest.mark.asyncio
async def test_archive_envelope_when_shadow(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(event_mod, "_attribution_mode", lambda: "shadow")
    monkeypatch.setattr(event_mod, "is_replay_mode", lambda: False)
    monkeypatch.setattr(
        event_mod, "write_run_archive", lambda **kw: calls.append(kw) or "x"
    )

    await event_mod._maybe_archive_event_shadow(
        final_response="播报摘要",
        analysis_reports=_reports(),
        report_artifact=_artifact(),
        report_text=_REPORT_TEXT,
        event_id="evt_abc",
        report_date="2026-12-02",
    )

    assert len(calls) == 1
    payload = calls[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["feature_id"] == "event"
    assert payload["profile"] == "event"
    assert payload["baseline"]["variant"] == "legacy_event"
    assert payload["candidate"]["variant"] == "event_report_v1"
    # 评测台仅在 markdown + str 时渲染；传 dict 会渲染成空白（生产事故回归点）
    assert payload["candidate"]["content_type"] == "markdown"
    assert isinstance(payload["candidate"]["content"], str)
    assert "### 事件理解" in payload["candidate"]["content"]
    assert any("judgment_id=event:evt_abc" in n for n in payload["comparison"]["notes"])
    # 完整契约留在 comparison.artifact（审计用），但不参与双栏渲染
    assert payload["comparison"]["artifact"]["judgment_id"] == "event:evt_abc"
    assert payload["comparison"]["artifact"]["sections"]
    # 采不到的量必须写 None，不得写 0 冒充（shadow.py 约定）
    assert payload["token"] is None
    assert payload["timings"] is None
    # 1 档无证据账本：evidence_count 必须为 None，不能用"段落数"冒充证据条数
    assert payload["evidence_count"] is None


@pytest.mark.asyncio
async def test_no_archive_in_replay_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(event_mod, "_attribution_mode", lambda: "shadow")
    monkeypatch.setattr(event_mod, "is_replay_mode", lambda: True)
    monkeypatch.setattr(
        event_mod, "write_run_archive", lambda **kw: calls.append(kw) or "x"
    )

    await event_mod._maybe_archive_event_shadow(
        final_response="播报摘要",
        analysis_reports=_reports(),
        report_artifact=_artifact(),
        report_text=_REPORT_TEXT,
        event_id="evt_abc",
        report_date="2026-12-02",
    )

    assert calls == []


@pytest.mark.asyncio
async def test_partial_artifact_is_valid_not_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    """`partial`（内容不全但结构合规）不得在评测台被标成 invalid。"""
    from aistock_agent.projection.event import build_event_report_artifact

    partial_reports = _reports()
    partial_reports["event_transmission"] = None  # 传导缺失 → partial
    artifact = build_event_report_artifact(
        partial_reports,
        event_meta={"eventId": "evt_abc", "title": "标题"},
        report_date=date(2026, 12, 2),
        run_started_at=_NOW,
        run_id="event:2026-12-02:evt_abc",
    )
    assert artifact.status == "partial"

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(event_mod, "_attribution_mode", lambda: "shadow")
    monkeypatch.setattr(event_mod, "is_replay_mode", lambda: False)
    monkeypatch.setattr(
        event_mod, "write_run_archive", lambda **kw: calls.append(kw) or "x"
    )

    await event_mod._maybe_archive_event_shadow(
        final_response="播报摘要",
        analysis_reports=partial_reports,
        report_artifact=artifact,
        report_text=_REPORT_TEXT,
        event_id="evt_abc",
        report_date="2026-12-02",
    )

    payload = calls[0]["payload"]
    assert payload["candidate"]["status"] == "valid"
    assert "status=partial" in payload["comparison"]["notes"]


def test_console_can_render_event_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    """回归：归档必须能被评测台渲染出 HTML（candidate 侧非空）。

    2026-12-03 生产事故：candidate.content 传了 artifact dict 但
    content_type="markdown"，`common/shadow_console._render_side` 只认
    markdown+str，结果右侧 html 为空 —— 评测台整列空白。
    """
    import asyncio

    from aistock_agent.common.shadow_console import _extract_envelope

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(event_mod, "_attribution_mode", lambda: "shadow")
    monkeypatch.setattr(event_mod, "is_replay_mode", lambda: False)
    monkeypatch.setattr(
        event_mod, "write_run_archive", lambda **kw: calls.append(kw) or "x"
    )

    asyncio.run(
        event_mod._maybe_archive_event_shadow(
            final_response="播报摘要",
            analysis_reports=_reports(),
            report_artifact=_artifact(),
            report_text=_REPORT_TEXT,
            event_id="evt_abc",
            report_date="2026-12-02",
        )
    )

    entry = _extract_envelope(calls[0]["payload"])
    assert entry is not None
    assert entry["candidate"]["html"], "评测台渲染结果为空 = 右侧整列空白"
    assert entry["baseline"]["html"], "baseline（旧链）也必须可渲染"


def test_replay_state_restores_production_shape() -> None:
    case = {
        "event_title": "某事件",
        "meta": {
            "trade_date": "2026-12-02",
            "event_id": "app_evt_1",
            "event_source": "https://example.com/news/1",
            "event_status": "confirmed",
        },
    }

    state = _build_state("event_analyst", case)

    assert state["report_date"] == "2026-12-02"
    assert state["messages"] == [{"role": "user", "content": "某事件"}]
    reports = state["analysis_reports"]
    assert reports["event_id"] == "app_evt_1"
    assert reports["event_source"] == "https://example.com/news/1"
    assert reports["event_status"] == "confirmed"


def test_replay_state_falls_back_to_market_snapshot_date() -> None:
    case = {
        "event_title": "某事件",
        "meta": {"event_id": "app_evt_2"},
        "window_before": {"market_snapshot": {"trade_date": "2026-12-01"}},
    }

    state = _build_state("event_analyst", case)

    assert state["report_date"] == "2026-12-01"
    assert state["analysis_reports"]["event_id"] == "app_evt_2"
    assert state["analysis_reports"]["event_source"] == ""
