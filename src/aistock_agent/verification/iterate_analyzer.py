"""迭代分析引擎 — 阈值判断 + 文件 I/O + LLM 偏差分析

从 ``agents/workers/iterate.py`` 迁出，包含：
- ``check_thresholds``：4 维度硬编码阈值判断
- ``build_scorecard``：四维确定性评分卡
- 文件读写（snapshot / rolling_stats / 报告摘录 / 归档）
- ``analyze``：一次完整的三时段迭代分析流水线

任务 3（2026-12-14）：一次触发同时评晨报、午报、晚报三份**简报**（不评播报稿）
- 晨报沿用既有 snapshot（板块匹配与 LLM 评估建快照时已完成）→ 评分口径与改前一致；
- 午报（``midday``）/ 晚报（``brief_evening``）读库里成品，复用同一套板块匹配与
  四维阈值判据（不改判据），没有 SECTOR_LIST 标记块时用板块词表包含扫描取板块；
- 输出 ``by_slot``（按时段）+ ``cross_slot``（跨时段对比）；任一时段缺失只标
  ``not_ready``（不给 0 分评分卡），其余时段照常出结果。
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.domain.attribution.snapshot_builder import (
    extract_sectors_from_text,
    llm_evaluate_dimensions,
    load_sector_aliases,
    match_sectors_code_level,
)
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.iterate import ITERATE_PROMPT
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.utils.dict_helpers import get_nested_dict, get_num
from aistock_agent.utils.report_parser import parse_report_content

logger = structlog.get_logger()

# 存储路径
SNAPSHOT_DIR = Path("docs/agent-outputs/snapshots")
ROLLING_STATS_FILE = Path("docs/agent-outputs/rolling_stats.json")
ITERATE_OUTPUT_DIR = Path("docs/agent-outputs/iterate")

# 三时段（任务 3）：评简报，不评播报稿（midday_broadcast / broadcast_evening 是改写版）
SLOTS: tuple[str, ...] = ("morning", "midday", "evening")
SLOT_REPORT_TYPES: dict[str, str] = {
    "morning": "morning",
    "midday": "midday",
    "evening": "brief_evening",
}
SLOT_LABELS: dict[str, str] = {"morning": "晨报", "midday": "午报", "evening": "晚报"}
SLOT_PROMPT_TARGETS: dict[str, str] = {
    "morning": "morning_prompt",
    "midday": "midday_prompt",
    "evening": "evening_prompt",
}
_DIMENSION_ORDER: tuple[str, ...] = (
    "dimension_1",
    "dimension_2",
    "dimension_3",
    "dimension_4",
)


def check_thresholds(
    snapshot: dict[str, object],
    rolling: dict[str, object],
) -> list[str]:
    """阈值判断（代码硬编码，LLM 不可改）

    阈值规则（来自设计文档 section 6.3）：
    | 维度 | 触发条件 | 回看窗口 |
    |------|----------|----------|
    | 维度一 | hit_rate < 0.5 或 new_coverage_rate > 0.4 | MA5 |
    | 维度二 | abs(mean_deviation) > 3 或 MA10均值偏差 > 1.5 | 当日 + MA10 |
    | 维度三 | attribution_match_rate < 0.3 | 当日 + MA5 |
    | 维度四 | MA20 bias > 0.15 | MA20 |

    Args:
        snapshot: 当日快照数据
        rolling: rolling_stats 数据

    Returns:
        触发的维度 key 列表（如 ["dimension_2", "dimension_4"]）
    """
    triggered: list[str] = []

    # 维度一：关注点重叠度
    dim1 = get_nested_dict(snapshot, "dimension_1_coverage")
    if get_num(dim1, "hit_rate", 1.0) < 0.5 or get_num(dim1, "new_coverage_rate", 0.0) > 0.4:
        triggered.append("dimension_1")

    # 维度二：方向-强度偏差
    dim2 = get_nested_dict(snapshot, "dimension_2_direction")
    ma10 = get_nested_dict(rolling, "ma10")
    dim2_dev = abs(get_num(dim2, "mean_deviation", 0.0))
    ma10_dev = abs(get_num(ma10, "mean_deviation", 0.0))
    if dim2_dev > 3 or ma10_dev > 1.5:
        triggered.append("dimension_2")

    # 维度三：归因一致性
    dim3 = get_nested_dict(snapshot, "dimension_3_attribution")
    if get_num(dim3, "attribution_match_rate", 1.0) < 0.3:
        triggered.append("dimension_3")

    # 维度四：情绪基调
    ma20 = get_nested_dict(rolling, "ma20")
    if abs(get_num(ma20, "sentiment_bias", 0.0)) > 0.15:
        triggered.append("dimension_4")

    return triggered


# 四个合法维度 key
_VALID_DIMENSIONS = frozenset({"dimension_1", "dimension_2", "dimension_3", "dimension_4"})

# 各维度的证据来源类型（静态标注，LLM 不产出此值）
_DIMENSION_EVIDENCE_KIND: dict[str, str] = {
    "dimension_1": "deterministic",  # hit_rate/new_coverage_rate 来自确定性统计
    "dimension_2": "llm_derived",    # mean_deviation 来自 LLM 偏差分析
    "dimension_3": "llm_derived",    # attribution_match_rate 依赖 LLM 归因
    "dimension_4": "llm_derived",    # sentiment_bias 来自 LLM 情绪判定
}


def build_scorecard(
    snapshot: dict[str, object],
    rolling: dict[str, object],
) -> dict[str, dict[str, object]]:
    """构建四维确定性评分卡（代码计算，LLM 不可改）

    无论是否触发阈值，评分卡始终包含全部四个维度，
    每个维度记录实际指标值、阈值描述、是否触发。

    Args:
        snapshot: 当日快照数据
        rolling: rolling_stats 数据

    Returns:
        四维评分卡 dict，key 为 dimension_1 ~ dimension_4，
        value 含 metrics / thresholds / triggered / evidence_kind 四个字段。
    """
    # 维度一：关注点重叠度
    dim1 = get_nested_dict(snapshot, "dimension_1_coverage")
    d1_hit_rate = get_num(dim1, "hit_rate", 1.0)
    d1_new_coverage = get_num(dim1, "new_coverage_rate", 0.0)

    # 维度二：方向-强度偏差
    dim2 = get_nested_dict(snapshot, "dimension_2_direction")
    ma10 = get_nested_dict(rolling, "ma10")
    d2_mean_dev = get_num(dim2, "mean_deviation", 0.0)
    d2_ma10_dev = get_num(ma10, "mean_deviation", 0.0)

    # 维度三：归因一致性
    dim3 = get_nested_dict(snapshot, "dimension_3_attribution")
    d3_match_rate = get_num(dim3, "attribution_match_rate", 1.0)

    # 维度四：情绪基调
    ma20 = get_nested_dict(rolling, "ma20")
    d4_sentiment_bias = get_num(ma20, "sentiment_bias", 0.0)

    return {
        "dimension_1": {
            "metrics": {"hit_rate": d1_hit_rate, "new_coverage_rate": d1_new_coverage},
            "thresholds": {"hit_rate_lt": 0.5, "new_coverage_rate_gt": 0.4},
            "triggered": d1_hit_rate < 0.5 or d1_new_coverage > 0.4,
            "evidence_kind": _DIMENSION_EVIDENCE_KIND["dimension_1"],
        },
        "dimension_2": {
            "metrics": {"mean_deviation": d2_mean_dev, "ma10_mean_deviation": d2_ma10_dev},
            "thresholds": {"mean_deviation_abs_gt": 3.0, "ma10_mean_deviation_abs_gt": 1.5},
            "triggered": abs(d2_mean_dev) > 3 or abs(d2_ma10_dev) > 1.5,
            "evidence_kind": _DIMENSION_EVIDENCE_KIND["dimension_2"],
        },
        "dimension_3": {
            "metrics": {"attribution_match_rate": d3_match_rate},
            "thresholds": {"attribution_match_rate_lt": 0.3},
            "triggered": d3_match_rate < 0.3,
            "evidence_kind": _DIMENSION_EVIDENCE_KIND["dimension_3"],
        },
        "dimension_4": {
            "metrics": {"ma20_sentiment_bias": d4_sentiment_bias},
            "thresholds": {"ma20_sentiment_bias_abs_gt": 0.15},
            "triggered": abs(d4_sentiment_bias) > 0.15,
            "evidence_kind": _DIMENSION_EVIDENCE_KIND["dimension_4"],
        },
    }


def _sanitize_llm_output(
    llm_result: dict[str, object],
    triggered: list[str],
    date_str: str,
    *,
    prompt_target: str | None = None,
) -> dict[str, object]:
    """清洗 LLM 输出：以确定性阈值为唯一真相，过滤/降级未触发维度内容。

    核心规则：
    - ``triggered_dimensions`` 始终用 ``check_thresholds()`` 的确定性结果覆盖
    - ``analysis`` 只允许包含已触发维度；未触发维度的分析降级到 ``observations``
    - ``optimization_suggestions`` 只保留基于已触发维度的建议；
      未触发维度的建议降级到 ``observations``
    - ``observations`` 为低优先级区域，明确标注来源维度和降级原因
    - ``prompt_target`` 传入时把保留建议的 ``target`` 统一归位到该时段 prompt
      （时段分析各评各的，建议不能混到别的时段；不传保持 LLM 原值）

    Args:
        llm_result: LLM 返回的 JSON-parsed dict
        triggered: ``check_thresholds()`` 的确定性触发维度列表
        date_str: 日期字符串
        prompt_target: 时段 prompt 目标（如 ``midday_prompt``）

    Returns:
        清洗后的 dict，结构兼容原有字段 + 新增 ``observations`` 字段
    """
    triggered_set = set(triggered)
    observations: list[dict[str, object]] = []

    # 始终以确定性结果覆盖 triggered_dimensions
    result: dict[str, object] = {
        "date": date_str,
        "status": "alert",
        "triggered_dimensions": triggered,
    }

    # --- 过滤 analysis：只保留已触发维度 ---
    raw_analysis = llm_result.get("analysis", {})
    clean_analysis: dict[str, object] = {}

    if isinstance(raw_analysis, dict):
        for key, value in raw_analysis.items():
            if key in triggered_set:
                clean_analysis[key] = value
            elif key in _VALID_DIMENSIONS:
                # 未触发维度的分析 → 降级到 observations
                observations.append({
                    "source": "analysis",
                    "dimension": key,
                    "content": value,
                    "note": f"{key} 未触发阈值，从 analysis 降级到 observations",
                    "priority": "low",
                })
            # 非法 key（非 dimension_*）直接丢弃

    result["analysis"] = clean_analysis

    # --- 过滤 optimization_suggestions ---
    raw_suggestions = llm_result.get("optimization_suggestions", [])
    clean_suggestions: list[object] = []

    if isinstance(raw_suggestions, list):
        for suggestion in raw_suggestions:
            if not isinstance(suggestion, dict):
                continue

            dim = suggestion.get("dimension")

            if isinstance(dim, str) and dim in triggered_set:
                # 明确标注了已触发维度 → 保留
                clean_suggestions.append(suggestion)
            elif isinstance(dim, str) and dim in _VALID_DIMENSIONS:
                # 明确标注了未触发维度 → 降级
                observations.append({
                    "source": "suggestion",
                    "dimension": dim,
                    "content": suggestion,
                    "note": f"{dim} 未触发阈值，从 suggestion 降级到 observations",
                    "priority": "low",
                })
            elif dim is None:
                # 没有标注维度 → 检查文本是否引用了未触发维度
                text = str(suggestion.get("suggestion", "")) + str(suggestion.get("evidence", ""))
                references_untriggered = any(
                    d in text for d in _VALID_DIMENSIONS if d not in triggered_set
                )
                if references_untriggered:
                    observations.append({
                        "source": "suggestion",
                        "dimension": "unknown",
                        "content": suggestion,
                        "note": "建议引用了未触发维度，从 suggestion 降级到 observations",
                        "priority": "low",
                    })
                else:
                    clean_suggestions.append(suggestion)
            else:
                # 其他情况（如 dimension 值非法）→ 保留，不阻断
                clean_suggestions.append(suggestion)

    if prompt_target:
        # 时段建议必须归属本时段 prompt：不改原 dict，产出副本
        clean_suggestions = [
            {**suggestion, "target": prompt_target}
            if isinstance(suggestion, dict)
            else suggestion
            for suggestion in clean_suggestions
        ]

    result["optimization_suggestions"] = clean_suggestions

    # --- observations（仅在有降级内容时出现）---
    if observations:
        result["observations"] = observations

    # --- 保留 LLM 可能返回的额外字段 ---
    for key in ("raw_text", "summary"):
        if key in llm_result:
            result[key] = llm_result[key]

    return result


def _display_text(content: Mapping[str, object]) -> tuple[str, str]:
    """只给无版本的旧双层报告补充版本，正文仍由公共解析器处理。"""
    if "schema_version" not in content and "display_report" in content:
        content = {**content, "schema_version": "2.0"}
    return parse_report_content(content)


def render_report_text(content: object) -> str:
    """把 DB 报告 content 渲染成可读文本（板块提取与 LLM 摘录共用）。

    支持三类成品：
    - 双层报告（晨报/午报等）：display_report 的 summary + details + podcast_brief；
    - ``brief.v1``（晚报 brief_evening）：逐条 ``items`` 的标题 + 结论；
    - ``review``：展示文本 + 归因摘要 + 领涨/领跌板块清单（每行 ``- 板块名``）。
    空报告、临时版和不可识别的内容均返回空串，避免把元数据当成正文。
    """
    if not isinstance(content, dict) or not content:
        return ""
    if content.get("provisional") or content.get("provisional_reason"):
        return ""
    parts: list[str] = []

    if content.get("schema_version") == "brief.v1":
        items = content.get("items")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                title = item.get("title")
                conclusion = item.get("conclusion")
                title_text = title.strip() if isinstance(title, str) else ""
                conclusion_text = conclusion.strip() if isinstance(conclusion, str) else ""
                if title_text and conclusion_text:
                    parts.append(f"{title_text}：{conclusion_text}")
                elif conclusion_text or title_text:
                    parts.append(conclusion_text or title_text)
    else:
        display_text, podcast_brief = _display_text(content)
        if display_text:
            parts.append(display_text)
        if podcast_brief:
            parts.append(podcast_brief)

    market_trace = content.get("market_trace")
    if isinstance(market_trace, dict):
        trace = market_trace.get("trace")
        if isinstance(trace, dict):
            attribution_summary = trace.get("attribution_summary")
            if isinstance(attribution_summary, str) and attribution_summary.strip():
                parts.append(attribution_summary.strip())
        snapshot = market_trace.get("snapshot")
        sectors: object = None
        if isinstance(snapshot, dict):
            a_share = snapshot.get("a_share")
            if isinstance(a_share, dict):
                sectors = a_share.get("sectors")
        if isinstance(sectors, dict):
            for key in ("top_gainers", "top_losers"):
                rows = sectors.get(key)
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if isinstance(row, dict):
                        name = row.get("name")
                        if isinstance(name, str) and name.strip():
                            parts.append(f"- {name.strip()}")

    return "\n".join(parts).strip()


def _sector_vocabulary(extra: Sequence[str]) -> list[str]:
    """板块词表：别名字典（标准名 + 别名）+ 复盘清单，按长度降序（长名优先）。"""
    names: set[str] = set()
    try:
        aliases = load_sector_aliases()
    except Exception:  # noqa: BLE001 — 字典加载失败按无字典降级
        logger.warning("sector_alias_vocab_load_failed", exc_info=True)
        aliases = {}
    for standard, alias_list in aliases.items():
        if isinstance(standard, str) and standard.strip():
            names.add(standard.strip())
        if isinstance(alias_list, list):
            for alias in alias_list:
                if isinstance(alias, str) and alias.strip():
                    names.add(alias.strip())
    for name in extra:
        if isinstance(name, str) and name.strip():
            names.add(name.strip())
    return sorted(names, key=lambda item: (-len(item), item))


def scan_sectors_in_text(text: str, extra_vocab: Sequence[str] = ()) -> list[str]:
    """从自由文本里按板块词表做包含扫描（午报/晚报没有 SECTOR_LIST 标记块）。

    长名先登记，已被长名覆盖的短名不再重复计（如「半导体设备」命中后不再计「半导体」）；
    返回按首次出现位置排序，结果确定可复现。
    """
    if not text.strip():
        return []
    hits: list[tuple[int, str]] = []
    for name in _sector_vocabulary(extra_vocab):
        pos = text.find(name)
        while pos >= 0:
            if not any(
                start <= pos and pos + len(name) <= start + len(prev_name)
                for start, prev_name in hits
            ):
                # 每处长名都占位，只有真正独立出现的短名才可计入。
                hits.append((pos, name))
            pos = text.find(name, pos + 1)
    hits.sort(key=lambda item: (item[0], -len(item[1])))
    return list(dict.fromkeys(name for _, name in hits))


def build_slot_snapshot(
    slot: str,
    date_str: str,
    slot_text: str,
    review_text: str,
) -> dict[str, object]:
    """按时段现算四维快照 —— 板块匹配与 dim2/3/4 评估口径同 snapshot_builder。

    午报/晚报没有 SECTOR_LIST 标记块，板块清单用词表包含扫描（复盘清单并入词表，
    保证复盘提到的板块能被识别）；dim2/3/4 复用同一个 LLM 评估函数与评分标准，
    只把报告称呼换成该时段名，且不回写共享别名字典。
    """
    review_sectors = extract_sectors_from_text(review_text)
    if slot == "morning":
        slot_sectors = extract_sectors_from_text(slot_text) or scan_sectors_in_text(
            slot_text, review_sectors
        )
    else:
        slot_sectors = scan_sectors_in_text(slot_text, review_sectors)

    overlap, missing, over_focused = match_sectors_code_level(slot_sectors, review_sectors)
    hit_rate = len(overlap) / len(slot_sectors) if slot_sectors else 0.0
    new_coverage_rate = len(missing) / len(review_sectors) if review_sectors else 0.0

    evaluation = llm_evaluate_dimensions(
        slot_text[:3000],
        review_text[:3000],
        over_focused,
        missing,
        report_label=SLOT_LABELS.get(slot, slot),
        learn_aliases=False,
    )
    if "error" in evaluation:
        return {"error": "evaluation_failed"}
    return {
        "date": date_str,
        "slot": slot,
        "dimension_1_coverage": {
            "overlap_hits": overlap,
            "missing_in_morning": missing,
            "over_focused": over_focused,
            "hit_rate": round(hit_rate, 4),
            "new_coverage_rate": round(new_coverage_rate, 4),
        },
        "dimension_2_direction": evaluation["dimension_2"],
        "dimension_3_attribution": evaluation["dimension_3"],
        "dimension_4_sentiment": evaluation["dimension_4"],
    }


def _slot_prompt_target(slot: str) -> str:
    return SLOT_PROMPT_TARGETS.get(slot, f"{slot}_prompt")


def _slot_meta(slot: str, report_type: str, report_id: object) -> dict[str, object]:
    """时段元信息：报告类型、报告行 id（读不到为 None）、建议目标 prompt。"""
    valid_id = isinstance(report_id, int) and not isinstance(report_id, bool)
    return {
        "report_type": report_type,
        "report_id": report_id if valid_id else None,
        "target": _slot_prompt_target(slot),
    }


def _not_ready_slot(slot: str, report_type: str, report_id: object = None) -> dict[str, object]:
    """未就绪时段：只给状态与元信息，绝不给 0 分评分卡（未就绪 ≠ 0 分）。

    报告行不存在时不带 report_id；报告行存在但内容为空时带上 report_id 便于追溯。
    """
    entry: dict[str, object] = {
        "status": "not_ready",
        "report_type": report_type,
        "target": _slot_prompt_target(slot),
    }
    if isinstance(report_id, int) and not isinstance(report_id, bool):
        entry["report_id"] = report_id
    return entry


def _run_slot_analysis(
    *,
    slot: str,
    date_str: str,
    snapshot: dict[str, object],
    rolling: dict[str, object],
    slot_excerpt: str,
    review_excerpt: str,
    report_type: str,
    report_id: object,
    llm_evaluated: bool = False,
) -> dict[str, object]:
    """单时段评分：阈值判断 + 评分卡 + 触发时 LLM 偏差分析（判据同改前）。

    ``llm_called`` = 本次触发是否对该时段调用过 LLM（四维评估或偏差分析）：
    午/晚报现算快照时的四维评估（``llm_evaluated=True``）也算调用，即便未触发。
    """
    triggered = check_thresholds(snapshot, rolling)
    scorecard = build_scorecard(snapshot, rolling)
    entry: dict[str, object] = {
        "status": "normal",
        "summary": "今日无显著异常",
        "triggered_dimensions": [],
        "scorecard": scorecard,
        "analysis": {},
        "suggestions": [],
        "llm_called": llm_evaluated,
        **_slot_meta(slot, report_type, report_id),
    }
    if not triggered:
        return entry

    prompt = ITERATE_PROMPT.format(
        date=date_str,
        slot_label=SLOT_LABELS.get(slot, slot),
        slot_target=_slot_prompt_target(slot),
        triggered_dimensions=str(triggered),
        snapshot_json=json.dumps(snapshot, ensure_ascii=False, indent=2),
        rolling_stats_json=json.dumps(rolling, ensure_ascii=False, indent=2),
        slot_excerpt=slot_excerpt[:2000],
        review_excerpt=review_excerpt[:2000],
    )

    try:
        llm = get_deep_think()
        response = llm.invoke([
            SystemMessage(content="你是 AiStock 迭代分析助手。只读分析，不修改任何文件。"),
            HumanMessage(content=prompt),
        ])
    except Exception:
        logger.warning("iterate_slot_analysis_failed", date=date_str, slot=slot, exc_info=True)
        entry.update(status="alert", error="analysis_failed", llm_called=True,
                     summary="偏差分析暂不可用", triggered_dimensions=triggered)
        return entry

    raw_content = response.content if hasattr(response, "content") else str(response)
    content = raw_content if isinstance(raw_content, str) else str(raw_content)

    try:
        # strict=False：LLM 常在 JSON 字符串里输出未转义的裸换行（2026-12-25 午报实测），
        # 严格模式会整段解析失败、丢掉 analysis/suggestions → 降级为 raw_text
        llm_result = json.loads(content, strict=False)
    except json.JSONDecodeError:
        # LLM 输出非 JSON，包装为文本结果
        llm_result = {
            "date": date_str,
            "status": "alert",
            "analysis": {},
            "optimization_suggestions": [],
            "raw_text": content,
        }

    # 清洗 LLM 输出：以确定性阈值为唯一真相，过滤/降级未触发维度内容
    cleaned = _sanitize_llm_output(
        llm_result, triggered, date_str, prompt_target=_slot_prompt_target(slot)
    )
    entry["status"] = "alert"
    entry["summary"] = ""
    entry["llm_called"] = True
    entry["triggered_dimensions"] = cleaned["triggered_dimensions"]
    entry["analysis"] = cleaned.get("analysis", {})
    entry["suggestions"] = cleaned.get("optimization_suggestions", [])
    if "observations" in cleaned:
        entry["observations"] = cleaned["observations"]
    if "raw_text" in cleaned:
        entry["raw_text"] = cleaned["raw_text"]
    return entry


async def _fetch_report(report_type: str, date_str: str) -> dict[str, object] | None:
    """读库里的报告行；缺失/异常返回 None（由调用方决定是否未就绪，不抛错）。"""
    try:
        report = await node_api.get_analysis_report_quiet(report_type, date_str)
    except Exception:  # noqa: BLE001 — 读库失败按未就绪处理
        logger.warning(
            "iterate_slot_report_fetch_failed",
            report_type=report_type,
            date=date_str,
            exc_info=True,
        )
        return None
    if not isinstance(report, dict) or report.get("status", "completed") != "completed":
        return None
    if report.get("report_type", report_type) != report_type or report.get("provisional"):
        return None
    return report


def _read_excerpt_from_snapshot(snapshot: Mapping[str, object] | None, key: str) -> str:
    """按快照里的归档文件路径读报告文本（取不到返回空串）。"""
    if snapshot is None:
        return ""
    path = snapshot.get(key)
    return _read_report_excerpt(path if isinstance(path, str) else "")


def _slot_rolling(
    slot: str, date_str: str, current: dict[str, float],
) -> dict[str, object]:
    """午晚报只纳入本时段、本日前的有效观测和本次结果。同日重跑不重复计入。"""
    previous: list[dict[str, float]] = []
    for path in sorted(ITERATE_OUTPUT_DIR.glob("????-??-??.json"), reverse=True):
        if path.stem >= date_str:
            continue
        try:
            archived = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(archived, dict) or archived.get("date") != path.stem:
            continue
        row = get_nested_dict(get_nested_dict(archived, "by_slot"), slot)
        observation = get_nested_dict(row, "rolling_observation")
        if row.get("status") not in ("normal", "alert") or not all(
            type(observation.get(key)) in (int, float) and math.isfinite(get_num(observation, key, 0.0))
            for key in current
        ):
            continue
        previous.append({key: get_num(observation, key, 0.0) for key in current})
        if len(previous) >= 19:
            break
    records = [current, *previous]
    return {
        f"ma{window}": {
            key: sum(row[key] for row in records[:window]) / min(window, len(records))
            for key in current
        }
        for window in (5, 10, 20)
    }


async def _analyze_slot(
    slot: str,
    date_str: str,
    snapshot: dict[str, object] | None,
    rolling: dict[str, object],
) -> dict[str, object]:
    """单时段评估：晨报优先沿用既有快照；午报/晚报（及无快照时的晨报）读 DB 成品现算。"""
    report_type = SLOT_REPORT_TYPES[slot]

    if slot == "morning" and snapshot:
        # 晨报沿用既有快照（板块匹配与 LLM 评估建快照时已完成）→ 评分口径与改前一致
        morning_report = await _fetch_report(report_type, date_str)
        report_id = morning_report.get("id") if isinstance(morning_report, dict) else None
        if "error" in snapshot or "evaluation_error" in snapshot:
            return {**_not_ready_slot(slot, report_type, report_id), "error": "evaluation_failed"}
        return await asyncio.to_thread(
            _run_slot_analysis,
            slot=slot,
            date_str=date_str,
            snapshot=snapshot,
            rolling=rolling,
            slot_excerpt=_read_excerpt_from_snapshot(snapshot, "morning_file"),
            review_excerpt=_read_excerpt_from_snapshot(snapshot, "review_file"),
            report_type=report_type,
            report_id=report_id,
        )

    report = await _fetch_report(report_type, date_str)
    if report is None:
        return _not_ready_slot(slot, report_type)
    slot_text = render_report_text(report.get("content"))
    if not slot_text.strip():
        # 报告行存在但内容为空：带上 report_id 便于追溯（仍不给 0 分评分卡）
        return _not_ready_slot(slot, report_type, report.get("id"))

    # 复盘基准优先用快照里的复盘归档文本（与晨报同源），缺失再读 DB 复盘成品
    review_text = _read_excerpt_from_snapshot(snapshot, "review_file")
    if not review_text.strip():
        review_report = await _fetch_report("review", date_str)
        if review_report is not None:
            review_text = render_report_text(review_report.get("content"))
    if not review_text.strip():
        return _not_ready_slot(slot, report_type, report.get("id"))

    try:
        slot_snapshot = await asyncio.to_thread(
            build_slot_snapshot, slot, date_str, slot_text, review_text,
        )
    except Exception:
        logger.warning("iterate_slot_evaluation_failed", slot=slot, date=date_str, exc_info=True)
        slot_snapshot = {"error": "evaluation_failed"}
    if "error" in slot_snapshot:
        return {
            **_not_ready_slot(slot, report_type, report.get("id")),
            "error": "evaluation_failed", "llm_called": True,
        }
    observation = {
        "mean_deviation": get_num(get_nested_dict(slot_snapshot, "dimension_2_direction"), "mean_deviation", 0.0),
        "sentiment_bias": get_num(get_nested_dict(slot_snapshot, "dimension_4_sentiment"), "bias", 0.0),
    }
    if slot != "morning":
        rolling = await asyncio.to_thread(_slot_rolling, slot, date_str, observation)
    entry = await asyncio.to_thread(
        _run_slot_analysis,
        slot=slot,
        date_str=date_str,
        snapshot=slot_snapshot,
        rolling=rolling,
        slot_excerpt=slot_text,
        review_excerpt=review_text,
        report_type=report_type,
        report_id=report.get("id"),
        # build_slot_snapshot 内已调用 llm_evaluate_dimensions 做四维评估
        llm_evaluated=True,
    )
    entry["rolling_observation"] = observation
    return entry


def _scorecard_metric(entry: Mapping[str, object], dimension: str, metric: str) -> float | None:
    """从时段评分卡读单个指标（缺失/类型不符返回 None）。"""
    scorecard = entry.get("scorecard")
    if not isinstance(scorecard, Mapping):
        return None
    dim = scorecard.get(dimension)
    if not isinstance(dim, Mapping):
        return None
    metrics = dim.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    value = metrics.get(metric)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return round(float(value), 4)


def build_cross_slot(by_slot: Mapping[str, Mapping[str, object]]) -> dict[str, object]:
    """跨时段对比：同一指标三时段横向趋势（只含就绪时段）+ 确定性中文摘要（不调 LLM）。"""
    hit_rate_trend: dict[str, float] = {}
    new_coverage_trend: dict[str, float] = {}
    mean_deviation_trend: dict[str, float] = {}
    ready: list[str] = []
    for slot in SLOTS:
        entry = by_slot.get(slot)
        if not isinstance(entry, Mapping) or entry.get("status") not in {"normal", "alert"}:
            continue
        ready.append(slot)
        hit_rate = _scorecard_metric(entry, "dimension_1", "hit_rate")
        if hit_rate is not None:
            hit_rate_trend[slot] = hit_rate
        new_coverage = _scorecard_metric(entry, "dimension_1", "new_coverage_rate")
        if new_coverage is not None:
            new_coverage_trend[slot] = new_coverage
        mean_deviation = _scorecard_metric(entry, "dimension_2", "mean_deviation")
        if mean_deviation is not None:
            mean_deviation_trend[slot] = mean_deviation

    sentences: list[str] = []
    hit_slots = [slot for slot in SLOTS if slot in hit_rate_trend]
    for prev, cur in zip(hit_slots, hit_slots[1:]):
        prev_value = hit_rate_trend[prev]
        cur_value = hit_rate_trend[cur]
        delta = cur_value - prev_value
        if abs(delta) < 1e-9:
            sentences.append(f"{SLOT_LABELS[cur]}命中率 {cur_value:.2f} 与{SLOT_LABELS[prev]}持平")
        else:
            direction = "高于" if delta > 0 else "低于"
            sentences.append(
                f"{SLOT_LABELS[cur]}命中率 {cur_value:.2f} {direction}"
                f"{SLOT_LABELS[prev]} {prev_value:.2f}（{delta:+.2f}）"
            )
    if len(hit_slots) <= 1:
        sentences.append("仅一个时段就绪，暂无跨时段对比")
    not_ready = [SLOT_LABELS[slot] for slot in SLOTS if slot not in ready]
    if not_ready:
        sentences.append("未就绪：" + "、".join(not_ready))

    return {
        "summary": "；".join(sentences),
        "hit_rate_trend": hit_rate_trend,
        "new_coverage_rate_trend": new_coverage_trend,
        "mean_deviation_trend": mean_deviation_trend,
    }


async def analyze(date_str: str) -> dict[str, object]:
    """执行一次三时段迭代分析流水线（晨报 + 午报 + 晚报 各一份简报）。

    流程：读快照/滚动指标 → 逐时段评估（缺失只标 not_ready）→ 组装 by_slot +
    cross_slot → 归档。全部时段未就绪返回 skip（与改前缺快照同口径），不归档。
    顶层 status / triggered_dimensions 为各时段聚合，保持受控 brief_summary 契约。
    """
    snapshot = _load_snapshot(date_str)
    rolling = _load_rolling_stats()

    by_slot: dict[str, dict[str, object]] = {}
    for slot in SLOTS:
        try:
            by_slot[slot] = await _analyze_slot(slot, date_str, snapshot, rolling)
        except Exception:
            logger.warning("iterate_slot_failed", date=date_str, slot=slot, exc_info=True)
            by_slot[slot] = {**_not_ready_slot(slot, SLOT_REPORT_TYPES[slot]), "error": "slot_failed"}

    ready = [slot for slot in SLOTS if by_slot[slot].get("status") in {"normal", "alert"}]
    if not ready:
        return {
            "date": date_str,
            "status": "skip",
            **({"slot_errors": by_slot} if any("error" in v for v in by_slot.values()) else {}),
            "summary": f"未找到 {date_str} 的快照数据，跳过迭代分析",
        }

    all_triggered: set[str] = set()
    for slot in SLOTS:
        dims = by_slot[slot].get("triggered_dimensions")
        if isinstance(dims, list):
            all_triggered.update(dim for dim in dims if isinstance(dim, str))
    triggered_union = [dim for dim in _DIMENSION_ORDER if dim in all_triggered]
    status = "alert" if triggered_union else "normal"

    result: dict[str, object] = {
        "date": date_str,
        "status": status,
        "triggered_dimensions": triggered_union,
        "by_slot": by_slot,
        "cross_slot": build_cross_slot(by_slot),
    }
    if status == "normal":
        result["summary"] = "今日无显著异常"
    _archive_iterate(result, date_str)
    return result


def _load_snapshot(date_str: str) -> dict[str, object] | None:
    """加载当日快照"""
    filepath = SNAPSHOT_DIR / f"{date_str}.json"
    if not filepath.exists():
        return None
    try:
        data: dict[str, object] = json.loads(filepath.read_text(encoding="utf-8"))
        return data
    except Exception as e:
        logger.warning("load_snapshot_failed", date=date_str, error=str(e))
        return None


def _load_rolling_stats() -> dict[str, object]:
    """加载 rolling_stats"""
    default: dict[str, object] = {"ma5": {}, "ma10": {}, "ma20": {}}
    if not ROLLING_STATS_FILE.exists():
        return default
    try:
        data: dict[str, object] = json.loads(ROLLING_STATS_FILE.read_text(encoding="utf-8"))
        return data
    except Exception:
        return default


def _read_report_excerpt(filepath_str: str) -> str:
    """读取报告全文（截断由调用方处理）"""
    if not filepath_str:
        return ""
    filepath = Path(filepath_str)
    if not filepath.exists():
        return ""
    try:
        return filepath.read_text(encoding="utf-8")
    except Exception:
        return ""


def _archive_iterate(result: dict[str, object], date_str: str) -> None:
    """归档迭代报告"""
    try:
        ITERATE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        filepath = ITERATE_OUTPUT_DIR / f"{date_str}.json"
        filepath.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info("iterate_archived", path=str(filepath))
    except Exception as e:
        logger.warning("iterate_archive_failed", error=str(e))
