"""stock → ReportArtifact 契约单测（T18 / STOCK-D1-01）。

失败预期（实现前）：
- `stock_report_artifact` 模块不存在（ModuleNotFoundError）；
- 即便存在，也没有 `judgment_id=stock:<date>:<symbol>` 与 insufficient 降级口径。
"""

from datetime import date
from types import SimpleNamespace

from aistock_agent.agents.workers.stock_report_artifact import (
    build_stock_report_artifact,
    render_stock_report_markdown,
)

_TRADE_DATE = "2026-12-01"
_SYMBOL = "600519"
_TOOL_MESSAGE = SimpleNamespace(
    name="get_quote",
    content="【贵州茅台】最新价: 1500.0 涨跌幅: 1.2%",
)
_AI_TEXT = (
    "# 贵州茅台（600519）\n\n"
    "## 行情\n收盘上涨 1.2%，量能温和放大。\n\n"
    "## 资金\n主力净流入 2 亿元，短线偏强。"
)


def _build(*, text: str = _AI_TEXT, messages: list[object] | None = None):
    return build_stock_report_artifact(
        final_response=text,
        symbol=_SYMBOL,
        report_date=_TRADE_DATE,
        run_id=f"stock:{_TRADE_DATE}:abc12345",
        messages=[_TOOL_MESSAGE] if messages is None else messages,
    )


def test_build_stock_report_artifact_contract() -> None:
    artifact = _build()

    assert artifact.artifact_id == f"report_stock:{_TRADE_DATE}:{_SYMBOL}"
    assert artifact.judgment_id == f"stock:{_TRADE_DATE}:{_SYMBOL}"
    assert artifact.profile == "stock"
    assert artifact.report_date == date(2026, 12, 1)
    assert artifact.status == "ok"
    assert artifact.confidence == "medium"
    assert artifact.evidence_ids
    assert artifact.evidence_ids[0].startswith("tool:get_quote:")
    assert artifact.parent_judgment_ids == []
    assert artifact.parent_status == "ok"
    assert artifact.relation is None
    assert artifact.title == "贵州茅台（600519）"
    assert artifact.sections
    assert artifact.sections[0].evidence_ids == artifact.evidence_ids
    assert artifact.schema_version == "report.v1"


def test_artifact_partial_without_tool_evidence() -> None:
    artifact = _build(messages=[])

    assert artifact.status == "partial"
    assert artifact.confidence == "low"
    assert artifact.evidence_ids == []


def test_artifact_insufficient_on_degraded_text() -> None:
    artifact = _build(text="个股分析暂时不可用，请稍后重试", messages=[])

    assert artifact.status == "insufficient"
    assert artifact.confidence == "low"
    assert artifact.evidence_ids == []
    assert artifact.title == "个股分析：600519"


def test_render_markdown_keeps_sections() -> None:
    text = render_stock_report_markdown(_build())

    assert text.startswith("# 贵州茅台（600519）")
    assert "## 行情" in text
    assert "## 资金" in text
    assert "status=" not in text
