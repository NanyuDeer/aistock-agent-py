"""Stock Analyst Agent — 个股综合分析 · 层2编排

工具集：get_quote, get_capital_flow, get_profit_forecast, search_cls_news

T18 / STOCK-D1-01：在旧链文本之外确定性包装 ReportArtifact（1 档接入），
capability 默认 off；shadow 仅写影子档案，不改变用户可见输出。
"""

import hashlib

import structlog
from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.stock_report_artifact import (
    build_stock_report_artifact,
    render_stock_report_markdown,
)
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.stock import STOCK_ANALYST_PROMPT
from aistock_agent.research.contracts.artifact import ReportArtifact
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
    ShadowStatus,
)
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.tools.registry import get_tools
from aistock_agent.utils.date import shanghai_today
from aistock_agent.utils.message import extract_final_ai_response

logger = structlog.get_logger()

# C11 阶段 2：个股分析需要行情 + 基本面 + 新闻三类能力
TOOL_CAPABILITIES: tuple[str, ...] = ("quote", "fundamental", "news")


def _interactive_analysis_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("stock")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "stock", "interactive_analysis", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"stock:{report_date}:{digest}"


def _build_artifact(
    *,
    final_response: str,
    symbol: object,
    report_date: str,
    messages: list[object],
) -> ReportArtifact:
    return build_stock_report_artifact(
        final_response=final_response,
        symbol=str(symbol or ""),
        report_date=report_date,
        run_id=_shadow_run_id(report_date, final_response),
        messages=messages,
    )


def _maybe_archive_stock_shadow(
    *, artifact: ReportArtifact, final_response: str, report_date: str
) -> None:
    """T18 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链文本 / candidate=ReportArtifact 渲染），不改变
    返回给用户的内容；任何异常只告警，绝不阻断个股分析主流程。
    """
    if _interactive_analysis_mode() != "shadow":
        return
    try:
        run_id = _shadow_run_id(report_date, final_response)
        candidate_status: ShadowStatus = (
            "valid" if artifact.status != "insufficient" else "insufficient"
        )
        envelope = ShadowComparisonEnvelope(
            feature_id="stock",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="stock",
            as_of=artifact.as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_stock_analyst",
                content_type="markdown",
                content=final_response or None,
            ),
            candidate=ShadowSide(
                variant="stock_report_v1",
                content_type="markdown",
                content=render_stock_report_markdown(artifact),
                status=candidate_status,
            ),
            token=None,
            timings=None,
            evidence_count=len(artifact.evidence_ids),
            comparison={
                "changed": True,
                "notes": [
                    f"status={artifact.status}",
                    f"judgment_id={artifact.judgment_id}",
                ],
            },
        )
        path = write_run_archive(
            profile="stock",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("stock_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "stock_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


async def run(state: AgentState) -> dict[str, object]:
    """个股分析：行情 + 资金流向 + 机构预测 + 相关新闻"""
    symbol = state.get("symbol")
    if not symbol:
        return {"final_response": "请提供股票代码，例如：分析一下 600519"}

    report_date = str(state.get("report_date") or shanghai_today().isoformat())
    try:
        llm = get_deep_think()
        tools = get_tools("stock", capabilities=TOOL_CAPABILITIES)
        agent = create_react_agent(llm, tools)

        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("stock_analyst"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=STOCK_ANALYST_PROMPT),
                        *state.get("messages", [])[-5:],
                    ]
                }
            )

        messages = list(result.get("messages", []))
        final_response = extract_final_ai_response(messages)
        artifact = _build_artifact(
            final_response=final_response,
            symbol=symbol,
            report_date=report_date,
            messages=messages,
        )
        _maybe_archive_stock_shadow(
            artifact=artifact, final_response=final_response, report_date=report_date
        )

        return {
            "final_response": final_response,
            "structured": artifact.model_dump(mode="json"),
        }
    except Exception as e:
        # agent 层最后防线：捕获 LLM/Graph 框架异常（工具异常已被 safe_tool_call 降级）
        logger.error(
            "agent_run_failed",
            agent="stock_analyst",
            error=str(e),
            exc_info=True,
        )
        degraded = "个股分析暂时不可用，请稍后重试"
        artifact = _build_artifact(
            final_response=degraded,
            symbol=symbol,
            report_date=report_date,
            messages=[],
        )
        _maybe_archive_stock_shadow(
            artifact=artifact, final_response=degraded, report_date=report_date
        )
        return {
            "final_response": degraded,
            "structured": artifact.model_dump(mode="json"),
        }
