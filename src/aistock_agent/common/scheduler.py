"""定时任务调度引擎（APScheduler）。

职责边界（六层原则 5「编排薄、能力下沉」+ 依赖倒置）：
- 本模块只管**引擎**：启动 / 停止 / 心跳 / misfire 策略 / 单例；
- **不含任何任务定义**。任务注册表在 ``domain/jobs.py``，由组合根 ``main.py``
  注入：``start_scheduler(register_all_jobs)``。

这样横切层不再 import 业务模块（此前 scheduler 单体依赖 15 个业务模块，
是架构守卫 BASELINE 里的已知错位）。
"""

from __future__ import annotations

import time
from collections.abc import Callable

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler  # type: ignore[import-untyped]
from apscheduler.triggers.cron import CronTrigger  # type: ignore[import-untyped]

from aistock_agent.config import settings
from aistock_agent.utils.date import shanghai_today

logger = structlog.get_logger()

_scheduler: AsyncIOScheduler | None = None

#: 任务注册器签名：由组合根传入，负责把业务 job 挂到调度器上。
JobRegistrar = Callable[[AsyncIOScheduler], None]

# 调度器启动/心跳时间戳（2026-11-03）：心跳只写日志不足以判断调度存活——
# 2026-10-19 pm2 日志流因磁盘写满（ENOSPC）中断，进程与调度实际仍在运行
# （10-20 起 08:51 晨报、09:01 trend_score 等产物照常落盘），却看起来像“停摆”。
# 进程内时间戳由 /health/ready 读取，不依赖日志落盘。
_scheduler_started_at: float | None = None
_scheduler_last_heartbeat: float | None = None
# 心跳间隔 2 分钟；7 分钟（3 个周期）无心跳即判定停摆，容忍 loop 短暂繁忙
HEARTBEAT_STALE_SECONDS = 420


async def _scheduler_heartbeat() -> None:
    """调度器心跳（诊断）：验证运行进程内 cron 调度链路是否存活。

    每 2 分钟触发一次并打印日志；同时写入进程内时间戳供 readiness 检查
    （日志可能因磁盘写满/日志流中断而丢失，不能作为唯一存活证据）。
    """
    global _scheduler_last_heartbeat
    now = time.time()
    previous = _scheduler_last_heartbeat
    _scheduler_last_heartbeat = now
    if previous is not None:
        gap = now - previous
        if gap > HEARTBEAT_STALE_SECONDS:
            logger.warning("scheduler_heartbeat_gap", gap_seconds=round(gap, 1))
    logger.info(
        "scheduler_heartbeat",
        jobs=[job.id for job in get_scheduler().get_jobs()],
        report_date=shanghai_today().isoformat(),
    )


def get_scheduler() -> AsyncIOScheduler:
    """获取调度器单例（懒初始化，未 start 前仅创建实例）"""
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler(timezone=settings.scheduler_timezone)
    return _scheduler


def start_scheduler(job_registrar: JobRegistrar | None = None) -> None:
    """启动调度引擎。

    job 注册由调用方注入（``main.py`` 传 ``domain.jobs.register_all_jobs``），
    引擎自身不 import 任何业务模块。

    ``job_registrar=None`` 时只启动引擎 + 心跳（供测试与只跑心跳的场景）。
    """
    global _scheduler_started_at
    if settings.qa_mode_enabled:
        logger.info("scheduler_disabled_by_qa_mode")
        return
    if not settings.scheduler_enabled:
        logger.info("scheduler_disabled_by_config")
        return

    scheduler = get_scheduler()
    if job_registrar is not None:
        job_registrar(scheduler)

    # 心跳 job：每 2 分钟验证调度链路存活（诊断定时任务不触发问题）。
    # 必须先于下方 misfire 循环注册：心跳同样要拿到 1h grace——默认 1s 会让这个
    # “诊断 job”自己先被跳过（2026-10-22 生产日志 “heartbeat ... missed by 0:00:05”）。
    scheduler.add_job(
        _scheduler_heartbeat,
        CronTrigger.from_crontab(
            "*/2 * * * *",
            timezone=settings.scheduler_timezone,
        ),
        id="scheduler_heartbeat",
        name="scheduler heartbeat",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # 触发时刻 event loop 若短暂繁忙，APScheduler 默认 misfire_grace_time=1s
    # 会直接跳过任务（表现为"cron 未触发"且无任何日志）。放宽到 1 小时，
    # 并在 loop 恢复后补跑；coalesce=False 保留每次错过的触发。
    for job in scheduler.get_jobs():
        job.misfire_grace_time = 3600
        job.coalesce = False

    scheduler.start()
    _scheduler_started_at = time.time()
    logger.info("scheduler_started", jobs=[job.id for job in scheduler.get_jobs()])


def shutdown_scheduler() -> None:
    """优雅停止调度器。

    若调度器已 start 则 shutdown(wait=True) 等待正在执行的任务完成；
    若仅 get_scheduler() 创建但未 start（state=STOPPED），直接置 None 避免触发
    SchedulerNotRunningError。幂等：多次调用安全。
    """
    global _scheduler, _scheduler_started_at, _scheduler_last_heartbeat
    if _scheduler is not None:
        # running 属性 = state != STOPPED；未 start 的调度器 running=False
        if _scheduler.running:
            _scheduler.shutdown(wait=True)
        _scheduler = None
        _scheduler_started_at = None
        _scheduler_last_heartbeat = None
        logger.info("scheduler_stopped")
