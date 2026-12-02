"""Sector Analyst Agent — 板块分析 · 层2编排

工具集：get_leader_stocks, get_capital_flow
"""

import hashlib

import structlog
from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.sector_report_artifact import (
    build_sector_report_artifact,
    render_sector_report_markdown,
)
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.sector import SECTOR_ANALYST_PROMPT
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

# C11 阶段 2：板块分析需要行情（资金/龙头）与衍生指标（板块预测）两类能力
TOOL_CAPABILITIES: tuple[str, ...] = ("quote", "indicator")


def _interactive_analysis_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("sector")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "sector", "interactive_analysis", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"sector:{report_date}:{digest}"


def _maybe_archive_sector_shadow(
    *, artifact: ReportArtifact, final_response: str, report_date: str
) -> None:
    """T07 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链文本 / candidate=ReportArtifact 渲染），不改变
    返回给用户的内容；任何异常只告警，绝不阻断板块分析主流程。
    """
    if _interactive_analysis_mode() != "shadow":
        return
    try:
        run_id = _shadow_run_id(report_date, final_response)
        candidate_status: ShadowStatus = (
            "valid" if artifact.status != "insufficient" else "insufficient"
        )
        envelope = ShadowComparisonEnvelope(
            feature_id="sector",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="sector",
            as_of=artifact.as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_sector_analyst",
                content_type="markdown",
                content=final_response or None,
            ),
            candidate=ShadowSide(
                variant="sector_report_v1",
                content_type="markdown",
                content=render_sector_report_markdown(artifact),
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
            profile="sector",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("sector_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "sector_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


def _build_artifact(
    *,
    final_response: str,
    tag_code: object,
    sector_name: object,
    report_date: str,
    messages: list[object],
) -> ReportArtifact:
    return build_sector_report_artifact(
        final_response=final_response,
        tag_code=str(tag_code or ""),
        sector_name=str(sector_name or ""),
        report_date=report_date,
        run_id=_shadow_run_id(report_date, final_response),
        messages=messages,
    )


async def run(state: AgentState) -> dict[str, object]:
    """板块分析：龙头筛选 + 资金动向

    tag_code（BK 码）由 escalate 解析后传入（D22/D24）；缺失时行为不变
    （回落 skill 由 escalate 处理，worker 侧不做回落逻辑）。
    """
    report_date = str(state.get("report_date") or shanghai_today().isoformat())
    tag_code = state.get("tag_code")
    # 注入目标板块上下文，避免 prompt 仅靠 messages 语义猜测板块
    system_content = SECTOR_ANALYST_PROMPT
    if tag_code:
        system_content = f"目标板块代码：{tag_code}（BK 码），分析该板块。\n\n{system_content}"

    try:
        llm = get_deep_think()
        tools = get_tools("sector", capabilities=TOOL_CAPABILITIES)
        agent = create_react_agent(llm, tools)

        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("sector_analyst"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=system_content),
                        *state.get("messages", [])[-5:],
                    ]
                }
            )

        messages = list(result.get("messages", []))
        final_response = extract_final_ai_response(messages)
        artifact = _build_artifact(
            final_response=final_response,
            tag_code=tag_code,
            sector_name=state.get("sector_name"),
            report_date=report_date,
            messages=messages,
        )
        _maybe_archive_sector_shadow(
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
            agent="sector_analyst",
            error=str(e),
            exc_info=True,
        )
        degraded = "板块分析暂时不可用，请稍后重试"
        artifact = _build_artifact(
            final_response=degraded,
            tag_code=tag_code,
            sector_name=state.get("sector_name"),
            report_date=report_date,
            messages=[],
        )
        _maybe_archive_sector_shadow(
            artifact=artifact, final_response=degraded, report_date=report_date
        )
        return {
            "final_response": degraded,
            "structured": artifact.model_dump(mode="json"),
        }
