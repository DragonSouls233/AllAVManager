"""
FastAPI 应用入口
"""
# Python 3.14 Windows ProactorEventLoop 兼容性修复：必须在任何异步操作前执行
import sys
import sys as _sys
from pathlib import Path

# 加载项目本地依赖（pip 沙箱受限时使用 --target 安装到 .libs）
_LIBS_DIR = Path(__file__).resolve().parent.parent / ".libs"
if _LIBS_DIR.exists():
    _LIBS_STR = str(_LIBS_DIR)
    if _LIBS_STR not in sys.path:
        sys.path.insert(0, _LIBS_STR)

if _sys.platform == "win32":
    import asyncio as _asyncio
    try:
        _loop = _asyncio.SelectorEventLoop()
        _asyncio.set_event_loop(_loop)
    except (AttributeError, TypeError):
        pass

import asyncio
import mimetypes
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

# 确保 Windows 下 JS/CSS 文件使用正确的 MIME 类型（否则浏览器拒绝 ES Module）
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, Response, JSONResponse

from app.config.manager import get_config, get_config_manager, CONFIG_FILE, DATA_DIR
from app.utils.logger import get_logger, setup_logging
from app.utils.media_helpers import path_reachable, filter_reachable
from app.middleware.performance import apply_performance_middleware, get_request_cache

logger = get_logger(__name__)

# 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parent.parent


# 模块扫描并发信号量：整盘/超大目录 os.walk 极耗磁盘 IO，
# 7 个模块同时扫描会占满线程池并拖死事件循环（日志/API 全部停止）。
# 限制同时最多 2 个模块扫描。
_SCAN_CONCURRENCY_SEM = asyncio.Semaphore(2)


async def _run_module_scan(module_name: str, scanner) -> dict:
    """运行模块扫描，返回扫描结果

    Returns:
        {"movies_added": int, "total": int}
    """
    # 模块扫描超时（秒）：整盘/多盘符模块首扫耗时远超小目录，600s 一刀切会
    # 导致 pornhub(M:/N:/O: 三个整盘)、jav(H:/I:/J:/K:) 等大模块每次都超时中断
    # 丢数据（PORNHUB 库一直为空的原因之一）。按模块给足窗口，同时保留超时兜底
    # 防止网络盘真挂死时无限占用。
    _SCAN_TIMEOUTS = {
        "pornhub": 7200,    # M:/N:/O: 三个整盘，首扫最慢
        "jav": 3600,        # H:/I:/J:/K: 经典名录/系列 共 5 个目录
        "chinese": 1800,    # Z:\ 整盘，实测 3 分钟可扫完 2.5 万文件
        "western": 1800,    # Y:\ 整盘
        "anime": 900,
        "fc2": 900,
        "uncensored": 600,
    }
    # pornhub 走断点续扫（ResumablePornhubScanner）：目录级 checkpoint + 分批提交，
    # 直接 await 不套 wait_for，三整盘扫不完也不会被掐断/泄漏遍历线程。
    _RESUMABLE_MODULES = {"pornhub"}
    SCAN_TIMEOUT = _SCAN_TIMEOUTS.get(module_name, 600)
    try:
        if module_name in _RESUMABLE_MODULES:
            logger.info(f"开始扫描模块 [{module_name}] ... (断点续扫，无硬超时)")
            result = await scanner.scan()
        else:
            logger.info(f"开始扫描模块 [{module_name}] ... (超时 {SCAN_TIMEOUT}s)")
            result = await asyncio.wait_for(scanner.scan(), timeout=SCAN_TIMEOUT)
        added = result.get("movies_added", 0)
        total = result.get("total", 0)
        # 2026-08-05 修复: 同步"文件删除"事件，使统计反映真实净变化
        removed = 0
        try:
            removed = await scanner.cleanup_orphans()
        except Exception as ce:
            logger.warning(f"模块 [{module_name}] 孤儿清理失败: {ce}")
        net = added - removed
        logger.info(
            f"模块 [{module_name}] 扫描完成: 共发现 {total} 个文件，"
            f"新增 {added}，删除 {removed}，净增 {net}"
        )
        return {"movies_added": added, "total": total, "removed": removed}
    except asyncio.TimeoutError:
        logger.warning(f"模块 [{module_name}] 扫描超时 ({SCAN_TIMEOUT}s)，已跳过")
        return {"movies_added": 0, "total": 0, "error": "timeout"}
    except Exception as e:
        logger.warning(f"模块 [{module_name}] 扫描失败: {e}")
        return {"movies_added": 0, "total": 0, "error": str(e)}


# 自动整理定时任务调度器（在 lifespan 中初始化，关闭时停止）
_auto_organize_scheduler = None

# 定期数据库 ANALYZE 后台任务
_db_analyze_task = None

# 配置监视：记录上一次生效的媒体目录与 config.yaml 修改时间
_last_applied_media_dirs: list[str] = []
_config_mtime: float | None = None
_scheduler_jobs_mtime: float | None = None


async def _watch_config_and_rescan(poll_interval: int = 5) -> None:
    """监视 config.yaml：一旦 media_dirs 变化（GUI 工具保存），自动重新扫描导入。

    这样在 GUI 工具里绑定/修改媒体目录后无需重启服务端即可生效。
    """
    global _last_applied_media_dirs, _config_mtime, _scheduler_jobs_mtime
    import json
    from app.api.routes.import_ import auto_scan_media_dirs

    # 初始化已生效的媒体目录
    try:
        _last_applied_media_dirs = list(get_config().scraper.media_dirs or [])
    except Exception:
        _last_applied_media_dirs = []

    if CONFIG_FILE.exists():
        try:
            _config_mtime = CONFIG_FILE.stat().st_mtime
        except OSError:
            _config_mtime = None

    jobs_file = DATA_DIR / "scheduler_jobs.json"
    if jobs_file.exists():
        try:
            _scheduler_jobs_mtime = jobs_file.stat().st_mtime
        except OSError:
            _scheduler_jobs_mtime = None

    logger.info(f"配置监视器已启动，监视文件: {CONFIG_FILE}, {jobs_file}")

    while True:
        await asyncio.sleep(poll_interval)
        # 定时任务声明文件热更新（独立于 config.yaml，无需重启调度器）
        try:
            if jobs_file.exists():
                jm = jobs_file.stat().st_mtime
                if _scheduler_jobs_mtime is not None and jm != _scheduler_jobs_mtime:
                    _scheduler_jobs_mtime = jm
                    raw = json.loads(jobs_file.read_text(encoding="utf-8"))
                    jobs = raw.get("jobs", []) if isinstance(raw, dict) else raw
                    if isinstance(jobs, list):
                        from app.tasks.scheduled import get_scheduled_task_manager
                        res = get_scheduled_task_manager().sync_from_config(jobs)
                        logger.info(f"定时任务配置热更新: {res}")
            else:
                _scheduler_jobs_mtime = None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"定时任务配置热更新失败: {e}")

        try:
            if not CONFIG_FILE.exists():
                continue
            mtime = CONFIG_FILE.stat().st_mtime
            if _config_mtime is not None and mtime == _config_mtime:
                continue  # 无变化

            _config_mtime = mtime
            # 重新从磁盘加载配置（含 media_dirs 最新值）
            get_config_manager().load()
            new_dirs = list(get_config().scraper.media_dirs or [])

            if new_dirs == _last_applied_media_dirs:
                logger.info("config.yaml 变化，但 media_dirs 未变动，忽略")
                continue

            added = [d for d in new_dirs if d not in _last_applied_media_dirs]
            removed = [d for d in _last_applied_media_dirs if d not in new_dirs]
            _last_applied_media_dirs = new_dirs
            logger.info(
                f"检测到 media_dirs 变更（新增 {len(added)} / 移除 {len(removed)}），"
                f"自动重新扫描导入"
            )

            # 更新目录监听器
            try:
                from app.services.watcher import get_directory_watcher
                get_directory_watcher().start(filter_reachable([str(d) for d in new_dirs]))
            except Exception as e:
                logger.warning(f"更新目录监听器失败: {e}")

            # 触发自动递归扫描导入
            if new_dirs:
                asyncio.create_task(
                    auto_scan_media_dirs(new_dirs, recursive=True, conflict_strategy="skip")
                )
        except Exception as e:
            logger.error(f"配置监视器异常: {e}")


async def _db_analyze_loop(interval_seconds: int = 6 * 3600, budget_seconds: float = 20.0) -> None:
    """定期 SQLite ANALYZE（F2 接线）：按时间预算逐表续跑，避免大库维护阻塞请求。

    `run_batched_analyze` 会在每个库旁落盘进度文件，服务中断后下次自动续跑；
    仅更新查询统计信息，不锁业务表写入。
    """
    from app.config.manager import DATA_DIR
    from app.services.db_maintenance import run_batched_analyze

    # 启动后先等 60s 避开启动峰值，再进入 6 小时周期
    await asyncio.sleep(min(interval_seconds, 60))
    while True:
        db_dir = DATA_DIR / "database"
        if not db_dir.is_dir():
            continue
        for db_file in sorted(db_dir.glob("*.db")):
            try:
                res = await asyncio.to_thread(
                    run_batched_analyze, db_file, budget_seconds=budget_seconds
                )
                if res.get("processed"):
                    logger.info(
                        "数据库 ANALYZE 进度: %s 本轮 %d 表，完成=%s",
                        db_file.name, len(res["processed"]), res.get("finished"),
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning("数据库 ANALYZE 失败 %s: %s", db_file.name, e)
        await asyncio.sleep(interval_seconds)


@asynccontextmanager
async def _lifespan_impl(app: FastAPI):
    """应用生命周期管理（实现体；异常兜底见下方 lifespan 包装器）"""
    # 全局声明必须在函数开头(在 startup/shutdown 中都会用到)
    global _auto_organize_scheduler, _db_analyze_task

    # 启动时
    config = get_config()
    manager = get_config_manager()

    # 设置日志
    log_file = None
    error_log_file = None
    if config.log.file_enabled:
        log_file = manager.computed.logs_dir / "app.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        # 2026-08-05: 错误单独成文件，排查启动失败时只看这一个文件即可
        error_log_file = manager.computed.logs_dir / "error.log"

    setup_logging(
        level=config.log.level,
        log_format=config.log.format,
        log_file=log_file,
        console=config.log.console_enabled,
        error_log_file=error_log_file,
    )

    # 给当前事件循环挂上异常处理器，未处理的 asyncio 异常也会写入 crash.log
    try:
        from app.utils.crash_logger import attach_asyncio_handler

        attach_asyncio_handler()
    except Exception:
        pass

    logger.info(f"启动 {config.app_name}")
    logger.info(f"监听 {config.server.host}:{config.server.port}")
    logger.info(f"配置文件: {CONFIG_FILE}  (存在={CONFIG_FILE.exists()})")
    logger.info(f"已加载媒体目录 media_dirs: {config.scraper.media_dirs or []}")

    # 初始化数据库
    from app.db.database import init_database
    await init_database()
    logger.info("数据库初始化完成")

    # 初始化模块数据库（jav / chinese / fc2 / uncensored / pornhub / western）
    try:
        from app.db.module_db import ModuleDatabase
        await ModuleDatabase.init_all()
        logger.info("模块数据库初始化完成（jav/chinese/fc2/uncensored/pornhub/western）")
    except Exception as e:
        logger.warning(f"模块数据库初始化失败: {e}")

    # 强制预配置所有 ORM mapper（避免延迟配置时泄露连接）
    try:
        from sqlalchemy.orm import configure_mappers
        configure_mappers()
    except Exception:
        pass

    # 过滤 SAWarning（ORM mapper 预配置 + 扫描器长连接在 GC 回收时产生的无害警告）
    import warnings
    from sqlalchemy.exc import SAWarning
    warnings.filterwarnings("ignore", category=SAWarning, message=".*non-checked-in connection.*")
    warnings.filterwarnings("ignore", category=SAWarning, message=".*configure_mappers.*")

    # ========== 网络存储重连（映射盘） ==========
    # 服务常以计划任务/服务方式在**非交互会话**运行，Windows 开机不会自动重建用户
    # 的持久映射盘（如 Z: -> \\dragon\JAV1）。若不在此重连：
    #   1) 下方 filter_reachable 会把网络盘判为不可达 → 启动扫描被跳过；
    #   2) 前端「选择媒体目录」浏览 S:\ 等网络盘报「路径不存在」（截图2 的根因）。
    # 放在扫描/filter_reachable 之前，同步等待其完成（已连接的盘探测很快返回）。
    try:
        from app.utils import net_drives
        _net_results = await asyncio.wait_for(
            asyncio.to_thread(net_drives.ensure_all), timeout=120
        )
        _ok = [r["drive"] for r in _net_results if r.get("connected")]
        logger.info(
            "网络存储重连完成: %d/%d 已连接%s",
            len(_ok), len(_net_results),
            (" [" + ", ".join(_ok) + "]") if _ok else "",
        )
    except asyncio.TimeoutError:
        logger.warning("网络存储重连超时(120s)，改为后台继续，不影响启动")
    except Exception as e:
        logger.warning(f"网络存储重连失败: {e}")

    # ========== 扫描控制：判断是否执行自动扫描 ==========
    from app.services.scan_control import ScanControlService
    _scan_ctrl = ScanControlService.get_instance()
    _should_scan = await _scan_ctrl.should_auto_scan()
    _scan_record_id = None
    if _should_scan:
        _scan_record_id = await _scan_ctrl.create_scan_record(scan_type="startup")

    # 启动后自动扫描各模块媒体目录（将文件写入模块数据库）
    # 受扫描控制限制：冷却期内跳过，超过重置天数重新扫描
    try:
        _startup_module_scan_tasks = []
        modules_config = getattr(config, "modules", None)
        if modules_config and _should_scan:
            module_scanner_map = {
                "jav": ("app.tasks.jav_scanner", "JavScanner"),
                "chinese": ("app.tasks.chinese_scanner", "ChineseScanner"),
                "fc2": ("app.tasks.fc2_scanner", "Fc2Scanner"),
                "uncensored": ("app.tasks.uncensored_scanner", "UncensoredScanner"),
                "pornhub": ("app.tasks.pornhub_scanner", "PornhubScanner"),
                "western": ("app.tasks.western_scanner", "WesternScanner"),
                "anime": ("app.tasks.anime_scanner", "AnimeScanner"),
            }
            # 后台收集扫描结果，用于更新记录
            _scan_results = {}
            _scan_update_lock = asyncio.Lock()

            async def _run_and_track(mod_name: str, scanner) -> None:
                async with _SCAN_CONCURRENCY_SEM:
                    result = await _run_module_scan(mod_name, scanner)
                async with _scan_update_lock:
                    _scan_results[mod_name] = result
                    # 每条子扫描完成时尝试更新总记录
                    if _scan_record_id:
                        total_all = sum(r.get("total", 0) for r in _scan_results.values())
                        added_all = sum(r.get("added_files", 0) or r.get("movies_added", 0) for r in _scan_results.values())
                        removed_all = sum(r.get("removed", 0) for r in _scan_results.values())
                        errors = [r.get("error") for r in _scan_results.values() if r.get("error")]
                        s = "failed" if errors else "running"
                        await _scan_ctrl.complete_scan_record(
                            _scan_record_id, status=s,
                            total_files=total_all, added_files=added_all,
                            removed_files=removed_all,
                            error_message="; ".join(errors) if errors else None,
                        )

            for mod_name, (mod_path, cls_name) in module_scanner_map.items():
                mod_cfg = getattr(modules_config, mod_name, None)
                if mod_cfg and getattr(mod_cfg, "enabled", False):
                    dirs = getattr(mod_cfg, "media_dirs", None) or []
                    valid_dirs = filter_reachable([str(d) for d in dirs])
                    if valid_dirs:
                        import importlib
                        if mod_name == "pornhub":
                            # 启动自动扫描也走断点续扫（checkpoint 幂等续扫，不重复入库）
                            from app.tasks.pornhub_resumable import ResumablePornhubScanner
                            scanner = ResumablePornhubScanner(valid_dirs, batch_size=200)
                        else:
                            scanner_mod = importlib.import_module(mod_path)
                            scanner_cls = getattr(scanner_mod, cls_name)
                            scanner = scanner_cls(valid_dirs)
                        asyncio.create_task(_run_and_track(mod_name, scanner))
                        _startup_module_scan_tasks.append(f"{mod_name}({len(valid_dirs)}个目录)")

        if _startup_module_scan_tasks:
            logger.info(
                f"已计划 {len(_startup_module_scan_tasks)} 个模块的后台扫描: "
                + ", ".join(_startup_module_scan_tasks)
            )
        elif not _should_scan:
            logger.info("扫描控制: 跳过本次启动自动扫描（冷却期内）")
    except Exception as e:
        logger.warning(f"模块自动扫描启动失败: {e}")
        if _scan_record_id:
            await _scan_ctrl.complete_scan_record(
                _scan_record_id, status="failed", error_message=str(e)
            )

    # 执行数据库迁移（新架构 system.db 无 movies 表，迁移仅对模块DB有意义）
    try:
        from app.db.migrations import run_migrations
        applied = await run_migrations()
        if applied:
            logger.info(f"数据库迁移完成: {', '.join(applied)}")
    except Exception as e:
        # system.db 无 movies 表是预期行为，不以 ERROR 级别记录
        if "no such table" in str(e):
            logger.debug(f"数据库迁移跳过（新架构 system.db 不需要旧迁移）: {e}")
        else:
            logger.warning(f"数据库迁移异常: {e}")

    # 启动定时任务调度器
    try:
        from app.tasks.scheduled import get_scheduled_task_manager
        scheduler = get_scheduled_task_manager()
        scheduler.start()
        logger.info("定时任务调度器已启动")
    except Exception as e:
        logger.warning(f"定时任务调度器启动失败: {e}")

    # 启动目录实时监听
    media_dirs = config.scraper.media_dirs or []
    try:
        from app.services.watcher import get_directory_watcher
        watcher = get_directory_watcher()
        watcher.start(filter_reachable([str(d) for d in media_dirs]))
    except Exception as e:
        logger.warning(f"目录监听启动失败: {e}")

    # 启动后自动递归扫描已绑定的媒体目录（导入番号/演员，无需手动触发）
    if media_dirs:
        try:
            from app.api.routes.import_ import auto_scan_media_dirs
            asyncio.create_task(
                auto_scan_media_dirs(media_dirs, recursive=True, conflict_strategy="skip")
            )
            logger.info(f"已对 {len(media_dirs)} 个媒体目录发起自动递归扫描导入")
        except Exception as e:
            logger.warning(f"自动扫描媒体目录失败: {e}")

    # 启动后一次性回填历史影片封面（修复旧导入中 cover_url 为空导致的封面缺失）
    # 启动封面回填（后台任务，不阻塞启动）
    # 新架构下封面由各模块独立管理，此任务暂时跳过
    try:
        async def _startup_backfill():
            try:
                from app.db.module_db import ModuleDatabase
                total_scanned = 0
                total_updated = 0
                for mod_name in ["jav", "fc2", "uncensored", "chinese", "western", "pornhub", "anime"]:
                    try:
                        mod_db = ModuleDatabase.get_instance(mod_name)
                        async with await mod_db.get_session() as s:
                            from sqlalchemy import text
                            result = await s.execute(
                                text("UPDATE movies SET cover_url = poster_url "
                                     "WHERE cover_url IS NULL AND poster_url IS NOT NULL")
                            )
                            total_updated += result.rowcount
                    except Exception:
                        pass
                if total_updated:
                    logger.info(f"封面回填完成: 更新 {total_updated} 部封面")
            except Exception:
                pass  # 封面回填是可选优化，静默跳过
        asyncio.create_task(_startup_backfill())
    except Exception:
        pass

    # 初始化插件系统 + 注册爬虫插件
    try:
        from app.services.plugin_manager import get_plugin_manager
        from app.services.plugin_loader_crawler import init_crawler_plugins
        pm = get_plugin_manager()
        crawler_count = init_crawler_plugins()
        total = len(pm.list_plugins())
        logger.info(f"插件系统初始化完成：共 {total} 个插件，已注册 {crawler_count} 个爬虫插件")
    except Exception as e:
        logger.warning(f"插件系统初始化失败: {e}")

    # 应用数据库中保存的站点优先级/启用状态到爬虫实例（使「站点优先级」设置真实生效）
    try:
        from app.crawlers.provider import get_provider
        from app.db.system_db import SystemDatabase
        from app.db.system_models import Setting
        from sqlalchemy import select

        db = SystemDatabase.get_instance()
        async with db.session_factory() as _sess:
            _result = await _sess.execute(select(Setting))
            _crawler_settings = {
                row.key: row.value
                for row in _result.scalars().all()
                if row.key and row.key.startswith("crawler_")
            }
        get_provider().apply_saved_settings(_crawler_settings)
        logger.info(f"已应用 {len(_crawler_settings)} 条站点优先级/启用设置到爬虫实例")
    except Exception as e:
        logger.warning(f"应用站点优先级设置失败: {e}")

    # 启动 CookieCloud 自动同步
    try:
        from app.services.cookiecloud import cookiecloud_service
        if config.cookiecloud.enabled:
            await cookiecloud_service.start_auto_sync()
            logger.info("CookieCloud 自动同步已启动")
        else:
            logger.info("CookieCloud 未启用，跳过自动同步")
    except Exception as e:
        logger.warning(f"CookieCloud 自动同步启动失败: {e}")

    # 启动 CloudDrive2 客户端
    try:
        from app.services.cloud_drive2 import cloud_drive2_client
        await cloud_drive2_client.start()
        if config.cloud_drive2.enabled:
            logger.info(f"CloudDrive2 客户端已启动: {config.cloud_drive2.url}")
    except Exception as e:
        logger.warning(f"CloudDrive2 客户端启动失败: {e}")

    # 启动 115 网盘客户端
    try:
        from app.services.pan_115 import pan_115_client
        await pan_115_client.start()
        if config.pan_115.enabled:
            logger.info(f"115 网盘客户端已启动")
    except Exception as e:
        logger.warning(f"115 网盘客户端启动失败: {e}")

    # 启动下载器管理器（§7.11 统一对接 qBittorrent / Transmission / Aria2）
    try:
        from app.services.downloader_manager import downloader_manager
        await downloader_manager.start_all()
        if downloader_manager.list_available():
            logger.info(f"下载器管理器已启动，激活下载器: {config.downloader.active or '(未设置)'}")
        else:
            logger.info("下载器管理器未启用（无已启用的下载器配置）")
    except Exception as e:
        logger.warning(f"下载器管理器启动失败: {e}")

    # 启动自动备份服务（Phase 6 生产级部署）
    try:
        from app.services.backup import backup_service
        backup_service.start_scheduled()
        if config.backup.enabled:
            logger.info(f"自动备份已启动: {config.backup.interval} @ {config.backup.schedule_time}")
        else:
            logger.info("自动备份未启用（可在配置中开启 backup.enabled）")
    except Exception as e:
        logger.warning(f"自动备份启动失败: {e}")

    # 启动订阅自动下载服务（v4.1 A1：演员/系列订阅自动搜索下载）
    try:
        from app.services.subscription_downloader import subscription_downloader_service
        await subscription_downloader_service.start()
        if subscription_downloader_service.is_running:
            logger.info("订阅自动下载服务已启动")
        else:
            logger.info("订阅自动下载服务未启用（可在配置中开启 subscription_downloader.enabled）")
    except Exception as e:
        logger.warning(f"订阅自动下载服务启动失败: {e}")

    # 启动自动整理定时任务（v4.1 B1：每小时检查一次已观看视频并按规则移动）
    try:
        from apscheduler.triggers.interval import IntervalTrigger
        from app.services.file_organize import auto_organize_watched
        from app.utils.module_helper import get_module_session
        from app.utils.scheduler_factory import make_scheduler

        _auto_organize_scheduler = make_scheduler()

        async def _auto_organize_job():
            """定时执行自动整理检查（jav 模块库）

            注意：auto_organize_watched 内部查询的 AutoOrganizeRule / Movie /
            PlayHistory 均为「模块库」模型（挂 JAV_BASE 等），必须用模块会话，
            不能用 system.db 会话——否则会在 system.db 上执行 SELECT ... FROM
            auto_organize_rules 而报 no such table。
            """
            try:
                session = await get_module_session("jav")
                try:
                    summary = await auto_organize_watched(session, module="jav")
                    await session.commit()
                    if summary.get("processed"):
                        logger.info(
                            f"自动整理定时任务完成：处理 {summary['processed']} 部，"
                            f"移动 {summary['moved']}，复制 {summary['copied']}"
                        )
                except Exception as exc:
                    await session.rollback()
                    logger.error(f"自动整理定时任务异常: {exc}")
                finally:
                    await session.close()
            except Exception as exc:
                logger.error(f"自动整理定时任务异常: {exc}")

        _auto_organize_scheduler.add_job(
            _auto_organize_job,
            trigger=IntervalTrigger(hours=1),
            id="auto_organize_watched",
            replace_existing=True,
        )
        _auto_organize_scheduler.start()
        logger.info("自动整理定时任务已启动（每小时检查一次）")
    except Exception as e:
        logger.warning(f"自动整理定时任务启动失败: {e}")

    # 启动 LTX 账号自动化（2026-12-29）：
    #   00:03 每日签到（+贡献值，长期提升账号等级与每日领取额度）
    #   00:06 目录指纹检查，有变化则开启新一轮分批快照
    #   00:10 按当日额度自动领取下载链接（Lv.1=120，升级后自动按新额度，不写死 120）
    #   每 30s 分批快照续跑（进度未完成时），429 冷却期自动跳过
    try:
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger
        from app.services.ltx_auto_claim import checkin_daily, claim_links_auto
        from app.utils.scheduler_factory import make_scheduler

        _ltx_claim_scheduler = make_scheduler()

        async def _ltx_checkin_job():
            try:
                from app.services.ltx_account import ensure_credential
                ens = await asyncio.to_thread(ensure_credential)
                if ens.get("action") == "auto_login":
                    logger.info("LTX 凭证临期自动登录：ok=%s", ens.get("ok"))
                res = await asyncio.to_thread(checkin_daily)
                if res.get("ok"):
                    logger.info("LTX 每日签到：%s，贡献值 %s（累计签到 %s 天）",
                                "今日已签" if res.get("already") else "签到成功",
                                res.get("score"), res.get("checkins"))
                else:
                    logger.warning("LTX 每日签到失败: %s", res.get("error") or res)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LTX 每日签到异常: %s", exc)

        async def _ltx_credential_guard_job():
            """凭证体检：临期/过期且已配账号密码时自动登录续期（不请求源站则零开销）。"""
            try:
                from app.services.ltx_account import ensure_credential
                ens = await asyncio.to_thread(ensure_credential)
                if ens.get("action") == "auto_login":
                    logger.info("LTX 凭证体检自动登录：ok=%s", ens.get("ok"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("LTX 凭证体检异常: %s", exc)

        async def _ltx_auto_claim_job():
            try:
                res = await asyncio.to_thread(claim_links_auto, None, 2000)
                if res.get("count"):
                    logger.info("LTX 自动领取完成：%s 条，额度 %s",
                                res["count"], res.get("quota"))
                else:
                    logger.info("LTX 自动领取跳过：%s",
                                res.get("skipped") or res.get("error") or "无可领项")
            except Exception as exc:  # noqa: BLE001
                logger.warning("LTX 自动领取异常: %s", exc)

        # 注意：JAVDB LTX 补链不设每日定时自动跑——2026-12-29 批量查询触发 JAVDB 官方
        # 「浏览过快」临时封禁（BannedUser），改为仅前端手动慢速触发并带封禁熔断保护。

        async def _ltx_daily_catalog_job():
            """每日目录指纹检查：有变化则开启新一轮分批快照（无变化仅 1 次轻量请求）。"""
            try:
                import time as _t
                from app.api.routes import jav_routes as _jr
                if _jr._ltx_rate_limit_until > _t.time():
                    return
                lock = _jr._ltx_lock()
                if lock.locked():
                    return
                async with lock:
                    res = await asyncio.to_thread(_jr._do_ltx_refresh, 1, False)
                    if res.get("ok"):
                        logger.info(
                            "LTX 每日目录检查：unchanged=%s partial=%s done=%s（%s/%s）",
                            res.get("unchanged"), res.get("partial"), res.get("done"),
                            res.get("next_offset"), res.get("total"),
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("LTX 每日目录检查异常: %s", exc)

        _ltx_claim_scheduler.add_job(
            _ltx_checkin_job,
            trigger=CronTrigger(hour=0, minute=3),
            id="ltx_checkin_daily",
            replace_existing=True,
        )
        _ltx_claim_scheduler.add_job(
            _ltx_daily_catalog_job,
            trigger=CronTrigger(hour=0, minute=6),
            id="ltx_daily_catalog",
            replace_existing=True,
        )
        _ltx_claim_scheduler.add_job(
            _ltx_auto_claim_job,
            trigger=CronTrigger(hour=0, minute=10),
            id="ltx_auto_claim_daily",
            replace_existing=True,
        )

        async def _ltx_batch_resume_job():
            try:
                from app.services import ltx_archive
                prog = ltx_archive.read_sync_progress()
                if not prog or prog.get("done"):
                    return
                import time as _t
                from app.api.routes import jav_routes as _jr
                if _jr._ltx_rate_limit_until > _t.time():
                    return
                lock = _jr._ltx_lock()
                if lock.locked():
                    return
                async with lock:
                    res = await asyncio.to_thread(_jr._do_ltx_refresh, 1, False)
                    if res.get("ok"):
                        logger.info(
                            "LTX 分批快照续跑：offset %s → %s / %s，done=%s",
                            res.get("batch_offset"), res.get("next_offset"),
                            res.get("total"), res.get("done"),
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("LTX 分批快照续跑异常: %s", exc)

        _ltx_claim_scheduler.add_job(
            _ltx_credential_guard_job,
            trigger=CronTrigger(hour="6,12,18,23", minute=50),
            id="ltx_credential_guard",
            replace_existing=True,
        )
        _ltx_claim_scheduler.add_job(
            _ltx_batch_resume_job,
            trigger=IntervalTrigger(seconds=30),
            id="ltx_batch_resume",
            replace_existing=True,
        )
        _ltx_claim_scheduler.start()

        async def _ltx_auto_claim_startup():
            # 启动补签（已签安全返回）；等握手限流窗口过后再领取
            await _ltx_checkin_job()
            await asyncio.sleep(65)
            await _ltx_auto_claim_job()

        asyncio.create_task(_ltx_auto_claim_startup())
        logger.info(
            "LTX 每日任务已启动：00:03 签到 / 00:06 目录快照 / 00:10 领取链接 / "
            "每 30s 分批续跑 / 凭证体检（6/12/18/23 点 50 分，已配账号自动登录）；JAVDB 补链为手动慢速防封号模式"
        )
    except Exception as e:
        logger.warning(f"LTX 自动任务启动失败: {e}")

    # 启动配置监视器：GUI 工具修改 media_dirs 后自动重新扫描（无需重启服务端）
    try:
        asyncio.create_task(_watch_config_and_rescan(poll_interval=5))
    except Exception as e:
        logger.warning(f"配置监视器启动失败: {e}")

    # 定期数据库 ANALYZE（按预算分批续跑，避免大库阻塞请求）
    try:
        global _db_analyze_task
        _db_analyze_task = asyncio.create_task(_db_analyze_loop())
        logger.info("定期数据库维护任务已计划启动（60s 后首跑，每 6 小时一次）")
    except Exception as e:
        logger.warning(f"定期数据库维护启动失败: {e}")

    # 启动内置 Xray 代理管理器（v6：如果有节点则自动拉起 xray）
    try:
        from app.services.proxy_manager import get_proxy_manager
        _proxy_mgr = get_proxy_manager()
        # 若节点池非空，异步拉起 xray（不阻塞启动流程）
        if _proxy_mgr.list_nodes():
            asyncio.create_task(_proxy_mgr.start())
            logger.info("内置 Xray 代理: 已计划启动 (节点数=%d)", len(_proxy_mgr.list_nodes()))
        else:
            logger.info("内置 Xray 代理: 节点池为空，跳过启动")
    except Exception as e:
        logger.warning(f"内置 Xray 代理启动失败: {e}")

    yield

    # 关闭时(每个服务使用 asyncio.wait_for 设置超时,避免单个服务卡死阻塞整个关闭)
    # 默认关闭超时:5 秒(网络客户端)/ 10 秒(数据库)
    SHUTDOWN_TIMEOUT_NETWORK = 5.0
    SHUTDOWN_TIMEOUT_DB = 10.0

    async def _safe_close(name: str, coro, timeout: float):
        """安全关闭协程,带超时和异常捕获

        用 asyncio.wait_for 包裹协程,超时后强制取消并跳过,
        避免单个服务卡死阻塞整个应用关闭流程。
        """
        try:
            await asyncio.wait_for(coro, timeout=timeout)
            logger.info(f"{name}已停止")
        except asyncio.TimeoutError:
            logger.warning(f"{name}关闭超时({timeout}s),已强制跳过")
        except Exception as e:
            logger.warning(f"{name}关闭失败: {e}")

    # === 同步关闭的服务(无网络 IO,直接调用) ===
    # 目录监听
    try:
        from app.services.watcher import get_directory_watcher
        get_directory_watcher().stop()
        logger.info("目录监听已停止")
    except Exception as e:
        logger.warning(f"目录监听停止失败: {e}")

    # 内置 Xray 代理
    try:
        from app.services.proxy_manager import get_proxy_manager
        await _safe_close("内置Xray代理", get_proxy_manager().stop(), timeout=5.0)
    except Exception as e:
        logger.warning(f"内置Xray代理停止失败: {e}")

    # 自动备份服务(纯线程)
    try:
        from app.services.backup import backup_service
        backup_service.stop_scheduled()
        logger.info("自动备份已停止")
    except Exception as e:
        logger.warning(f"自动备份停止失败: {e}")

    # 定期数据库 ANALYZE 任务
    try:
        if _db_analyze_task is not None:
            _db_analyze_task.cancel()
            try:
                await _db_analyze_task
            except asyncio.CancelledError:
                pass
            _db_analyze_task = None
    except Exception as e:
        logger.warning(f"定期数据库维护停止失败: {e}")

    # 自动整理定时任务(AsyncIOScheduler.shutdown 是同步方法)
    try:
        if _auto_organize_scheduler is not None:
            _auto_organize_scheduler.shutdown(wait=False)
            _auto_organize_scheduler = None
            logger.info("自动整理定时任务已停止")
    except Exception as e:
        logger.warning(f"自动整理定时任务停止失败: {e}")

    # 定时任务调度器
    try:
        from app.tasks.scheduled import get_scheduled_task_manager
        scheduler = get_scheduled_task_manager()
        scheduler.stop()
        logger.info("定时任务调度器已停止")
    except Exception as e:
        logger.warning(f"定时任务调度器停止失败: {e}")

    # === 异步关闭的服务(有网络 IO,用 asyncio.wait_for 包裹超时) ===
    # CookieCloud 自动同步
    try:
        from app.services.cookiecloud import cookiecloud_service
        await _safe_close(
            "CookieCloud 自动同步",
            cookiecloud_service.stop_auto_sync(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"CookieCloud 停止失败: {e}")

    # CloudDrive2 客户端
    try:
        from app.services.cloud_drive2 import cloud_drive2_client
        await _safe_close(
            "CloudDrive2 客户端",
            cloud_drive2_client.close(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"CloudDrive2 客户端关闭失败: {e}")

    # 115 网盘客户端
    try:
        from app.services.pan_115 import pan_115_client
        await _safe_close(
            "115 网盘客户端",
            pan_115_client.close(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"115 网盘客户端关闭失败: {e}")

    # 下载器管理器
    try:
        from app.services.downloader_manager import downloader_manager
        await _safe_close(
            "下载器管理器",
            downloader_manager.close_all(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"下载器管理器关闭失败: {e}")

    # 订阅自动下载服务
    try:
        from app.services.subscription_downloader import subscription_downloader_service
        await _safe_close(
            "订阅自动下载服务",
            subscription_downloader_service.stop(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"订阅自动下载服务停止失败: {e}")

    # HTTP 客户端
    try:
        from app.utils.http_client import close_http_client
        await _safe_close(
            "HTTP 客户端",
            close_http_client(),
            SHUTDOWN_TIMEOUT_NETWORK,
        )
    except Exception as e:
        logger.warning(f"HTTP 客户端关闭失败: {e}")

    # 数据库连接(最后关闭,给较长时间)
    try:
        from app.db.database import get_database
        await _safe_close(
            "数据库连接",
            get_database().close(),
            SHUTDOWN_TIMEOUT_DB,
        )
    except Exception as e:
        logger.warning(f"数据库关闭失败: {e}")

    # 模块数据库关闭
    try:
        from app.db.module_db import ModuleDatabase
        await _safe_close(
            "模块数据库",
            ModuleDatabase.close_all(),
            SHUTDOWN_TIMEOUT_DB,
        )
    except Exception as e:
        logger.warning(f"模块数据库关闭失败: {e}")

    logger.info("应用关闭")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """生命周期外层包装：确保启动/关闭阶段的异常一定被记录下来。

    2026-08-05 新增。此前 lifespan 内任何异常都会直接冒泡给 uvicorn，
    uvicorn 打印 "Application startup failed. Exiting." 后调用 sys.exit(3)，
    控制台窗口一关，完整 traceback 就永久丢失了。
    这里在异常冒泡前先把现场写进 crash.log，并在控制台给出明确的排查指引。
    """
    try:
        async with _lifespan_impl(app):
            yield
    except Exception as e:
        try:
            from app.utils.crash_logger import get_log_dir, log_crash

            crash_path = log_crash(type(e), e, e.__traceback__, context="应用启动/关闭失败")
            log_dir = get_log_dir()
        except Exception:
            crash_path = None
            log_dir = None

        # logger 可能尚未配置完成，双通道输出确保信息不丢
        banner = (
            "\n" + "!" * 78 + "\n"
            f"  应用启动失败: {type(e).__name__}: {e}\n"
        )
        if crash_path:
            banner += f"  完整堆栈已写入: {crash_path}\n"
        if log_dir:
            banner += f"  错误日志: {log_dir / 'error.log'}\n"
        banner += "!" * 78 + "\n"

        try:
            sys.__stderr__.write(banner)
            sys.__stderr__.flush()
        except Exception:
            pass

        try:
            logger.exception("应用启动失败，完整堆栈如下")
        except Exception:
            pass

        raise


def create_app() -> FastAPI:
    """创建 FastAPI 应用"""
    config = get_config()

    app = FastAPI(
        title=config.app_name,
        description="龙魂视频管理系统 - 视频元数据刮削与管理平台",
        version="3.0.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    # 全局未捕获异常处理器：把完整堆栈写进日志，避免 500 只返回 "Internal Server Error"
    # 而无从排查（排查里番播放端点 500 时新增）。
    from fastapi import Request as _Request
    from fastapi.responses import JSONResponse as _JSONResponse

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: _Request, exc: Exception):
        logger.error("未捕获异常 %s %s: %s", request.method, request.url.path, exc, exc_info=True)
        return _JSONResponse(
            status_code=500,
            content={"detail": f"{type(exc).__name__}: {exc}"},
        )

    logger.info("="*50)
    logger.info("create_app() 开始创建应用")
    
    # 测试路由 - 第一个就注册，绝对能访问到
    @app.get("/test", include_in_schema=False)
    async def test_page():
        logger.info("访问 /test 路由")
        return {"message": "测试成功！", "status": "ok"}
    
    logger.info("✅ 测试路由 /test 已注册")

    # CORS 中间件统一在 AuthMiddleware 之后注册（即最外层），
    # 否则 OPTIONS 预检请求会被 AuthMiddleware 拦截返回 401，
    # 导致浏览器跨域（如网页版以 127.0.0.1 访问、SPA 调 localhost:8420）全部失败。
    # 详见文件末尾 app.add_middleware(AuthMiddleware) 之后的注册。

    # 性能优化中间件（响应缓存 + 计时 + 缓存管理端点）
    apply_performance_middleware(app)

    # Prometheus 指标采集中间件（自动统计 HTTP 请求计数/延迟）
    try:
        from app.services.metrics import MetricsMiddleware
        app.add_middleware(MetricsMiddleware)
        logger.info("✅ Prometheus 指标中间件已注册")
    except Exception as e:
        logger.warning(f"指标中间件注册失败: {e}")

    
    # 根路径与 /login 直接返回 SPA（index.html），由前端路由接管登录态
    logger.info("准备注册根路径和登录路由")
    @app.get("/", include_in_schema=False)
    async def root_page():
        logger.info("访问根路径 /")
        if static_dir:
            return FileResponse(str(static_dir / "index.html"), headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<h1>前端资源未找到</h1>")

    @app.get("/login", include_in_schema=False)
    async def login_page():
        logger.info("访问登录页 /login")
        if static_dir:
            return FileResponse(str(static_dir / "index.html"), headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<h1>前端资源未找到</h1>")

    logger.info("✅ 根路径和登录路由已注册（已指向 SPA）")

    # 先查找 static_dir（调试路由需要用到）
    static_dir = None
    
    # 策略1：环境变量（最可靠，由 mdcx_server.py 启动时设置）
    env_static = os.getenv("MDCX_STATIC_DIR")
    if env_static:
        candidate = Path(env_static)
        if candidate.exists() and (candidate / "index.html").exists():
            static_dir = candidate
            logger.info(f"静态目录(env): {static_dir}")
    
    # 策略2：PyInstaller 打包后 sys._MEIPASS 目录
    if not static_dir:
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass:
            candidate = Path(meipass) / "static"
            if candidate.exists() and (candidate / "index.html").exists():
                static_dir = candidate
                logger.info(f"静态目录(meipass): {static_dir}")
    
    # 策略3：当前工作目录
    if not static_dir:
        candidate = Path.cwd() / "static"
        if candidate.exists() and (candidate / "index.html").exists():
            static_dir = candidate
            logger.info(f"静态目录(cwd): {static_dir}")
    
    # 策略4：项目根目录
    if not static_dir:
        candidate = PROJECT_ROOT / "static"
        if candidate.exists() and (candidate / "index.html").exists():
            static_dir = candidate
            logger.info(f"静态目录(project): {static_dir}")
    
    # 策略5：打包后 exe 相关路径暴力搜索
    if not static_dir and getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).parent
        for sub in [
            "static",
            "../static",
            "_internal/static",
            "../../static",
        ]:
            candidate = (exe_dir / sub).resolve()
            if candidate.exists() and (candidate / "index.html").exists():
                static_dir = candidate
                logger.info(f"静态目录(exe): {static_dir}")
                break
    
    # 策略6：通过 MDCX_EXE_DIR 环境变量（由 mdcx_server.py 最新版设置）
    if not static_dir:
        exe_dir_str = os.getenv("MDCX_EXE_DIR")
        if exe_dir_str:
            exe_dir = Path(exe_dir_str)
            for sub in ["static", "../static", "_internal/static"]:
                candidate = (exe_dir / sub).resolve()
                if candidate.exists() and (candidate / "index.html").exists():
                    static_dir = candidate
                    logger.info(f"静态目录(MDCX_EXE_DIR): {static_dir}")
                    break

    # 调试端点（不认证，用于调试）- 必须在 SPA 路由之前注册！
    @app.get("/api/debug/paths")
    async def debug_paths():
        """调试：查看所有路径"""
        env_static = os.getenv("MDCX_STATIC_DIR")
        paths = {
            "PROJECT_ROOT": str(PROJECT_ROOT),
            "__file__": __file__,
            "cwd": str(Path.cwd()),
            "sys._MEIPASS": str(getattr(sys, '_MEIPASS', '')),
            "MDCX_STATIC_DIR env": env_static or "(not set)",
            "static_mounted": str(static_dir) if static_dir else None,
        }
        # 添加静态文件候选路径检查
        candidates = [
            ("_MEIPASS/static", Path(getattr(sys, '_MEIPASS', '')) / "static" if getattr(sys, '_MEIPASS', None) else None),
            ("MDCX_STATIC_DIR", Path(env_static) if env_static else None),
            ("CWD/static", Path.cwd() / "static"),
            ("PROJECT_ROOT/static", PROJECT_ROOT / "static"),
        ]
        for label, c in candidates:
            if c:
                paths[f"candidate_{label}"] = {
                    "path": str(c),
                    "exists": c.exists(),
                    "has_index": (c / "index.html").exists() if c.exists() else False
                }
            else:
                paths[f"candidate_{label}"] = None
        return paths
    
    logger.info("✅ 调试路由 /api/debug/paths 已注册")

    # 注册 API 路由（延迟导入，避免模块级导入影响启动速度）
    from app.api import api_router
    app.include_router(api_router, prefix="/api/v1")

    # 注册 WebSocket 路由（不走 /api/v1 前缀，便于前端直连）
    from app.services.websocket import router as ws_router_mod
    app.include_router(ws_router_mod)
    logger.info("✅ WebSocket 路由 /ws/logs 已注册")

    # 注册 Emby 协议兼容路由（不走 /api/v1 前缀，挂载在 /emby 路径下）
    from app.api.routes.emby_compat import router as emby_router_mod
    app.include_router(emby_router_mod, prefix="/emby")
    logger.info("✅ Emby 协议兼容路由 /emby/* 已注册")

    # 注册 TVBox 开放接口路由（不走 /api/v1 前缀，挂载在 /tvbox 路径下）
    from app.api.routes.tvbox import router as tvbox_router_mod
    app.include_router(tvbox_router_mod, prefix="/tvbox")
    logger.info("✅ TVBox 开放接口路由 /tvbox/* 已注册")

    # 注册 MacCMS v10 采集接口路由（不走 /api/v1 前缀，挂载在 /maccms 路径下）
    from app.api.routes.maccms import router as maccms_router_mod
    app.include_router(maccms_router_mod, prefix="/maccms")
    logger.info("✅ MacCMS 采集接口路由 /maccms/* 已注册")

    # 注册 WebDAV 服务端路由（不走 /api/v1 前缀，挂载路径可配置，默认 /webdav）
    # 注意：必须在 SPA 回退路由之前注册，否则会被 /{full_path:path} 拦截
    try:
        webdav_cfg = config.webdav_server
        if webdav_cfg.enabled:
            from app.services.webdav_server import router as webdav_router_mod
            mount_path = webdav_cfg.mount_path.rstrip("/") or "/webdav"
            app.include_router(webdav_router_mod, prefix=mount_path)
            logger.info(f"✅ WebDAV 服务端路由 {mount_path}/* 已注册（布局: {webdav_cfg.virtual_layout}）")
        else:
            logger.info("ℹ️ WebDAV 服务端未启用（可在配置中开启 webdav_server.enabled）")
    except Exception as e:
        logger.warning(f"WebDAV 服务端路由注册失败: {e}")

    # 注册 Metatube 兼容路由（不走 /api/v1 前缀，挂载到 /metatube 根路径，供 Jellyfin 调用）
    # 注意：必须在 SPA 回退路由之前注册
    try:
        from app.api.routes.metatube import router as metatube_router_mod
        mt_cfg = config.metatube
        mt_path = mt_cfg.base_path.rstrip("/") or "/metatube"
        app.include_router(metatube_router_mod, prefix=mt_path)
        if mt_cfg.enabled:
            logger.info(f"✅ Metatube 兼容路由 {mt_path}/* 已注册（插件名: {mt_cfg.plugin_name}）")
        else:
            logger.info(f"ℹ️ Metatube 兼容路由 {mt_path}/* 已注册但未启用")
    except Exception as e:
        logger.warning(f"Metatube 兼容路由注册失败: {e}")

    # 注册 Prometheus 指标端点（不走 /api/v1 前缀，无认证，供 Prometheus 直连抓取）
    # 注意：必须在 SPA 回退路由之前注册
    @app.get("/metrics", include_in_schema=False)
    async def standalone_metrics():
        from app.services.metrics import generate_metrics_text, get_content_type, collect_db_metrics
        await collect_db_metrics()
        text = generate_metrics_text()
        return Response(content=text, media_type=get_content_type())
    logger.info("✅ Prometheus 指标端点 /metrics 已注册")
    
    # 记录最终结果
    if static_dir:
        logger.info(f"前端资源目录: {static_dir}")
    else:
        logger.error(f"静态文件目录在所有策略中均未找到！")
        logger.error(f"  sys._MEIPASS: {getattr(sys, '_MEIPASS', 'N/A')}")
        logger.error(f"  PROJECT_ROOT: {PROJECT_ROOT}")
        logger.error(f"  CWD: {Path.cwd()}")
        logger.error(f"  MDCX_STATIC_DIR: {os.getenv('MDCX_STATIC_DIR', 'N/A')}")
        logger.error(f"  sys.executable: {sys.executable if getattr(sys, 'frozen', False) else 'N/A'}")
    
    if static_dir:
        assets_dir = static_dir / "assets"
        
        # 直接路由提供静态资源（避免 app.mount 在打包环境中的兼容问题）
        @app.get("/assets/{file_path:path}", include_in_schema=False)
        async def serve_assets(file_path: str):
            target = (assets_dir / file_path).resolve()
            # 安全检查：防止目录穿越
            if str(target).startswith(str(assets_dir.resolve())) and target.exists() and target.is_file():
                # 带 hash 的静态资源可以长期缓存
                headers = {"Cache-Control": "public, max-age=31536000, immutable"}
                return FileResponse(str(target), headers=headers)
            return Response(status_code=404)
        
        # favicon
        @app.get("/favicon.svg", include_in_schema=False)
        async def serve_favicon():
            favicon = static_dir / "favicon.svg"
            if favicon.exists():
                return FileResponse(str(favicon))
            return Response(status_code=404)
        
        @app.get("/favicon.ico", include_in_schema=False)
        async def serve_favicon_ico():
            favicon = static_dir / "favicon.ico"
            if favicon.exists():
                return FileResponse(str(favicon))
            return Response(status_code=404)
        
        # SPA 路由：所有非 API 请求返回 index.html
        @app.api_route("/{full_path:path}", methods=["GET"], include_in_schema=False)
        async def serve_spa(full_path: str):
            # 排除 api、assets、webdav 等路径
            if any(full_path.startswith(p) for p in ("api/", "assets/", "webdav/", "emby/", "tvbox/")):
                # 返回 404 而非裸 dict（裸 dict 会被 FastAPI 默认包成 200，
                # 导致未注册的媒体端点如 /{mod}/movies/{id}/cover/file 返回 200+application/json 而裂图）
                return JSONResponse({"detail": "Not Found"}, status_code=404)
            # 静态资源直接返回文件（不经过 SPA）
            target = (static_dir / full_path).resolve()
            if target.exists() and target.is_file() and str(target).startswith(str(static_dir.resolve())):
                return FileResponse(str(target))
            # index.html 不缓存，确保用户总能拿到最新版本
            return FileResponse(str(static_dir / "index.html"), headers={"Cache-Control": "no-cache"})
        

        logger.info(f"前端静态资源目录: {static_dir}")
    else:
        logger.error(f"静态文件目录未找到！")
        logger.error(f"  PROJECT_ROOT: {PROJECT_ROOT}")
        logger.error(f"  CWD: {Path.cwd()}")
        logger.error(f"  MDCX_STATIC_DIR env: {os.getenv('MDCX_STATIC_DIR')}")

    # 调试端点已在前面注册（避免被 SPA 路由拦截）

    # 打印所有已注册的路由（调试用）
    logger.info("="*50)
    logger.info("所有已注册的路由：")
    for route in app.routes:
        methods = getattr(route, "methods", None) or {"WS"}
        route_name = getattr(route, "name", None) or getattr(route, "path", "?")
        route_path = getattr(route, "path", None) or getattr(route, "paths", "?")
        logger.info(f"  - {route_name}: {route_path} ({methods})")
    logger.info("="*50)
    
    logger.info("✅ 应用创建完成！")

    # 本地图片条件缓存中间件（纯 ASGI，比 session_cleanup/Auth/CORS 更内层）
    # Starlette 中先 add 的中间件更靠内：本行在 session_cleanup 之前注册，
    # 因此能在 BaseHTTPMiddleware 重包装之后仍拿到 ETag/Last-Modified 头
    # （BaseHTTPMiddleware 会透传 start 的 headers，已实测）。
    # 作用：把本地图片的 max-age=86400 改成 no-cache，并补上 Starlette 缺失的
    # If-None-Match / If-Modified-Since → 304 处理，使「换封面 / 换头像」后
    # 浏览器立即拿到新图（详见 image_cache.py 文件头）。
    # 非图片、无 ETag、非 200、非 GET/HEAD 一律原样透传，不影响 CORS 预检。
    # 写操作限流（只读豁免、强制刮削仍受控；默认 300 次/分钟，环境变量可调）
    # 位于 AuthMiddleware 内层、ImageRevalidationMiddleware 外层：
    # 认证通过的写请求先计入限流，只读浏览/图片缓存不受影响。
    from app.middleware.write_rate_limit import WriteRateLimitMiddleware
    app.add_middleware(WriteRateLimitMiddleware)

    from app.middleware.image_cache import ImageRevalidationMiddleware
    app.add_middleware(ImageRevalidationMiddleware)

    # 请求级数据库会话回收中间件
    # 根治 ModuleDatabase / SystemDatabase 裸 session 泄漏：大量路由用
    # `session = await db.get_session()` 但忘记 close，连接最终靠 GC 回收并触发
    # SAWarning "non-checked-in connection"。该中间件在响应送出后统一关闭所有
    # 在 get_session() 中登记的 session，彻底消除泄漏（已 async with 管理的重复 close 幂等）。
    from app.db.session_registry import session_cleanup_middleware
    app.middleware("http")(session_cleanup_middleware)

    # 认证中间件（保护所有 API）- ASGI 方式（兼容 app.mount）
    from app.api.auth_middleware import AuthMiddleware
    app.add_middleware(AuthMiddleware)

    # CORS 中间件（最外层）：必须放在 AuthMiddleware 之后，
    # 这样浏览器发出的 OPTIONS 预检请求会先被 CORS 处理并返回 200，
    # 不会被 AuthMiddleware 拦截成 401，跨域访问网页版才不会报 CORS 错误。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    return app


# 创建应用实例
app = create_app()


if __name__ == "__main__":
    import uvicorn

    config = get_config()
    uvicorn.run(
        "app.main:app",
        host=config.server.host,
        port=config.server.port,
        workers=config.server.workers,
        reload=config.server.debug,
    )
