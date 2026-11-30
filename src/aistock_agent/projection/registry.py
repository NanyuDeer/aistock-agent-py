"""投影器注册中心：形态 → 渲染器工厂。

阶段 1 注册长文；阶段 2 追加卡片与通知（均为代码模板确定性渲染）。
"""

from __future__ import annotations

from collections.abc import Callable

from aistock_agent.projection.base import ProjectionForm, Projector
from aistock_agent.projection.card import CardProjector
from aistock_agent.projection.long_form import LongFormProjector
from aistock_agent.projection.notification import NotificationProjector

ProjectorFactory = Callable[..., Projector]

_REGISTRY: dict[str, ProjectorFactory] = {}


def register_projector(form: ProjectionForm, factory: ProjectorFactory) -> None:
    """注册某形态的投影器工厂。"""
    _REGISTRY[form] = factory


def get_projector(form: str, **deps: object) -> Projector:
    """按形态取投影器；未注册时抛 KeyError（带已注册清单）。"""
    try:
        factory = _REGISTRY[form]
    except KeyError:
        raise KeyError(
            f"unknown projection form: {form}; registered={sorted(_REGISTRY)}"
        ) from None
    return factory(**deps)


register_projector("long_form", LongFormProjector)
register_projector("card", CardProjector)
register_projector("notification", NotificationProjector)
