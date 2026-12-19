"""
PORNHub 模块 API 路由

功能：
- 演员列表/详情
- 影片列表/详情
- 影片刮削（借助 PornhubCrawler 获取元数据后写入模块 DB）
- 演员资料和头像刮削
- 视频截图生成封面
"""

import asyncio
import logging
import re
from pathlib import Path
from pathlib import Path as _Path
from typing import Optional

import os as _os

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request as _Request
from fastapi.responses import FileResponse

from app.db.actor_query import actor_name_condition, actor_name_conditions_for_columns
from app.db.module_db import ModuleDatabase
from app.services.pornhub_comparison import PornhubComparator, TitleNormalizer, LocalMediaScanner

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/pornhub", tags=["PORNHub模块"])

# 断点续扫并发锁：防止重复点击导致两个扫描同时写库
_pornhub_scan_lock = asyncio.Lock()


def get_pornhub_db() -> ModuleDatabase:
    return ModuleDatabase.get_instance("pornhub")


# 模块级头像目录（兜底，与 pornhub_actor_scraper.AVATAR_DIR 保持一致）
try:
    from app.scraper.pornhub_actor_scraper import AVATAR_DIR  # type: ignore
except Exception:
    from app.config.manager import DATA_DIR
    AVATAR_DIR = DATA_DIR / "avatars" / "pornhub"


async def _store_pornhub_actor_avatar(actor, profile_avatar_url: "str | None", actor_name: str) -> "str | None":
    """下载头像到本地，并落盘为约定文件 DATA/avatars/pornhub/actor_{id}.jpg。

    修复：原逻辑只把远程 URL 写进 actor.avatar_url，而模块头像端点
    (get_module_actor_avatar_file) 对远程 URL 不服务（仅服务本地文件），
    导致刮削后头像仍显示占位图。现统一按模块端点优先读取的命名
    (actor_{id}.jpg) 落盘，使头像真正显示；avatar_url 同时指向本地文件作为兜底。
    """
    if not profile_avatar_url or not str(profile_avatar_url).startswith("http"):
        return None
    # 🔴 2026-10-14：pornhub 官方默认占位图（该演员没有自己的头像时返回），
    # URL 形如 https://ei.phncdn.com/pics/users/default/pornhub/...male.jpg。
    # 实测它会通过尺寸校验（是张 >24px 的通用照片）被当真实头像落盘，
    # 造成"演员头像全是同一张默认图"的污染。属 pornhub 域内判断，不涉跨源。
    if "/pics/users/default/" in str(profile_avatar_url):
        logger.debug(f"跳过 pornhub 默认占位图 [{actor_name}]: {profile_avatar_url}")
        return None
    try:
        from app.scraper.pornhub_actor_scraper import download_actor_avatar
        from app.config.manager import DATA_DIR
        import shutil

        local = await download_actor_avatar(actor_name, profile_avatar_url)
        if local:
            dst_dir = DATA_DIR / "avatars" / "pornhub"
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local, dst_dir / f"actor_{actor.id}.jpg")
            actor.avatar_url = local
            return local
    except Exception as e:
        logger.debug(f"头像落盘失败 [{actor_name}]: {e}")
    # 下载失败，保留远程地址（前端兜底不服务，但记录来源供排查）
    actor.avatar_url = profile_avatar_url
    return None


async def _recount_actor_movie_count(session, actor_name: str) -> int:
    """重算该演员作品数，与扫描口径一致，避免重复刮削累加。

    2026-10-04：原实现是 `actor LIKE '%name%'`（注释明说"与扫描口径一致"
    以对齐 `tasks/pornhub_scanner.py`），但扫描器已改为关联表精确计数，
    这里还停在旧口径。且 LIKE 有两个实测错误：查 `Anna` 会命中 `Anna
    Cherry7`；`Chechoman69` 与 `Chechoman6` 互相误命中。
    """
    from app.db.pornhub_models import PornhubMovie
    # 🔴 2026-10-05：此前只 import 了 func，`select` 未导入 ⇒ 本函数一被
    # 调用就 NameError（被上层的 except 吞掉，表现为"演员作品数不更新"）。
    from sqlalchemy import func, select

    return (await session.scalar(
        select(func.count()).select_from(PornhubMovie).where(
            actor_name_condition(PornhubMovie.actor, actor_name)
        )
    )) or 0


# ========== 对比查重 ==========


@router.get("/compare/status")
async def api_compare_status():
    """获取对比查重服务状态"""
    return {"ready": True, "service": "PornhubComparator"}


@router.post("/compare")
async def api_compare(data: dict):
    """执行 PORNHub 本地 vs 在线对比查重

    请求体：
    {
        "actress_url": "https://www.pornhub.com/model/xxx",
        "local_directory": "可选，指定对比的本地目录",
        "max_pages": 5,
        "similarity_threshold": 0.85
    }
    """
    comparator = PornhubComparator()
    result = await comparator.compare(
        actress_url=data.get("actress_url", ""),
        local_directory=data.get("local_directory"),
        similarity_threshold=data.get("similarity_threshold", 0.85),
        max_pages=data.get("max_pages", 5),
    )
    return result


@router.post("/compare/test-normalize")
async def api_test_normalize(data: dict):
    """测试标题归一化效果"""
    normalizer = TitleNormalizer()
    title = data.get("title", "")
    normalized = normalizer.normalize(title)
    return {"original": title, "normalized": normalized}


@router.post("/compare/scan-local")
async def api_scan_local(data: dict):
    """扫描本地目录中的视频文件"""
    directory = data.get("directory", "")
    scanner = LocalMediaScanner()
    videos = scanner.scan_directory(directory)
    return {"directory": directory, "total": len(videos), "videos": videos[:50]}


# ========== 扫描（断点续扫） ==========


@router.post("/scan")
async def trigger_pornhub_resumable_scan(background_tasks: BackgroundTasks,
                                         rescan: bool = Query(False, description="重置 checkpoint 全量重扫")):
    """后台执行 PORNHub 断点续扫（目录级 checkpoint，可反复运行，绝不 600s 掐断）

    仅扫描尚未处理完的目录；重复点击不会重复入库（existing_codes 幂等跳过）。
    rescan=true 时忽略已有 checkpoint，从零全量重扫。
    """
    from app.config.manager import get_config
    cfg = get_config()
    media_dirs = []
    try:
        media_dirs = getattr(cfg.modules.pornhub, "media_dirs", []) or []
    except Exception:
        pass
    if not media_dirs:
        logger.warning("PORNHub 断点续扫被拒绝: 未配置 media_dirs")
        raise HTTPException(status_code=400, detail="PORNHub 模块未配置 media_dirs")

    if _pornhub_scan_lock.locked():
        logger.warning("PORNHub 断点续扫被拒绝: 已有扫描在运行中")
        raise HTTPException(status_code=409, detail="PORNHub 扫描已在运行中")

    logger.info(f"PORNHub 断点续扫已后台启动: rescan={rescan}, media_dirs={media_dirs}")

    async def _run():
        from app.tasks.pornhub_resumable import ResumablePornhubScanner
        try:
            async with _pornhub_scan_lock:
                scanner = ResumablePornhubScanner(media_dirs, batch_size=200, rescan=rescan)
                result = await scanner.scan()
            logger.info(
                f"PORNHub 断点续扫完成: 共发现 {result.get('total', 0)} 文件，"
                f"新增 {result.get('movies_added', 0)}，跳过已处理目录 {result.get('skipped_dirs', 0)}"
            )
        except Exception as e:
            # 后台任务异常必须落日志，否则静默失败无从排查
            logger.error(f"PORNHub 断点续扫异常: {e}", exc_info=True)

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "rescan": rescan,
        "message": "PORNHub 断点续扫已后台启动" + ("（全量重扫）" if rescan else "（仅未完成目录）"),
    }


# ========== 演员 ==========


@router.get("/actors")
async def list_actors(
    skip: int = Query(0, ge=0, description="跳过数量"),
    limit: int = Query(50, ge=1, le=500, description="返回数量"),
    search: Optional[str] = Query(None, description="按名称/别名模糊搜索"),
    nationality: Optional[str] = Query(None, description="按国籍精确过滤"),
    profile_status: Optional[str] = Query(None, description="资料状态 pending/scraped/failed"),
    performer_type: Optional[str] = Query(
        None, description="身份过滤 pornstar(职业)/model(素人)/unknown(未知)；空=全部"),
    sort_by: str = Query("movie_count", description="排序字段 movie_count/name/created_at"),
    sort_dir: str = Query("desc", description="asc/desc"),
):
    """列出 PORNHub 演员列表（支持分页/搜索/排序/国籍/资料状态/身份）。

    🔴 2026-12-02：新增身份区分。PornHub 用两套路由表示身份 —— `/pornstar/` 是职业演员、
    `/model/` 是认证模特（素人向），本库两者的 `profile_url` 都留着，按路由判即可。
    同时把「今天的榜单名次」挂到每个演员上，实现「从演员库看谁在榜」的反向视角。
    """
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor, HotmapSnapshot
        from sqlalchemy import select, func, or_
        from app.utils.pornhub_actor_type import (
            PERSONA_LABELS, performer_slug, performer_type as _ptype,
        )

        filters = []
        if search:
            like = f"%{search}%"
            filters.append(or_(PornhubActor.name.like(like),
                               PornhubActor.alias.like(like),
                               PornhubActor.name_en.like(like)))
        if nationality:
            filters.append(PornhubActor.nationality == nationality)
        if profile_status:
            filters.append(PornhubActor.profile_status == profile_status)
        # 身份过滤直接用 URL 路由做 SQL 条件（避免把全表拉进 Python 再筛）
        if performer_type == "pornstar":
            filters.append(PornhubActor.profile_url.like("%/pornstar/%"))
        elif performer_type == "model":
            filters.append(PornhubActor.profile_url.like("%/model/%"))
        elif performer_type == "unknown":
            filters.append(or_(PornhubActor.profile_url.is_(None),
                               ~PornhubActor.profile_url.like("%/pornstar/%")
                               & ~PornhubActor.profile_url.like("%/model/%")))

        # 统计总数
        total_stmt = select(func.count(PornhubActor.id))
        if filters:
            total_stmt = total_stmt.where(*filters)
        total = (await session.execute(total_stmt)).scalar()

        # 排序字段白名单
        sort_col = {
            "movie_count": PornhubActor.movie_count,
            "name": PornhubActor.name,
            "created_at": PornhubActor.created_at,
        }.get(sort_by, PornhubActor.movie_count)
        order = sort_col.asc() if sort_dir == "asc" else sort_col.desc()

        stmt = select(PornhubActor).order_by(order).offset(skip).limit(limit)
        if filters:
            stmt = stmt.where(*filters)
        result = await session.execute(stmt)
        actors = result.scalars().all()

        # 最新一天的榜单（slug → 名次/播放量），用于反向视角
        latest_date = (await session.execute(
            select(func.max(HotmapSnapshot.snapshot_date))
        )).scalar()
        board = {}
        if latest_date:
            rows = (await session.execute(
                select(HotmapSnapshot.slug, HotmapSnapshot.name,
                       HotmapSnapshot.rank, HotmapSnapshot.total_views)
                .where(HotmapSnapshot.snapshot_date == latest_date)
            )).all()
            for r in rows:
                board[(r.slug or "").lower()] = r
                if r.name:
                    board.setdefault(("name:" + str(r.name).strip().lower()), r)

        items = []
        for a in actors:
            ptype = _ptype(getattr(a, "profile_url", None))
            slug = performer_slug(getattr(a, "profile_url", None))
            hit = board.get(slug) or board.get("name:" + str(a.name or "").strip().lower())
            # 榜单只收 /pornstar/（职业演员）⇒ 在榜但本地 URL 缺失的，类型直接判职业
            if ptype == "unknown" and hit is not None:
                ptype = "pornstar"
            items.append({
                "id": a.id, "name": a.name, "alias": a.alias, "name_en": a.name_en,
                "nationality": a.nationality, "avatar_url": a.avatar_url,
                "profile_url": getattr(a, "profile_url", None),
                "profile_status": getattr(a, "profile_status", None),
                "movie_count": a.movie_count, "source": a.source,
                "module_type": "pornhub",
                "created_at": str(a.created_at) if a.created_at else None,
                "performer_type": ptype,
                "performer_type_label": PERSONA_LABELS.get(ptype, "未知"),
                "performer_slug": slug,
                "hotmap": ({
                    "date": latest_date,
                    "rank": hit.rank,
                    "total_views": hit.total_views,
                } if hit else None),
            })
        return {"total": total, "items": items, "hotmap_date": latest_date}
    finally:
        await session.close()


@router.get("/actors/nationalities")
async def list_actor_nationalities():
    """获取所有出现过的国籍及计数（用于前端过滤下拉）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select, func
        stmt = (
            select(PornhubActor.nationality, func.count(PornhubActor.id).label("c"))
            .where(PornhubActor.nationality.isnot(None))
            .group_by(PornhubActor.nationality)
            .order_by(func.count(PornhubActor.id).desc())
        )
        result = await session.execute(stmt)
        return [{"nationality": r[0], "count": r[1]} for r in result.all()]
    finally:
        await session.close()


@router.get("/actors/{actor_id}")
async def get_actor(actor_id: int):
    """获取 PORNHub 演员详情"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor, MovieActor, PornhubMovie
        from sqlalchemy import select
        actor = (await session.execute(
            select(PornhubActor).where(PornhubActor.id == actor_id)
        )).scalar_one_or_none()
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 主演作品（role=actress）
        leading_q = (
            select(PornhubMovie)
            .join(MovieActor, MovieActor.movie_id == PornhubMovie.id)
            .where(MovieActor.actor_id == actor_id, MovieActor.role == "actress")
            .order_by(PornhubMovie.created_at.desc())
            .limit(60)
        )
        leading = (await session.execute(leading_q)).scalars().all()

        # 共演作品（其它角色）
        co_star_q = (
            select(PornhubMovie)
            .join(MovieActor, MovieActor.movie_id == PornhubMovie.id)
            .where(MovieActor.actor_id == actor_id, MovieActor.role != "actress")
            .order_by(PornhubMovie.created_at.desc())
            .limit(40)
        )
        co_stars = (await session.execute(co_star_q)).scalars().all()

        return {
            "id": actor.id, "name": actor.name, "alias": actor.alias,
            "name_en": actor.name_en, "name_jp": actor.name_jp,
            "nationality": actor.nationality, "birthplace": actor.birthplace,
            "birth_date": actor.birth_date, "age": actor.age,
            "height": actor.height, "bust": actor.bust,
            "waist": actor.waist, "hip": actor.hip, "cup": actor.cup,
            "hobby": actor.hobby, "intro": actor.intro, "zodiac": actor.zodiac,
            "debut_year": actor.debut_year, "social_links": actor.social_links,
            "avatar_url": actor.avatar_url, "source": actor.source,
            "source_site": actor.source_site,
            "profile_url": getattr(actor, "profile_url", None),
            "profile_status": getattr(actor, "profile_status", None),
            "movie_count": actor.movie_count,
            "module_type": "pornhub",
            "created_at": str(actor.created_at),
            "updated_at": str(actor.updated_at),
            "leading_movies": [
                {"id": m.id, "code": m.code, "title": m.title, "cover_url": m.cover_url,
                 "release_date": m.release_date, "status": m.status, "duration": m.duration}
                for m in leading
            ],
            "co_star_movies": [
                {"id": m.id, "code": m.code, "title": m.title, "cover_url": m.cover_url,
                 "release_date": m.release_date, "status": m.status, "duration": m.duration}
                for m in co_stars
            ],
        }
    finally:
        await session.close()


# ========== 影片 ==========


@router.get("/movies")
async def list_movies(
    skip: int = Query(0, ge=0, description="跳过数量"),
    # 🔴 2026-10-13：le 从 200 放宽到 500，与 `/actors` 的 limit 上限对齐。
    #    前端「每页条数」提供到 288，原先选 240/288 直接 422。
    limit: int = Query(24, ge=1, le=500, description="返回数量"),
    unscraped_only: bool = Query(False, description="仅列出未刮削的影片"),
    actor: Optional[str] = Query(None, description="按演员名过滤"),
    # 2026-08-08 新增: 详情页跳转筛选参数
    series: Optional[str] = Query(None, description="按系列精确过滤"),
    maker: Optional[str] = Query(None, description="按片商/制作商过滤（匹配 maker 或 studio）"),
    genre: Optional[str] = Query(None, description="按类别过滤（genre 字段包含）"),
    code_prefix: Optional[str] = Query(None, description="番号前缀精确过滤"),
    # 2026-08-27 新增: 状态/搜索/排序
    status: Optional[str] = Query(None, description="按状态过滤（pending/scraped/failed）"),
    search: Optional[str] = Query(None, description="按 code/title 模糊搜索"),
    has_cover: Optional[bool] = Query(None, description="是否有封面 URL"),
    has_file: Optional[bool] = Query(None, description="是否已关联本地文件"),
    sort_by: str = Query("created_at", description="created_at/release_date/source_views/play_count/duration"),
    sort_dir: str = Query("desc", description="asc/desc"),
):
    """列出 PORNHub 模块影片列表（支持分页/搜索/排序/状态/封面过滤）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select, func, or_, nullslast

        filters = []
        if unscraped_only:
            filters.append(PornhubMovie.status == "pending")
        if status:
            filters.append(PornhubMovie.status == status)
        if actor:
            filters.append(actor_name_condition(PornhubMovie.actor, actor))
        if series:
            filters.append(PornhubMovie.series == series)
        if maker:
            filters.append(or_(PornhubMovie.maker == maker, PornhubMovie.studio == maker))
        if genre:
            filters.append(PornhubMovie.genre.contains(genre))
        if code_prefix:
            filters.append(PornhubMovie.code.startswith(code_prefix))
        if search:
            filters.append(or_(PornhubMovie.code.like(f"%{search}%"),
                               PornhubMovie.title.like(f"%{search}%")))
        if has_cover is True:
            filters.append(PornhubMovie.cover_url.isnot(None))
        elif has_cover is False:
            filters.append(PornhubMovie.cover_url.is_(None))
        if has_file is True:
            filters.append(PornhubMovie.file_path.isnot(None))
        elif has_file is False:
            filters.append(PornhubMovie.file_path.is_(None))

        total_stmt = select(func.count(PornhubMovie.id))
        if filters:
            total_stmt = total_stmt.where(*filters)
        total = (await session.execute(total_stmt)).scalar()

        sort_col = {
            "created_at": PornhubMovie.created_at,
            "release_date": PornhubMovie.release_date,
            "source_views": PornhubMovie.source_views,
            "play_count": PornhubMovie.play_count,
            "duration": PornhubMovie.duration,
            "scraped_at": PornhubMovie.scraped_at,
        }.get(sort_by, PornhubMovie.created_at)
        order = sort_col.asc() if sort_dir == "asc" else sort_col.desc()
        # 🔴 已刮削优先：pending 的 scraped_at 为 NULL，用 nullslast 沉到末尾，
        # 让有封面(已刮削)影片占首页，避免默认视图整片占位图（用户实测翻 10 页全无封面）。
        if sort_by == "scraped_at":
            order = nullslast(order)

        stmt = select(PornhubMovie).order_by(order).offset(skip).limit(limit)
        if filters:
            stmt = stmt.where(*filters)
        movies = (await session.execute(stmt)).scalars().all()
        # 🔴 2026-10-13：补 pending_count，供影片库「批量刮削」按钮显示待刮削数。
        # 与 total 用同一组 filters（搜"A"时两个数一致），一次 count 下推 SQL。
        pending_count = (await session.execute(
            select(func.count(PornhubMovie.id)).where(
                PornhubMovie.status == "pending", *filters)
        )).scalar() or 0
        return {"total": total, "pending_count": pending_count, "items": [
            {
                "id": m.id, "code": m.code, "title": m.title,
                "source_id": m.source_id, "source_views": m.source_views,
                "source_score": m.source_score, "source_downloads": m.source_downloads,
                "uploader": m.uploader, "categories": m.categories,
                "cover_url": m.cover_url, "poster_url": m.poster_url,
                "actor": m.actor, "studio": m.studio, "maker": m.maker, "series": m.series,
                "release_date": m.release_date, "duration": m.duration,
                "rating": m.rating, "genre": m.genre,
                "module_type": "pornhub",
                "file_path": m.file_path, "file_size": m.file_size,
                "play_count": m.play_count, "view_status": m.view_status,
                "status": m.status, "scraped_at": str(m.scraped_at) if m.scraped_at else None,
                "created_at": str(m.created_at),
            }
            for m in movies
        ]}
    finally:
        await session.close()


@router.get("/movies/{movie_id}")
async def get_movie(movie_id: int):
    """获取 PORNHub 影片详情（含关联演员）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie, MovieActor, PornhubActor
        from sqlalchemy import select
        movie = (await session.execute(
            select(PornhubMovie).where(PornhubMovie.id == movie_id)
        )).scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 关联演员
        actors_q = (
            select(PornhubActor, MovieActor.role)
            .join(MovieActor, MovieActor.actor_id == PornhubActor.id)
            .where(MovieActor.movie_id == movie_id)
        )
        rows = (await session.execute(actors_q)).all()
        actors_data = [
            {"id": a.id, "name": a.name, "avatar_url": a.avatar_url, "role": role}
            for a, role in rows
        ]

        return {
            "id": movie.id, "code": movie.code, "title": movie.title,
            "original_title": movie.original_title, "title_jp": movie.title_jp,
            "source_id": movie.source_id, "source_views": movie.source_views,
            "source_score": movie.source_score, "source_downloads": movie.source_downloads,
            "uploader": movie.uploader, "categories": movie.categories,
            "cover_url": movie.cover_url, "poster_url": movie.poster_url,
            "thumb_url": movie.thumb_url, "trailer_url": movie.trailer_url,
            "sample_images": movie.sample_images,
            "actor": movie.actor, "studio": movie.studio, "maker": movie.maker, "series": movie.series,
            "director": movie.director, "genre": movie.genre, "tag": movie.tag,
            "module_type": "pornhub",
            "release_date": movie.release_date, "duration": movie.duration,
            "rating": movie.rating, "plot": movie.plot, "plot_short": movie.plot_short,
            "source": movie.source, "source_url": movie.source_url,
            "file_path": movie.file_path, "output_dir": movie.output_dir,
            "file_size": movie.file_size, "fingerprint": movie.fingerprint,
            "play_count": movie.play_count, "view_status": movie.view_status,
            "last_played_at": str(movie.last_played_at) if movie.last_played_at else None,
            "status": movie.status, "scraped_at": str(movie.scraped_at) if movie.scraped_at else None,
            "created_at": str(movie.created_at),
            "updated_at": str(movie.updated_at),
            "actors": actors_data,
        }
    finally:
        await session.close()


@router.post("/movies/sync-actors")
async def sync_movie_actors():
    """同步所有影片的 movie_actors 关联：将 movie.actor 文本字段中的演员名与已有 PornhubActor 匹配并写入关联表"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie, PornhubActor, MovieActor
        from sqlalchemy import select

        # 获取所有影片
        movies = (await session.execute(select(PornhubMovie))).scalars().all()
        stats = {"scanned": len(movies), "updated": 0, "linked": 0, "not_found": []}

        for movie in movies:
            if not movie.actor:
                continue
            actor_names = [n.strip() for n in movie.actor.split(",") if n.strip()]
            if not actor_names:
                continue

            # 清除旧关联
            old_ma = await session.execute(
                select(MovieActor).where(MovieActor.movie_id == movie.id)
            )
            for ma in old_ma.scalars().all():
                await session.delete(ma)

            movie_linked = 0
            for actor_name in actor_names:
                existing = await session.execute(
                    select(PornhubActor).where(PornhubActor.name == actor_name)
                )
                db_actor = existing.scalar_one_or_none()
                if db_actor:
                    session.add(MovieActor(movie_id=movie.id, actor_id=db_actor.id))
                    movie_linked += 1
                    stats["linked"] += 1
                else:
                    stats["not_found"].append(actor_name)

            if movie_linked > 0:
                stats["updated"] += 1

        await session.flush()
        await session.commit()
        stats["not_found"] = list(set(stats["not_found"]))
        return {"status": "ok", **stats}
    finally:
        await session.close()


@router.get("/movies/{movie_id}/actors")
async def get_movie_actors(movie_id: int):
    """获取影片的演员列表"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie, MovieActor, PornhubActor
        from sqlalchemy import select

        movie = (await session.execute(
            select(PornhubMovie).where(PornhubMovie.id == movie_id)
        )).scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        actors_q = (
            select(PornhubActor, MovieActor.role)
            .join(MovieActor, MovieActor.actor_id == PornhubActor.id)
            .where(MovieActor.movie_id == movie_id)
        )
        rows = (await session.execute(actors_q)).all()
        actors_data = [
            {"id": a.id, "name": a.name, "avatar_url": a.avatar_url, "profile_url": a.profile_url, "nationality": a.nationality, "role": role}
            for a, role in rows
        ]
        return {"movie_id": movie_id, "actors": actors_data}
    finally:
        await session.close()


# ========== 封面端点（纯本地查找，不连外网） ==========


@router.get("/movies/{movie_id}/cover/file")
async def get_pornhub_cover_file(movie_id: int):
    """获取 PORNHub 影片封面图片文件"""
    from fastapi.responses import FileResponse, HTMLResponse
    from app.utils.media_helpers import (
        fast_file_exists,
        get_movie_cover_path,
        get_movie_fanart_path,
        get_movie_thumb_path,
    )

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie

        movie = await session.get(PornhubMovie, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 1) 规范目录：{data_base}/movies/pornhub/{code}/poster.jpg
        if movie.code:
            for get_path in (get_movie_cover_path, get_movie_fanart_path, get_movie_thumb_path):
                p = get_path("pornhub", movie.code)
                if fast_file_exists(str(p)):
                    ext = _Path(str(p)).suffix.lower()
                    mt = "image/jpeg"
                    if ext == ".png":
                        mt = "image/png"
                    elif ext == ".webp":
                        mt = "image/webp"
                    return FileResponse(str(p), media_type=mt,
                                        headers={"Cache-Control": "public, max-age=86400"})

        # 2) DB 中 cover_url/poster_url/thumb_url 的本地路径
        for attr in ("cover_url", "poster_url", "thumb_url"):
            url = getattr(movie, attr, None)
            if not url:
                continue
            if not url.startswith(("http://", "https://", "/")):
                if fast_file_exists(url):
                    ext = _Path(url).suffix.lower()
                    mt = "image/jpeg"
                    if ext == ".png":
                        mt = "image/png"
                    elif ext == ".webp":
                        mt = "image/webp"
                    return FileResponse(url, media_type=mt,
                                        headers={"Cache-Control": "public, max-age=86400"})

        # 3) 视频目录下
        if movie.file_path:
            try:
                video_dir = _Path(movie.file_path).parent
                for img_name in ["poster.jpg", "poster.png", "cover.jpg", "fanart.jpg", "thumb.jpg"]:
                    img_path = video_dir / img_name
                    if await asyncio.wait_for(
                        asyncio.to_thread(lambda p=img_path: p.exists() and p.is_file()),
                        timeout=3.0,
                    ):
                        ext = _Path(str(img_path)).suffix.lower()
                        mt = "image/jpeg"
                        if ext == ".png":
                            mt = "image/png"
                        elif ext == ".webp":
                            mt = "image/webp"
                        return FileResponse(str(img_path), media_type=mt,
                                            headers={"Cache-Control": "public, max-age=86400"})
            except asyncio.TimeoutError:
                pass

        # 4) SVG 占位图
        placeholder = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="360" '
            'viewBox="0 0 240 360"><rect fill="#f0f0f0" width="240" height="360"/>'
            '<text x="120" y="180" text-anchor="middle" fill="#bbb" '
            'font-size="14">暂无封面</text></svg>'
        )
        return HTMLResponse(content=placeholder, media_type="image/svg+xml",
                            headers={"Cache-Control": "no-cache"})
    finally:
        await session.close()


# ========== 刮削 ==========


def _normalize_ph_db_code(code):
    """把库里的 pornhub 番号归一化成 ph<viewkey> 形态。

    🔴 落库按 code **精确匹配**（workflow.py 的 select(...).where(code == ...)）。
    扫描器产 ph6a488932e1d19，而爬虫历史上产过裸 6a488932e1d19
    ⇒ 两者匹配不上，**每次刮削都插一条新行**（生产库实测同片两份）。
    唯一判据收口在 app/scraper/number.py::ph_viewkey_to_code。
    """
    code = (code or "").strip()
    if not code:
        return code
    try:
        from app.scraper.number import normalize_ph_viewkey, ph_viewkey_to_code

        vk = normalize_ph_viewkey(code)
        if vk:
            return ph_viewkey_to_code(vk)
    except Exception as e:
        logger.debug("ph code 归一化失败 [%s]: %s", code, e)
    return code


async def _scrape_one_ph_movie(movie_id: int) -> dict:
    """单曲刮削的唯一实现（/scrape 与 /rescrape 共用）。

    🔴 2026-10-05 重写：此前本函数**绕过引擎**直接 PornhubCrawler().scrape()
    单源抓取 + 手写落盘，生产库实测留下 6 个问题：

      1. **标题漂移**：标题取自 HTML 详情页，而 og:title / <title> / h1 /
         JSON-LD name 全部随 Accept-Language 与出口 IP 翻译（实测 en→英译、
         es→西语、不发→中文）。稳定来源只有 GraphQL webmasters/video_by_id
         （pornhub_api 源，已升主源），必须由引擎按优先级合并才拿得到。
      2. **写了不存在的列**：movie.fanart_url = ... —— PornhubMovie
         **没有 fanart_url 列**，赋值只是挂了个不会持久化的普通属性
         ⇒ poster 永远等于封面。
      3. **语义污染**：movie.source_views = scrape_result.votes —— 把
         **评分人数**写进了**播放量**列（播放量在 raw_data["ph_views"]）。
      4. **整片字段不写**：release_date / rating / source_id / plot / studio /
         maker / series 一个都不写 ⇒ 生产库 6 条该列全 NULL。
      5. **code 归一化缺失**：回退搜索分支 movie.code = best.code 未过
         ph_viewkey_to_code() ⇒ 可能写回裸 viewkey，下次刮削插重复行。
      6. **下架判定只认英文**：只匹配 "video disabled"，实测中文页标题是
         「取消播放视频」。

    现在统一走 engine.scrape_number() + workflow.persist()，与 fc2 /
    uncensored 模块完全一致：多源合并 → 标题取稳定源 → 模块专属列 →
    演员关联 → 图片下载 → NFO，全链路同一套，不再有第二份落盘逻辑。
    """
    from sqlalchemy import select

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie

        movie = (
            await session.execute(select(PornhubMovie).where(PornhubMovie.id == movie_id))
        ).scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")
        raw_code = movie.code
        file_path = str(movie.file_path) if movie.file_path else None
    finally:
        await session.close()

    code = _normalize_ph_db_code(raw_code)
    if not code:
        return {"status": "error", "message": "影片无号不无法刮削"}

    from app.config.manager import DATA_DIR
    from app.scraper.engine import get_scraper_engine
    from app.scraper.workflow import ScraperWorkflow

    try:
        scrape_result = await get_scraper_engine().scrape_number(code, module="pornhub")
    except Exception as e:
        logger.error(f"PORNHub 刮削异常 [{code}]: {e}")
        return {"status": "error", "message": str(e)}

    if not scrape_result or not scrape_result.title:
        return {"status": "error", "message": f"刮削失败: 未找到 {code} 的数据"}

    # 强制对齐库中番号：源站可能返回不同写法，不对其会新建重复记录
    scrape_result.code = code

    try:
        await ScraperWorkflow(str(DATA_DIR / "movies")).persist(
            scrape_result, file_path=file_path, module="pornhub", number=code
        )
    except Exception as e:
        logger.error(f"PORNHub 落盘失败 [{code}]: {e}")
        return {"status": "error", "message": f"落盘失败: {e}"}

    try:
        from app.scraper.batch_scrape import _ensure_actor_avatars

        await _ensure_actor_avatars(getattr(scrape_result, "actors", None))
    except Exception as e:
        logger.debug(f"PORNHub 演员头像下载失败 [{code}]: {e}")

    return {
        "status": "ok",
        "message": f"刮削成功: {scrape_result.title}",
        "code": code,
        "source": scrape_result.source,
        "actors": [a.name for a in (scrape_result.actors or [])],
    }


@router.post("/movies/{movie_id}/scrape")
async def scrape_pornhub_movie(movie_id: int):
    """刮削指定 PORNHub 影片的元数据（走统一引擎 + 落盘流水线）"""
    try:
        return await _scrape_one_ph_movie(movie_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"PORNHub 刮削失败 [{movie_id}]: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/movies/scrape-all-pending")
async def scrape_all_pending_pornhub(
    background_tasks: BackgroundTasks,
    concurrency: int = Query(
        3, ge=1, le=8,
        description="并发 worker 数。PH 约 8.6 万部 pending，串行需 10 天量级；"
                    "并发 3~4 配合多出口可压到 1 天量级。",
    ),
    use_proxy_pool: bool = Query(
        True,
        description="启用多出口代理池：每个 worker 绑定节点池里一个不同出口 IP，"
                    "避免全部流量挤在同一 IP 上触发 PH 按 IP 限流。",
    ),
):
    """后台批量刮削所有 status=pending 的 PORNHub 影片

    🔴 2026-10-05 重写：此前这里手写了一段与单曲刮削**重复且同样有 bug**的
    落盘循环（source_views=votes、fanart_url 不存在、release_date/rating 不写）。
    现在复用 app/scraper/batch_scrape.py::scrape_module_pending（与 fc2 /
    uncensored 同一条流水线）+ refill_module_gaps 二次补齐。

    🔴 2026-10-14 并发化：原先因担心 PH 限流而**刻意串行**，结果 8.6 万部
    拖到 10 天量级，用户体感就是"点了没效果"。但 PH 的限流是**按出口 IP**
    计的 —— 串行并不能规避限流，只是白白变慢。正确做法是并发 + 多出口：
    每个 worker 走不同的出口 IP，请求量被摊到 N 份。
    """
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.status == "pending").order_by(PornhubMovie.id.desc())
        pending = (await session.execute(stmt)).scalars().all()
    finally:
        await session.close()

    if not pending:
        return {"status": "ok", "message": "没有待刮削的影片", "total": 0}

    async def _run():
        from app.db.pornhub_models import PornhubMovie as _Movie
        from app.scraper.batch_scrape import scrape_module_pending, refill_module_gaps

        try:
            ok, fail = await scrape_module_pending(
                "pornhub", db, _Movie,
                concurrency=concurrency,
                use_proxy_pool=use_proxy_pool,
            )
            logger.info("pornhub 批量刮削完成: 成功 %s 失败 %s", ok, fail)
        except Exception as e:
            logger.warning("pornhub 批量刮削异常: %s", e)

        try:
            _all_ok, missing = await refill_module_gaps("pornhub", db, _Movie)
            if missing:
                logger.info("pornhub 补齐后仍缺失 %s 部: %s", len(missing), missing[:20])
        except Exception as e:
            logger.warning("pornhub 补齐异常: %s", e)

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "total": len(pending),
        "message": f"PORNHub 批量刮削已启动，共 {len(pending)} 部待刮削影片",
    }


# ========== 演员资料刮削 ==========


@router.get("/actors/{actor_id}/movies")
async def get_actor_movies(actor_id: int):
    """获取演员的影片列表"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor, MovieActor, PornhubMovie
        from sqlalchemy import select

        actor = (await session.execute(
            select(PornhubActor).where(PornhubActor.id == actor_id)
        )).scalar_one_or_none()
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        stmt = (
            select(PornhubMovie, MovieActor.role)
            .join(MovieActor, MovieActor.movie_id == PornhubMovie.id)
            .where(MovieActor.actor_id == actor_id)
        )
        rows = (await session.execute(stmt)).all()
        # 🔴 必须带 module_type：前端 `utils/media.js::getCoverSrc()` 的判据是
        #    `movie.id && movie.module_type` ⇒ 走 `/api/v1/<module>/movies/<id>/cover/file`
        #    后端代理（本地有图才出图）。缺这个字段时会退到 `movie.cover_url` 分支，
        #    而 PH 的 cover_url 是 ei/pix-*.phncdn.com 外链（带 24h 过期的 hdnea 令牌），
        #    浏览器直连 ⇒ 防盗链/过期 ⇒ 演员页作品封面全裂。
        movies_data = [
            {
                "id": m.id,
                "title": m.title,
                "cover_url": m.cover_url,
                "code": m.code,
                "role": role,
                "module_type": "pornhub",
            }
            for m, role in rows
        ]
        return {"actor_id": actor_id, "movies": movies_data}
    finally:
        await session.close()


@router.post("/actors/{actor_id}/scrape-profile")
async def scrape_pornhub_actor_profile(actor_id: int):
    """刮削单个 PORNHub 演员的个人资料和头像"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select

        stmt = select(PornhubActor).where(PornhubActor.id == actor_id)
        result = await session.execute(stmt)
        actor = result.scalar_one_or_none()
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 优先查外部DB（L:\data\PORNHUB\models.db），很多model没有Pornstar页面
        from app.services.pornhub_external_db import get_model_by_name
        ext_model = get_model_by_name(actor.name)
        if ext_model:
            # 从外部DB直接获取资料
            if ext_model.get("profile_url") and not actor.profile_url:
                actor.profile_url = ext_model["profile_url"]
            if ext_model.get("country") and not actor.nationality:
                actor.nationality = ext_model["country"]
            if ext_model.get("mode") and not actor.alias:
                actor.alias = ext_model["mode"]
            if ext_model.get("profile_url"):
                await _store_pornhub_actor_avatar(actor, ext_model["profile_url"], actor.name)
            await session.commit()
            logger.info(f"演员 {actor.name} 资料从外部DB获取成功")
            return {
                "status": "ok",
                "source": "external_db",
                "message": f"演员 {actor.name} 资料从外部DB获取成功",
                "profile": {
                    "name": ext_model.get("name"),
                    "profile_url": ext_model.get("profile_url"),
                    "country": ext_model.get("country"),
                    "mode": ext_model.get("mode"),
                    "video_count": ext_model.get("video_count"),
                },
            }

        # 外部DB未找到，尝试从Pornhub爬取
        from app.scraper.pornhub_actor_scraper import scrape_actor_profile
        profile = await scrape_actor_profile(actor.name, actor.nationality,
                                            profile_url=actor.profile_url)

        if not profile:
            # 🔴 2026-10-14 移除 JavDB 借头像回退：用户要求"PORNHUB 只有 PORNHUB
            # 的，没有其他 JAV 的任何事情"。实测借来的头像跨源张冠李戴、抓到统计
            # 像素/占位图（证据见 pornhub_actor_scraper.py::scrape_actor_profile 注释）。
            # 拿不到 pornhub 资料就留空，不猜。
            await session.commit()
            return {"status": "partial", "message": f"未找到演员 {actor.name} 的 Pornhub 资料页（留空不猜）"}

        # 检查是否只有占位头像，没有真实资料
        is_placeholder = profile.avatar_url and ("unknown" in (profile.avatar_url or "") or "unknow" in (profile.avatar_url or "") or "jdbstatic" in (profile.avatar_url or ""))
        has_real_data = bool(profile.alias or profile.birth_date or profile.country
                             or profile.height or profile.measurements or profile.birthplace
                             or profile.ethnicity or (profile.avatar_url and not is_placeholder))
        if not has_real_data:
            # 🔴 2026-10-14 移除 JavDB 借头像（用户要求 PORNHUB 只用 PORNHUB 源，
            # 不碰任何 JAV 站；实测借头像污染数据，见 scraper 内禁用注释）。
            # 占位头像不入库，由前端显示默认占位图。
            await session.commit()
            return {"status": "partial", "source": "pornhub_web", "message": f"未找到演员 {actor.name} 的详细资料（Pornhub无Pornstar页面）"}

        actor.alias = profile.alias or actor.alias
        # 头像：下载到本地并落盘 actor_{id}.jpg（与模块端点读取一致）
        await _store_pornhub_actor_avatar(actor, profile.avatar_url, actor.name)
        # 国籍：优先用文件夹提取的，如果 profile 有 country 且数据库为空则补充
        if profile.country and not actor.nationality:
            actor.nationality = profile.country

        await session.commit()

        return {
            "status": "ok",
            "source": "pornhub_web",
            "message": f"演员 {actor.name} 资料刮削成功",
            "profile": {
                "name": profile.name,
                "alias": profile.alias,
                "avatar_url": profile.avatar_url,
                "birth_date": profile.birth_date,
                "height": profile.height,
                "measurements": profile.measurements,
                "birthplace": profile.birthplace,
                "country": profile.country,
                "ethnicity": profile.ethnicity,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"演员资料刮削失败 [{actor_id}]: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        await session.close()


@router.post("/actors/scrape-all-profiles")
async def scrape_all_pornhub_actor_profiles(background_tasks: BackgroundTasks):
    """后台批量刮削所有 PORNHub 演员的个人资料"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select
        stmt = select(PornhubActor).where(PornhubActor.source != "manual").order_by(PornhubActor.movie_count.desc())
        result = await session.execute(stmt)
        actors = result.scalars().all()
    finally:
        await session.close()

    if not actors:
        return {"status": "ok", "message": "没有演员需要刮削", "total": 0}

    async def _run():
        from app.db.pornhub_models import PornhubActor
        from app.scraper.pornhub_actor_scraper import scrape_actor_profile
        from app.services.pornhub_external_db import get_model_by_name
        from sqlalchemy import select

        success = 0
        failed = 0
        from_external = 0
        from_web = 0
        for a in actors:
            try:
                # 优先查外部DB
                ext_model = get_model_by_name(a.name)
                s = await db.get_session()
                try:
                    st = select(PornhubActor).where(PornhubActor.id == a.id)
                    r = await s.execute(st)
                    act = r.scalar_one_or_none()
                    if act:
                        if ext_model:
                            # 从外部DB获取
                            if ext_model.get("profile_url") and not act.profile_url:
                                act.profile_url = ext_model["profile_url"]
                            if ext_model.get("country") and not act.nationality:
                                act.nationality = ext_model["country"]
                            if ext_model.get("mode") and not act.alias:
                                act.alias = ext_model["mode"]
                            if ext_model.get("profile_url"):
                                await _store_pornhub_actor_avatar(act, ext_model["profile_url"], act.name)
                            await s.commit()
                            from_external += 1
                            success += 1
                        else:
                            # 外部DB未找到，尝试从Pornhub爬取
                            profile = await scrape_actor_profile(a.name, a.nationality,
                                                                profile_url=a.profile_url)
                            if profile:
                                if profile.alias:
                                    act.alias = profile.alias
                                await _store_pornhub_actor_avatar(act, profile.avatar_url, act.name)
                                if profile.country and not act.nationality:
                                    act.nationality = profile.country
                            # 🔴 2026-10-14 移除 JavDB 借头像（用户要求 PORNHUB 只用
                            # PORNHUB 源，不碰任何 JAV 站；实测污染数据见 scraper 注释）
                            await s.commit()
                            from_web += 1
                            success += 1
                finally:
                    await s.close()
            except Exception as e:
                logger.debug(f"演员资料刮削失败 {a.name}: {e}")
                failed += 1
            await asyncio.sleep(0.5)
        logger.info(f"PORNHub 演员资料批量刮削完成: 成功 {success} (外部DB {from_external}, 网站 {from_web}), 失败 {failed}")

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "total": len(actors),
        "message": f"PORNHub 演员资料批量刮削已启动，共 {len(actors)} 位演员",
    }


# 🔴 2026-10-14 移除 _scrape_avatar_from_javdb（原定义在本行下方）：
# 用户明确要求"PORNHUB 只有 PORNHUB 的，没有其他 JAV 的任何事情"。
# 该函数去 javdb.com/search?q=<演员名>&f=actor 抓 class 含 avatar 的 img
# src 当头像——正则不校验域名/扩展名，实测把 mc.yandex.ru 统计像素
# （43 字节）当头像 URL；且 javdb 是 JAV 站，借来的头像跨源张冠李戴
# （含 ei.phncdn.com/pics/users/default/ 占位图）。PORNHUB 拿不到就留空。


# ========== 视频截图生成封面 ==========


@router.post("/movies/{movie_id}/generate-cover")
async def generate_pornhub_movie_cover(movie_id: int):
    """从视频文件截取一帧作为封面"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select
        from app.config.manager import DATA_DIR
        import subprocess

        stmt = select(PornhubMovie).where(PornhubMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        file_path = movie.file_path
        if not file_path or not Path(file_path).exists():
            return {"status": "error", "message": f"视频文件不存在: {file_path}"}

        from app.utils.bin_tools import get_ffmpeg_path
        ffmpeg = get_ffmpeg_path()
        if not ffmpeg or not Path(ffmpeg).exists():
            return {"status": "error", "message": "ffmpeg 未找到，无法生成截图"}

        output_dir = DATA_DIR / "movies" / "pornhub" / movie.code
        output_dir.mkdir(parents=True, exist_ok=True)
        cover_path = output_dir / "poster.jpg"

        # 用 ffmpeg 在视频 5s 位置截取一帧（异步避免阻塞事件循环）
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-y",
            "-ss", "00:00:05",
            "-i", file_path,
            "-vframes", "1",
            "-vf", "scale=480:-1",
            str(cover_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()

        if proc.returncode != 0 or not cover_path.exists():
            proc2 = await asyncio.create_subprocess_exec(
                ffmpeg, "-y",
                "-i", file_path,
                "-vframes", "1",
                "-vf", "scale=480:-1",
                str(cover_path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            _, _ = await proc2.communicate()
            if proc2.returncode != 0 or not cover_path.exists():
                return {"status": "error", "message": "截图生成失败"}

        movie.cover_url = str(cover_path)
        movie.poster_url = str(cover_path)
        await session.commit()

        return {
            "status": "ok",
            "message": f"封面截图已生成: {cover_path}",
            "cover_url": str(cover_path),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"截图生成失败 [{movie_id}]: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        await session.close()


@router.post("/movies/generate-all-covers")
async def generate_all_pornhub_covers(background_tasks: BackgroundTasks):
    """后台批量生成所有 pending 影片的视频截图封面"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.status == "pending").order_by(PornhubMovie.id.desc())
        result = await session.execute(stmt)
        pending = result.scalars().all()
    finally:
        await session.close()

    if not pending:
        return {"status": "ok", "message": "没有待生成封面的影片", "total": 0}

    async def _run():
        from app.db.pornhub_models import PornhubMovie
        from app.config.manager import DATA_DIR
        from app.utils.bin_tools import get_ffmpeg_path
        from sqlalchemy import select
        import subprocess

        ffmpeg = get_ffmpeg_path()
        if not ffmpeg or not Path(ffmpeg).exists():
            logger.error("ffmpeg 未找到，无法批量生成封面")
            return

        success = 0
        failed = 0
        for m in pending:
            try:
                if not m.file_path or not Path(m.file_path).exists():
                    failed += 1
                    continue

                output_dir = DATA_DIR / "movies" / "pornhub" / m.code
                output_dir.mkdir(parents=True, exist_ok=True)
                cover_path = output_dir / "poster.jpg"

                result = subprocess.run(
                    [ffmpeg, "-y", "-ss", "00:00:05", "-i", m.file_path,
                     "-vframes", "1", "-vf", "scale=480:-1", str(cover_path)],
                    capture_output=True, text=True, timeout=60,
                    encoding="utf-8", errors="replace",
                )

                if result.returncode != 0 or not cover_path.exists():
                    result = subprocess.run(
                        [ffmpeg, "-y", "-i", m.file_path,
                         "-vframes", "1", "-vf", "scale=480:-1", str(cover_path)],
                        capture_output=True, text=True, timeout=60,
                        encoding="utf-8", errors="replace",
                    )
                    if result.returncode != 0 or not cover_path.exists():
                        failed += 1
                        continue

                s = await db.get_session()
                try:
                    st = select(PornhubMovie).where(PornhubMovie.id == m.id)
                    r = await s.execute(st)
                    mv = r.scalar_one_or_none()
                    if mv:
                        mv.cover_url = str(cover_path)
                        mv.poster_url = str(cover_path)
                        await s.commit()
                        success += 1
                finally:
                    await s.close()

            except Exception as e:
                logger.debug(f"截图失败 {m.code}: {e}")
                failed += 1

        logger.info(f"PORNHub 截图封面批量生成完成: 成功 {success}, 失败 {failed}")

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "total": len(pending),
        "message": f"PORNHub 截图封面批量生成已启动，共 {len(pending)} 部待处理影片",
    }


# ========== 完整工作流 ==========


@router.post("/movies/generate-cover-enhanced/{movie_id}")
async def generate_pornhub_movie_cover_enhanced(movie_id: int, width: int = Query(480, ge=200, le=1920), quality: int = Query(85, ge=10, le=100)):
    """增强版封面生成：20%-80% 区间多帧采样 + 最优帧选择

    - 在视频时长的 20%-80% 区间均匀取 3 帧
    - 通过清晰度、亮度、色彩综合评分选择最优帧
    - 输出为 {原视频名}_cover.jpg
    """
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        file_path = movie.file_path
        if not file_path or not Path(file_path).exists():
            return {"status": "error", "message": f"视频文件不存在: {file_path}"}

        # 封面输出到视频同目录，命名: {原视频名}_cover.jpg
        video_dir = Path(file_path).parent
        cover_name = Path(file_path).stem

        from app.utils.pornhub_cover_generator import generate_cover
        result_data = await generate_cover(
            video_path=file_path,
            output_dir=str(video_dir),
            cover_name=cover_name,
            width=width,
            quality=quality,
            sample_points=3,
            sample_range=(0.2, 0.8),
            force=False,
        )

        if result_data["status"] == "ok":
            # 更新数据库封面路径
            movie.cover_url = result_data["cover_path"]
            movie.poster_url = result_data["cover_path"]
            movie.status = "scraped"
            await session.commit()
            logger.info("增强封面已更新 DB: %s -> %s", movie.code, result_data["cover_path"])

        result_data["movie_code"] = movie.code
        return result_data

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"增强封面生成失败 [{movie_id}]: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        await session.close()


@router.post("/movies/generate-all-covers-enhanced")
async def generate_all_pornhub_covers_enhanced(background_tasks: BackgroundTasks):
    """后台批量增强封面生成（所有 pending 影片）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.status == "pending").order_by(PornhubMovie.id.desc())
        result = await session.execute(stmt)
        pending = result.scalars().all()
    finally:
        await session.close()

    if not pending:
        return {"status": "ok", "message": "没有待生成封面的影片", "total": 0}

    async def _run():
        from app.db.pornhub_models import PornhubMovie
        from app.utils.pornhub_cover_generator import generate_cover

        db_inner = get_pornhub_db()
        s = await db_inner.get_session()
        total = len(pending)
        success = 0
        failed = 0
        try:
            for i, mv in enumerate(pending):
                if not mv.file_path or not Path(mv.file_path).exists():
                    failed += 1
                    continue

                video_dir = Path(mv.file_path).parent
                cover_name = Path(mv.file_path).stem

                result_data = await generate_cover(
                    video_path=mv.file_path,
                    output_dir=str(video_dir),
                    cover_name=cover_name,
                    width=480,
                    quality=85,
                )

                if result_data["status"] == "ok":
                    # 重新从本会话取出受管实例，避免操作已关闭会话的游离对象导致写入丢失
                    movie_row = (await s.execute(
                        select(PornhubMovie).where(PornhubMovie.id == mv.id)
                    )).scalar_one_or_none()
                    if movie_row:
                        movie_row.cover_url = result_data["cover_path"]
                        movie_row.poster_url = result_data["cover_path"]
                        movie_row.status = "scraped"
                    success += 1
                    logger.info("[%d/%d] 封面已生成: %s", i + 1, total, mv.code)
                else:
                    failed += 1
                    logger.warning("[%d/%d] 封面生成失败: %s - %s", i + 1, total, mv.code, result_data.get("message"))

                if (i + 1) % 5 == 0:
                    await s.commit()

            await s.commit()
        finally:
            await s.close()

        logger.info("批量封面生成完成: 成功 %d, 失败 %d, 总计 %d", success, failed, total)

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "message": f"已启动 {len(pending)} 部影片的批量封面生成",
        "total": len(pending),
    }


@router.post("/actors/scrape-profile-enhanced/{actor_id}")
async def scrape_actor_profile_enhanced(actor_id: int):
    """增强版演员资料刮削（更多字段 + 头像下载到本地）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select

        stmt = select(PornhubActor).where(PornhubActor.id == actor_id)
        result = await session.execute(stmt)
        actor = result.scalar_one_or_none()
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        from app.scraper.pornhub_actor_scraper import (
            scrape_actor_profile,
            download_actor_avatar,
            check_profile_completeness,
        )

        profile = await scrape_actor_profile(actor.name, actor.nationality,
                                            profile_url=actor.profile_url)

        if not profile:
            return {"status": "error", "message": f"未找到演员 {actor.name} 的任何资料"}

        # 更新数据库
        updates = {}
        if profile.alias:
            actor.alias = profile.alias
            updates["alias"] = profile.alias
        if profile.country and not actor.nationality:
            actor.nationality = profile.country
            updates["nationality"] = profile.country

        # 头像：下载到本地并落盘 actor_{id}.jpg（与模块端点读取一致）
        local_avatar = await _store_pornhub_actor_avatar(actor, profile.avatar_url, actor.name)
        if local_avatar:
            updates["avatar_url"] = local_avatar

        await session.commit()

        completeness = check_profile_completeness(profile)

        return {
            "status": "ok",
            "message": f"演员 {actor.name} 资料刮削成功",
            "profile": {
                "name": profile.name,
                "alias": profile.alias,
                "avatar_url": profile.avatar_url,
                "avatar_local": local_avatar,
                "birth_date": profile.birth_date,
                "debut_year": profile.debut_year,
                "height": profile.height,
                "measurements": profile.measurements,
                "birthplace": profile.birthplace,
                "country": profile.country,
                "ethnicity": profile.ethnicity,
                "movie_count": profile.movie_count,
                "video_count": profile.video_count,
                "photo_count": profile.photo_count,
                "rank": profile.rank,
                "profile_url": profile.profile_url,
            },
            "completeness": completeness,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"演员增强资料刮削失败 [{actor_id}]: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        await session.close()


@router.post("/actors/scrape-all-profiles-enhanced")
async def scrape_all_actor_profiles_enhanced(background_tasks: BackgroundTasks):
    """后台批量增强版演员资料刮削（完整资料 + 头像下载）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select

        stmt = select(PornhubActor).where(PornhubActor.source != "manual").order_by(PornhubActor.movie_count.desc())
        result = await session.execute(stmt)
        actors = result.scalars().all()
    finally:
        await session.close()

    if not actors:
        return {"status": "ok", "message": "没有演员需要刮削", "total": 0}

    async def _run():
        from app.db.pornhub_models import PornhubActor
        from app.scraper.pornhub_actor_scraper import (
            scrape_actor_profile,
            download_actor_avatar,
            check_profile_completeness,
            AVATAR_DIR,
        )

        db_inner = get_pornhub_db()
        s = await db_inner.get_session()
        total = len(actors)
        success = 0
        skipped = 0
        failed = 0
        error_log = []

        try:
            for i, actor_row in enumerate(actors):
                # 去重校验：如果资料完整且已有头像本地文件，跳过（按名或按 id 命名均可）
                safe_name = re.sub(r'[\\/:*?"<>|]', '_', actor_row.name)
                name_local = Path(AVATAR_DIR) / f"{safe_name}.jpg"
                id_local = Path(AVATAR_DIR) / f"actor_{actor_row.id}.jpg"
                if actor_row.avatar_url and actor_row.nationality and (name_local.exists() or id_local.exists()):
                    skipped += 1
                    continue

                try:
                    profile = await scrape_actor_profile(actor_row.name, actor_row.nationality)

                    # 重新从本会话取出受管实例，避免操作已关闭会话的游离对象导致写入丢失
                    act = (await s.execute(
                        select(PornhubActor).where(PornhubActor.id == actor_row.id)
                    )).scalar_one_or_none()
                    if not act:
                        failed += 1
                        error_log.append({"name": actor_row.name, "error": "演员记录不存在"})
                        continue

                    if profile:
                        if profile.alias:
                            act.alias = profile.alias
                        await _store_pornhub_actor_avatar(act, profile.avatar_url, act.name)
                        if profile.country and not act.nationality:
                            act.nationality = profile.country

                        completeness = check_profile_completeness(profile)
                        logger.info(
                            "[%d/%d] %s: 资料获取成功 (完整度 %d%%)",
                            i + 1, total, act.name, completeness["completeness"]
                        )
                        success += 1
                    else:
                        failed += 1
                        error_log.append({
                            "name": actor_row.name,
                            "error": "刮削返回空",
                        })
                        logger.warning("[%d/%d] %s: 刮削失败", i + 1, total, actor_row.name)

                    if (i + 1) % 5 == 0:
                        await s.commit()
                        await asyncio.sleep(0.3)

                except Exception as e:
                    failed += 1
                    error_log.append({"name": actor_row.name, "error": str(e)})
                    logger.error("[%d/%d] %s: 异常 - %s", i + 1, total, actor_row.name, e)

            await s.commit()
        finally:
            await s.close()

        logger.info("批量演员刮削完成: 成功 %d, 跳过 %d, 失败 %d, 总计 %d", success, skipped, failed, total)
        if error_log:
            logger.warning("刮削失败的演员: %s", error_log)

    background_tasks.add_task(_run)

    return {
            "status": "started",
            "message": f"已启动 {len(actors)} 个演员的批量资料刮削",
            "total": len(actors),
        }


@router.post("/workflow/run-all")
async def run_pornhub_full_workflow(background_tasks: BackgroundTasks):
    """完整工作流：扫描目录 → 刮削影片 → 下载演员头像 → 生成截图封面"""
    async def _run():
        from app.config.manager import get_config
        from app.db.pornhub_models import PornhubMovie, PornhubActor
        from sqlalchemy import select

        cfg = get_config()
        media_dirs = cfg.modules.pornhub.media_dirs if hasattr(cfg, 'modules') and hasattr(cfg.modules, 'pornhub') else []

        if not media_dirs:
            logger.warning("PORNHub 模块未配置 media_dirs，跳过扫描")
            return

        # 1. 扫描目录
        logger.info("PORNHub 工作流：开始扫描目录")
        from app.tasks.pornhub_scanner import PornhubScanner
        scanner = PornhubScanner(media_dirs)
        scan_result = await scanner.scan()
        logger.info(f"PORNHub 工作流：扫描完成，新增 {scan_result.get('movies_added', 0)} 部影片")

        # 2. 刮削演员资料（头像 + 国籍）
        db = get_pornhub_db()
        from app.scraper.pornhub_actor_scraper import scrape_actor_profile, download_actor_avatar

        s = await db.get_session()
        try:
            actors = await s.execute(select(PornhubActor))
            for actor_row in actors.scalars().all():
                if actor_row.avatar_url and actor_row.nationality:
                    continue
                try:
                    profile = await scrape_actor_profile(actor_row.name, actor_row.nationality)
                    if profile:
                        await _store_pornhub_actor_avatar(actor_row, profile.avatar_url, actor_row.name)
                        if profile.country and not actor_row.nationality:
                            actor_row.nationality = profile.country
                    # 🔴 2026-10-14 移除 JavDB 借头像（用户要求 PORNHUB 只用 PORNHUB 源，
                    # 不碰任何 JAV 站；实测污染数据见 scraper 内禁用注释）
                    await s.commit()
                    logger.info(f"PORNHub 工作流：演员资料已获取 {actor_row.name}")
                except Exception as e:
                    logger.debug(f"演员资料获取失败 {actor_row.name}: {e}")
                await asyncio.sleep(0.3)
        finally:
            await s.close()

        # 3. 生成视频截图封面（增强版：多帧采样 + 最优帧选择）
        from app.utils.pornhub_cover_generator import generate_cover

        s2 = await db.get_session()
        try:
            pending_movies = await s2.execute(
                select(PornhubMovie).where(PornhubMovie.status == "pending")
            )
            for mv in pending_movies.scalars().all():
                if not mv.file_path or not Path(mv.file_path).exists():
                    continue
                try:
                    video_dir = Path(mv.file_path).parent
                    cover_name = Path(mv.file_path).stem
                    result_data = await generate_cover(
                        video_path=mv.file_path,
                        output_dir=str(video_dir),
                        cover_name=cover_name,
                        width=480,
                        quality=85,
                    )
                    if result_data["status"] == "ok":
                        mv.cover_url = result_data["cover_path"]
                        mv.poster_url = result_data["cover_path"]
                        mv.status = "scraped"
                        await s2.commit()
                except Exception as e:
                    logger.debug(f"截图失败 {mv.code}: {e}")
        finally:
            await s2.close()

        logger.info("PORNHub 工作流：全部完成")

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "message": "PORNHub 完整工作流已启动（扫描目录 → 刮削演员 → 生成封面）",
    }


# ========== 批量补封/补头像/预览图/外部种子 ==========


@router.post("/movies/batch/refetch-covers")
async def batch_refetch_covers(
    background_tasks: BackgroundTasks,
    only_missing: bool = Query(True, description="仅补缺失封面"),
    limit: int = Query(100, ge=1, le=100000),
    batch_size: int = Query(500, ge=50, le=5000, description="每批处理部数"),
):
    """批量补 PORNHUB 封面到本地 `data/movies/pornhub/<code>/poster.jpg`。

    🔴 2026-10-13 重写。旧实现四处都错，等于坏掉：
      1. `only_missing` 用 `cover_url IS NULL` 过滤 ⇒ 库里 cover_url 都有值时**一部都选不中**
         （PH 的 cover_url 是**永久留着的过期签名址**，不等于本地有图）；
      2. 存到 `data/movies/pornhub/covers/<code>.jpg`，而 `/cover/file` 只认
         `{code}/poster.jpg|fanart.jpg|thumb.jpg` ⇒ 前端永远看不到；
      3. 每部影片新建一个 `httpx.AsyncClient` 且**不带代理** ⇒ 墙外 CDN 必超时；
      4. 只判 `len(content) > 1024` 不校验魔数 ⇒ PH 返回 MP4 时把视频流写成 poster.jpg。

    现在：按**本地文件是否存在**判缺 → 走 ImageProcessor（自动带代理 + 魔数校验）
    → 主图址失败时用 `app/utils/ph_cover.py` 从详情页取长效图址重试 → 回写 DB。

    🔴 2026-10-14 修复「一次只能补最新 N 部」：
      旧实现 `select(...).order_by(id.desc()).limit(limit)`，而 limit 上限 1000
      ⇒ 87,000 部的库要手工点 87 次；且永远只补**最新入库**那批，
      老片永远排不上。现在改为**分批循环**（batch_size 每批，直到处理满 limit
      部或没有更多候选），并把 `limit` 上限提到 100000。
      另外补一个进度日志，便于用户在服务日志里看进度。
    """
    async def _run():
        from app.output.images import ImageProcessor
        from app.utils.media_helpers import (
            fast_file_exists, get_movie_cover_path, get_movie_fanart_path,
            get_movie_thumb_path,
        )
        from app.utils.ph_cover import fetch_cover_candidates

        db = get_pornhub_db()
        session = await db.get_session()
        try:
            from app.db.pornhub_models import PornhubMovie
            from sqlalchemy import select

            success = failed = 0
            processed = 0
            last_id = None  # 游标：按 id 升序推进，避免每批都从头扫

            async with ImageProcessor(output_dir="") as proc:
                while processed < limit:
                    stmt = select(PornhubMovie).order_by(PornhubMovie.id.asc())
                    if last_id is not None:
                        stmt = stmt.where(PornhubMovie.id > last_id)
                    stmt = stmt.limit(batch_size)
                    movies = (await session.execute(stmt)).scalars().all()
                    if not movies:
                        break
                    last_id = movies[-1].id

                    targets = []
                    for mv in movies:
                        if not mv.code:
                            continue
                        if only_missing:
                            has = any(
                                fast_file_exists(str(getter("pornhub", mv.code)))
                                for getter in (get_movie_cover_path, get_movie_fanart_path,
                                               get_movie_thumb_path)
                            )
                            if has:
                                continue
                        targets.append(mv)

                    if not targets:
                        # 本批全都有图；若已处理数远小于 limit 说明快扫完了，继续推进
                        processed += len(movies)
                        if len(movies) < batch_size:
                            break
                        continue

                    for mv in targets:
                        if processed >= limit:
                            break
                        out_path = str(get_movie_cover_path("pornhub", mv.code))
                        cands = [mv.cover_url] if mv.cover_url else []
                        # 先按已有地址试；失败再从详情页取长效候选
                        if cands:
                            saved = await proc.download_first_image(
                                cands, out_path,
                                referer=f"https://www.pornhub.com/view_video.php?viewkey={mv.code[2:]}")
                            if saved:
                                success += 1
                                processed += 1
                                continue
                        try:
                            extra = await fetch_cover_candidates(mv.code)
                        except Exception as fe:
                            logger.debug("fetch_cover_candidates %s 失败: %s", mv.code, fe)
                            extra = []
                        saved = await proc.download_first_image(
                            extra, out_path,
                            referer=f"https://www.pornhub.com/view_video.php?viewkey={mv.code[2:]}")
                        if saved:
                            # 回写库里那条 24h 就过期的地址，避免它继续被当作封面来源
                            fresh = next((u for u in extra if u), None)
                            if fresh:
                                mv.cover_url = fresh
                                mv.thumb_url = fresh
                            success += 1
                        else:
                            failed += 1
                        processed += 1
                        await asyncio.sleep(0.5)

                    await session.commit()
                    logger.info(
                        "PORNHub 批量补封 进度: 已处理 %d 部（成功 %d / 失败 %d）",
                        processed, success, failed,
                    )
                    if len(movies) < batch_size:
                        break

            logger.info("PORNHub 批量补封 完成: 处理 %d 部, success=%d failed=%d",
                        processed, success, failed)
        except Exception:
            logger.exception("PORNHub 批量补封 失败")
        finally:
            await session.close()

    background_tasks.add_task(_run)
    return {"status": "started", "message": "PORNHub 批量补封已启动（后台任务）"}


@router.post("/movies/batch/generate-previews")
async def batch_generate_previews(
    background_tasks: BackgroundTasks,
    cols: int = Query(4, ge=1, le=10),
    rows: int = Query(4, ge=1, le=10),
    thumb_w: int = Query(320, ge=80, le=1280),
    limit: int = Query(200, ge=1, le=2000),
    only_missing: bool = Query(True),
):
    """批量从视频采样生成预览图（缩略图墙），输出到视频同目录 preview.jpg"""
    async def _run():
        try:
            from app.utils.pornhub_cover_generator import generate_preview_grid
        except ImportError:
            logger.error("pornhub_cover_generator 不可用")
            return
        db = get_pornhub_db()
        session = await db.get_session()
        try:
            from app.db.pornhub_models import PornhubMovie
            from sqlalchemy import select
            stmt = select(PornhubMovie).order_by(PornhubMovie.id.desc()).limit(limit)
            if only_missing:
                stmt = stmt.where(PornhubMovie.cover_url.isnot(None))
            movies = (await session.execute(stmt)).scalars().all()
            success = 0
            failed = 0
            for mv in movies:
                if not mv.file_path or not Path(mv.file_path).exists():
                    failed += 1
                    continue
                try:
                    video_dir = Path(mv.file_path).parent
                    out_path = video_dir / f"{Path(mv.file_path).stem}_preview.jpg"
                    res = await generate_preview_grid(
                        video_path=mv.file_path,
                        output_path=str(out_path),
                        cols=cols, rows=rows, thumb_w=thumb_w,
                    )
                    if res.get("status") == "ok":
                        mv.sample_images = str(out_path)
                        success += 1
                    else:
                        failed += 1
                except Exception as e:
                    logger.debug(f"预览图生成失败 {mv.code}: {e}")
                    failed += 1
                await asyncio.sleep(0.1)
            await session.commit()
            logger.info(f"PORNHub 批量生成预览图 完成: success={success} failed={failed}")
        finally:
            await session.close()

    background_tasks.add_task(_run)
    return {"status": "started", "message": "PORNHub 批量预览图生成已启动"}


@router.post("/actors/batch/download-avatars")
async def batch_download_avatars(
    background_tasks: BackgroundTasks,
    only_missing: bool = Query(True),
    limit: int = Query(200, ge=1, le=2000),
):
    """批量下载缺失头像：只从 PORNHUB 源刮（2026-10-14 起不再回退 javdb）"""
    async def _run():
        db = get_pornhub_db()
        session = await db.get_session()
        try:
            from app.db.pornhub_models import PornhubActor
            from sqlalchemy import select
            stmt = select(PornhubActor).order_by(PornhubActor.id.desc()).limit(limit)
            if only_missing:
                stmt = stmt.where(PornhubActor.avatar_url.is_(None))
            actors = (await session.execute(stmt)).scalars().all()
            success = 0
            failed = 0
            for act in actors:
                try:
                    avatar_url = None
                    profile = None
                    try:
                        from app.scraper.pornhub_actor_scraper import scrape_actor_profile
                        profile = await scrape_actor_profile(act.name, act.nationality,
                                                            profile_url=act.profile_url)
                    except Exception:
                        profile = None
                    if profile and profile.avatar_url:
                        avatar_url = profile.avatar_url
                    # 🔴 2026-10-14 移除 JavDB 借头像回退（用户要求 PORNHUB 只用
                    # PORNHUB 源，不碰任何 JAV 站；实测污染数据见 scraper 内禁用注释）
                    local_path = await _store_pornhub_actor_avatar(act, avatar_url, act.name)
                    if local_path:
                        success += 1
                    else:
                        failed += 1
                except Exception as e:
                    logger.debug(f"批量下载头像失败 {act.name}: {e}")
                    failed += 1
                await asyncio.sleep(0.3)
            await session.commit()
            logger.info(f"PORNHub 批量头像下载 完成: success={success} failed={failed}")
        finally:
            await session.close()

    background_tasks.add_task(_run)
    return {"status": "started", "message": "PORNHub 批量头像下载已启动"}


@router.post("/actors/avatar-fill")
async def start_avatar_fill(write: bool = Query(True)):
    """启动 PORNHUB 演员头像补全（服务端内置后台任务）。

    覆盖**全部**演员、按本地文件判缺、幂等续跑、每 50 位批量提交；
    单实例（已在跑则返回 already_running）。进度见 GET /actors/avatar-fill/status。
    取代原 schtasks 独立脚本，不再单独跑进程。
    """
    from app.tasks.pornhub_avatar_fill import (
        get_avatar_fill_status,
        start_avatar_fill_task,
    )
    status = start_avatar_fill_task(write=write)
    if status == "already_running":
        return {"status": "already_running", "state": get_avatar_fill_status()}
    return {"status": "started", "message": "PORNHUB 演员头像补全已启动（服务端后台任务）"}


@router.get("/actors/avatar-fill/status")
async def avatar_fill_status():
    """查询 PORNHUB 演员头像补全进度（服务端内置任务）。"""
    from app.tasks.pornhub_avatar_fill import get_avatar_fill_status
    return get_avatar_fill_status()


@router.get("/actors/{actor_id}/avatar/file")
async def serve_actor_avatar_file(actor_id: int):
    """从本地 DATA_DIR/avatars/pornhub/ 读取 actor 头像（按 id 或 name 命名）"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select
        act = (await session.execute(
            select(PornhubActor).where(PornhubActor.id == actor_id)
        )).scalar_one_or_none()
        if not act:
            raise HTTPException(status_code=404, detail="演员不存在")
        safe_name = re.sub(r'[\\/:*?"<>|]', '_', act.name)
        candidates = [
            Path(AVATAR_DIR) / f"actor_{act.id}.jpg",
            Path(AVATAR_DIR) / f"{safe_name}.jpg",
            Path(AVATAR_DIR) / f"{safe_name}.png",
        ]
        for c in candidates:
            if c.exists():
                return FileResponse(str(c))
        raise HTTPException(status_code=404, detail="本地头像文件不存在")
    finally:
        await session.close()


@router.get("/movies/{movie_id}/preview/file")
async def serve_movie_preview_file(movie_id: int):
    """从视频同目录读取 sample_images 字段指向的 preview.jpg"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select
        mv = (await session.execute(
            select(PornhubMovie).where(PornhubMovie.id == movie_id)
        )).scalar_one_or_none()
        if not mv:
            raise HTTPException(status_code=404, detail="影片不存在")
        for cand in [mv.sample_images, mv.cover_url, mv.poster_url]:
            if cand and Path(cand).exists():
                return FileResponse(str(cand))
        raise HTTPException(status_code=404, detail="预览图不存在")
    finally:
        await session.close()


# ========== 外部 L:\data\PORNHUB\models.db 种子导入 ==========


@router.get("/external/status")
async def external_db_status():
    """检查 L:\\data\\PORNHUB\\models.db 是否可读，返回模型/作品统计"""
    try:
        from app.services.pornhub_external_db import get_external_status
        return get_external_status()
    except Exception as e:
        return {"available": False, "error": str(e)}


@router.get("/external/search")
async def external_search(name: str = Query(..., min_length=1)):
    """从外部 DB 模糊搜索演员，返回 {name, profile_url, video_count, mode, country} 列表"""
    try:
        from app.services.pornhub_external_db import search_models
        return {"items": search_models(name)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/external/seed-actor")
async def external_seed_actor(payload: dict):
    """把外部 DB 的演员（按 name）导入为 PornhubActor 记录（无头像无作品仅作种子）"""
    name = (payload or {}).get("name")
    if not name:
        raise HTTPException(status_code=400, detail="name 必填")
    try:
        from app.services.pornhub_external_db import get_model_by_name
        model = get_model_by_name(name)
        if not model:
            raise HTTPException(status_code=404, detail=f"外部 DB 未找到 {name}")
        db = get_pornhub_db()
        session = await db.get_session()
        try:
            from app.db.pornhub_models import PornhubActor
            from sqlalchemy import select
            existing = (await session.execute(
                select(PornhubActor).where(PornhubActor.name == name)
            )).scalar_one_or_none()
            if existing:
                if not existing.profile_url and model.get("profile_url"):
                    existing.profile_url = model["profile_url"]
                if not existing.nationality and model.get("country"):
                    existing.nationality = model["country"]
                await session.commit()
                return {"status": "updated", "id": existing.id, "actor": existing.name}
            new = PornhubActor(
                name=name,
                nationality=model.get("country"),
                profile_url=model.get("profile_url"),
                profile_status="pending",
                source="pornhub",
            )
            session.add(new)
            await session.commit()
            return {"status": "created", "id": new.id, "actor": new.name}
        finally:
            await session.close()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/external/seed-all")
async def external_seed_all(
    background_tasks: BackgroundTasks,
    limit: int = Query(200, ge=1, le=5000, description="最多导入多少个"),
):
    """把外部 DB 全部模型批量导入为 PornhubActor 种子（异步后台任务）"""
    async def _run():
        try:
            from app.services.pornhub_external_db import iter_models
        except Exception as e:
            logger.error(f"external_seed_all 失败: {e}")
            return
        db = get_pornhub_db()
        session = await db.get_session()
        try:
            from app.db.pornhub_models import PornhubActor
            from sqlalchemy import select
            count = 0
            skipped = 0
            for model in iter_models():
                if count >= limit:
                    break
                name = model.get("name")
                if not name:
                    continue
                exists = (await session.execute(
                    select(PornhubActor).where(PornhubActor.name == name)
                )).scalar_one_or_none()
                if exists:
                    skipped += 1
                    continue
                new = PornhubActor(
                    name=name,
                    nationality=model.get("country"),
                    profile_url=model.get("profile_url"),
                    profile_status="pending",
                    source="pornhub",
                )
                session.add(new)
                count += 1
                if count % 50 == 0:
                    await session.commit()
                    await asyncio.sleep(0.2)
            await session.commit()
            logger.info(f"PORNHub 外部种子导入完成: created={count} skipped={skipped}")
        finally:
            await session.close()

    background_tasks.add_task(_run)
    return {"status": "started", "message": "PORNHub 外部种子导入已启动（后台）"}


@router.post("/actors/{actor_id}/set-profile-url")
async def set_actor_profile_url(actor_id: int, payload: dict):
    """手动设置/修正演员的 profile_url（用于 L:\\data\\PORNHUB 导入失败时手工补）"""
    url = (payload or {}).get("url")
    if not url:
        raise HTTPException(status_code=400, detail="url 必填")
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubActor
        from sqlalchemy import select
        act = (await session.execute(
            select(PornhubActor).where(PornhubActor.id == actor_id)
        )).scalar_one_or_none()
        if not act:
            raise HTTPException(status_code=404, detail="演员不存在")
        act.profile_url = url
        act.profile_status = "pending"
        await session.commit()
        return {"status": "ok", "id": act.id, "profile_url": url}
    finally:
        await session.close()


@router.post("/actors/backfill-urls")
async def backfill_pornhub_actor_urls(
    only_missing: bool = Query(True, description="只回填没有 profile_url 的演员"),
    db_path: Optional[str] = Query(None, description="覆盖外部 models.db 路径"),
):
    """从外部库（PornSimilarityPlatform models.db）批量回填演员 profile_url。

    外部库每个 model 都带 `https://cn.pornhub.com/model/<slug>/videos` 形态的 URL，
    回填后演员详情页的"主页"链接可点击，刮削链路也能直接用该 URL（见
    pornhub_actor_scraper._url_variants）。
    """
    try:
        from app.services.pornhub_external_db import backfill_actor_urls
        db = get_pornhub_db()
        session = await db.get_session()
        try:
            return await backfill_actor_urls(session, only_missing=only_missing,
                                             db_path=db_path)
        finally:
            await session.close()
    except Exception as e:
        logger.error(f"批量回填 profile_url 失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/movies/{movie_id}/rescrape")
async def rescrape_movie(movie_id: int):
    """强制重新刮削影片（无视状态，等同于 /scrape）"""
    return await scrape_pornhub_movie(movie_id)


# ========== 播放端点 ==========


@router.get("/movies/{movie_id}/play")
async def play_pornhub_movie(movie_id: int):
    """获取 PORNHub 影片播放信息"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        file_exists = False
        if movie.file_path:
            file_exists = _Path(movie.file_path).exists()

        return {
            "id": movie.id,
            "code": movie.code,
            "title": movie.title,
            "file_path": movie.file_path,
            "file_size": movie.file_size,
            "file_exists": file_exists,
            "cover_url": movie.cover_url,
            "duration": movie.duration,
            "status": movie.status,
        }
    finally:
        await session.close()


@router.get("/movies/{movie_id}/play/file")
async def play_pornhub_video_file(movie_id: int, request: _Request):
    """PORNHub 影片视频流播放（支持 Range 请求）"""
    from starlette.responses import StreamingResponse, Response

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
    finally:
        await session.close()

    if not movie or not movie.file_path:
        raise HTTPException(status_code=404, detail="视频不存在")

    file_path = _Path(movie.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    ext = file_path.suffix.lower()
    media_type = "video/mp4"
    if ext == ".mkv":
        media_type = "video/x-matroska"
    elif ext == ".webm":
        media_type = "video/webm"
    elif ext == ".mov":
        media_type = "video/quicktime"
    elif ext == ".ts":
        media_type = "video/mp2t"
    elif ext == ".avi":
        media_type = "video/x-msvideo"

    file_size = file_path.stat().st_size

    range_header = request.headers.get("range")
    if range_header:
        try:
            range_str = range_header.replace("bytes=", "")
            parts = range_str.split("-")
            start = int(parts[0])
            end = int(parts[1]) if parts[1] else file_size - 1

            if start >= file_size:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

            chunk_size = end - start + 1

            async def _iter_chunk():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = chunk_size
                    while remaining > 0:
                        to_read = min(8192, remaining)
                        data = f.read(to_read)
                        if not data:
                            break
                        yield data
                        remaining -= len(data)

            return StreamingResponse(
                _iter_chunk(),
                status_code=206,
                media_type=media_type,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(chunk_size),
                    "Accept-Ranges": "bytes",
                },
            )
        except (ValueError, IndexError):
            pass

    async def _iter_full():
        with open(file_path, "rb") as f:
            while True:
                data = f.read(8192)
                if not data:
                    break
                yield data

    from app.utils.http_headers import safe_content_disposition
    return StreamingResponse(
        _iter_full(),
        media_type=media_type,
        headers={
            "Content-Length": str(file_size),
            "Accept-Ranges": "bytes",
            "Content-Disposition": safe_content_disposition(file_path),
        },
    )


@router.get("/movies/{movie_id}/play/external")
async def get_pornhub_external_play_url(movie_id: int, request: _Request, protocol: str = "http"):
    """获取 PORNHub 影片外部播放地址"""
    db = get_pornhub_db()
    session = await db.get_session()
    try:
        from app.db.pornhub_models import PornhubMovie
        from sqlalchemy import select

        stmt = select(PornhubMovie).where(PornhubMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie or not movie.file_path:
            raise HTTPException(status_code=404, detail="影片没有关联文件")
        if not _Path(movie.file_path).exists():
            raise HTTPException(status_code=404, detail="视频文件不存在")

        from app.config.manager import get_config
        from app.utils.play_url import build_play_base_url
        config = get_config()
        host = getattr(config.server, "host", "0.0.0.0")
        port = getattr(config.server, "port", 8420)

        base = build_play_base_url(request, host, port)

        if protocol == "http":
            play_url = f"{base}/api/v1/pornhub/movies/{movie_id}/play/file"
            return {"protocol": "http", "play_url": play_url, "player_command": play_url, "copy_text": play_url}
        else:
            return {"protocol": "direct", "play_url": movie.file_path, "player_command": movie.file_path, "copy_text": movie.file_path}
    finally:
        await session.close()


# ========== 内容去重 ==========


@router.post("/dedup/scan")
async def api_dedup_scan(data: Optional[dict] = None):
    """扫描视频文件重复项（SHA1 head+tail 指纹），默认 dry-run"""
    try:
        from app.utils.pornhub_dedupe import scan_directories, format_size_gb, format_size_mb
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"去重模块不可用: {e}")

    dirs_raw = (data or {}).get("directories") or []
    if not dirs_raw:
        from app.config.manager import get_config
        config = get_config()
        dirs_raw = config.scraper.media_dirs or []

    directories = [Path(d) for d in dirs_raw]

    result = scan_directories(directories)

    groups_info = []
    for g in result.groups:
        keeper_info = None
        if g.keeper:
            keeper_info = {
                "name": g.keeper.name,
                "path": str(g.keeper.path),
                "size_mb": round(g.keeper.size_bytes / (1024 * 1024), 1),
            }
        removers_info = [
            {"name": r.name, "path": str(r.path), "size_mb": round(r.size_bytes / (1024 * 1024), 1)}
            for r in g.removers
        ]
        groups_info.append({
            "fingerprint": g.fingerprint,
            "keeper": keeper_info,
            "removers": removers_info,
            "size_mb": round(g.size_bytes / (1024 * 1024), 1),
        })

    return {
        "scanned_files": result.scanned_files,
        "duplicate_groups": result.duplicate_groups,
        "removable_files": result.removable_files,
        "total_bytes_saved": result.total_bytes_saved,
        "total_gb_saved": format_size_gb(result.total_bytes_saved),
        "scan_duration_ms": result.scan_duration_ms,
        "directories": [str(d) for d in directories],
        "groups": groups_info,
    }


@router.post("/dedup/apply")
async def api_dedup_apply(data: Optional[dict] = None):
    """执行去重删除，返回已删除文件列表"""
    try:
        from app.utils.pornhub_dedupe import scan_directories, apply_dedup, format_size_gb
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"去重模块不可用: {e}")

    dirs_raw = (data or {}).get("directories") or []
    if not dirs_raw:
        from app.config.manager import get_config
        config = get_config()
        dirs_raw = config.scraper.media_dirs or []

    directories = [Path(d) for d in dirs_raw]
    result = scan_directories(directories)

    if result.duplicate_groups == 0:
        return {"status": "ok", "deleted_count": 0, "message": "无重复文件"}

    deleted = apply_dedup(result)

    return {
        "status": "ok",
        "deleted_count": len(deleted),
        "deleted_files": deleted,
        "total_groups": result.duplicate_groups,
        "total_gb_saved": format_size_gb(result.total_bytes_saved),
    }


@router.get("/dedup/status")
async def api_dedup_status():
    """返回去重模块状态"""
    return {"ready": True, "algorithm": "SHA1(head 64KB + tail 64KB + filesize)", "service": "pornhub_dedupe"}


# ========== GraphQL API 视频元数据 ==========


@router.get("/videos/graphql/{viewkey}")
async def api_get_video_metadata(viewkey: str):
    """通过 Pornhub GraphQL API 获取视频完整元数据"""
    try:
        from app.services.pornhub_graphql import fetch_video_metadata
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"GraphQL 模块不可用: {e}")

    meta = await fetch_video_metadata(viewkey)
    if not meta:
        raise HTTPException(status_code=404, detail="视频不存在或无法获取")

    return {
        "viewkey": meta.viewkey,
        "title": meta.title,
        "description": meta.description,
        "duration": meta.duration,
        "thumbnail": meta.thumbnail,
        "views": meta.views,
        "publish_date": meta.publish_date,
        "date_updated": meta.date_updated,
        "likes": meta.likes,
        "dislikes": meta.dislikes,
        "rating": meta.rating,
        "video_status": meta.video_status,
        "is_premium": meta.is_premium,
        "is_live": meta.is_live,
        "is_hd": meta.is_hd,
        "tags": meta.tags,
        "categories": meta.categories,
        "performer_names": meta.performer_names,
        "performer_ids": meta.performer_ids,
        "media_definitions": meta.media_definitions,
        "hls_master": meta.hls_master,
    }


@router.get("/videos/search")
async def api_search_videos(query: str = Query(..., min_length=1), page: int = Query(1, ge=1)):
    """搜索 Pornhub 视频"""
    try:
        from app.services.pornhub_graphql import fetch_video_search
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"搜索模块不可用: {e}")

    result = await fetch_video_search(query, page)
    if not result:
        raise HTTPException(status_code=404, detail="搜索失败")
    return result


@router.post("/videos/download/{viewkey}")
async def api_download_video(viewkey: str, data: Optional[dict] = None):
    """通过 GraphQL 获取 m3u8 链接并下载"""
    try:
        from app.services.pornhub_graphql import download_video
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"下载模块不可用: {e}")

    quality = (data or {}).get("quality", "auto")
    output_path = (data or {}).get("output_path", "")
    result = await download_video(viewkey, quality=quality, output_path=output_path)
    if not result:
        raise HTTPException(status_code=404, detail="下载失败")
    return {"status": "ok", "file_path": result}


# ========== 榜单（HotMap）==========
#
# 对应前端「PORNHub · 榜单」页：顶部模式/性别/窗口切换 + 矩形树图。
# 数据来自 pornhub_hotmap 服务（每日快照），与演员表解耦：
# 抓榜单不会新增/修改 actors，也不会影响本地作品计数。


@router.get("/hotmap/status")
async def hotmap_status():
    """榜单数据概览：有哪几天的快照、各多少条、最近一次抓取结果。"""
    try:
        from app.services.pornhub_hotmap import get_status
        return await get_status()
    except Exception as e:
        logger.exception("hotmap status 失败")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/hotmap/board")
async def hotmap_board(
    mode: str = Query("rising", description="rising / gems / celebs"),
    gender: str = Query("female", description="female / male"),
    window: str = Query("1d", description="1d / 7d / 30d"),
    performer_type: str = Query("pornstar", description="pornstar(职业榜) / model(素人/模特榜)"),
):
    """算一份榜单：分档 + 增速 + 百分位。"""
    from app.services.pornhub_hotmap import MODES, WINDOWS, GENDERS, PH_TYPES, build_board

    if mode not in MODES:
        raise HTTPException(status_code=400, detail=f"mode 必须是 {list(MODES)} 之一")
    if window not in WINDOWS:
        raise HTTPException(status_code=400, detail=f"window 必须是 {list(WINDOWS)} 之一")
    if gender not in GENDERS:
        raise HTTPException(status_code=400, detail=f"gender 必须是 {list(GENDERS)} 之一")
    if performer_type not in PH_TYPES:
        raise HTTPException(status_code=400, detail=f"performer_type 必须是 {list(PH_TYPES)} 之一")
    try:
        return await build_board(mode=mode, gender=gender, window=window,
                                 performer_type=performer_type)
    except Exception as e:
        logger.exception("hotmap board 失败")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/hotmap/refresh")
async def hotmap_refresh(
    background_tasks: BackgroundTasks,
    gender: str = Query("female", description="female / male"),
    limit: int = Query(100, ge=1, le=500, description="抓多少个演员（每人一次请求，建议 ≤100）"),
    list_type: str = Query("both", description="both(默认，职业+模特一起抓) / pornstar / model"),
    force: bool = Query(
        False,
        description="false（默认）= 同日续抓，今天已有快照的人跳过；true = 全部重抓（刷新播放量）",
    ),
):
    """后台抓一轮榜单快照。

    榜单页里职业(`/pornstar/`)与模特(`/model/`)混排，一次抓全，落库按类型分开存。
    ⚠️ 6 路并发 + 1.2s 限速 + 整轮复用连接：limit=200 约 3~6 分钟。
    进度看 `GET /hotmap/status` 的 `progress`（后端每 3 秒心跳一次）。
    """
    from app.services.pornhub_hotmap import GENDERS, PH_TYPES, refresh_hotmap
    from app.services import pornhub_hotmap as _hm

    if gender not in GENDERS:
        raise HTTPException(status_code=400, detail=f"gender 必须是 {list(GENDERS)} 之一")
    if list_type not in (*PH_TYPES, "both"):
        raise HTTPException(status_code=400, detail=f"list_type 必须是 {list(PH_TYPES)} 或 both")
    # 上一轮还在跑就直接 409：否则接口照样回「已开始」，用户看到的就是「点了没动静」
    if _hm._refresh_lock.locked():
        progress = await _hm.get_meta("progress") or {}
        done = (int(progress.get("saved") or 0) + int(progress.get("failed") or 0)
                + int(progress.get("gone") or 0))
        total = int(progress.get("found") or progress.get("requested") or 0)
        eta = progress.get("eta_sec")
        age = _hm._progress_age_sec(progress)
        tail = ""
        if isinstance(eta, int) and eta > 0:
            tail = f"，约剩 {max(1, round(eta / 60))} 分钟"
        # 看门狗：进度超过阈值没更新 ⇒ 这一轮基本已经死了，顺手发取消信号，
        # 让用户「再点一次」就能重新开跑，而不是只能重启服务。
        if age is not None and age > _hm.PROGRESS_STALE_SECONDS:
            _hm.request_cancel()
            raise HTTPException(
                status_code=409,
                detail=(
                    f"上一轮抓取已 {int(age)} 秒没有进度更新，判定为卡住；"
                    "已自动发出停止信号，请约 20 秒后再点一次"
                ),
            )
        # 🔴 进度里的 running 已经是 false ⇒ 这一轮抓完了，锁还占着只是因为
        # 正在写 last_run / 收尾。拿「198+2=200/200」去回"请等它跑完"是误导
        # （用户实测截图里就是三条一模一样的「200/200」红条）。
        if not progress.get("running"):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"上一轮刚抓完（存 {done} 位），正在写库收尾，"
                    "约 10 秒后再点即可"
                ),
            )
        raise HTTPException(
            status_code=409,
            detail=f"已有一轮抓取在进行（{done}/{total}{tail}），请等它跑完再点",
        )

    async def _run():
        try:
            await refresh_hotmap(gender=gender, limit=limit, list_type=list_type, force=force)
        except Exception:
            logger.exception("hotmap 后台抓取失败")

    background_tasks.add_task(_run)
    return {
        "status": "started",
        "mode": "force" if force else "resume",
        "message": (
            f"已开始抓取 {gender} 榜单前 {limit} 位（职业+模特混排，6 路并发，后台进行，"
            f"约 {max(1, round(limit * 2 / 60))} 分钟）"
            + ("" if force else "；今天已抓过的会自动跳过")
        ),
    }


@router.post("/hotmap/cancel")
async def hotmap_cancel():
    """停止当前这一轮榜单抓取。

    长任务（200 位 ≈ 数分钟）必须能停：前端「停止抓取」按钮走这里。
    取消是协作式的 —— 已在飞的 HTTP 请求会在超时内结束（≤20s），
    主循环随后把**已抓到的部分**提交入库，不会丢已抓好的数据。
    """
    from app.services.pornhub_hotmap import request_cancel

    return request_cancel()


@router.get("/hotmap/performer/{slug}")
async def hotmap_performer(slug: str):
    """单个演员的播放量历史（前端抽屉画走势用）。"""
    try:
        from app.services.pornhub_hotmap import get_performer_history
        return await get_performer_history(slug)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/hotmap/import")
async def hotmap_import(payload: dict):
    """导入外部榜单快照（兼容 hotmap.cam/data.json 的行格式）。

    body: {"rows": [{snapshot_date, slug, name, total_views, rank, gender}], "source": "..."}
    """
    rows = (payload or {}).get("rows") or []
    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail="rows 必须是数组")
    try:
        from app.services.pornhub_hotmap import import_rows
        return await import_rows(rows, source=(payload or {}).get("source") or "hotmap.cam")
    except Exception as e:
        logger.exception("hotmap import 失败")
        raise HTTPException(status_code=500, detail=str(e))


# ========== 演员主页 URL 整改 ==========


@router.post("/actors/verify-urls")
async def verify_actor_urls(
    dry_run: bool = Query(True, description="true 只出方案不写库"),
    limit: int = Query(0, ge=0, le=20000, description="0 = 全部"),
):
    """批量规范化演员主页 URL（离线判定，不发网络请求）。

    处理四类问题：非 pornhub 域名、含空格/大写的 slug、外部库防重名尾号、
    空 URL。`dry_run=false` 才会写库（只改 profile_url + 置 pending）。
    """
    from sqlalchemy import select
    from app.db.pornhub_models import PornhubActor
    from app.services.pornhub_actor_urlfix import plan_fix

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        stmt = select(PornhubActor.id, PornhubActor.name, PornhubActor.profile_url)
        if limit:
            stmt = stmt.limit(limit)
        rows = (await session.execute(stmt)).all()
        actors = [{"id": r[0], "name": r[1], "profile_url": r[2]} for r in rows]
        plan = plan_fix(actors)

        if not dry_run and plan["changes"]:
            by_id = {c["id"]: c for c in plan["changes"]}
            objs = (await session.execute(
                select(PornhubActor).where(PornhubActor.id.in_(list(by_id)))
            )).scalars().all()
            for actor in objs:
                change = by_id.get(actor.id)
                if not change:
                    continue
                actor.profile_url = change["new_url"] or None
                actor.profile_status = "pending" if change["new_url"] else "failed"
            await session.commit()

        return {
            "dry_run": dry_run,
            "applied": 0 if dry_run else len(plan["changes"]),
            "stats": plan["stats"],
            "reasons": plan["reasons"],
            # 只回前 200 条明细，前端表格够看，避免 600+ 行响应体
            "changes": plan["changes"][:200],
            "changes_total": len(plan["changes"]),
        }
    finally:
        await session.close()


# ========== 影片批量改字段 ==========
#
# 来源：mdcz v0.23.0「批量改一个字段」。此前影片库只能逐部进详情页改，
# 80k+ 片子做一次「统一改片商/系列」几乎不可行。
# 只允许白名单字段，避免前端传进来写坏 code/cover/file_path 这类关键列。

_BATCH_EDITABLE = {
    "series": "系列",
    "studio": "片商",
    "maker": "制作商",
    "director": "导演",
    "release_date": "发行日期",
    "genre": "类别",
    "uploader": "上传者",
}


@router.patch("/movies/batch-update")
async def batch_update_movies(payload: dict):
    """批量把同一字段改成同一个值。

    body: {"ids": [1,2,3], "field": "series", "value": "XXX系列"}
    - 只改白名单字段（见 `_BATCH_EDITABLE`），其余 400；
    - 单次最多 500 部；
    - `value` 传空字符串 = 清空该字段。
    """
    from sqlalchemy import select
    from app.db.pornhub_models import PornhubMovie

    ids = (payload or {}).get("ids") or []
    field = (payload or {}).get("field")
    value = (payload or {}).get("value", "")

    if not isinstance(ids, list) or not ids:
        raise HTTPException(status_code=400, detail="ids 不能为空")
    if len(ids) > 500:
        raise HTTPException(status_code=400, detail="单次最多 500 部")
    if field not in _BATCH_EDITABLE:
        raise HTTPException(
            status_code=400,
            detail=f"field 只允许 {list(_BATCH_EDITABLE)} 之一",
        )
    try:
        ids = [int(i) for i in ids]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="ids 必须是整数数组")

    new_value = ("" if value is None else str(value)).strip() or None

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        movies = (await session.execute(
            select(PornhubMovie).where(PornhubMovie.id.in_(ids))
        )).scalars().all()
        changed = []
        for m in movies:
            old = getattr(m, field)
            if old == new_value:
                continue
            setattr(m, field, new_value)
            changed.append({"id": m.id, "code": m.code, "old": old})
        await session.commit()
        logger.info(
            "[pornhub] 批量改字段 field=%s value=%r 命中=%s 实改=%s",
            field, new_value, len(movies), len(changed),
        )
        return {
            "status": "ok",
            "field": field,
            "field_label": _BATCH_EDITABLE[field],
            "value": new_value,
            "matched": len(movies),
            "updated": len(changed),
            "missing": sorted(set(ids) - {m.id for m in movies}),
            "changed": changed[:100],
        }
    finally:
        await session.close()


@router.patch("/movies/{movie_id}")
async def update_movie(movie_id: int, payload: dict):
    """编辑单部影片的元数据（2026-12-01 补）。

    🔴 前端 `src/api/pornhub.js::updatePornhubMovie` 一直在调 `PATCH /pornhub/movies/{id}`，
    但后端从来没有这个路由（只有 GET）⇒ 详情页「编辑 → 保存」必然 405。
    这里按前端表单实际提交的字段建白名单，顺便把 `actors` 映射到模型的 `actor` 文本列。
    """
    from sqlalchemy import select
    from app.db.pornhub_models import PornhubMovie

    if not payload:
        raise HTTPException(status_code=400, detail="请求体为空")

    # 前端 `actors`（复数）→ 模型 `actor`（逗号分隔文本）；其余同名字段直接写
    field_map = {
        "actors": "actor",
        "actor": "actor",
        "genre": "genre",
    }
    allowed = {
        "code", "title", "original_title", "title_jp", "release_date", "duration",
        "rating", "director", "maker", "studio", "series", "plot", "file_path",
    }

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        movie = (await session.execute(
            select(PornhubMovie).where(PornhubMovie.id == movie_id)
        )).scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        updated = {}
        for key, raw in payload.items():
            target = field_map.get(key, key)
            if target in allowed:
                if target == "code":
                    val = (raw or "").strip()
                    if not val:
                        raise HTTPException(status_code=400, detail="code 不能为空")
                elif target == "duration":
                    try:
                        val = int(raw) if raw not in (None, "") else None
                    except (TypeError, ValueError):
                        val = None
                elif target == "rating":
                    try:
                        val = float(raw) if raw not in (None, "") else None
                    except (TypeError, ValueError):
                        val = None
                else:
                    val = (str(raw).strip() or None) if raw is not None else None
                setattr(movie, target, val)
                updated[target] = val
            elif target == "actor":
                movie.actor = (str(raw).strip() or None) if raw is not None else None
                updated["actor"] = movie.actor
        await session.commit()
        logger.info("[pornhub] 编辑影片 id=%s 字段=%s", movie_id, list(updated))
        return {"status": "ok", "id": movie_id, "updated": updated}
    finally:
        await session.close()


# ========== 重载 NFO（2026-12-01 补）==========
# 前端 MovieDetail 的「重载 NFO」按钮对所有模块都调这个路由，
# 此前只有 fc2 / uncensored / 通用 movies.py 有 ⇒ 这四个模块点了 404。

@router.post("/movies/{movie_id}/reload-nfo")
async def reload_pornhub_movie_nfo(movie_id: int):
    """按库里现有元数据重写影片同目录下的 NFO。"""
    from app.db.pornhub_models import PornhubMovie
    from app.services.movie_nfo import regenerate_movie_nfo

    db = get_pornhub_db()
    session = await db.get_session()
    try:
        return await regenerate_movie_nfo(session, PornhubMovie, movie_id)
    finally:
        await session.close()
