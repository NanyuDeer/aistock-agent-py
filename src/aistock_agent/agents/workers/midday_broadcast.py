"""午报播报 Agent — 盘中报双人播报（音频）生成 · 层2编排

方案 A：读取已落库的 midday 报告 → deep_think 生成 host+analyst 双人对话 →
调 app-api ``/internal/midday/generate-audio`` 合成 MP3 → audio_path 回填到
**同一份** midday 报告 ``content.audio_path``（前端经 ``/api/agent/report/midday/:date``
读取，见 docs/superpowers/plans/2026-08-24-midday-broadcast-audio.md）。

触发：scheduler 12:15（``_run_midday_broadcast_task``，持 ``_midday_llm_semaphore``，H3 错峰）。
本链路**不持久化独立广播报告**（不产 broadcast_midday），只向目标 midday 报告回填 audio_path，
不与 morning/broadcast_morning 混入（H1）。失败不静默：WARNING + 可观测，不落损坏 audio_path。
"""

import hashlib
import json
from collections.abc import Mapping

import structlog
from langchain_core.messages import SystemMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.broadcast import _parse_dialogue
from aistock_agent.agents.workers.midday_broadcast_dual_layer import (
    build_midday_dual_layer,
)
from aistock_agent.common.replay_mode import is_replay_mode
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.midday_broadcast import MIDDAY_BROADCAST_ANALYST_PROMPT
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
    ShadowStatus,
)
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.utils.date import is_trading_day, shanghai_today
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.report_parser import extract_display_report, extract_podcast_brief

logger = structlog.get_logger()

# podcast_brief 缺失时降级读 display_report.details 前 500 字（与 broadcast.py 同语义）
_MIDDAY_BRIEF_CAP = 500


def _join_text_list(value: object) -> str:
    """列表 → 「、」连接的非空文本；非列表/空列表返回空串。"""
    if not isinstance(value, list):
        return ""
    items: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            items.append(text)
    return "、".join(items)


def _judgment_brief(content: Mapping[str, object]) -> str:
    """优先用结构化 midday_judgment 拼播报素材（减少文本漂移）。"""
    judgment = content.get("midday_judgment")
    if not isinstance(judgment, Mapping):
        return ""
    parts: list[str] = []
    primary = judgment.get("primary_cause")
    if isinstance(primary, str) and primary.strip():
        parts.append(f"主因：{primary.strip()}")
    for label, key in (
        ("驱动", "key_drivers"),
        ("机会", "opportunities"),
        ("风险", "risks"),
    ):
        joined = _join_text_list(judgment.get(key))
        if joined:
            parts.append(f"{label}：{joined}")
    return "；".join(parts)


def _extract_midday_brief(report: object) -> str:
    """从 midday 报告 content 提取播报素材。

    midday_judgment 优先（结构化、少漂移）；其次 podcast_brief（150-200 字）；
    再降级 display_report.details（截前 500 字）。返回空串表示无可播报素材。
    """
    if not isinstance(report, dict):
        return ""
    content = report.get("content")
    if not isinstance(content, dict):
        return ""
    judgment = _judgment_brief(content)
    if judgment:
        return judgment[:_MIDDAY_BRIEF_CAP]
    brief = extract_podcast_brief(content).strip()
    if brief:
        return brief
    display = extract_display_report(content).strip()
    if not display:
        return ""
    return display[:_MIDDAY_BRIEF_CAP]


def _briefing_contract_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("midday_broadcast")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "midday_broadcast", "briefing_contract", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"midday_broadcast:{report_date}:{digest}"


def _maybe_archive_shadow(
    *,
    dialogue_text: str,
    dialogue: list[dict[str, str]],
    midday_report: dict[str, object] | None,
    audio_path: str | None,
    report_date: str,
) -> None:
    """T06 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链双人对话 / candidate=DualLayerScript），不改变
    音频回填与返回文本；任何异常只告警，绝不阻断播报主流程。
    """
    if _briefing_contract_mode() != "shadow":
        return
    try:
        seed = json.dumps(
            {"dialogue": dialogue, "report": midday_report, "audio_path": audio_path},
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = _shadow_run_id(report_date, seed)
        artifact = build_midday_dual_layer(
            dialogue_text=dialogue_text,
            dialogue=dialogue,
            midday_report=midday_report,
            audio_path=audio_path,
            report_date=report_date,
            run_id=run_id,
        )
        candidate_status: ShadowStatus = (
            "insufficient" if artifact.status == "insufficient" else "valid"
        )
        envelope = ShadowComparisonEnvelope(
            feature_id="midday_broadcast",
            report_date=report_date,
            slot="mid",
            run_id=run_id,
            profile="midday_broadcast",
            as_of=artifact.as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_midday_broadcast",
                content_type="json",
                content={
                    "dialogue": dialogue,
                    "audio_path": audio_path,
                },
            ),
            candidate=ShadowSide(
                variant="midday_broadcast_dual_layer_v1",
                content_type="dual_layer",
                content=artifact.model_dump(mode="json"),
                status=candidate_status,
            ),
            token=None,
            timings=None,
            evidence_count=len(artifact.evidence_ids),
            comparison={
                "changed": True,
                "notes": [
                    f"status={artifact.status}",
                    f"parent_status={artifact.parent_status}",
                ],
            },
        )
        path = write_run_archive(
            profile="midday_broadcast",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info(
            "midday_broadcast_judgment_shadow", path=str(path), report_date=report_date
        )
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "midday_broadcast_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


async def _generate_dialogue(report_date: str, brief: str) -> list[dict[str, str]]:
    """deep_think 生成 host+analyst 双人对话（来源字节契约同 broadcast.v1 dialogue）。"""
    from datetime import date

    try:
        today_cn = date.fromisoformat(report_date).strftime("%Y年%m月%d日")
    except ValueError:
        today_cn = report_date
    prompt = MIDDAY_BROADCAST_ANALYST_PROMPT.replace("{{DATE}}", today_cn).replace(
        "{{MIDDAY_BRIEF}}", brief
    )
    llm = get_deep_think()
    response = await llm.ainvoke(
        [
            SystemMessage(content=prompt),
            {"role": "user", "content": "生成今日午报播报"},
        ]
    )
    dialogue_text = extract_final_ai_response([response])
    return _parse_dialogue(dialogue_text)


async def run(state: AgentState) -> dict[str, object]:
    """午报播报生成：读 midday → deep_think 双人对话 → 生成音频回填 audio_path。

    顶层 try-catch（降级不抛）：任何异常返回降级文本 + WARNING，不落损坏 audio_path。
    """
    try:
        report_date = str(state.get("report_date") or shanghai_today().isoformat())

        from datetime import date

        try:
            rdate = date.fromisoformat(report_date)
        except ValueError:
            rdate = shanghai_today()
        if not is_trading_day(rdate):
            logger.info("midday_broadcast_skip_non_trading_day", date=report_date)
            return {
                "final_response": "今日为非交易日，午报播报不生成",
                "midday_broadcast": {"generated": False, "audio_path": None},
            }

        report = await node_api.get_analysis_report("midday", report_date)
        brief = _extract_midday_brief(report)
        if not brief:
            logger.warning("midday_broadcast_material_missing", report_date=report_date)
            _maybe_archive_shadow(
                dialogue_text="",
                dialogue=[],
                midday_report=report,
                audio_path=None,
                report_date=report_date,
            )
            return {
                "final_response": "午报播报：素材暂不可用",
                "midday_broadcast": {"generated": False, "audio_path": None},
                "structured": build_midday_dual_layer(
                    dialogue_text="",
                    dialogue=[],
                    midday_report=report,
                    audio_path=None,
                    report_date=report_date,
                    run_id=_shadow_run_id(report_date, "material_missing"),
                ).model_dump(mode="json"),
            }

        dialogue = await _generate_dialogue(report_date, brief)
        dialogue_text = json.dumps(dialogue, ensure_ascii=False) if dialogue else ""
        if not dialogue:
            logger.warning("midday_broadcast_dialogue_empty", report_date=report_date)
            _maybe_archive_shadow(
                dialogue_text="",
                dialogue=[],
                midday_report=report,
                audio_path=None,
                report_date=report_date,
            )
            return {
                "final_response": "午报播报生成暂时不可用",
                "midday_broadcast": {"generated": False, "audio_path": None},
                "structured": build_midday_dual_layer(
                    dialogue_text="",
                    dialogue=[],
                    midday_report=report,
                    audio_path=None,
                    report_date=report_date,
                    run_id=_shadow_run_id(report_date, "dialogue_empty"),
                ).model_dump(mode="json"),
            }

        # 回放态：不触网、不合成音频；仍产出可评分的 DualLayerScript（audio 缺失 → partial）。
        audio_path: str | None = None
        if not is_replay_mode():
            audio_data = await node_api.post(
                "/internal/midday/generate-audio",
                {"date": report_date, "dialogue": dialogue},
                timeout=300.0,
            )
            raw_audio_path = audio_data.get("audio_path") if audio_data else None
            audio_path = (
                raw_audio_path if isinstance(raw_audio_path, str) and raw_audio_path else None
            )

        _maybe_archive_shadow(
            dialogue_text=dialogue_text,
            dialogue=dialogue,
            midday_report=report,
            audio_path=audio_path,
            report_date=report_date,
        )
        structured = build_midday_dual_layer(
            dialogue_text=dialogue_text,
            dialogue=dialogue,
            midday_report=report,
            audio_path=audio_path,
            report_date=report_date,
            run_id=_shadow_run_id(report_date, dialogue_text),
        ).model_dump(mode="json")

        if not audio_path:
            logger.warning("midday_broadcast_audio_failed", report_date=report_date)
            return {
                "final_response": (
                    "午报播报（回放：音频生成跳过）"
                    if is_replay_mode()
                    else "午报播报生成暂时不可用"
                ),
                "midday_broadcast": {"generated": False, "audio_path": None},
                "structured": structured,
            }

        logger.info(
            "midday_broadcast_succeeded",
            report_date=report_date,
            audio_path=audio_path,
        )
        return {
            "final_response": f"午报播报已生成：{audio_path}",
            "midday_broadcast": {"generated": True, "audio_path": audio_path},
            "structured": structured,
        }
    except Exception as e:  # noqa: BLE001
        # H5 降级不静默：WARNING/ERROR 可观测，不落损坏 audio_path
        logger.error(
            "midday_broadcast_agent_run_failed",
            agent="midday_broadcast",
            error=str(e),
            exc_info=True,
        )
        return {
            "final_response": "午报播报生成暂时不可用，请稍后重试",
            "midday_broadcast": {"generated": False, "audio_path": None},
        }
