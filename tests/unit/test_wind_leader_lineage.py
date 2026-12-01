"""WIND-01 血缘：生产落库 content 写规范 ID + 可选父（§5.7/§5.8）。

先失败测试覆盖：
- 落库副本（不污染 final_response / 影子基线 / analysis_reports）；
- ``extract_judgment_id`` 能从落库行读到 ``wind_leader:<date>``；
- 无上游 → 空列表 + ``parent_status=ok`` + ``relation=None``（不伪造 parent_missing）；
- 有 sector/event 上游（注入 ParentSpec）→ resolver 命中 + ``relation=explain``；
- 上游报告存在但 ID 缺失 / 读取异常 → ``parent_missing``，主流程照常落库；
- 晨报 ``build_brief`` 条目不被加性字段破坏。
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.workers import wind_leader as wind_leader_module
from aistock_agent.projection.briefing import build_brief
from aistock_agent.research.lineage import ParentSpec, extract_judgment_id

REPORT_DATE = "2026-12-01"
SH = ZoneInfo("Asia/Shanghai")
RUN_STARTED = datetime(2026, 12, 1, 9, 0, tzinfo=SH)


def _dual_layer() -> dict[str, object]:
    return {
        "display_report": {
            "summary": "光伏领跑，白酒短线活跃。",
            "details": "## 风口概览\n- 光伏最强",
            "stocks": ["600000"],
            "risks": ["高位波动"],
        },
        "podcast_brief": "今日风口集中在光伏。",
        "schema_version": "2.0",
    }


def _mock_agent(content: str) -> MagicMock:
    mock = MagicMock()
    mock.ainvoke = AsyncMock(return_value={"messages": [AIMessage(content=content)]})
    return mock


async def _run_scheduler(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fetch: AsyncMock | None = None,
    shadow: AsyncMock | None = None,
) -> tuple[dict[str, object], dict[str, object], AsyncMock]:
    """跑 scheduler 分支并返回（run 结果, 落库 content, 上游 fetch mock）。"""
    expected = json.dumps(_dual_layer(), ensure_ascii=False)
    fetch_mock = fetch or AsyncMock(return_value=None)
    shadow_mock = shadow or AsyncMock()
    with (
        patch.object(wind_leader_module, "get_deep_think", return_value=MagicMock()),
        patch.object(
            wind_leader_module, "create_react_agent", return_value=_mock_agent(expected)
        ),
        patch.object(
            wind_leader_module,
            "ensure_data_available",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch.object(wind_leader_module, "_archive_wind_leader"),
        patch.object(
            wind_leader_module, "_maybe_archive_wind_leader_shadow", shadow_mock
        ),
        # resolver 的默认取数在 research/lineage.py 内部延迟 import，必须 patch 该模块
        patch("aistock_agent.research.lineage._default_fetch", fetch_mock),
        patch.object(wind_leader_module, "node_api") as mock_api,
    ):
        mock_api.save_analysis_report = AsyncMock(return_value={"id": 1})
        result = await wind_leader_module.run(
            {
                "messages": [],
                "analysis_reports": {},
                "trigger_source": "scheduler",
                "report_date": REPORT_DATE,
            }
        )
    return result, mock_api.save_analysis_report.await_args.kwargs["content"], fetch_mock


# ── 落库副本 ────────────────────────────────────────────────


def test_attach_lineage_returns_copy_with_ids() -> None:
    """ID 只写副本：原 content 不被污染，用户可见字段保持不变。"""
    original = _dual_layer()

    persisted = wind_leader_module._attach_wind_leader_lineage(
        original, REPORT_DATE, [], "ok", None
    )

    assert persisted is not original
    assert persisted["judgment_id"] == "wind_leader:2026-12-01"
    assert persisted["artifact_id"] == "ranking_wind_leader:2026-12-01"
    assert persisted["parent_judgment_ids"] == []
    assert persisted["parent_status"] == "ok"
    assert persisted["relation"] is None
    assert persisted["display_report"] == original["display_report"]
    assert persisted["podcast_brief"] == original["podcast_brief"]
    assert "judgment_id" not in original


# ── 生产落库可被 extract_judgment_id 读取 ───────────────────


@pytest.mark.asyncio
async def test_scheduler_persist_content_extractable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """落库行（content 外层）能被 extract_judgment_id 读到规范 ID。"""
    result, content, _ = await _run_scheduler(monkeypatch)

    assert content["judgment_id"] == "wind_leader:2026-12-01"
    assert content["artifact_id"] == "ranking_wind_leader:2026-12-01"
    assert extract_judgment_id({"content": content}) == "wind_leader:2026-12-01"
    # 旧链返回不变
    assert result["final_response"] == json.dumps(_dual_layer(), ensure_ascii=False)
    assert result["analysis_reports"]["wind_leader"] == result["final_response"]


@pytest.mark.asyncio
async def test_shadow_baseline_has_no_lineage_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """影子 baseline 用的 dual_layer_content 不携带落库血缘字段。"""
    shadow = AsyncMock()
    await _run_scheduler(monkeypatch, shadow=shadow)

    baseline = shadow.await_args.kwargs["dual_layer_content"]
    assert isinstance(baseline, dict)
    assert "judgment_id" not in baseline
    assert "parent_judgment_ids" not in baseline


# ── 父判断 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_upstream_is_ok_not_parent_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认无上游：空列表 + ok + relation=None，不伪造 parent_missing。"""
    _, content, fetch = await _run_scheduler(monkeypatch)

    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "ok"
    assert content["relation"] is None
    # 默认 specs 为空：不应发起上游读取
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_upstream_persisted_writes_parent_and_relation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有 sector/event 上游且 judgment_id 一致 → 父 ID + ok + explain。"""
    monkeypatch.setattr(
        wind_leader_module,
        "_WIND_LEADER_PARENT_SPECS",
        (ParentSpec("sector_trace", "sector_trace"),),
    )
    fetch = AsyncMock(
        return_value={"content": {"judgment_id": "sector_trace:2026-12-01"}}
    )

    _, content, _ = await _run_scheduler(monkeypatch, fetch=fetch)

    assert content["parent_judgment_ids"] == ["sector_trace:2026-12-01"]
    assert content["parent_status"] == "ok"
    assert content["relation"] == "explain"


@pytest.mark.asyncio
async def test_upstream_report_without_id_is_parent_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """报告存在但 judgment_id 缺失/不匹配 → parent_missing + 空列表。"""
    monkeypatch.setattr(
        wind_leader_module,
        "_WIND_LEADER_PARENT_SPECS",
        (ParentSpec("sector_trace", "sector_trace"),),
    )
    fetch = AsyncMock(return_value={"content": {"display_report": {"summary": "x"}}})

    _, content, _ = await _run_scheduler(monkeypatch, fetch=fetch)

    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "parent_missing"
    assert content["relation"] is None
    # 血缘降级不影响自身 ID 落库
    assert content["judgment_id"] == "wind_leader:2026-12-01"


@pytest.mark.asyncio
async def test_upstream_read_error_does_not_block_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游读取异常不阻断主流程，落库仍发生且标 parent_missing。"""
    monkeypatch.setattr(
        wind_leader_module,
        "_WIND_LEADER_PARENT_SPECS",
        (ParentSpec("event", "event"),),
    )
    fetch = AsyncMock(side_effect=RuntimeError("upstream boom"))

    result, content, _ = await _run_scheduler(monkeypatch, fetch=fetch)

    assert content["parent_status"] == "parent_missing"
    assert result["final_response"] == json.dumps(_dual_layer(), ensure_ascii=False)


# ── 晨报聚合回归 ───────────────────────────────────────────


class _FakeBriefingClient:
    def __init__(self, reports: dict[str, dict[str, object]]) -> None:
        self._reports = reports

    async def get_analysis_report(
        self, report_type: str, report_date: str, user_id: str | None = None
    ) -> dict[str, object] | None:
        return self._reports.get(report_type)

    async def list_analysis_reports(
        self, report_type: str, report_date: str
    ) -> list[dict[str, object]]:
        return []


def _persisted_row(report_type: str, content: dict[str, object]) -> dict[str, object]:
    return {
        "id": 1,
        "report_type": report_type,
        "status": "completed",
        "created_at": "2026-12-01T09:00:00+08:00",
        "data_source": "test",
        "content": content,
    }


@pytest.mark.asyncio
async def test_morning_brief_item_not_broken_by_lineage() -> None:
    """加性血缘字段不影响晨报 build_brief 的风口条目。"""
    enriched = wind_leader_module._attach_wind_leader_lineage(
        _dual_layer(), REPORT_DATE, [], "ok", None
    )
    client = _FakeBriefingClient(
        {
            "morning": _persisted_row("morning", _dual_layer()),
            "wind_leader": _persisted_row("wind_leader", enriched),
            "hot_burst": _persisted_row("hot_burst", _dual_layer()),
            "trend_score": _persisted_row("trend_score", _dual_layer()),
        }
    )

    brief = await build_brief("morning", REPORT_DATE, api=client)

    item = next(i for i in brief["items"] if i["title"] == "风口龙头")
    assert item["conclusion"] == "光伏领跑，白酒短线活跃。"
