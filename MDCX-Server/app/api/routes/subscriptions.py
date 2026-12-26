"""演员订阅 + 新片监控路由"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

import asyncio

from app.db.module_db import ModuleDatabase
from app.services import actor_subscription as svc
from app.services import actor_subscription_online as online_svc
from app.utils.module_helper import get_module_session

router = APIRouter()


class SubscribeRequest(BaseModel):
    actor_id: int
    notify_new_movie: bool = True
    user_id: Optional[int] = None  # 可选，默认 None（全局订阅）


async def _subs_session(module: str = "jav") -> AsyncSession:
    """依赖：订阅数据按模块分库存放（jav.db / fc2.db ...），必须用模块会话而非系统库会话。

    路由原先注入的是 app.db.database.get_session()（系统库 system.db），
    而 actor_subscriptions 表定义在各模块的 Base（JAV_BASE 等）元数据里，
    挂在模块库（如 jav.db）中。用系统库会话查询会直接报 no such table。
    """
    return await get_module_session(module)


# ============================================================================
# JavDB 检测护栏（F0-2 接线）
# ============================================================================

@router.get("/javdb-guard/status")
async def javdb_guard_status():
    """查看 JavDB 检测批次/停用冷却状态。"""
    return online_svc.guard_status_dict()


@router.post("/javdb-guard/start-batch")
async def javdb_guard_start_batch(force: bool = False):
    """显式开启新一轮检测批次（默认 5 分钟内防重复启动）。"""
    from app.services.javdb_rate_guard import get_javdb_rate_guard

    started = get_javdb_rate_guard().start_new_batch(force=force)
    return {"started": started, "guard": online_svc.guard_status_dict()}


@router.post("/javdb-guard/reset")
async def javdb_guard_reset():
    """手动解除停用/限流冷却（确认账号恢复后使用）。"""
    from app.services.javdb_rate_guard import reset_javdb_rate_guard

    reset_javdb_rate_guard()
    return {"ok": True, "guard": online_svc.guard_status_dict()}


@router.post("/sync-due-online")
async def sync_due_online_endpoint(
    module: str = "jav",
    min_interval: float = Query(86400, ge=0),
    force: bool = False,
    session: AsyncSession = Depends(_subs_session),
):
    """按最近检测时间筛选到期演员，每批最多 5 人串行同步 JavDB 在线片单。"""
    return await online_svc.sync_due_online(
        session, module, min_interval=min_interval, force=force,
    )


@router.get("")
async def list_subs(
    user_id: Optional[int] = None,
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """列出订阅"""
    items = await svc.list_subscriptions(user_id, session, module=module)
    return {"items": items}


@router.post("")
async def subscribe_actor(
    body: SubscribeRequest,
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """订阅演员"""
    try:
        result = await svc.subscribe(
            user_id=body.user_id,
            actor_id=body.actor_id,
            notify_new_movie=body.notify_new_movie,
            session=session,
            module=module,
        )
        return result
    except Exception as e:
        raise HTTPException(500, str(e))


@router.delete("/{actor_id}")
async def unsubscribe_actor(
    actor_id: int,
    user_id: Optional[int] = None,
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """取消订阅"""
    success = await svc.unsubscribe(user_id, actor_id, session, module=module)
    return {"ok": success}


@router.get("/check/{actor_id}")
async def check_actor(
    actor_id: int,
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """检查指定演员的新片"""
    new_movies = await svc.check_new_movies_for_actor(actor_id, session, module=module)
    return {
        "actor_id": actor_id,
        "new_count": len(new_movies),
        "new_movies": [
            {
                "id": m.id,
                "code": m.code,
                "title": m.title,
                "release_date": m.release_date,
                "cover_url": svc.cover_if_exists(m.cover_url),
                "is_chinese": bool(getattr(m, "is_chinese_flag", False)),
                "upgrade_candidate": bool(getattr(m, "upgrade_candidate", False)),
            }
            for m in new_movies
        ],
    }


@router.post("/check-all")
async def check_all(
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """检测所有订阅的新片"""
    result = await svc.check_all_subscriptions(session, module=module)
    return result


@router.get("/new-movies")
async def list_new_movies(
    user_id: Optional[int] = None,
    limit: int = Query(50, ge=1, le=200),
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """列出订阅演员的新片"""
    items = await svc.list_new_movies_for_subscription(user_id, session, limit=limit, module=module)
    return {"items": items}


# ============================================================================
# 线上资源比对（本地已有 / 本地缺失 / 缺中文版）
# ============================================================================

def _spawn_online_job(kind: str, actor_id: int, module: str, coro_factory):
    """起一个后台任务，内部用 module_db.session_scope 自管 session（不依赖请求 session）。"""
    job = online_svc._new_job(kind, actor_id)
    job["module"] = module

    async def _worker():
        mod_db = ModuleDatabase.get_instance(module)
        try:
            async with mod_db.session_scope() as s:
                await coro_factory(s, job)
            if job["status"] == "running":
                job["status"] = "done"
        except Exception as e:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = str(e)

    asyncio.create_task(_worker())
    return job["id"]


@router.get("/{actor_id}/online")
async def online_comparison(
    actor_id: int,
    module: str = "jav",
    session: AsyncSession = Depends(_subs_session),
):
    """本地已有 / 本地缺失 / 缺中文版 三档比对。"""
    return await online_svc.get_comparison(actor_id, session, module=module)


@router.post("/{actor_id}/sync-online")
async def sync_online_endpoint(
    actor_id: int,
    module: str = "jav",
    user_id: Optional[int] = None,
):
    """同步该演员 JavDB 在线片单到库（后台任务，进度轮询）。"""
    return {
        "job_id": _spawn_online_job(
            "sync_online", actor_id, module,
            lambda s, job: online_svc.sync_online(actor_id, s, module, user_id=user_id, progress=job),
        )
    }


@router.post("/{actor_id}/refresh-chinese")
async def refresh_chinese_endpoint(
    actor_id: int,
    module: str = "jav",
    limit: int = Query(80, ge=1, le=400),
):
    """逐条抓磁力，扫描 -C/-UC 真判中文版（后台任务）。"""
    return {
        "job_id": _spawn_online_job(
            "refresh_chinese", actor_id, module,
            lambda s, job: online_svc.refresh_chinese(actor_id, s, module, progress=job, limit=limit),
        )
    }


@router.post("/{actor_id}/online/download-missing")
async def download_missing_endpoint(
    actor_id: int,
    module: str = "jav",
):
    """把本地缺失的中文版一键投递到下载器（后台任务）。"""
    return {
        "job_id": _spawn_online_job(
            "download_missing", actor_id, module,
            lambda s, job: online_svc.download_missing_chinese(actor_id, s, module, progress=job),
        )
    }


@router.get("/jobs/{job_id}")
async def poll_online_job(job_id: str):
    """轮询后台任务进度。"""
    job = online_svc.get_job(job_id)
    if not job:
        raise HTTPException(404, "任务不存在或已过期")
    return job
