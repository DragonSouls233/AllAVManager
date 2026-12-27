"""
演员管理路由

API 端点：
- GET  /api/v1/actors        - 演员列表
- GET  /api/v1/actors/:id    - 演员详情
- GET  /api/v1/actors/:id/movies - 演员作品列表
"""

import asyncio
import importlib
import json
import logging
import re
import shutil
import time
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile, Body
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select, func, or_

from app.config.manager import get_config_manager
from app.utils.actor_alias import (
    actor_movie_condition_for,
    actor_name_variants,
    count_actor_movies,
    dedupe_movies_by_code,
    merged_from_names,
    sort_actor_movies,
)
from app.utils.module_helper import get_module_model, get_module_session, MODULE_MODELS

logger = logging.getLogger(__name__)

router = APIRouter()

#: overwrite=True 时允许被新抓取值覆盖的「核心资料字段」。
#: 只包含可由刮削源客观核对的度量/出身类字段；姓名、别名、简介、头像等不覆盖。
OVERWRITE_PROFILE_FIELDS = (
    "height", "bust", "waist", "hip", "cup", "birthplace", "debut_year", "birth_date",
)


# ===== 模块数据库辅助 =====

async def _get_mod_session(module: str):
    """获取模块数据库 session"""
    return await get_module_session(module)


def _get_mod_model(module: str, typ: str = "movie"):
    """获取模块模型类（movie/actor）"""
    return get_module_model(module, typ)


def _get_mod_cls(module: str, cls_name: str):
    """获取模块中的任意模型类（如 ActorTag, MovieActor, Studio, Series, Tag 等）"""
    mod_path, _, _ = MODULE_MODELS[module]
    mod = importlib.import_module(mod_path)
    return getattr(mod, cls_name)


# ===== 轻量级内存缓存 =====

class _SimpleCache:
    """简单的 TTL 内存缓存"""
    def __init__(self):
        self._store: dict[str, tuple[float, any]] = {}

    def get(self, key: str, ttl: int = 60) -> any:
        entry = self._store.get(key)
        if entry is None:
            return None
        ts, val = entry
        if time.time() - ts > ttl:
            del self._store[key]
            return None
        return val

    def set(self, key: str, value: any) -> None:
        self._store[key] = (time.time(), value)
        if len(self._store) > 500:
            sorted_keys = sorted(self._store.keys(), key=lambda k: self._store[k][0])
            for k in sorted_keys[:100]:
                del self._store[k]

    def invalidate(self, prefix: str = "") -> None:
        if not prefix:
            self._store.clear()
            return
        keys_to_del = [k for k in self._store if k.startswith(prefix)]
        for k in keys_to_del:
            del self._store[k]

_cache = _SimpleCache()


def invalidate_actors_cache():
    """清除演员列表缓存（供其他模块调用，如头像刮削）"""
    _cache.invalidate("actors:")


# ===== Response Models =====

class ActorResponse(BaseModel):
    """演员响应模型"""
    id: int
    name: str
    name_jp: Optional[str] = None
    name_en: Optional[str] = None
    alias: Optional[str] = None
    birth_date: Optional[str] = None
    age: Optional[int] = None
    height: Optional[int] = None
    bust: Optional[int] = None
    waist: Optional[int] = None
    hip: Optional[int] = None
    cup: Optional[str] = None
    birthplace: Optional[str] = None
    hobby: Optional[str] = None
    intro: Optional[str] = None
    avatar_url: Optional[str] = None
    source: Optional[str] = None
    source_url: Optional[str] = None
    zodiac: Optional[str] = None
    debut_year: Optional[int] = None
    social_links: Optional[dict] = None
    movie_count: Optional[int] = 0
    # 合并进来的旧名（alias 去掉主名本身）——让前端能直观显示「哪些演员被合并了」
    merged_from: list[str] = []

    class Config:
        from_attributes = True


class ActorListResponse(BaseModel):
    """演员列表响应"""
    total: int
    items: list[ActorResponse]


def _build_actor_response(actor, movie_count: int = 0) -> ActorResponse:
    """统一构建 ActorResponse（避免重复代码 + 确保新字段完整）

    手动构建而非 model_validate，避免 Pydantic 访问 ORM 懒加载属性触发 MissingGreenlet。
    """
    social_links = None
    if getattr(actor, "social_links", None):
        try:
            raw = actor.social_links
            social_links = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            social_links = None
    return ActorResponse(
        id=actor.id, name=actor.name, name_jp=getattr(actor, "name_jp", None),
        name_en=getattr(actor, "name_en", None), alias=getattr(actor, "alias", None),
        birth_date=getattr(actor, "birth_date", None), age=getattr(actor, "age", None),
        height=getattr(actor, "height", None), bust=getattr(actor, "bust", None),
        waist=getattr(actor, "waist", None), hip=getattr(actor, "hip", None),
        cup=getattr(actor, "cup", None), birthplace=getattr(actor, "birthplace", None),
        hobby=getattr(actor, "hobby", None), intro=getattr(actor, "intro", None),
        avatar_url=getattr(actor, "avatar_url", None),
        source=getattr(actor, "source", None), source_url=getattr(actor, "source_url", None),
        zodiac=getattr(actor, "zodiac", None), debut_year=getattr(actor, "debut_year", None),
        social_links=social_links,
        movie_count=movie_count,
        merged_from=merged_from_names(actor),
    )


class ActorMovieResponse(BaseModel):
    """演员作品响应"""
    id: int
    code: str
    title: Optional[str] = None
    release_date: Optional[str] = None
    cover_url: Optional[str] = None
    module_type: Optional[str] = None
    #: 主演片（标题含演员名）标记 —— 前端据此渲染「主演/共演」角标。
    #: 🔴 2026-10-20：原先此字段不存在，前端 `v-else` 兜底把所有作品都渲染成
    #:    「主演/共演」中的后者 ⇒ 全部错显「共演」。判定规则与
    #:    jav_routes.get_actor_movies 一致（标题含演员任一名变体）。
    is_starring: bool = False
    #: 版本标记（2026-11-30）：演员作品列表原先只返回 id/code/title/封面，
    #: 前端 movieBadges() 拿到的 is_chinese/is_uncensored 全是 undefined
    #: ⇒ 所有作品都不显示版本角标，用户分不清 LTX 高清无码 / 无码中文 / 中文 / 外挂字幕。
    #: 各模块模型字段不一致（has_subtitle / is_hd_uncensored 仅 jav 有），
    #: 取值一律 getattr 兜底 None，非 jav 模块不受影响。
    is_4k: Optional[bool] = None
    is_leak: Optional[bool] = None
    is_chinese: Optional[bool] = None
    is_uncensored: Optional[bool] = None
    is_hd_uncensored: Optional[bool] = None
    has_subtitle: Optional[bool] = None

    class Config:
        from_attributes = True


def _movie_badge_flags(m) -> dict:
    """演员作品角标所需字段（跨模块安全取值）。

    各模块 movie 模型字段不一致：is_hd_uncensored / has_subtitle 只有 jav 模型有，
    非 jav 模块一律返回 None，前端 getMovieVersionBadges 自然跳过。
    """
    g = lambda name: getattr(m, name, None)  # noqa: E731
    return dict(
        is_4k=g("is_4k"),
        is_leak=g("is_leak"),
        is_chinese=g("is_chinese"),
        is_uncensored=g("is_uncensored"),
        is_hd_uncensored=g("is_hd_uncensored"),
        has_subtitle=g("has_subtitle"),
    )


class ActorTagResponse(BaseModel):
    """演员标签响应（v3.4 新增）"""
    id: int
    actor_id: int
    name: str
    color: Optional[str] = None
    is_user: bool = True

    class Config:
        from_attributes = True


class ActorTagCreateRequest(BaseModel):
    """演员标签创建请求（v3.4 新增）"""
    name: str
    color: Optional[str] = None


class ActorDetailResponse(BaseModel):
    """演员详情响应"""
    actor: ActorResponse
    movie_count: int
    #: 2026-12-11：名下 LTX（is_hd_uncensored=1）影片数。
    #: 前端据此决定是否显示「全部 / 仅 LTX」切换，并给资料卡加一条 LTX 读数。
    ltx_movie_count: int = 0
    recent_movies: list[ActorMovieResponse]


class ActorScrapeResult(BaseModel):
    """演员资料刮削结果"""
    status: str = "ok"
    message: str = ""
    scraped_fields: dict = {}
    actor: Optional[dict] = None


class BatchActorProfileScrapeRequest(BaseModel):
    """批量演员资料刮削请求"""
    actor_ids: list[int] = []
    min_movies: int = Query(2, ge=1, description="最少作品数")
    limit: int = Query(100, ge=1, le=500, description="最多刮削人数")
    sources: Optional[list[str]] = Query(
        None,
        description="刮削来源: dmm_actress/javwiki/avopen/avwikidb/wikidata/wikipedia/gfriends"
    )
    include_avatar: bool = Query(True, description="是否包含头像刮削")
    # 2026-12-07：忽略台账冷却，重新抓「之前抓过但没补到」的人。
    # 场景：新增了数据源（如维基 infobox 身高）后，冷却期内的演员其实还能补到，
    #       但台账会把它们跳过；这里给一个显式重跑开关。
    ignore_cooldown: bool = Query(False, description="True=忽略冷却期，重抓已抓过的人")
    # 2026-12-27：AV联盟 复核/纠错用。overwrite=True 时候选不再要求「有缺失字段」，
    # 且允许用新抓到的核心字段覆盖已有值；strict_sources=True 时只用 sources 指定的源。
    overwrite: bool = Query(False, description="True=允许覆盖已有核心字段（身高/三围/罩杯/出身/出道年/生日）")
    strict_sources: bool = Query(False, description="True=只用 sources 指定的来源，不回退其他源")


class BatchActorProfileScrapeResponse(BaseModel):
    """批量演员资料刮削响应"""
    total: int
    success: int
    failed: int
    results: list[dict]


# ===== API Endpoints =====

@router.get("", response_model=ActorListResponse)
async def list_actors(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    search: Optional[str] = None,
    sort_by: str = Query("name", description="排序字段: name/movie_count"),
    sort_order: str = Query("asc", description="排序方向: asc/desc"),
    movie_count_filter: Optional[str] = Query(None, description="作品数过滤: all/multi/single"),
    min_movies: int = Query(2, ge=1, le=20, description="多作品阈值(部): multi>=此值归默认页, single<此值归素人页"),
    cup: Optional[str] = Query(None, description="罩杯筛选: A/B/C/D/E/F/G/H"),
    min_age: Optional[int] = Query(None, description="最小年龄"),
    max_age: Optional[int] = Query(None, description="最大年龄"),
    min_height: Optional[int] = Query(None, description="最小身高"),
    max_height: Optional[int] = Query(None, description="最大身高"),
    height_band: Optional[str] = Query(None, description="身高分档: 140_149/150_155/156_159/160_165/166_169/170_175/176_190/unknown"),
    birthplace: Optional[str] = Query(None, description="出生地"),
    has_avatar: Optional[bool] = Query(None, description="是否有头像"),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员列表（带内存缓存，60秒 TTL）"""
    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")

    sess = await get_module_session(module)
    async with sess:
        # 作品数直接读 actors.movie_count 列（MovieActor 关联表在各模块均为空，
        # 作品关系实际以 movies.actor 逗号分隔文本存储）
        query = select(actor_cls)

        # 排除刮削时自动创建的占位演员（source=scraper）：本地没有真实作品就不应出现在演员库
        if hasattr(actor_cls, "source"):
            query = query.where(actor_cls.source != "scraper")

        if search:
            # 同时匹配别名(alias)，使合并后被合并演员的旧名仍可检索到
            # （合并会把 source.name 写入 canonical.alias，source 行硬删除，
            #   若不查 alias，按旧名搜索会“找不到”该演员）
            alias_col = getattr(actor_cls, "alias", None)
            cond = actor_cls.name.contains(search) | actor_cls.name_jp.contains(search)
            if alias_col is not None:
                cond = cond | alias_col.contains(search)
            query = query.where(cond)

        if movie_count_filter == "multi":
            query = query.where(func.coalesce(actor_cls.movie_count, 0) >= min_movies)
        elif movie_count_filter == "single":
            query = query.where(func.coalesce(actor_cls.movie_count, 0) < min_movies)

        if cup:
            query = query.where(actor_cls.cup == cup)
        if min_age is not None:
            query = query.where(actor_cls.age >= min_age)
        if max_age is not None:
            query = query.where(actor_cls.age <= max_age)
        if min_height is not None:
            query = query.where(actor_cls.height >= min_height)
        if max_height is not None:
            query = query.where(actor_cls.height <= max_height)
        # 身高分档（与 /jav/actors 同口径）。height 列是 String，空串/NULL/非数字归 unknown。
        if height_band:
            from sqlalchemy import Integer
            _BANDS = {
                "140_149": (140, 149), "150_155": (150, 155), "156_159": (156, 159),
                "160_165": (160, 165), "166_169": (166, 169),
                "170_175": (170, 175), "176_190": (176, 190),
            }
            if height_band == "unknown":
                query = query.where(
                    or_(actor_cls.height.is_(None), actor_cls.height == "", actor_cls.height == "0")
                )
            elif height_band in _BANDS:
                lo, hi = _BANDS[height_band]
                query = query.where(
                    actor_cls.height.cast(Integer) >= lo,
                    actor_cls.height.cast(Integer) <= hi,
                )
        if birthplace:
            query = query.where(actor_cls.birthplace.contains(birthplace))
        if has_avatar is True:
            query = query.where(actor_cls.avatar_url.isnot(None), actor_cls.avatar_url != "")
        elif has_avatar is False:
            query = query.where((actor_cls.avatar_url.is_(None)) | (actor_cls.avatar_url == ""))

        count_query = select(func.count()).select_from(query.subquery())
        total = await sess.scalar(count_query)

        if sort_by == "movie_count":
            if sort_order == "desc":
                query = query.order_by(func.coalesce(actor_cls.movie_count, 0).desc())
            else:
                query = query.order_by(func.coalesce(actor_cls.movie_count, 0).asc())
        else:
            if sort_order == "desc":
                query = query.order_by(actor_cls.name.desc())
            else:
                query = query.order_by(actor_cls.name.asc())

        query = query.offset((page - 1) * page_size).limit(page_size)
        result = await sess.execute(query)
        rows = result.fetchall()

        items = []
        for row in rows:
            a = row[0]
            items.append(_build_actor_response(a, getattr(a, "movie_count", 0) or 0))

        return ActorListResponse(total=total or 0, items=items)


@router.get("/stats/overview")
async def get_actor_stats(
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员统计概览"""
    actor_cls = get_module_model(module, "actor")
    MovieActor = _get_mod_cls(module, "MovieActor")

    sess = await get_module_session(module)
    async with sess:
        total = await sess.scalar(select(func.count(actor_cls.id))) or 0

        with_avatar = await sess.scalar(
            select(func.count(actor_cls.id)).where(actor_cls.avatar_url.isnot(None))
        ) or 0

        top_query = (
            select(actor_cls.name, actor_cls.movie_count)
            .where(func.coalesce(actor_cls.movie_count, 0) > 0)
            .order_by(func.coalesce(actor_cls.movie_count, 0).desc())
            .limit(10)
        )
        result = await sess.execute(top_query)
        top_actors = [{"name": row[0], "movie_count": row[1] or 0} for row in result.fetchall()]

        return {
            "total": total,
            "with_avatar": with_avatar,
            "top_actors": top_actors,
        }


# ===== 演员头像刮削（必须在 /{actor_id} 之前注册） =====

@router.post("/avatar-scrape/start")
async def start_avatar_scrape(
    background_tasks: BackgroundTasks,
    min_movies: int = Query(2, ge=1, description="最少作品数，只刮削达到此数量的演员"),
    use_local_library: bool = Query(False, description="优先使用本地资料库（离线 Gfriends 副本），不再从 JavBus 等站点抓取"),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """启动演员头像智能补充刮削"""
    from app.scraper.actor_avatar import run_avatar_scrape_job
    from app.db.module_db import ModuleDatabase

    mod_db = ModuleDatabase.get_instance(module)
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + f"_{uuid.uuid4().hex[:6]}"

    background_tasks.add_task(run_avatar_scrape_job, job_id, mod_db, min_movies, use_local_library, module)

    return {
        "status": "started",
        "job_id": job_id,
        "message": f"头像刮削已启动，只处理 {min_movies} 部以上且无头像的演员",
    }


@router.get("/avatar-scrape/status/{job_id}")
async def get_avatar_scrape_status(job_id: str):
    """获取头像刮削任务状态"""
    from app.scraper.actor_avatar import get_avatar_job_status

    status = get_avatar_job_status(job_id)
    if not status:
        raise HTTPException(status_code=404, detail="任务不存在")

    if status.get("status") in ("completed", "cancelled") and status.get("finished_at"):
        invalidate_actors_cache()

    return status


@router.post("/avatar-scrape/cancel/{job_id}")
async def cancel_avatar_scrape(job_id: str):
    """取消头像刮削任务"""
    from app.scraper.actor_avatar import cancel_avatar_job

    success = cancel_avatar_job(job_id)
    if not success:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"status": "cancelled", "job_id": job_id}


@router.get("/avatar-scrape/preview")
async def preview_avatar_scrape(
    min_movies: int = Query(2, ge=1),
    use_local_library: bool = Query(False, description="是否计入本地资料库可用状态"),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """预览需要补充头像的演员列表（不执行刮削）"""
    from app.scraper.actor_avatar import actor_needs_avatar

    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        query = (
            select(actor_cls)
            .where(
                func.coalesce(actor_cls.movie_count, 0) >= min_movies,
                actor_cls.name != "佚名",
                actor_cls.name.isnot(None),
                actor_cls.name != "",
            )
            .order_by(func.coalesce(actor_cls.movie_count, 0).desc())
        )
        result = await sess.execute(query)
        rows = result.fetchall()

        filtered = [r for r in rows if actor_needs_avatar(r[0], module)]
        total = len(filtered)

        actors = [
            {
                "id": row[0].id,
                "name": row[0].name,
                "name_jp": getattr(row[0], "name_jp", None),
                "movie_count": getattr(row[0], "movie_count", 0) or 0,
            }
            for row in filtered[:20]
        ]

        return {
            "total": total,
            "min_movies": min_movies,
            "actors": actors,
        }


@router.get("/avatar-scrape/library")
async def avatar_scrape_library():
    """本地头像资料库状态（离线 Gfriends 副本，对应 O:/MDCX/GitHub-ZIP/P1-High）"""
    from app.services.gfriends_importer import get_local_library_status
    return get_local_library_status()


@router.post("/recalc-movie-count")
async def recalc_actor_movie_count(
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
    only_merged: bool = Query(True, description="仅重算有别名（发生过合并）的演员，默认 True"),
):
    """重算 actors.movie_count（把合并进来的旧名作品一起算上）

    演员列表页排序/展示读的是 actors.movie_count 列；历史合并写入的值可能过时，
    导致「详情页已经聚合、列表页数字还是旧的」。本接口按「主名 + 全部别名」重算。

    注意：必须放在 `/{actor_id}` 之前注册，否则会被动态路径吞掉。
    """
    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")

    sess = await get_module_session(module)
    async with sess:
        q = select(actor_cls)
        alias_col = getattr(actor_cls, "alias", None)
        if only_merged and alias_col is not None:
            q = q.where(alias_col.isnot(None), alias_col != "")
        actors = (await sess.execute(q)).scalars().all()

        changed = []
        for a in actors:
            old = getattr(a, "movie_count", 0) or 0
            new = await count_actor_movies(sess, movie_cls, a)
            if new != old:
                a.movie_count = new
                changed.append({
                    "id": a.id, "name": a.name,
                    "old": old, "new": new,
                    "merged_from": merged_from_names(a),
                })
        if changed:
            await sess.commit()
        _cache.invalidate("actors:")

    return {
        "status": "ok",
        "module": module,
        "scanned": len(actors),
        "updated": len(changed),
        "items": changed[:200],
    }


@router.post("/{actor_id}/scrape-profile", response_model=ActorScrapeResult)
async def scrape_actor_profile(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
    overwrite: bool = Query(False, description="True=用新抓到的核心字段覆盖已有值（纠错用）"),
    sources: Optional[str] = Query(None, description="指定来源，逗号分隔（如 avleague）；指定后跳过 JavDB 直接走多源刮削"),
    strict_sources: bool = Query(False, description="True=只用 sources 指定的来源，不回退其他源"),
):
    """从 JavDB 抓取演员资料并更新数据库

    默认「只填空不覆盖」；`overwrite=True` 时允许用新值覆盖
    `OVERWRITE_PROFILE_FIELDS`（身高/三围/罩杯/出身/出道年/生日）里的已有值，
    用于 AV联盟 复核纠错（例：维基把水森翠身高写成 165，AV联盟 为 178）。
    """
    actor_cls = get_module_model(module, "actor")
    preferred_sources = (
        [s.strip() for s in sources.split(",") if s.strip()] if sources else None
    )

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 指定了来源（如只用 AV联盟 复核）时跳过 JavDB，避免 JavDB 先写入旧值
        scraped = {} if preferred_sources else await _scrape_javdb_actor_profile(actor)
        scrape_source = "javdb"
        profile_found = None

        # 🔴 2026-12-04：单条「补充资料」原先只查 JavDB，JavDB 无该演员页时直接
        # 返回 not_found ⇒ 前端提示「未找到资料」，即使 AV联盟/其他源能抓到完整
        # 三围/身高/生日也永远补不进来。改为 JavDB 无结果时兜底统一多源刮削器
        # （avleague 为第一来源），字段只填空不覆盖，与批量端点策略一致。
        if not scraped:
            try:
                from app.scraper.actor_profile_scrapers import get_actor_profile_scraper
                prof = await get_actor_profile_scraper().get_profile(
                    actor.name,
                    getattr(actor, "name_jp", None),
                    preferred_sources=preferred_sources,
                    strict_sources=strict_sources,
                )
                if prof and getattr(prof, "name", None):
                    profile_found = prof
                    field_mapping = {
                        "birth_date": "birth_date", "age": "age",
                        "height": "height", "bust": "bust", "waist": "waist",
                        "hip": "hip", "cup": "cup", "birthplace": "birthplace",
                        "name_jp": "name_jp", "hobby": "hobby", "intro": "intro",
                        "zodiac": "zodiac", "debut_year": "debut_year",
                    }
                    for pf, af in field_mapping.items():
                        value = getattr(prof, pf, None)
                        if not value or not hasattr(actor, af):
                            continue
                        existing = getattr(actor, af, None)
                        if existing and not (overwrite and af in OVERWRITE_PROFILE_FIELDS):
                            continue
                        scraped[af] = value
                    if getattr(prof, "social_links", None) and not getattr(actor, "social_links", None):
                        scraped["social_links"] = json.dumps(prof.social_links, ensure_ascii=False)
                    # alias 用合并语义（保留已有，追加来源别名），不直接覆盖
                    if getattr(prof, "alias", None) and not getattr(actor, "alias", None):
                        scraped["alias"] = prof.alias
                    scrape_source = getattr(prof, "source", None) or "multi"
                    logger.info(f"[{module}] 演员 {actor.name} JavDB 无结果，多源兜底来源={scrape_source}")
            except Exception as e:
                logger.debug(f"[{module}] 演员 {actor.name} 多源兜底失败: {type(e).__name__}: {e}")

        if not scraped:
            # 🔴 2026-12-04：区分「源里根本没有」与「源里有但字段已满」。
            # 原先两者都返回 not_found，前端提示「未找到资料」，而实际上演员资料
            # 早已补全（例：三上悠亜 生日/三围/星座/出道/社交/头像齐全），
            # 用户点「补充资料」看到这句会以为功能失效。
            if profile_found is not None:
                return ActorScrapeResult(
                    status="no_update",
                    message=f"资料已完整，无需补充（来源 {scrape_source}）",
                    scraped_fields={},
                )
            return ActorScrapeResult(
                status="not_found",
                message="未在 JavDB / AV联盟等来源找到该演员的资料页面",
                scraped_fields={},
            )

        # 默认只填空，不覆盖人工/此前已写入的值（与批量刮削一致）；
        # overwrite=True 时允许覆盖核心资料字段（纠错）。
        applied: dict = {}
        for field, value in scraped.items():
            if not hasattr(actor, field):
                continue
            current = getattr(actor, field, None)
            if field == "social_links" and isinstance(value, str):
                if current:
                    continue
            elif current:
                if not (overwrite and field in OVERWRITE_PROFILE_FIELDS):
                    continue
            setattr(actor, field, value)
            applied[field] = value

        if not applied:
            return ActorScrapeResult(
                status="no_update",
                message="资料已完整，无需补充",
                scraped_fields={},
            )

        await sess.commit()
        await sess.refresh(actor)
        _cache.invalidate("actors:")

        actor_resp = _build_actor_response(actor)
        return ActorScrapeResult(
            status="ok",
            message=f"成功从 {scrape_source} 补充 {len(applied)} 个字段",
            scraped_fields=applied,
            actor=actor_resp.model_dump(),
        )


@router.get("/{actor_id}", response_model=ActorDetailResponse)
async def get_actor(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员详情"""
    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")
    MovieActor = _get_mod_cls(module, "MovieActor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # MovieActor 关联表在各模块均为空，改用 movies.actor 文本 LIKE 取作品；
        # 且必须把 alias（合并进来的旧名）一起算进去，否则合并后作品数/作品列表不聚合。
        cond = actor_movie_condition_for(movie_cls, actor)

        # movie_count 列可能过时（合并前写入 / 刮削值），详情页以实时统计为准
        movie_count = await count_actor_movies(sess, movie_cls, actor)
        if not movie_count:
            movie_count = getattr(actor, "movie_count", None) or 0

        # 最近作品同样按「同番号只留一条」去重后再取 10 条
        recent_q = select(movie_cls).where(cond)
        result = await sess.execute(recent_q)
        all_recent = result.scalars().all()
        # 2026-12-11：LTX 影片数（先按番号去重，同番号同时存在 LTX / 普通版时只算一条）
        deduped_recent = dedupe_movies_by_code(all_recent)
        ltx_movie_count = sum(
            1 for m in deduped_recent if getattr(m, "is_hd_uncensored", None)
        )
        recent_movies = sort_actor_movies(deduped_recent)[:10]

        movie_resps = []
        for m in recent_movies:
            movie_resps.append(ActorMovieResponse(
                id=m.id, code=m.code, title=m.title,
                release_date=str(m.release_date) if getattr(m, "release_date", None) else None,
                cover_url=getattr(m, "cover_url", None),
                module_type=module,
            ))

        actor_resp = _build_actor_response(actor, movie_count)
        return ActorDetailResponse(
            actor=actor_resp,
            movie_count=movie_count,
            ltx_movie_count=int(ltx_movie_count or 0),
            recent_movies=movie_resps,
        )


@router.get("/{actor_id}/costars")
async def get_actor_costars(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
    limit: int = Query(24, ge=1, le=60, description="返回同台演员数量"),
    min_movies: int = Query(2, ge=1, le=50, description="至少共同出演多少部才计入"),
):
    """同台演员（按共同出演作品数降序）

    作品 id 取两条路的并集，两条都可能缺：
      1) movie_actors 关联表（jav 生产库 9550 部有关联，最准；有些模块没填）
      2) movies.actor 字段按名/别名 token 匹配兜底（关联表漏填、或演员合并过旧名时补上）
    一条都没有就返回空列表，前端据此不渲染资料卡底那一条带。
    """
    from sqlalchemy import func, select

    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")
    MovieActor = _get_mod_cls(module, "MovieActor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        movie_ids = set(
            (await sess.execute(
                select(MovieActor.movie_id).where(MovieActor.actor_id == actor_id)
            )).scalars().all()
        )
        try:
            cond = actor_movie_condition_for(movie_cls, actor)
        except Exception:
            cond = None
        if cond is not None:
            movie_ids |= set((await sess.execute(select(movie_cls.id).where(cond))).scalars().all())
        if not movie_ids:
            return {"total": 0, "items": []}

        rows = (await sess.execute(
            select(MovieActor.actor_id, func.count(func.distinct(MovieActor.movie_id)).label("n"))
            .where(MovieActor.movie_id.in_(list(movie_ids)), MovieActor.actor_id != actor_id)
            .group_by(MovieActor.actor_id)
            .having(func.count(func.distinct(MovieActor.movie_id)) >= min_movies)
            .order_by(func.count(func.distinct(MovieActor.movie_id)).desc())
            .limit(limit)
        )).all()
        if not rows:
            return {"total": 0, "items": []}

        id_to_n = {int(r[0]): int(r[1]) for r in rows}
        actors = (await sess.execute(
            select(actor_cls).where(actor_cls.id.in_(list(id_to_n)))
        )).scalars().all()
        items = [{"id": a.id, "name": a.name, "avatar_url": getattr(a, "avatar_url", None),
                  "module_type": module, "movie_count": id_to_n.get(a.id, 0)} for a in actors]
        items.sort(key=lambda x: x["movie_count"], reverse=True)
        return {"total": len(items), "items": items}


@router.get("/{actor_id}/movies")
async def get_actor_movies(
    actor_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
    starring_first: bool = Query(False, description="可选：把主演片集中排前（默认关闭，按日期统一排序）"),
    ltx_only: bool = Query(False, description="仅返回 LTX（is_hd_uncensored=1）影片，2026-12-11"),
):
    """获取演员作品列表

    主演/出演区分（2026-10-20 与 jav_routes 对齐）：
    - 主演片：标题（title/original_title）含演员任一名变体
    - 共演片：仅 actor 字段含该演员（多演员作品里她只是配角）

    🔴 此前本端点既不返回 is_starring 也不返回统计，前端 `v-else` 兜底
    把每部作品都渲染成「共演」——这是「为什么还是共演」的根因。

    🔴 2026-12-03：默认排序改为按 release_date 统一倒序，主演/共演只靠
    `is_starring` 徽标区分，不再把共演片整体挤到列表末尾。原因：共演片
    常只占少数（如演员 188 共 67 部、共演仅 3 部），集中到最后导致按时间
    找番号极难、容易漏看。需要分组视图时显式传 `?starring_first=true`。
    """
    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")
    MovieActor = _get_mod_cls(module, "MovieActor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 优先用关联表，回退到 actor 文本字段 LIKE 查询（含 alias 全部变体）
        query = (
            select(movie_cls)
            .join(MovieActor, movie_cls.id == MovieActor.movie_id)
            .where(MovieActor.actor_id == actor_id)
        )
        result = await sess.execute(query)
        all_movies = result.scalars().all()
        if not all_movies:
            cond = actor_movie_condition_for(movie_cls, actor)
            if cond is not None:
                result = await sess.execute(select(movie_cls).where(cond))
                all_movies = result.scalars().all()

        # ---- 主演判定：标题（title/original_title）含演员任一名变体 ----
        variants = [v for v in actor_name_variants(actor) if v]
        title_cols = [movie_cls.title]
        if hasattr(movie_cls, "original_title"):
            title_cols.append(movie_cls.original_title)
        starring_clauses = [
            col.like(f"%{v}%") for v in variants for col in title_cols
        ]
        starring_cond = or_(*starring_clauses) if starring_clauses else None

        def _is_starring(m) -> bool:
            texts = [m.title or ""]
            if hasattr(m, "original_title") and m.original_title:
                texts.append(m.original_title or "")
            return any(v and any(v in t for t in texts) for v in variants)

        # 🔴 2026-12-03：同番号多版本只留一条（LTX > -UC > -C > -U/无后缀），
        #    去重后统一按日期混排；共演只靠 is_starring 徽标区分。
        all_movies = dedupe_movies_by_code(all_movies)
        # 2026-12-11：LTX 口径 —— ltx_total 用于详情页「全部 / 仅 LTX」切换的计数，
        #    只统计名下确实有 LTX 版本的番号；ltx_only 时列表只保留这些。
        ltx_total = sum(1 for m in all_movies if getattr(m, "is_hd_uncensored", None))
        if ltx_only:
            all_movies = [m for m in all_movies if getattr(m, "is_hd_uncensored", None)]
        all_movies = sort_actor_movies(
            all_movies,
            starring_first=starring_first and starring_cond is not None,
            is_starring=_is_starring,
        )
        total = len(all_movies)
        starring_total = sum(1 for m in all_movies if _is_starring(m))
        offset = (page - 1) * page_size
        movies = all_movies[offset:offset + page_size]

        movie_items = []
        for m in movies:
            movie_items.append(ActorMovieResponse(
                id=m.id, code=m.code, title=m.title,
                release_date=str(m.release_date) if getattr(m, "release_date", None) else None,
                cover_url=getattr(m, "cover_url", None),
                module_type=module,
                is_starring=_is_starring(m),
                **_movie_badge_flags(m),
            ))

        total = int(total or 0)
        return {
            "actor_id": actor_id,
            "actor_name": actor.name,
            "merged_from": merged_from_names(actor),
            "total": total,
            "ltx_total": int(ltx_total or 0),
            "ltx_only": bool(ltx_only),
            "starring_total": int(starring_total),
            "co_star_total": total - int(starring_total),
            "items": movie_items,
        }


@router.get("/{actor_id}/timeline")
async def get_actor_timeline(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员作品时间线（v3.4 新增）"""
    actor_cls = get_module_model(module, "actor")
    movie_cls = get_module_model(module, "movie")
    MovieActor = _get_mod_cls(module, "MovieActor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 扫描器将演员名以逗号分隔存于 movie.actor 字段，并不维护
        # MovieActor 关联表（关联表始终为空），故不能用 join 关联表查询，
        # 改用 actor 字段的模糊匹配 + alias 全部变体（合并后的作品算在一起）。
        query = (
            select(movie_cls)
            .where(actor_movie_condition_for(movie_cls, actor))
            .order_by(movie_cls.release_date.asc())
        )
        result = await sess.execute(query)
        # 同番号多版本只算一次，避免时间线年份统计重复
        movies = dedupe_movies_by_code(result.scalars().all())

        year_map = defaultdict(list)
        unknown_year_movies = []
        for m in movies:
            year = None
            if m.release_date:
                try:
                    year = int(str(m.release_date)[:4])
                except (ValueError, TypeError):
                    pass
            if year:
                year_map[year].append(m)
            else:
                unknown_year_movies.append(m)

        years_sorted = sorted(year_map.keys())
        years_data = [{"year": y, "count": len(year_map[y])} for y in years_sorted]
        details = []
        for y in years_sorted:
            ms = year_map[y]
            details.append({
                "year": y,
                "count": len(ms),
                "movies": [
                    ActorMovieResponse(
                        id=m.id, code=m.code, title=m.title,
                        release_date=m.release_date, cover_url=m.cover_url,
                        module_type=module,
                        **_movie_badge_flags(m),
                    )
                    for m in ms
                ],
            })

        unknown_data = {
            "year": None,
            "count": len(unknown_year_movies),
            "movies": [
                ActorMovieResponse(
                    id=m.id, code=m.code, title=m.title,
                    release_date=m.release_date, cover_url=m.cover_url,
                    module_type=module,
                    **_movie_badge_flags(m),
                )
                for m in unknown_year_movies
            ],
        } if unknown_year_movies else None

        debut_year = actor.debut_year or (years_sorted[0] if years_sorted else None)

        return {
            "actor_id": actor_id,
            "actor_name": actor.name,
            "total": len(movies),
            "years": years_data,
            "details": details,
            "unknown": unknown_data,
            "year_range": [years_sorted[0], years_sorted[-1]] if years_sorted else [None, None],
            "debut_year": debut_year,
        }


# ===== 演员标签管理（v3.4 新增）=====

@router.get("/{actor_id}/tags", response_model=list[ActorTagResponse])
async def list_actor_tags(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员的所有标签"""
    actor_cls = get_module_model(module, "actor")
    ActorTag = _get_mod_cls(module, "ActorTag")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        result = await sess.execute(
            select(ActorTag).where(ActorTag.actor_id == actor_id).order_by(ActorTag.created_at.desc())
        )
        tags = result.scalars().all()
        return [ActorTagResponse(id=t.id, actor_id=t.actor_id, name=t.name, color=t.color, is_user=t.is_user) for t in tags]


@router.post("/{actor_id}/tags", response_model=ActorTagResponse)
async def add_actor_tag(
    actor_id: int,
    body: ActorTagCreateRequest,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """为演员添加标签"""
    actor_cls = get_module_model(module, "actor")
    ActorTag = _get_mod_cls(module, "ActorTag")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="标签名不能为空")
        if len(name) > 50:
            raise HTTPException(status_code=400, detail="标签名过长（最多 50 字符）")

        existing = await sess.execute(
            select(ActorTag).where(ActorTag.actor_id == actor_id, ActorTag.name == name)
        )
        if existing.scalars().first():
            raise HTTPException(status_code=409, detail="标签已存在")

        tag = ActorTag(
            actor_id=actor_id,
            name=name,
            color=body.color,
            is_user=True,
        )
        sess.add(tag)
        await sess.commit()
        await sess.refresh(tag)
        return ActorTagResponse(id=tag.id, actor_id=tag.actor_id, name=tag.name, color=tag.color, is_user=tag.is_user)


@router.delete("/{actor_id}/tags/{tag_id}")
async def delete_actor_tag(
    actor_id: int,
    tag_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """删除演员标签"""
    ActorTag = _get_mod_cls(module, "ActorTag")

    sess = await get_module_session(module)
    async with sess:
        tag = await sess.get(ActorTag, tag_id)
        if not tag or tag.actor_id != actor_id:
            raise HTTPException(status_code=404, detail="标签不存在")

        await sess.delete(tag)
        await sess.commit()
        return {"status": "ok", "message": "标签已删除"}


@router.get("/tags/popular")
async def list_popular_tags(
    limit: int = Query(50, ge=1, le=200),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取热门演员标签（用于标签输入建议）"""
    ActorTag = _get_mod_cls(module, "ActorTag")

    sess = await get_module_session(module)
    async with sess:
        result = await sess.execute(
            select(ActorTag.name, func.count(ActorTag.id).label("usage_count"))
            .group_by(ActorTag.name)
            .order_by(func.count(ActorTag.id).desc())
            .limit(limit)
        )
        rows = result.fetchall()
        return {"items": [{"name": r[0], "usage_count": r[1]} for r in rows]}


@router.patch("/{actor_id}")
async def update_actor(
    actor_id: int,
    body: dict = Body(...),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """更新演员信息"""
    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        updatable_fields = [
            "name", "name_jp", "name_en", "alias", "avatar_url", "birth_date", "age",
            "height", "bust", "waist", "hip", "cup", "birthplace", "hobby", "intro",
            "zodiac", "debut_year",
        ]
        for field in updatable_fields:
            if field in body and body[field] is not None:
                setattr(actor, field, body[field])

        if "social_links" in body and body["social_links"] is not None:
            sl = body["social_links"]
            actor.social_links = json.dumps(sl, ensure_ascii=False) if isinstance(sl, dict) else sl

        await sess.commit()
        await sess.refresh(actor)
        _cache.invalidate("actors:")
        actor_resp = _build_actor_response(actor)

        return {"status": "ok", "actor": actor_resp}


# ===== 头像管理 =====

AVATAR_DIR_NAME = "avatars"


def _get_avatar_dir(module: str = None) -> Path:
    """获取头像存储目录(可按模块隔离: avatars/{module})"""
    manager = get_config_manager()
    base = manager.computed.data_dir / AVATAR_DIR_NAME
    if module:
        return base / module
    return base


def _get_avatar_path(actor_id: int, module: str = "jav") -> Path:
    """获取演员头像文件路径(绝对, 不依赖 server 启动目录, 按模块隔离)"""
    return _get_avatar_dir(module).resolve() / f"actor_{actor_id}.jpg"


@router.post("/{actor_id}/avatar")
async def upload_actor_avatar(
    actor_id: int,
    file: UploadFile = File(...),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """上传并裁剪演员头像"""
    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

    allowed_types = {"image/jpeg", "image/png", "image/webp"}
    if file.content_type not in allowed_types:
        raise HTTPException(status_code=400, detail="仅支持 JPG/PNG/WebP 格式的图片")

    avatar_dir = _get_avatar_dir(module)
    avatar_dir.mkdir(parents=True, exist_ok=True)

    ext = file.filename.rsplit(".", 1)[-1] if file.filename else "jpg"
    temp_path = avatar_dir / f"actor_{actor_id}_temp.{ext}"
    try:
        content = await file.read()
        with open(temp_path, "wb") as f:
            f.write(content)

        from app.utils.face_crop import get_face_cropper
        output_path = _get_avatar_path(actor_id, module)
        cropper = get_face_cropper()
        result = cropper.crop_face(str(temp_path), str(output_path))

        async with sess:
            actor_to_update = await sess.get(actor_cls, actor_id)
            if result:
                actor_to_update.avatar_url = str(output_path)
                await sess.commit()
                _cache.invalidate("actors:")
                return {
                    "status": "ok",
                    "message": "头像上传并裁剪成功",
                    "avatar_path": str(output_path),
                }
            else:
                # 2026-11-06：网盘/SMB 上 copystat 可能返回 EPERM，
                # copy2 会在内容已拷好后仍抛错 ⇒ 头像上传被误判失败。
                from app.utils.file_ops import copy_file_resilient
                copy_file_resilient(temp_path, output_path)
                actor_to_update.avatar_url = str(output_path)
                await sess.commit()
                _cache.invalidate("actors:")
                return {
                    "status": "ok",
                    "message": "头像已上传（人脸检测未找到面部，使用原图）",
                    "avatar_path": str(output_path),
                }

    except Exception as e:
        logger.error(f"头像上传失败: {e}")
        raise HTTPException(status_code=500, detail=f"头像上传失败: {str(e)}")
    finally:
        if temp_path.exists():
            temp_path.unlink()


@router.get("/{actor_id}/avatar/file")
async def get_actor_avatar_file(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取演员头像文件"""
    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

    # 1. 优先: DATA/avatars/{module}/actor_{id}.jpg（按模块隔离）
    avatar_path = _get_avatar_path(actor_id, module)
    if avatar_path.exists() and avatar_path.is_file():
        return FileResponse(str(avatar_path), media_type="image/jpeg")

    # 1.1 严格按模块隔离: 仅读取 DATA/avatars/{module}/actor_{id}.jpg，不回退全局

    # 2. 数据库 avatar_url 字段
    if actor.avatar_url:
        url = actor.avatar_url.strip()
        is_api_path = url.startswith("/api/") or url.startswith("api/")
        is_http = url.startswith("http://") or url.startswith("https://")
        if not is_api_path and not is_http:
            try:
                p = Path(url)
                if p.exists() and p.is_file():
                    media_type = _get_image_media_type(p)
                    return FileResponse(str(p), media_type=media_type)
            except (OSError, ValueError):
                pass

    # 3. Gfriends 本地资料库实时查找
    try:
        from app.services.gfriends_importer import find_local_avatar
        local_path = find_local_avatar(actor.name, getattr(actor, "name_jp", None))
        if local_path and local_path.exists() and local_path.is_file():
            media_type = _get_image_media_type(local_path)
            return FileResponse(str(local_path), media_type=media_type)
    except Exception:
        pass

    # 4) 搜索各模块 media_dirs
    if actor.name:
        try:
            from app.config.manager import get_config
            from app.utils.media_helpers import collect_media_dirs, scan_media_dirs_for_avatar
            cfg = get_config()
            media_dirs = collect_media_dirs(cfg)
            avatar_path = scan_media_dirs_for_avatar(media_dirs, actor.name, getattr(actor, "name_jp", None))
            if avatar_path:
                media_type = _get_image_media_type(Path(avatar_path))
                return FileResponse(avatar_path, media_type=media_type)
        except Exception:
            pass

    raise HTTPException(status_code=404, detail="头像不存在")


def _get_image_media_type(path) -> str:
    """根据文件扩展名返回 media type"""
    suffix = Path(path).suffix.lower()
    if suffix == '.png':
        return "image/png"
    elif suffix == '.webp':
        return "image/webp"
    elif suffix == '.gif':
        return "image/gif"
    return "image/jpeg"


@router.delete("/{actor_id}/avatar")
async def delete_actor_avatar(
    actor_id: int,
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """删除演员头像"""
    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        actor = await sess.get(actor_cls, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        avatar_path = _get_avatar_path(actor_id, module)
        if avatar_path.exists():
            avatar_path.unlink()
        # 同时清理 jav 历史全局头像
        if module == "jav":
            legacy_path = _get_avatar_dir() / f"actor_{actor_id}.jpg"
            if legacy_path.exists():
                legacy_path.unlink()

        actor.avatar_url = None
        await sess.commit()
        _cache.invalidate("actors:")

        return {"status": "ok", "message": "头像已删除"}


# ===== 批量演员资料刮削 =====

@router.post("/scrape-profiles/batch")
async def batch_scrape_actor_profiles(
    background_tasks: BackgroundTasks,
    body: BatchActorProfileScrapeRequest = Body(...),
    module: str = Query("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub"),
):
    """批量刮削演员资料（后台任务，立即返回）

    注意: 100 人 × 多来源串行刮削耗时数十分钟，必须后台执行；
    同步执行会导致前端 axios 超时断连，uvicorn 取消 handler 后批次中途被掐断。
    """
    from app.scraper.actor_profile_scrapers import get_actor_profile_scraper, ActorProfile
    from app.utils.actor_tag_sync import sync_auto_actor_tags
    from app.utils.http_client import AsyncHttpClient

    actor_cls = get_module_model(module, "actor")

    sess = await get_module_session(module)
    async with sess:
        if body.actor_ids:
            query = select(actor_cls).where(actor_cls.id.in_(body.actor_ids))
        else:
            query = (
                select(actor_cls)
                .where(
                    func.coalesce(actor_cls.movie_count, 0) >= body.min_movies,
                    actor_cls.name != "佚名",
                    actor_cls.name.isnot(None),
                    actor_cls.name != "",
                )
                .order_by(func.coalesce(actor_cls.movie_count, 0).desc())
            )
            # 跳过资料已完整（核心资料字段均有值）的演员，避免已刮削成功的重复占用名额。
            # 注意: 不含 intro/name_jp —— AV联盟等主要来源不提供这两个字段，若计入则几乎所有
            # 演员都"缺资料"，导致每次都重复刮削同一批人。以来源可回填的核心字段为准。
            missing_cols = []
            for _f in ("birth_date", "height", "bust", "waist", "hip", "cup", "avatar_url"):
                if hasattr(actor_cls, _f):
                    missing_cols.append(func.coalesce(getattr(actor_cls, _f), "") == "")
            if missing_cols and not body.overwrite:
                query = query.where(or_(*missing_cols))
            # 🔴 2026-12-04：多取 10 倍窗口，交给台账过滤冷却中的演员后再截断。
            # 原来直接 limit(N)：候选池里「怎么抓都补不齐」的人（AV联盟无条目）
            # 永远排最前，导致每轮都是同一批 50 人、新演员一个轮不到。
            query = query.limit(max(body.limit * 10, 200))

        result = await sess.execute(query)
        actors_data = result.fetchall()

        if not body.actor_ids and actors_data:
            from app.services.actor_scrape_ledger import is_cooling, last_attempt

            if body.ignore_cooldown:
                # 忽略冷却：保持候选查询的「作品数降序」顺序不动。
                # 🔴 2026-12-07：之前这里按 last_attempt 升序，结果挑中的全是
                #    从没抓过的冷门演员（没维基条目、JavBus 也没写身高）⇒ 45 分钟零增量。
                #    重抓的意义在于「名人补数据源」，必须按作品数从高到低来。
                logger.info(f"[{module}] 忽略台账冷却，按作品数降序重抓 {min(len(actors_data), body.limit)} 人")
            else:
                ready = [r for r in actors_data if not is_cooling(module, r[0].id)]
                # 从未抓过（0）排最前，其次按上次抓取时间升序 —— 保证轮转
                ready.sort(key=lambda r: last_attempt(module, r[0].id))
                skipped = len(actors_data) - len(ready)
                if skipped:
                    logger.info(f"[{module}] 台账跳过冷却中的演员 {skipped} 人")
                actors_data = ready
            actors_data = actors_data[: body.limit]

    total = len(actors_data)
    job_id = f"profile_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

    if total == 0:
        return {"status": "started", "job_id": job_id, "total": 0, "message": "没有需要刮削的演员"}

    scraper = get_actor_profile_scraper()

    async def _run_batch():
        logger.info(f"[{module}] 批量演员资料刮削启动: {total} 人, job={job_id}")
        success = 0
        failed = 0
        results = []

        for row in actors_data:
            row_actor = row[0]
            movie_cnt = getattr(row_actor, "movie_count", 0) or 0

            result_item = {
                "actor_id": row_actor.id,
                "name": row_actor.name,
                "movie_count": movie_cnt,
                "status": "pending",
                "scraped_fields": {},
                "avatar_updated": False,
            }

            try:
                profile = await scraper.get_profile(
                    name=row_actor.name,
                    name_jp=getattr(row_actor, "name_jp", None),
                    preferred_sources=body.sources,
                    strict_sources=body.strict_sources,
                )

                if profile and profile.name:
                    scraped_fields = {}

                    field_mapping = {
                        "birth_date": "birth_date",
                        "age": "age",
                        "height": "height",
                        "bust": "bust",
                        "waist": "waist",
                        "hip": "hip",
                        "cup": "cup",
                        "birthplace": "birthplace",
                        "name_jp": "name_jp",
                        "alias": "alias",
                        "hobby": "hobby",
                        "intro": "intro",
                        "zodiac": "zodiac",
                        "debut_year": "debut_year",
                    }

                    # 注意: 上方查询块退出时 `async with sess` 会 close 掉 session,
                    # 旧 actor 对象已 detached, 修改/提交无效。必须在同一事务块内
                    # 重新加载演员后再 setattr 并 commit。
                    async with sess:
                        actor = await sess.get(actor_cls, row_actor.id)
                        if actor is None:
                            failed += 1
                            result_item["status"] = "not_found"
                            results.append(result_item)
                            await asyncio.sleep(0.5)
                            continue

                        for profile_field, actor_field in field_mapping.items():
                            if hasattr(profile, profile_field):
                                value = getattr(profile, profile_field)
                                if value and hasattr(actor, actor_field):
                                    current_value = getattr(actor, actor_field)
                                    allow_overwrite = (
                                        body.overwrite and actor_field in OVERWRITE_PROFILE_FIELDS
                                    )
                                    if allow_overwrite or not current_value or current_value == "":
                                        setattr(actor, actor_field, value)
                                        scraped_fields[actor_field] = value

                        if profile.social_links and not getattr(actor, "social_links", None):
                            actor.social_links = json.dumps(profile.social_links, ensure_ascii=False)
                            scraped_fields["social_links"] = profile.social_links

                        if body.include_avatar and profile.avatar_url and not getattr(actor, "avatar_url", None):
                            try:
                                avatar_path = await _download_actor_avatar(
                                    actor.id, profile.avatar_url, actor.name, module
                                )
                                if avatar_path:
                                    actor.avatar_url = str(avatar_path)
                                    scraped_fields["avatar_url"] = str(avatar_path)
                                    result_item["avatar_updated"] = True
                            except Exception as e:
                                # 头像下载失败不影响资料字段提交
                                logger.warning(f"演员 {actor.name} 头像下载失败(忽略): {e}")

                        # 荣誉/风格标签落库（v3.5）：AV联盟 タグ + Wiki 受賞歴，is_user=False 区分手动标签
                        if getattr(profile, "tags", None):
                            try:
                                ActorTag = get_module_model(module, "actor_tag")
                                new_tags = await sync_auto_actor_tags(sess, ActorTag, actor.id, profile.tags)
                                if new_tags:
                                    scraped_fields["tags"] = new_tags
                            except Exception as e:
                                logger.warning(f"演员 {actor.name} 自动标签写入失败(忽略): {e}")

                        if scraped_fields:
                            await sess.commit()
                            success += 1
                            result_item["status"] = "success"
                            result_item["scraped_fields"] = scraped_fields
                            result_item["source"] = profile.source
                        else:
                            failed += 1
                            result_item["status"] = "no_update"
                else:
                    failed += 1
                    result_item["status"] = "not_found"

            except Exception as e:
                logger.error(f"刮削演员 {row_actor.name} 失败: {e}")
                failed += 1
                result_item["status"] = "error"
                result_item["error"] = str(e)

            results.append(result_item)
            # 台账：本轮抓过就进冷却期，避免下轮又从头抓同一批人。
            #   success/no_update → 按配置（新增字段 30 天 / 零新增 90 天）
            #   not_found        → 7 天（源站哪天补了条目还能再试）
            #   error            → 不记（网络/限速抖动，下轮应当重试）
            try:
                from app.services.actor_scrape_ledger import mark as _ledger_mark

                _st = result_item.get("status")
                if _st in ("success", "no_update"):
                    _ledger_mark(module, row_actor.id, len(result_item.get("scraped_fields") or {}))
                elif _st == "not_found":
                    # 🔴 2026-12-04：若 avleague 正处于被封/熔断状态，这个 not_found 是
                    #    我方原因（源头不可用），不能记 7 天冷却 —— 否则一次 IP 封禁
                    #    会把整批演员冻住一周。
                    from app.scraper.actor_profile_scrapers import SOURCE_BREAKER

                    if not SOURCE_BREAKER.should_skip("avleague"):
                        _ledger_mark(module, row_actor.id, 0, days=7)
            except Exception as _e:
                logger.debug(f"台账记录失败 {row_actor.id}: {_e}")

            # 2026-12-04：每人之间留 2 秒间隔。AV联盟 搜索接口高频即 429（实测连续
            # 17 人后整轮被限速停滞），逐人节流比事后退避代价低得多。
            await asyncio.sleep(2.0)

        logger.info(f"[{module}] 批量演员资料刮削完成: 成功 {success}, 失败 {failed}, job={job_id}")
        _cache.invalidate("actors:")

    background_tasks.add_task(_run_batch)

    return {
        "status": "started",
        "job_id": job_id,
        "total": total,
        "message": f"演员资料批量刮削已启动，共 {total} 人，后台执行中",
    }


async def _download_actor_avatar(
    actor_id: int, url: str, actor_name: str = "", module: str = "jav"
) -> Optional[Path]:
    """下载演员头像到本地(按模块隔离: avatars/{module}/actor_{id}.jpg)。

    与原有头像刮削链(actor_avatar.py 的 _download_avatar)保持一致:
    同样先存 _raw.jpg 再做人脸裁剪, 裁剪失败用原图, 保存到同一路径。
    """
    from app.config.manager import get_config_manager
    from app.utils.http_client import AsyncHttpClient

    manager = get_config_manager()
    avatar_dir = manager.computed.data_dir / "avatars"
    if module:
        avatar_dir = avatar_dir / module
    avatar_dir.mkdir(parents=True, exist_ok=True)

    raw_path = avatar_dir / f"actor_{actor_id}_raw.jpg"
    output_path = (avatar_dir / f"actor_{actor_id}.jpg").resolve()

    async with AsyncHttpClient(timeout=30) as client:
        try:
            # 提取域名用于 Referer
            match = re.match(r'https?://([^/]+)', url)
            referer_domain = f"https://{match.group(1)}" if match else "https://www.dmm.co.jp"

            headers = {
                "Referer": f"{referer_domain}/",
                "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }

            logger.info(f"下载头像 {actor_id} ({actor_name}): {url}")
            content = await client.get_bytes(url, headers=headers)
            if content and len(content) > 500:
                # 保存原始图片
                with open(raw_path, "wb") as f:
                    f.write(content)
                logger.debug(f"原始头像已保存: {raw_path} ({len(content)} bytes)")

                # 尝试人脸裁剪(与原有头像刮削链一致)
                cropped = False
                try:
                    from app.utils.face_crop import FaceCropper, AVATAR_SIZE
                    cropper = FaceCropper()
                    result = cropper.crop_face(
                        str(raw_path), str(output_path), target_size=AVATAR_SIZE
                    )
                    if result:
                        logger.info(f"人脸裁剪完成: {output_path}")
                        cropped = True
                        # 裁剪成功后清理原图
                        if raw_path.exists():
                            raw_path.unlink()
                except Exception as e:
                    logger.debug(f"人脸裁剪失败，使用原图: {e}")

                if not cropped:
                    # 不使用裁剪，直接使用原图作为头像
                    raw_path.rename(output_path)
                    logger.info(f"头像下载成功（无裁剪）: {output_path} ({len(content)} bytes)")

                return output_path
            else:
                logger.warning(f"头像太小或为占位图: {url} ({len(content) if content else 0} bytes)")
                return None
        except Exception as e:
            logger.error(f"下载头像失败 {url}: {e}")
            return None


# ===== 演员资料抓取 =====

_JAVDB_LABEL_MAP = {
    "出生日期": "birth_date",
    "出生年月日": "birth_date",
    "年龄": "age",
    "身高": "height",
    "罩杯": "cup",
    "胸围": "bust",
    "腰围": "waist",
    "臀围": "hip",
    "三围": "measurements",
    "出生地": "birthplace",
    "出身地": "birthplace",
    "日文名": "name_jp",
    "日语名称": "name_jp",
}


def _get_javdb_cookie_headers() -> Optional[dict]:
    """从配置获取 JavDB Cookie headers"""
    try:
        from app.config.manager import get_config, get_config_manager
        cfg = get_config()
        if hasattr(cfg, "crawler") and cfg.crawler.javdb_cookie:
            return {"cookie": cfg.crawler.javdb_cookie, "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        mgr = get_config_manager()
        if mgr.config.javdb:
            return {"cookie": mgr.config.javdb, "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    except Exception:
        pass
    return None


def _parse_int(text: str) -> Optional[int]:
    """安全解析数字"""
    if not text:
        return None
    text = text.strip()
    match = re.search(r"\d+", text)
    if match:
        return int(match.group())
    return None


def _parse_cup(text: str) -> Optional[str]:
    """解析罩杯"""
    if not text:
        return None
    text = text.strip().upper()
    match = re.search(r"([A-Z])", text)
    if match:
        return match.group(1)
    return None


def _parse_birth_date(text: str) -> Optional[str]:
    """解析出生日期"""
    if not text:
        return None
    text = text.strip()
    match = re.search(r"(\d{4})[-/\年.](\d{1,2})[-/\月.](\d{1,2})", text)
    if match:
        y, m, d = match.groups()
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    return None


async def _scrape_javdb_actor_profile(actor) -> dict:
    """从 JavDB 抓取演员资料"""
    from parsel import Selector
    from app.utils.http_client import AsyncHttpClient

    result: dict = {}
    cookie_headers = _get_javdb_cookie_headers() or {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    async with AsyncHttpClient(timeout=20) as client:
        search_name = getattr(actor, "name_jp", None) or actor.name
        search_url = f"https://javdb.com/search?q={search_name}&f=actor"
        logger.info(f"搜索 JavDB 演员: {search_name}")

        try:
            search_html = await client.get_text(search_url, headers=cookie_headers)
        except Exception as e:
            logger.error(f"JavDB 搜索失败: {e}")
            return result

        sel = Selector(search_html)

        actor_links = []
        for link in sel.xpath('//a[contains(@href, "/actors/")]/@href').getall():
            parts = link.strip("/").split("/")
            if len(parts) >= 3 and parts[0] == "actors" and parts[1] not in ["censored", "uncensored"]:
                actor_links.append(link)

        if not actor_links:
            actor_links = []
            for link in sel.css('a[href*="/actors/"]::attr(href)').getall():
                parts = link.strip("/").split("/")
                if len(parts) >= 3 and parts[0] == "actors" and parts[1] not in ["censored", "uncensored"]:
                    actor_links.append(link)

        if not actor_links:
            logger.info(f"未找到 JavDB 演员页面: {search_name}")
            return result

        actor_path = actor_links[0]
        actor_url = f"https://javdb.com{actor_path}"
        logger.info(f"访问演员页面: {actor_url}")

        try:
            profile_html = await client.get_text(actor_url, headers=cookie_headers)
        except Exception as e:
            logger.error(f"获取演员详情页失败: {e}")
            return result

        profile_sel = Selector(profile_html)

        page_title = profile_sel.css("title::text").get()
        if page_title:
            title_part = page_title.split("|")[0].strip()
            if title_part and not getattr(actor, "name_jp", None):
                result["name_jp"] = title_part

        label_value_pairs: list[tuple[str, str]] = []

        blocks = profile_sel.xpath('//*[contains(@class, "panel-block") or contains(@class, "info") or contains(@class, "item")]')
        for block in blocks:
            texts = block.xpath('.//text()').getall()
            joined = " ".join(t.strip() for t in texts if t.strip())
            for label in _JAVDB_LABEL_MAP:
                if label in joined:
                    idx = joined.find(label)
                    rest = joined[idx + len(label):]
                    rest = rest.replace(":", "").replace("：", "").strip()
                    next_label_pos = len(rest)
                    for other_label in _JAVDB_LABEL_MAP:
                        if other_label == label:
                            continue
                        pos = rest.find(other_label)
                        if pos > 0 and pos < next_label_pos:
                            next_label_pos = pos
                    value = rest[:next_label_pos].strip()
                    if value and len(value) < 50:
                        label_value_pairs.append((label, value))

        rows = profile_sel.xpath('//tr')
        for row in rows:
            th = row.xpath('.//th//text()').get()
            td = row.xpath('.//td//text()').get()
            if th and td:
                th_text = th.strip()
                td_text = td.strip()
                for label in _JAVDB_LABEL_MAP:
                    if label in th_text:
                        label_value_pairs.append((label, td_text))

        all_text_lines = profile_html.split("\n")
        for line in all_text_lines:
            line = line.strip()
            if not line or "<" in line or ">" in line:
                continue
            for label in _JAVDB_LABEL_MAP:
                if label in line and len(line) < 100:
                    idx = line.find(label)
                    rest = line[idx + len(label):]
                    rest = rest.replace(":", "").replace("：", "").strip()
                    if rest and len(rest) < 50 and rest != "-":
                        label_value_pairs.append((label, rest))

        seen_labels: set[str] = set()
        for label, value in label_value_pairs:
            if label in seen_labels:
                continue
            seen_labels.add(label)

            field = _JAVDB_LABEL_MAP[label]
            if field == "birth_date":
                parsed = _parse_birth_date(value)
                if parsed:
                    result["birth_date"] = parsed
            elif field == "age":
                parsed = _parse_int(value)
                if parsed:
                    result["age"] = parsed
            elif field == "height":
                parsed = _parse_int(value)
                if parsed:
                    result["height"] = parsed
            elif field == "bust":
                parsed = _parse_int(value)
                if parsed:
                    result["bust"] = parsed
            elif field == "waist":
                parsed = _parse_int(value)
                if parsed:
                    result["waist"] = parsed
            elif field == "hip":
                parsed = _parse_int(value)
                if parsed:
                    result["hip"] = parsed
            elif field == "cup":
                parsed = _parse_cup(value)
                if parsed:
                    result["cup"] = parsed
            elif field == "measurements":
                nums = re.findall(r"\d+", value)
                if len(nums) >= 3:
                    result["bust"] = int(nums[0])
                    result["waist"] = int(nums[1])
                    result["hip"] = int(nums[2])
            elif field == "birthplace":
                result["birthplace"] = value
            elif field == "name_jp":
                if not getattr(actor, "name_jp", None):
                    result["name_jp"] = value

        logger.info(f"抓取到演员 {actor.name} 资料: {result}")
        return result


# ===== 演员合并（参考 JavBoss MergeJavIdols + studio_merge_service） =====

class ActorMergeRequest(BaseModel):
    canonical_id: int = Body(..., description="目标演员 ID（合并后保留）")
    source_ids: list[int] = Body(..., description="被合并演员 ID 列表")
    module: str = Body("jav", description="模块名：jav/fc2/uncensored/chinese/western/pornhub")


@router.post("/merge")
async def merge_actors_api(req: ActorMergeRequest):
    """合并演员：source 并入 canonical

    - source.name 自动成为 canonical 的别名（其他名称）
    - 所有影片 actor 字段中的 source.name 替换为 canonical.name
    - canonical 无头像时继承 source 头像
    """
    from app.services.actor_merge_service import merge_actors

    result = await merge_actors(req.canonical_id, req.source_ids, req.module)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.get("/merge/search")
async def search_similar_actors_api(
    name: str = Query(..., description="演员名称"),
    threshold: float = Query(0.6, ge=0, le=1),
    module: str = Query("jav", description="模块名"),
):
    """搜索名称相似的演员（推荐合并候选）"""
    from app.services.actor_merge_service import search_similar_actors

    items = await search_similar_actors(name, threshold=threshold, module=module)
    return {"items": items, "total": len(items)}


class ActorAliasUpdateRequest(BaseModel):
    alias: str = Body("", description="其他名称，逗号分隔")
    module: str = Body("jav", description="模块名")


@router.put("/{actor_id}/alias")
async def update_actor_alias(actor_id: int, req: ActorAliasUpdateRequest):
    """编辑演员其他名称（alias 字段，逗号分隔）"""
    session = await get_module_session(req.module)
    ActorModel = get_module_model(req.module, "actor")
    try:
        actor = await session.get(ActorModel, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        actor.alias = req.alias.strip()
        await session.commit()
        return {"status": "ok", "id": actor_id, "name": actor.name, "alias": actor.alias}
    finally:
        await session.close()


@router.post("/{actor_id}/fetch-javdb-aliases")
async def fetch_javdb_aliases_api(
    actor_id: int,
    module: str = Query("jav", description="模块名"),
):
    """从 JAVDB 抓取演员的其他名称（需有效 javdb cookie，CF 拦截则返回提示）"""
    session = await get_module_session(module)
    ActorModel = get_module_model(module, "actor")
    try:
        actor = await session.get(ActorModel, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        name = actor.name
    finally:
        await session.close()

    if not name:
        raise HTTPException(status_code=400, detail="演员名称为空")

    from app.utils.cookie_manager import get_cookie_headers
    from app.utils.http_client import AsyncHttpClient

    cookie_headers = get_cookie_headers("javdb")
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if cookie_headers:
        headers["cookie"] = cookie_headers.get("cookie", "")

    import urllib.parse
    aliases: list[str] = []
    async with AsyncHttpClient(timeout=20) as client:
        # 1) 搜索演员
        search_url = f"https://javdb.com/search?q={urllib.parse.quote(name)}&f=actress"
        html_text = await client.get_text(search_url, headers=headers)
        if not html_text:
            return {"status": "error", "message": "JAVDB 请求失败（网络/被拦截）", "aliases": []}
        low = html_text.lower()
        if "<title>just a moment" in low or "<title>attention required" in low:
            return {"status": "error", "message": "JAVDB 触发 Cloudflare 挑战，请更新 javdb cookie 后重试", "aliases": []}

        from lxml import etree
        try:
            html = etree.fromstring(html_text, etree.HTMLParser())
        except Exception:
            return {"status": "error", "message": "JAVDB 响应解析失败", "aliases": []}

        # 2) 取演员详情页 URL（搜索结果的演员卡片）
        detail_hrefs = html.xpath("//a[contains(@href, '/actresses/')]/@href")
        if not detail_hrefs:
            return {"status": "error", "message": f"JAVDB 未找到演员「{name}」", "aliases": []}
        detail_url = detail_hrefs[0]
        if detail_url.startswith("/"):
            detail_url = "https://javdb.com" + detail_url

        # 3) 详情页提取"其他名称"（JAVDB 演员页的 other names 区域）
        detail_text = await client.get_text(detail_url, headers=headers)
        if detail_text:
            try:
                dhtml = etree.fromstring(detail_text, etree.HTMLParser())
                # JAVDB 其他名称：常见结构 <div class="other-names"> 或 "其他名称" 行
                for node in dhtml.xpath("//*[contains(@class,'other') or contains(@class,'alias')]//text()"):
                    t = node.strip()
                    if t and len(t) < 200 and not t.startswith(("http", "//", "javascript")):
                        aliases.append(t)
                if not aliases:
                    # 兜底：抓全页所有超短文本行
                    for node in dhtml.xpath("//td//text() | //div[contains(@class,'name')]//text()"):
                        t = node.strip()
                        if t and len(t) < 100 and t != name:
                            aliases.append(t)
            except Exception:
                pass

    aliases = list(dict.fromkeys(a for a in aliases if a))
    return {"status": "ok" if aliases else "empty", "actor_id": actor_id, "name": name, "aliases": aliases[:20]}


# ===== JavDB 改名演员自动合并 =====

class JavDBMergeScanRequest(BaseModel):
    module: str = Body("jav", description="模块名")
    max_pages: int = Body(100, ge=1, le=300, description="抓取 JavDB 演员目录页数（每页50人）")
    proxy: str | None = Body(None, description="代理地址（本地测试用，服务器留空走内置代理）")


@router.post("/javdb-merge/scan")
async def javdb_merge_scan_api(req: JavDBMergeScanRequest):
    """扫描改名演员合并候选

    抓取 JavDB 有码演员目录（title 属性含全部历史名称），
    与本地演员库匹配：同一 JavDB 组命中 >=2 个本地演员 → 合并候选。
    """
    from app.services.javdb_actor_merge import scan_merge_candidates

    result = await scan_merge_candidates(
        module=req.module, max_pages=req.max_pages, proxy=req.proxy
    )
    if "error" in result:
        raise HTTPException(status_code=502, detail=result["error"])
    return result


class JavDBMergeApplyRequest(BaseModel):
    module: str = Body("jav", description="模块名")
    selections: list[dict] = Body(..., description="选中的候选：{canonical_id, source_ids[]}")


@router.post("/javdb-merge/apply")
async def javdb_merge_apply_api(req: JavDBMergeApplyRequest):
    """批量应用选中的合并候选（source 并入 canonical）

    自动保护：已被合并（作为 source 被并入）或已作为 canonical 保留的演员，
    不会再次出现在后续合并中，避免交叉合并冲突。
    """
    from app.services.actor_merge_service import merge_actors

    results = []
    used: set[int] = set()  # 已参与合并的演员 id（canonical + source）
    for sel in req.selections:
        canonical_id = int(sel.get("canonical_id") or 0)
        source_ids = [int(s) for s in (sel.get("source_ids") or [])]
        if canonical_id <= 0 or not source_ids:
            continue
        # 冲突保护：跳过已使用的演员
        if canonical_id in used:
            results.append({"canonical_id": canonical_id, "error": "该演员已参与过合并，跳过"})
            continue
        source_ids = [s for s in source_ids if s not in used]
        if not source_ids:
            results.append({"canonical_id": canonical_id, "error": "其来源演员已参与过合并，跳过"})
            continue
        r = await merge_actors(canonical_id, source_ids, req.module)
        if "error" in r:
            results.append({"canonical_id": canonical_id, "error": r["error"]})
        else:
            used.add(canonical_id)
            used.update(source_ids)
            results.append({
                "canonical_id": canonical_id,
                "canonical_name": r.get("canonical_name"),
                "merged_names": r.get("merged_names"),
                "movies_updated": r.get("movies_updated"),
                "movie_count": r.get("movie_count"),
            })
    return {"applied": len(results), "results": results}


# ===== 演员表清理重建 =====

class ActorCleanupRequest(BaseModel):
    module: str = Body("jav", description="模块名（jav/fc2/uncensored/...）")
    amateur_dirs: list[str] | None = Body(None, description="素人目录覆盖（默认取模块配置）")
    company_names: list[str] | None = Body(None, description="素人映射公司名集合覆盖（默认取模块配置）")


@router.post("/cleanup/preview")
async def actor_cleanup_preview_api(req: ActorCleanupRequest):
    """dry-run 预览：统计将被清理的垃圾/孤儿演员与非素人垃圾名影片，不修改数据"""
    from app.services.actor_rebuild_service import preview_actor_cleanup

    company = set(req.company_names) if req.company_names else None
    result = await preview_actor_cleanup(
        module=req.module,
        amateur_dirs=req.amateur_dirs,
        company_names=company,
    )
    return result


@router.post("/cleanup/rebuild")
async def actor_cleanup_rebuild_api(req: ActorCleanupRequest):
    """实际执行：备份 → 删除垃圾/孤儿演员 → 素人影片 actor 置空 → 非素人影片剔除垃圾名 → 从影片重建演员表"""
    from app.services.actor_rebuild_service import run_actor_cleanup

    company = set(req.company_names) if req.company_names else None
    try:
        result = await run_actor_cleanup(
            module=req.module,
            amateur_dirs=req.amateur_dirs,
            company_names=company,
            backup=True,
        )
    except Exception as e:
        logger.exception("演员表清理重建失败")
        raise HTTPException(status_code=500, detail=f"清理重建失败: {e}")
    return result


# ===== 手动修正演员名称 =====

class ActorFixNameRequest(BaseModel):
    new_name: str = Body(..., description="修正后的演员名")
    alias: str = Body("", description="其他名称（可选，写进 alias 字段）")
    module: str = Body("jav", description="模块名")


@router.post("/{actor_id}/fix-name", response_model=dict)
async def fix_actor_name(actor_id: int, req: ActorFixNameRequest):
    """修正演员名称：
    1. 检查新名称是否已存在（避免重复）
    2. 改名并写 alias
    3. movies.actor 字段中旧ID→新ID（如果改名后合并）
    4. 触发 recalc-movie-count（该演员的作品数重算）
    """
    if not req.new_name or not req.new_name.strip():
        raise HTTPException(status_code=400, detail="新名称不能为空")
    new_name = req.new_name.strip()

    session = await get_module_session(req.module)
    ActorModel = get_module_model(req.module, "actor")
    MovieModel = get_module_model(req.module, "movie")
    try:
        # 1. 获取当前演员
        actor = await session.get(ActorModel, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        old_name = actor.name or ""

        # 2. 检查新名是否已存在（不同id）
        existing = await session.scalar(select(ActorModel).where(ActorModel.name == new_name))
        if existing and existing.id != actor_id:
            # 合并到已存在的同名演员
            dst_id = existing.id
            dst_name = existing.name
            # 2a. 更新 movies.actor 引用：旧id → 新id
            old_ref = "," + str(actor_id) + ","
            new_ref = "," + str(dst_id) + ","
            movies = await session.scalars(select(MovieModel).where(MovieModel.actor.like(f"%{old_ref}%")))
            updated_count = 0
            for m in movies:
                if old_ref in m.actor:
                    m.actor = m.actor.replace(old_ref, new_ref)
                    updated_count += 1
            # 2b. 保留旧 alias
            if req.alias and req.alias.strip():
                cur_alias = existing.alias or ""
                existing.alias = f"{cur_alias},{req.alias.strip()}".strip(",")
            if old_name and old_name != dst_name:
                cur_alias = existing.alias or ""
                existing.alias = f"{cur_alias},{old_name}".strip(",")
            # 2c. 删除当前演员
            await session.delete(actor)
            await session.commit()
            _cache.invalidate("actors:")
            return {
                "status": "merged",
                "merged_into": dst_id,
                "merged_into_name": dst_name,
                "movies_updated": updated_count,
            }
        else:
            # 2d. 直接改名
            old_name_for_alias = old_name
            actor.name = new_name
            if req.alias and req.alias.strip():
                actor.alias = req.alias.strip()
            elif old_name_for_alias and old_name_for_alias != new_name:
                actor.alias = old_name_for_alias
            # 更新 movies.actor 中旧名引用（如果旧名是纯文字而非ID）
            # 注意：movies.actor 存的是逗号分隔的ID串，所以改名不改变ID引用
            await session.commit()
            await session.refresh(actor)
            _cache.invalidate("actors:")
            return {
                "status": "updated",
                "id": actor.id,
                "old_name": old_name_for_alias,
                "new_name": new_name,
                "alias": actor.alias,
            }
    finally:
        await session.close()


class ActorProblemNamesResponse(BaseModel):
    problems: list[dict]
    total: int


@router.get("/problem-names", response_model=ActorProblemNamesResponse)
async def get_problem_names(
    module: str = Query("jav", description="模块名"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """列出刮削器搜不到的问题演员名称，分类：
    - comma: 含逗号的名称（多演员拼接）
    - slash: 含斜杠的名称
    - space: 含空格的日文名
    - too_long: 超长名称(>10字符)
    - has_digit: 含数字/年龄描述
    - short: 名称过短(<2字符)
    - has_paren: 括号包含别名
    """
    session = await get_module_session(module)
    ActorModel = get_module_model(module, "actor")
    try:
        # 按问题类型分类查询
        categories = {
            "comma": select(ActorModel).where(ActorModel.name.like("%,%")),
            "slash": select(ActorModel).where(ActorModel.name.like("%/%")),
            "space": select(ActorModel).where(ActorModel.name.like("% %")).where(ActorModel.name.notlike("%/%")),
            "too_long": select(ActorModel).where(func.length(ActorModel.name) > 10),
            "has_digit": select(ActorModel).where(ActorModel.name.glob("*[0-9]*")),
            "short": select(ActorModel).where(func.length(ActorModel.name) < 2),
            "has_paren": select(ActorModel).where(ActorModel.name.like("%(%")),
        }
        all_problems = []
        seen_ids = set()
        for cat, stmt in categories.items():
            rows = await session.scalars(stmt)
            for r in rows:
                if r.id not in seen_ids:
                    seen_ids.add(r.id)
                    all_problems.append({
                        "id": r.id,
                        "name": r.name,
                        "alias": r.alias,
                        "movie_count": r.movie_count or 0,
                        "problem_type": cat,
                        "problem_desc": {
                            "comma": "含逗号，可能是多演员拼接",
                            "slash": "含斜杠，可能是多演员拼接",
                            "space": "含空格，可能是格式错误",
                            "too_long": "超长名称，可能含描述文字",
                            "has_digit": "含数字，可能含年龄/身份描述",
                            "short": "名称过短，可能是碎片",
                            "has_paren": "含括号，括号内可能是别名",
                        }[cat],
                    })

        total = len(all_problems)
        start = (page - 1) * page_size
        end = start + page_size
        page_data = all_problems[start:end]
        return {"problems": page_data, "total": total}
    finally:
        await session.close()
