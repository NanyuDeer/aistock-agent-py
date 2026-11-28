"""错误标签接入层 —— 复用 brain_v4 的 ``classify_error``，映射到 iterate 归因评分。

约束（north-star / brain-v4 README）：
- **只 import 不复制** brain_v4 代码，分类逻辑以 ``brain_v4/verification/error_tags.py``
  为准（冻结）。
- P2 只落地 3 个核心标签：direction_wrong / cause_wrong / overconfidence。
  十类对齐口径（timing/magnitude/missed_variable/…）待讨论后扩展，不照搬 7 标签。

口径 5 演进（2026-11-28 定案，总纲 §7.15.1）：错误分类从「固定枚举」升级为
「**方向轴（ErrorAxis）+ 自由诊断文本**」。固定标签（ErrorTag）**保留兼容**
（下游 ScoreDetail.error_tags 仍在消费），新增方向轴 ``classify_error_axes`` 作为
RAG 双路召回的结构化过滤维度；轴命中由确定性信号兜底，AI 只负责生成诊断文本
（见 ``research/verification/error_retrieval.py``）。

本模块纯函数，不读系统时间、不触网、不修改输入。
"""

from __future__ import annotations

from typing import Literal

from aistock_agent.brain_v4.verification.error_tags import (
    ErrorTag,
    classify_error,
    ordered_tags,
)

#: GT 置信度（"high"/"medium"/"low"）→ classify_error 所需数值置信度。
#: brain_v4 的 overconfidence 语义 = "方向判错且置信度 >= high_confidence_threshold"。
#: iterate 的 GT 只有三档置信度字符串（无数值置信度），此处按 high=0.8（越过默认
#: 阈值 0.7）、medium=0.5、low=0.2 映射。未知/缺失置信度保守取 0.0（不触发 overconfidence）。
_CONFIDENCE_TO_FLOAT: dict[str, float] = {
    "high": 0.8,
    "medium": 0.5,
    "low": 0.2,
}

#: 驱动维命中不足的判定阈值（对齐 evaluator._build_gap_analysis 的 drivers_score < 0.25
#: 口径：驱动维满分 0.5，低于 0.25 即视为"主因没抓到"→ cause_wrong）。
_CAUSE_LOW_THRESHOLD = 0.25


def classify_attribution_errors(
    *,
    direction_present: bool,
    direction_score: float,
    drivers_present: bool,
    drivers_score: float,
    confidence: str | None,
    high_confidence_threshold: float = 0.7,
) -> tuple[ErrorTag, ...]:
    """从归因评分派生 3 个核心错误标签（P2）。

    派生口径（对齐 spec §3 改动 3）：
    - ``direction_wrong``：方向维参与且未命中（direction_score == 0）。
    - ``cause_wrong``：方向正确但驱动维命中不足（drivers_score < 0.25）。
      与 ``direction_wrong`` 互斥（复用 brain_v4 classify_error 语义）。
    - ``overconfidence``：方向判错且 GT 置信度为 high。

    维度不参与（GT direction=neutral / drivers=[] 被重归一化剔除）时视为
    "无该维度可判"，对应 match 为 True（不误标错误标签）。

    ``confidence`` 为 GT 的置信度字符串（"high"/"medium"/"low"）。注意：这是
    GT 侧置信度（当前 ScoreDetail 未捕获 agent 自报置信度），作为 overconfidence
    的代理；口径与 brain_v4"方向判错且置信度高"的语义一致。
    """
    direction_match = (not direction_present) or direction_score > 0
    cause_match = (not drivers_present) or drivers_score >= _CAUSE_LOW_THRESHOLD
    conf = _CONFIDENCE_TO_FLOAT.get(confidence or "", 0.0)
    return classify_error(
        direction_match=direction_match,
        cause_match=cause_match,
        confidence=conf,
        high_confidence_threshold=high_confidence_threshold,
    )


# ---------------------------------------------------------------------------
# 方向轴（ErrorAxis）——口径 5（2026-11-28 定案，总纲 §7.15.1）
# ---------------------------------------------------------------------------
# 错误分类从「固定枚举标签」升级为「方向轴 + 自由诊断文本」：
# - 方向轴是稳定、少而稳的结构化维度，用作 RAG 双路召回里的 metadata filter；
# - 轴命中由确定性信号兜底（本函数），AI 不负责「哪个轴错了」，只负责生成
#   具体诊断文本（见 error_retrieval.py）；
# - 固定标签（ErrorTag）保留兼容，不删除。

ErrorAxis = Literal[
    "direction",    # 方向判断
    "cause",        # 主因归因
    "magnitude",    # 量级/幅度
    "timing",       # 时机/拐点
    "evidence",     # 证据充分性
    "causality",    # 因果链/传导完整性
    "confidence",   # 置信度校准
    "scope",        # 覆盖范围/遗漏变量
]

#: 固定输出顺序，保证同一输入永远得到同一轴序列。
_AXIS_ORDER: tuple[ErrorAxis, ...] = (
    "direction",
    "cause",
    "magnitude",
    "timing",
    "evidence",
    "causality",
    "confidence",
    "scope",
)


def classify_error_axes(
    *,
    direction_present: bool,
    direction_score: float,
    drivers_present: bool,
    drivers_score: float,
    confidence: str | None,
    high_confidence_threshold: float = 0.7,
) -> tuple[ErrorAxis, ...]:
    """确定性信号 → 方向轴命中（不经 LLM），作为 RAG 双路召回的结构化过滤维度。

    派生口径与 ``classify_attribution_errors`` 同源，但不产出固定标签，只产出轴：
    - ``direction`` 轴：方向维参与且未命中（direction_score == 0）。
    - ``cause`` 轴：方向正确但驱动维命中不足（drivers_score < _CAUSE_LOW_THRESHOLD）。
    - ``confidence`` 轴：方向判错且 GT 置信度为 high（overconfidence 语义）。

    确定性信号当前只覆盖 direction/cause/confidence 三轴；magnitude/timing/evidence/
    causality/scope 的确定性信号留待方法卡评测补齐，暂由 AI 诊断文本补充。
    """
    found: set[ErrorAxis] = set()
    direction_wrong = direction_present and direction_score == 0
    if direction_wrong:
        found.add("direction")
    if drivers_present and drivers_score < _CAUSE_LOW_THRESHOLD:
        found.add("cause")
    conf = _CONFIDENCE_TO_FLOAT.get(confidence or "", 0.0)
    if direction_wrong and conf >= high_confidence_threshold:
        found.add("confidence")
    return tuple(axis for axis in _AXIS_ORDER if axis in found)


__all__ = [
    "ErrorTag",
    "classify_error",
    "ordered_tags",
    "classify_attribution_errors",
    "ErrorAxis",
    "classify_error_axes",
]
