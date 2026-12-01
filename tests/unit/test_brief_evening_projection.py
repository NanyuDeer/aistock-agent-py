"""投影层边界守护：brief 的 item 只承载播报内容，不携带 judgment lineage 元数据。

`brief_evening` 的落库副本在 content 顶层携带 §5.7 血缘（judgment_id /
artifact_id / parent_judgment_ids / relation，由 writer `attach_evening_lineage`
写入）；item 级禁止扩张血缘字段，避免投影条目重复声明父子关系。
"""

import pytest

from aistock_agent.projection.briefing import build_brief


class FakeApi:
    async def get_analysis_report(self, report_type: str, report_date: str):
        return {
            "id": 1,
            "report_type": "review",
            "status": "completed",
            "data_source": "review_agent",
            "created_at": "2026-11-30T18:30:00+08:00",
            "content": {
                "market_trace": {
                    "trace": {"confidence": "high"},
                    "snapshot": {"a_share": {"sectors": []}},
                }
            },
        }

    async def list_analysis_reports(self, report_type: str, report_date: str):
        return []


@pytest.mark.asyncio
async def test_brief_has_no_lineage() -> None:
    brief = await build_brief("evening", "2026-11-30", api=FakeApi())
    item = brief["items"][0]
    assert "lineage" not in item
    assert "judgment_id" not in item
    assert "parent_judgment_ids" not in item
    assert "relation" not in item
