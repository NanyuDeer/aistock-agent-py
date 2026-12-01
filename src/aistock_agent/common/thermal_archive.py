"""市场体温归档（spec §5.4）——本模块是体温的唯一 IO 点，纯函数在 rhythm_thermal。

每交易日每时点一个文件：`{root}/{YYYY-MM-DD}-{scope}.json`，`scope` ∈ `midday` /
`tail` / `eod`。同日同 scope 重跑允许覆盖，但已有非空 score 时不得被 null 覆盖。
`scope` 必须进文件名，且**不得跨 scope 读前值**（混用会让量价项在两套分母之间跳变）。

**不导入 domain**：common 是横切层（架构适应度函数禁止 X→L2）。这里用结构化协议
只声明「我需要 score + model_dump」，由调用方传入 ThermalFacts 即可（结构化满足），
避免横切层被迫拉进整个业务栈。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol

import structlog

logger = structlog.get_logger()


class ThermalFactsLike(Protocol):
    """persist_thermal 所需的最小体温契约（ThermalFacts 天然满足）。"""

    @property
    def score(self) -> float | None: ...

    def model_dump(self) -> dict[str, Any]: ...


def persist_thermal(
    root: Path | str, date_str: str, facts: ThermalFactsLike, *, scope: str
) -> None:
    """写 `{root}/{date}-{scope}.json`。

    `scope` 进文件名：midday 与 tail 都可能写同一天，共用一个路径会让尾盘覆盖午间，
    §5.3「两套口径不得混入同一序列」在存储层就失效了。

    同日重跑允许覆盖（这是采集快照，不是不可变事实），但**取数失败（score 为 None）
    不得覆盖已有的有效 score** ——否则一次网络抖动就把当天真实样本永久抹成 null。
    """
    path = Path(root) / f"{date_str}-{scope}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and facts.score is None:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = {}
        if isinstance(existing, dict) and existing.get("score") is not None:
            logger.info("thermal_overwrite_skipped", date=date_str, scope=scope)
            return
    payload = {
        "date": date_str,
        "scope": scope,
        **facts.model_dump(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("thermal_persisted", date=date_str, score=facts.score, scope=scope)


def load_previous_score(
    root: Path | str, before_date: str, *, scope: str
) -> float | None:
    """同一 `scope` 下最近一个**早于** `before_date` 的交易日体温；没有则 None。

    只认严格早于：同日体温不能当自己的前值，否则 ΔT 恒为 0，永远判「没升温」。
    **同一 scope 才可比，跨 scope 不取**：午间量价项的分母是 11:30 前后的半日累计，
    tail 是 14:25 累计，eod 才是全日口径——三者两两不同，混用会让 ΔT 变成口径差而
    不是温度差。无文件/非法 JSON/score 缺失 → None。
    """
    base = Path(root)
    if not base.exists():
        return None
    candidates = sorted(
        p for p in base.glob(f"*-{scope}.json") if p.name[:10] < before_date
    )
    for path in reversed(candidates):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        # 合法 JSON 但不是对象（如 []）：与坏 JSON 同等降级，不能让一条脏文件炸掉整条链
        if not isinstance(payload, dict):
            continue
        score = payload.get("score")
        if isinstance(score, int | float) and not isinstance(score, bool):
            return float(score)
    return None
