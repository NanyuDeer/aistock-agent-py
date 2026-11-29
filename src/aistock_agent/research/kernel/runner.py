"""研究内核 runner：按顺序执行 Stage，只做编排不做 IO。

P1-1a 的边界：

- 不读 settings、不调 LLM、不写 DB；
- 阶段未启用 → 记 ``kernel_stage_skipped`` 后继续；
- 阶段异常 → 记 ``kernel_stage_failed`` 后向上抛，由调用方决定是否回滚
  （review 用原始 trace 兜底，runner 不替它做决定）。
"""

from __future__ import annotations

from collections.abc import Sequence

import structlog

from aistock_agent.research.kernel.stages import Stage, StageContext

logger = structlog.get_logger()


async def run_profile(stages: Sequence[Stage], context: StageContext) -> StageContext:
    """按 ``stages`` 顺序执行，返回最终上下文。

    Args:
        stages: 该 profile 的阶段序列（顺序即执行顺序）。
        context: 初始上下文；阶段可原地修改并返回同一个对象。

    Raises:
        Exception: 任一阶段抛出的异常原样向上传播，后续阶段不再执行。
    """
    run_id = context.run_id
    profile = context.profile

    for stage in stages:
        if not stage.enabled(context):
            logger.info(
                "kernel_stage_skipped",
                stage=stage.name,
                profile=profile,
                run_id=run_id,
            )
            continue

        logger.info(
            "kernel_stage_started",
            stage=stage.name,
            profile=profile,
            run_id=run_id,
        )
        try:
            context = await stage.run(context)
        except Exception as exc:
            logger.exception(
                "kernel_stage_failed",
                stage=stage.name,
                profile=profile,
                run_id=run_id,
                error=str(exc),
            )
            raise

        logger.info(
            "kernel_stage_completed",
            stage=stage.name,
            profile=profile,
            run_id=run_id,
        )

    return context
