"""
媒体管理路由
"""

import asyncio
import importlib
import json
import re
import time
from datetime import datetime
from typing import Optional
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Body, Request, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy import select, func, and_, or_, case, Integer, false, delete as sa_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import logging

from app.db.actor_query import actor_name_condition
from app.db.database import get_session
from app.db.system_models import FavoriteItem, FavoriteGroup
from app.utils.media_helpers import (
    collect_media_dirs, fast_file_exists, search_video_in_media_dirs,
    get_movie_local_dir, get_module_movies_dir,
)
from app.utils.media_helpers import VIDEO_EXTENSIONS as _VIDEO_EXTENSIONS
from app.utils.media_helpers import _is_image_broken
from app.utils.module_helper import get_module_model, get_module_session, MODULE_MODELS

logger = logging.getLogger(__name__)

router = APIRouter()


# ===== 模块辅助 =====

def _get_mod_cls(module: str, cls_name: str):
    """获取模块中的任意模型类（如 MovieActor, Studio, Series, Tag, MovieTag 等）"""
    mod_path, _, _ = MODULE_MODELS[module]
    mod = importlib.import_module(mod_path)
    return getattr(mod, cls_name)


def _get_mod_model(module: str, typ: str = "movie"):
    """获取模块模型类（movie/actor）"""
    return get_module_model(module, typ)


# ===== 轻量级内存缓存（不依赖数据库，纯内存，TTL 过期） =====

class _SimpleCache:
    """简单的 TTL 内存缓存，避免列表查询反复打数据库"""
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
        # 防止缓存无限增长
        if len(self._store) > 500:
            # 删除最旧的 20%
            sorted_keys = sorted(self._store.keys(), key=lambda k: self._store[k][0])
            for k in sorted_keys[:100]:
                del self._store[k]

    def invalidate(self, prefix: str = "") -> None:
        """按前缀清除缓存"""
        if not prefix:
            self._store.clear()
            return
        keys_to_del = [k for k in self._store if k.startswith(prefix)]
        for k in keys_to_del:
            del self._store[k]

_cache = _SimpleCache()


def _parse_sample_images(raw: str | None) -> list[str]:
    """解析 sample_images 字段（JSON 数组或逗号分隔）"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(u) for u in parsed if u]
    except (json.JSONDecodeError, TypeError):
        pass
    # 回退：逗号分隔
    return [u.strip() for u in raw.split(",") if u.strip()]


def _parse_json_list(raw: str | None) -> list[str]:
    """解析 genre/tag 字段（JSON 数组或逗号分隔）为字符串列表"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return [x.strip() for x in raw.split(",") if x.strip()]


class ActorBrief(BaseModel):
    """演员简要信息（用于影片详情中的演员列表）"""
    id: int
    name: str

    class Config:
        from_attributes = True


class TagBrief(BaseModel):
    """标签简要信息（用于影片响应中的标签列表）

    is_user: True=用户标签 / False=抓取标签
    """
    id: int
    name: str
    is_user: bool = False

    class Config:
        from_attributes = True


class MovieResponse(BaseModel):
    """视频响应模型"""
    id: int
    code: str
    title: Optional[str] = None
    original_title: Optional[str] = None
    title_jp: Optional[str] = None
    studio_id: Optional[int] = None
    studio: Optional[str] = None  # 从 Studio 表关联获取
    maker: Optional[str] = None
    series_id: Optional[int] = None
    series: Optional[str] = None  # 从 Series 表关联获取
    director: Optional[str] = None
    release_date: Optional[str] = None
    duration: Optional[int] = None
    rating: Optional[float] = None
    plot: Optional[str] = None
    plot_short: Optional[str] = None
    genre: list[str] = []
    tag: list[str] = []
    cover_url: Optional[str] = None
    poster_url: Optional[str] = None
    thumb_url: Optional[str] = None
    trailer_url: Optional[str] = None
    source: Optional[str] = None
    source_url: Optional[str] = None
    is_uncensored: Optional[bool] = None
    is_hd_uncensored: Optional[bool] = None
    is_mosaic: Optional[bool] = None
    is_chinese: Optional[bool] = None
    is_leak: Optional[bool] = None
    # 2026-11-11：外挂字幕标记（扫描时按同目录 .srt/.ass/.vtt 等判定并落库，目前仅 jav 模块填充）
    has_subtitle: Optional[bool] = None
    file_path: Optional[str] = None
    file_size: Optional[int] = None
    sample_images: list[str] = []
    play_count: int = 0
    last_played_at: Optional[str] = None
    status: str
    actors: list[ActorBrief] = []
    # 从 movie.actor 文本字段解析的完整演员名单（MovieActor 关联表可能为空时的回退，供详情页演员行展示）
    actor_names: list[str] = []
    tags: list[TagBrief] = []  # 从 MovieTag 关联表查询的结构化标签列表
    module_type: Optional[str] = None  # 所属模块类型，前端据此拼出模块专属封面/头像端点

    class Config:
        from_attributes = True


class MovieListResponse(BaseModel):
    """视频列表响应"""
    total: int
    items: list[MovieResponse]


@router.get("", response_model=MovieListResponse)
async def list_movies(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: Optional[str] = None,
    search: Optional[str] = None,
    code_prefix: Optional[str] = Query(None, description="番号前缀精确筛选（详情页点番号前缀用，只匹配该前缀开头的番号）"),
    maker: Optional[str] = None,
    studio: Optional[str] = None,
    series: Optional[str] = None,
    genre: Optional[str] = Query(None, description="类别筛选（详情页点类别标签，匹配 genre JSON 字段）"),
    tag_id: Optional[int] = None,
    tag_ids: Optional[str] = Query(None, description="多个标签ID，逗号分隔，如 '1,2,3'"),
    tag_mode: str = Query("OR", description="标签筛选模式: OR（任一匹配）/ AND（全部匹配）"),
    actor_id: Optional[int] = None,
    actor: Optional[str] = Query(None, description="按演员名过滤（token 边界匹配 actor 字段，如 'Anna' 不误命中 'Anna Cherry7'）"),
    is_chinese: Optional[int] = Query(None, description="1=仅中文（is_chinese=1，仅 jav 等有此列的模型生效）"),
    no_chinese: Optional[int] = Query(None, description="1=仅没中文（is_chinese 为 0 或未判定 NULL）"),
    solo: Optional[int] = Query(None, description="1=仅单人作品（actor 字段非空且不含多演员分隔符）"),
    info_state: Optional[str] = Query(
        None, description="信息全/不全（仅 jav）：complete=信息全 / incomplete=信息不全（NFO+封面+预览图）"
    ),
    is_uncensored: Optional[bool] = Query(None, description="True=仅无码（is_uncensored=1）"),
    is_hd_uncensored: Optional[bool] = Query(
        None, description="True=仅高清无码（-LTX/-C-LTX，仅 jav 模型有此列）"
    ),
    is_favorite: Optional[bool] = Query(None, description="仅收藏: true仅收藏 / false仅非收藏 / null全部"),
    favorite_group_id: Optional[int] = Query(None, description="收藏夹分组ID，配合 is_favorite=true 使用"),
    min_rating: Optional[float] = Query(None, description="评分下限（含）"),
    max_rating: Optional[float] = Query(None, description="评分上限（含）"),
    letter: Optional[str] = Query(None, description="番号首字母过滤（A-Z 或 #，#表示数字开头）"),
    has_subtitle: Optional[int] = Query(None, description="1=仅含外挂字幕（同目录 .srt/.ass/.vtt 等，2026-11-11 新增，仅 jav 模块生效）"),
    subtitle_state: Optional[str] = Query(
        None,
        description="字幕状态（仅 jav 生效）：has=有字幕（外挂或内置）/ none=两者都无 / embedded=仅内置字幕轨",
    ),
    sort: Optional[str] = Query(None, description="排序字段: release_date, duration, play_count, title, file_size, rating, last_played_at, code。前缀-表示降序；code 为番号自然排序（ABC-001 < ABC-002 < ABC-010）"),
    seed: Optional[int] = Query(None, description="随机种子，提供时按种子做可复现随机排序"),
    module: str = Query("jav"),
    sys_session: AsyncSession = Depends(get_session),
):
    """获取视频列表（带内存缓存，60秒 TTL）

    支持多标签 AND/OR 筛选、收藏过滤、评分区间过滤。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    ActorModel = _get_mod_model(module, "actor")
    MovieActor = _get_mod_cls(module, "MovieActor")
    Studio = _get_mod_cls(module, "Studio")
    Series = _get_mod_cls(module, "Series")
    Tag = _get_mod_cls(module, "Tag")
    MovieTag = _get_mod_cls(module, "MovieTag")

    # 解析多标签
    tag_id_list: list[int] = []
    if tag_ids:
        for part in tag_ids.split(","):
            part = part.strip()
            if part.isdigit():
                tag_id_list.append(int(part))
    if tag_id and tag_id not in tag_id_list:
        tag_id_list.append(tag_id)

    tag_mode_upper = (tag_mode or "OR").upper()
    if tag_mode_upper not in ("AND", "OR"):
        tag_mode_upper = "OR"

    # 搜索/排序/随机/多标签/收藏/评分/字母/字幕查询不缓存
    cacheable = (
        not search and not sort and seed is None
        and not tag_id_list and is_favorite is None
        and favorite_group_id is None and min_rating is None and max_rating is None
        and not letter and has_subtitle is None and subtitle_state is None
        and is_chinese is None and no_chinese is None and solo is None
        and not actor and info_state is None
    )
    cache_key = (
        f"movies:list:{module}:{page}:{page_size}:{status}:{maker}:{studio}:{series}:{tag_id}:{actor_id}"
        if cacheable else None
    )
    if cache_key:
        cached = _cache.get(cache_key, ttl=60)
        if cached is not None:
            return cached

    # 构建查询
    query = select(MovieModel)

    if status:
        query = query.where(MovieModel.status == status)

    if search:
        # 番号搜索用前缀匹配（可利用索引），标题搜索用 contains
        query = query.where(
            MovieModel.code.startswith(search) | MovieModel.title.contains(search)
        )

    if code_prefix:
        # 番号前缀精确筛选（详情页点番号前缀：只匹配该前缀开头的番号，不混入标题匹配）
        query = query.where(MovieModel.code.startswith(code_prefix))

    if maker:
        # 2026-08-08 修复: jav 的 maker 列存品牌（如"山と空ショート"），studio 列存完整片商（如"山と空/妄想族"）
        # 详情页显示 maker||studio 并点击跳转——两列都匹配，避免"点了片商却筛不到"
        query = query.where(or_(MovieModel.maker == maker, MovieModel.studio == maker))

    if studio:
        # studio 参数：优先文本字段（多数模块无 studio FK 数据）
        query = query.where(MovieModel.studio == studio)

    if series:
        # 2026-08-08 修复: jav 的 series_id 全为 NULL，无法走 FK join——改用文本字段精确匹配
        query = query.where(MovieModel.series == series)

    if genre:
        # 类别：匹配 genre JSON 字段（jav 存 ["放尿","苗條",...] 字符串）
        query = query.where(MovieModel.genre.contains(genre))

    # 多标签 AND/OR 筛选
    if tag_id_list:
        if tag_mode_upper == "AND":
            # 必须拥有所有指定标签：用 GROUP BY movie_id HAVING COUNT(DISTINCT tag_id) = N
            query = query.join(MovieTag, MovieModel.id == MovieTag.movie_id).where(
                MovieTag.tag_id.in_(tag_id_list)
            ).group_by(MovieModel.id).having(
                func.count(func.distinct(MovieTag.tag_id)) == len(tag_id_list)
            )
        else:
            # OR: 至少匹配一个标签
            query = query.join(MovieTag, MovieModel.id == MovieTag.movie_id).where(
                MovieTag.tag_id.in_(tag_id_list)
            )

    if actor_id:
        query = query.join(MovieActor, MovieModel.id == MovieActor.movie_id).where(MovieActor.actor_id == actor_id)

    # 按演员名过滤（与 /jav/movies 同口径：token 边界匹配，避免子串误命中）
    if actor and hasattr(MovieModel, "actor"):
        query = query.where(actor_name_condition(MovieModel.actor, actor))

    # 中文 / 没中文（与 /jav/movies 同口径：没中文 = is_chinese 为 0 或未判定 NULL）
    if is_chinese and hasattr(MovieModel, "is_chinese"):
        query = query.where(MovieModel.is_chinese == 1)
    if no_chinese and hasattr(MovieModel, "is_chinese"):
        query = query.where(or_(MovieModel.is_chinese == 0, MovieModel.is_chinese.is_(None)))

    # 单人作品（与 /jav/movies 同口径：actor 字段非空且不含多演员分隔符，不依赖恒空的 MovieActor 表）
    if solo and hasattr(MovieModel, "actor"):
        query = query.where(
            MovieModel.actor.isnot(None),
            MovieModel.actor != "",
            ~MovieModel.actor.contains(","),
            ~MovieModel.actor.contains("，"),
            ~MovieModel.actor.contains("、"),
        )

    # 收藏过滤（从 system.db 查收藏的 movie ID，再过滤模块查询）
    if is_favorite is True or favorite_group_id is not None:
        fav_subq = (
            select(FavoriteItem.entity_id)
            .where(FavoriteItem.entity_type == "movie")
        )
        if favorite_group_id is not None:
            fav_subq = fav_subq.where(FavoriteItem.group_id == favorite_group_id)
        fav_result = await sys_session.execute(fav_subq)
        fav_ids = [row[0] for row in fav_result.fetchall()]
        if fav_ids:
            query = query.where(MovieModel.id.in_(fav_ids))
        else:
            # 没有收藏数据，直接返回空
            return MovieListResponse(total=0, items=[])
    elif is_favorite is False:
        fav_result = await sys_session.execute(
            select(FavoriteItem.entity_id).where(FavoriteItem.entity_type == "movie")
        )
        fav_ids = [row[0] for row in fav_result.fetchall()]
        if fav_ids:
            query = query.where(~MovieModel.id.in_(fav_ids))

    # 评分区间
    if min_rating is not None:
        query = query.where(MovieModel.rating >= min_rating)
    if max_rating is not None:
        query = query.where(MovieModel.rating <= max_rating)

    # 首字母过滤
    if letter:
        norm = letter.strip().upper()
        if norm == "#":
            # 数字开头
            first = func.upper(func.substr(MovieModel.code, 1, 1))
            query = query.where(first.between("0", "9"))
        elif len(norm) == 1 and norm.isalpha():
            query = query.where(func.upper(func.substr(MovieModel.code, 1, 1)) == norm)

    # 无码 / 高清无码（-LTX/-C-LTX）筛选 —— 仅模型有该列时生效（jav 有，其它模块无）
    if is_uncensored and hasattr(MovieModel, "is_uncensored"):
        query = query.where(MovieModel.is_uncensored == 1)
    if is_hd_uncensored and hasattr(MovieModel, "is_hd_uncensored"):
        query = query.where(MovieModel.is_hd_uncensored == 1)

    # 外挂字幕筛选（仅 jav 等已落库 has_subtitle 列的模块生效；其它模块模型无该列则跳过）
    if has_subtitle and hasattr(MovieModel, "has_subtitle"):
        query = query.where(MovieModel.has_subtitle == 1)

    # 字幕状态筛选（2026-12-05）：has=有字幕 / none=没字幕
    # 口径（用户确认）：
    #   外挂字幕 = has_subtitle=1（同目录 .srt/.ass/.vtt）
    #   内置字幕 = **文件名带 -C**（含 -C-LTX / -CH / -CN / -UC / 中字/中文 标记）
    # 🔴 不能用 is_chinese 列：该列会被刮削元数据写入（实测 MEYD-479-LTX.mp4 无 -C
    #    却 is_chinese=1），按用户口径必须以文件名为准。
    if subtitle_state in ("has", "none") and hasattr(MovieModel, "has_subtitle") and module == "jav":
        from app.services.subtitle_rules import jav_inner_subtitle_codes

        inner_codes = jav_inner_subtitle_codes()
        ext = func.coalesce(MovieModel.has_subtitle, 0) == 1
        if subtitle_state == "has":
            query = query.where(
                or_(ext, MovieModel.code.in_(inner_codes)) if inner_codes else ext
            )
        else:  # none：既无外挂，文件名也没有 -C
            query = query.where(~ext)
            if inner_codes:
                query = query.where(~MovieModel.code.in_(inner_codes))

    # 信息全/不全（仅 jav）：需检查 NFO 文件是否存在，无法纯 SQL 完成。
    # 先按 DB 列预筛候选（沿用当前 query 的全部过滤条件），逐部判定后把命中的 id 回填进 query，
    # 后续排序 / 分页 / 计数仍走原有 SQL 流程，不另起一套。
    if info_state in ("complete", "incomplete") and module == "jav" and hasattr(MovieModel, "cover_url"):
        cand_stmt = query.with_only_columns(
            MovieModel.id, MovieModel.code, MovieModel.cover_url,
            MovieModel.poster_url, MovieModel.sample_images,
        )
        cand_rows = (await session.execute(cand_stmt)).all()
        matched_ids: list[int] = []
        for mid, code, cover_url, poster_url, sample_images in cand_rows:
            has_cover = bool(cover_url or poster_url)
            si = (sample_images or "").strip()
            has_sample = bool(si and si not in ("[]", "null"))
            has_nfo = False
            if code:
                try:
                    has_nfo = (get_movie_local_dir("jav", code) / "movie.nfo").exists()
                except Exception:
                    has_nfo = False
            is_complete = has_cover and has_sample and has_nfo
            if is_complete == (info_state == "complete"):
                matched_ids.append(mid)
        if not matched_ids:
            return MovieListResponse(total=0, items=[])
        query = query.where(MovieModel.id.in_(matched_ids))

    # 计算总数
    count_query = select(func.count()).select_from(query.subquery())
    total = await session.scalar(count_query)

    # 排序逻辑
    if seed is not None:
        # 可复现随机排序：用 seed 对 id 做模运算，产生确定性伪随机顺序
        query = query.order_by((MovieModel.id * seed) % 9973, MovieModel.id)
    elif sort:
        sort_map = {
            "release_date": MovieModel.release_date,
            "duration": MovieModel.duration,
            "play_count": MovieModel.play_count,
            "title": MovieModel.title,
            "file_size": MovieModel.file_size,
            "rating": MovieModel.rating,
            "last_played_at": MovieModel.last_played_at,
            "code": MovieModel.code,
        }
        if sort.startswith("-"):
            field_name = sort[1:]
            col = sort_map.get(field_name)
            if col is not None:
                if field_name == "code":
                    # 番号自然排序：字母前缀 + 数字部分（ABC-001 < ABC-002 < ABC-010），降序
                    dash = func.instr(MovieModel.code, "-")
                    alpha = func.upper(func.case((dash > 1, func.substr(MovieModel.code, 1, dash - 1)), else_=""))
                    num = func.cast(func.substr(MovieModel.code, func.max(dash + 1, 1)), Integer)
                    query = query.order_by(alpha.desc().nulls_last(), num.desc().nulls_last(), MovieModel.code.desc(), MovieModel.id.desc())
                else:
                    query = query.order_by(col.desc().nulls_last(), MovieModel.id.desc())
            else:
                query = query.order_by(MovieModel.id.desc())
        else:
            col = sort_map.get(sort)
            if col is not None:
                if sort == "code":
                    # 番号自然排序：字母前缀 + 数字部分（ABC-001 < ABC-002 < ABC-010）
                    dash = func.instr(MovieModel.code, "-")
                    alpha = func.upper(func.case((dash > 1, func.substr(MovieModel.code, 1, dash - 1)), else_=""))
                    num = func.cast(func.substr(MovieModel.code, func.max(dash + 1, 1)), Integer)
                    query = query.order_by(alpha.asc().nulls_last(), num.asc().nulls_last(), MovieModel.code.asc(), MovieModel.id.desc())
                else:
                    query = query.order_by(col.asc().nulls_last(), MovieModel.id.desc())
            else:
                query = query.order_by(MovieModel.id.desc())
    else:
        query = query.order_by(MovieModel.id.desc())

    query = query.offset((page - 1) * page_size).limit(page_size)
    result = await session.execute(query)
    movies = result.scalars().all()

    # 批量获取演员列表（避免 MissingGreenlet 错误）
    movie_ids = [m.id for m in movies]
    actor_map = {}
    if movie_ids:
        actor_query = (
            select(MovieActor.movie_id, ActorModel.id, ActorModel.name)
            .join(ActorModel, ActorModel.id == MovieActor.actor_id)
            .where(MovieActor.movie_id.in_(movie_ids))
        )
        actor_result = await session.execute(actor_query)
        for movie_id, actor_id, actor_name in actor_result.fetchall():
            actor_map.setdefault(movie_id, []).append(ActorBrief(id=actor_id, name=actor_name))

    # 批量获取 studio/series 名称
    studio_ids = {m.studio_id for m in movies if m.studio_id}
    series_ids = {m.series_id for m in movies if m.series_id}
    studio_map = {}
    series_map = {}
    if studio_ids:
        studio_result = await session.execute(
            select(Studio.id, Studio.name).where(Studio.id.in_(studio_ids))
        )
        for sid, sname in studio_result.fetchall():
            studio_map[sid] = sname
    if series_ids:
        series_result = await session.execute(
            select(Series.id, Series.name).where(Series.id.in_(series_ids))
        )
        for sid, sname in series_result.fetchall():
            series_map[sid] = sname

    # 批量获取标签列表（从 MovieTag 关联表 + Tag 表 join）
    tag_map: dict[int, list[TagBrief]] = {}
    if movie_ids:
        tag_query = (
            select(MovieTag.movie_id, Tag.id, Tag.name, Tag.is_user)
            .join(Tag, Tag.id == MovieTag.tag_id)
            .where(MovieTag.movie_id.in_(movie_ids))
        )
        tag_result = await session.execute(tag_query)
        for movie_id, tag_id, tag_name, tag_is_user in tag_result.fetchall():
            tag_map.setdefault(movie_id, []).append(
                TagBrief(id=tag_id, name=tag_name, is_user=bool(tag_is_user))
            )

    # 手动构建响应（避免 Pydantic 访问 ORM 懒加载属性）
    items = []
    for m in movies:
        item = MovieResponse(
            id=m.id,
            code=m.code,
            title=m.title,
            original_title=m.original_title,
            title_jp=m.title_jp,
            studio_id=m.studio_id,
            studio=studio_map.get(m.studio_id) if m.studio_id else None,
            maker=m.maker,
            series_id=m.series_id,
            series=series_map.get(m.series_id) if m.series_id else None,
            director=m.director,
            release_date=m.release_date,
            duration=m.duration,
            rating=m.rating,
            plot=m.plot,
            plot_short=m.plot_short,
            genre=_parse_json_list(m.genre),
            tag=_parse_json_list(m.tag),
            cover_url=m.cover_url,
            poster_url=m.poster_url,
            thumb_url=m.thumb_url,
            trailer_url=m.trailer_url,
            source=m.source,
            source_url=m.source_url,
            is_uncensored=getattr(m, "is_uncensored", None),
            is_mosaic=getattr(m, "is_mosaic", None),
            is_chinese=getattr(m, "is_chinese", None),
            is_leak=getattr(m, "is_leak", None),
            has_subtitle=getattr(m, "has_subtitle", None),
            is_4k=getattr(m, "is_4k", None),
            is_hd_uncensored=getattr(m, "is_hd_uncensored", None),
            file_path=m.file_path,
            file_size=m.file_size,
            sample_images=_parse_sample_images(m.sample_images),
            play_count=m.play_count or 0,
            last_played_at=m.last_played_at.isoformat() if m.last_played_at else None,
            status=m.status,
            actors=actor_map.get(m.id, []),
            tags=tag_map.get(m.id, []),
            module_type=module,
        )
        items.append(item)

    resp = MovieListResponse(
        total=total or 0,
        items=items,
    )

    # 缓存结果
    if cache_key:
        _cache.set(cache_key, resp)

    return resp


@router.get("/alphabet")
async def get_alphabet_groups(
    status: Optional[str] = None,
    module: str = Query("jav"),
):
    """番号首字母分组导航

    返回 A-Z + # (数字开头) 的分组与每组的影片数量。
    前端用于"番号首字母导航条"快速跳转。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    cache_key = f"movies:alphabet:{module}:{status}"
    cached = _cache.get(cache_key, ttl=120)
    if cached is not None:
        return cached

    first_char = func.upper(func.substr(MovieModel.code, 1, 1))
    query = select(
        first_char.label("letter"),
        func.count(MovieModel.id).label("cnt"),
    ).group_by(first_char)

    if status:
        query = query.where(MovieModel.status == status)

    result = await session.execute(query)
    raw: dict[str, int] = {}
    for letter, cnt in result.fetchall():
        if letter is None:
            continue
        if letter.isdigit():
            raw["#"] = raw.get("#", 0) + (cnt or 0)
        elif letter.isalpha():
            raw[letter] = raw.get(letter, 0) + (cnt or 0)
        else:
            raw["#"] = raw.get("#", 0) + (cnt or 0)

    letters = [chr(ord("A") + i) for i in range(26)] + ["#"]
    groups = [{"letter": l, "count": raw.get(l, 0)} for l in letters]
    total = sum(g["count"] for g in groups)

    resp = {"groups": groups, "total": total}
    _cache.set(cache_key, resp)
    return resp


def _image_media_type(p: str) -> str:
    """根据扩展名推断图片 media_type"""
    s = Path(p).suffix.lower()
    if s == '.png':
        return "image/png"
    if s == '.webp':
        return "image/webp"
    if s == '.gif':
        return "image/gif"
    return "image/jpeg"


async def _backfill_cover(movie, path_str: str, session) -> None:
    """命中目录兜底封面时，回填 movie.cover_url，使前端后续请求直接命中、不再走占位图"""
    try:
        if not movie.cover_url:
            movie.cover_url = path_str
            await session.commit()
    except Exception:
        pass


async def _resolve_cover_path(movie, t_param: Optional[str], session) -> Optional[str]:
    """智能解析封面路径，返回存在的文件路径或 None。

    解析顺序：
      1) DB 记录的 cover_url / poster_url / thumb_url（绝对路径且存在）
      2) output_dir（服务端 data/movies/<code>/）下的标准图片名
      3) 前端传入的 t 参数
      4) 兜底扫描影片所在目录
    """
    for attr in ('cover_url', 'poster_url', 'thumb_url'):
        p = getattr(movie, attr, None)
        if p and fast_file_exists(p):
            return p

    output_dir = getattr(movie, 'output_dir', None)
    if output_dir:
        od = Path(output_dir)
        found = await _search_cover_in_output_dir(movie, od, session)
        if found:
            return found
        fallback = await _search_cover_in_config_output_dir(movie, session)
        if fallback:
            return fallback

    if t_param:
        tp = Path(t_param)
        if fast_file_exists(t_param) and tp.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp', '.gif'):
            await _backfill_cover(movie, str(tp), session)
            return str(tp)

    code = getattr(movie, 'code', None)
    if code:
        try:
            from app.config.manager import get_config
            from app.utils.media_helpers import collect_media_dirs, scan_media_dirs_for_cover
            cfg = get_config()
            media_dirs = collect_media_dirs(cfg)
            cover_path = scan_media_dirs_for_cover(media_dirs, code, max_depth=3)
            if cover_path:
                await _backfill_cover(movie, cover_path, session)
                return cover_path
        except Exception:
            pass

    if movie.file_path:
        d = Path(movie.file_path).parent
        if d.exists():
            try:
                from app.importer.image_scanner import ImageScanner
                imgs = await asyncio.wait_for(
                    asyncio.to_thread(ImageScanner().scan, str(d)),
                    timeout=5.0
                )
                for cand in (imgs.poster, imgs.fanart, imgs.thumb):
                    if cand and Path(cand).exists() and Path(cand).is_file():
                        await _backfill_cover(movie, cand, session)
                        return cand
                for fp in sorted(d.iterdir()):
                    if fp.is_file() and fp.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp'):
                        await _backfill_cover(movie, str(fp), session)
                        return str(fp)
            except asyncio.TimeoutError:
                logger.debug(f"封面解析: 扫描影片目录超时 (5s) [{movie.code}]")
    return None


# ===== 封面路径辅助函数 =====

_SOURCE_MODULE_MAP = {
    "javbus": "jav", "jdb": "jav", "j321": "jav", "jbus": "jav",
    "base": "jav", "xcity": "jav", "iqqtv": "jav", "mgstage": "jav",
    "sox": "jav", "fanza": "jav", "jday": "jav", "air": "jav",
    "freejavbt": "jav", "javdb": "jav", "jmenu": "jav",
    "javlibrary": "jav", "jav321": "jav", "arzon": "jav",
    "faleno": "jav", "prestige": "jav", "kawaii": "jav",
    "fc2ppvdb": "fc2", "fc2": "fc2", "fc2search": "fc2", "fc2club": "fc2",
    "chinese": "chinese", "madou": "chinese", "guochan": "chinese",
    "pornhub": "pornhub",
    "western": "western", "uncensored": "uncensored",
    "adulttime": "western", "theporndb": "western", "aylo": "western",
}


def _source_to_module(source: str) -> str:
    """将刮削来源(source)映射到模块子目录名称"""
    if not source:
        return "jav"
    return _SOURCE_MODULE_MAP.get(source, source)


async def _search_cover_in_output_dir(movie, od: Path, session) -> Optional[str]:
    """在 output_dir 中搜索标准封面图片"""
    for img_name in ('poster.jpg', 'cover.jpg', 'fanart.jpg', 'thumb.jpg'):
        img_path = od / img_name
        if img_path.exists() and img_path.is_file():
            try:
                if img_name in ('poster.jpg', 'cover.jpg'):
                    movie.cover_url = str(img_path)
                elif img_name == 'thumb.jpg':
                    movie.thumb_url = str(img_path)
                elif img_name == 'fanart.jpg':
                    movie.poster_url = str(img_path)
                await session.commit()
            except Exception:
                pass
            return str(img_path)
    code = getattr(movie, 'code', '')
    if code:
        for suffix in ('-poster.jpg', '-fanart.jpg', '-thumb.jpg', '-cover.jpg'):
            img_path = od / f"{code}{suffix}"
            if img_path.exists() and img_path.is_file():
                return str(img_path)
    return None


async def _search_cover_in_config_output_dir(movie, session) -> Optional[str]:
    """当 movie.output_dir 不存在或为空时，用规范目录 data/movies/{module}/{code}/ 构造可能的封面路径（兼容旧 output_dir 兜底）。"""
    source = getattr(movie, 'source', None) or ''
    module_name = _source_to_module(source)
    code = getattr(movie, 'code', None)
    if not code:
        return None
    # 优先规范目录 data/movies/{module}/{code}/
    expected_dir = get_movie_local_dir(module_name, code)
    if expected_dir.exists() and expected_dir.is_dir():
        result = await _search_cover_in_output_dir(movie, expected_dir, session)
        if result:
            return result
    # 兼容旧配置 output_dir（历史误存）下已存在的刮削产物
    try:
        from app.config.manager import get_config
        cfg_dir = Path(get_config().scraper.output_dir)
        for od in (cfg_dir / module_name / code, cfg_dir / code):
            if od.exists() and od.is_dir():
                result = await _search_cover_in_output_dir(movie, od, session)
                if result:
                    return result
    except Exception:
        pass
    return None


def _web_cover_redirect(movie) -> Optional["RedirectResponse"]:
    """封面是相对 web 路径(如 /pics/cover/)或远程 URL 时，直接 302 到该地址"""
    from fastapi.responses import RedirectResponse
    for attr in ('cover_url', 'poster_url', 'thumb_url'):
        u = getattr(movie, attr, None)
        if u and (u.startswith('/') or u.startswith('http://') or u.startswith('https://')):
            return RedirectResponse(url=u)
    return None


@router.get("/{movie_id}/cover/file")
async def get_movie_cover_file(
    movie_id: int,
    t: Optional[str] = Query(None, description="前端传来的候选封面路径（兜底使用）"),
    module: str = Query("jav"),
):
    """获取电影封面图片文件（纯本地查找，绝不连接外网）

    查找优先级：
    1. {data_base}/movies/{module}/{code}/poster.jpg（规范目录）
    2. DB 的 cover_url/poster_url/thumb_url（本地路径）
    3. 前端 t 参数本地路径
    4. 视频所在目录扫描
    5. 内置 SVG 占位图
    """
    from fastapi.responses import FileResponse
    from app.utils.media_helpers import (
        fast_file_exists,
        get_movie_cover_path,
        get_movie_fanart_path,
        get_movie_thumb_path,
    )

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    # 1) 规范目录：{data_base}/movies/{module}/{code}/poster.jpg
    if movie.code and movie.source:
        mod = _SOURCE_MODULE_MAP.get(movie.source)
        if mod:
            for get_path in (get_movie_cover_path, get_movie_fanart_path, get_movie_thumb_path):
                p = get_path(mod, movie.code)
                if fast_file_exists(str(p)):
                    return FileResponse(
                        str(p), media_type=_image_media_type(str(p)),
                        headers={"Cache-Control": "public, max-age=86400"},
                    )

    # 2) DB 记录的本地路径
    for attr in ('cover_url', 'poster_url', 'thumb_url'):
        p = getattr(movie, attr, None)
        if p and not p.startswith(("http://", "https://", "/")) and fast_file_exists(p):
            return FileResponse(
                p, media_type=_image_media_type(p),
                headers={"Cache-Control": "public, max-age=86400"},
            )

    # 3) 前端 t 参数
    if t:
        tp = Path(t)
        if tp.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp') and fast_file_exists(t):
            return FileResponse(
                t, media_type=_image_media_type(t),
                headers={"Cache-Control": "public, max-age=86400"},
            )

    # 4) 视频所在目录扫描（超短超时 3s）
    if movie.file_path:
        try:
            d = Path(movie.file_path).parent
            if d.exists():
                for img_name in ["poster.jpg", "poster.png", "cover.jpg", "fanart.jpg", "thumb.jpg"]:
                    img_path = d / img_name
                    if await asyncio.wait_for(
                        asyncio.to_thread(lambda p=img_path: p.exists() and p.is_file()),
                        timeout=3.0,
                    ):
                        return FileResponse(
                            str(img_path), media_type=_image_media_type(str(img_path)),
                            headers={"Cache-Control": "public, max-age=86400"},
                        )
        except asyncio.TimeoutError:
            pass

    # 5) 全部失败：内置 SVG 占位图（绝不连外网）
    from fastapi.responses import HTMLResponse
    placeholder = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="360" '
        'viewBox="0 0 240 360"><rect fill="#f0f0f0" width="240" height="360"/>'
        '<text x="120" y="180" text-anchor="middle" fill="#bbb" '
        'font-size="14">暂无封面</text></svg>'
    )
    return HTMLResponse(content=placeholder, media_type="image/svg+xml",
                        headers={"Cache-Control": "no-cache"})


async def run_cover_backfill(session, limit: int = 2000, module: str = "jav") -> dict:
    """为 cover_url 为空的影片回填封面（扫描其所在目录的任意图片）。"""
    from app.importer.image_scanner import ImageScanner
    MovieModel = _get_mod_model(module, "movie")

    scanner = ImageScanner()
    rows = await session.execute(
        select(MovieModel).where(
            MovieModel.cover_url.is_(None),
            MovieModel.file_path.isnot(None),
        ).limit(limit)
    )
    movies = rows.scalars().all()

    scanned = 0
    updated = 0
    for m in movies:
        scanned += 1
        d = Path(m.file_path).parent
        if not d.exists():
            continue
        imgs = scanner.scan(str(d))
        cand = imgs.poster or imgs.fanart or imgs.thumb
        if not cand:
            for fp in sorted(d.iterdir()):
                if fp.is_file() and fp.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp'):
                    cand = str(fp)
                    break
        if cand and Path(cand).exists() and Path(cand).is_file():
            m.cover_url = cand
            updated += 1
    await session.commit()
    return {"status": "ok", "scanned": scanned, "updated": updated, "remaining_null": scanned - updated}


@router.post("/backfill-covers")
async def backfill_covers(
    limit: int = Query(2000, ge=1, le=20000, description="最多处理多少部影片"),
    module: str = Query("jav"),
):
    """为 cover_url 为空的影片回填封面（扫描其所在目录的任意图片），供手动触发。"""
    session = await get_module_session(module)
    return await run_cover_backfill(session, limit, module)


# ===== file_path 回填 =====
VIDEO_EXTENSIONS_FOR_BACKFILL = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts",
    ".iso", ".rmvb", ".rm", ".mpg", ".mpeg", ".m4v", ".3gp", ".webm",
    ".vob", ".ogv", ".divx", ".asf", ".tp", ".mts",
}


@router.post("/backfill-file-paths")
async def backfill_file_paths(
    limit: int = Query(5000, ge=1, le=50000, description="最多处理多少部影片"),
    module: str = Query("jav"),
):
    """为 file_path 为空但有 cover_url 的影片回填视频文件路径。"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    rows = await session.execute(
        select(MovieModel).where(
            or_(MovieModel.file_path.is_(None), MovieModel.file_path == ""),
            MovieModel.cover_url.isnot(None),
        ).limit(limit)
    )
    movies = rows.scalars().all()

    scanned = 0
    updated = 0
    not_found = 0
    dir_missing = 0

    for m in movies:
        scanned += 1
        cover_url = m.cover_url or ""
        if not cover_url:
            continue

        try:
            cover_path = Path(cover_url)
            movie_dir = cover_path.parent
            if not movie_dir.exists():
                dir_missing += 1
                continue

            found_video = None
            for f in movie_dir.iterdir():
                if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS_FOR_BACKFILL:
                    found_video = str(f)
                    break

            if found_video:
                m.file_path = found_video
                try:
                    m.file_size = Path(found_video).stat().st_size
                except Exception:
                    pass
                updated += 1
            else:
                not_found += 1
        except (PermissionError, OSError):
            dir_missing += 1
            continue

    await session.commit()

    return {
        "status": "ok",
        "scanned": scanned,
        "updated": updated,
        "not_found": not_found,
        "dir_missing": dir_missing,
        "remaining_null": scanned - updated,
    }


@router.get("/{movie_id}/poster/file")
async def get_movie_poster_file(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取电影背景图文件（纯本地查找）"""
    from fastapi.responses import FileResponse
    from app.utils.media_helpers import fast_file_exists

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    if movie.poster_url:
        if not movie.poster_url.startswith(("http://", "https://", "/")) and fast_file_exists(movie.poster_url):
            return FileResponse(movie.poster_url, media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=86400"})

    if movie.output_dir:
        od = Path(movie.output_dir)
        if od.exists():
            for img_name in ('fanart.jpg', 'poster.jpg', 'cover.jpg'):
                img_path = od / img_name
                if img_path.exists() and img_path.is_file():
                    return FileResponse(str(img_path), media_type="image/jpeg",
                                        headers={"Cache-Control": "public, max-age=86400"})

    if movie.file_path:
        d = Path(movie.file_path).parent
        if d.exists():
            for img_name in ("fanart.jpg", "poster.jpg", "cover.jpg"):
                p = d / img_name
                if p.exists() and p.is_file():
                    return FileResponse(str(p), media_type="image/jpeg",
                                        headers={"Cache-Control": "public, max-age=86400"})

    from fastapi.responses import HTMLResponse
    placeholder = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="180" '
        'viewBox="0 0 320 180"><rect fill="#f0f0f0" width="320" height="180"/>'
        '<text x="160" y="95" text-anchor="middle" fill="#bbb" '
        'font-size="12">暂无背景图</text></svg>'
    )
    return HTMLResponse(content=placeholder, media_type="image/svg+xml",
                        headers={"Cache-Control": "no-cache"})


@router.get("/{movie_id}/thumb/file")
async def get_movie_thumb_file(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取电影缩略图文件（纯本地查找）"""
    from fastapi.responses import FileResponse
    from app.utils.media_helpers import fast_file_exists

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    for url_attr in ['thumb_url', 'cover_url']:
        p = getattr(movie, url_attr, None)
        if p and not p.startswith(("http://", "https://", "/")) and fast_file_exists(p):
            return FileResponse(p, media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=86400"})

    if movie.output_dir:
        od = Path(movie.output_dir)
        if od.exists():
            for img_name in ('thumb.jpg', 'cover.jpg', 'poster.jpg'):
                img_path = od / img_name
                if img_path.exists() and img_path.is_file():
                    return FileResponse(str(img_path), media_type="image/jpeg",
                                        headers={"Cache-Control": "public, max-age=86400"})

    if movie.file_path:
        d = Path(movie.file_path).parent
        if d.exists():
            for img_name in ("thumb.jpg", "poster.jpg", "cover.jpg"):
                p = d / img_name
                if p.exists() and p.is_file():
                    return FileResponse(str(p), media_type="image/jpeg",
                                        headers={"Cache-Control": "public, max-age=86400"})

    from fastapi.responses import HTMLResponse
    placeholder = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="180" '
        'viewBox="0 0 240 180"><rect fill="#f0f0f0" width="240" height="180"/>'
        '<text x="120" y="95" text-anchor="middle" fill="#bbb" '
        'font-size="12">暂无缩略图</text></svg>'
    )
    return HTMLResponse(content=placeholder, media_type="image/svg+xml",
                        headers={"Cache-Control": "no-cache"})


# ===== 视频播放 =====


@router.get("/{movie_id}/play")
async def play_video(
    movie_id: int,
    module: str = Query("jav"),
):
    """
    获取视频播放地址

    返回视频流URL，支持 HTML5 video 直接播放

    file_path 不存在时自动从 media_dirs 搜索视频文件，并回填到数据库。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    file_path = None
    if movie.file_path:
        fp = Path(movie.file_path)
        if fp.exists():
            file_path = fp

    if file_path is None:
        from app.config.manager import get_config
        cfg = get_config()
        media_dirs = collect_media_dirs(cfg)
        code_lower = (movie.code or "").lower()
        resolved_path = search_video_in_media_dirs(media_dirs, code_lower)
        if resolved_path:
            file_path = Path(resolved_path)
            movie.file_path = str(file_path)
            try:
                movie.file_size = file_path.stat().st_size
            except Exception:
                pass

    if file_path is None:
        raise HTTPException(status_code=404, detail="视频文件不存在")

    ext = file_path.suffix.lower()
    if ext not in _VIDEO_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不支持播放 {ext} 格式")

    media_type = "video/mp4"
    if ext == ".mkv":
        media_type = "video/x-matroska"
    elif ext == ".avi":
        media_type = "video/x-msvideo"
    elif ext == ".mov":
        media_type = "video/quicktime"
    elif ext == ".ts":
        media_type = "video/mp2t"
    elif ext == ".webm":
        media_type = "video/webm"

    movie.play_count = (movie.play_count or 0) + 1
    movie.last_played_at = datetime.now()
    await session.commit()
    _cache.invalidate("movies:")

    return {
        "movie_id": movie_id,
        "code": movie.code,
        "title": movie.title,
        "video_url": f"/api/v1/movies/{movie_id}/play/file",
        "media_type": media_type,
        "file_size": movie.file_size,
        "play_count": movie.play_count,
    }


@router.get("/{movie_id}/play/file")
async def play_video_file(
    movie_id: int,
    request: Request,
    module: str = Query("jav"),
):
    """
    视频文件流播放

    支持 Range 请求（拖动进度条/快进/快退）
    """
    from starlette.responses import StreamingResponse, Response

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie or not movie.file_path:
        raise HTTPException(status_code=404, detail="视频不存在")

    # 跨机路径对照：远端路径 → 本机路径（openaver 0.17.7）
    from app.services import path_map

    file_path = Path(path_map.map_to_local(movie.file_path))
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    ext = file_path.suffix.lower()
    media_type = "video/mp4"
    if ext == ".mkv":
        media_type = "video/x-matroska"
    elif ext == ".avi":
        media_type = "video/x-msvideo"
    elif ext == ".webm":
        media_type = "video/webm"
    elif ext == ".mov":
        media_type = "video/quicktime"
    elif ext == ".ts":
        media_type = "video/mp2t"

    file_size = file_path.stat().st_size

    range_header = request.headers.get("range") or request.headers.get("Range")
    range_start = 0
    range_end = file_size - 1
    status_code = 200
    content_range = None

    if range_header:
        try:
            units, _, range_spec = range_header.partition("=")
            if units.strip() == "bytes" and range_spec:
                start_str, _, end_str = range_spec.partition("-")
                if start_str == "":
                    suffix_len = int(end_str) if end_str else 0
                    range_start = max(0, file_size - suffix_len)
                    range_end = file_size - 1
                else:
                    range_start = int(start_str)
                    if end_str:
                        range_end = min(int(end_str), file_size - 1)
                    else:
                        range_end = file_size - 1
                if range_start > range_end or range_start >= file_size:
                    raise HTTPException(status_code=416, detail="Range Not Satisfiable")
                status_code = 206
                content_range = f"bytes {range_start}-{range_end}/{file_size}"
        except HTTPException:
            raise
        except Exception:
            range_start = 0
            range_end = file_size - 1
            status_code = 200

    chunk_size = 1024 * 1024

    def iter_range():
        with open(file_path, "rb") as f:
            f.seek(range_start)
            remaining = range_end - range_start + 1
            while remaining > 0:
                data = f.read(min(chunk_size, remaining))
                if not data:
                    break
                yield data
                remaining -= len(data)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(range_end - range_start + 1),
        "Cache-Control": "no-cache",
    }
    if content_range:
        headers["Content-Range"] = content_range

    return StreamingResponse(
        iter_range(),
        status_code=status_code,
        media_type=media_type,
        headers=headers,
    )


@router.get("/{movie_id}/thumbnails")
async def get_movie_thumbnails(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取影片缩略图列表（已生成的截图）"""
    from app.services.thumbnail import get_thumbnails

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    thumbs = get_thumbnails(movie_id)
    return {"movie_id": movie_id, "thumbnails": thumbs, "count": len(thumbs)}


@router.post("/{movie_id}/thumbnails/generate")
async def generate_movie_thumbnails(
    movie_id: int,
    force: bool = Query(False, description="强制重新生成"),
    module: str = Query("jav"),
):
    """为影片生成缩略图截图（需要 ffmpeg）"""
    from app.services.thumbnail import generate_thumbnails

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片没有关联文件")

    thumbs = generate_thumbnails(movie_id, movie.file_path, movie.file_size, force)
    if not thumbs:
        return {"status": "empty", "message": "未生成截图（ffmpeg 未安装或文件无法读取）", "thumbnails": []}

    return {"status": "ok", "movie_id": movie_id, "thumbnails": thumbs, "count": len(thumbs)}


@router.get("/dirs")
async def get_movie_directories(
    module: str = Query("jav"),
):
    """获取数据库中所有影片的目录列表（用于补刮目录选择）"""
    from sqlalchemy import text as sql_text

    session = await get_module_session(module)
    result = await session.execute(
        sql_text(
            "SELECT DISTINCT output_dir FROM movies "
            "WHERE output_dir IS NOT NULL AND output_dir != '' "
            "ORDER BY output_dir"
        )
    )
    dirs = [row[0] for row in result.fetchall()]
    return {"dirs": dirs}


@router.get("/scan")
async def scan_movies(
    directory: str = Query(..., description="要扫描的目录路径"),
):
    """扫描目录中的视频文件"""
    from pathlib import Path
    from app.scraper.number import extract_number

    scan_dir = Path(directory)
    if not scan_dir.exists() or not scan_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"目录不存在: {directory}")

    video_exts = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".iso"}

    files = []
    for f in scan_dir.rglob("*"):
        if f.suffix.lower() in video_exts and f.is_file():
            number_result = extract_number(f.name)
            files.append({
                "path": str(f),
                "filename": f.name,
                "size": f.stat().st_size,
                "number": number_result.number,
                "number_type": number_result.number_type.value if number_result.number_type else None,
                "has_number": bool(number_result.number),
            })

    return {
        "directory": directory,
        "total": len(files),
        "files": files,
    }


@router.post("/scan-and-link")
async def scan_and_link(
    directories: list[str] = Body(..., description="要扫描的目录列表"),
    dry_run: bool = Body(False, description="是否仅预览不实际关联"),
    module: str = Query("jav"),
):
    """
    扫描目录并自动关联影片路径

    - 根据文件名提取番号
    - 在数据库中查找匹配的影片
    - 自动关联 file_path
    """
    from pathlib import Path
    from sqlalchemy import update
    from app.scraper.number import extract_number, normalize_number

    VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts", ".iso", ".webm"}

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    # 1. 扫描所有目录收集文件
    all_files = []
    for directory in directories:
        scan_dir = Path(directory)
        if not scan_dir.exists() or not scan_dir.is_dir():
            continue
        for f in scan_dir.rglob("*"):
            if f.suffix.lower() in VIDEO_EXTS and f.is_file():
                number_result = extract_number(f.name)
                if number_result.number:
                    normalized = normalize_number(number_result.number)
                    all_files.append({
                        "number": normalized,
                        "original_number": number_result.number,
                        "path": str(f),
                        "size": f.stat().st_size,
                        "filename": f.name,
                    })

    # 2. 获取数据库中所有未关联路径的影片
    query = select(MovieModel).where(MovieModel.file_path.is_(None))
    result = await session.execute(query)
    movies_without_path = result.scalars().all()

    # 3. 建立番号到影片的映射
    movie_map = {}
    for movie in movies_without_path:
        if movie.code:
            normalized = normalize_number(movie.code)
            movie_map[normalized] = movie

    # 4. 匹配并关联
    linked = []
    not_found = []
    for file_info in all_files:
        normalized = file_info["number"]
        movie = movie_map.get(normalized)
        if movie:
            linked.append({
                "movie_id": movie.id,
                "code": movie.code,
                "title": movie.title,
                "path": file_info["path"],
                "size": file_info["size"],
            })
            if not dry_run:
                await session.execute(
                    update(MovieModel)
                    .where(MovieModel.id == movie.id)
                    .values(file_path=file_info["path"], file_size=file_info["size"])
                )
                del movie_map[normalized]

    if not dry_run:
        await session.commit()
        _cache.invalidate("movies:")

    return {
        "total_files_found": len(all_files),
        "movies_without_path": len(movies_without_path),
        "linked_count": len(linked),
        "not_found_count": len(movie_map),
        "dry_run": dry_run,
        "linked": linked[:50],
    }


@router.post("/auto-link-files")
async def auto_link_files(
    module: str = Query("jav"),
):
    """
    扫描配置中的媒体目录，自动关联视频文件到电影

    - 从配置中读取媒体目录列表
    - 递归扫描目录中的视频文件
    - 从文件名提取番号
    - 在数据库中查找匹配的电影
    - 如果电影没有 file_path，则关联该文件路径
    """
    from app.config.manager import get_config_manager
    from app.scraper.number import extract_number, normalize_number

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.wmv', '.rmvb', '.flv', '.ts', '.m2ts', '.mpg', '.mpeg'}

    manager = get_config_manager()
    media_dirs = collect_media_dirs(manager.config)

    if not media_dirs:
        raise HTTPException(status_code=400, detail="未配置媒体目录，请在设置页面配置各模块的媒体目录")

    stats = {"scanned": 0, "matched": 0, "linked": 0, "skipped": 0, "errors": []}
    linked_details = []

    for media_dir in media_dirs:
        dir_path = Path(media_dir)
        if not dir_path.exists():
            stats["errors"].append(f"目录不存在: {media_dir}")
            continue

        for video_file in dir_path.rglob("*"):
            if video_file.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if not video_file.is_file():
                continue

            stats["scanned"] += 1

            try:
                number_result = extract_number(video_file.name)
            except Exception as e:
                stats["skipped"] += 1
                continue

            if not number_result or not number_result.number:
                stats["skipped"] += 1
                continue

            stats["matched"] += 1
            normalized = normalize_number(number_result.number)

            result = await session.execute(
                select(MovieModel).where(MovieModel.code == normalized)
            )
            movie_obj = result.scalar_one_or_none()

            if movie_obj:
                need_link = False
                if not movie_obj.file_path:
                    need_link = True
                else:
                    old_path = Path(movie_obj.file_path)
                    if not old_path.exists() or not old_path.is_file():
                        need_link = True

                if need_link:
                    movie_obj.file_path = str(video_file)
                    try:
                        movie_obj.file_size = video_file.stat().st_size
                    except OSError:
                        pass
                    parent_dir = str(video_file.parent)
                    if not movie_obj.output_dir or movie_obj.output_dir != parent_dir:
                        movie_obj.output_dir = parent_dir
                    stats["linked"] += 1
                linked_details.append({
                    "movie_id": movie_obj.id,
                    "code": movie_obj.code,
                    "file_path": str(video_file),
                })

    await session.commit()
    _cache.invalidate("movies:")

    stats["linked_details"] = linked_details[:50]
    return stats


@router.post("/refresh-folders")
async def refresh_folders(
    directories: list[str] = Body(..., description="要扫描的根目录列表"),
    dry_run: bool = Body(False, description="是否仅预览，不实际修改数据库"),
    clear_missing: bool = Body(True, description="是否清理已不存在文件的影片 file_path"),
    module: str = Query("jav"),
):
    """
    重新扫描文件夹，自动更新影片文件路径

    适用场景：
    - 视频文件从一个盘符迁移到另一个盘符后，自动更新 file_path
    - 清理已删除视频文件的影片记录
    - 新增扫描目录中的新视频文件

    流程：
    1. 递归扫描所有指定目录中的视频文件
    2. 按番号匹配数据库中的影片
    3. 更新 file_path（路径变更）、output_dir（目录变更）
    4. 清理 file_path 指向不存在文件的影片
    5. 返回变更报告
    """
    from app.scraper.number import extract_number, normalize_number

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.iso', '.webm', '.rmvb', '.mpg', '.mpeg'}

    scan_start = datetime.now()
    scanned_dirs = 0
    scanned_files = 0
    file_map: dict[str, list[dict]] = {}

    for directory in directories:
        dir_path = Path(directory)
        if not dir_path.exists() or not dir_path.is_dir():
            continue
        scanned_dirs += 1
        for f in dir_path.rglob("*"):
            if f.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if not f.is_file():
                continue
            scanned_files += 1
            try:
                number_result = extract_number(f.name)
            except Exception:
                continue
            if not number_result or not number_result.number:
                continue
            normalized = normalize_number(number_result.number)
            file_info = {
                "path": str(f),
                "size": f.stat().st_size,
                "parent": str(f.parent),
                "filename": f.name,
            }
            if normalized not in file_map:
                file_map[normalized] = []
            file_map[normalized].append(file_info)

    result = await session.execute(select(MovieModel))
    all_movies = result.scalars().all()
    movie_map: dict[str, type] = {}
    for m in all_movies:
        if m.code:
            normalized = normalize_number(m.code)
            movie_map[normalized] = m

    updated = []
    path_unchanged = 0
    cleared = []
    not_found = []

    matched_codes = set()

    for normalized, files in file_map.items():
        movie = movie_map.get(normalized)
        if movie is None:
            for fi in files:
                not_found.append({
                    "code": normalized,
                    "path": fi["path"],
                    "filename": fi["filename"],
                })
            continue

        matched_codes.add(normalized)
        best_file = files[0]
        new_path = best_file["path"]
        new_size = best_file["size"]
        new_parent = best_file["parent"]

        old_path = movie.file_path or ""
        if old_path == new_path:
            path_unchanged += 1
            continue

        updated.append({
            "movie_id": movie.id,
            "code": movie.code,
            "title": movie.title or "",
            "old_path": old_path,
            "new_path": new_path,
        })

        if not dry_run:
            movie.file_path = new_path
            movie.file_size = new_size
            movie.output_dir = new_parent

    if clear_missing:
        for normalized, movie in movie_map.items():
            if normalized in matched_codes:
                continue
            if not movie.file_path:
                continue
            old_path = Path(movie.file_path)
            if old_path.exists() and old_path.is_file():
                continue
            cleared.append({
                "movie_id": movie.id,
                "code": movie.code,
                "title": movie.title or "",
                "old_path": movie.file_path,
            })
            if not dry_run:
                movie.file_path = None
                movie.file_size = None

    if not dry_run:
        await session.commit()
        _cache.invalidate("movies:")

    scan_duration = (datetime.now() - scan_start).total_seconds()

    return {
        "dry_run": dry_run,
        "scan_duration_seconds": round(scan_duration, 2),
        "scanned_dirs": scanned_dirs,
        "scanned_files": scanned_files,
        "files_with_code": sum(len(v) for v in file_map.values()),
        "unique_codes": len(file_map),
        "total_movies_in_db": len(all_movies),
        "updated_count": len(updated),
        "unchanged_count": path_unchanged,
        "cleared_count": len(cleared),
        "not_found_count": len(not_found),
        "updated": updated[:100],
        "cleared": cleared[:100],
        "not_found": not_found[:100],
    }


@router.get("/{movie_id}/play/external")
async def get_external_player_url(
    movie_id: int,
    request: Request,
    protocol: str = Query("http", description="播放协议: http, smb, direct, webdav, hls"),
    module: str = Query("jav"),
):
    """获取外部播放器（如 PotPlayer）的播放地址"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=404, detail="影片没有关联文件")

    # 跨机路径对照：远端路径 → 本机路径（openaver 0.17.7）
    from app.services import path_map

    file_path = Path(path_map.map_to_local(movie.file_path))
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    forwarded_host = request.headers.get("x-forwarded-host")
    host_header = request.headers.get("host", "")
    if forwarded_host:
        base_url = f"http://{forwarded_host}" if not forwarded_host.startswith("http") else forwarded_host
    elif host_header:
        base_url = f"http://{host_header}" if not host_header.startswith("http") else host_header
    else:
        from app.config.manager import get_config
        config = get_config()
        server_host = getattr(config.server, 'host', '127.0.0.1')
        server_port = getattr(config.server, 'port', 8420)
        if server_host in ('0.0.0.0', '127.0.0.1', 'localhost'):
            base_url = f"http://localhost:{server_port}"
        else:
            base_url = f"http://{server_host}:{server_port}"

    if protocol == "http":
        play_url = f"{base_url}/api/v1/movies/{movie_id}/play/file"
        return {
            "protocol": "http",
            "play_url": play_url,
            "player_command": play_url,
            "copy_text": play_url,
        }
    elif protocol == "smb":
        path_str = str(file_path)
        if ":" in path_str and path_str[1] == ":":
            drive = path_str[0].upper()
            rest = path_str[2:].replace("/", "\\")
            unc_path = f"\\\\localhost\\{drive}$\\{rest}"
            return {
                "protocol": "smb",
                "play_url": unc_path,
                "player_command": unc_path,
                "copy_text": unc_path,
            }
        else:
            return {
                "protocol": "smb",
                "play_url": path_str,
                "player_command": path_str,
                "copy_text": path_str,
            }
    elif protocol == "webdav":
        path_str = str(file_path)
        import urllib.parse
        if ":" in path_str and path_str[1] == ":":
            webdav_path = "/" + path_str[0].upper() + path_str[2:].replace("\\", "/")
        else:
            webdav_path = path_str.replace("\\", "/")
        webdav_url = f"{base_url}/webdav{urllib.parse.quote(webdav_path)}"
        return {
            "protocol": "webdav",
            "play_url": webdav_url,
            "player_command": webdav_url,
            "copy_text": webdav_url,
            "note": "PotPlayer 支持 WebDAV 协议，需要在网络设置中配置",
        }
    elif protocol == "hls":
        hls_url = f"{base_url}/api/v1/movies/{movie_id}/hls/playlist.m3u8"
        return {
            "protocol": "hls",
            "play_url": hls_url,
            "player_command": hls_url,
            "copy_text": hls_url,
            "note": "HLS 流媒体，首次播放可能需要等待切片生成",
        }
    else:
        return {
            "protocol": "direct",
            "play_url": str(file_path),
            "player_command": str(file_path),
            "copy_text": str(file_path),
        }


# ===== WebDAV 支持 =====

@router.get("/{movie_id}/webdav")
async def get_webdav_url(
    movie_id: int,
    request: Request,
    module: str = Query("jav"),
):
    """获取视频文件的 WebDAV 访问地址"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=404, detail="影片没有关联文件")

    file_path = Path(movie.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    from app.config.manager import get_config
    from app.utils.play_url import build_play_base_url
    config = get_config()
    server_host = getattr(config.server, 'host', '127.0.0.1')
    server_port = getattr(config.server, 'port', 8420)

    base_url = build_play_base_url(request, server_host, server_port)

    import urllib.parse
    path_str = str(file_path)
    if ":" in path_str and path_str[1] == ":":
        webdav_path = "/" + path_str[0].upper() + path_str[2:].replace("\\", "/")
    else:
        webdav_path = path_str.replace("\\", "/")

    webdav_url = f"{base_url}/webdav{urllib.parse.quote(webdav_path)}"

    return {
        "movie_id": movie_id,
        "code": movie.code,
        "webdav_url": webdav_url,
        "copy_text": webdav_url,
        "note": "复制此 URL 到 PotPlayer 或其他支持 WebDAV 的播放器中打开",
    }


# ===== HLS 流媒体支持 =====

import os
import re
import shutil
from fastapi.responses import FileResponse, StreamingResponse
from fastapi import Request

# HLS 切片缓存目录
HLS_CACHE_DIR = Path(__file__).parent.parent.parent / "data" / "hls_cache"
HLS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

async def generate_hls_m3u8(movie_id: int, file_path: Path, force_transcode: bool = False) -> str:
    """
    生成 HLS m3u8 播放列表

    使用 ffmpeg 将视频文件切片为 HLS 格式
    """
    import subprocess
    import shutil
    from app.utils.bin_tools import get_ffmpeg_path

    ffmpeg = get_ffmpeg_path()
    if not os.path.isfile(ffmpeg):
        raise HTTPException(status_code=500, detail="FFmpeg 未安装，请先安装 FFmpeg")

    movie_hls_dir = HLS_CACHE_DIR / str(movie_id)
    movie_hls_dir.mkdir(parents=True, exist_ok=True)

    m3u8_path = movie_hls_dir / "playlist.m3u8"

    if m3u8_path.exists() and not force_transcode:
        file_mtime = file_path.stat().st_mtime
        m3u8_mtime = m3u8_path.stat().st_mtime
        if m3u8_mtime > file_mtime:
            return str(m3u8_path)

    codec_info = get_video_codec_info(str(file_path))
    needs_transcode = force_transcode or not is_browser_compatible(codec_info)

    cmd = [
        ffmpeg,
        "-i", str(file_path),
        "-hls_time", "10",
        "-hls_list_size", "0",
        "-hls_flags", "append_list",
        "-y",
    ]

    if needs_transcode:
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "faststart",
        ])
    else:
        cmd.extend([
            "-c:v", "copy",
            "-c:a", "copy",
        ])

    cmd.append(str(m3u8_path))

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8", errors="replace",
            timeout=300
        )
        if result.returncode != 0:
            for f in movie_hls_dir.glob("*"):
                f.unlink()
            raise HTTPException(
                status_code=500,
                detail=f"HLS 切片生成失败: {result.stderr}"
            )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="HLS 切片生成超时")

    return str(m3u8_path)


# ===== HLS 自适应码率（v3.5 新增） =====

HLS_QUALITY_PRESETS = [
    {"name": "1080p", "width": 1920, "height": 1080, "bitrate": 5000, "label": "1080p 高清"},
    {"name": "720p", "width": 1280, "height": 720, "bitrate": 2800, "label": "720p 标清"},
    {"name": "480p", "width": 854, "height": 480, "bitrate": 1400, "label": "480p 流畅"},
]


def _select_adaptive_qualities(codec_info: dict) -> list[dict]:
    """根据原始视频分辨率选择要生成的画质版本"""
    src_height = codec_info.get("height") or 0
    if not src_height:
        return []

    selected = []
    for preset in HLS_QUALITY_PRESETS:
        if src_height >= preset["height"]:
            selected.append(preset)
    return selected


async def generate_hls_master_playlist(movie_id: int, file_path: Path) -> str:
    """生成 HLS 自适应码率 master playlist（v3.5 新增）"""
    import subprocess
    from app.utils.bin_tools import get_ffmpeg_path

    ffmpeg = get_ffmpeg_path()
    if not os.path.isfile(ffmpeg):
        raise HTTPException(status_code=500, detail="FFmpeg 未安装")

    movie_hls_dir = HLS_CACHE_DIR / str(movie_id)
    movie_hls_dir.mkdir(parents=True, exist_ok=True)
    master_path = movie_hls_dir / "master.m3u8"

    if master_path.exists():
        file_mtime = file_path.stat().st_mtime
        master_mtime = master_path.stat().st_mtime
        if master_mtime > file_mtime:
            return str(master_path)

    codec_info = get_video_codec_info(str(file_path))
    qualities = _select_adaptive_qualities(codec_info)

    if not qualities:
        raise HTTPException(
            status_code=400,
            detail="视频分辨率信息获取失败或不支持自适应码率，请使用单码率 HLS"
        )

    n = len(qualities)
    split_outputs = "".join([f"[v{i}]" for i in range(n)])
    filter_complex = f"[0:v]split={n}{split_outputs}"
    for i, q in enumerate(qualities):
        filter_complex += f";[v{i}]scale={q['width']}:{q['height']}[v{i}out]"

    cmd = [
        "ffmpeg",
        "-i", str(file_path),
        "-filter_complex", filter_complex,
    ]

    for i, q in enumerate(qualities):
        cmd.extend([
            f"-map", f"[v{i}out]",
            f"-map", "0:a?",
            f"-c:v:{i}", "libx264",
            f"-preset", "fast",
            f"-crf", "23",
            f"-b:v:{i}", f"{q['bitrate']}k",
            f"-maxrate:v:{i}", f"{int(q['bitrate'] * 1.2)}k",
            f"-bufsize:v:{i}", f"{q['bitrate'] * 2}k",
            f"-c:a:{i}", "aac",
            f"-b:a:{i}", "128k",
        ])

    cmd.extend([
        "-f", "hls",
        "-hls_time", "10",
        "-hls_list_size", "0",
        "-hls_flags", "append_list",
        "-hls_segment_filename", str(movie_hls_dir / "%v" / "segment_%03d.ts"),
        "-master_pl_name", "master.m3u8",
        "-var_stream_map", " ".join([f"v:{i},a:{i}" for i in range(n)]),
        "-y",
        str(movie_hls_dir / "%v" / "playlist.m3u8"),
    ])

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=900,
        )
        if result.returncode != 0:
            raise HTTPException(
                status_code=500,
                detail=f"HLS 自适应码率生成失败: {result.stderr[-500:]}"
            )
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=500, detail="HLS 自适应码率生成超时（15分钟）")

    if not master_path.exists():
        master_content = "#EXTM3U\n#EXT-X-VERSION:6\n"
        for i, q in enumerate(qualities):
            bandwidth = q["bitrate"] * 1000
            master_content += (
                f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},'
                f'RESOLUTION={q["width"]}x{q["height"]},'
                f'NAME="{q["label"]}"\n'
                f'{q["name"]}/playlist.m3u8\n'
            )
        master_path.write_text(master_content, encoding="utf-8")

    return str(master_path)


def get_video_codec_info(file_path: str) -> dict:
    """获取视频文件的编码信息"""
    import subprocess
    import json as _json
    from app.utils.bin_tools import get_tool_path

    ffprobe = get_tool_path("ffprobe")
    if not os.path.isfile(ffprobe):
        return {}

    cmd = [
        ffprobe, "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
        file_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8", errors="replace",
            timeout=30
        )
        if result.returncode != 0:
            return {}

        info = _json.loads(result.stdout)
        video_stream = None
        audio_stream = None

        for stream in info.get('streams', []):
            if stream.get('codec_type') == 'video':
                video_stream = stream
            elif stream.get('codec_type') == 'audio':
                audio_stream = stream

        return {
            'video_codec': video_stream.get('codec_name') if video_stream else None,
            'audio_codec': audio_stream.get('codec_name') if audio_stream else None,
            'width': video_stream.get('width') if video_stream else None,
            'height': video_stream.get('height') if video_stream else None,
            'duration': float(info.get('format', {}).get('duration', 0)),
            'bitrate': int(info.get('format', {}).get('bit_rate', 0)) if info.get('format', {}).get('bit_rate') else None,
        }
    except Exception:
        return {}


def is_browser_compatible(codec_info: dict) -> bool:
    """判断视频编码是否兼容浏览器"""
    video_codec = codec_info.get('video_codec', '').lower()
    audio_codec = codec_info.get('audio_codec', '').lower()

    compatible_video = {'h264', 'avc1', 'vp8'}
    compatible_audio = {'aac', 'mp3', 'opus', 'vorbis'}

    if not video_codec or not audio_codec:
        return False

    return video_codec in compatible_video and audio_codec in compatible_audio


@router.get("/{movie_id}/hls/playlist.m3u8")
async def get_hls_playlist(
    movie_id: int,
    transcode: bool = Query(False, description="是否强制转码为 H.264+AAC"),
    module: str = Query("jav"),
    request: Request = None,
):
    """获取 HLS 播放列表 (.m3u8)"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=404, detail="影片没有关联文件")

    file_path = Path(movie.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    m3u8_path = await generate_hls_m3u8(movie_id, file_path, transcode)

    return FileResponse(
        m3u8_path,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        }
    )


@router.get("/{movie_id}/hls/master.m3u8")
async def get_hls_master_playlist(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取 HLS 自适应码率主播放列表（v3.5 新增）"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=404, detail="影片没有关联文件")

    file_path = Path(movie.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    master_path = await generate_hls_master_playlist(movie_id, file_path)

    return FileResponse(
        master_path,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        }
    )


@router.get("/{movie_id}/hls/qualities")
async def get_hls_qualities(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取影片可用的 HLS 画质列表（v3.5 新增）"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    movie_hls_dir = HLS_CACHE_DIR / str(movie_id)
    master_path = movie_hls_dir / "master.m3u8"

    if not master_path.exists():
        if not movie.file_path:
            return {"movie_id": movie_id, "items": [], "generated": False}
        file_path = Path(movie.file_path)
        if not file_path.exists():
            return {"movie_id": movie_id, "items": [], "generated": False}
        codec_info = get_video_codec_info(str(file_path))
        qualities = _select_adaptive_qualities(codec_info)
        return {
            "movie_id": movie_id,
            "items": qualities,
            "generated": False,
            "hint": "访问 /hls/master.m3u8 触发生成"
        }

    import re as _re
    content = master_path.read_text(encoding="utf-8")
    qualities = []
    current_inf = {}
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = line[len("#EXT-X-STREAM-INF:"):]
            bw = _re.search(r"BANDWIDTH=(\d+)", attrs)
            res = _re.search(r"RESOLUTION=(\d+)x(\d+)", attrs)
            name = _re.search(r'NAME="([^"]+)"', attrs)
            current_inf = {
                "bandwidth": int(bw.group(1)) if bw else 0,
                "width": int(res.group(1)) if res else 0,
                "height": int(res.group(2)) if res else 0,
                "label": name.group(1) if name else "",
            }
        elif line and not line.startswith("#") and current_inf:
            current_inf["url"] = line
            qualities.append(current_inf)
            current_inf = {}

    return {"movie_id": movie_id, "items": qualities, "generated": True}


@router.get("/{movie_id}/codec-info")
async def get_movie_codec_info(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取影片的编码信息"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        raise HTTPException(status_code=404, detail="影片没有关联文件")

    file_path = Path(movie.file_path)
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    codec_info = get_video_codec_info(str(file_path))
    is_compatible = is_browser_compatible(codec_info)

    return {
        "movie_id": movie_id,
        "code": movie.code,
        "codec_info": codec_info,
        "browser_compatible": is_compatible,
        "recommendation": "直接播放" if is_compatible else "建议使用 HLS 转码播放",
    }


@router.get("/{movie_id}/hls/{segment}")
async def get_hls_segment(
    movie_id: int,
    segment: str,
    module: str = Query("jav"),
):
    """获取 HLS 切片文件 (.ts)"""
    if not re.match(r"^segment_\d{3}\.ts$", segment):
        raise HTTPException(status_code=400, detail="无效的切片文件名")

    movie_hls_dir = HLS_CACHE_DIR / str(movie_id)
    segment_path = movie_hls_dir / segment

    if not segment_path.exists():
        raise HTTPException(status_code=404, detail="切片文件不存在")

    return FileResponse(
        segment_path,
        media_type="video/MP2T",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        }
    )


@router.get("/{movie_id}/hls/{quality}/{filename}")
async def get_hls_quality_file(
    movie_id: int,
    quality: str,
    filename: str,
    module: str = Query("jav"),
):
    """获取自适应码率 HLS 的子 playlist 或切片文件（v3.5 新增）"""
    if not re.match(r"^[0-9a-zA-Z]+$", quality):
        raise HTTPException(status_code=400, detail="无效的画质标识")

    is_playlist = filename == "playlist.m3u8"
    is_segment = bool(re.match(r"^segment_\d{3}\.ts$", filename))
    if not (is_playlist or is_segment):
        raise HTTPException(status_code=400, detail="无效的文件名")

    movie_hls_dir = HLS_CACHE_DIR / str(movie_id)
    file_path = movie_hls_dir / quality / filename

    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"{quality}/{filename} 不存在")

    if is_playlist:
        return FileResponse(
            str(file_path),
            media_type="application/vnd.apple.mpegurl",
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-cache",
            }
        )
    return FileResponse(
        str(file_path),
        media_type="video/MP2T",
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=3600",
        }
    )


@router.get("/{movie_id}/related")
async def get_related_movies(
    movie_id: int,
    limit: int = Query(12, ge=1, le=50),
    module: str = Query("jav"),
):
    """获取相关电影推荐（同系列/同演员/同厂商/同类别）

    返回三个推荐区：
    - actor_movies: 演员出演的其他作品（按类别相似度排序）
    - series_movies: 同系列其他作品
    - genre_movies: 同类别其他作品
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    MovieActor = _get_mod_cls(module, "MovieActor")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="电影不存在")

    related_ids = {movie_id}

    def _build_item(m):
        return {
            "id": m.id,
            "code": m.code,
            "title": m.title,
            "release_date": m.release_date,
            "cover_url": m.cover_url,
            "maker": m.maker,
        }

    actor_movies = []
    actor_ids_result = await session.execute(
        select(MovieActor.actor_id).where(MovieActor.movie_id == movie_id)
    )
    actor_id_list = [r[0] for r in actor_ids_result.fetchall()]
    if actor_id_list:
        result = await session.execute(
            select(MovieModel)
            .join(MovieActor, MovieModel.id == MovieActor.movie_id)
            .where(
                MovieActor.actor_id.in_(actor_id_list),
                MovieModel.id != movie_id,
            )
            .order_by(MovieModel.release_date.desc())
            .limit(limit)
        )
        for m in result.scalars().all():
            if m.id not in related_ids:
                related_ids.add(m.id)
                actor_movies.append(_build_item(m))
    elif getattr(movie, "actor", "") or "":
        # 本片在关联表里没有演员行（anime/chinese 等模块演员只存于
        # movies.actor 文本列）⇒ 取首个演员名做 token 边界匹配。
        # 2026-10-04：原为 `LIKE '%name%'`，查 `Anna` 会把
        # `Anna Cherry7` 的影片也推荐进来。
        raw = str(getattr(movie, "actor", ""))
        parts = [p.strip() for p in re.split(r"[,，、/|;；\n]", raw) if p.strip()]
        if parts:
            first_name = parts[0]
            result = await session.execute(
                select(MovieModel)
                .where(
                    actor_name_condition(MovieModel.actor, first_name),
                    MovieModel.id != movie_id,
                )
                .order_by(MovieModel.release_date.desc())
                .limit(limit)
            )
            for m in result.scalars().all():
                if m.id not in related_ids:
                    related_ids.add(m.id)
                    actor_movies.append(_build_item(m))

    series_movies = []
    if movie.series_id:
        result = await session.execute(
            select(MovieModel)
            .where(MovieModel.series_id == movie.series_id, MovieModel.id != movie_id)
            .order_by(MovieModel.release_date.desc())
            .limit(limit)
        )
        for m in result.scalars().all():
            series_movies.append(_build_item(m))

    genre_movies = []
    genre_list = _parse_json_list(movie.genre)
    if genre_list:
        from sqlalchemy import or_
        genre_conditions = [MovieModel.genre.like(f"%{g}%") for g in genre_list[:5]]
        result = await session.execute(
            select(MovieModel)
            .where(
                or_(*genre_conditions),
                MovieModel.id != movie_id,
                ~MovieModel.id.in_(related_ids),
            )
            .order_by(MovieModel.release_date.desc())
            .limit(limit)
        )
        for m in result.scalars().all():
            if m.id not in related_ids:
                related_ids.add(m.id)
                genre_movies.append(_build_item(m))

    return {
        "movie_id": movie_id,
        "actor_movies": actor_movies[:limit],
        "series_movies": series_movies[:limit],
        "genre_movies": genre_movies[:limit],
    }


@router.patch("/{movie_id}")
async def update_movie(
    movie_id: int,
    body: dict = Body(...),
    module: str = Query("jav"),
):
    """更新视频信息

    支持的可写字段:
      - 文本/数字: title, original_title, rating, status, file_path
      - FK/Name 字段: studio (按名称查/建), series (按名称查/建), director, maker
      - JSON 字符串字段: genre (list[str]), tag (list[str]), actors (list[str]),
                          sample_images (list[str])
      - 控制项: code (允许修改, 需唯一), sync_nfo (bool, 默认 true, 修改后回写 movie.nfo)
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    ActorModel = _get_mod_model(module, "actor")
    MovieActor = _get_mod_cls(module, "MovieActor")
    Studio = _get_mod_cls(module, "Studio")
    Series = _get_mod_cls(module, "Series")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    # 文本字段
    for text_field in ("title", "original_title", "title_jp", "plot", "plot_short",
                       "director", "maker", "cover_url", "poster_url", "thumb_url",
                       "trailer_url", "source_url", "release_date"):
        if text_field in body and body[text_field] is not None:
            setattr(movie, text_field, body[text_field] or None)

    # 评分
    if "rating" in body:
        val = body["rating"]
        if val is None or val == "":
            movie.rating = None
        else:
            try:
                r = float(val)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="rating 必须是 0-10 的数字")
            movie.rating = max(0.0, min(10.0, r))

    # 整数字段
    if "duration" in body and body["duration"] is not None:
        try:
            movie.duration = int(body["duration"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="duration 必须是整数")

    # 布尔字段
    for b_field in ("is_mosaic", "is_uncensored", "is_chinese", "is_leak"):
        if b_field in body and body[b_field] is not None:
            setattr(movie, b_field, bool(body[b_field]))

    # 状态
    if "status" in body and body["status"] is not None:
        movie.status = body["status"]

    # 文件路径
    if "file_path" in body:
        movie.file_path = body["file_path"] or None
        if movie.file_path:
            try:
                fp = Path(movie.file_path)
                if fp.exists() and fp.is_file():
                    movie.file_size = fp.stat().st_size
                movie.output_dir = str(fp.parent)
            except Exception:
                pass

    # 番号(允许修改, 需唯一)
    if "code" in body and body["code"] is not None and body["code"] != movie.code:
        new_code = str(body["code"]).strip()
        if not new_code:
            raise HTTPException(status_code=400, detail="code 不能为空")
        existing = await session.scalar(select(MovieModel).where(MovieModel.code == new_code, MovieModel.id != movie_id))
        if existing:
            raise HTTPException(status_code=409, detail=f"番号 {new_code} 已被其他影片占用")
        movie.code = new_code

    # studio(按名称查/建)
    if "studio" in body and body["studio"] is not None:
        studio_name = str(body["studio"]).strip()
        if studio_name:
            existing_studio = await session.scalar(select(Studio).where(Studio.name == studio_name))
            if existing_studio:
                movie.studio_id = existing_studio.id
            else:
                new_studio = Studio(name=studio_name, movie_count=0)
                session.add(new_studio)
                await session.flush()
                movie.studio_id = new_studio.id
        else:
            movie.studio_id = None

    # series(按名称查/建)
    if "series" in body and body["series"] is not None:
        series_name = str(body["series"]).strip()
        if series_name:
            existing_series = await session.scalar(select(Series).where(Series.name == series_name))
            if existing_series:
                movie.series_id = existing_series.id
            else:
                new_series = Series(name=series_name, movie_count=0)
                session.add(new_series)
                await session.flush()
                movie.series_id = new_series.id
        else:
            movie.series_id = None

    # JSON 列表字段
    def _set_json(field_name: str, raw):
        if raw is None:
            setattr(movie, field_name, None)
            return
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    setattr(movie, field_name, json.dumps(parsed, ensure_ascii=False))
                    return
            except Exception:
                pass
            setattr(movie, field_name, json.dumps([s.strip() for s in raw.split(",") if s.strip()], ensure_ascii=False))
            return
        if isinstance(raw, list):
            setattr(movie, field_name, json.dumps(raw, ensure_ascii=False))
            return
        setattr(movie, field_name, json.dumps([str(raw)], ensure_ascii=False))

    if "genre" in body:
        _set_json("genre", body["genre"])
    if "tag" in body:
        _set_json("tag", body["tag"])
    if "sample_images" in body:
        _set_json("sample_images", body["sample_images"])

    # 演员(按名称清空 + 重写 MovieActor)
    actor_names_for_nfo: list[str] = []
    if "actors" in body and body["actors"] is not None:
        raw_actors = body["actors"]
        if isinstance(raw_actors, str):
            try:
                parsed = json.loads(raw_actors)
                if isinstance(parsed, list):
                    raw_actors = parsed
            except Exception:
                raw_actors = [s.strip() for s in raw_actors.split(",") if s.strip()]
        if not isinstance(raw_actors, list):
            raw_actors = []

        await session.execute(sa_delete(MovieActor).where(MovieActor.movie_id == movie_id))

        actor_names_for_nfo = []
        for nm in raw_actors:
            nm = str(nm).strip()
            if not nm: continue
            actor = await session.scalar(select(ActorModel).where(ActorModel.name == nm))
            if not actor:
                actor = ActorModel(name=nm, movie_count=0)
                session.add(actor)
                await session.flush()
            session.add(MovieActor(movie_id=movie_id, actor_id=actor.id))
            actor_names_for_nfo.append(nm)

    # 字段级归属留痕（移植自 peach field_owners）：用户在前端手动编辑的真相字段，
    # 标记为 user:manual，后续自动刮削不再悄悄覆盖这些值。
    try:
        from app.utils.field_owners import OWNED_FIELDS, USER_MANUAL, mark_owner

        edited = [f for f in OWNED_FIELDS if f in body]
        if edited:
            mark_owner(movie, edited, owner=USER_MANUAL)
    except Exception:
        # 归属只是留痕，写失败不应阻断主流程
        pass

    await session.commit()
    await session.refresh(movie)

    # 回写 NFO
    sync_nfo = body.get("sync_nfo", True)
    nfo_status: dict = {"attempted": bool(sync_nfo), "written": False, "path": None, "error": None}
    if sync_nfo:
        try:
            mv = await session.scalar(
                select(MovieModel)
                .where(MovieModel.id == movie_id)
                .options(selectinload(MovieModel.studio_ref), selectinload(MovieModel.series_ref))
            )
            from app.output.nfo import NFOGenerator
            gen = NFOGenerator(output_dir=str(Path(mv.output_dir) if mv.output_dir else (Path(mv.file_path).parent if mv.file_path else "")))
            nfo_path = gen.generate_from_movie(
                movie=mv,
                movie_dir=None,
                kodi_compatible=True,
                actor_names=actor_names_for_nfo if actor_names_for_nfo else None,
            )
            nfo_status["written"] = bool(nfo_path)
            nfo_status["path"] = nfo_path
        except Exception as e:
            nfo_status["error"] = str(e)
            import logging as _lg
            _lg.getLogger(__name__).warning(f"NFO 回写失败: {e}")

    _cache.invalidate("movies:")
    studio_name = None
    series_name = None
    if movie.studio_id:
        studio_name = await session.scalar(select(Studio.name).where(Studio.id == movie.studio_id))
    if movie.series_id:
        series_name = await session.scalar(select(Series.name).where(Series.id == movie.series_id))
    actor_query = (
        select(ActorModel.id, ActorModel.name)
        .join(MovieActor, ActorModel.id == MovieActor.actor_id)
        .where(MovieActor.movie_id == movie_id)
    )
    actor_result = await session.execute(actor_query)
    actors = [ActorBrief(id=row[0], name=row[1]) for row in actor_result.fetchall()]

    resp = MovieResponse(
        id=movie.id,
        code=movie.code,
        title=movie.title,
        title_jp=movie.title_jp,
        studio_id=movie.studio_id,
        studio=studio_name,
        maker=movie.maker,
        series_id=movie.series_id,
        series=series_name,
        director=movie.director,
        release_date=movie.release_date,
        duration=movie.duration,
        rating=movie.rating,
        plot=movie.plot,
        plot_short=movie.plot_short,
        genre=_parse_json_list(movie.genre),
        tag=_parse_json_list(movie.tag),
        cover_url=movie.cover_url,
        poster_url=movie.poster_url,
        thumb_url=movie.thumb_url,
        trailer_url=movie.trailer_url,
        source=movie.source,
        source_url=movie.source_url,
        is_mosaic=getattr(movie, "is_mosaic", None),
        is_chinese=getattr(movie, "is_chinese", None),
        is_uncensored=getattr(movie, "is_uncensored", None),
        is_leak=getattr(movie, "is_leak", None),
        file_path=movie.file_path,
        file_size=movie.file_size,
        sample_images=_parse_sample_images(movie.sample_images),
        status=movie.status,
        actors=actors,
        module_type=module,
    )

    return {"status": "ok", "movie": resp, "nfo_sync": nfo_status}


@router.post("/{movie_id}/reload-nfo")
async def reload_movie_from_nfo(
    movie_id: int,
    module: str = Query("jav"),
):
    """从本地 movie.nfo 重新导入, 全量覆盖 DB 字段."""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    ActorModel = _get_mod_model(module, "actor")
    MovieActor = _get_mod_cls(module, "MovieActor")
    Studio = _get_mod_cls(module, "Studio")
    Series = _get_mod_cls(module, "Series")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    nfo_path = None
    base_dirs = []
    if movie.output_dir:
        base_dirs.append(Path(movie.output_dir))
    if movie.file_path:
        base_dirs.append(Path(movie.file_path).parent)
    for d in base_dirs:
        for name in ("movie.nfo", f"{movie.code}.nfo"):
            p = d / name
            if p.exists():
                nfo_path = p
                break
        if nfo_path:
            break

    if not nfo_path:
        raise HTTPException(
            status_code=404,
            detail=f"未找到 movie.nfo(查过 {[str(d) for d in base_dirs]})",
        )

    from app.importer.nfo_parser import NFOParser
    update_body = NFOParser().parse_to_dict(nfo_path)
    if not update_body:
        raise HTTPException(status_code=400, detail=f"NFO 解析失败: {nfo_path}")

    if "code" in update_body and update_body["code"] != movie.code:
        new_code = str(update_body["code"]).strip()
        existing = await session.scalar(select(MovieModel).where(MovieModel.code == new_code, MovieModel.id != movie_id))
        if existing:
            raise HTTPException(status_code=409, detail=f"番号 {new_code} 已被占用, 跳过覆盖")
        movie.code = new_code

    for f in ("title", "original_title", "title_jp", "plot", "plot_short",
              "director", "maker", "cover_url", "poster_url", "thumb_url",
              "trailer_url", "source_url", "release_date"):
        if f in update_body:
            setattr(movie, f, update_body[f] or None)
    if "duration" in update_body:
        try: movie.duration = int(update_body["duration"])
        except Exception:
            logger.warning("无法解析 duration 字段: %s", update_body["duration"])
    if "rating" in update_body and update_body["rating"] is not None:
        try: movie.rating = max(0.0, min(10.0, float(update_body["rating"])))
        except Exception:
            logger.warning("无法解析 rating 字段: %s", update_body["rating"])

    for name_field, rel in (("studio", "studio_id"), ("series", "series_id")):
        if name_field in update_body:
            v = str(update_body[name_field]).strip()
            if not v:
                setattr(movie, rel, None); continue
            Model = Studio if name_field == "studio" else Series
            existing_obj = await session.scalar(select(Model).where(Model.name == v))
            if existing_obj:
                setattr(movie, rel, existing_obj.id)
            else:
                obj = Model(name=v, movie_count=0)
                session.add(obj); await session.flush()
                setattr(movie, rel, obj.id)

    for json_field in ("genre", "tag"):
        if json_field in update_body:
            v = update_body[json_field]
            if isinstance(v, list):
                setattr(movie, json_field, json.dumps(v, ensure_ascii=False))
            elif v is None:
                setattr(movie, json_field, None)

    for b in ("is_chinese", "is_uncensored", "is_leak"):
        if b in update_body and update_body[b] is not None:
            setattr(movie, b, bool(update_body[b]))

    actor_names: list[str] = []
    if "actors" in update_body:
        raw = update_body["actors"]
        if isinstance(raw, list):
            await session.execute(sa_delete(MovieActor).where(MovieActor.movie_id == movie_id))
            for nm in raw:
                nm = str(nm).strip()
                if not nm: continue
                actor = await session.scalar(select(ActorModel).where(ActorModel.name == nm))
                if not actor:
                    actor = ActorModel(name=nm, movie_count=0)
                    session.add(actor); await session.flush()
                session.add(MovieActor(movie_id=movie_id, actor_id=actor.id))
                actor_names.append(nm)

    await session.commit()
    await session.refresh(movie)

    _cache.invalidate("movies:")

    studio_name = None
    series_name = None
    if movie.studio_id:
        studio_name = await session.scalar(select(Studio.name).where(Studio.id == movie.studio_id))
    if movie.series_id:
        series_name = await session.scalar(select(Series.name).where(Series.id == movie.series_id))

    actor_query = (
        select(ActorModel.id, ActorModel.name)
        .join(MovieActor, ActorModel.id == MovieActor.actor_id)
        .where(MovieActor.movie_id == movie_id)
    )
    actor_result = await session.execute(actor_query)
    actors = [ActorBrief(id=row[0], name=row[1]) for row in actor_result.fetchall()]

    resp = MovieResponse(
        id=movie.id, code=movie.code, title=movie.title, title_jp=movie.title_jp,
        studio_id=movie.studio_id,
        studio=studio_name,
        maker=movie.maker,
        series_id=movie.series_id,
        series=series_name,
        director=movie.director, release_date=movie.release_date, duration=movie.duration,
        rating=movie.rating, plot=movie.plot, plot_short=movie.plot_short,
        genre=_parse_json_list(movie.genre), tag=_parse_json_list(movie.tag),
        cover_url=movie.cover_url, poster_url=movie.poster_url, thumb_url=movie.thumb_url,
        trailer_url=movie.trailer_url, source=movie.source, source_url=movie.source_url,
        is_mosaic=getattr(movie, "is_mosaic", None), is_chinese=getattr(movie, "is_chinese", None), is_uncensored=getattr(movie, "is_uncensored", None),
        is_leak=getattr(movie, "is_leak", None), file_path=movie.file_path, file_size=movie.file_size,
        sample_images=_parse_sample_images(movie.sample_images),
        status=movie.status, actors=actors, module_type=module,
    )
    return {
        "status": "ok",
        "movie": resp,
        "nfo_source": str(nfo_path),
        "applied_fields": sorted(update_body.keys()),
    }


@router.delete("/{movie_id}")
async def delete_movie(
    movie_id: int,
    module: str = Query("jav"),
):
    """删除视频"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    await session.delete(movie)
    await session.commit()
    _cache.invalidate("movies:")

    return {"status": "ok"}


@router.post("/batch-delete")
async def batch_delete_movies(
    ids: list[int],
    module: str = Query("jav"),
):
    """批量删除视频"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    stmt = sa_delete(MovieModel).where(MovieModel.id.in_(ids))
    result = await session.execute(stmt)
    await session.commit()
    _cache.invalidate("movies:")

    return {"status": "ok", "deleted": result.rowcount}


# 各刮削源详情页基地址，用于构造防盗链 Referer
_SOURCE_DETAIL_BASE = {
    "javbus": "https://www.javbus.com",
    "javdb": "https://javdb.com",
    "javdatabase": "https://javdatabase.com",
    "avmoo": "https://avmoo.shop",
    "avsox": "https://avsox.click",
    "fanart": "https://fanart.tv",
}

# DMM 样本图（预览图）直链前缀，用于刮削结果无样图时的兜底来源
_DMM_PIC_RE = re.compile(r"pics\.dmm\.co\.jp/digital/video/([a-z0-9]+)/", re.IGNORECASE)


def _dmm_sample_urls_from_result(result) -> list[str]:
    """从刮削结果中提取 DMM cid，构造 DMM 标准样本图 URL（{cid}jp-1~12.jpg）。

    多来源（javdb/avsox/dmm 等）的封面直链均为 pics.dmm.co.jp，可提取 cid；
    AV联盟 作品详情页同样内嵌该 cid，本质上同源。兜底失败时返回空列表不影响流程。
    """
    cid = None
    for u in (getattr(result, "cover_url", None), getattr(result, "poster_url", None)):
        if u:
            m = _DMM_PIC_RE.search(u)
            if m:
                cid = m.group(1)
                break
    if not cid:
        raw = getattr(result, "raw_data", None) or {}
        if isinstance(raw, dict):
            cid = raw.get("cid")
    if not cid:
        return []
    return [f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}jp-{i}.jpg" for i in range(1, 13)]


def _detail_referer(source: str | None, code: str | None) -> str | None:
    """构造详情页 Referer（如 javbus 需 https://www.javbus.com/{code} 才能下载封面）。"""
    if not source:
        return None
    if source.startswith("http://") or source.startswith("https://"):
        return source
    base = _SOURCE_DETAIL_BASE.get(source)
    if base and code:
        return f"{base}/{code}"
    return None


async def _persist_scraped_media(result, code: str, module: str = "jav", skip_samples: bool = False):
    """下载刮削封面+预览图到规范目录 data/movies/<模块>/<番号>/，并生成 NFO（规则3）。

    注意：落盘目录按电影所属模块（module）决定，而不是按刮削来源站点推断，
    否则无码/fc2/欧美等片会被误写入 jav 目录。

    skip_samples=True 时跳过样本图下载（refill 批量落库用：样本图 12 张串行
    网络下载是 120s 超时的主要卡点，批量任务里交给图片阶段统一处理）。
    """
    import logging
    import re
    logger = logging.getLogger(__name__)
    try:
        from app.output.images import ImageProcessor
        from app.output.nfo import generate_nfo
    except Exception as e:
        logger.warning(f"加载图片/NFO 模块失败: {e}")
        return None, [], None

    safe_code = re.sub(r'[<>:"/\\|?*]', '', code or "movie")
    # 刮削产物统一保存到规范目录 {data_base}/movies/{module}/{code}/（见 media_helpers.py）
    movie_dir = get_movie_local_dir(module, safe_code)
    movie_dir.mkdir(parents=True, exist_ok=True)

    referer = _detail_referer(getattr(result, "source", None), code)
    if not referer:
        cover_url = getattr(result, "cover_url", None)
        if cover_url:
            from urllib.parse import urlparse
            p = urlparse(cover_url)
            if p.scheme and p.netloc:
                referer = f"{p.scheme}://{p.netloc}"

    cover_local = None
    sample_local = []
    try:
        from urllib.parse import urljoin
        raw_cover = getattr(result, "cover_url", None)
        cover_src = raw_cover
        if raw_cover and raw_cover.startswith('/'):
            base = getattr(result, "source", None)
            if base and not base.startswith('/'):
                cover_src = urljoin(base.rstrip('/') + '/', raw_cover.lstrip('/'))

        async with ImageProcessor(str(movie_dir)) as proc:
            if cover_src:
                cover_local = await proc.download_cover(
                    cover_src, str(movie_dir), filename="cover.jpg", referer=referer
                )
            samples = getattr(result, "sample_images", None) or []
            if not samples:
                # 兜底：从封面/DMM cid 构造标准样本图（预览图），扩大预览图来源
                samples = _dmm_sample_urls_from_result(result)
            if samples and not skip_samples:
                from app.config.manager import get_config as _get_cfg
                preview_count = getattr(_get_cfg().scraper, "preview_count", 12)
                sample_local = await proc.download_samples(
                    samples[:preview_count], str(movie_dir), referer=referer
                )
        try:
            generate_nfo(result, str(movie_dir))
        except Exception as e:
            logger.warning(f"NFO 生成失败({code}): {e}")
    except Exception as e:
        logger.warning(f"刮削图片下载失败({code}): {e}")
    return cover_local, sample_local, str(movie_dir)


async def _apply_scrape_result(session, movie, result, module: str = "jav", skip_samples: bool = False) -> dict:
    """将刮削结果落地到 movie 记录（字段 + 封面/预览图 + 演员 + NFO 引用）。

    被 scrape_movie 与 scrape_by_code 共用。调用方需自行 commit 前保证 movie 已存在于 session。
    skip_samples=True 时跳过样本图下载（refill 批量落库优化，见 _persist_scraped_media）。
    """
    MovieActor = _get_mod_cls(module, "MovieActor")
    Studio = _get_mod_cls(module, "Studio")
    Series = _get_mod_cls(module, "Series")
    ActorModel = _get_mod_model(module, "actor")

    if not (result and result.is_valid()):
        return {"status": "failed", "message": "刮削失败，未找到匹配数据"}

    cover_local, sample_local, movie_dir = await _persist_scraped_media(result, movie.code, module, skip_samples=skip_samples)
    if movie_dir:
        movie.output_dir = movie_dir

    if result.title:
        movie.title = result.title
    if result.original_title:
        movie.original_title = result.original_title
    if result.studio:
        studio_obj = await session.scalar(select(Studio).where(Studio.name == result.studio))
        if studio_obj:
            movie.studio_id = studio_obj.id
        else:
            new_studio = Studio(name=result.studio, movie_count=0)
            session.add(new_studio)
            await session.flush()
            movie.studio_id = new_studio.id
    if result.series:
        # 同步写 series 文本列：jav 系列聚合（jav_series.py）按文本列分组，
        # 此前只写 series_id 外键导致批量补图后系列仍为空
        movie.series = result.series
        series_obj = await session.scalar(select(Series).where(Series.name == result.series))
        if series_obj:
            movie.series_id = series_obj.id
        else:
            new_series = Series(name=result.series, movie_count=0)
            session.add(new_series)
            await session.flush()
            movie.series_id = new_series.id
    if result.directors:
        movie.director = result.directors[0]
    if result.release_date:
        movie.release_date = result.release_date
    if result.duration:
        movie.duration = result.duration
    if result.rating is not None:
        movie.rating = result.rating
    if result.plot:
        movie.plot = result.plot
    if result.genres:
        movie.genre = json.dumps(result.genres, ensure_ascii=False)
    if result.cover_url:
        movie.cover_url = cover_local or result.cover_url
    if result.poster_url:
        movie.poster_url = cover_local or result.poster_url
    if cover_local:
        movie.thumb_url = cover_local
    if result.trailer_url:
        movie.trailer_url = result.trailer_url
    if result.source:
        movie.source = result.source
    if result.is_uncensored is not None:
        movie.is_uncensored = result.is_uncensored
    if result.is_mosaic is not None:
        movie.is_mosaic = result.is_mosaic
    if result.is_chinese is not None:
        movie.is_chinese = result.is_chinese
    if result.sample_images:
        movie.sample_images = json.dumps(sample_local or result.sample_images, ensure_ascii=False)

    # 兜底：若爬虫未从详情页提取出 is_chinese/is_uncensored（如 JavDB 不写 is_chinese），
    # 从视频文件名/目录名后缀（[中字] / -C / -UC / -无码 等）补全。仅作加法（True→True），
    # 绝不覆盖爬虫已识别的 True 为 False。
    try:
        from app.tasks.base_scanner import detect_version_flags
        _name_candidates: list[str] = []
        if getattr(movie, "file_path", None):
            fp = str(movie.file_path)
            _name_candidates.append(fp)
            parent = Path(fp).parent.name if "/" in fp.replace("\\", "/") or "\\" in fp else ""
            if parent:
                _name_candidates.append(parent)
        if getattr(movie, "code", None):
            _name_candidates.append(str(movie.code))
        for cand in _name_candidates:
            try:
                flags = detect_version_flags(cand)
            except Exception:
                continue
            if not movie.is_chinese and flags.get("is_chinese"):
                movie.is_chinese = True
            if not movie.is_uncensored and flags.get("is_uncensored"):
                movie.is_uncensored = True
            if not getattr(movie, "is_leak", None) and flags.get("is_leak"):
                movie.is_leak = True
            if not getattr(movie, "is_4k", None) and flags.get("is_4k"):
                movie.is_4k = True
            # 🔴 2026-10-22：高清无码 LTX（-LTX / -C-LTX）
            if not getattr(movie, "is_hd_uncensored", None) and flags.get("is_hd_uncensored"):
                movie.is_hd_uncensored = True
                if movie.is_mosaic is not False:
                    movie.is_mosaic = False
    except Exception:
        pass

    # 外挂字幕兜底（移植 ref114-amane）：同目录存在 .srt/.ass/.ssa/.vtt/.sub
    # （同名或「视频名.语言」形式）⇒ 视为中字版。文件名无 -C/-UC 标记但目录
    # 带字幕的片（JAV 有码库大量存在），靠这里在补刮/改刮时补判定。
    if not movie.is_chinese and getattr(movie, "file_path", None):
        try:
            from app.tasks.base_scanner import find_external_subtitle

            if find_external_subtitle(movie.file_path, movie.code):
                movie.is_chinese = True
        except Exception:
            pass

    # 演员库只保留女演员：用源站标记的男演员 + 持久化男演员名单过滤
    from app.utils.actor_gender import filter_female_only

    raw_actor_names = list(result.all_actors) if result.all_actors else [
        a.name for a in (result.actors or []) if getattr(a, "name", None)
    ]
    actor_names = filter_female_only(
        raw_actor_names, male_actors=getattr(result, "male_actors", None)
    )
    # 源站此番号的男演员写入持久化名单，供后续无标记来源复用
    try:
        from app.utils.actor_gender import add_male_actors

        add_male_actors(getattr(result, "male_actors", None) or [])
    except Exception:
        pass
    if actor_names:
        await session.execute(
            sa_delete(MovieActor).where(MovieActor.movie_id == movie.id)
        )
        for actor_name in actor_names:
            if not actor_name or actor_name.strip() in ("佚名", ""):
                continue
            actor_obj = await session.scalar(
                select(ActorModel).where(ActorModel.name == actor_name.strip())
            )
            if not actor_obj:
                actor_obj = ActorModel(name=actor_name.strip())
                session.add(actor_obj)
                await session.flush()
            session.add(MovieActor(movie_id=movie.id, actor_id=actor_obj.id))

    movie.status = "scraped"
    movie.scraped_at = datetime.now()
    return {"status": "ok", "message": "刮削成功", "source": result.source}


# ===== NFO 缓存刮削辅助 =====

def _scrape_result_from_nfo(nfo_path: str, code: str):
    """从 NFO 文件构造 ScrapeResult（作为外部刮削的缓存替代，避免重复请求外部站点）"""
    from app.importer.nfo_parser import NFOParser
    from app.crawlers.base import ScrapeResult, ActorInfo

    parser = NFOParser()
    nfo_data = parser.parse_to_dict(nfo_path)
    if not nfo_data:
        return None

    title = nfo_data.get("title") or code
    if not title:
        return None

    genres = []
    gv = nfo_data.get("genre")
    if isinstance(gv, str):
        try:
            genres = json.loads(gv)
        except Exception:
            genres = [g.strip() for g in gv.split(",") if g.strip()]
    elif isinstance(gv, list):
        genres = gv

    tags = []
    tv = nfo_data.get("tag")
    if isinstance(tv, str):
        try:
            tags = json.loads(tv)
        except Exception:
            tags = [t.strip() for t in tv.split(",") if t.strip()]
    elif isinstance(tv, list):
        tags = tv

    si = nfo_data.get("sample_images")
    sample_images = si if isinstance(si, list) else []

    raw_actors = nfo_data.get("actors") or []
    if isinstance(raw_actors, str):
        raw_actors = [a.strip() for a in raw_actors.split(",") if a.strip()]
    actors = [ActorInfo(name=str(a)) for a in raw_actors if a]

    dv = nfo_data.get("director")
    if isinstance(dv, str):
        directors = [d.strip() for d in dv.split(",") if d.strip()]
    elif isinstance(dv, list):
        directors = dv
    else:
        directors = []

    release_date = None
    rd = nfo_data.get("release_date")
    if rd:
        if isinstance(rd, str):
            from datetime import datetime as _dt
            for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
                try:
                    release_date = _dt.strptime(rd, fmt).date()
                    break
                except Exception:
                    pass

    return ScrapeResult(
        code=code,
        title=title,
        source="nfo_cache",
        original_title=nfo_data.get("original_title") or nfo_data.get("title_jp"),
        studio=nfo_data.get("studio"),
        maker=nfo_data.get("maker"),
        series=nfo_data.get("series"),
        release_date=release_date,
        duration=nfo_data.get("duration"),
        plot=nfo_data.get("plot") or nfo_data.get("plot_short"),
        genres=genres,
        tags=tags,
        actors=actors,
        all_actors=[a.name for a in actors],
        directors=directors,
        is_mosaic=nfo_data.get("is_mosaic"),
        is_uncensored=nfo_data.get("is_uncensored"),
        is_chinese=nfo_data.get("is_chinese"),
        cover_url=nfo_data.get("cover_url"),
        poster_url=nfo_data.get("poster_url"),
        trailer_url=nfo_data.get("trailer_url"),
        sample_images=sample_images,
        rating=nfo_data.get("rating"),
        confidence=0.9,
        is_exact_match=True,
    )


async def _try_scrape_from_nfo(movie) -> Optional[dict]:
    """尝试从已有 NFO 读取刮削结果 → 返回 ScrapeResult 或 None"""
    from app.config.manager import get_config

    candidates = []
    # 优先规范目录 data/movies/{module}/{code}/
    module_name = _source_to_module(getattr(movie, "source", None) or "")
    code = getattr(movie, "code", None)
    if code:
        standard_dir = get_movie_local_dir(module_name, code)
        candidates.append(standard_dir)
    if getattr(movie, "output_dir", None):
        od = Path(movie.output_dir)
        if od not in candidates:
            candidates.append(od)
    try:
        cfg_dir = Path(get_config().scraper.output_dir)
        if cfg_dir not in candidates:
            candidates.append(cfg_dir)
    except Exception:
        pass

    for base in candidates:
        nfo_path = base / "movie.nfo"
        if nfo_path.exists():
            return _scrape_result_from_nfo(str(nfo_path), movie.code)
    return None


@router.post("/scrape-by-code")
async def scrape_by_code(
    code: str = Body(..., embed=True, description="番号"),
    sources: Optional[list[str]] = Body(None, embed=True, description="指定刮削来源站点"),
    force: bool = Body(False, embed=True, description="跳过 NFO 缓存，强制从外部站点重新刮削"),
    module: str = Query("jav"),
):
    """
    按番号刮削并写入/更新影片库

    优先复用对比页「未更新」列表中缺失的影片：刮削成功后创建或更新 Movie 记录，
    并下载封面与预览图（extrafanart）到服务端目录。

    默认优先从已有 movie.nfo 读取缓存（避免重复请求外部站点被限流）。
    """
    from app.scraper.engine import ScraperEngine
    from app.scraper.number import normalize_number

    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    norm = normalize_number(code)
    movie = await session.scalar(select(MovieModel).where(MovieModel.code == code))
    if movie is None and norm != code:
        movie = await session.scalar(select(MovieModel).where(MovieModel.code == norm))

    if not force and movie is not None:
        nfo_result = await _try_scrape_from_nfo(movie)
        if nfo_result:
            resp = await _apply_scrape_result(session, movie, nfo_result, module)
            if resp["status"] == "ok":
                await session.commit()
                await session.refresh(movie)
                _cache.invalidate("movies:")
                resp["movie_id"] = movie.id
                resp["code"] = code
                resp["source"] = "nfo_cache"
                resp["message"] = "从 NFO 缓存恢复（未请求外部站点）"
            return resp

    engine = ScraperEngine()
    try:
        result = await engine.scrape_number(code, sources=sources)
    except Exception as e:
        return {"status": "error", "message": f"刮削过程中发生错误: {str(e)}"}

    if not (result and result.is_valid()):
        return {"status": "failed", "message": "刮削失败，未找到匹配数据", "code": code}

    if movie is None:
        if norm != code:
            movie = await session.scalar(select(MovieModel).where(MovieModel.code == norm))
    if movie is None:
        try:
            movie = MovieModel(code=code)
            session.add(movie)
            await session.flush()
        except IntegrityError:
            await session.rollback()
            movie = await session.scalar(select(MovieModel).where(MovieModel.code == code))
            if movie is None and norm != code:
                movie = await session.scalar(select(MovieModel).where(MovieModel.code == norm))
            if movie is None:
                return {"status": "error", "message": f"创建影片记录失败（code={code}）", "code": code}

    resp = await _apply_scrape_result(session, movie, result, module)
    if resp["status"] == "ok":
        await session.commit()
        await session.refresh(movie)
        _cache.invalidate("movies:")
        resp["movie_id"] = movie.id
        resp["code"] = code
    return resp


@router.post("/{movie_id}/scrape")
async def scrape_movie(
    movie_id: int,
    force: bool = Query(False, description="跳过 NFO 缓存，强制从外部站点重新刮削"),
    module: str = Query("jav"),
):
    """
    刮削单个电影的元数据

    默认优先从已有 movie.nfo 读取缓存数据（避免重复请求外部站点被限流）。
    传 force=true 可强制从外部站点重新刮削。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    if not movie.code:
        raise HTTPException(status_code=400, detail="视频没有番号，无法刮削")

    from app.scraper.engine import ScraperEngine
    from datetime import datetime

    if not force:
        nfo_result = await _try_scrape_from_nfo(movie)
        if nfo_result:
            resp = await _apply_scrape_result(session, movie, nfo_result, module)
            if resp["status"] == "ok":
                await session.commit()
                await session.refresh(movie)
                _cache.invalidate("movies:")
                resp["source"] = "nfo_cache"
                resp["message"] = "从 NFO 缓存恢复（未请求外部站点）"
            return resp

    engine = ScraperEngine()

    try:
        result = await engine.scrape_number(movie.code)

        resp = await _apply_scrape_result(session, movie, result, module)
        if resp["status"] == "ok":
            await session.commit()
            await session.refresh(movie)
            _cache.invalidate("movies:")
            resp["source"] = "external"

        return resp

    except Exception as e:
        return {
            "status": "error",
            "message": f"刮削过程中发生错误: {str(e)}",
        }


def _movie_dir_has_media(module: str, code: str) -> bool:
    """判断规范目录 data/movies/{module}/{code}/ 是否已有图片（封面/预览图）。

    用于「缺图电影」筛选：目录下存在任意 jpg/png/webp 即视为有图。
    """
    try:
        movie_dir = get_movie_local_dir(module, code or "")
        if movie_dir.is_dir():
            for f in movie_dir.iterdir():
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    return True
    except Exception:
        pass
    return False


# 兜底来源：主来源链无结果或仅有元数据无封面时，再补一轮的源。
# 🔴 2026-10-05 改为走 canon 辅助序。旧硬编码 ["javdb","avmoo","avsox","dmm_web"]
#    有三个问题：① 含 canon 源序里**不存在**的 avsox；② 漏掉主力源
#    javmenu/javmost/javbus（刮到了元数据却没封面时，这些源根本不会被试）；
#    ③ 与 jav_routes.py 里另一份内联副本各自维护，容易漂移。
#: canon 源序之外的野生源：不在 canon 里但实测能出封面，删掉属能力倒退。
_WILDCARD_REFILL_SOURCES = ("avsox",)


def _refill_fallback_sources(code: str) -> list[str]:
    """无封面兜底轮要试的源：canon 完整序 + 野生源，按 canon 顺序追加。

    用 canon 序而不是固定 4 源，才能在「刮到了元数据但没封面」这种场景下
    也覆盖到 javmenu / javmost / javbus 等主力源。
    """
    from app.scraper.canon import source_order_for
    base = list(source_order_for(code))
    return base + [s for s in _WILDCARD_REFILL_SOURCES if s not in base]



@router.post("/scrape-media-refill")
async def scrape_media_refill(
    background_tasks: BackgroundTasks,
    module: str = Query("jav", description="模块库"),
    movie_ids: Optional[list[int]] = Body(
        None, description="指定电影 ID；不传则自动筛选「已刮削但缺封面/预览图」的影片"
    ),
    limit: int = Body(50, ge=1, le=200, description="自动筛选时的最大处理数量"),
    sources: Optional[list[str]] = Body(
        None, description="指定刮削来源站点（默认走模块完整来源链）"
    ),
):
    """批量补刮（v3.5）：对缺封面/预览图的影片完整重刮并下载图片

    - 指定 movie_ids 时只处理指定影片；
    - 否则自动筛选 status=scraped 且规范目录无图片的影片（limit 限量，分批调用）；
    - 每部走完整引擎刮削（多源并发 + merger 合并），结果仍无封面时用兑底来源重试一轮；
    - 后台任务执行，立即返回排队数量。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    try:
        if movie_ids:
            result = await session.execute(
                select(MovieModel).where(MovieModel.id.in_(movie_ids))
            )
            candidates = result.scalars().all()
        else:
            result = await session.execute(
                select(MovieModel)
                .where(
                    MovieModel.status == "scraped",
                    MovieModel.code.is_not(None),
                )
                .order_by(MovieModel.scraped_at.desc())
            )
            candidates = []
            for m in result.scalars():
                if not m.code:
                    continue
                has_img = _movie_dir_has_media(module, m.code)
                has_cover_db = bool(
                    getattr(m, "cover_url", None) or getattr(m, "poster_url", None)
                )
                # 缺图判定：目录无图，或 DB 只有远程/空封面（未成功落盘）
                if not has_img or not has_cover_db:
                    candidates.append(m)
                if len(candidates) >= limit:
                    break
    finally:
        await session.close()

    if not candidates:
        return {"status": "ok", "message": "没有需要补刮的影片", "total": 0, "queued": 0}

    pending = [(m.id, m.code) for m in candidates]

    async def _run():
        from app.scraper.engine import ScraperEngine
        engine = ScraperEngine()
        success = 0
        no_source = 0
        failed = 0
        for mid, code in pending:
            result = None
            try:
                result = await engine.scrape_number(code, sources=sources, module=module)
                if not (result and result.is_valid()):
                    no_source += 1
                    continue
                if not getattr(result, "cover_url", None):
                    # 兑底：主来源无封面时用常见站点再补一轮
                    fallback = await engine.scrape_number(
                        code, sources=_refill_fallback_sources(code), module=module
                    )
                    if fallback and fallback.is_valid() and fallback.cover_url:
                        result = fallback
            except Exception as e:
                logger.debug(f"补刮失败 {code}: {e}")

            if not (result and result.is_valid()):
                failed += 1
                continue

            s = await get_module_session(module)
            try:
                m = await s.get(MovieModel, mid)
                if m is None:
                    failed += 1
                    continue
                resp = await _apply_scrape_result(s, m, result, module)
                if resp["status"] == "ok":
                    await s.commit()
                    _cache.invalidate("movies:")
                    success += 1
                else:
                    await s.rollback()
                    failed += 1
            except Exception as e:
                await s.rollback()
                logger.debug(f"补刮落库失败 {code}: {e}")
                failed += 1
            finally:
                await s.close()
        logger.info(f"缺图批量补刮完成({module}): 成功 {success}, 无数据 {no_source}, 失败 {failed}")

    background_tasks.add_task(_run)
    return {
        "status": "ok",
        "message": f"已排队补刮 {len(pending)} 部影片（后台执行）",
        "total": len(pending),
        "queued": len(pending),
    }


# ============================================
# 重新下载图片（单部影片）
# ============================================
# _is_image_broken 已上移为 app.utils.media_helpers 公共函数，此处直接复用。

def _pick_screenshot_sec(duration: float) -> int:
    """根据视频时长挑选一帧截屏点（10% 处，避开前 5 秒片头黑屏）"""
    if duration <= 0:
        return 10
    target = max(10, int(duration * 0.10))
    target = min(target, int(duration * 0.5) if duration > 60 else int(duration) - 1)
    return max(5, target)


@router.post("/{movie_id}/refill-images")
async def refill_movie_images(
    movie_id: int,
    background_tasks: BackgroundTasks,
    module: str = Query("jav", description="模块库"),
    force: bool = Query(False, description="强制重新下载（即使本地图片看起来完好）"),
):
    """单部影片重新下载图片（封面/背景图/缩略图）

    流程：
    1. 删除本地已存在但损坏/不完整的图片
    2. 重新跑刮削（强制）获取最新封面/背景图 URL
    3. 兑底来源（javdb/avmoo/avsox/dmm_web）补一轮
    4. 重新落盘到 data/movies/{module}/{code}/poster.jpg 等

    后台执行，立即返回 202。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    try:
        movie = await session.get(MovieModel, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")
        if not movie.code:
            raise HTTPException(status_code=400, detail="影片没有番号，无法重新刮削图片")

        code = movie.code

        # 快照 DB 里的远程封面 URL（后台任务运行时 session 已关闭，
        # 避免访问已释放的 ORM 对象触发 lazy load 报错）
        db_cover_url = getattr(movie, "cover_url", None) or getattr(movie, "poster_url", None)

        # 先检查本地图片状态，方便接口返回
        safe_code = re.sub(r'[<>:"/\\|?*]', '', code)
        movie_dir = get_movie_local_dir(module, safe_code)
        broken_files: list[str] = []
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "cover.jpg"):
            p = movie_dir / name
            if p.exists() and _is_image_broken(p):
                broken_files.append(name)

        async def _run():
            from app.scraper.engine import ScraperEngine
            from app.utils.media_helpers import (
                ensure_movie_media_local,
                crop_cover_to_portrait,
            )

            try:
                # 1) 先删除损坏/不完整的本地图片
                if force or broken_files:
                    for name in ("poster.jpg", "fanart.jpg", "thumb.jpg", "cover.jpg"):
                        p = movie_dir / name
                        if p.exists() and (force or _is_image_broken(p)):
                            try:
                                p.unlink()
                            except Exception:
                                pass

                # 2) 强制重刮获取最新 URL
                engine = ScraperEngine()
                result = await engine.scrape_number(code, module=module)
                if result and result.is_valid() and not getattr(result, "cover_url", None):
                    # 兑底来源再补一轮
                    fb = await engine.scrape_number(
                        code, sources=_refill_fallback_sources(code), module=module
                    )
                    if fb and fb.is_valid() and fb.cover_url:
                        result = fb

                cover_url = None
                fanart_url = None
                thumb_url = None
                referer = None
                if result and result.is_valid():
                    cover_url = getattr(result, "cover_url", None) or getattr(result, "poster_url", None)
                    fanart_url = getattr(result, "fanart_url", None)
                    thumb_url = getattr(result, "thumb_url", None)
                    referer = _detail_referer(getattr(result, "source", None), code)

                # 3) 刮削拿不到图时，回退到 DB 里已有的远程 URL。
                #    「图片没下载完」的根源是网络中断，来源 URL 本身往往有效，
                #    直接用它重下一次即可修复，无需依赖刮削引擎。
                if not cover_url:
                    cover_url = db_cover_url
                if not referer and cover_url:
                    from urllib.parse import urlparse
                    p = urlparse(cover_url)
                    if p.scheme and p.netloc:
                        referer = f"{p.scheme}://{p.netloc}"

                if not cover_url:
                    logger.info(f"重新下载图片 {code}：无可用封面 URL（刮削与 DB 均无）")
                    return

                # 4) 落盘（fanart/thumb 缺省时复用封面 URL 兜底）
                await ensure_movie_media_local(
                    module_name=module,
                    code=code,
                    cover_url=cover_url,
                    fanart_url=fanart_url or cover_url,
                    thumb_url=thumb_url or cover_url,
                    referer=referer,
                )

                # 5) 封面裁剪为竖版 2:3 人物海报（横向大图/过窄图就地主裁）
                from app.utils.media_helpers import get_movie_cover_path
                crop_cover_to_portrait(get_movie_cover_path(module, safe_code))

                # 6) 同步更新数据库 cover_url
                async with await get_module_session(module) as s:
                    m = await s.get(MovieModel, movie_id)
                    if m is not None:
                        if cover_url:
                            m.cover_url = cover_url
                            m.poster_url = cover_url
                        await s.commit()
                _cache.invalidate("movies:")
                logger.info(f"重新下载图片 {code} 完成")
            except Exception as e:
                logger.warning(f"重新下载图片失败 {code}: {e}")

        background_tasks.add_task(_run)
        return {
            "status": "ok",
            "message": f"影片 {code} 图片重新下载已启动（后台执行）",
            "code": code,
            "broken_files": broken_files,
            "force": force,
        }
    finally:
        await session.close()


# ============================================
# 视频截图生成海报（单部影片）
# ============================================

@router.post("/{movie_id}/generate-poster")
async def generate_movie_poster(
    movie_id: int,
    module: str = Query("jav", description="模块库"),
    overwrite: bool = Query(False, description="是否覆盖已有 poster.jpg"),
):
    """从视频文件截取一帧作为海报（poster.jpg）

    适用场景：素人/无码影片无封面时，从视频 10% 位置截取一帧。
    优先从 movie.file_path 截取；若 file_path 为空但有规范目录，则在目录内搜索视频。
    """
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    try:
        movie = await session.get(MovieModel, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        code = movie.code or ""
        safe_code = re.sub(r'[<>:"/\\|?*]', '', code)
        movie_dir = get_movie_local_dir(module, safe_code)
        movie_dir.mkdir(parents=True, exist_ok=True)
        poster_path = movie_dir / "poster.jpg"

        if poster_path.exists() and not overwrite:
            return {
                "status": "skipped",
                "message": "已存在 poster.jpg（未覆盖）",
                "code": code,
                "poster": str(poster_path),
            }

        # 定位视频文件
        video_path: Path | None = None
        if movie.file_path and Path(movie.file_path).exists():
            video_path = Path(movie.file_path)
        else:
            # 在 movie_dir 或其同目录找视频
            candidates: list[Path] = []
            if movie_dir.exists():
                for ext in _VIDEO_EXTENSIONS:
                    candidates += list(movie_dir.glob(f"*{ext}"))
                    candidates += list(movie_dir.glob(f"*.{ext.upper()}"))
            # 也尝试从规范目录的同 parent 找（即 "原视频" 所在目录）
            if movie.file_path:
                fp_dir = Path(movie.file_path).parent
                if fp_dir.exists():
                    for ext in _VIDEO_EXTENSIONS:
                        candidates += list(fp_dir.glob(f"*{ext}"))
                        candidates += list(fp_dir.glob(f"*.{ext.upper()}"))
            # 去重，取第一个
            seen = set()
            for c in candidates:
                if str(c) not in seen:
                    seen.add(str(c))
                    video_path = c
                    break

        if not video_path or not video_path.exists():
            raise HTTPException(
                status_code=404,
                detail="未找到视频文件，请确认该影片已关联 file_path 或在规范目录/影片目录中有视频",
            )

        # 用 ffmpeg 截图
        from app.utils.bin_tools import get_ffmpeg_path, get_ffprobe_path
        ffmpeg = get_ffmpeg_path()
        if not os.path.isfile(ffmpeg):
            raise HTTPException(status_code=500, detail="ffmpeg 未安装或不可用")

        # 获取时长
        ffprobe = get_ffprobe_path()
        duration = 0.0
        if os.path.isfile(ffprobe):
            try:
                import subprocess
                proc = subprocess.run(
                    [
                        ffprobe, "-v", "quiet",
                        "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1",
                        str(video_path),
                    ],
                    capture_output=True, text=True, timeout=15,
                )
                if proc.returncode == 0:
                    duration = float(proc.stdout.strip() or 0)
            except Exception:
                duration = 0.0

        ss = _pick_screenshot_sec(duration)

        # 截取一帧
        import subprocess
        tmp_path = poster_path.with_suffix(".tmp.jpg")
        try:
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-ss", str(ss),
                    "-i", str(video_path),
                    "-frames:v", "1",
                    "-q:v", "2",  # 高质量
                    "-vf", "scale=1280:-1",  # 海报宽度 1280，长边等比
                    "-y",
                    str(tmp_path),
                ],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 2000:
                raise HTTPException(
                    status_code=500,
                    detail=f"ffmpeg 截图失败: {proc.stderr[:200] if proc.stderr else '未知错误'}",
                )
            tmp_path.replace(poster_path)

            # 截图通常为横向画面，裁剪为竖版 2:3 人物海报（人脸优先/左裁兜底）
            try:
                from app.utils.media_helpers import crop_cover_to_portrait
                crop_cover_to_portrait(poster_path)
            except Exception:
                pass
        except HTTPException:
            if tmp_path.exists():
                try: tmp_path.unlink()
                except Exception: pass
            raise
        except subprocess.TimeoutExpired:
            if tmp_path.exists():
                try: tmp_path.unlink()
                except Exception: pass
            raise HTTPException(status_code=500, detail="ffmpeg 截图超时")
        except Exception as e:
            if tmp_path.exists():
                try: tmp_path.unlink()
                except Exception: pass
            raise HTTPException(status_code=500, detail=f"截图异常: {e}")

        # 同步更新数据库
        movie.poster_url = None  # 标记为本地生成，清空远程链接
        movie.cover_url = None
        await session.commit()
        _cache.invalidate("movies:")

        return {
            "status": "ok",
            "message": f"已从视频 {ss}s 处截取海报",
            "code": code,
            "poster": str(poster_path),
            "video": str(video_path),
            "screenshot_at_sec": ss,
            "duration": duration,
        }
    finally:
        await session.close()


@router.get("/{movie_id}", response_model=MovieResponse)
async def get_movie(
    movie_id: int,
    module: str = Query("jav"),
):
    """获取视频详情（含演员列表）—— 带 30 秒缓存"""
    session = await get_module_session(module)
    MovieModel = _get_mod_model(module, "movie")
    ActorModel = _get_mod_model(module, "actor")
    MovieActor = _get_mod_cls(module, "MovieActor")
    Studio = _get_mod_cls(module, "Studio")
    Series = _get_mod_cls(module, "Series")
    Tag = _get_mod_cls(module, "Tag")
    MovieTag = _get_mod_cls(module, "MovieTag")

    cache_key = f"movies:detail:{module}:{movie_id}"
    cached = _cache.get(cache_key, ttl=30)
    if cached is not None:
        return cached

    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="视频不存在")

    actor_query = (
        select(ActorModel.id, ActorModel.name)
        .join(MovieActor, ActorModel.id == MovieActor.actor_id)
        .where(MovieActor.movie_id == movie_id)
    )
    actor_result = await session.execute(actor_query)
    actors = [ActorBrief(id=row[0], name=row[1]) for row in actor_result.fetchall()]

    # MovieActor 关联表可能为空（JAV 等模块演员只以 movie.actor 文本存储）→
    # 从文本解析出完整演员名单供详情页展示；无关联 id 时前端按名字模糊跳转。
    actor_names: list[str] = []
    raw_actor_text = getattr(movie, "actor", "") or ""
    if raw_actor_text:
        for chunk in re.split(r"[,，、/|;；\n]", str(raw_actor_text)):
            name = chunk.strip()
            if name and name not in actor_names:
                actor_names.append(name)

    studio_name = None
    series_name = None
    lookup_ids = {}
    if movie.studio_id:
        lookup_ids["studio"] = movie.studio_id
    if movie.series_id:
        lookup_ids["series"] = movie.series_id
    if lookup_ids:
        name_result = await session.execute(
            select(Studio.id, Studio.name).where(Studio.id.in_(
                [v for v in lookup_ids.values() if v]
            ))
        )
        name_map = {row[0]: row[1] for row in name_result.fetchall()}
        if movie.studio_id:
            studio_name = name_map.get(movie.studio_id)
        if movie.series_id and movie.series_id in name_map:
            series_name = name_map.get(movie.series_id)

    tag_query = (
        select(Tag.id, Tag.name, Tag.is_user)
        .join(MovieTag, MovieTag.tag_id == Tag.id)
        .where(MovieTag.movie_id == movie_id)
    )
    tag_result = await session.execute(tag_query)
    tags = [
        TagBrief(id=row[0], name=row[1], is_user=bool(row[2]))
        for row in tag_result.fetchall()
    ]

    resp = MovieResponse(
        id=movie.id,
        code=movie.code,
        title=movie.title,
        original_title=movie.original_title,
        title_jp=movie.title_jp,
        studio_id=movie.studio_id,
        studio=studio_name,
        maker=movie.maker,
        series_id=movie.series_id,
        series=series_name,
        director=movie.director,
        release_date=movie.release_date,
        duration=movie.duration,
        rating=movie.rating,
        plot=movie.plot,
        plot_short=movie.plot_short,
        genre=_parse_json_list(movie.genre),
        tag=_parse_json_list(movie.tag),
        cover_url=movie.cover_url,
        poster_url=movie.poster_url,
        thumb_url=movie.thumb_url,
        trailer_url=movie.trailer_url,
        source=movie.source,
        source_url=movie.source_url,
        is_uncensored=getattr(movie, "is_uncensored", None),
        is_mosaic=getattr(movie, "is_mosaic", None),
        is_chinese=getattr(movie, "is_chinese", None),
        is_leak=getattr(movie, "is_leak", None),
        file_path=movie.file_path,
        file_size=movie.file_size,
        sample_images=_parse_sample_images(movie.sample_images),
        play_count=movie.play_count or 0,
        last_played_at=movie.last_played_at.isoformat() if movie.last_played_at else None,
        status=movie.status,
        actors=actors,
        actor_names=actor_names,
        tags=tags,
        module_type=module,
    )
    _cache.set(cache_key, resp)
    return resp
