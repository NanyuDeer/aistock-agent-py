"""stop_conditions 确定性检查节点（禁 LLM，B6 阶段 2）。

方法卡的 ``stop_conditions`` 以前只是 prompt 里的一句「证据不足就降级」，没有任何
代码检查——「证据不足降级」是句空话。本模块补上确定性闸门：读方法卡声明的
``CheckDecl`` → 调 ``checks.py`` 的算子 → 检查「证据不足是否真的没被当成 confirmed」。

纪律：

- **禁 LLM**：纯规则校验，不接收 llm 参数，不产生生成式内容；
- **只报不改**：裁决只由单写者 ``judgment_writer`` 写，本节点产出报告供调用方
  决策/告警，不直接改写 trace（避免第二个写者）；
- **失败可见**：任一检查失败 → 结构化失败项 + 明确的降级提示 + warning 日志。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import structlog

from aistock_agent.research.methods.checks import CheckResult, run_check
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)

logger = structlog.get_logger()

#: 声明检查失败时的确定性降级提示（供调用方 / 审计直接读）。
_DOWNGRADE_HINT = "证据不足或声明检查未通过：应降级为 hypothesis/insufficient 并复核归因，不强解释。"


@dataclass(frozen=True)
class StopCheckReport:
    """一次 stop_conditions 检查的完整报告。"""

    checked: int
    failures: tuple[CheckResult, ...] = ()
    skipped: tuple[CheckResult, ...] = ()
    checked_types: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """没有失败项即通过（skipped 不算失败：无链/旧卡/未注册类型）。"""
        return not self.failures

    @property
    def downgrade_hint(self) -> str:
        return _DOWNGRADE_HINT if self.failures else ""


def stop_check(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    card: Mapping[str, object] | None = None,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> StopCheckReport:
    """执行方法卡 ``stop_conditions`` 声明检查；无声明 → 空报告（放行）。

    Args:
        card: 方法卡（``load_method_card`` 的 dict 形态）；缺失/空 → 不检查。
        extra_sources: 检索证据登记表（与快照同属一个证据命名空间）。
    """
    raw_decls = (card or {}).get("stop_conditions")
    if not isinstance(raw_decls, list) or not raw_decls:
        return StopCheckReport(checked=0)

    results = [
        run_check(decl, trace, snapshot, extra_sources=extra_sources) for decl in raw_decls
    ]
    failures = tuple(result for result in results if not result.passed and not result.skipped)
    skipped = tuple(result for result in results if result.skipped)
    report = StopCheckReport(
        checked=len(results) - len(skipped),
        failures=failures,
        skipped=skipped,
        checked_types=tuple(result.check for result in results),
    )
    if failures:
        logger.warning(
            "review_stop_check_failed",
            failures=[f"{result.check}: {result.detail}" for result in failures],
            hint=report.downgrade_hint,
        )
    return report


__all__ = ["StopCheckReport", "stop_check"]
