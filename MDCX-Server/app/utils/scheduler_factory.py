"""统一 APScheduler 默认行为（2026-12-12，ref46 6861f00 / ref233 5c5e43c）。

问题：本仓 3 处 `AsyncIOScheduler()` 全用默认值——`coalesce=False` +
`max_instances=1` + 无 `misfire_grace_time`。慢机器或服务暂停后，错过的多次
执行会被逐个补跑（任务堆积），或启动瞬间因 `missed by X seconds` 直接丢掉。

统一默认：
- coalesce=True          : 错过的多次触发合并为一次，不补跑堆积
- max_instances=1        : 同一 job 不并发重入
- misfire_grace_time=300 : 超过 5 分钟的错过才放弃，容忍短暂卡顿

只影响用本工厂创建的调度器；`job_defaults` 可被 add_job 的显式参数覆盖。
"""

from __future__ import annotations

from apscheduler.schedulers.asyncio import AsyncIOScheduler

JOB_DEFAULTS = {
    "coalesce": True,
    "max_instances": 1,
    "misfire_grace_time": 300,
}


def make_scheduler(**kwargs) -> AsyncIOScheduler:
    """创建带统一 job_defaults 的 AsyncIOScheduler。

    Args:
        **kwargs: 透传给 AsyncIOScheduler 的额外参数（如 timezone）；
            若显式传了 job_defaults，则与本工厂默认值合并（调用方优先）。
    """
    user_defaults = kwargs.pop("job_defaults", None)
    defaults = dict(JOB_DEFAULTS)
    if user_defaults:
        defaults.update(user_defaults)
    return AsyncIOScheduler(job_defaults=defaults, **kwargs)
