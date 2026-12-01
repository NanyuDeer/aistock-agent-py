"""市场体温归档（spec §5.4）——本模块是体温的唯一 IO 点，纯函数在 rhythm_thermal。

每交易日一个文件 `{root}/{YYYY-MM-DD}.json`，`scope` 区分盘中（intraday）与收盘（eod）
两套口径，禁止混入同一序列（混用会让量价项在两套分母之间跳变）。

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
    """写 `{root}/{date}.json`。同日重跑允许覆盖（这是采集快照，不是不可变事实）。"""
    path = Path(root) / f"{date_str}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": date_str,
        "scope": scope,
        **facts.model_dump(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("thermal_persisted", date=date_str, score=facts.score, scope=scope)


def load_previous_score(root: Path | str, before_date: str) -> float | None:
    """最近一个**早于** `before_date` 的交易日体温；无文件/非法 JSON/score 缺失 → None。

    只认严格早于：同日体温不能当自己的前值，否则 ΔT 恒为 0，永远判「没升温」。
    """
    base = Path(root)
    if not base.exists():
        return None
    candidates = sorted(p for p in base.glob("*.json") if p.stem < before_date)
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
