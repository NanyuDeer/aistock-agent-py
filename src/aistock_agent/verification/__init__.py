"""层6 离线调优 — 到期验证、验证评分、错误标签与方法候选。

组成：
- 阶段1 从 services/ 迁入：prediction_validator / prediction_stats /
  condition_met_judge / iterate_analyzer
- 2026-11-28 从 brain_v4/verification 实体化：error_tags / verifier
  （brain_v4 后续删除，此处为唯一实现）

到期验证只追加记录，绝不修改原 judgment，也绝不用验证结果反向改写研究账本。
本层不参与在线运行时推理。
"""

from .error_tags import ErrorTag, classify_error
from .verifier import (
    ObservedOutcome,
    VerificationRecord,
    VerificationVerdict,
    Verifier,
    verify_judgment,
)

__all__ = [
    "ErrorTag",
    "ObservedOutcome",
    "VerificationRecord",
    "VerificationVerdict",
    "Verifier",
    "classify_error",
    "verify_judgment",
]
