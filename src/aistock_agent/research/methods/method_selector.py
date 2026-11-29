"""method_selector — 方法选择器（静态路由为主）。

P1：静态路由（确定性，不用 LLM）。
P3：接入 attribution_feedback 信号（方法连续失败 → 降权）+ 边缘 LLM 动态兜底。
P4：方法卡成为 MethodCandidate——``read_method_version`` 读取当前已发布版本
    （线上只读）；``next_promoted_version`` 从离线 A/B 达标的候选里推算下一
    版本（只读，绝不写生产方法卡）。方法改进必须离线 A/B 达标后才发布。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import structlog
import yaml

from aistock_agent.iterate.candidates import MethodCandidate
from aistock_agent.research.methods.card_schema import MethodCard

logger = structlog.get_logger()

_METHODS_DIR = Path(__file__).resolve().parents[2] / "prompts" / "methods"

# 静态路由：worker → 默认方法卡 method_id（确定性，边缘情况才留给 LLM 动态选择）
# B6 阶段 1：占位卡 macro_overview 已删除，morning 路由同步移除（空串降级，不崩）。
_STATIC_ROUTES: dict[str, str] = {
    "review": "market_trace",
}

# 方法卡 → 关联的 driver_type（溯源弱反馈 unit=driver_type 时的聚合键前缀）。
# 仅 market_trace（大盘追因）有 driver_type 口径映射（对齐 prediction_service
# _TRACE_CATEGORY_TO_DRIVER 与 attribution_feedback 的 driver_type unit 语义）；
# 其余方法卡暂无 driver_type 口径 → 无信号可读。
_METHOD_DRIVER_TYPES: dict[str, tuple[str, ...]] = {
    "market_trace": ("policy_macro", "trend_fundamental", "sector_rotation"),
}

# 弱反馈建议中"真正需要方法侧关注"的取值（P2 只打通数据流，不自动降权）；
# hold/insufficient 为观望，不进入 method_selector 输入。
_ACTIONABLE_SUGGESTIONS = frozenset({"downgrade", "upgrade"})


def select_method(worker: str) -> str:
    """静态路由：返回 worker 的默认方法卡 method_id。未知 worker 返回空串。"""
    return _STATIC_ROUTES.get(worker, "")


def list_method_ids() -> list[str]:
    """列出方法卡目录里全部 method_id（按文件名去 ``.yaml`` 后缀，固定排序）。

    供错误反思检索层（``research/verification/error_retrieval``）遍历召回。
    目录不存在/为空 → 空列表。
    """
    if not _METHODS_DIR.exists():
        return []
    ids = sorted(p.stem for p in _METHODS_DIR.glob("*.yaml"))
    return ids


def load_method_card(method_id: str) -> dict[str, Any]:
    """加载并按 ``MethodCard`` schema 校验方法卡。

    不存在/解析失败/schema 不合法 → 空 dict（调用方降级，不抛异常）。坏卡必须
    在日志里留证据（卡片字段写错会静默让方法卡失效，是最难排查的一类故障）。
    """
    if not method_id:
        return {}
    path = _METHODS_DIR / f"{method_id}.yaml"
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        card = MethodCard.model_validate(data)
        return card.model_dump()
    except Exception as e:  # noqa: BLE001
        logger.warning("method_card_invalid", method_id=method_id, error=str(e))
        return {}


def _signal_driver_type(unit_key: object) -> str | None:
    """从弱反馈信号的 ``unitKey`` 提取 driver_type。

    unit_key 形状（attribution_feedback.unit_key_for）：
      - ``driver_type:<driver>``
      - ``driver_type:<driver>:sector:<板块名>``
    非 driver_type 口径（如 relation:self_driven）→ None（不匹配，跳过）。
    """
    if not isinstance(unit_key, str) or not unit_key.startswith("driver_type:"):
        return None
    rest = unit_key[len("driver_type:"):]
    return rest.split(":")[0] or None


async def read_method_feedback(
    method_id: str,
    *,
    date: str | None = None,
) -> list[dict[str, object]]:
    """读取方法卡的历史弱反馈 downgrade/upgrade 信号（P2 打通数据流，P3 才降权）。

    只读、零副作用：从 app-api ``attribution_feedback_signals`` 审计表（GET
    /api/agent/attribution-feedback/:date）读取，按 driver_type 口径映射回
    method_id，只返回 downgrade/upgrade 信号（hold/insufficient 观望不进入）。
    **不自动降权**——应用层（自动降权）留 P4，本函数只让 method_selector 能读到信号。

    无 driver_type 口径的方法卡（如 general_verification）→ 返回空列表（无信号可读）。
    读失败 / 响应形状不符 → 空列表（由 list_feedback_signals 降级）。
    """
    from aistock_agent.domain.attribution.attribution_feedback import list_feedback_signals

    driver_types = _METHOD_DRIVER_TYPES.get(method_id, ())
    if not driver_types:
        return []
    signals = await list_feedback_signals(date)
    matched: list[dict[str, object]] = []
    for signal in signals:
        if signal.get("suggestion") not in _ACTIONABLE_SUGGESTIONS:
            continue
        driver_type = _signal_driver_type(signal.get("unitKey"))
        if driver_type in driver_types:
            matched.append(signal)
    return matched


def read_method_version(method_id: str) -> str:
    """读取方法卡当前已发布的版本号（线上只读）。

    版本即生产方法卡 YAML 的 ``version`` 字段。方法卡不存在或版本缺失时
    返回空串（调用方降级为"无版本约束"）。
    """
    card = load_method_card(method_id)
    if not card:
        return ""
    version = card.get("version")
    return str(version) if version is not None else ""


def next_promoted_version(
    method_id: str,
    candidates: Sequence[MethodCandidate],
) -> str | None:
    """从离线 A/B 达标的候选里推算方法卡下一版本号（只读，绝不写生产）。

    仅当存在 ``feature_id == method_id`` 且 ``status == "ab_passed"`` 的候选时
    返回其 ``method_version``；否则返回 None。ab_passed 只表示"可提交人工
    复核"，本函数不做任何写盘——方法卡版本号的实际升级是离线人工步骤。
    """
    for candidate in candidates:
        if candidate.feature_id == method_id and candidate.status == "ab_passed":
            return candidate.method_version
    return None
