"""风口龙头 Agent — 长短线风口趋势分析 · 层2编排

工具集：get_wind_leaders（从 sector_tools 注册到 wind_leader category）
模型：deep_think（多维度风口研判）
归档：docs/agent-outputs/wind_leader/YYYY-MM-DD-HHMM-analysis.md
"""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.wind_leader_ranking import (
    build_wind_leader_ranking_artifact,
)
from aistock_agent.common.replay_mode import is_replay_mode
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.observability.logging import get_logger
from aistock_agent.prompts.workers.wind_leader import WIND_LEADER_ANALYST_PROMPT
from aistock_agent.research.contracts.artifact import ArtifactRelation, ParentStatus
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.research.lineage import ParentSpec, resolve_persisted_parents
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.data_guard import DataCheck, ensure_data_available
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.tools.registry import get_tools
from aistock_agent.utils.date import shanghai_now, shanghai_today
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.report_parser import (
    is_dual_layer_valid,
    parse_dual_layer_response,
    repair_dual_layer_with_llm,
)

logger = get_logger(__name__)

# 风口分析归档目录
WIND_LEADER_OUTPUT_DIR = Path("docs/agent-outputs/wind_leader")

# C11 阶段 2：风口龙头只依赖行情类工具（get_wind_leaders 打 quote 标签）
TOOL_CAPABILITIES: tuple[str, ...] = ("quote",)

#: wind 父可选（§5.7）：默认无上游，不发起读取；有 sector/event 上游时由调用方
#: 注入 spec。resolver 只认「报告内 judgment_id 与规范 ID 一致」，不认报告存在。
_WIND_LEADER_PARENT_SPECS: tuple[ParentSpec, ...] = ()


def _attach_wind_leader_lineage(
    content: dict[str, object],
    report_date: str,
    parent_judgment_ids: list[str],
    parent_status: ParentStatus,
    relation: ArtifactRelation | None,
) -> dict[str, object]:
    """落库前加性写入规范 ID / 父关系（§5.7/§5.8）。

    返回副本，不改 ``dual_layer_content``（影子 baseline）、``final_response``
    与 ``analysis_reports``；用户可见字段保持不变。
    """
    persisted = dict(content)
    persisted.setdefault("judgment_id", f"wind_leader:{report_date}")
    persisted.setdefault("artifact_id", f"ranking_wind_leader:{report_date}")
    persisted["parent_judgment_ids"] = list(parent_judgment_ids)
    persisted["parent_status"] = parent_status
    persisted["relation"] = relation
    return persisted


async def _resolve_wind_leader_lineage(
    report_date: str,
    *,
    specs: Sequence[ParentSpec] | None = None,
) -> tuple[list[str], ParentStatus, ArtifactRelation | None]:
    """解析可选父（sector/event）。

    - 无上游（默认 specs 为空）→ 空列表 + ``ok`` + ``relation=None``，不伪造
      ``parent_missing``（§5.7 规则 9）；
    - 上游已落库且 ID 一致 → 规范父 ID + ``ok`` + ``explain``；
    - 报告存在但 ID 缺失/不匹配/读取异常 → ``parent_missing``（不阻断落库）。
    """
    effective = _WIND_LEADER_PARENT_SPECS if specs is None else specs
    if not effective:
        return [], "ok", None

    resolution = await resolve_persisted_parents(report_date, effective)
    parents = list(resolution.parent_judgment_ids)
    if resolution.parent_status is None:
        return [], "ok", None
    if resolution.parent_status == "parent_missing":
        return parents, "parent_missing", None

    # 有父但无结构化快照：relation 只表达「解释上游」，不自写规则
    decision = select_relation(
        parent_judgment_ids=parents,
        current=JudgmentSnapshot(),
        parent=None,
        intent="explain",
        parent_available=True,
    )
    return parents, decision.parent_status, decision.relation


def _is_wind_leaders_empty(data: dict[str, object] | None) -> bool:
    """检查风口龙头数据是否为空"""
    if not data:
        return True
    sectors = data.get("hot_sectors")
    return not isinstance(sectors, list) or len(sectors) == 0


def _interactive_analysis_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("wind_leader")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "wind_leader", "interactive_analysis", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"wind_leader:{report_date}:{digest}"


async def _build_replay_structured(
    *, report_date: str, dual_layer_content: dict[str, object] | None
) -> dict[str, object]:
    """回放态结构化回传：payload → RankingArtifact（不依赖 LLM 与影子 flag）。

    只读切片数据；榜单缺失时返回 ``{"status": "insufficient"}``，让
    ``flag_gate`` 的退化证据保护 fail-closed，绝不用空榜单骗分。
    """
    payload: dict[str, object] | None = None
    try:
        payload = await node_api.get("/internal/wind-leaders")
    except Exception:  # noqa: BLE001 — 回放取数失败按缺失处理
        logger.warning("wind_leader_replay_payload_failed", exc_info=True)
    artifact = build_wind_leader_ranking_artifact(
        payload=payload,
        dual_layer_content=dual_layer_content,
        report_date=report_date,
        run_started_at=shanghai_now(),
        run_id=f"wind_leader:{report_date}:replay",
    )
    if artifact is None:
        return {"status": "insufficient"}
    return artifact.model_dump(mode="json")


async def _maybe_archive_wind_leader_shadow(
    *,
    final_response: str,
    dual_layer_content: dict[str, object] | None,
    report_date: str,
    insufficient: bool = False,
    dual_layer_degraded: bool = False,
) -> None:
    """WIND-01 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链输出 / candidate=RankingArtifact），不改变返回给
    用户的内容、不写数据库；任何异常只告警，绝不阻断风口主流程。
    """
    if _interactive_analysis_mode() != "shadow":
        return
    try:
        run_started_at = shanghai_now()
        payload: dict[str, object] | None = None
        if not insufficient:
            try:
                payload = await node_api.get("/internal/wind-leaders")
            except Exception:  # noqa: BLE001 — 取数失败按 insufficient 归档
                logger.warning("wind_leader_shadow_payload_failed", exc_info=True)

        seed = json.dumps(
            {
                "final_response": final_response,
                "payload": payload or {},
                "dual_layer": dual_layer_content or {},
                "insufficient": insufficient,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = _shadow_run_id(report_date, seed)
        artifact = (
            None
            if insufficient
            else build_wind_leader_ranking_artifact(
                payload=payload,
                dual_layer_content=dual_layer_content,
                report_date=report_date,
                run_started_at=run_started_at,
                run_id=run_id,
                dual_layer_degraded=dual_layer_degraded,
            )
        )

        if dual_layer_content:
            baseline = ShadowSide(
                variant="legacy_wind_leader",
                content_type="dual_layer",
                content=dict(dual_layer_content),
            )
        else:
            baseline = ShadowSide(
                variant="legacy_wind_leader",
                content_type="markdown",
                content=final_response or None,
            )

        if artifact is not None:
            candidate = ShadowSide(
                variant="wind_leader_ranking_v1",
                content_type="json",
                content=artifact.model_dump(mode="json"),
                status="valid",
            )
            evidence_count = len(artifact.items)
            as_of = artifact.as_of.isoformat()
            notes = [f"status={artifact.status}", f"items={len(artifact.items)}"]
        else:
            candidate = ShadowSide(
                variant="wind_leader_ranking_v1",
                content_type="json",
                content=None,
                status="insufficient",
            )
            evidence_count = 0
            as_of = run_started_at.isoformat()
            notes = ["insufficient: no usable items"]

        envelope = ShadowComparisonEnvelope(
            feature_id="wind_leader",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="wind_leader",
            as_of=as_of,
            baseline=baseline,
            candidate=candidate,
            token=None,
            timings=None,
            evidence_count=evidence_count,
            comparison={"changed": True, "notes": notes},
        )
        path = write_run_archive(
            profile="wind_leader",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("wind_leader_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "wind_leader_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


async def run(state: AgentState) -> dict[str, object]:
    """风口龙头分析：长短线热门板块 + 龙头股"""
    report_date = state.get("report_date") or shanghai_today().isoformat()
    if is_replay_mode():
        # D2 回放：只读切片 + 确定性适配，不跑 LLM（省 token、结果可重复）
        structured = await _build_replay_structured(
            report_date=report_date, dual_layer_content=None
        )
        return {
            "final_response": f"[replay] {json.dumps(structured, ensure_ascii=False)}",
            "structured": structured,
        }
    try:
        # 预检：确保风口龙头数据可用（scheduler 触发时，最多重试3次）
        # 用户实时请求不预检（避免等待），工具本身有空数据降级处理
        if state.get("trigger_source") == "scheduler":
            checks = [
                DataCheck(
                    check_path="/internal/wind-leaders",
                    refresh_path="/api/cn/wind-leaders/refresh",
                    empty_checker=_is_wind_leaders_empty,
                    name="wind_leaders",
                )
            ]
            if not await ensure_data_available(checks):
                logger.warning("wind_leader_data_unavailable_after_retries")
                degraded = "风口龙头分析暂时不可用：后端数据源为空，请稍后重试"
                await _maybe_archive_wind_leader_shadow(
                    final_response=degraded,
                    dual_layer_content=None,
                    report_date=report_date,
                    insufficient=True,
                )
                return {"final_response": degraded}

        llm = get_deep_think()
        tools = get_tools("wind_leader", capabilities=TOOL_CAPABILITIES)
        agent = create_react_agent(llm, tools)

        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("wind_leader_agent"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=WIND_LEADER_ANALYST_PROMPT),
                        *state.get("messages", [])[-5:],
                    ]
                }
            )

        final_response = extract_final_ai_response(result.get("messages", []))

        # 归档到文件（供后续复盘分析使用）
        dual_layer_content: dict[str, object] | None = None
        if final_response:
            _archive_wind_leader(final_response)
            dual_layer_degraded = False
            # 持久化到数据库（scheduler 触发时，供 broadcast_agent 等下游读取）
            if state.get("trigger_source") == "scheduler":
                dual_layer_content = parse_dual_layer_response(final_response)
                if not is_dual_layer_valid(dual_layer_content):
                    logger.info("wind_leader_dual_layer_repair_attempt")
                    repaired = await repair_dual_layer_with_llm(final_response)
                    if repaired:
                        dual_layer_content = repaired
                        logger.info("wind_leader_dual_layer_repair_success")
                    else:
                        # repair 失败时不持久化无效结构，避免前端展示空页面
                        # 降级：用 LLM 原文填充 summary，保证前端能渲染
                        logger.warning("wind_leader_dual_layer_repair_failed_fallback_to_text")
                        dual_layer_degraded = True
                        dual_layer_content = {
                            "display_report": {
                                "summary": "风口龙头分析（结构异常，详见下文）",
                                "details": final_response,
                            },
                            "podcast_brief": "",
                            "schema_version": "2.0",
                        }
                # §5.8：落库前写规范 ID + 可选父；只写副本，旧链内存对象不变
                parents, parent_status, relation = await _resolve_wind_leader_lineage(
                    report_date
                )
                await node_api.save_analysis_report(
                    report_type="wind_leader",
                    report_date=report_date,
                    data_source="wind_leader_agent",
                    content=_attach_wind_leader_lineage(
                        dual_layer_content,
                        report_date,
                        parents,
                        parent_status,
                        relation,
                    ),
                )
            else:
                # 交互请求无落库，但仍解析旧链结构供影子对比
                dual_layer_content = parse_dual_layer_response(final_response)
            await _maybe_archive_wind_leader_shadow(
                final_response=final_response,
                dual_layer_content=dual_layer_content,
                report_date=report_date,
                dual_layer_degraded=dual_layer_degraded,
            )

        # 写入 analysis_reports 供 broadcast_agent 使用
        return {
            "final_response": final_response,
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                "wind_leader": final_response,
            },
        }
    except Exception as e:
        logger.error("agent_run_failed", agent="wind_leader", error=str(e), exc_info=True)
        degraded = "风口龙头分析暂时不可用，请稍后重试"
        await _maybe_archive_wind_leader_shadow(
            final_response=degraded,
            dual_layer_content=None,
            report_date=report_date,
            insufficient=True,
        )
        return {"final_response": degraded}


def _archive_wind_leader(content: str) -> None:
    """将风口分析报告归档到文件（供后续复盘分析使用）"""
    try:
        WIND_LEADER_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d-%H%M")
        filepath = WIND_LEADER_OUTPUT_DIR / f"{timestamp}-analysis.md"
        filepath.write_text(content, encoding="utf-8")
        logger.info("wind_leader_archived", path=str(filepath))
    except Exception as e:
        # 归档失败不阻塞主流程
        logger.warning("wind_leader_archive_failed", error=str(e))
