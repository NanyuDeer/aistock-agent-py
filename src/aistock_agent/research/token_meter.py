"""token 记账与预算（T1，北极星 §3.8）。

为什么单独一层：P12 的教训是「统计为 0 的预算等于没有预算」——
`_record_tokens` 依赖的字段在真实路径下从未累计，于是 22.8 万 token 的 run
只有步数兜底。这里的原则：

- **拿不到用量就记 unknown，不虚报 0**（否则预算永远不触发）；
- 用量来源按可靠性排序：`usage_metadata` > `llm_output.token_usage`；
- 预算超限 **抛结构化异常**，由调用方决定降级方式（研究收尾 / 跳过回改 /
  裁决降级），不在这里替业务拍板；
- 按阶段记账：能回答「钱花在研究、裁决、反证、回改哪一步」。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog
from langchain_core.callbacks import BaseCallbackHandler

from aistock_agent.observability.langfuse_tracing import with_langfuse_callbacks

logger = structlog.get_logger()

#: 允许在预算的 1.2 倍内浮动（与 P12 一致：硬上限是护栏，不是精确值）
HARD_LIMIT_RATIO = 1.2


class TokenBudgetExceededError(RuntimeError):
    """某阶段累计 token 超出硬上限。调用方负责降级，不得静默吞掉。"""


@dataclass
class PhaseUsage:
    """一个阶段的用量。`unknown_calls` 是拿不到用量的调用次数（不参与预算）。"""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    calls: int = 0
    unknown_calls: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input": self.input_tokens,
            "output": self.output_tokens,
            "cache_read": self.cache_read_tokens,
            "calls": self.calls,
            "unknown_calls": self.unknown_calls,
        }


def extract_usage(payload: Any) -> tuple[int, int, int] | None:
    """从 LLMResult / AIMessage / dict 里取 ``(input, output, cache_read)``。

    取不到返回 None（调用方记 unknown），**不得用 0 冒充**。
    兼容三种形态：
    - ``AIMessage.usage_metadata``：``{input_tokens, output_tokens, input_token_details}``
    - ``LLMResult.llm_output["token_usage"]``：``{prompt_tokens, completion_tokens}``
    - 裸 dict（部分 provider 直接回 usage）
    """
    usage = getattr(payload, "usage_metadata", None)
    if not isinstance(usage, Mapping):
        llm_output = getattr(payload, "llm_output", None)
        if isinstance(llm_output, Mapping):
            usage = llm_output.get("token_usage") or llm_output.get("usage")
        elif isinstance(payload, Mapping):
            usage = payload
        else:
            usage = None
    if not isinstance(usage, Mapping):
        return None

    def _int(*keys: str) -> int | None:
        for key in keys:
            value = usage.get(key)
            if isinstance(value, int):
                return value
        return None

    input_tokens = _int("input_tokens", "prompt_tokens")
    output_tokens = _int("output_tokens", "completion_tokens")
    if input_tokens is None and output_tokens is None:
        return None
    details = usage.get("input_token_details")
    cache_read = 0
    if isinstance(details, Mapping):
        cached = details.get("cache_read")
        if isinstance(cached, int):
            cache_read = cached
    return (input_tokens or 0, output_tokens or 0, cache_read)


@dataclass
class TokenMeter:
    """run 级 token 账本：按阶段累计 + 硬上限。

    Args:
        name: 账本名（日志用，如 "review"）
        budget: 输入+输出总量硬上限；0 表示只观测不设限
    """

    name: str = "review"
    budget: int = 0
    phases: dict[str, PhaseUsage] = field(default_factory=dict)
    _current_phase: str = "run"

    @property
    def total_tokens(self) -> int:
        return sum(
            usage.input_tokens + usage.output_tokens for usage in self.phases.values()
        )

    @property
    def unknown_calls(self) -> int:
        return sum(usage.unknown_calls for usage in self.phases.values())

    @property
    def current_phase(self) -> str:
        return self._current_phase

    def usage(self, phase: str | None = None) -> PhaseUsage:
        key = phase or self._current_phase
        return self.phases.setdefault(key, PhaseUsage())

    @contextmanager
    def phase(self, phase: str) -> Iterator[None]:
        """切换当前阶段（嵌套时恢复到外层）。"""
        previous = self._current_phase
        self._current_phase = phase
        try:
            yield
        finally:
            self._current_phase = previous

    def record(self, payload: Any) -> None:
        """记录一次调用的真实用量；拿不到就记 unknown 并告警（不虚报）。"""
        usage = self.usage()
        usage.calls += 1
        parsed = extract_usage(payload)
        if parsed is None:
            usage.unknown_calls += 1
            logger.warning("token_usage_unavailable", meter=self.name, phase=self._current_phase)
            return
        input_tokens, output_tokens, cache_read = parsed
        usage.input_tokens += input_tokens
        usage.output_tokens += output_tokens
        usage.cache_read_tokens += cache_read

    def check_budget(self) -> None:
        """超限抛 ``TokenBudgetExceededError``（含阶段明细，便于定位）。"""
        if self.budget <= 0:
            return
        limit = int(self.budget * HARD_LIMIT_RATIO)
        if self.total_tokens > limit:
            raise TokenBudgetExceededError(
                f"{self.name} exceeded token budget: used={self.total_tokens} "
                f"budget={self.budget} hard_limit={limit} phases={self.summary()['phases']}"
            )

    def summary(self) -> dict[str, object]:
        return {
            "meter": self.name,
            "budget": self.budget,
            "total_tokens": self.total_tokens,
            "unknown_calls": self.unknown_calls,
            "phases": {phase: usage.to_dict() for phase, usage in self.phases.items()},
        }


# ── 运行期上下文：让深层调用（debate/revision/裁决）不必层层传参 ──────────────

_current: ContextVar[TokenMeter | None] = ContextVar("review_token_meter", default=None)


def activate(meter: TokenMeter) -> None:
    """把 meter 绑定到当前异步上下文（review run 入口调用）。"""
    _current.set(meter)


def deactivate() -> None:
    _current.set(None)


def current_meter() -> TokenMeter | None:
    return _current.get()


def meter_config() -> dict[str, object]:
    """构造传给 ``llm.ainvoke`` / ``agent.astream`` 的 config。

    没有激活 meter 时返回空 dict（调用方原样传，不改变既有行为）。
    """
    meter = _current.get()
    if meter is None:
        return {}
    # mypy 不会把外层 Optional 收窄带进嵌套类方法体，显式绑定非空引用。
    active_meter = meter

    class _MeterCallback(BaseCallbackHandler):
        """只实现 on_llm_end 的轻量回调。

        必须继承 ``BaseCallbackHandler``：langchain_core 的
        ``ahandle_event`` 会读取 ``handler.run_inline``，裸类没有该属性 →
        任何 ``agent.astream`` 都会抛 ``AttributeError: '_MeterCallback'
        object has no attribute 'run_inline'``，review 研究/合成阶段因此
        100% 降级（2026-11-30 生产事故）。
        """

        def on_llm_end(self, response: Any, **_: Any) -> None:
            active_meter.record(response)
            active_meter.check_budget()

        # LangChain 回调协议要求 raise_error 才让异常穿透管理器
        raise_error = True

    # Langfuse 只是叠加观测 handler：关闭时原样返回单元素列表，预算逻辑零改动。
    # 为什么必须在这里合并：研究 agent / 直调 LLM 都显式传 config["callbacks"]，
    # 会覆盖 run 入口写入的 ContextVar（langchain ensure_config 语义）。
    callbacks = with_langfuse_callbacks([_MeterCallback()])
    config: dict[str, object] = {"callbacks": callbacks}
    # handler 已叠加（列表由 1 变 2）才追加阶段名：Langfuse 的 LangChain handler 用
    # run.name 作 observation 名，带上阶段后 dashboard 能直接按「研究/合成」看 token。
    if len(callbacks) > 1:
        phase = active_meter.current_phase
        config["run_name"] = f"{active_meter.name}.{phase}"
        config["metadata"] = {"phase": phase, "meter": active_meter.name}
    return config


@contextmanager
def phase_scope(phase: str) -> Iterator[None]:
    """切换当前阶段；没有激活 meter 时是 no-op（调用点不必写 if）。"""
    meter = _current.get()
    if meter is None:
        yield
        return
    with meter.phase(phase):
        yield


def meter_kwargs() -> dict[str, object]:
    """``llm.ainvoke`` 用的 kwargs：meter 未激活时返回空 dict。

    这样既有调用（含测试里的假 LLM，签名只有 messages）在无 meter 时**完全不被改变**，
    只有真跑 review 时才多带一个 config。
    """
    config = meter_config()
    return {"config": config} if config else {}
