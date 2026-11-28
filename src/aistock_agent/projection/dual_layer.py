"""双层输出（display_report + podcast_brief）公共函数 — 从 morning 迁出统一收口。

职责：
- 构建 / 校验 / 降级检测 display_report + podcast_brief 双层结构。
- 供 morning / midday 等 briefing worker 复用（读侧提取在 utils/report_parser.py）。

零行为变化：函数逻辑逐字迁自 ``agents/workers/morning.py``，只改命名（去下划线前缀）。
"""

from __future__ import annotations

import json

import structlog

logger = structlog.get_logger()

# 播报摘要不满足 150-200 字时的可识别降级文案
PODCAST_BRIEF_FALLBACK = "晨报播报摘要暂不可用，请查看完整报告获取详细信息。"
PODCAST_BRIEF_MIN = 150
PODCAST_BRIEF_MAX = 200


def ensure_dual_layer(text: str) -> dict[str, object]:
    """确保缓存/存储的报告为双层结构。

    向后兼容 schema_version 1.0（纯文本）：
    - 如果 text 是包含 display_report 的 JSON，返回标准化后的双层 dict
    - 如果 text 是纯文本（旧格式），包装为双层，schema_version="1.0"
    """
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            display = parsed.get("display_report")
            if isinstance(display, dict):
                brief = parsed.get("podcast_brief", "")
                brief_str = (
                    brief if isinstance(brief, str) else (str(brief) if brief else "")
                )
                return {
                    "display_report": {
                        "summary": str(display.get("summary", "")),
                        "details": str(display.get("details", "")),
                        "stocks": (
                            display.get("stocks", [])
                            if isinstance(display.get("stocks"), list)
                            else []
                        ),
                        "risks": (
                            display.get("risks", [])
                            if isinstance(display.get("risks"), list)
                            else []
                        ),
                    },
                    "podcast_brief": brief_str,
                    "schema_version": str(parsed.get("schema_version", "2.0")),
                }
    except (json.JSONDecodeError, TypeError):
        pass

    # 纯文本 → 包装为双层（schema 1.0 兼容）
    return {
        "display_report": {
            "summary": "",
            "details": text,
            "stocks": [],
            "risks": [],
        },
        "podcast_brief": "",
        "schema_version": "1.0",
    }


def report_details(report: dict[str, object]) -> str:
    """从标准化报告中安全提取展示正文。"""
    display = report.get("display_report")
    if not isinstance(display, dict):
        return ""
    details = display.get("details")
    return details if isinstance(details, str) else str(details or "")


def validate_podcast_brief(brief: str | None) -> str:
    """校验播报摘要字数，不满足约束时智能截断或降级。

    - 150～200 字：直接通过
    - 超过 200 字：在句号/分号/逗号处截断到 200 字以内（尽量找 150+ 的断句点）
    - 不足 150 字或为空：返回降级文案
    """
    if not brief:
        return PODCAST_BRIEF_FALLBACK

    brief_len = len(brief)
    if PODCAST_BRIEF_MIN <= brief_len <= PODCAST_BRIEF_MAX:
        return brief

    # 超过上限：智能截断——在 200 字范围内找最近的句号/分号断句
    if brief_len > PODCAST_BRIEF_MAX:
        truncated = brief[:PODCAST_BRIEF_MAX]
        best_cut = -1
        for sep in ("。", "；"):
            last_sep = truncated.rfind(sep)
            if last_sep >= PODCAST_BRIEF_MIN and last_sep > best_cut:
                best_cut = last_sep
        if best_cut > 0:
            result = truncated[:best_cut + 1]
            logger.info(
                "podcast_brief_truncated",
                original_length=brief_len,
                truncated_length=len(result),
            )
            return result
        # 无合适断句点，硬截断到 200
        logger.info(
            "podcast_brief_truncated_hard",
            original_length=brief_len,
            truncated_length=PODCAST_BRIEF_MAX,
        )
        return truncated

    # 不足 150 字
    logger.warning("podcast_brief_too_short", length=brief_len)
    return PODCAST_BRIEF_FALLBACK


def build_dual_layer_report(
    display_report: dict[str, object] | None,
    podcast_brief: str | None,
    raw_text: str,
) -> dict[str, object]:
    """从 parse_event_output 结果构建双层报告。

    - 解析成功：schema_version="2.0"，校验 podcast_brief 字数
    - 解析失败：schema_version="1.0"，raw_text 作为 details，podcast_brief 降级
    """
    if display_report is not None:
        return {
            "display_report": {
                "summary": str(display_report.get("summary", "")),
                "details": str(display_report.get("details", "")),
                "stocks": (
                    display_report.get("stocks", [])
                    if isinstance(display_report.get("stocks"), list)
                    else []
                ),
                "risks": (
                    display_report.get("risks", [])
                    if isinstance(display_report.get("risks"), list)
                    else []
                ),
            },
            "podcast_brief": validate_podcast_brief(podcast_brief),
            "schema_version": "2.0",
        }

    # 解析失败 → 降级为 schema 1.0
    return {
        "display_report": {
            "summary": "",
            "details": raw_text,
            "stocks": [],
            "risks": [],
        },
        "podcast_brief": PODCAST_BRIEF_FALLBACK,
        "schema_version": "1.0",
    }


def is_degraded_report(report: dict[str, object]) -> bool:
    """检测报告是否为 LLM 解析失败的降级内容。

    判定规则（满足任一即视为降级）：
    1. display_report.details 包含已知降级文本 "Sorry, need more steps"
    2. schema_version="1.0" 且 details 长度 < 100（旧格式纯文本过短）
    3. schema_version="2.0" 但 stocks 和 risks 均为空（解析成功但内容缺失）
    4. display_report 字段缺失或类型异常（容错降级）

    被 persist_morning_report 和 morning.run 缓存写入前调用，避免降级内容污染数据库/缓存。
    """
    display = report.get("display_report")
    if not isinstance(display, dict):
        return True

    details = str(display.get("details", ""))
    if "Sorry, need more steps" in details:
        return True

    schema_version = str(report.get("schema_version", ""))

    # schema 1.0 且内容过短 → 降级
    if schema_version == "1.0" and len(details) < 100:
        return True

    # schema 2.0 且 details 过短 且 stocks 和 risks 都为空 → 降级
    # 晨报主要是宏观分析，可能确实没有具体股票代码和风险列表，不应仅凭 stocks/risks 为空就降级
    stocks = display.get("stocks", [])
    risks = display.get("risks", [])
    if schema_version == "2.0" and len(details) < 200 and not stocks and not risks:
        return True

    return False
