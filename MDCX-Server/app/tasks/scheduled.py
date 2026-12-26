"""
定时任务调度器

基于 APScheduler 实现定时任务
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.utils.scheduler_factory import make_scheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.tasks.queue import TaskQueue, TaskType, TaskPriority

logger = logging.getLogger(__name__)


def _active_job_id() -> Optional[str]:
    """兼容 APScheduler 3.x 的 current_job；4.x 由 add_job 的 partial 注入。"""
    try:
        from apscheduler import current_job as _cj
        return getattr(_cj, "id", None)
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class JobSpec:
    """定时任务的声明式配置（用于热更新差异对比）。"""

    job_type: str
    job_id: str
    directories: tuple[str, ...] = ()
    output_dir: str = ""
    cron: Optional[str] = None
    interval: Optional[int] = None


@dataclass
class RuntimeState:
    """单个任务的协作取消状态与最近提交的队列任务。"""

    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    last_task_id: Optional[int] = None


class ScheduledTaskManager:
    """
    定时任务管理器
    
    管理定时刮削、导入、补刮等任务；支持配置热更新与协作取消。
    """
    
    def __init__(self):
        """初始化"""
        self.scheduler = make_scheduler()
        self.queue = TaskQueue()
        self._started = False
        self._specs: dict[str, JobSpec] = {}
        self._runtime: dict[str, RuntimeState] = {}
    
    def start(self) -> None:
        """启动调度器"""
        if not self._started:
            self.scheduler.start()
            self._started = True
            logger.info("Scheduled task manager started")
    
    def stop(self) -> None:
        """停止调度器"""
        if self._started:
            self.scheduler.shutdown(wait=False)
            self._started = False
            logger.info("Scheduled task manager stopped")
    
    def add_scrape_job(
        self,
        job_id: str,
        directories: list[str],
        output_dir: str,
        cron: Optional[str] = None,
        interval: Optional[int] = None,
    ) -> None:
        """
        添加定时刮削任务
        
        Args:
            job_id: 任务ID
            directories: 扫描目录列表
            output_dir: 输出目录
            cron: Cron 表达式
            interval: 间隔时间（秒）
        """
        trigger = self._create_trigger(cron, interval)
        
        self.scheduler.add_job(
            partial(self._run_scrape_job, job_id=job_id),
            trigger=trigger,
            id=job_id,
            args=(directories, output_dir),
            replace_existing=True,
        )
        self._specs[job_id] = JobSpec(
            job_type="scrape", job_id=job_id,
            directories=tuple(directories), output_dir=str(output_dir or ""),
            cron=cron, interval=interval,
        )
        self._runtime.setdefault(job_id, RuntimeState())
        logger.info(f"Added scheduled scrape job: {job_id}")
    
    def add_import_job(
        self,
        job_id: str,
        directory: str,
        cron: Optional[str] = None,
        interval: Optional[int] = None,
    ) -> None:
        """
        添加定时导入任务
        
        Args:
            job_id: 任务ID
            directory: 目录路径
            cron: Cron 表达式
            interval: 间隔时间（秒）
        """
        trigger = self._create_trigger(cron, interval)
        
        self.scheduler.add_job(
            partial(self._run_import_job, job_id=job_id),
            trigger=trigger,
            id=job_id,
            args=(directory,),
            replace_existing=True,
        )
        self._specs[job_id] = JobSpec(
            job_type="import", job_id=job_id,
            directories=(directory,), cron=cron, interval=interval,
        )
        self._runtime.setdefault(job_id, RuntimeState())
        logger.info(f"Added scheduled import job: {job_id}")
    
    def add_patch_job(
        self,
        job_id: str,
        cron: Optional[str] = None,
        interval: Optional[int] = None,
    ) -> None:
        """
        添加定时补刮任务
        
        Args:
            job_id: 任务ID
            cron: Cron 表达式
            interval: 间隔时间（秒）
        """
        trigger = self._create_trigger(cron, interval)
        
        self.scheduler.add_job(
            partial(self._run_patch_job, job_id=job_id),
            trigger=trigger,
            id=job_id,
            replace_existing=True,
        )
        self._specs[job_id] = JobSpec(
            job_type="patch", job_id=job_id, cron=cron, interval=interval,
        )
        self._runtime.setdefault(job_id, RuntimeState())
        logger.info(f"Added scheduled patch job: {job_id}")
    
    def remove_job(self, job_id: str) -> bool:
        """
        移除定时任务
        
        Args:
            job_id: 任务ID
            
        Returns:
            是否成功移除
        """
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
            self._specs.pop(job_id, None)
            self._runtime.pop(job_id, None)
            logger.info(f"Removed scheduled job: {job_id}")
            return True
        
        return False

    # ========================================================================
    # 配置热更新与协作取消（E3）
    # ========================================================================

    def sync_from_config(self, jobs: list[dict]) -> dict:
        """按声明式配置热更新调度（新增 / reschedule / 删除），不重启调度器。

        每项需包含 ``job_id`` 与 ``job_type``（scrape / import / patch），
        可选 ``directories`` / ``output_dir`` / ``cron`` / ``interval``。
        """
        desired: dict[str, JobSpec] = {}
        for raw in jobs or []:
            if not isinstance(raw, dict):
                continue
            jid = str(raw.get("job_id") or raw.get("id") or "").strip()
            jtype = str(raw.get("job_type") or "").strip().lower()
            if not jid or jtype not in ("scrape", "import", "patch"):
                logger.warning(f"跳过非法定时任务配置: {raw}")
                continue
            dirs = raw.get("directories") or []
            if isinstance(dirs, str):
                dirs = [dirs]
            desired[jid] = JobSpec(
                job_type=jtype,
                job_id=jid,
                directories=tuple(str(d) for d in dirs),
                output_dir=str(raw.get("output_dir") or ""),
                cron=raw.get("cron") or None,
                interval=int(raw["interval"]) if raw.get("interval") else None,
            )

        added = updated = removed = unchanged = 0
        for jid, spec in desired.items():
            old = self._specs.get(jid)
            if old == spec and self.scheduler.get_job(jid):
                unchanged += 1
                continue
            if old is None or self.scheduler.get_job(jid) is None:
                self._dispatch_job(spec)
                added += 1
                continue
            # trigger 与参数均变时需重建 job（replace_existing），
            # 仅 trigger 变化才用更轻量的 reschedule_job
            old_trigger = self._create_trigger(old.cron, old.interval)
            new_trigger = self._create_trigger(spec.cron, spec.interval)
            params_changed = (
                old.directories != spec.directories or old.output_dir != spec.output_dir
            )
            if params_changed or str(old_trigger) == str(new_trigger):
                self._dispatch_job(spec)
            else:
                self.scheduler.reschedule_job(jid, trigger=new_trigger)
                self._specs[jid] = spec
            updated += 1

        for jid in sorted(set(self._specs) - set(desired)):
            if self.remove_job(jid):
                removed += 1

        return {
            "added": added, "updated": updated, "removed": removed,
            "unchanged": unchanged, "total": len(desired),
        }

    def _dispatch_job(self, spec: JobSpec) -> None:
        # 配置热更新后视为新一次调度，清除上一轮遗留的取消标志
        self._runtime.setdefault(spec.job_id, RuntimeState()).cancel_event.clear()
        if spec.job_type == "scrape":
            self.add_scrape_job(
                spec.job_id, list(spec.directories), spec.output_dir,
                cron=spec.cron, interval=spec.interval,
            )
        elif spec.job_type == "import":
            self.add_import_job(
                spec.job_id, spec.directories[0] if spec.directories else "",
                cron=spec.cron, interval=spec.interval,
            )
        else:
            self.add_patch_job(spec.job_id, cron=spec.cron, interval=spec.interval)

    def request_cancel(self, job_id: str) -> bool:
        """请求协作取消正在运行的定时任务（在安全点退出，不强制杀线程）。"""
        state = self._runtime.get(job_id)
        if state is None and not self.scheduler.get_job(job_id):
            return False
        if state is None:
            state = RuntimeState()
            self._runtime[job_id] = state
        state.cancel_event.set()
        logger.info(f"Cooperative cancellation requested for job: {job_id}")
        return True

    def is_cancel_requested(self, job_id: Optional[str] = None) -> bool:
        """当前任务是否已收到取消请求。"""
        if job_id is None:
            job_id = _active_job_id()
        if not job_id:
            return False
        state = self._runtime.get(job_id)
        return bool(state and state.cancel_event.is_set())

    def clear_cancel(self, job_id: Optional[str] = None) -> None:
        """任务开始执行时清除上一轮遗留的取消标志。"""
        if job_id is None:
            job_id = _active_job_id()
        state = self._runtime.get(job_id or "")
        if state:
            state.cancel_event.clear()

    def get_jobs(self) -> list[dict]:
        """
        获取所有定时任务
        
        Returns:
            任务列表
        """
        jobs = []
        
        for job in self.scheduler.get_jobs():
            spec = self._specs.get(job.id)
            state = self._runtime.get(job.id)
            jobs.append({
                "id": job.id,
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                "trigger": str(job.trigger),
                "job_type": spec.job_type if spec else None,
                "cron": spec.cron if spec else None,
                "interval": spec.interval if spec else None,
                "cancellation_requested": bool(state and state.cancel_event.is_set()),
            })
        
        return jobs
    
    async def _run_scrape_job(
        self,
        directories: list[str],
        output_dir: str,
        *,
        job_id: Optional[str] = None,
    ) -> None:
        """执行定时刮削（支持协作取消）"""
        job_id = job_id or _active_job_id()
        state = self._runtime.get(job_id or "")
        logger.info(f"Running scheduled scrape job at {datetime.now()}")

        from app.tasks.scanner import FileScanner

        scanner = FileScanner()

        # 扫描所有目录（每个目录边界检查取消）
        all_files = []
        for directory in directories:
            if self.is_cancel_requested(job_id):
                logger.info(f"Scheduled scrape {job_id} cancelled before directory {directory}")
                self.clear_cancel(job_id)
                return
            files = await asyncio.to_thread(scanner.scan_unscraped, directory)
            all_files.extend(files)

        if self.is_cancel_requested(job_id):
            logger.info(f"Scheduled scrape {job_id} cancelled before submit")
            self.clear_cancel(job_id)
            return

        if not all_files:
            logger.info("No files to scrape")
            return

        # 提交批量刮削任务
        file_paths = [f.path for f in all_files]

        task = await self.queue.add(
            type=TaskType.SCRAPE_BATCH,
            data={
                "file_paths": file_paths,
                "output_dir": output_dir,
            },
            priority=TaskPriority.LOW,
        )
        if state:
            state.last_task_id = getattr(task, "id", None)

        logger.info(f"Submitted {len(file_paths)} files for scraping")
    
    async def _run_import_job(self, directory: str, *, job_id: Optional[str] = None) -> None:
        """执行定时导入（支持协作取消）"""
        job_id = job_id or _active_job_id()
        state = self._runtime.get(job_id or "")
        if self.is_cancel_requested(job_id):
            logger.info(f"Scheduled import {job_id} cancelled")
            self.clear_cancel(job_id)
            return
        logger.info(f"Running scheduled import job at {datetime.now()}")

        task = await self.queue.add(
            type=TaskType.IMPORT,
            data={
                "directory": directory,
                "recursive": True,
                "conflict_strategy": "skip",
            },
            priority=TaskPriority.LOW,
        )
        if state:
            state.last_task_id = getattr(task, "id", None)
    
    async def _run_patch_job(self, *, job_id: Optional[str] = None) -> None:
        """执行定时补刮（支持协作取消）"""
        job_id = job_id or _active_job_id()
        state = self._runtime.get(job_id or "")
        if self.is_cancel_requested(job_id):
            logger.info(f"Scheduled patch {job_id} cancelled")
            self.clear_cancel(job_id)
            return
        logger.info(f"Running scheduled patch job at {datetime.now()}")

        task = await self.queue.add(
            type=TaskType.PATCH,
            data={},
            priority=TaskPriority.LOW,
        )
        if state:
            state.last_task_id = getattr(task, "id", None)
    
    def _create_trigger(
        self,
        cron: Optional[str] = None,
        interval: Optional[int] = None,
    ):
        """创建触发器"""
        if cron:
            return CronTrigger.from_crontab(cron)
        
        if interval:
            return IntervalTrigger(seconds=interval)
        
        # 默认每天凌晨 2 点执行
        return CronTrigger(hour=2, minute=0)


# 全局管理器实例
_manager: Optional[ScheduledTaskManager] = None


def get_scheduled_task_manager() -> ScheduledTaskManager:
    """获取全局定时任务管理器"""
    global _manager
    
    if _manager is None:
        _manager = ScheduledTaskManager()
    
    return _manager