"""研究内核验证学习层 —— 从 brain_v4 复用错误标签分类（不复制）。

P2 只落地 3 个核心标签（direction_wrong / cause_wrong / overconfidence），
其余标签（timing/magnitude/missed_variable/…）待对齐口径后再扩展。
"""

from aistock_agent.research.verification.error_tags import (
    ErrorAxis,
    ErrorTag,
    classify_attribution_errors,
    classify_error,
    classify_error_axes,
    ordered_tags,
)

# P4 到期验证桥接（import 不复制）：brain_v4 的 verify_judgment / Verifier /
# ObservedOutcome / VerificationRecord，供验证学习闭环复用。与上方 P2 的错误标签
# 接入层并列，不互相覆盖。
from aistock_agent.brain_v4.verification import (
    ObservedOutcome,
    VerificationRecord,
    Verifier,
    verify_judgment,
)
from aistock_agent.brain_v4.verification.verifier import VerificationVerdict

# 口径 5（2026-11-28 定案）：RAG 双路检索式错误反思（方向轴 + 自由诊断 + 方法卡召回）。
from aistock_agent.research.verification.error_retrieval import (
    ErrorDiagnosis,
    MethodCardHit,
    axis_match_score,
    filter_applicable,
    generate_diagnosis,
    retrieve_method_candidates,
    text_match_score,
)

__all__ = [
    "ErrorTag",
    "ErrorAxis",
    "classify_error",
    "ordered_tags",
    "classify_attribution_errors",
    "classify_error_axes",
    "ObservedOutcome",
    "VerificationRecord",
    "VerificationVerdict",
    "Verifier",
    "verify_judgment",
    "ErrorDiagnosis",
    "MethodCardHit",
    "axis_match_score",
    "filter_applicable",
    "generate_diagnosis",
    "retrieve_method_candidates",
    "text_match_score",
]
