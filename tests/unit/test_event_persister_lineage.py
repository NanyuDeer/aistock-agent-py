"""EVENT-D1-01：落库副本的 provenance 与血缘断言（§5.7 规则 2/13/16）。

覆盖：
- content 顶层写 `judgment_id` / `artifact_id` / `parent_*` / `relation`；
- provenance 字段齐全：`source` / `source_name` / `publishTime` / `appEventId`；
- **不污染调用方**：传入的 `analysis_reports` 不被写入 ID（缓存/影子口径不变）；
- `analysis_reports` 子树与入参深度相等（旧链落库内容逐字节不变）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.domain.event.event_persister import persist_event_report

_MOD = "aistock_agent.domain.event.event_persister.node_api.post"


def _reports() -> dict[str, object]:
    return {
        "event_understanding": {"summary": "摘要", "title": "标题"},
        "event_transmission": {
            "mechanism": "机制",
            "chain": [],
            "industry_graph_boundary_version": "kg_boundary_v3",
        },
        "event_history": [],
        "event_investment": {"conclusion": "结论"},
        "event_podcast_brief": "播报摘要",
        "event_generated": True,
        "event_persisted": False,
        "event_cached": False,
    }


def _meta() -> dict[str, object]:
    return {
        "eventId": "evt_abc",
        "title": "储能补贴落地",
        "source": "https://example.com/news/1",
        "source_name": "财联社",
        "event_type": "policy",
        "event_status": "confirmed",
    }


@pytest.mark.asyncio
async def test_persisted_copy_carries_lineage_and_provenance() -> None:
    reports = _reports()

    with patch(_MOD, new_callable=AsyncMock) as mock_post:
        ok = await persist_event_report("evt_abc", _meta(), "事件原文", reports)

    assert ok is True
    content = mock_post.call_args.args[1]["content"]

    # 血缘（§5.7）
    assert content["judgment_id"] == "event:evt_abc"
    assert content["artifact_id"] == "report_event:evt_abc"
    assert content["judgment_profile"] == "event"
    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "ok"
    assert content["relation"] is None

    # provenance：来源与时间边界必须可追溯
    assert content["source"] == "https://example.com/news/1"
    assert content["source_name"] == "财联社"
    assert content["event_type"] == "policy"
    assert content["appEventId"] == "evt_abc"
    assert content["publishTime"], "落库必须带 publishTime（时间边界）"


@pytest.mark.asyncio
async def test_lineage_not_polluting_caller_reports() -> None:
    """ID 只写落库副本；入参 analysis_reports 不得被写入（§5.7 规则 16）。"""
    reports = _reports()
    snapshot = {key: value for key, value in reports.items()}

    with patch(_MOD, new_callable=AsyncMock):
        await persist_event_report("evt_abc", _meta(), "事件原文", reports)

    assert "judgment_id" not in reports
    assert "artifact_id" not in reports
    assert reports == snapshot, "落库不得原地修改调用方报告（会污染缓存/影子）"


@pytest.mark.asyncio
async def test_analysis_reports_subtree_unchanged() -> None:
    """落库副本的 analysis_reports 与入参深度相等（去掉运行时状态字段后）。"""
    reports = _reports()

    with patch(_MOD, new_callable=AsyncMock) as mock_post:
        await persist_event_report("evt_abc", _meta(), "事件原文", reports)

    persisted = mock_post.call_args.args[1]["content"]["analysis_reports"]
    expected = {
        key: value
        for key, value in reports.items()
        if key not in ("event_generated", "event_persisted", "event_cached")
    }
    assert persisted == expected
    # 边界版本随之落库，供回放/评测定位图谱口径
    assert persisted["event_transmission"]["industry_graph_boundary_version"] == "kg_boundary_v3"
