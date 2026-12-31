"""
JAV 有码模块 API 路由

包含：
- 只读端点（列表/详情）
- 刮削端点（单部/批量/自动）
- NFO 导入端点
"""

import asyncio
import asyncio as _asyncio  # 2026-12-02 LTX 片单路由统一使用此别名
import logging
import re
# 🔴 2026-10-04 修复：模块顶层的 `_pick_video_dir()` 在签名和函数体里用了裸 `Path`，
# 但本文件其它位置都是「函数内from pathlib import Path as _Path」。
# 模块级没有 `Path` 名字 ⇒ **import 本文件即抛 NameError** ⇒
# `app.api` 整包导入失败 ⇒ 服务端直接起不来（不是运行期才炸）。
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.db.actor_query import actor_name_condition, actor_name_conditions_for_columns
from app.db.module_db import ModuleDatabase

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/jav", tags=["JAV有码"])


# ---- 真演员判定（2026-08-19）----
# movies.actor 精确 token 集合，用于：
#   * 列表页只显示真演员（排除单字符/素人称呼/匿名占位/假名短名/孤儿垃圾）
#   * 详情页对垃圾条目 404（防止 LIKE 子串匹配命中大量无关作品，如 'a' 命中 254 部）
_real_actor_cache: dict = {"ts": 0.0, "names": None}
_REAL_ACTOR_TTL = 60.0

# 演员作品数缓存：列表页 60s 内不再重复计算（详情页 / 合并操作后自动失效）
# 2026-12-11：ltx_counts = 每位演员名下 LTX（is_hd_uncensored=1）作品数，供「仅 LTX 演员」筛选
_movie_count_cache: dict = {"ts": 0.0, "counts": None, "ltx_counts": None}  # {actor_id: real_count}

# 匿名/占位词：刮削或解析时把"空演员"写成的占位文本，不是真人（佚名=匿名）
_ANON_WORDS = {
    "佚名", "匿名", "素人", "無名", "未知",
    "unknown", "Unknown", "N/A", "n/a",
    "anonym", "anonymous", "xxx", "XXX",
}
# 纯假名正则（无空格）
_KANA_PURE_RE = re.compile(r"^[\u3040-\u30ff\u30fc]+$")
# 含空格的假名：如「かな み」—— 去空格后若 ≤3 假名则为垃圾（真演员 3+ 假名名极少含空格）
_KANA_WITH_SPACE_RE = re.compile(r"^[\u3040-\u30ff\u30fc][\s\u3000][\u3040-\u30ff\u30fc]+$")
# 纯半角拉丁单字符：扫描器兜底产生的垃圾（如 'a'/'o'/'e'）
_LATIN_SINGLE_RE = re.compile(r"^[a-zA-Z]$")


async def _real_actor_names(session) -> set:
    """返回 movies.actor 的全部精确 token 集合（真演员名判定依据）。

    带 60s TTL 缓存，避免列表页分页 / 详情页每次请求都全表扫描。
    """
    import time as _time
    from sqlalchemy import select
    from app.db.jav_models import JavMovie
    from app.utils.actor_alias import split_alias

    now = _time.monotonic()
    c = _real_actor_cache
    if c["names"] is not None and now - c["ts"] < _REAL_ACTOR_TTL:
        return c["names"]
    names: set = set()
    rows = await session.execute(
        select(JavMovie.actor).where(JavMovie.actor.isnot(None)).distinct()
    )
    for (actor_field,) in rows:
        names.update(split_alias(actor_field))
    c.update({"ts": now, "names": names})
    return names


def _is_real_actor(actor, real_names: set, real_counts: dict = None) -> bool:
    """真演员判定：排除 1) 单字符解析残留 2) 匿名占位词 3) 素人称呼名
    4) 名字未完整出现在 movies.actor 的孤儿/短名条目 5) 纯假名短名（≤2假名无空格）
    6) 含空格的纯假名（去空格后 ≤3假名，如「かな み」「うみ う」）
    7) 纯半角拉丁单字符（扫描器兜底垃圾）

    real_counts: {actor_id: real_count} 传入后可用实时作品数判断 3-假名垃圾；
    不传时回退到 actor.movie_count（可能过时，但 3-假名+0 作品的垃圾仍可拦）。
    """
    name = (getattr(actor, "name", None) or "").strip()
    if len(name) <= 1:
        return False
    if name in _ANON_WORDS:
        return False
    if name.endswith(("さん", "ちゃん", "くん", "様")):
        return False
    if name not in real_names:
        return False
    if _LATIN_SINGLE_RE.match(name):
        return False
    # 含空格的纯假名 → 去空格后若 ≤3 假名，判垃圾（真演员极少用 3 假名+空格的写法）
    if _KANA_WITH_SPACE_RE.match(name):
        name_no_space = name.replace(" ", "").replace("\u3000", "")
        if len(name_no_space) <= 3:
            return False
    # 无空格的纯假名 ≤2 → 判垃圾（きこ、み 等）
    if _KANA_PURE_RE.match(name) and len(name) <= 2:
        return False
    # 纯假名 3 字（うみう）且作品数为 0 → 判垃圾
    # 注：真演员 3 假名名（まゆみ/ゆきこ）通常有 ≥1 部作品
    if _KANA_PURE_RE.match(name) and len(name) == 3:
        cnt = real_counts.get(actor.id) if real_counts else None
        if cnt is None:
            cnt = getattr(actor, "movie_count", None)
        if cnt is not None and cnt == 0:
            return False
    return True


def _fill_amateur_actor(movie) -> str:
    """素人模式：当影片 actor 为空时，根据 code 前缀匹配公司名"""
    from pathlib import Path as _Path
    from app.config.manager import get_config
    if movie and movie.actor:
        return movie.actor
    try:
        cfg = get_config()
        prefix_map = getattr(cfg.modules.jav, "amateur_prefix_map", None) or {}
        amateur_enabled = getattr(cfg.modules.jav, "amateur_enabled", False)
        amateur_dirs = getattr(cfg.modules.jav, "amateur_media_dirs", None) or []
        if not amateur_enabled or not prefix_map or not amateur_dirs:
            return movie.actor if movie else ""
        # 检查 file_path 是否在素人目录中
        if not movie or not movie.file_path:
            return movie.actor if movie else ""
        fp = _Path(movie.file_path).resolve()
        for d in amateur_dirs:
            try:
                base = _Path(d).resolve()
                if base in fp.parents or fp == base:
                    break
            except Exception:
                continue
        else:
            # 不在任何素人目录中
            return movie.actor if movie else ""
    except Exception:
        return movie.actor if movie else ""
    code = (movie.code or "").upper().strip()
    sorted_prefixes = sorted(prefix_map.keys(), key=len, reverse=True)
    for prefix in sorted_prefixes:
        if code.startswith(prefix.upper()):
            return prefix_map[prefix]
    if movie and movie.actor:
        # 全局去重：去掉重复的演员名
        names = [n.strip() for n in movie.actor.split(",") if n.strip()]
        seen = set()
        deduped = []
        for n in names:
            if n not in seen:
                seen.add(n)
                deduped.append(n)
        return ",".join(deduped)
    return ""


def get_jav_db() -> ModuleDatabase:
    return ModuleDatabase.get_instance("jav")


# 空头像占位图（与 modules.py 保持一致，避免前端 @error 裂图差异）
_SVG_EMPTY_AVATAR = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120" '
    'viewBox="0 0 120 120"><rect width="120" height="120" rx="60" fill="#374151"/>'
    '<text x="60" y="74" text-anchor="middle" font-size="48" font-family="Arial" '
    'fill="#9ca3af">?</text></svg>'
)


def _avatar_placeholder():
    from fastapi.responses import Response
    return Response(content=_SVG_EMPTY_AVATAR, media_type="image/svg+xml",
                    headers={"Cache-Control": "no-cache"})


# ========== 演员合并 ==========


@router.post("/actors/merge")
async def api_merge_actors(data: dict):
    """合并演员（将 source_ids 合并到 canonical_id）"""
    # 注意：merge_actors 内部自建 module session，这里不要再传 session，
    # 否则会作为位置参数误入 canonical_id（历史 bug：AttributeError/TypeError 500）
    from app.services.actor_merge_service import merge_actors
    result = await merge_actors(
        canonical_id=data.get("canonical_id", 0),
        source_ids=data.get("source_ids", []),
    )
    return result


@router.get("/actors/similar")
async def api_search_similar_actors(name: str = Query(..., description="搜索相似演员")):
    """搜索名字相似的演员（推荐合并候选）"""
    from app.services.actor_merge_service import search_similar_actors
    result = await search_similar_actors(name)
    return {"items": result, "total": len(result)}


@router.get("/actors/{actor_id}/merge-candidates")
async def api_merge_candidates(actor_id: int):
    """获取指定演员的合并候选列表"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavActor
        from sqlalchemy import select
        from app.services.actor_merge_service import search_similar_actors

        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        candidates = await search_similar_actors(actor.name)
        return {"actor": {"id": actor.id, "name": actor.name, "alias": actor.alias, "movie_count": actor.movie_count},
                "candidates": candidates, "total": len(candidates)}
    finally:
        await session.close()


# ========== 番号提取测试 ==========


@router.post("/code-extract-test")
async def api_code_extract_test(data: dict):
    """测试从文件名提取番号

    参考 JavBoss v1.8.0 番号提取测试工具
    """
    filename = data.get("filename", "")
    if not filename:
        return {"error": "filename is required"}

    from app.scraper.number import extract_number, extract_number_from_path
    # 提取番号（先尝试直接文件名）
    result = extract_number(filename)
    codes = []
    if result and result.number:
        codes.append({
            "code": result.number,
            "type": "direct",
            "is_chinese": result.is_chinese,
            "is_uncensored": result.is_uncensored,
        })
    return {
        "filename": filename,
        "extracted_codes": codes,
        "count": len(codes),
    }


# ========== 只读端点 ==========


async def _compute_movie_counts_batch(session, movie_cls, actors, ltx_only: bool = False) -> dict:
    """一次性计算全部演员（含别名）的作品数，替代逐演员 count 的 N+1。

    与 ``app.utils.actor_alias.count_actor_movies`` 的匹配语义严格等价：
      * 变体来源同一 ``actor_name_variants(actor)``；
      * 匹配口径复刻 ``actor_query.actor_name_condition`` 的 token 边界 LIKE：
        列文本按 ``ACTOR_NAME_SEPARATORS`` 归一成 ','，两侧补 ','，
        判断 ',token,' 是否为子串；SQLite ``LIKE`` 对 ASCII 大小写不敏感 → 统一小写比较；
      * 同一影片命中该演员多个变体时**只计一次**（按演员文本分组去重 + 组成本累加，
        与 SQL ``COUNT(*) WHERE (actor LIKE ... OR actor LIKE ...)`` 的行语义一致）。

    性能：仅 **一次 DB 往返**（GROUP BY 演员文本 + COUNT），Python 侧用 token 倒排索引
    归因，复杂度与原「演员数 × 逐演员全表扫描」解耦。

    2026-12-11：``ltx_only=True`` 时只统计 LTX（is_hd_uncensored=1）影片，
    供演员库「仅 LTX 演员」筛选与角标使用；非 jav 模型无该列时返回全 0。
    """
    from collections import defaultdict

    from sqlalchemy import func, select

    from app.db.actor_query import ACTOR_NAME_SEPARATORS
    from app.utils.actor_alias import actor_name_variants

    actor_cols = [c for c in (
        getattr(movie_cls, "actor", None),
        getattr(movie_cls, "folder_based_actors", None),
    ) if c is not None]
    if not actor_cols:
        return {a.id: 0 for a in actors}

    def _norm(text) -> str:
        if not text:
            return ""
        s = str(text)
        for sep in ACTOR_NAME_SEPARATORS:
            s = s.replace(sep, ",")
        return s

    def _split_tokens(text) -> set:
        q = _norm(text).strip(",")
        out: set = set()
        for x in q.split(","):
            x = x.strip()
            if x:
                out.add(x.lower())
        return out

    # 单次聚合：distinct 演员文本组合 → 影片数
    # 2026-12-11：ltx_only 时限定 is_hd_uncensored=1（LTX 高清无码）
    stmt = select(*actor_cols, func.count(movie_cls.id))
    if ltx_only:
        ltx_col = getattr(movie_cls, "is_hd_uncensored", None)
        if ltx_col is None:
            return {a.id: 0 for a in actors}
        stmt = stmt.where(func.coalesce(ltx_col, 0) == 1)
    rows = (await session.execute(stmt.group_by(*actor_cols))).all()

    group_costs: list = []
    token_groups: dict = defaultdict(list)
    for idx, row in enumerate(rows):
        group_costs.append(int(row[-1] or 0))
        toks: set = set()
        for val in row[:-1]:
            toks.update(_split_tokens(val))
        for t in toks:
            token_groups[t].append(idx)

    counts: dict = {}
    for a in actors:
        idx_set: set = set()
        for v in actor_name_variants(a):
            for t in _split_tokens(v):
                idx_set.update(token_groups.get(t, ()))
        counts[a.id] = sum(group_costs[i] for i in idx_set)
    return counts


@router.get("/actors")
async def list_actors(
    search: Optional[str] = Query(None, description="按名字/日文名/别名搜索"),
    movie_count_filter: Optional[str] = Query(None, description="作品数过滤: all/multi/single"),
    min_movies: int = Query(2, ge=1, le=20, description="多作品阈值(部): multi>=此值归多作品, single<此值归素人"),
    height_band: Optional[str] = Query(None, description="身高分档: 140_149/150_155/156_159/160_165/166_169/170_175/176_190/unknown"),
    ltx_only: bool = Query(False, description="仅显示有 LTX(is_hd_uncensored) 影片的演员"),
    page: int = Query(1, ge=1),
    page_size: int = Query(60, ge=1, le=240),
):
    """列出有码演员列表（只显示真演员；支持作品数分类过滤与分页）"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavActor, JavMovie
        from sqlalchemy import select
        from app.utils.actor_alias import count_actor_movies

        # 真演员过滤（2026-08-19）：排除刮削/文件夹解析产生的垃圾与素人匿名条目。
        # 1) 单字符名（'a'/'o'/'e'/'杏'/'桜' 等解析残留）
        # 2) 匿名占位词（佚名/匿名/Unknown 等）
        # 3) 素人称呼名（以 さん/ちゃん/くん/様 结尾）
        # 4) 孤儿/短名条目：名字未完整出现在任何电影 actor 字段
        # 5) 纯假名短名（≤2 假名，素人片匿名角色常见写法）
        # 规则在 Python 侧统一判定（SQL 无法表达匿名词/假名短名），全量拉取后过滤再分页。
        real_names = await _real_actor_names(session)
        rows = (await session.execute(select(JavActor))).scalars().all()

        # 作品数实时计算（2026-08-19）：先算全部（垃圾也在内），再过滤。
        # 60s TTL 缓存；详情页 / 合并操作后自动失效。
        import time as _tm
        now = _tm.monotonic()
        c = _movie_count_cache
        counts_map = c["counts"]
        ltx_counts_map = c.get("ltx_counts")
        if (counts_map is None or ltx_counts_map is None) or now - c["ts"] >= _REAL_ACTOR_TTL:
            # 单次聚合替代原先「逐演员 count_actor_movies」的 N+1（原 ~36s/60s 周期卡顿）。
            counts_map = await _compute_movie_counts_batch(session, JavMovie, rows)
            ltx_counts_map = await _compute_movie_counts_batch(session, JavMovie, rows, ltx_only=True)
            c.update({"ts": now, "counts": counts_map, "ltx_counts": ltx_counts_map})

        # 真演员过滤（传入 real_counts 供 3-假名规则使用）
        items = [a for a in rows if _is_real_actor(a, real_names, counts_map)]
        if search:
            key = search.strip().lower()
            items = [a for a in items if
                     key in (a.name or "").lower()
                     or key in (a.name_jp or "").lower()
                     or key in (a.name_en or "").lower()
                     or (a.alias and key in a.alias.lower())]

        # 用实时数过滤 + 排序（降序：作品多的在前）
        # 2026-12-11：ltx_only 时「多作品 / 素人」也按 LTX 数判定，
        # 否则一个有 30 部普通片、只有 1 部 LTX 的演员会被误归进「多作品」。
        base_counts = ltx_counts_map if ltx_only else counts_map
        if movie_count_filter == "multi":
            items = [a for a in items if base_counts.get(a.id, 0) >= min_movies]
        elif movie_count_filter == "single":
            items = [a for a in items if base_counts.get(a.id, 0) < min_movies]

        # 身高分档过滤（2026-12-04）：身高存字符串（如 '159'），在 Python 侧转 int 比较。
        # unknown = 身高为空/0/非数字；其余档位为闭区间。与作品数过滤叠加生效。
        # 2026-12-26：按需求重新划分档位：140-149 / 150-155 / 156-159 / 160-165 / 166-169 / 170-175 / 176-190
        _HEIGHT_BANDS = {
            "140_149": (140, 149), "150_155": (150, 155), "156_159": (156, 159),
            "160_165": (160, 165), "166_169": (166, 169),
            "170_175": (170, 175), "176_190": (176, 190),
        }
        if height_band:
            def _band_h(actor):
                raw = getattr(actor, "height", None)
                try:
                    return int(str(raw).strip())
                except (TypeError, ValueError):
                    return None

            if height_band == "unknown":
                items = [a for a in items if not _band_h(a)]
            elif height_band in _HEIGHT_BANDS:
                lo, hi = _HEIGHT_BANDS[height_band]
                items = [a for a in items if (h := _band_h(a)) is not None and lo <= h <= hi]

        # 2026-12-11：「仅 LTX 演员」——只保留名下有 LTX（is_hd_uncensored=1）影片的演员
        if ltx_only:
            items = [a for a in items if ltx_counts_map.get(a.id, 0) > 0]

        # LTX 模式下按 LTX 作品数排序，否则按总作品数
        items.sort(key=lambda a: (ltx_counts_map.get(a.id, 0) if ltx_only else counts_map.get(a.id, 0)), reverse=True)

        total = len(items)
        page_items = items[(page - 1) * page_size: page * page_size]
        # alias / merged_from：让列表页能直观标出「这个演员合并过哪些旧名」
        from app.utils.actor_alias import merged_from_names
        return {"total": total, "items": [{"id": a.id, "name": a.name, "movie_count": counts_map.get(a.id, 0),
                 "ltx_count": ltx_counts_map.get(a.id, 0),
                 "module_type": "jav",
                 "alias": a.alias, "merged_from": merged_from_names(a),
                 "source": a.source, "avatar_url": a.avatar_url,
                 "height": getattr(a, "height", None)} for a in page_items]}
    finally:
        await session.close()


@router.get("/actors/{actor_id}")
async def get_actor(actor_id: int):
    """获取有码演员详情"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavActor
        from sqlalchemy import select
        stmt = select(JavActor).where(JavActor.id == actor_id)
        result = await session.execute(stmt)
        actor = result.scalar_one_or_none()
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        # 真演员防护（2026-08-19）：垃圾条目（单字符/素人称呼/孤儿）不再对外展示，
        # 避免详情页按 LIKE 子串匹配命中大量无关作品（如 'a' 命中 254 部）。
        real_names = await _real_actor_names(session)
        if not _is_real_actor(actor, real_names):
            raise HTTPException(status_code=404, detail="演员不存在")
        from app.db.jav_models import JavMovie
        from app.utils.actor_alias import count_actor_movies, merged_from_names
        real_count = await count_actor_movies(session, JavMovie, actor)
        return {"id": actor.id, "name": actor.name, "alias": actor.alias,
                    "merged_from": merged_from_names(actor),
                    "module_type": "jav",
                    "avatar_url": actor.avatar_url, "source": actor.source,
                    "source_site": actor.source_site,
                    "movie_count": real_count,
                    "created_at": str(actor.created_at),
                    # 2026-10-25 新增：资料页（EntityHero）用的档案字段，全部可为空，
                    # 前端按「有值才显示一行」渲染，缺字段不会留空洞。
                    "name_jp": actor.name_jp, "name_en": actor.name_en,
                    "birth_date": actor.birth_date, "age": actor.age,
                    "height": actor.height, "cup": actor.cup,
                    "bust": actor.bust, "waist": actor.waist, "hip": actor.hip,
                    "birthplace": actor.birthplace, "zodiac": actor.zodiac,
                    "hobby": actor.hobby, "debut_year": actor.debut_year,
                    "social_links": actor.social_links, "intro": actor.intro}
    finally:
        await session.close()


@router.get("/actors/{actor_id}/costars")
async def get_actor_costars(
    actor_id: int,
    limit: int = Query(24, ge=1, le=60, description="返回同台演员数量"),
    min_movies: int = Query(2, ge=1, le=50, description="至少共同出演多少部才计入"),
):
    """同台演员（按共同出演作品数降序）

    只数 `movie_actors` 关联表里的真实共演关系：先取该演员（含全部别名）的作品
    id 集合，再统计同一部里出现过的其它演员。没有关联数据时返回空列表，
    前端据此不渲染资料卡底那一条。
    """
    from sqlalchemy import func, select

    from app.db.jav_models import JavActor, JavMovie, MovieActor
    from app.utils.actor_alias import actor_movie_condition_for

    db = get_jav_db()
    session = await db.get_session()
    try:
        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        # 作品 id 取两条路的并集：
        #   1) movie_actors 关联表（生产库 9550 部有演员关联，最准）
        #   2) movies.actor 字段按名/别名 token 匹配兜底（关联表漏填、或演员合并过旧名时补上）
        movie_ids = set(
            (await session.execute(
                select(MovieActor.movie_id).where(MovieActor.actor_id == actor_id)
            )).scalars().all()
        )
        try:
            cond = actor_movie_condition_for(JavMovie, actor)
        except Exception:
            cond = None
        if cond is not None:
            movie_ids |= set((await session.execute(select(JavMovie.id).where(cond))).scalars().all())
        if not movie_ids:
            return {"total": 0, "items": []}

        rows = (await session.execute(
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
        actors = (await session.execute(
            select(JavActor).where(JavActor.id.in_(list(id_to_n)))
        )).scalars().all()
        items = [{"id": a.id, "name": a.name, "avatar_url": a.avatar_url,
                  "movie_count": id_to_n.get(a.id, 0)} for a in actors]
        items.sort(key=lambda x: x["movie_count"], reverse=True)
        return {"total": len(items), "items": items}
    finally:
        await session.close()


@router.get("/actors/{actor_id}/movies")
async def get_actor_movies(
    actor_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=100),
    starring_first: bool = Query(False, description="可选：把主演片集中排前（默认关闭，按日期统一排序）"),
):
    """获取演员作品列表

    主演/共演区分（2026-08-19）：
    - 主演片：标题（title/original_title）含演员任一名变体（如「辻井みう」作品标题直接写她名字）
    - 共演片：仅 actor 字段含该演员（如 534/535 的大量固定搭档共演片，封面是其他演员，
      页面看起来"全是各种其他演员"）

    🔴 2026-12-03：默认按日期统一倒序、共演只靠 is_starring 徽标区分，
    不再整体挤到末尾（否则按时间找番号极难）。分组视图用 ?starring_first=true。
    """
    from app.db.jav_models import JavActor, JavMovie
    from sqlalchemy import select, or_
    from app.utils.actor_alias import dedupe_movies_by_code, sort_actor_movies

    db = get_jav_db()
    session = await db.get_session()
    try:
        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 真演员防护（2026-08-19）：垃圾条目不返回其"作品列表"（LIKE 子串误匹配）
        real_names = await _real_actor_names(session)
        if not _is_real_actor(actor, real_names):
            raise HTTPException(status_code=404, detail="演员不存在")

        offset = (page - 1) * page_size
        # 搜索含有演员名的影片：主名 + alias 全部变体
        # （演员合并后旧名仍残留在 movies.actor 里，只查主名会漏掉被合并演员的作品）
        from app.utils.actor_alias import actor_movie_condition_for, actor_name_variants
        cond = actor_movie_condition_for(JavMovie, actor)
        variants = actor_name_variants(actor)

        # 主演判定：标题（title/original_title）含任一演员名变体
        title_cols = [JavMovie.title]
        if hasattr(JavMovie, "original_title"):
            title_cols.append(JavMovie.original_title)
        starring_clauses = []
        for v in variants:
            for col in title_cols:
                starring_clauses.append(col.like(f"%{v}%"))
        starring_cond = or_(*starring_clauses) if starring_clauses else None

        # 主演标记：标题含演员名（与 starring_cond 同规则）
        def _is_starring(m) -> bool:
            texts = [m.title or ""]
            if hasattr(m, "original_title") and m.original_title:
                texts.append(m.original_title or "")
            return any(v and any(v in t for t in texts) for v in variants)

        # 🔴 2026-12-03：同番号多版本只留一条（LTX > -UC > -C > -U/无后缀），
        #    去重后统一按日期混排；共演只靠 is_starring 徽标区分。
        all_rows = (await session.execute(select(JavMovie).where(cond))).scalars().all()
        all_rows = dedupe_movies_by_code(all_rows)
        all_rows = sort_actor_movies(
            all_rows,
            starring_first=starring_first and starring_cond is not None,
            is_starring=_is_starring,
        )
        total = len(all_rows)
        starring_total = sum(1 for m in all_rows if _is_starring(m))
        rows = all_rows[offset:offset + page_size]

        items = []
        for m in rows:
            items.append({
                "id": m.id, "code": m.code, "title": m.title,
                "cover_url": m.cover_url, "poster_url": m.poster_url,
                "release_date": str(m.release_date) if m.release_date else None,
                "duration": m.duration, "rating": m.rating,
                "studio": m.studio, "maker": getattr(m, "maker", None),
                "genre": m.genre,
                "is_chinese": m.is_chinese,
                "is_uncensored": m.is_uncensored,
                "is_leak": m.is_leak,
                "is_4k": m.is_4k,
                "is_hd_uncensored": m.is_hd_uncensored,
                "has_subtitle": m.has_subtitle,
                "module_type": "jav",
                "is_starring": _is_starring(m),
                "file_path": m.file_path,
            })
        return {
            "items": items, "total": total, "page": page, "page_size": page_size,
            "starring_total": starring_total,
            "co_star_total": total - starring_total,
        }
    finally:
        await session.close()


@router.get("/actors/{actor_id}/timeline")
async def get_actor_timeline(actor_id: int):
    """获取演员作品时间线

    返回结构必须与前端 ActorDetail.vue 时间线视图严格对齐：
    total / years / details / unknown / year_range / debut_year 缺一不可，
    否则前端 v-if="timeline.total > 0" 直接判空，时间线永远显示"暂无作品"。
    MovieActor 关联表恒为空，只能靠 movie.actor 字段模糊匹配（与 actors.py 一致）。
    """
    from app.db.jav_models import JavActor, JavMovie
    from sqlalchemy import select
    from collections import defaultdict

    db = get_jav_db()
    session = await db.get_session()
    try:
        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 真演员防护（2026-08-19）：垃圾条目不返回时间线
        real_names = await _real_actor_names(session)
        if not _is_real_actor(actor, real_names):
            raise HTTPException(status_code=404, detail="演员不存在")

        # 查该演员全部作品（含无日期），用于 total 与完整年份分组
        # 条件含 alias 全部变体，保证合并后的作品一并计入时间线
        from app.utils.actor_alias import actor_movie_condition_for, dedupe_movies_by_code
        movies = (await session.execute(
            select(JavMovie).where(actor_movie_condition_for(JavMovie, actor))
        )).scalars().all()
        # 同番号多版本只算一次（LTX > -UC > -C > -U/无后缀）
        movies = dedupe_movies_by_code(movies)

        total = len(movies)

        year_map = defaultdict(list)
        unknown_movies = []
        for m in movies:
            if m.release_date:
                try:
                    y = int(str(m.release_date)[:4])
                except (ValueError, TypeError):
                    y = None
                if y:
                    year_map[y].append(m)
                else:
                    unknown_movies.append(m)
            else:
                unknown_movies.append(m)

        # 年份降序（与前端柱状图一致）
        sorted_years = sorted(year_map.keys(), reverse=True)
        years_data = [{"year": y, "count": len(year_map[y])} for y in sorted_years]

        # 每年来源详情：按日期降序，避免详情与柱状图数量不一致
        details = []
        for y in sorted_years:
            ms = sorted(
                year_map[y],
                key=lambda x: str(x.release_date) if x.release_date else "",
                reverse=True,
            )
            details.append({
                "year": y,
                "count": len(ms),
                "movies": [{
                    "id": m.id, "code": m.code, "title": m.title,
                    "cover_url": m.cover_url,
                    "release_date": m.release_date,
                    "is_chinese": m.is_chinese,
                    "is_uncensored": m.is_uncensored,
                    "is_leak": m.is_leak,
                    "is_4k": m.is_4k,
                    "is_hd_uncensored": m.is_hd_uncensored,
                    "has_subtitle": m.has_subtitle,
                    "module_type": "jav",
                } for m in ms],
            })

        first_year = sorted_years[-1] if sorted_years else None
        last_year = sorted_years[0] if sorted_years else None
        debut_year = actor.debut_year or first_year

        unknown_data = {
            "year": None,
            "count": len(unknown_movies),
            "movies": [{
                "id": m.id, "code": m.code, "title": m.title,
                "cover_url": m.cover_url,
                "release_date": m.release_date,
                "is_chinese": m.is_chinese,
                "is_uncensored": m.is_uncensored,
                "is_leak": m.is_leak,
                "is_4k": m.is_4k,
                "is_hd_uncensored": m.is_hd_uncensored,
                "module_type": "jav",
            } for m in unknown_movies],
        } if unknown_movies else None

        return {
            "actor_id": actor_id,
            "actor_name": actor.name,
            "total": total,
            "years": years_data,
            "details": details,
            "unknown": unknown_data,
            "year_range": [first_year, last_year],
            "debut_year": debut_year,
            "module_type": "jav",
        }
    finally:
        await session.close()


@router.get("/actors/{actor_id}/tags")
async def get_actor_tags(actor_id: int):
    """获取演员标签"""
    from app.db.jav_models import JavActor
    db = get_jav_db()
    session = await db.get_session()
    try:
        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")
        return {"tags": [], "module_type": "jav"}
    finally:
        await session.close()


@router.get("/actors/{actor_id}/avatar/file")
async def get_actor_avatar_file(actor_id: int):
    """获取演员头像文件"""
    from app.db.jav_models import JavActor
    from fastapi.responses import FileResponse
    from pathlib import Path as _Path

    db = get_jav_db()
    session = await db.get_session()
    try:
        actor = await session.get(JavActor, actor_id)
        if not actor:
            raise HTTPException(status_code=404, detail="演员不存在")

        # 优先返回规范目录头像（真实文件路径）
        # 注意: 模块演员模型(JavActor 等)没有 avatar_path 列，getattr 默认 "" → _Path("") 等价
        # Path(".")，其 exists() 为 True；若直接 FileResponse(".") 会抛
        # RuntimeError: File at path . is not a file → HTTP 500。必须校验绝对路径 + is_file()。
        avatar_path = getattr(actor, "avatar_path", "") or ""
        if avatar_path and _Path(avatar_path).is_absolute() and _Path(avatar_path).is_file():
            return FileResponse(str(avatar_path), media_type="image/jpeg",
                                headers={"Cache-Control": "public, max-age=86400"})

        # 优先读取约定文件 DATA/avatars/jav/actor_{id}.jpg（按模块隔离）
        try:
            from app.config.manager import get_config_manager
            avatar_file = _Path(get_config_manager().computed.data_dir) / "avatars" / "jav" / f"actor_{actor_id}.jpg"
            if avatar_file.exists():
                return FileResponse(str(avatar_file), media_type="image/jpeg",
                                    headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            pass

        # 回退: avatar_url 为真实本地绝对路径时直接返回（gfriends 导入写入的正是此路径）
        avatar_url_field = getattr(actor, "avatar_url", None)
        if avatar_url_field:
            av = str(avatar_url_field).strip()
            if av.startswith(("http://", "https://")):
                # 远程 URL 需前端代理，本端点仅服务本地文件，回退占位图
                pass
            elif _Path(av).is_absolute() and _Path(av).exists():
                return FileResponse(av, media_type="image/jpeg",
                                    headers={"Cache-Control": "public, max-age=86400"})

        return _avatar_placeholder()
    finally:
        await session.close()


@router.get("/movies")
async def list_movies(
    skip: int = 0,
    limit: int = 20,
    keyword: Optional[str] = Query(None, description="搜索标题/番号"),
    actor: Optional[str] = Query(None, description="按演员名过滤"),
    status_filter: Optional[str] = Query(None, alias="status", description="过滤状态 pending/scraped"),
    # 2026-08-08 新增: 详情页跳转筛选参数（对齐通用 /api/v1/movies 端点）
    series: Optional[str] = Query(None, description="按系列精确过滤"),
    maker: Optional[str] = Query(None, description="按片商/制作商过滤（匹配 maker 或 studio）"),
    genre: Optional[str] = Query(None, description="按类别过滤（genre 字段包含）"),
    code_prefix: Optional[str] = Query(None, description="番号前缀精确过滤"),
    source_filter: Optional[str] = Query(None, alias="source", description="按刮削来源过滤（nfo_cache/javbus/javdb/local 等）"),
    is_chinese: Optional[int] = Query(None, description="1=仅中文"),
    no_chinese: Optional[int] = Query(None, description="1=仅没中文(无中字，含未判定)"),
    is_uncensored: Optional[int] = Query(None, description="1=仅无码"),
    is_hd_uncensored: Optional[int] = Query(None, description="1=仅高清无码（文件名 -LTX / -C-LTX，2026-10-22 新增）"),
    has_subtitle: Optional[int] = Query(None, description="1=仅含外挂字幕（同目录 .srt/.ass/.vtt 等，2026-11-11 新增）"),
    subtitle_state: Optional[str] = Query(
        None, description="字幕状态：has=有（本地 .srt 或文件名 -C）/ none=两者都没有（2026-12-05）"
    ),
    solo: Optional[int] = Query(None, description="1=仅单人作品（actor 字段恰好一个演员）"),
    info_state: Optional[str] = Query(None, description="complete=信息全 / incomplete=信息不全（NFO+封面+预览图）"),
    sort: Optional[str] = Query(None, description="排序字段: created_at, release_date, duration, rating, code。前缀-表示降序；code 为番号自然排序（ABC-001 < ABC-002 < ABC-010）"),
):
    """列出有码模块影片列表"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select, func, or_, not_, case, Integer
        import re

        # 番号自然排序键：字母前缀 + 数字部分（ABC-001 < ABC-002 < ABC-010）
        def _code_sort_key(code: str) -> tuple:
            m = re.match(r"([A-Za-z]*)(\d*)", code or "")
            return (m.group(1).upper(), int(m.group(2)) if m.group(2) else 0)

        # 构建查询条件
        filters = []
        if keyword:
            kw = f"%{keyword}%"
            filters.append(or_(JavMovie.title.like(kw), JavMovie.code.like(kw)))
        if actor:
            # token 边界匹配：查 `Anna` 不会命中 `Anna Cherry7`
            # （裸 LIKE '%name%' 会，实测 pornhub 库查 Anna 返回 3 部全是误命中）
            filters.append(actor_name_condition(JavMovie.actor, actor))
        if status_filter:
            filters.append(JavMovie.status == status_filter)
        if series:
            filters.append(JavMovie.series == series)
        if maker:
            filters.append(or_(JavMovie.maker == maker, JavMovie.studio == maker))
        if genre:
            filters.append(JavMovie.genre.contains(genre))
        if code_prefix:
            filters.append(JavMovie.code.startswith(code_prefix))
        if source_filter:
            filters.append(JavMovie.source == source_filter)
        if is_chinese:
            filters.append(JavMovie.is_chinese == 1)
        if no_chinese:
            # 没中文 = is_chinese 为 0 或未判定(NULL)，与 is_chinese=1 互补
            filters.append(or_(JavMovie.is_chinese == 0, JavMovie.is_chinese.is_(None)))
        if is_uncensored:
            filters.append(JavMovie.is_uncensored == 1)
        if is_hd_uncensored:
            # 🔴 2026-10-22：高清无码（LTX）。只按 is_hd_uncensored 列筛，
            #   不叠加 is_uncensored —— LTX 落库时两者同时为 True，加 AND 是冗余。
            filters.append(JavMovie.is_hd_uncensored == 1)
        if has_subtitle:
            # 🔴 2026-11-11：仅含外挂字幕（扫描时按同目录字幕判定并落库）。
            filters.append(JavMovie.has_subtitle == 1)
        if subtitle_state in ("has", "none"):
            # 2026-12-05：有字幕 = 本地 .srt 或 文件名 -C；无字幕 = 两者都没有。
            # 口径统一在 app/services/subtitle_rules.py（通用 /movies 端点同源）。
            from app.services.subtitle_rules import jav_inner_subtitle_codes

            inner_codes = jav_inner_subtitle_codes()
            ext = JavMovie.has_subtitle == 1
            if subtitle_state == "has":
                filters.append(
                    or_(ext, JavMovie.code.in_(inner_codes)) if inner_codes else ext
                )
            else:
                filters.append(not_(ext))
                if inner_codes:
                    filters.append(not_(JavMovie.code.in_(inner_codes)))
        if solo:
            # v3.1 单人筛选：actor 字段非空且不含分隔符（不靠 MovieActor 表，其恒为空）
            filters.append(JavMovie.actor.isnot(None))
            filters.append(JavMovie.actor != "")
            filters.append(~JavMovie.actor.contains(","))
            filters.append(~JavMovie.actor.contains("，"))
            filters.append(~JavMovie.actor.contains("、"))

        if info_state in ("complete", "incomplete"):
            # 信息全/不全筛选：需要文件系统检查 NFO，无法纯 SQL 完成。
            # 先按 DB 列预筛候选，再逐部判断 NFO 存在，最后手动分页。
            base = list(filters)
            if info_state == "complete":
                base.append(JavMovie.cover_url.isnot(None))
                base.append(JavMovie.sample_images.isnot(None))
                base.append(JavMovie.sample_images != "")
            stmt = select(JavMovie)
            if base:
                stmt = stmt.where(*base)
            all_rows = (await session.execute(stmt)).scalars().all()

            from app.utils.media_helpers import get_movie_local_dir

            def _is_complete(m) -> bool:
                has_cover = bool(m.cover_url or m.poster_url)
                has_sample = bool(m.sample_images and m.sample_images.strip()
                                  and m.sample_images.strip() not in ("[]", "null"))
                has_nfo = False
                if m.code:
                    try:
                        has_nfo = (get_movie_local_dir("jav", m.code) / "movie.nfo").exists()
                    except Exception:
                        has_nfo = False
                return has_cover and has_sample and has_nfo

            if info_state == "complete":
                matched = [m for m in all_rows if _is_complete(m)]
            else:
                matched = [m for m in all_rows if not _is_complete(m)]
            # info_state 分支为内存筛选，排序也走内存（番号自然序/发行日期）
            if sort == "code":
                matched.sort(key=lambda m: _code_sort_key(m.code))
            elif sort == "-code":
                matched.sort(key=lambda m: _code_sort_key(m.code), reverse=True)
            elif sort == "release_date":
                matched.sort(key=lambda m: (m.release_date or "", m.code))
            elif sort == "-release_date":
                matched.sort(key=lambda m: (m.release_date or "", m.code), reverse=True)
            total = len(matched)
            movies = matched[skip:skip + limit]
        else:
            total_stmt = select(func.count(JavMovie.id))
            if filters:
                total_stmt = total_stmt.where(*filters)
            total_result = await session.execute(total_stmt)
            total = total_result.scalar()

            stmt = select(JavMovie)
            if filters:
                stmt = stmt.where(*filters)
            # 动态排序（默认按入库时间倒序）
            sort_map = {
                "created_at": JavMovie.created_at,
                "release_date": JavMovie.release_date,
                "duration": JavMovie.duration,
                "rating": JavMovie.rating,
            }
            if sort in ("code", "-code"):
                dash = func.instr(JavMovie.code, "-")
                alpha = func.upper(case((dash > 1, func.substr(JavMovie.code, 1, dash - 1)), else_=""))
                num = func.cast(func.substr(JavMovie.code, func.max(dash + 1, 1)), Integer)
                if sort == "-code":
                    stmt = stmt.order_by(alpha.desc().nulls_last(), num.desc().nulls_last(),
                                         JavMovie.code.desc(), JavMovie.id.desc())
                else:
                    stmt = stmt.order_by(alpha.asc().nulls_last(), num.asc().nulls_last(),
                                         JavMovie.code.asc(), JavMovie.id.desc())
            elif sort:
                field = sort[1:] if sort.startswith("-") else sort
                col = sort_map.get(field)
                if col is not None:
                    if sort.startswith("-"):
                        stmt = stmt.order_by(col.desc().nulls_last(), JavMovie.id.desc())
                    else:
                        stmt = stmt.order_by(col.asc().nulls_last(), JavMovie.id.desc())
                else:
                    stmt = stmt.order_by(JavMovie.created_at.desc(), JavMovie.id.desc())
            else:
                stmt = stmt.order_by(JavMovie.created_at.desc(), JavMovie.id.desc())
            stmt = stmt.offset(skip).limit(limit)
            result = await session.execute(stmt)
            movies = result.scalars().all()

        # 统计待刮削数量
        pending_stmt = select(func.count(JavMovie.id)).where(JavMovie.status == "pending")
        pending_result = await session.execute(pending_stmt)
        pending_count = pending_result.scalar()

        return {
            "total": total,
            "pending_count": pending_count or 0,
            "items": [
                {"id": m.id, "code": m.code, "title": m.title,
                 "module_type": "jav",
                 "source_platform": m.source,
                 "series": m.series,
                 "cover_url": m.cover_url, "actor": _fill_amateur_actor(m),
                 "file_path": m.file_path, "status": m.status,
                 # 版本标识（列表页 badge 依赖）：中文/无码/4K/流出
                 "is_chinese": m.is_chinese, "is_uncensored": m.is_uncensored,
                 "is_4k": m.is_4k, "is_leak": m.is_leak,
                 "is_hd_uncensored": m.is_hd_uncensored,
                 "has_subtitle": m.has_subtitle}
                for m in movies
            ],
        }
    finally:
        await session.close()


def _parse_sample_images(raw: Optional[str]) -> list:
    """解析 sample_images JSON 字符串为列表"""
    if not raw:
        return []
    try:
        import json
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


@router.get("/movies/{movie_id}")
async def get_movie(movie_id: int):
    """获取有码影片详情"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select
        stmt = select(JavMovie).where(JavMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 2026-08-08: 演员名字 → id 映射（详情页点演员应跳数字 id，而非按名字）
        actor_ids: dict = {}
        if movie.actor:
            from app.db.jav_models import JavActor
            names = [n.strip() for n in movie.actor.split(",") if n.strip()]
            if names:
                rows = (await session.execute(
                    select(JavActor.id, JavActor.name).where(JavActor.name.in_(names))
                )).all()
                actor_ids = {name: aid for aid, name in rows}

        return {
            "id": movie.id, "code": movie.code, "title": movie.title,
            "module_type": "jav",
            "original_title": movie.original_title,
            "is_chinese": movie.is_chinese, "is_uncensored": movie.is_uncensored,
            "is_mosaic": movie.is_mosaic, "is_leak": movie.is_leak, "is_4k": movie.is_4k,
            "is_hd_uncensored": movie.is_hd_uncensored,
            "has_subtitle": movie.has_subtitle,
            "cover_url": movie.cover_url, "poster_url": movie.poster_url,
            "thumb_url": movie.thumb_url, "sample_images": _parse_sample_images(movie.sample_images),
            "actor": _fill_amateur_actor(movie), "actor_ids": actor_ids, "studio": movie.studio,
            "series": movie.series, "label": movie.label,
            "release_date": movie.release_date, "duration": movie.duration,
            "rating": movie.rating, "plot": movie.plot,
            "genre": movie.genre, "tag": movie.tag,
            "source": movie.source, "source_url": movie.source_url,
            "file_path": movie.file_path, "file_size": movie.file_size,
            "fingerprint": movie.fingerprint,
            "play_count": movie.play_count, "last_played_at": str(movie.last_played_at) if movie.last_played_at else None,
            "view_status": movie.view_status,
            "status": movie.status, "created_at": str(movie.created_at),
            "updated_at": str(movie.updated_at),
        }
    finally:
        await session.close()


@router.patch("/movies/{movie_id}")
async def update_jav_movie(movie_id: int, body: dict):
    """编辑影片数据

    前端详情页「编辑影片数据」保存走本端点。
    与通用 PATCH /api/v1/movies/{id} 不同，本端点直接写 jav 模块的
    文本字段（movie.actor / movie.studio / movie.series），因为 jav 详情
    链路（get_movie / related / actor_alias 作品数统计）读取的是这些文本列；
    同时同步 MovieActor 关联表、查建 Studio/Series 外键，并重算受影响演员
    的 movie_count，保证编辑后各处数据一致。
    """
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select
    from app.db.jav_models import JavMovie, JavActor, MovieActor, Studio, Series

    db = get_jav_db()
    session = await db.get_session()
    try:
        movie = await session.get(JavMovie, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 番号唯一校验
        if "code" in body and body["code"] is not None:
            new_code = str(body["code"]).strip()
            if not new_code:
                raise HTTPException(status_code=400, detail="番号不能为空")
            dup = await session.scalar(
                select(JavMovie.id).where(JavMovie.code == new_code, JavMovie.id != movie_id)
            )
            if dup:
                raise HTTPException(status_code=409, detail=f"番号 {new_code} 已被其他影片占用")
            movie.code = new_code

        # 文本字段
        for field in ("title", "original_title", "release_date", "director",
                      "maker", "studio", "series", "plot", "file_path"):
            if field in body:
                val = body[field]
                movie.__setattr__(field, (str(val).strip() if val not in (None, "") else None))

        # 数字字段
        if "duration" in body and body["duration"] not in (None, ""):
            try:
                movie.duration = int(body["duration"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="时长必须是整数")
        if "rating" in body and body["rating"] not in (None, ""):
            try:
                r = float(body["rating"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="评分必须是数字")
            movie.rating = max(0.0, min(10.0, r))

        # genre：逗号分隔字符串（jav 详情/相关端点按逗号切分）
        if "genre" in body:
            raw = body["genre"]
            if raw in (None, ""):
                movie.genre = None
            else:
                parts = [str(x).strip() for x in raw] if isinstance(raw, list) \
                    else [p.strip() for p in str(raw).split(",")]
                movie.genre = ", ".join(p for p in parts if p) if any(parts) else None

        # actors：写文本字段 + 同步 MovieActor 关联表
        old_names = {n.strip() for n in (movie.actor or "").split(",") if n.strip()}
        new_names: set = set()
        if "actors" in body:
            raw = body["actors"]
            if raw in (None, ""):
                names = []
            else:
                names = [str(x).strip() for x in raw] if isinstance(raw, list) \
                    else [p.strip() for p in str(raw).split(",")]
            # 防污染（2026-08-26）：拒绝长度 ≤2 的短名，防止 "AI"/"あさみ"/"しずく" 等
            # 短名被当作演员后，在 LIKE 查询中会误匹配大量无关影片。
            names = [n for n in names if n and len(n) >= 3]
            new_names = set(names)
            movie.actor = ", ".join(names) if names else None

            await session.execute(sa_delete(MovieActor).where(MovieActor.movie_id == movie_id))
            for nm in names:
                actor = await session.scalar(select(JavActor).where(JavActor.name == nm))
                if not actor:
                    actor = JavActor(name=nm, movie_count=0)
                    session.add(actor)
                    await session.flush()
                session.add(MovieActor(movie_id=movie_id, actor_id=actor.id))

        # studio / series：查建外键（文本字段已在上方写入）
        for fk_field, Model in (("studio", Studio), ("series", Series)):
            if fk_field in body:
                name_val = body[fk_field]
                name = str(name_val).strip() if name_val not in (None, "") else None
                if name:
                    obj = await session.scalar(select(Model).where(Model.name == name))
                    if not obj:
                        obj = Model(name=name, movie_count=0)
                        session.add(obj)
                        await session.flush()
                    movie.__setattr__(f"{fk_field}_id", obj.id)
                else:
                    movie.__setattr__(f"{fk_field}_id", None)

        await session.commit()

        # 重算受影响演员的作品数（LIKE 文本字段计数，编辑后保持统计一致）
        affected = new_names | old_names
        if affected:
            from app.utils.actor_alias import count_actor_movies
            actors = (await session.execute(
                select(JavActor).where(JavActor.name.in_(list(affected)))
            )).scalars().all()
            for actor in actors:
                actor.movie_count = await count_actor_movies(session, JavMovie, actor)
            await session.commit()

        # 可选 NFO 回写（失败不阻断保存）
        if body.get("sync_nfo", True):
            try:
                from app.output.nfo import NFOGenerator
                mv = await session.get(JavMovie, movie_id)
                out_dir = str(mv.output_dir) if mv.output_dir else (str(mv.file_path.parent) if mv.file_path else "")
                if out_dir:
                    gen = NFOGenerator(output_dir=out_dir)
                    gen.generate_from_movie(movie=mv, movie_dir=None, kodi_compatible=True,
                                            actor_names=sorted(new_names) if new_names else None)
            except Exception as e:
                logger.warning("jav 影片 %s NFO 回写失败: %s", movie_id, e)

        await session.refresh(movie)
        return {
            "id": movie.id, "code": movie.code, "title": movie.title,
            "module_type": "jav",
            "original_title": movie.original_title,
            "actor": _fill_amateur_actor(movie), "studio": movie.studio,
            "series": movie.series, "maker": movie.maker,
            "release_date": movie.release_date, "duration": movie.duration,
            "rating": movie.rating, "genre": movie.genre,
            "plot": movie.plot, "file_path": movie.file_path,
            "updated_at": str(movie.updated_at),
        }
    finally:
        await session.close()


# ========== 相关推荐与演员端点（通用详情页使用） ==========


@router.get("/movies/{movie_id}/related")
async def get_jav_related_movies(movie_id: int):
    """获取JAV影片的相关推荐（同演员/同系列/同类别）"""
    from sqlalchemy import select, or_, and_
    from app.db.jav_models import JavMovie

    db = get_jav_db()
    session = await db.get_session()
    try:
        movie = await session.get(JavMovie, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        related_ids = {movie_id}
        actor_movies = []
        series_movies = []
        genre_movies = []
        limit = 12

        # 同演员
        if movie.actor:
            actor_names = [a.strip() for a in movie.actor.split(",") if a.strip()]
            if actor_names:
                filters = [JavMovie.actor.contains(name) for name in actor_names]
                stmt = select(JavMovie).where(
                    and_(or_(*filters), JavMovie.id != movie_id)
                ).order_by(JavMovie.id.desc()).limit(limit)
                result = await session.execute(stmt)
                for m in result.scalars().all():
                    if m.id not in related_ids:
                        related_ids.add(m.id)
                        actor_movies.append({
                            "id": m.id, "code": m.code, "title": m.title,
                            "module_type": "jav", "cover_url": m.cover_url,
                        })

        # 同系列
        if movie.series:
            stmt = select(JavMovie).where(
                and_(JavMovie.series == movie.series, JavMovie.id != movie_id)
            ).order_by(JavMovie.id.desc()).limit(limit)
            result = await session.execute(stmt)
            for m in result.scalars().all():
                if m.id not in related_ids:
                    related_ids.add(m.id)
                    series_movies.append({
                        "id": m.id, "code": m.code, "title": m.title,
                        "module_type": "jav", "cover_url": m.cover_url,
                    })

        # 同类别
        if movie.genre:
            genre_parts = [g.strip() for g in movie.genre.split(",") if g.strip()]
            if genre_parts:
                genre_filters = [JavMovie.genre.contains(gp) for gp in genre_parts[:5]]
                stmt = select(JavMovie).where(
                    and_(or_(*genre_filters), JavMovie.id != movie_id)
                ).order_by(JavMovie.id.desc()).limit(limit)
                result = await session.execute(stmt)
                for m in result.scalars().all():
                    if m.id not in related_ids:
                        related_ids.add(m.id)
                        genre_movies.append({
                            "id": m.id, "code": m.code, "title": m.title,
                            "module_type": "jav", "cover_url": m.cover_url,
                        })

        return {
            "actor_movies": actor_movies[:limit],
            "series_movies": series_movies[:limit],
            "genre_movies": genre_movies[:limit],
        }
    finally:
        await session.close()


@router.get("/movies/{movie_id}/actors")
async def get_jav_movie_actors(movie_id: int):
    """获取JAV影片关联的演员列表"""
    from app.db.jav_models import JavMovie, JavActor

    db = get_jav_db()
    session = await db.get_session()
    try:
        movie = await session.get(JavMovie, movie_id)
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")
        if not movie.actor:
            return {"items": []}
        actor_names = [a.strip() for a in movie.actor.split(",") if a.strip()]
        items = []
        for name in actor_names:
            stmt = select(JavActor).where(JavActor.name == name)
            result = await session.execute(stmt)
            actor = result.scalar_one_or_none()
            if actor:
                items.append({"id": actor.id, "name": actor.name, "avatar_url": actor.avatar_url})
            else:
                items.append({"id": name, "name": name, "avatar_url": None})
        return {"items": items}
    finally:
        await session.close()


# ========== 刮削端点 ==========


@router.post("/movies/{movie_id}/scrape")
async def scrape_jav_movie(movie_id: int):
    """刮削指定有码影片的元数据

    使用 JavDB/JavBus 等爬虫从网络获取元数据，
    然后写入 JAV 模块 DB（JavMovie + JavActor）。
    """
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie, JavActor
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 使用 ScraperEngine 刮削
        from app.scraper.engine import get_scraper_engine
        engine = get_scraper_engine()
        scrape_result = await engine.scrape_number(movie.code)

        if not scrape_result or not scrape_result.title:
            return {"status": "error", "message": f"刮削失败: 未找到 {movie.code} 的数据"}

        # 映射 ScrapeResult → JavMovie 字段
        movie.title = scrape_result.title
        if scrape_result.original_title:
            movie.original_title = scrape_result.original_title

        # ── 资源下载：将远程封面/预览图/头像下载到本地 ──
        from app.utils.media_helpers import (
            ensure_movie_media_local,
            ensure_actor_avatar_local,
        )

        # 下载封面/背景图/缩略图到 L:/data/movies/jav/{code}/
        local_media = await ensure_movie_media_local(
            module_name="jav", code=movie.code,
            cover_url=scrape_result.cover_url,
            fanart_url=scrape_result.poster_url,
            thumb_url=scrape_result.thumb_url,
        )
        # 封面统一裁剪为竖版 2:3 人物海报（横向大图/过窄图就地主裁）
        try:
            from app.utils.media_helpers import crop_cover_to_portrait, get_movie_cover_path
            crop_cover_to_portrait(get_movie_cover_path("jav", movie.code))
        except Exception:
            pass
        # 存本地路径到数据库
        if local_media.get("cover"):
            movie.cover_url = local_media["cover"]
        if local_media.get("fanart"):
            movie.poster_url = local_media["fanart"]
        if local_media.get("thumb"):
            movie.thumb_url = local_media["thumb"]
        if scrape_result.poster_url:
            movie.poster_url = scrape_result.poster_url
        if scrape_result.release_date:
            movie.release_date = str(scrape_result.release_date)
        if scrape_result.duration:
            movie.duration = scrape_result.duration
        if scrape_result.rating:
            movie.rating = scrape_result.rating
        if scrape_result.plot:
            movie.plot = scrape_result.plot
        if scrape_result.studio:
            movie.studio = scrape_result.studio
        if scrape_result.series:
            movie.series = scrape_result.series
        if scrape_result.label:
            movie.label = scrape_result.label
        if scrape_result.is_mosaic is not None:
            movie.is_mosaic = scrape_result.is_mosaic
        if scrape_result.is_uncensored is not None:
            movie.is_uncensored = scrape_result.is_uncensored
        if scrape_result.is_chinese is not None:
            movie.is_chinese = scrape_result.is_chinese

        # 兜底：爬虫未提取出 is_chinese/is_uncensored（如 JavDB 不写 is_chinese）时，
        # 从视频文件名/目录名后缀（[中字] / -C / -UC / -无码 等）补全。仅做加法，不覆盖已有 True。
        try:
            from app.tasks.base_scanner import detect_version_flags
            from pathlib import Path
            _name_candidates = []
            if getattr(movie, "file_path", None):
                _fp = str(movie.file_path)
                _name_candidates.append(_fp)
                _parent = Path(_fp).parent.name
                if _parent:
                    _name_candidates.append(_parent)
            if getattr(movie, "code", None):
                _name_candidates.append(str(movie.code))
            for _cand in _name_candidates:
                try:
                    _flags = detect_version_flags(_cand)
                except Exception:
                    continue
                if not movie.is_chinese and _flags.get("is_chinese"):
                    movie.is_chinese = True
                if not movie.is_uncensored and _flags.get("is_uncensored"):
                    movie.is_uncensored = True
                if not getattr(movie, "is_leak", None) and _flags.get("is_leak"):
                    movie.is_leak = True
                if not getattr(movie, "is_4k", None) and _flags.get("is_4k"):
                    movie.is_4k = True
                # 🔴 2026-10-22：高清无码 LTX（-LTX / -C-LTX）
                if not getattr(movie, "is_hd_uncensored", None) and _flags.get("is_hd_uncensored"):
                    movie.is_hd_uncensored = True
                    # LTX 本身就是无码，顺带补 is_mosaic=False（与 detect_version_flags 口径一致）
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
        if scrape_result.genres:
            movie.genre = ",".join(scrape_result.genres)
        if scrape_result.tags:
            movie.tag = ",".join(scrape_result.tags)
        if scrape_result.sample_images:
            import json
            movie.sample_images = json.dumps(scrape_result.sample_images, ensure_ascii=False)

        # 演员
        if scrape_result.actors:
            seen_names: set[str] = set()
            actor_names: list[str] = []
            for a in scrape_result.actors:
                name = a.name.strip()
                if name and name not in seen_names:
                    seen_names.add(name)
                    actor_names.append(name)
            movie.actor = ",".join(actor_names)

            for actor_info in scrape_result.actors:
                existing = await session.execute(
                    select(JavActor).where(JavActor.name == actor_info.name)
                )
                db_actor = existing.scalar_one_or_none()
                if db_actor:
                    db_actor.movie_count += 1
                    if not db_actor.avatar_url and actor_info.avatar_url:
                        # 下载头像到 L:/data/avatars/{name}.jpg
                        local_avatar = await ensure_actor_avatar_local(
                            actor_info.name, actor_info.avatar_url
                        )
                        db_actor.avatar_url = local_avatar or actor_info.avatar_url
                    if not db_actor.source_site:
                        db_actor.source_site = scrape_result.source
                else:
                    # 下载头像到 L:/data/avatars/{name}.jpg
                    local_avatar = await ensure_actor_avatar_local(
                        actor_info.name, actor_info.avatar_url
                    )
                    session.add(JavActor(
                        name=actor_info.name,
                        avatar_url=local_avatar or actor_info.avatar_url,
                        source="scraper",
                        source_site=scrape_result.source,
                        movie_count=1,
                    ))

        # 来源信息
        movie.source = scrape_result.source
        if scrape_result.source_url:
            movie.source_url = scrape_result.source_url
        movie.status = "scraped"
        await session.commit()

        return {
            "status": "ok",
            "message": f"刮削成功: {scrape_result.title}",
            "source": scrape_result.source,
            "actors": [a.name for a in scrape_result.actors] if scrape_result.actors else [],
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"JAV 刮削失败 [{movie_id}]: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        await session.close()


@router.post("/movies/force-scrape")
async def force_scrape_jav_movie(data: dict):
    """特殊刮削：按番号 + 指定 JAVDB/JAVBUS 链接强制重刮

    解决同番号多个条目导致自动刮削匹配到错误信息的问题：
    1. 用户提供正确的详情页链接（或指定站点），后端直接抓取该链接，
       不经过搜索，避免匹配到错误条目；
    2. 刮削前先清理影片文件夹下已刮削的旧数据（NFO/图片），再重新刮削。
    """
    import shutil
    from pathlib import Path as _Path
    from sqlalchemy import select
    from app.db.jav_models import JavMovie, JavActor
    from app.utils.media_helpers import (
        get_movie_local_dir,
        ensure_movie_media_local,
        ensure_actor_avatar_local,
    )

    code = str(data.get("code") or "").strip().upper()
    url = str(data.get("url") or "").strip()
    site = str(data.get("site") or "").strip().lower()
    movie_id = data.get("movie_id")

    if not code:
        raise HTTPException(status_code=400, detail="番号不能为空")

    # 站点判定：URL 域名优先，其次 site 参数
    low_url = url.lower()
    if "javdb" in low_url:
        site = "javdb"
    elif "javbus" in low_url:
        site = "javbus"
    if site not in ("javdb", "javbus"):
        raise HTTPException(status_code=400, detail="请提供 JAVDB 或 JAVBUS 的详情链接，或指定站点")

    db = get_jav_db()
    session = await db.get_session()
    try:
        # 定位影片
        if movie_id:
            movie = await session.get(JavMovie, movie_id)
        else:
            movie = await session.scalar(select(JavMovie).where(JavMovie.code == code))
        if not movie:
            raise HTTPException(status_code=404, detail=f"库中未找到番号 {code} 的影片，请确认番号正确")

        # ── 1. 清理已刮削到文件夹下的旧数据 ──
        removed = []
        media_dir = get_movie_local_dir("jav", movie.code)
        try:
            if media_dir.exists():
                shutil.rmtree(media_dir, ignore_errors=True)
                removed.append(str(media_dir))
        except Exception as e:
            logger.warning(f"清理媒体目录失败 {media_dir}: {e}")
        if movie.file_path:
            video_dir = _Path(movie.file_path).parent
            try:
                for nfo in video_dir.glob("*.nfo"):
                    nfo.unlink(missing_ok=True)
                    removed.append(str(nfo))
            except Exception as e:
                logger.warning(f"清理 NFO 失败 {video_dir}: {e}")
        # 清空库中旧媒体引用，避免残留 404
        movie.cover_url = None
        movie.poster_url = None
        movie.thumb_url = None
        movie.sample_images = None
        await session.commit()

        # ── 2. 刮削 ──
        if url:
            # 直接按用户提供的详情链接刮削（不搜索，避免匹配错条目）
            if site == "javdb":
                from app.crawlers.javdb import JavDBCrawler
                crawler = JavDBCrawler()
            else:
                from app.crawlers.javbus import JavBusCrawler
                crawler = JavBusCrawler()
            scrape_result = await crawler.scrape_url(url, code)
        else:
            # 无链接：指定站点按番号搜索刮削
            from app.scraper.engine import get_scraper_engine
            engine = get_scraper_engine()
            scrape_result = await engine.scrape_number(code, sources=[site], module="jav")

        if not scrape_result or not scrape_result.title:
            return {
                "status": "error",
                "message": f"刮削失败: {site} 未返回 {code} 的数据（请检查链接是否正确、站点是否可达）",
                "removed": removed,
            }

        # ── 3. 写库（字段映射与 scrape_jav_movie 一致） ──
        old_actor_names = {n.strip() for n in (movie.actor or "").split(",") if n.strip()}
        movie.title = scrape_result.title
        if scrape_result.original_title:
            movie.original_title = scrape_result.original_title
        if scrape_result.release_date:
            movie.release_date = str(scrape_result.release_date)
        if scrape_result.duration:
            movie.duration = scrape_result.duration
        if scrape_result.rating:
            movie.rating = scrape_result.rating
        if scrape_result.plot:
            movie.plot = scrape_result.plot
        if scrape_result.studio:
            movie.studio = scrape_result.studio
        if scrape_result.series:
            movie.series = scrape_result.series
        if scrape_result.label:
            movie.label = scrape_result.label
        if scrape_result.is_mosaic is not None:
            movie.is_mosaic = scrape_result.is_mosaic
        if scrape_result.is_uncensored is not None:
            movie.is_uncensored = scrape_result.is_uncensored
        if scrape_result.is_chinese is not None:
            movie.is_chinese = scrape_result.is_chinese
        if scrape_result.genres:
            movie.genre = ",".join(scrape_result.genres)
        if scrape_result.tags:
            movie.tag = ",".join(scrape_result.tags)
        if scrape_result.sample_images:
            import json
            movie.sample_images = json.dumps(scrape_result.sample_images, ensure_ascii=False)

        # 媒体下载到标准落盘目录 {data}/movies/jav/{code}/
        local_media = await ensure_movie_media_local(
            module_name="jav", code=movie.code,
            cover_url=scrape_result.cover_url,
            fanart_url=scrape_result.poster_url,
            thumb_url=scrape_result.thumb_url,
        )
        if local_media.get("cover"):
            movie.cover_url = local_media["cover"]
        if local_media.get("fanart"):
            movie.poster_url = local_media["fanart"]
        if local_media.get("thumb"):
            movie.thumb_url = local_media["thumb"]

        # 演员：写文本字段 + 复用/创建 JavActor + 重算作品数
        new_actor_names: set = set()
        if scrape_result.actors:
            actor_names = [a.name for a in scrape_result.actors]
            movie.actor = ",".join(actor_names)
            new_actor_names = {n for n in actor_names if n}
            for actor_info in scrape_result.actors:
                if not actor_info.name:
                    continue
                existing = await session.scalar(select(JavActor).where(JavActor.name == actor_info.name))
                if existing:
                    if not existing.avatar_url and actor_info.avatar_url:
                        local_avatar = await ensure_actor_avatar_local(
                            actor_info.name, actor_info.avatar_url
                        )
                        existing.avatar_url = local_avatar or actor_info.avatar_url
                    if not existing.source_site:
                        existing.source_site = scrape_result.source
                else:
                    local_avatar = await ensure_actor_avatar_local(
                        actor_info.name, actor_info.avatar_url
                    )
                    session.add(JavActor(
                        name=actor_info.name,
                        avatar_url=local_avatar or actor_info.avatar_url,
                        source="scraper",
                        source_site=scrape_result.source,
                        movie_count=0,
                    ))
        else:
            movie.actor = None

        # 来源信息
        movie.source = scrape_result.source
        if scrape_result.source_url:
            movie.source_url = scrape_result.source_url
        movie.status = "scraped"
        await session.commit()

        # 重算受影响演员作品数（重刮可能改变演员列表，不能累加）
        affected = new_actor_names | old_actor_names
        if affected:
            from app.utils.actor_alias import count_actor_movies
            actors = (await session.execute(
                select(JavActor).where(JavActor.name.in_(list(affected)))
            )).scalars().all()
            for actor in actors:
                actor.movie_count = await count_actor_movies(session, JavMovie, actor)
            await session.commit()

        # ── 4. 生成 NFO（回写到视频所在目录，失败不阻断） ──
        nfo_path = None
        try:
            from app.output.nfo import NFOGenerator
            out_dir = str(movie.output_dir) if movie.output_dir else (str(_Path(movie.file_path).parent) if movie.file_path else "")
            if out_dir:
                gen = NFOGenerator(output_dir=out_dir)
                nfo_path = gen.generate_from_movie(
                    movie=movie, movie_dir=None, kodi_compatible=True,
                    actor_names=sorted(new_actor_names) if new_actor_names else None,
                )
        except Exception as e:
            logger.warning("JAV 特殊刮削 NFO 生成失败: %s", e)

        return {
            "status": "ok",
            "message": f"刮削成功: {scrape_result.title}",
            "source": scrape_result.source,
            "actors": sorted(new_actor_names),
            "removed": removed,
            "nfo": nfo_path,
        }
    finally:
        await session.close()


@router.post("/movies/scrape-all-pending")
async def scrape_all_pending_jav(background_tasks: BackgroundTasks):
    """后台批量刮削所有 status=pending 的 JAV 影片"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.status == "pending").order_by(JavMovie.id.desc())
        result = await session.execute(stmt)
        pending = result.scalars().all()
    finally:
        await session.close()

    if not pending:
        return {"status": "ok", "message": "没有待刮削的影片", "total": 0}

    async def _run():
        """批量刮削：刮削 + 落盘（封面/背景/预览图/NFO）+ 完整写库"""
        from app.config.manager import DATA_DIR
        from app.db.jav_models import JavMovie
        from app.scraper.engine import get_scraper_engine
        from app.scraper.workflow import ScraperWorkflow
        from sqlalchemy import select

        s0 = await db.get_session()
        try:
            rows = (
                await s0.execute(
                    select(JavMovie.id, JavMovie.code, JavMovie.file_path)
                    .where(JavMovie.status == "pending")
                    .order_by(JavMovie.id.desc())
                )
            ).all()
        finally:
            await s0.close()

        engine = get_scraper_engine()
        workflow = ScraperWorkflow(str(DATA_DIR / "movies"))

        success = 0
        failed = 0
        total = len(rows)
        for mid, code, fpath in rows:
            try:
                scrape_result = await engine.scrape_number(code)
                if scrape_result and scrape_result.title:
                    # 强制对齐库中番号：避免刮削源返回不同写法时新建重复记录
                    scrape_result.code = code
                    await workflow.persist(
                        scrape_result,
                        file_path=fpath,
                        module="jav",
                        number=code,
                    )
                    success += 1
                else:
                    failed += 1
            except Exception as e:
                logger.warning(f"JAV 刮削失败 {code}: {e}")
                failed += 1
            done = success + failed
            if done % 20 == 0:
                logger.info(f"JAV 批量刮削进度: {done}/{total} (成功 {success}, 失败 {failed})")
        logger.info(f"JAV 批量刮削完成: 成功 {success}, 失败 {failed}")

    background_tasks.add_task(_run)

    return {
        "status": "started",
        "total": len(pending),
        "message": f"JAV 批量刮削已启动，共 {len(pending)} 部待刮削影片",
    }


# ========== NFO 导入端点 ==========


@router.post("/movies/import-nfo")
async def import_jav_nfo(
    background_tasks: BackgroundTasks,
    media_dir: Optional[str] = Query(None, description="指定扫描目录，不传则使用配置中的所有 JAV 媒体目录"),
    recursive: bool = Query(True, description="是否递归扫描子目录"),
):
    """从 JAV 媒体目录扫描 NFO 文件并导入到 JavMovie 表

    扫描视频文件同目录下的 *.nfo 文件，解析元数据（标题、封面、演员、简介等），
    写入 JAV 模块数据库（JavMovie + JavActor）。
    已有 scraped 状态的影片不会覆盖。
    """
    from app.config.manager import get_config

    config = get_config()

    # 确定扫描目录
    if media_dir:
        dirs = [media_dir]
    else:
        dirs = config.modules.jav.media_dirs

    if not dirs:
        return {"status": "error", "message": "未配置 JAV 媒体目录，请先在配置中设置"}

    # 收集所有 NFO 文件
    import os
    from pathlib import Path

    nfo_files: list[str] = []
    for d in dirs:
        d_path = Path(d)
        if not d_path.exists():
            logger.warning(f"媒体目录不存在: {d}")
            continue

        if recursive:
            walk_gen = os.walk(d_path)
        else:
            walk_gen = [(str(d_path), [], [f.name for f in d_path.iterdir() if f.is_file()])]

        for root, _, files in walk_gen:
            for f in files:
                if f.lower().endswith(".nfo"):
                    nfo_path = os.path.join(root, f)
                    nfo_files.append(nfo_path)

    if not nfo_files:
        return {"status": "ok", "message": f"在 {len(dirs)} 个目录中未找到任何 NFO 文件", "total": 0}

    async def _run_import():
        """后台执行 NFO 导入"""
        from app.db.jav_models import JavMovie, JavActor
        from app.importer.nfo_parser import NFOParser
        from sqlalchemy import select

        parser = NFOParser()
        imported = 0
        skipped = 0
        errors = 0

        for nfo_path in nfo_files:
            try:
                # 解析 NFO
                imported_movie = parser.parse(nfo_path)
                if not imported_movie or not imported_movie.code:
                    skipped += 1
                    continue

                code = imported_movie.code.upper()
                s = await db.get_session()
                try:
                    # 检查是否已存在
                    st = select(JavMovie).where(JavMovie.code == code)
                    r = await s.execute(st)
                    mv = r.scalar_one_or_none()

                    if mv:
                        # 已存在的影片只补全缺失字段
                        updates = []
                        if mv.title is None and imported_movie.title:
                            mv.title = imported_movie.title
                            updates.append("title")
                        if mv.original_title is None and imported_movie.original_title:
                            mv.original_title = imported_movie.original_title
                            updates.append("original_title")
                        if mv.plot is None and imported_movie.plot:
                            mv.plot = imported_movie.plot
                            updates.append("plot")
                        if mv.release_date is None and imported_movie.release_date:
                            mv.release_date = imported_movie.release_date.strftime("%Y-%m-%d")
                            updates.append("release_date")
                        if mv.duration is None and imported_movie.duration:
                            mv.duration = imported_movie.duration
                            updates.append("duration")
                        if mv.studio is None and imported_movie.studio:
                            mv.studio = imported_movie.studio
                            updates.append("studio")
                        if mv.series is None and imported_movie.series:
                            mv.series = imported_movie.series
                            updates.append("series")
                        if imported_movie.genres and mv.genre is None:
                            mv.genre = ",".join(imported_movie.genres)
                            updates.append("genre")
                        if imported_movie.actors and mv.actor is None:
                            mv.actor = ",".join(imported_movie.actors)
                            updates.append("actor")
                        if imported_movie.is_chinese is not None and mv.is_chinese is None:
                            mv.is_chinese = imported_movie.is_chinese
                        if imported_movie.is_uncensored is not None and mv.is_uncensored is None:
                            mv.is_uncensored = imported_movie.is_uncensored
                        if mv.source is None or mv.source == "folder":
                            mv.source = "nfo"

                        # 封面图片：检查 NFO 同目录下的同名图片
                        nfo_dir = Path(nfo_path).parent
                        for img_name in ["poster.jpg", "poster.png", "cover.jpg", "fanart.jpg"]:
                            img_path = nfo_dir / img_name
                            if img_path.exists() and mv.cover_url is None:
                                mv.cover_url = str(img_path)
                                updates.append("cover_url")
                                break

                        if updates:
                            await s.commit()
                            imported += 1
                        else:
                            skipped += 1
                    else:
                        # 新建影片
                        cover_url = None
                        nfo_dir = Path(nfo_path).parent
                        for img_name in ["poster.jpg", "poster.png", "cover.jpg", "fanart.jpg"]:
                            img_path = nfo_dir / img_name
                            if img_path.exists():
                                cover_url = str(img_path)
                                break

                        new_movie = JavMovie(
                            code=code,
                            title=imported_movie.title or code,
                            original_title=imported_movie.original_title,
                            plot=imported_movie.plot,
                            release_date=imported_movie.release_date.strftime("%Y-%m-%d") if imported_movie.release_date else None,
                            duration=imported_movie.duration,
                            studio=imported_movie.studio,
                            series=imported_movie.series,
                            genre=",".join(imported_movie.genres) if imported_movie.genres else None,
                            actor=",".join(imported_movie.actors) if imported_movie.actors else None,
                            cover_url=cover_url,
                            is_chinese=imported_movie.is_chinese if imported_movie.is_chinese else False,
                            is_uncensored=imported_movie.is_uncensored if imported_movie.is_uncensored else False,
                            is_leak=imported_movie.is_leak if imported_movie.is_leak else False,
                            is_4k=imported_movie.is_4k if imported_movie.is_4k else False,
                            source="nfo",
                            status="pending",
                        )
                        s.add(new_movie)

                        # 演员同步
                        if imported_movie.actors:
                            for actor_name in imported_movie.actors:
                                ex = await s.execute(select(JavActor).where(JavActor.name == actor_name))
                                if not ex.scalar_one_or_none():
                                    s.add(JavActor(name=actor_name, source="nfo"))

                        await s.commit()
                        imported += 1

                finally:
                    await s.close()

            except Exception as e:
                logger.debug(f"NFO 导入失败 [{nfo_path}]: {e}")
                errors += 1

        logger.info(f"JAV NFO 导入完成: 导入/更新 {imported}, 跳过 {skipped}, 错误 {errors}")

    background_tasks.add_task(_run_import)

    return {
        "status": "started",
        "total": len(nfo_files),
        "message": f"NFO 导入已启动，共发现 {len(nfo_files)} 个 NFO 文件",
    }


# ========== 封面/预览图文件代理 ==========

import os as _os
from pathlib import Path as _Path
from fastapi import Request as _Request


@router.get("/movies/{movie_id}/cover/file")
async def get_jav_cover_file(movie_id: int, decrypt: int = Query(0, description="1=返回前就地 XOR 解密（预览乱码封面用）")):
    """获取 JAV 模块影片封面图片文件

    纯本地查找，绝不连接外网。
    返回优先级：
    1. {data_base}/movies/jav/{code}/poster.jpg（规范目录下本地文件，刮削时已下载）
    2. DB 中 cover_url/poster_url/thumb_url 的本地路径
    3. 视频所在目录下的 poster.jpg/cover.jpg 等
    4. 内置 SVG 占位图

    decrypt=1 时对返回文件就地 XOR 解密（JavDB CDN 混淆），
    用于「封面问题修复」页预览乱码封面的修复效果。
    """
    from fastapi.responses import FileResponse, Response
    from app.utils.media_helpers import (
        fast_file_exists,
        get_movie_cover_path,
        get_movie_fanart_path,
        get_movie_thumb_path,
    )

    def _resp(path, media_type, cache=True):
        """返回本地文件（整文件读入内存一次返回）。

        🔴 2026-12-16：不再用 FileResponse 按 stat size 流式发送——封面很小，
        并发重写 / 网络盘抖动时实际可读字节会少于声明的 Content-Length，
        uvicorn 必抛 RuntimeError("Response content shorter than Content-Length")
        （日志实测 GET /api/v1/jav/movies/10159/cover/file）。
        按实际读到的字节构造 Response，Content-Length 恒等于 body 长度。
        """
        try:
            data = _Path(path).read_bytes()
        except OSError:
            return Response(status_code=404)
        if not data:
            return Response(status_code=404)
        if decrypt:
            try:
                from app.utils.media_helpers import maybe_decrypt_javdb_image
                data = maybe_decrypt_javdb_image(data)
                media_type = "image/jpeg"
            except Exception:
                pass
        cache_value = "no-cache" if (decrypt or not cache) else "public, max-age=86400"
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": cache_value},
        )

    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.id == movie_id)
        result = await session.execute(stmt)
        movie = result.scalar_one_or_none()
        if not movie:
            raise HTTPException(status_code=404, detail="影片不存在")

        # 1) 规范目录：{data_base}/movies/jav/{code}/poster.jpg（最快命中）
        if movie.code:
            for get_path in (get_movie_cover_path, get_movie_fanart_path, get_movie_thumb_path):
                p = get_path("jav", movie.code)
                if fast_file_exists(str(p)):
                    return _resp(p, _image_media_type(str(p)))

        # 2) DB 中 cover_url/poster_url/thumb_url 的本地路径
        for attr in ("cover_url", "poster_url", "thumb_url"):
            url = getattr(movie, attr, None)
            if not url:
                continue
            if not url.startswith(("http://", "https://", "/")):
                if fast_file_exists(url):
                    return _resp(url, _image_media_type(url))

        # 2.5) DB 中 cover_url/poster_url/thumb_url 是远程 URL 时，尝试下载到规范目录
        if movie.code:
            # 从 cover_url 提取域名作为 referer（防盗链绕过）
            cover_url_str = movie.cover_url or movie.poster_url or movie.thumb_url or ""
            ref_domain = ""
            if cover_url_str.startswith(("http://", "https://")):
                try:
                    from urllib.parse import urlparse
                    ref_domain = f"{urlparse(cover_url_str).scheme}://{urlparse(cover_url_str).netloc}/"
                except Exception:
                    pass
            for attr in ("cover_url", "poster_url", "thumb_url"):
                url = getattr(movie, attr, None)
                if url and url.startswith(("http://", "https://")):
                    # 确定目标文件名
                    target = get_movie_cover_path("jav", movie.code)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        import httpx
                        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                            resp = await asyncio.wait_for(
                                client.get(url, headers={"Referer": ref_domain} if ref_domain else None),
                                timeout=15.0,
                            )
                            if resp.status_code == 200 and len(resp.content) > 500:
                                from app.utils.media_helpers import maybe_decrypt_javdb_image
                                content = maybe_decrypt_javdb_image(resp.content)
                                with open(target, "wb") as f:
                                    f.write(content)
                                # 同时尝试下载 fanart 和 thumb
                                if attr == "cover_url" and movie.poster_url and movie.poster_url.startswith(("http://", "https://")):
                                    try:
                                        fanart_target = get_movie_fanart_path("jav", movie.code)
                                        fresp = await asyncio.wait_for(
                                            client.get(movie.poster_url, headers={"Referer": ref_domain} if ref_domain else None),
                                            timeout=10.0,
                                        )
                                        if fresp.status_code == 200 and len(fresp.content) > 500:
                                            fanart_target.parent.mkdir(parents=True, exist_ok=True)
                                            with open(fanart_target, "wb") as f:
                                                f.write(maybe_decrypt_javdb_image(fresp.content))
                                    except Exception:
                                        pass
                                if fast_file_exists(str(target)):
                                    return _resp(target, _image_media_type(str(target)))
                    except Exception:
                        pass
                    break  # 只尝试第一个有效的远程 URL

        # 3) 视频所在目录下的 poster.jpg/cover.jpg/fanart.jpg/thumb.jpg
        if movie.file_path:
            try:
                video_dir = _Path(movie.file_path).parent
                for img_name in ["poster.jpg", "poster.png", "cover.jpg", "fanart.jpg", "thumb.jpg"]:
                    img_path = video_dir / img_name
                    if await asyncio.wait_for(
                        asyncio.to_thread(lambda p=img_path: p.exists() and p.is_file()),
                        timeout=3.0,
                    ):
                        return _resp(img_path, _image_media_type(img_name))
            except asyncio.TimeoutError:
                logger.debug(f"JAV封面: 扫描视频目录超时 [movie_id={movie_id}]")

        # 4) 全部找不到：返回内置 SVG 占位图（不连外网）
        from fastapi.responses import HTMLResponse
        _placeholder = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="360" '
            'viewBox="0 0 240 360"><rect fill="#f0f0f0" width="240" height="360"/>'
            '<text x="120" y="180" text-anchor="middle" fill="#bbb" '
            'font-size="14">暂无封面</text></svg>'
        )
        return HTMLResponse(content=_placeholder, media_type="image/svg+xml",
                            headers={"Cache-Control": "no-cache"})
    finally:
        await session.close()


def _image_media_type(path: str) -> str:
    ext = _Path(path).suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


# ========== 播放端点 ==========

import os as _os
from pathlib import Path as _Path
from fastapi import Request as _Request

_VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".ts", ".m2ts", ".m4v", ".3gp", ".ogv"}


@router.get("/movies/{movie_id}/play")
async def play_jav_movie(movie_id: int):
    """获取 JAV 影片播放信息（含 file_path）"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.id == movie_id)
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
async def play_jav_video_file(movie_id: int, request: _Request):
    """JAV 影片视频流播放（支持 Range 请求）"""
    from starlette.responses import StreamingResponse, Response

    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.id == movie_id)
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
async def get_jav_external_play_url(movie_id: int, request: _Request, protocol: str = "http"):
    """获取 JAV 影片外部播放地址"""
    db = get_jav_db()
    session = await db.get_session()
    try:
        from app.db.jav_models import JavMovie
        from sqlalchemy import select

        stmt = select(JavMovie).where(JavMovie.id == movie_id)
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
            play_url = f"{base}/api/v1/jav/movies/{movie_id}/play/file"
            return {"protocol": "http", "play_url": play_url, "player_command": play_url, "copy_text": play_url}
        else:
            return {"protocol": "direct", "play_url": movie.file_path, "player_command": movie.file_path, "copy_text": movie.file_path}
    finally:
        await session.close()


# ========== 文件夹归属检测 / 回填 ==========
# 用途：演员文件夹里存放的一定是该演员的作品。很多素人企划片的 movies.actor 只写了
# "佚名"/素人名/艺名，导致演员页作品数少于文件夹里的实际文件数。此功能扫描所有
# JAV 有码文件夹，找出「文件夹归属演员未写入 actor 字段」的影片并支持一键回填。


@router.get("/folder-check")
async def folder_check(actor: Optional[str] = Query(None, description="仅关注某演员（可模糊）")):
    """检测全部影片的文件夹归属 vs actor 字段差异"""
    from app.utils.folder_actor_check import analyze

    result = await analyze(actor_filter=actor)
    return result


class FolderFillRequest(BaseModel):
    actor: Optional[str] = Field(None, description="仅回填指定演员相关的影片；空 = 全部")


@router.post("/folder-check/fill")
async def folder_check_fill(data: FolderFillRequest, background_tasks: BackgroundTasks):
    """一键回填：把文件夹归属演员追加写入 movies.actor 并重算 movie_count"""
    actor_filter = (data.actor or "").strip() or None

    async def _run():
        from app.utils.folder_actor_check import apply_fill

        updated = await apply_fill(actor_filter=actor_filter)
        logger.info("folder-check/fill 完成，更新 %s 部（actor=%s）", updated, actor_filter)

    background_tasks.add_task(_run)
    return {"status": "started", "actor": actor_filter}


# ========== 封面问题检测与批量修复 ==========
# 背景：JavDB 等 CDN 对 JPEG 做 XOR 混淆（key=data[0]），旧下载链路未解密，
# 导致大量封面落盘为乱码（文件头 CE-31-16-... 而非 FFD8），图片无法打开。
# 本模块提供：
#   1) GET /jav/covers/problems —— 全量扫描，列出本地存在但损坏/乱码的封面
#   2) POST /jav/covers/fix     —— 批量修复（就地 XOR 解密 + 解密后仍损坏的自动重下）

# 封面文件规约（规范目录 {data_base}/movies/jav/{code}/ 下）
_COVER_NAMES = ("poster.jpg", "fanart.jpg", "thumb.jpg", "cover.jpg")

# 刮削来源 → 详情页基址（构造防盗链 Referer，与 movies.py 保持一致）
_SOURCE_DETAIL_BASE_JAV = {
    "javbus": "https://www.javbus.com",
    "javdb": "https://javdb.com",
    "javdatabase": "https://javdatabase.com",
    "avmoo": "https://avmoo.shop",
    "avsox": "https://avsox.click",
    "fanart": "https://fanart.tv",
}

# 问题类型 → 中文说明（前端展示用）
_COVER_PROBLEM_LABELS = {
    "xor_garbled": "CDN 混淆乱码（可解密修复）",
    "decoded_broken": "解码失败/半截文件",
    "too_small": "文件过小（下载残留）",
}


def _inspect_cover_problem(path) -> Optional[str]:
    """检测单个封面文件的问题类型。

    Returns:
        None             = 图片正常
        "xor_garbled"    = JavDB XOR 混淆乱码（maybe_decrypt_javdb_image 可原地修复）
        "decoded_broken" = 非混淆但 PIL 无法解码（半截下载/格式损坏）
        "too_small"      = 体积过小或分辨率过低（下载残留/占位图）

    性能：只用 read(8) 做快速预筛——XOR 混淆与「头非 JPEG」类问题无需 PIL，
    仅对头正常（FFD8）的 JPEG 才做完整解码校验，避免网络盘全量 PIL 解码。
    """
    try:
        p = _Path(path)
        if not p.exists() or not p.is_file():
            return None  # 缺失文件不在本次范围（由缺图补刮流程处理）
        if p.stat().st_size < 2000:
            return "too_small"
        with open(p, "rb") as f:
            head = f.read(8)
    except OSError:
        return "decoded_broken"
    if len(head) < 3:
        return "decoded_broken"
    # XOR 混淆特征：key = data[0]，且 data[1]^key=0xFF、data[2]^key=0xD8
    if head[:2] != b"\xff\xd8" and (
        (head[1] ^ head[0]) == 0xFF and (head[2] ^ head[0]) == 0xD8
    ):
        return "xor_garbled"
    # 头不是 JPEG（FFD8）→ 大概率损坏（乱码/半截），交给 PIL 兜底判定
    # （PNG 等其它合法格式头也非 FFD8，PIL 能解码则视为正常）
    from app.utils.media_helpers import _is_image_broken
    if head[:2] != b"\xff\xd8":
        return "decoded_broken" if _is_image_broken(p) else None
    # JPEG 头正常 → 完整解码校验（verify+load，兜住半截 JPEG）
    if not _is_image_broken(p):
        return None
    return "decoded_broken"


def _decrypt_file_inplace(path) -> bool:
    """就地 XOR 解密单个封面文件，返回是否实际解密（内容被改写）。"""
    from app.utils.media_helpers import maybe_decrypt_javdb_image
    try:
        p = _Path(path)
        data = p.read_bytes()
        new_data = maybe_decrypt_javdb_image(data)
        if new_data == data:
            return False
        p.write_bytes(new_data)
        return True
    except OSError:
        return False


# 封面扫描结果缓存（避免筛选/刷新时反复全量扫描网络盘）
_cover_scan_cache: dict = {"ts": 0.0, "problems": None, "type_counts": None}
_COVER_SCAN_TTL = 120.0

# 封面批量修复进度（后台任务写入，前端轮询显示实时进度）
_cover_fix_state: dict = {
    "running": False, "done": 0, "total": 0,
    "failed": 0, "no_url": 0, "started_at": 0.0,
}


def _scan_cover_dir_sync(entry, movie_by_code: dict) -> Optional[dict]:
    """同步扫描单个番号目录的问题封面（放入线程池并发执行）。

    返回 None = 该目录没有问题封面。
    """
    code = entry.name
    files: list[dict] = []
    for name in _COVER_NAMES:
        p = entry / name
        if not p.exists():
            continue
        t = _inspect_cover_problem(p)
        if not t:
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        files.append({"name": name, "type": t, "size": size})
    if not files:
        return None
    movie = movie_by_code.get(code)
    return {
        "movie_id": movie["movie_id"] if movie else None,
        "code": code,
        "title": movie["title"] if movie else code,
        "cover_url": movie["cover_url"] if movie else "",
        "files": files,
    }


async def _scan_cover_problems(type_filter: Optional[str] = None, limit: int = 2000, force: bool = False):
    """全量扫描 JAV 规范目录下的问题封面。

    只检查「文件存在但不完整」的图（缺失图由缺图补刮流程处理）。
    性能优化：
    1. 快速预筛免 PIL（_inspect_cover_problem 只 read 文件头）
    2. asyncio.to_thread 并发扫描目录（网络盘 I/O 并行）
    3. 结果 TTL 缓存（120s），前端刷新/筛选不再重复全量扫描
    Returns: (problems, type_counts)
    """
    import time as _time
    from sqlalchemy import select
    from app.db.jav_models import JavMovie
    from app.utils.media_helpers import get_module_movies_dir

    now = _time.monotonic()
    cache = _cover_scan_cache
    if not force and cache["problems"] is not None and now - cache["ts"] < _COVER_SCAN_TTL:
        problems, type_counts = cache["problems"], cache["type_counts"]
    else:
        # 1) 先查库建 code 索引（关闭会话后再做慢速磁盘扫描）
        db = get_jav_db()
        session = await db.get_session()
        try:
            rows = await session.execute(
                select(
                    JavMovie.id, JavMovie.code, JavMovie.title,
                    JavMovie.cover_url, JavMovie.poster_url,
                )
            )
            movie_by_code: dict[str, dict] = {}
            for mid, code, title, cover_url, poster_url in rows:
                if not code:
                    continue
                movie_by_code[code] = {
                    "movie_id": mid,
                    "code": code,
                    "title": title or code,
                    "cover_url": cover_url or poster_url or "",
                }
        finally:
            await session.close()

        # 2) 收集全部番号目录，并发检测（网络盘 I/O 是主要瓶颈）
        base = get_module_movies_dir("jav")
        problems: list[dict] = []
        if base.exists():
            entries = [e for e in base.iterdir() if e.is_dir()]
            results = await asyncio.gather(
                *(asyncio.to_thread(_scan_cover_dir_sync, e, movie_by_code) for e in entries)
            )
            problems = [r for r in results if r is not None]

        # 3) 统计 + 缓存
        type_counts = {"xor_garbled": 0, "decoded_broken": 0, "too_small": 0}
        for it in problems:
            for f in it["files"]:
                type_counts[f["type"]] = type_counts.get(f["type"], 0) + 1
        cache.update({"ts": now, "problems": problems, "type_counts": type_counts})

    if type_filter:
        problems = [
            it for it in problems
            if any(f["type"] == type_filter for f in it["files"])
        ]
    problems.sort(key=lambda it: it["code"])
    return problems, type_counts


@router.get("/covers/problems")
async def list_cover_problems(
    type_filter: Optional[str] = Query(None, description="按问题类型过滤：xor_garbled / decoded_broken / too_small"),
    limit: int = Query(500, ge=1, le=5000),
    force: bool = Query(False, description="True=跳过缓存强制重新全量扫描"),
):
    """全量扫描 JAV 封面，列出本地存在但损坏/乱码的图片"""
    problems, type_counts = await _scan_cover_problems(type_filter=type_filter, limit=limit, force=force)
    return {
        "total": len(problems),
        "type_counts": type_counts,
        "problems": problems[:limit],
    }


class CoverFixRequest(BaseModel):
    codes: Optional[list[str]] = Field(None, description="要修复的番号列表；空 = 自动扫描全部有问题的")
    decrypt: bool = Field(True, description="先就地 XOR 解密乱码封面（纯本地，不联网）")
    redownload: bool = Field(True, description="解密后仍损坏的文件自动重新下载")
    fast: bool = Field(True, description="重下时跳过刮削，直接使用数据库已有的远程 URL（快；无 URL 才回退刮削）")


async def _redownload_one_images(movie, code: str, fast: bool = True) -> str:
    """对单部影片重下封面：刮削 → DB URL 兜底 → 落盘（含解密）→ 竖版裁剪。

    fast=True（默认）：跳过刮削，直接用 DB 里已有的 cover/poster URL 重下，
    半截文件（decoded_broken）多为 CDN 下载中断，重下即可修复，无需重新刮削；
    DB 无 URL 时才回退刮削。

    Returns:
        "ok" / "no_url" / "error"
    """
    from app.utils.media_helpers import (
        ensure_movie_media_local,
        crop_cover_to_portrait,
        get_movie_cover_path,
    )
    try:
        # 1) fast 模式：直接用 DB 已有远程 URL（无需刮削，批量修复快）
        cover_url = fanart_url = thumb_url = None
        referer = None
        if fast:
            cover_url = getattr(movie, "cover_url", None) or getattr(movie, "poster_url", None)
            fanart_url = getattr(movie, "fanart_url", None)
            thumb_url = getattr(movie, "thumb_url", None)

        # 2) 快速直下拿不到 URL → 回退刮削
        if not cover_url:
            from app.scraper.engine import ScraperEngine
            engine = ScraperEngine()
            result = await engine.scrape_number(code, module="jav")
            if result and result.is_valid() and not getattr(result, "cover_url", None):
                # 🔴 复用 movies.py 的兜底函数（canon 序），不再内联一份 4 源列表。
                #    旧内联值 ["javdb","avmoo","avsox","dmm_web"] 漏掉主力源
                #    javmenu/javmost/javbus，且与 movies.py 那份各自维护易漂移。
                from app.api.routes.movies import _refill_fallback_sources
                fb = await engine.scrape_number(
                    code, sources=_refill_fallback_sources(code), module="jav"
                )
                if fb and fb.is_valid() and getattr(fb, "cover_url", None):
                    result = fb

            if result and result.is_valid():
                cover_url = getattr(result, "cover_url", None) or getattr(result, "poster_url", None)
                fanart_url = getattr(result, "fanart_url", None)
                thumb_url = getattr(result, "thumb_url", None)
                src = getattr(result, "source", None)
                base = _SOURCE_DETAIL_BASE_JAV.get(src or "")
                if base and code:
                    referer = f"{base}/{code}"
        # 3) 刮削拿不到图 → 回退 DB 里已有的远程 URL（来源 URL 往往有效，重下即可修复）
        if not cover_url:
            cover_url = getattr(movie, "cover_url", None) or getattr(movie, "poster_url", None)
        if not referer and cover_url:
            from urllib.parse import urlparse
            p = urlparse(cover_url)
            if p.scheme and p.netloc:
                referer = f"{p.scheme}://{p.netloc}"
        if not cover_url:
            return "no_url"

        await ensure_movie_media_local(
            module_name="jav",
            code=code,
            cover_url=cover_url,
            fanart_url=fanart_url or cover_url,
            thumb_url=thumb_url or cover_url,
            referer=referer,
        )
        crop_cover_to_portrait(get_movie_cover_path("jav", code))

        # 回写数据库封面 URL
        if cover_url:
            from sqlalchemy import select
            from app.db.jav_models import JavMovie
            s2 = await get_jav_db().get_session()
            try:
                m = (await s2.execute(select(JavMovie).where(JavMovie.id == movie.id))).scalar_one_or_none()
                if m is not None:
                    m.cover_url = cover_url
                    m.poster_url = cover_url
                    await s2.commit()
            finally:
                await s2.close()
        return "ok"
    except Exception as e:
        logger.warning(f"封面重下失败 {code}: {e}")
        return "error"


@router.post("/covers/fix")
async def fix_cover_problems(data: CoverFixRequest, background_tasks: BackgroundTasks):
    """批量修复问题封面（后台执行）

    每部影片：
    1. 就地 XOR 解密乱码文件（decrypt=True，纯本地秒级完成）
    2. 解密后仍损坏的文件自动重下（redownload=True，走刮削 + DB URL 兜底）
    """
    from sqlalchemy import select
    from app.db.jav_models import JavMovie
    from app.utils.media_helpers import get_movie_local_dir

    codes = [c.strip() for c in (data.codes or []) if c and c.strip()]
    if not codes:
        problems, _ = await _scan_cover_problems()
        codes = [p["code"] for p in problems]
    if not codes:
        return {"status": "no_problems", "accepted": 0, "codes": []}

    import time as _time
    _cover_fix_state.update({
        "running": True, "done": 0, "total": len(codes),
        "failed": 0, "no_url": 0, "started_at": _time.time(),
    })

    async def _run():
        total = len(codes)
        for idx, code in enumerate(codes, start=1):
            try:
                movie_dir = get_movie_local_dir("jav", code)
                fixed_decrypt = 0
                remaining: list[dict] = []

                # 1) 就地 XOR 解密乱码封面 + 复查
                if movie_dir.exists():
                    for name in _COVER_NAMES:
                        p = movie_dir / name
                        if not p.exists():
                            continue
                        t = _inspect_cover_problem(p)
                        if t == "xor_garbled" and data.decrypt and _decrypt_file_inplace(p):
                            fixed_decrypt += 1
                        t2 = _inspect_cover_problem(p)
                        if t2:
                            remaining.append({"name": name, "type": t2})

                # 2) 解密后仍损坏 → 自动重下
                redownloaded = False
                if remaining and data.redownload:
                    s2 = await get_jav_db().get_session()
                    try:
                        movie = (await s2.execute(
                            select(JavMovie).where(JavMovie.code == code)
                        )).scalar_one_or_none()
                    finally:
                        await s2.close()
                    if movie:
                        ret = await _redownload_one_images(movie, code, fast=data.fast)
                        redownloaded = True
                        remaining = []
                        if movie_dir.exists():
                            for name in _COVER_NAMES:
                                p = movie_dir / name
                                if p.exists():
                                    t = _inspect_cover_problem(p)
                                    if t:
                                        remaining.append({"name": name, "type": t})
                        if ret == "no_url":
                            _cover_fix_state["no_url"] += 1

                logger.info(
                    "封面修复 %s：解密 %s 个，重下=%s，仍损坏=%s（%s/%s）",
                    code, fixed_decrypt, redownloaded,
                    [f["name"] for f in remaining], idx, total,
                )
            except Exception as e:
                logger.warning(f"封面修复失败 {code}: {e}")
                _cover_fix_state["failed"] += 1
            _cover_fix_state["done"] = idx
        # 修复完成 → 失效扫描缓存，下次查询自动重新全量扫描
        _cover_fix_state["running"] = False
        _cover_scan_cache["ts"] = 0.0

    background_tasks.add_task(_run)
    return {"status": "started", "accepted": len(codes), "codes": codes}


@router.get("/covers/fix/status")
async def cover_fix_status():
    """批量封面修复的后台任务进度"""
    return _cover_fix_state


# ---- 全量补全 nfo_cache ----
# 根因：movies.py 的 scrape_by_code/scrape_movie 遇到 NFO 缓存就直接返回
# source="nfo_cache"，从不请求外部站点。导致 NFO 导入的影片元数据不全、
# 番号预览图（{code}-poster/fanart/thumb.jpg）缺失。
#
# 本端点对每部 nfo_cache 影片执行：
#   ① 强制远程刮削（绕过 NFO 缓存），拿最新元数据 + 高清封面 URL
#   ② 下载封面到规范数据目录 poster.jpg/fanart.jpg/thumb.jpg（含 XOR 解密）
#   ③ 写番号预览图到视频源目录（复用 cover_refill._write_covers）
#   ④ 更新 DB：source / scraped_at / cover_url / 演员 / 系列 / NFO 等
# 前端通过 /jav/scrape/refill-nfo-cache/status 轮询实时进度。

_nfo_refill_state: dict = {
    "running": False, "done": 0, "total": 0,
    "scraped": 0, "no_source": 0, "failed": 0,
    "local_only": 0, "started_at": 0.0,
    "failed_list": [],     # 失败的番号清单：[{"code":..., "reason":...}, ...]，含 no_source/failed
    "failed_file": None,   # 任务结束后失败清单落盘路径（txt，每行 code | reason）
}


# ---- 刮削源熔断状态 ----
# JAVBUS 等站点被反爬限流/CDN 挂起时，curl_cffi 请求可能长时间不返回甚至
# 原生阻塞无法取消。连续失败达到阈值即临时熔断该源，后续补全自动跳过它，
# 优先使用 JAVDB API 等健康源，避免整批任务被一个坏源拖死。
_source_fail_streak: dict[str, int] = {}
_source_blackout_until: dict[str, float] = {}
_SOURCE_FAIL_THRESHOLD = 5       # 仅"确定性故障"连续失败 N 次才触发熔断（无有效结果不计）
_SOURCE_BLACKOUT_SECS = 180      # 熔断时长（秒）


def _source_in_blackout(src: str) -> bool:
    import time as _t
    return _source_blackout_until.get(src, 0.0) > _t.monotonic()


def _record_source_result(src: str, ok: bool, fatal: bool = False) -> None:
    """记录单源刮削结果；仅"确定性故障"（超时/HTTP 失败/异常）连续失败达到阈值才熔断。

    站点正常响应但未找到该片（is_valid=False，fatal=False）不计入熔断——
    "该站没这片" ≠ "该站挂了"，JAVDB 上明明有数据的番号绝不能因别的片没收录而被熔断。
    """
    import time as _t
    if ok:
        _source_fail_streak[src] = 0
        _source_blackout_until.pop(src, None)
        return
    if not fatal:
        return
    _source_fail_streak[src] = _source_fail_streak.get(src, 0) + 1
    if _source_fail_streak[src] >= _SOURCE_FAIL_THRESHOLD:
        _source_blackout_until[src] = _t.monotonic() + _SOURCE_BLACKOUT_SECS
        logger.warning(
            f"源 {src} 连续故障 {_SOURCE_FAIL_THRESHOLD} 次，熔断 "
            f"{_SOURCE_BLACKOUT_SECS}s（后续补全自动切到其余源，优先 JAVDB API）"
        )
        _source_fail_streak[src] = 0


class RefillNfoCacheRequest(BaseModel):
    codes: Optional[list[str]] = Field(
        None,
        description="要补全的番号列表；不传则自动选择所有 source=nfo_cache 的影片",
    )
    limit: int = Field(200, ge=1, le=5000, description="自动选择时的最大数量")
    local_first: bool = Field(
        True,
        description="先尝试复制视频目录已有的番号预览图到数据目录（纯本地，秒级，不联网）",
    )
    scrape: bool = Field(
        True,
        description="复制本地图后仍缺封面/preview 的影片强制远程刮削",
    )
    concurrency: int = Field(5, ge=1, le=20, description="刮削并发度")
    sources: list[str] = Field(
        default_factory=list,
        description="刮削源优先级顺序；留空 = 按番号走 canon 自动序"
                    "（主力 javdb/javmenu/javmost/javbus → 日本官方 dmm_web → "
                    "辅助 thejavdb/avmoo/javbooks/freejavbt）。"
                    "按序逐个尝试，首个有效结果即用；某源超时(60s)/限流自动跳到下一源，"
                    "连续失败自动熔断 10 分钟。"
                    "🔴 2026-10-05：旧默认列表不含 dmm_web 且描述写「已禁用 dmm_web」，"
                    "那是 DMM 打通前的旧结论（DMM 现行走官方 api.video.dmm.co.jp/graphql，"
                    "真实番号 6/6 命中），已改为交由 canon 统一维护。"
                    "注：thejavdb 旧名 javdbapi 仍兼容可传。",
    )


async def _is_movie_nfo_only(session, movie) -> bool:
    """判定影片是否仅走 NFO 缓存（source=nfo_cache 且 DB 里没封面 URL）。"""
    src = getattr(movie, "source", None)
    if src != "nfo_cache":
        return False
    if getattr(movie, "cover_url", None) or getattr(movie, "poster_url", None):
        return False
    return True


def _pick_video_dir(movie) -> Path | None:
    """取影片所在视频目录（DB file_path 的 parent）。"""
    fp = getattr(movie, "file_path", None)
    if not fp:
        return None
    fp = str(fp)
    if fp == "N/A" or not fp:
        return None
    p = Path(fp)
    if not p.exists() or not p.parent.exists():
        return None
    return p.parent


def _copy_local_previews(video_dir: Path, code: str) -> int:
    """把视频目录的 {code}-*.jpg 复制到数据目录（规范名）。

    Returns: 复制成功的文件数（0/1/2/3 对应 poster/fanart/thumb）
    """
    from pathlib import Path as _Path
    import shutil
    from app.utils.media_helpers import get_movie_local_dir, _is_image_broken
    from app.tasks.base_scanner import _resolve_asset_target

    movie_dir = get_movie_local_dir("jav", code)
    if not movie_dir.exists():
        try:
            movie_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            return 0
    if not video_dir.exists():
        return 0

    ready = 0
    try:
        for src in video_dir.iterdir():
            if not src.is_file():
                continue
            stem = src.name
            suffix = src.suffix.lower()
            if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
                continue
            if _is_image_broken(src):
                continue
            dst_name = _resolve_asset_target(stem, code)
            if dst_name not in ("poster.jpg", "fanart.jpg", "thumb.jpg"):
                continue
            dst = movie_dir / dst_name
            if dst.exists() and not _is_image_broken(dst):
                if dst_name in ("poster.jpg", "fanart.jpg", "thumb.jpg"):
                    ready += 1
                continue
            try:
                # 2026-11-06：统一容错复制（copystat 被拒时退化为只拷内容）
                from app.utils.file_ops import copy_file_resilient
                copy_file_resilient(src, dst)
                ready += 1
            except OSError:
                continue
        # 反向：视频目录的 extrafanart 预览图复制到数据目录
        src_ex = video_dir / "extrafanart"
        if src_ex.is_dir():
            dst_ex = movie_dir / "extrafanart"
            dst_ex.mkdir(parents=True, exist_ok=True)
            for f in src_ex.iterdir():
                if not f.is_file() or f.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
                    continue
                df = dst_ex / f.name
                if df.exists():
                    continue
                try:
                    from app.utils.file_ops import copy_file_resilient
                    copy_file_resilient(f, df)
                    ready += 1
                except OSError:
                    continue
    except OSError:
        pass
    return ready


def _movie_has_local_media(movie_dir: Path) -> bool:
    try:
        if not movie_dir.is_dir():
            return False
        for f in movie_dir.iterdir():
            if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                return True
    except Exception:
        pass
    return False


def _movie_has_full_preview_set(movie_dir: Path) -> bool:
    """三张预览图 poster/fanart/thumb 全部存在且不损坏，且 extrafanart 有样图。

    用户：预览图就是番号文件夹里的 extrafanart。若 extrafanart 为空，
    即使三张主图齐全也视为未补全，触发远程刮削重新下载样图。
    """
    try:
        if not movie_dir.is_dir():
            return False
        from app.utils.media_helpers import _is_image_broken
        for name in ("poster.jpg", "fanart.jpg", "thumb.jpg"):
            p = movie_dir / name
            if not p.is_file() or _is_image_broken(p):
                return False
        # extrafanart 至少 1 张有效样图
        ex = movie_dir / "extrafanart"
        if ex.is_dir():
            for f in ex.iterdir():
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    return True
        return False
    except Exception:
        return False


@router.post("/scrape/refill-nfo-cache")
async def refill_nfo_cache(
    data: RefillNfoCacheRequest,
    background_tasks: BackgroundTasks,
):
    """批量补全 nfo_cache 影片（后台执行）。

    每部影片：
      1) 若 local_first：把视频目录已有的 {code}-*.jpg 复制到数据目录
      2) 若数据目录仍缺封面 且 scrape：强制远程刮削 + 下载 + 写番号预览图 + 落库
    不处理已走远程刮削的影片（source != nfo_cache 或 DB 已有 cover_url）。
    """
    from sqlalchemy import select
    from app.db.jav_models import JavMovie

    db = get_jav_db()
    session = await db.get_session()
    try:
        if data.codes:
            q = select(JavMovie).where(JavMovie.code.in_(data.codes))
        else:
            q = select(JavMovie).where(JavMovie.source == "nfo_cache").order_by(JavMovie.id)
        rows = (await session.execute(q)).scalars().all()
    finally:
        await session.close()

    targets = []
    for m in rows:
        if m.code:
            targets.append((m.id, m.code))
        if len(targets) >= data.limit:
            break

    if not targets:
        return {"status": "ok", "message": "没有需要补全的 nfo_cache 影片", "total": 0, "queued": 0}

    if _nfo_refill_state.get("running"):
        return {
            "status": "busy",
            "message": "已有任务在跑，请先 /cancel 再发起新任务",
            "total": _nfo_refill_state.get("total", 0),
            "queued": 0,
        }

    import time as _time
    _nfo_refill_state.update({
        "running": True, "done": 0, "total": len(targets),
        "scraped": 0, "no_source": 0, "failed": 0, "local_only": 0,
        "cancel_requested": False,
        "failed_list": [],
        "failed_file": None,
        "started_at": _time.time(),
    })

    async def _run():
        import asyncio as _asyncio
        from app.scraper.engine import ScraperEngine
        from app.utils.media_helpers import get_movie_local_dir
        from app.api.routes.movies import _apply_scrape_result
        from sqlalchemy import select as _select
        from app.db.jav_models import JavMovie

        # 新任务开始：重置刮削源熔断状态，避免上一任务积累的熔断（跨任务延续）
        # 误伤本次任务——"上次 JAVBUS 挂了"不代表"这次 JAVDB 也挂了"。
        _source_fail_streak.clear()
        _source_blackout_until.clear()

        # 一次性 SQL 取全 file_path，避免 7000+ 次单独 DB 查询
        mid_to_fp: dict[int, str] = {}
        if targets:
            db2 = get_jav_db()
            s2 = await db2.get_session()
            try:
                rows = (await s2.execute(
                    _select(JavMovie.id, JavMovie.file_path).where(JavMovie.id.in_([t[0] for t in targets]))
                )).all()
                for r in rows:
                    mid_to_fp[r[0]] = r[1]
            finally:
                await s2.close()

        # 预取 video_dir（同步 O(1) 计算，Path 检查放 worker 内）
        prefetch: dict[int, Path | None] = {}
        for mid, _code in targets:
            fp = mid_to_fp.get(mid)
            if fp and fp != "N/A":
                try:
                    p = Path(fp)
                    if p.parent.exists():
                        prefetch[mid] = p.parent
                    else:
                        prefetch[mid] = None
                except Exception:
                    prefetch[mid] = None
            else:
                prefetch[mid] = None

        sem = _asyncio.Semaphore(data.concurrency)
        _counters = {"scraped": 0, "no_source": 0, "failed": 0, "local_only": 0}

        async def _refill_apply_result(mid, code, result):
            """DB 落库段（写 NFO/封面 + 更新 movie 记录）。

            独立成协程以便调用方用「可放弃超时」包裹：jav.db 位于 L 盘网络路径，
            aiosqlite 底层 sqlite 线程可能因网络 IO 永久阻塞，导致这里任意一个
            await 永不返回。调用方 wait(timeout) 超时后丢弃该任务（不等待取消），
            worker 继续前进，避免单个卡死拖死整批 gather。
            """
            s = await db.get_session()
            try:
                m = await s.get(JavMovie, mid)
                if m is None:
                    return "failed: DB 记录不存在"
                resp = await _apply_scrape_result(s, m, result, "jav", skip_samples=True)
                if resp.get("status") == "ok":
                    await s.commit()
                    return "ok"
                await s.rollback()
                return f"failed: {resp.get('message', '写入失败')}"
            finally:
                await s.close()

        def _flush_failed_file():
            """把当前失败清单落盘为 txt（同步执行，事件循环内无并发写冲突）。

            任务进行中每 50 部刷新一次 + 任务结束时再写一次；文件放
            L:\\data\\logs\\refill_nfo_cache_failed_*.txt，用户可直接打开。
            """
            _fl = list(_nfo_refill_state.get("failed_list") or [])
            if not _fl:
                return
            try:
                from app.config.manager import DATA_DIR as _DD
                _lf = _DD / "logs"
                _lf.mkdir(parents=True, exist_ok=True)
                _ff = _lf / f"refill_nfo_cache_failed_{_time.strftime('%Y%m%d_%H%M%S')}.txt"
                with open(_ff, "w", encoding="utf-8") as _fh:
                    for _item in _fl:
                        _fh.write(f"{_item.get('code')} | {_item.get('reason')}\n")
                _nfo_refill_state["failed_file"] = str(_ff)
                logger.info(f"[refill] 失败清单已落盘: {_ff} ({len(_fl)} 条)")
            except Exception as e:
                logger.warning(f"[refill] 失败清单落盘失败: {e}")

        async def _refill_one(mid, code, video_dir):
            _start_t = _time.monotonic()
            try:
                movie_dir = get_movie_local_dir("jav", code)

                # 步骤 1：复制视频目录的番号预览图到数据目录（to_thread + 可放弃超时）
                if data.local_first and video_dir is not None:
                    try:
                        _ctask = _asyncio.create_task(
                            _asyncio.to_thread(_copy_local_previews, video_dir, code)
                        )
                        _cdone, _crest = await _asyncio.wait({_ctask}, timeout=20.0)
                        if _ctask not in _cdone:
                            _ctask.cancel()
                            logger.warning(f"[refill] 复制本地预览图超时 20s {code}")
                        else:
                            try:
                                _ctask.result()
                            except Exception:
                                pass
                    except Exception as e:
                        logger.warning(f"[refill] 复制本地预览图失败 {code}: {e}")

                # 步骤 2：若数据目录缺 fanart/thumb（或任意缺图） 且 scrape=True → 强制远程刮削
                # 按源优先级顺序尝试（默认 JAVDB API 第一），首个有效结果即返回。
                # 每个源用独立 ScraperEngine + task/`asyncio.wait` 实现「可放弃超时」：
                # curl_cffi 原生阻塞等不可协作取消的调用会让 wait_for 的取消链挂住，
                # 这里超时后直接丢弃等待，让僵尸协程后台自灭，worker 继续下一个源。
                # JAVBUS 连续失败自动熔断（_record_source_result），避免整批被坏源拖死。
                if data.scrape and not _movie_has_full_preview_set(movie_dir):
                    result = None
                    # 🔴 源序由 canon 统一维护（主力 → 日本 DMM → 辅助），
                    # 显式传入 sources 时才覆盖。旧默认列表不含 dmm_web，
                    # 且描述写「已禁用 dmm_web」——DMM 打通前的旧结论，已过时。
                    if [s for s in (data.sources or []) if s.strip()]:
                        order = [s.strip() for s in data.sources if s.strip()]
                    else:
                        from app.scraper.canon import source_order_for
                        order = list(source_order_for(code))
                    for src in order:
                        if _source_in_blackout(src):
                            logger.info(f"[refill] {code} 跳过熔断中的源 {src}")
                            continue
                        async with sem:
                            _t0 = _time.monotonic()
                            try:
                                task = _asyncio.create_task(
                                    ScraperEngine().scrape_number(
                                        code, module="jav", sources=[src]
                                    )
                                )
                                done, _pend = await _asyncio.wait(
                                    {task}, timeout=60.0
                                )
                                if task in done:
                                    r = task.result()
                                else:
                                    task.cancel()  # 不等待取消生效，僵尸任务后台自灭
                                    r = None
                                    _record_source_result(src, False)
                                    logger.warning(
                                        f"[refill] 源 {src} 刮削 {code} 超时 60s（已放弃等待，跳到下一源）"
                                    )
                            except Exception as e:
                                r = None
                                _record_source_result(src, False, fatal=True)
                                logger.warning(
                                    f"[refill] 源 {src} 刮削 {code} 异常: "
                                    f"{type(e).__name__}: {e}"
                                )
                            _dt = _time.monotonic() - _t0
                        if r and r.is_valid():
                            result = r
                            _record_source_result(src, True)
                            logger.info(
                                f"[refill] {code} 刮削成功 source={src} 耗时 {_dt:.1f}s"
                            )
                            break
                        _record_source_result(src, False)
                        logger.warning(
                            f"[refill] {code} 源 {src} 无有效结果 {_dt:.1f}s"
                        )
                    if not result:
                        _counters["no_source"] += 1
                        _nfo_refill_state["failed_list"].append(
                            {"code": code, "reason": "no_source: 全部刮削源无有效结果"}
                        )
                        return "no_source"

                    # DB 落库段：120s 可放弃超时。落库协程内含封面网络下载 + DB 写，
                    # 若图片 CDN 挂起/被反爬会拖慢落库；wait 超时后丢弃任务（不等待取消），
                    # worker 继续前进，避免单个卡死拖死整批 gather。
                    # 注：样本图(12张)下载已通过 _apply_scrape_result(skip_samples=True) 跳过，
                    # 批量任务里由图片阶段统一处理，避免串行网络下载撑爆 120s。
                    _dbtask = _asyncio.create_task(
                        _refill_apply_result(mid, code, result)
                    )
                    _ddone, _drest = await _asyncio.wait({_dbtask}, timeout=120.0)
                    if _dbtask not in _ddone:
                        _dbtask.cancel()
                        _counters["failed"] += 1
                        _nfo_refill_state["failed_list"].append(
                            {"code": code, "reason": "failed: DB 落库超时 120s（网络图片下载卡住，已放弃）"}
                        )
                        logger.warning(f"[refill] {code} DB 落库超时 120s（已放弃等待，进入图片阶段）")
                    else:
                        _db_res = _dbtask.result()
                        if _db_res != "ok":
                            _counters["failed"] += 1
                            _nfo_refill_state["failed_list"].append(
                                {"code": code, "reason": _db_res}
                            )
                            logger.warning(f"[refill] {code} 落库失败: {_db_res}")
                            return "failed"

                    try:
                        from app.utils.media_helpers import ensure_movie_media_local
                        # 图片映射：poster=竖版封面(frontcover)，fanart=横版大图(fullcover)，thumb=缩略图
                        # thejavdb(旧名 javdbapi) 把 fullcover_url 放 cover_url、frontcover_url 放 poster_url，
                        # 这里统一用 poster_url 做竖版、cover_url 做横版大图，避免三图同一张
                        # 下载纳入 sem + 90s 可放弃超时：netcdn.space 等 CDN 反爬时(HTTP 521)
                        # 单张图重试可能卡 2-3 分钟，必须整体限时避免整批 worker 挂起。
                        async with sem:
                            _t0 = _time.monotonic()
                            _mtask = _asyncio.create_task(
                                ensure_movie_media_local(
                                    module_name="jav",
                                    code=code,
                                    cover_url=getattr(result, "poster_url", None) or getattr(result, "cover_url", None),
                                    fanart_url=getattr(result, "cover_url", None),
                                    thumb_url=getattr(result, "thumb_url", None) or getattr(result, "poster_url", None) or getattr(result, "cover_url", None),
                                )
                            )
                            _mdone, _mrest = await _asyncio.wait({_mtask}, timeout=90.0)
                            if _mtask not in _mdone:
                                _mtask.cancel()  # 不等待取消生效，僵尸下载后台自灭
                                logger.warning(f"下载媒体超时 90s {code}")
                            else:
                                try:
                                    _mtask.result()
                                except Exception:
                                    pass  # 内部已记录日志，仅避免异常无人检索
                            logger.info(
                                f"[refill] {code} 下载媒体阶段 耗时 {_time.monotonic() - _t0:.1f}s"
                            )
                    except Exception as e:
                        logger.warning(f"下载封面失败 {code}: {e}")

                    # 步骤 3：写视频目录番号预览图（{code}-poster/-fanart/-thumb）
                    if video_dir is not None:
                        try:
                            from app.services.cover_refill import _make_poster
                            movie_dir_for_write = get_movie_local_dir("jav", code)
                            src_map: dict[str, str] = {
                                "poster": "poster.jpg",
                                "fanart": "fanart.jpg",
                                "thumb": "thumb.jpg",
                            }
                            # 用同步 IO 写文件，避免异步上下文里混用
                            def _write_previews_to_video_dir() -> None:
                                for kind, fname in src_map.items():
                                    src = movie_dir_for_write / fname
                                    if not src.is_file():
                                        continue
                                    try:
                                        data = src.read_bytes()
                                    except Exception:
                                        continue
                                    if kind == "poster":
                                        # 2:3 竖版裁切（与 _write_covers 一致）
                                        try:
                                            data = _make_poster(data, code)
                                        except Exception:
                                            pass
                                    out_name = f"{code}-{kind}.jpg"
                                    out_path = video_dir / out_name
                                    if not out_path.is_file():
                                        try:
                                            out_path.write_bytes(data)
                                        except OSError:
                                            pass
                                # 同步 extrafanart 预览图到视频目录（用户：番号文件夹里的 extrafanart 是存放预览图的地方）
                                _src_ex = movie_dir_for_write / "extrafanart"
                                _dst_ex = video_dir / "extrafanart"
                                if _src_ex.is_dir():
                                    _dst_ex.mkdir(parents=True, exist_ok=True)
                                    for _f in _src_ex.iterdir():
                                        if _f.is_file() and _f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                                            _dst_f = _dst_ex / _f.name
                                            if not _dst_f.exists():
                                                try:
                                                    _dst_f.write_bytes(_f.read_bytes())
                                                except OSError:
                                                    pass
                            # 写视频目录用 to_thread（同步 IO），且用可放弃超时包裹：
                            # 网络盘/异常目录下同步文件 IO 可能永久挂起，to_thread 无法被
                            # wait_for 取消，只能等超时后丢弃该任务，worker 继续前进。
                            _wtask = _asyncio.create_task(
                                _asyncio.to_thread(_write_previews_to_video_dir)
                            )
                            _wdone, _wrest = await _asyncio.wait({_wtask}, timeout=30.0)
                            if _wtask not in _wdone:
                                _wtask.cancel()
                                logger.warning(f"写视频目录番号预览图超时 30s {code}")
                            else:
                                try:
                                    _wtask.result()
                                except Exception:
                                    pass
                        except Exception as e:
                            logger.warning(f"写视频目录番号预览图失败 {code}: {e}")

                    _counters["scraped"] += 1
                    return "scraped"
                else:
                    # 已补全（三图齐全且有样图，无需远程刮削）
                    # → 标记 source=local，使其离开 nfo_cache 待补全队列（下次统计/查询不再出现）
                    if _movie_has_full_preview_set(movie_dir):
                        try:
                            s = await db.get_session()
                            try:
                                m = await s.get(JavMovie, mid)
                                if m is not None and m.source == "nfo_cache":
                                    m.source = "local"
                                    m.status = "scraped"
                                    await s.commit()
                            finally:
                                await s.close()
                        except Exception as e:
                            logger.warning(f"标记 local 失败 {code}: {e}")
                    _counters["local_only"] += 1
                    return "local_only"

            except Exception as e:
                logger.warning(f"补全 nfo_cache 失败 {code}: {e}")
                _counters["failed"] += 1
                _nfo_refill_state["failed_list"].append(
                    {"code": code, "reason": f"failed: {type(e).__name__}: {e}"}
                )
                return "failed"

        # 用 wait 并发执行，避免 7000 部串行；sem 控制并发度
        async def _worker(idx: int, mid, code):
            _st = _time.monotonic()
            try:
                status = await _refill_one(mid, code, prefetch.get(mid))
            except Exception as e:
                # 兜底：任何未捕获异常都记入失败清单并推进进度，避免进度停滞
                status = "failed"
                _counters["failed"] += 1
                _nfo_refill_state["failed_list"].append(
                    {"code": code, "reason": f"failed: worker异常 {type(e).__name__}: {e}"}
                )
                logger.warning(f"[refill] {code} worker 异常: {type(e).__name__}: {e}")
            logger.info(
                f"[refill] {code} 完成 status={status} "
                f"耗时 {_time.monotonic() - _st:.1f}s "
                f"(done={idx + 1}/{total} scraped={_counters['scraped']} "
                f"local_only={_counters['local_only']} no_source={_counters['no_source']})"
            )
            # 每部完成后立刻推进进度（避免一批才更新导致前端长时间看到 0）
            _nfo_refill_state["done"] = idx + 1
            _nfo_refill_state["scraped"] = _counters["scraped"]
            _nfo_refill_state["no_source"] = _counters["no_source"]
            _nfo_refill_state["failed"] = _counters["failed"]
            _nfo_refill_state["local_only"] = _counters["local_only"]
            # 每 50 部刷新失败清单文件，任务进行中也能随时查看
            if (idx + 1) % 50 == 0:
                _flush_failed_file()
            return status

        total = len(targets)
        tasks = [_worker(i, mid, code) for i, (mid, code) in enumerate(targets)]
        # batch 不能太大：同批 worker 在 DB 落库段是并发的（无信号量限制），
        # 200 并发会打爆 jav.db 连接池（50 连接 → QueuePool 30s 超时 → failed）。
        # 40 并发在连接池容量内，且任一 worker 卡死也只影响本批 40 个。
        batch_size = 40
        for i in range(0, total, batch_size):
            if _nfo_refill_state.get("cancel_requested"):
                logger.info("refill-nfo-cache: cancel requested at batch %d", i)
                break
            # asyncio.wait 只接受 Task/Future，协程必须用 ensure_future 包装，
            # 否则抛 TypeError: Passing coroutines is forbidden（整批任务崩溃假死）
            batch = [_asyncio.ensure_future(t) for t in tasks[i : i + batch_size]]
            # 每批整体给 25 分钟硬上限：即便个别 worker 异常拖沓，整批也必须返回，
            # 避免无限挂起导致后续批次永不启动（进度冻结、无日志）。
            _gd, _gp = await _asyncio.wait(batch, timeout=1500.0)
            for _t in _gp:
                _t.cancel()
            _nfo_refill_state["done"] = min(i + len(batch), total)
            _nfo_refill_state["scraped"] = _counters["scraped"]
            _nfo_refill_state["no_source"] = _counters["no_source"]
            _nfo_refill_state["failed"] = _counters["failed"]
            _nfo_refill_state["local_only"] = _counters["local_only"]

        # 任务结束：落盘最终失败清单，供用户手动补数据
        _flush_failed_file()
        _nfo_refill_state["running"] = False

    background_tasks.add_task(_run)
    return {
        "status": "started",
        "message": f"已排队补全 {len(targets)} 部 nfo_cache 影片（后台执行）",
        "total": len(targets),
        "queued": len(targets),
    }


@router.get("/scrape/refill-nfo-cache/status")
async def refill_nfo_cache_status():
    """批量补全 nfo_cache 的后台任务进度"""
    return _nfo_refill_state


@router.post("/scrape/refill-nfo-cache/cancel")
async def refill_nfo_cache_cancel():
    """请求取消正在跑的批量补全任务（已启动的批会跑完，新批不再启动）。"""
    _nfo_refill_state["cancel_requested"] = True
    return {"status": "cancel_requested", "running": _nfo_refill_state.get("running", False)}


# ---- 本地预览图兜底（仅复制，不联网）----
_local_sync_state: dict = {
    "running": False, "done": 0, "total": 0,
    "copied": 0, "no_video_dir": 0, "failed": 0, "started_at": 0.0,
}


class LocalSyncRequest(BaseModel):
    codes: Optional[list[str]] = Field(
        None,
        description="要复制的番号列表；不传则自动扫描全部 source=nfo_cache 的影片",
    )
    limit: int = Field(500, ge=1, le=5000, description="自动选择时的最大数量")


@router.post("/covers/sync-local")
async def sync_local_previews(
    data: LocalSyncRequest,
    background_tasks: BackgroundTasks,
):
    """把视频目录已有的番号预览图（{code}-*.jpg）复制到数据目录（不联网）。

    纯本地操作，秒级完成。适合作为「先补齐本地已有图、再单独远程刮削」的轻量步骤。
    """
    from sqlalchemy import select
    from app.db.jav_models import JavMovie

    db = get_jav_db()
    session = await db.get_session()
    try:
        if data.codes:
            q = select(JavMovie).where(JavMovie.code.in_(data.codes))
        else:
            q = select(JavMovie).where(JavMovie.source == "nfo_cache").order_by(JavMovie.id)
        rows = (await session.execute(q)).scalars().all()
    finally:
        await session.close()

    targets = [(m.id, m.code or "") for m in rows if (m.code or "")]
    if data.limit and len(targets) > data.limit:
        targets = targets[: data.limit]

    if not targets:
        return {"status": "ok", "message": "没有需要复制的影片", "total": 0, "queued": 0}

    import time as _time
    _local_sync_state.update({
        "running": True, "done": 0, "total": len(targets),
        "copied": 0, "no_video_dir": 0, "failed": 0,
        "started_at": _time.time(),
    })

    async def _run():
        nonlocal_copied = 0
        nonlocal_no_video = 0
        nonlocal_failed = 0
        nonlocal_marked = 0
        for idx, (mid, code) in enumerate(targets, start=1):
            try:
                video_dir = await _pick_video_dir_async(db, mid)
                if video_dir is None:
                    nonlocal_no_video += 1
                else:
                    n = _copy_local_previews(video_dir, code)
                    nonlocal_copied += n
                    # 复制后若三图齐全且有样图 → 标记 source=local，离开待补全队列
                    if n > 0:
                        from app.utils.media_helpers import get_movie_local_dir
                        movie_dir = get_movie_local_dir("jav", code)
                        if _movie_has_full_preview_set(movie_dir):
                            try:
                                s = await db.get_session()
                                try:
                                    m = await s.get(JavMovie, mid)
                                    if m is not None and m.source == "nfo_cache":
                                        m.source = "local"
                                        m.status = "scraped"
                                        await s.commit()
                                        nonlocal_marked += 1
                                finally:
                                    await s.close()
                            except Exception as e:
                                logger.warning(f"标记 local 失败 {code}: {e}")
            except Exception as e:
                logger.warning(f"复制本地图失败 {code}: {e}")
                nonlocal_failed += 1
            _local_sync_state["done"] = idx
            _local_sync_state["copied"] = nonlocal_copied
            _local_sync_state["no_video_dir"] = nonlocal_no_video
            _local_sync_state["failed"] = nonlocal_failed
            _local_sync_state["marked"] = nonlocal_marked
        _local_sync_state["running"] = False

    background_tasks.add_task(_run)
    return {
        "status": "started",
        "message": f"已排队复制 {len(targets)} 部影片的本地图",
        "total": len(targets),
        "queued": len(targets),
    }


@router.get("/covers/sync-local/status")
async def local_sync_status():
    """本地预览图复制进度"""
    return _local_sync_state


async def _pick_video_dir_async(db, mid: int) -> Path | None:
    """异步查影片 video_dir（从 DB file_path 取 parent）。"""
    from sqlalchemy import select
    from app.db.jav_models import JavMovie

    session = await db.get_session()
    try:
        m = await session.get(JavMovie, mid)
    finally:
        await session.close()

    if m is None:
        return None
    return _pick_video_dir(m)


# ===== JavDB App TOP250（需登录 JWT；数据对照本地 jav 库）=====
# 网站 /rankings/top 与匿名 App API 均无 TOP250，只有登录态 App 才有。
# 流程：POST /jav/top250/login（用户名密码→JWT）→ GET /jav/top250（带 token 抓榜+对照）。

class JavdbTop250LoginReq(BaseModel):
    username: str = Field(..., description="JavDB App 用户名/邮箱")
    password: str = Field(..., description="JavDB App 密码")


@router.post("/top250/login")
async def javdb_top250_login(req: JavdbTop250LoginReq):
    """登录 JavDB App，返回 JWT（写入进程内缓存，供后续 GET 复用）。"""
    from app.services.javdb_top250 import login as jdb_login

    try:
        token = await jdb_login(req.username, req.password)
    except RuntimeError as e:
        raise HTTPException(status_code=401, detail=str(e))
    return {"token": token}


@router.get("/top250")
async def javdb_top250(
    zone: str = Query("censored", description="censored|uncensored|western|fc2"),
    only_missing: bool = Query(False, description="只看本地未收录"),
    refresh: bool = Query(False, description="忽略缓存强制刷新"),
    token: Optional[str] = Query(None, description="登录返回的 JWT（缺省读配置/进程缓存）"),
):
    """抓取 JavDB App TOP250 并对照本地 jav 库，返回每部的 in_library 状态。"""
    from app.services.javdb_top250 import get_top250

    try:
        items = await get_top250(
            zone=zone, token=token, only_missing=only_missing, refresh=refresh
        )
    except RuntimeError as e:
        msg = str(e)
        if "NO_TOKEN" in msg:
            raise HTTPException(
                status_code=400,
                detail="需要 JavDB App Token：先在 TOP250 页登录，或在配置 crawler.javdb_app_token 预置",
            )
        raise HTTPException(status_code=502, detail=msg)
    total = len(items)
    have = sum(1 for i in items if i.get("in_library"))
    # 🔴 2026-10-20：附带本地库规模与分区展示名，前端用来区分
    #    "收录率低" vs "这个模块压根没收（库里 0 部）" —— 两种都显示 0% 但含义完全不同
    from app.services.javdb_top250 import ZONE_LABEL, _LAST_LIBRARY_INFO
    return {
        "items": items,
        "total": total,
        "have": have,
        "missing": total - have,
        "zone": zone,
        "label": ZONE_LABEL.get(zone, zone),
        "library_total": _LAST_LIBRARY_INFO.get("library_total", 0),
        "rate": (have / total * 100) if total else 0.0,
    }


@router.get("/top250/overview")
async def javdb_top250_overview(
    refresh: bool = Query(False, description="忽略缓存强制刷新"),
    token: Optional[str] = Query(None, description="登录返回的 JWT"),
):
    """🔴 2026-10-20 新增：一次返回 4 个分区（JAV有码/无码/欧美/FC2）的 TOP250 收录体检。

    单个分区失败不影响其余分区（该分区 status=error），避免空库存的模块拖垮整页。
    """
    from app.services.javdb_top250 import get_zones_overview

    try:
        zones = await get_zones_overview(token=token, refresh=refresh)
    except RuntimeError as e:
        msg = str(e)
        if "NO_TOKEN" in msg:
            raise HTTPException(
                status_code=400,
                detail="需要 JavDB App Token：先在 TOP250 页登录，或在配置 crawler.javdb_app_token 预置",
            )
        raise HTTPException(status_code=502, detail=msg)
    return {
        "zones": zones,
        "totals": {
            "rank_total": sum(z.get("total", 0) for z in zones),
            "collected": sum(z.get("collected", 0) for z in zones),
        },
    }


# 🔴 2026-10-14 TOP250 封面修复
# TOP250 的 cover_url 全部指向 `tp.spfcas.com`（实测 250/250），该 CDN 对 JPEG 做了
# **XOR 混淆**（key = 首字节，其余字节 XOR key）。浏览器直接拉会拿到乱码二进制，
# `<img>` 解码失败 ⇒ 前端 el-image 走 #error 分支显示「无封面」。
# 实测解密后 4/4 均为合法 JPEG（800×539 等，PIL 可解码），
# 项目里早有现成实现 `app.utils.media_helpers.maybe_decrypt_javdb_image`（无损检测）。
#
# 所以：**不能**把 spfcas 原始 URL 丢给浏览器，必须由服务端代理下载 → 解密 → 回传。
# 该端点同时解决另一个隐患：spfcas 在墙外，服务端走代理才稳定，
# 浏览器（用户机器）直连未必通。
@router.get("/top250/cover")
async def javdb_top250_cover(url: str = Query(..., description="spfcas 原始封面 URL")):
    """TOP250 封面代理：服务端带代理下载 → XOR 解密 → 以 image/jpeg 回传。"""
    from fastapi.responses import Response
    from app.services.javdb_top250 import PROXY_ALLOWED_COVER_HOSTS
    from urllib.parse import urlparse

    # 🔴 SSRF 防护：本端点会按调用方给的 URL 发起请求，必须白名单锁定域名，
    # 否则任何登录用户都能让它去请求内网地址（127.0.0.1 / 169.254.169.254 等）。
    host = (urlparse(url).hostname or "").lower()
    if host not in PROXY_ALLOWED_COVER_HOSTS:
        raise HTTPException(
            status_code=400,
            detail=f"封面域名不在白名单: {host}",
        )

    import httpx
    from app.services.proxy_manager import get_effective_proxy_url

    ref = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
    try:
        async with httpx.AsyncClient(
            proxy=get_effective_proxy_url(), timeout=20, follow_redirects=True
        ) as c:
            r = await c.get(url, headers={"Referer": ref})
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"封面下载失败: {e}")

    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"源站 HTTP {r.status_code}")

    from app.utils.media_helpers import maybe_decrypt_javdb_image

    data = maybe_decrypt_javdb_image(r.content)
    # 解密后仍不是图片 ⇒ 宁可明确报错，也不要把乱码当图片回传（前端会再次显示「无封面」，
    # 且无从判断是代理失败还是源站变了）
    if data[:2] != b"\xff\xd8" and data[:4] != b"\x89PNG":
        raise HTTPException(status_code=502, detail="封面解密后不是有效图片")

    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Content-Length": str(len(data)),
        },
    )


# ============================================================
# LTX 线上资源库本地存档（SQLite + 封面文件），防线上库消失
# ------------------------------------------------------------
# 目录：<安装根>/ltx_archive（与 data/ 平级的独立新文件夹）
#   ltx.db            : 一行一条作品（番号/演员/封面/下载链接，code 唯一）
#   covers/<CODE>.jpg : 封面图片（后台下载）
# 抓取走内置代理（服务器直连外网受限），由每日定时任务 / 页面按钮触发。
# ============================================================
_LTX_REMOTE_URL = "https://ltxlib.dpdns.org/api/items"

# 429 = Cloudflare 侧限流；5xx = 对端临时故障。都属于「等一会儿再来就好」，
# 一次就放弃会让整天没有快照（2026-11-09 / 11-10 的每日任务就是这么废掉的）。
_LTX_RETRY_STATUS = {429, 500, 502, 503, 504}


def _ltx_retry_after(resp) -> float | None:
    """读 Retry-After（只认秒数形式），非法/缺失返回 None。"""
    try:
        v = resp.headers.get("Retry-After")
        return min(float(v), 60.0) if v else None
    except Exception:
        return None


def _ltx_sync_cookie() -> str | None:
    """读取 LTX 验证凭证（可直接放进 Cookie 头），单一真源在 ``ltx_archive``。

    2026-11-12：凭证读写统一收敛到 ``app.services.ltx_archive.credential_value()``，
    页面自助保存写文件、这里每次请求热读，因此**保存后立即生效、无需重启**。
    站点在 Turnstile 通过后下发 HttpOnly 的 ``ltx_pass``（约 7 天），另有
    ``ltx_c``（客户端 ID）；旧版 ``cf_clearance`` 路径保留兼容。
    """
    from app.services import ltx_archive

    return ltx_archive.credential_value()[0]


def _fetch_ltx_catalog_sync(
    attempts: int = 1,
    per_timeout: int = 60,
    backoff: tuple = (5, 15),
    force: bool = False,
) -> dict:
    """同步抓取线上 LTX 库（走内置代理；服务器直连外网受限，必须带代理）。

    2026-11-16：站点迁到 ``https://ltxlib.dpdns.org`` 并升级为「ECDH 会话协商 +
    AES-GCM 响应加密 + Turnstile 人机验证」。抓取逻辑统一收敛到
    ``app.services.ltx_remote.LtxClient``（加密会话、分页拉全量、解密）。

    ``attempts`` 次整体重试；验证类错误（LtxAuthError）不重试、直接抛给上层，
    让前端状态条提示用户去『凭证设置』更新 ltx_pass。

    2026-12-29：先发一次 limit=1 的轻量指纹请求比对顶层 ``snapshot``，
    目录未变化时直接返回 ``{"unchanged": True}``，跳过 238 页全量抓取，
    避免反复撞源站速率限流；``force=True`` 可强制全量。
    """
    import time as _time

    from app.services import ltx_archive
    from app.services.ltx_remote import LtxAuthError, LtxClient, LtxRateLimitedError
    from app.services.proxy_manager import get_effective_proxy_url

    attempts = max(1, int(attempts or 1))
    proxy = get_effective_proxy_url(url=_LTX_REMOTE_URL)
    cookie = _ltx_sync_cookie()
    if cookie:
        # 只记有哪些 cookie 名，绝不打印凭证值
        logger.info(
            "[ltx] 已注入验证 cookie: %s",
            [part.split("=", 1)[0].strip() for part in cookie.split(";") if part.strip()],
        )
    last_err: str = ""
    for i in range(attempts):
        if i:
            wait = float(backoff[min(i - 1, len(backoff) - 1)])
            logger.warning("[ltx] 抓取重试 %d/%d（%.0fs 后）: %s", i + 1, attempts, wait, last_err)
            _time.sleep(wait)
        client = LtxClient(cookie, proxy, timeout=max(15, int(per_timeout or 60)))
        try:
            fp = client.fetch_catalog_fingerprint()
            prev = ltx_archive.read_sync_status()
            if (not force) and fp.get("snapshot") and fp["snapshot"] == (prev.get("snapshot") or ""):
                logger.info("[ltx] 目录未变化（snapshot=%s），跳过全量抓取",
                            fp["snapshot"][:12])
                return {
                    "unchanged": True,
                    "snapshot": fp["snapshot"],
                    "total": fp.get("total") or 0,
                    "updated_at": fp.get("updated_at"),
                }
            data = client.fetch_catalog()
            data["snapshot"] = fp.get("snapshot") or ""
            # 2026-12-02：复用同一加密会话顺带拉公开片单广场，不额外握手
            # （站点握手有 1 次/分钟限流 + WAF，重建会话会 403）。
            # 片单失败绝不能拖垮主片库快照，所以就地吞掉并留痕。
            try:
                data["lists"] = client.fetch_lists()
            except Exception as e:  # noqa: BLE001
                logger.warning("[ltx] 片单快照失败（不影响影片库）: %s: %s",
                               type(e).__name__, str(e)[:160])
                data["lists"] = []
            return data
        except (LtxAuthError, LtxRateLimitedError):
            raise
        except Exception as e:  # noqa: BLE001
            last_err = "%s: %s" % (type(e).__name__, str(e)[:180])
        finally:
            client.close()
    raise RuntimeError(last_err or "抓取失败")


# ---- 2026-12-29 分批快照（避免一次性全量触发源站 429）-------------------
# 每批最多抓 10 页（600 条），批间由后台任务冷却后自动续跑；
# 会话跨批复用（握手有 1 次/分钟限流，不能每批重新握手）。
_LTX_BATCH_PAGES = 10
_LTX_BATCH_COOLDOWN = 15.0  # 批间冷却秒数（后台续跑任务间隔）
_ltx_shared_client: dict = {"key": None, "client": None, "lock": None}


def _ltx_client_shared(cookie: str, proxy: str, timeout: int = 60):
    """跨批复用同一个 LtxClient 会话（cookie/proxy 变化时自动重建）。"""
    import threading

    from app.services.ltx_remote import LtxClient

    if _ltx_shared_client["lock"] is None:
        _ltx_shared_client["lock"] = threading.Lock()
    key = (cookie or "", proxy or "")
    with _ltx_shared_client["lock"]:
        cur = _ltx_shared_client["client"]
        if cur is not None and _ltx_shared_client["key"] == key:
            return cur
        if cur is not None:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
        cur = LtxClient(cookie, proxy, timeout=timeout)
        _ltx_shared_client["key"] = key
        _ltx_shared_client["client"] = cur
        return cur


def _ltx_reset_shared_client() -> None:
    """释放共享会话（测试 / 凭证变更时调用）。"""
    cur = _ltx_shared_client.get("client")
    if cur is not None:
        try:
            cur.close()
        except Exception:  # noqa: BLE001
            pass
    _ltx_shared_client["client"] = None
    _ltx_shared_client["key"] = None


def _fetch_ltx_fingerprint_sync(attempts: int = 1) -> dict:
    """轻量指纹：只发 1 次 limit=1 请求，拿 snapshot/total。"""
    import time

    from app.services.ltx_remote import LtxAuthError, LtxRateLimitedError
    from app.services.proxy_manager import get_effective_proxy_url

    proxy = get_effective_proxy_url(url=_LTX_REMOTE_URL)
    cookie = _ltx_sync_cookie()
    last_err = ""
    for i in range(max(1, int(attempts or 1))):
        if i:
            time.sleep(5)
        client = _ltx_client_shared(cookie, proxy, timeout=60)
        try:
            return client.fetch_catalog_fingerprint()
        except (LtxAuthError, LtxRateLimitedError):
            raise
        except Exception as e:  # noqa: BLE001
            last_err = "%s: %s" % (type(e).__name__, str(e)[:180])
    raise RuntimeError(last_err or "获取目录指纹失败")


def _fetch_ltx_batch_sync(offset: int, pages: int = _LTX_BATCH_PAGES,
                          attempts: int = 1) -> dict:
    """抓取一批目录（offset 起 pages 页），首批顺带拉片单广场。"""
    import time

    from app.services.ltx_remote import LtxAuthError, LtxRateLimitedError
    from app.services.proxy_manager import get_effective_proxy_url

    proxy = get_effective_proxy_url(url=_LTX_REMOTE_URL)
    cookie = _ltx_sync_cookie()
    last_err = ""
    for i in range(max(1, int(attempts or 1))):
        if i:
            time.sleep(8)
        client = _ltx_client_shared(cookie, proxy, timeout=60)
        try:
            data = client.fetch_catalog_batch(offset, pages)
            data["lists"] = []
            if int(offset or 0) == 0:
                # 2026-12-02：复用同一加密会话顺带拉公开片单广场，不额外握手。
                try:
                    data["lists"] = client.fetch_lists()
                except Exception as e:  # noqa: BLE001
                    logger.warning("[ltx] 片单快照失败（不影响影片库）: %s: %s",
                                   type(e).__name__, str(e)[:160])
            return data
        except (LtxAuthError, LtxRateLimitedError):
            raise
        except Exception as e:  # noqa: BLE001
            last_err = "%s: %s" % (type(e).__name__, str(e)[:180])
    raise RuntimeError(last_err or "抓取失败")


def _ltx_auto_claim_safe() -> dict:
    """同步后自动领取链接（容错：失败不影响快照成功）。"""
    claimed = {"ok": True, "count": 0, "skipped": "quota_exhausted"}
    try:
        from app.services.ltx_auto_claim import claim_links_auto
        claimed = claim_links_auto(limit=2000)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ltx] 同步后自动领取链接失败（不影响快照）: %s: %s",
                       type(e).__name__, str(e)[:160])
    return claimed


def _do_ltx_refresh(attempts: int = 2, force: bool = False,
                    batch_pages: int = _LTX_BATCH_PAGES, full: bool = False) -> dict:
    """分批快照：指纹比对 → 抓一批（≤ batch_pages 页）→ 落库 → 记录断点进度。

    2026-12-29：源站按速率限流，一次性 238 页全量必中途 429；改为每批最多
    10 页（600 条）写入 ``_sync_progress.json``，由后台续跑任务按冷却间隔
    自动推进剩余批次直到 ``done``。
    - 目录 snapshot 未变且已完成：直接跳过全量，只做自动领取（unchanged=True）。
    - 全部批次完成后才把 snapshot 写入 ``_sync_status.json`` 作为「已完成版本」。
    """
    import time as _time

    from app.services import ltx_archive
    from app.services.ltx_remote import LtxAuthError, LtxRateLimitedError

    global _ltx_rate_limit_until

    def _handle_err(e: Exception) -> None:
        global _ltx_rate_limit_until
        err = str(e)[:200]
        if isinstance(e, LtxRateLimitedError):
            _ltx_rate_limit_until = _time.time() + 90
            ltx_archive.record_sync_result(False, 429, None, None, attempts, err)
            raise RuntimeError("HTTP 429 %s" % err)
        if isinstance(e, LtxAuthError):
            ltx_archive.record_sync_result(False, 403, None, None, attempts, err)
            raise RuntimeError(err)
        ltx_archive.record_sync_result(False, None, None, None, attempts, err)
        raise RuntimeError(err)

    try:
        fp = _fetch_ltx_fingerprint_sync(attempts)
    except Exception as e:  # noqa: BLE001
        _handle_err(e)

    snap = str(fp.get("snapshot") or "")
    total = int(fp.get("total") or 0)
    prog = ltx_archive.read_sync_progress()
    # 2026-12-29：源站目录持续有新片入库（total/snapshot 几分钟就变），
    # 进行中的批次绝不能因 snapshot 变化而重置回 offset=0，否则永远抓不完还反复 429；
    # 只有「上一轮已完成且 snapshot 变了」或 force/无进度时才开启新一轮。
    need_new_round = force or not prog or (
        bool(prog.get("done")) and prog.get("snapshot") != snap
    )
    if need_new_round:
        prog = {
            "snapshot": snap, "next_offset": 0, "total": total, "done": False,
            # 2026-12-29：默认只抓新增（incremental），追平到 ≥80% 已存在番号即停；
            # 只有显式 full=True 才抓全量 1.4 万条。
            "mode": ("full" if full else "incremental"),
            "new_codes": 0,
            "started_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
            "updated_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        ltx_archive.write_sync_progress(prog)
    mode = prog.get("mode") or "incremental"
    if full:
        mode = "full"

    if prog.get("done") and not force:
        meta = ltx_archive.snapshot_meta()
        st = ltx_archive.record_sync_result(
            True, 200, meta.get("count") or 0, 0, attempts, "",
            with_links=None, snapshot=snap,
        )
        claimed = _ltx_auto_claim_safe()
        meta = ltx_archive.snapshot_meta()
        return {
            "ok": True, "unchanged": True, "done": True,
            "count": meta.get("count") or 0, "with_links": None,
            "claimed": claimed, "saved_at": meta.get("saved_at"),
            "synced_at": st.get("at"), "covers_started": 0,
            "subtitles_marked": 0,
            "lists_synced": {"lists": 0, "items": 0, "skipped": 0},
            "progress": meta.get("progress"),
            "dir": str(ltx_archive.archive_dir()),
        }

    offset = int(prog.get("next_offset") or 0)
    try:
        batch = _fetch_ltx_batch_sync(offset, batch_pages, attempts)
    except Exception as e:  # noqa: BLE001
        _handle_err(e)

    # 2026-12-02：站点顶层 genres 是 223 个题材的中/英/日映射，传入后
    # item.genres 的 ID 会在落库时翻成中文标签（缺映射则跳过，不猜）。
    batch_items = batch.get("items") or []
    codes = [str(it.get("code") or "").strip() for it in batch_items if it.get("code")]
    exist = ltx_archive.existing_codes(codes)
    known_ratio = (len(exist) / len(set(codes))) if codes else 1.0
    new_here = max(0, len(set(codes)) - len(exist))

    n = ltx_archive.upsert_items(
        batch_items, batch.get("updated_at"), batch.get("genres")
    )
    lists_stat = {"lists": 0, "items": 0, "skipped": 0}
    if offset == 0:
        ltx_archive.save_avatars(batch.get("avatars") or {})
        # 片单快照（容错：失败不影响主快照结果）
        try:
            lists_stat = ltx_archive.upsert_remote_lists(batch.get("lists") or [])
        except Exception as e:  # noqa: BLE001
            logger.warning("[ltx] 片单落库失败（不影响影片库）: %s: %s",
                           type(e).__name__, str(e)[:160])

    next_offset = int(batch.get("next_offset") or offset)
    batch_total = int(batch.get("total") or 0)
    eff_total = max(total, batch_total) if (total or batch_total) else 0
    done = bool(batch.get("done")) or (eff_total > 0 and next_offset >= eff_total)
    if mode != "full":
        # 增量停止条件：本批 ≥80% 番号本地已有（已追到历史同步区），或达到安全上限 6000 条
        if (codes and known_ratio >= 0.8) or next_offset >= 6000:
            done = True
            if next_offset >= 6000 and codes and known_ratio < 0.8:
                prog["capped"] = True
    prog.update({
        # 完成时才更新为最新 snapshot；进行中保留本轮起始版本，避免被判成新一轮
        "snapshot": snap if done else (prog.get("snapshot") or snap),
        "next_offset": next_offset,
        "total": eff_total or next_offset,
        "done": bool(done),
        "mode": mode,
        "known_ratio": round(known_ratio, 3),
        "new_codes": int(prog.get("new_codes") or 0) + new_here,
        "updated_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
    })
    ltx_archive.write_sync_progress(prog)

    # 2026-12-29：源站降级响应仍可能 HTTP 200，单看 count 会误判成功；
    # 记录本批实际带回下载链接的条数，供前端/运维识别「空链接同步」。
    with_links = sum(1 for it in (batch.get("items") or []) if it.get("links"))
    # 只有全部批次完成才把 snapshot 记为「已完成版本」，进行中保留旧值
    st = ltx_archive.record_sync_result(
        True, 200, n, len(batch.get("items") or []), attempts, "",
        with_links=with_links, snapshot=snap if done else "",
    )
    started = ltx_archive.start_download() if done else 0
    claimed = _ltx_auto_claim_safe() if done else {"ok": True, "count": 0, "skipped": "in_progress"}
    meta = ltx_archive.snapshot_meta()
    return {
        "ok": True,
        "partial": not done,
        "done": bool(done),
        "mode": mode,
        "new_codes": prog.get("new_codes") or 0,
        "known_ratio": round(known_ratio, 3),
        "batch_offset": offset,
        "next_offset": next_offset,
        "total": eff_total or next_offset,
        "count": n,
        "with_links": with_links,
        "claimed": claimed,
        "saved_at": meta.get("saved_at"),
        "synced_at": st.get("at"),
        "covers_started": started,
        "subtitles_marked": 0,
        "lists_synced": lists_stat,
        "progress": meta.get("progress"),
        "dir": str(ltx_archive.archive_dir()),
    }


_ltx_refresh_lock = None
# 源站 429 限流后的本地冷却截止时间戳（time.time()），避免连点刷新堆积请求
_ltx_rate_limit_until = 0.0


def _ltx_lock():
    """刷新互斥锁（懒创建，避免模块导入时创建绑定错误事件循环）。

    🔴 2026-12-07：LTX 站点会话握手限流 1 次/分钟。之前没有并发保护，手动点刷新
      + 定时任务 / 多点几次会同时握手 ⇒ 日志刷出成片的「握手 HTTP 429，15s 后重试」，
      整体要等好几分钟才成功。这里保证同一时间只有一个刷新在执行。
    """
    global _ltx_refresh_lock
    if _ltx_refresh_lock is None:
        _ltx_refresh_lock = asyncio.Lock()
    return _ltx_refresh_lock


@router.post("/ltx-snapshot/refresh")
async def refresh_ltx_snapshot(
    attempts: int = Query(2, ge=1, le=5, description="429/5xx 时的尝试次数（含首次）"),
    force: bool = Query(False, description="忽略目录指纹与已完成标记，开启新一轮增量同步"),
    full: bool = Query(False, description="true 时全量同步全库（默认只抓新增）"),
):
    """抓取线上 LTX 库 → 写入 SQLite（增量 upsert + 头像映射）→ 后台下载封面/头像。"""
    import asyncio as _asyncio
    import time as _time

    global _ltx_rate_limit_until
    left = _ltx_rate_limit_until - _time.time()
    if left > 0:
        raise HTTPException(
            status_code=429,
            detail="LTX 源站限流冷却中，请 %d 秒后再更新快照" % (int(left) + 1),
        )

    lock = _ltx_lock()
    try:
        await _asyncio.wait_for(lock.acquire(), timeout=0.2)
    except (_asyncio.TimeoutError, TimeoutError):
        return {"ok": False, "busy": True, "message": "已有刷新任务在执行，请稍候再试"}
    try:
        return await _asyncio.to_thread(_do_ltx_refresh, attempts, force, full=full)
    except RuntimeError as e:
        msg = str(e)
        if "429" in msg or "限流" in msg:
            raise HTTPException(status_code=429, detail="LTX 源站限流，请稍后再试：%s" % msg)
        raise HTTPException(status_code=502, detail="抓取失败: %s" % msg)
    finally:
        lock.release()


@router.get("/ltx-snapshot/status")
async def get_ltx_snapshot_status():
    """同步状态：上次尝试 / 上次成功 / 距上次成功多少小时 / 失败原因 / 凭证状态。

    与 ``/ltx-snapshot`` 的区别：这里**不因无数据返回 404**，
    所以前端能显示「上次同步失败（429）」而不是干等一个空页面。
    """
    from app.services import ltx_archive, ltx_javdb_fill

    meta = ltx_archive.snapshot_meta()
    cache = ltx_archive.read_account_cache()
    meta["checkin"] = cache.get("checkin")
    meta["account_state"] = cache.get("account")
    lq = (meta.get("account_state") or {}).get("quota") or {}
    meta["claim_quota"] = lq if lq.get("day") else (ltx_archive.read_claim_status().get("quota") or {})
    meta["saved_account"] = ltx_archive.account_info()
    meta["javdb_fill"] = ltx_javdb_fill.status()
    meta["claim_priority_hint"] = "优先级：本地拥有率高、缺口小的演员优先（如 105/109 > 99/109 > 69/96）"
    meta["auto_jobs"] = [
        "每天 00:03 自动签到（+贡献值，提升等级与每日额度）",
        "每天 00:06 目录检查，有变化自动开启增量快照（只抓新增）",
        "每天 00:10 按当日额度自动领取链接（缺口小/本地拥有率高的演员优先）",
        "JAVDB LTX 补链：手动慢速触发（2.5s/部 + 封禁自动熔断，暂停每日自动跑以防 JAVDB 封号）",
        "分批进行中每 30s 自动续跑",
        "每天 6/12/18/23 点 50 分凭证体检（已配账号密码时自动登录）",
    ]
    return meta


@router.post("/ltx-snapshot/checkin")
async def manual_ltx_checkin():
    """手动触发一次每日签到（与每日 00:03 定时任务同一逻辑，已签安全返回）。"""
    import asyncio as _asyncio

    from app.services import ltx_archive, ltx_auto_claim

    res = await _asyncio.to_thread(ltx_auto_claim.checkin_daily)
    # 顺带刷新账号状态缓存，前端立即看到最新贡献值/额度
    await _asyncio.to_thread(ltx_auto_claim.account_info)
    return {"ok": res.get("ok", False), "result": res, "account_state": ltx_archive.read_account_cache().get("account")}


@router.get("/ltx-javdb-fill/status")
async def get_ltx_javdb_fill_status():
    """JAVDB LTX 磁力补链进度/结果（不请求外部站点）。"""
    from app.services import ltx_javdb_fill

    return ltx_javdb_fill.status()


@router.post("/ltx-javdb-fill")
async def trigger_ltx_javdb_fill(request: Request):
    """手动触发一轮 JAVDB LTX 磁力补链（后台线程运行，立即返回）。

    body 可选：``{"limit": 80}``。优先级与自动领取一致（缺口小/本地拥有率高的演员优先）。
    """
    from app.services import ltx_javdb_fill

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        limit = max(1, min(int(body.get("limit") or 40), 2000))
    except Exception:
        limit = 40
    return ltx_javdb_fill.start_background(max_items=limit)


@router.get("/ltx/claim-status")
async def get_ltx_claim_status():
    """最近一次按需领取链接的结果与当日额度（不请求源站）。"""
    from app.services import ltx_archive

    return ltx_archive.read_claim_status()


@router.post("/ltx/claim-links")
async def claim_ltx_links(request: Request):
    """按需领取 LTX 下载链接（2026-12-29 源站改版后真实链接须 claim）。

    body: ``{"items": [{"code": "...", "resourceId": "..."}], "limit": 60}``
    不传 items 时自动从本地缺失且有 resources 的作品中取 limit 条领取。
    领取结果写回 ``ltx.db``，额度耗尽返回 429 并附 ``quota``。
    """
    import asyncio as _asyncio

    from app.services import ltx_archive
    from app.services.ltx_auto_claim import claim_links_auto
    from app.services.ltx_remote import LtxAuthError, LtxQuotaError

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    body = body if isinstance(body, dict) else {}
    items = body.get("items")
    items = items if isinstance(items, list) and items else None
    try:
        # 上限放宽：账号等级提升后每日额度可达 240/480/1920，实际仍受源站 remaining 约束
        limit = max(1, min(int(body.get("limit") or 120), 2000))
    except (TypeError, ValueError):
        limit = 120

    try:
        res = await _asyncio.to_thread(
            claim_links_auto, items, limit, strict=True,
        )
    except LtxQuotaError as e:
        raise HTTPException(status_code=429, detail={"message": str(e), "quota": e.quota})
    except LtxAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="领取失败: %s" % str(e)[:200])
    return {
        "ok": True,
        "count": res.get("count", 0),
        "requested": res.get("requested", 0),
        "quota": res.get("quota") or ltx_archive.read_claim_status().get("quota", {}),
    }


@router.get("/ltx-snapshot/credential")
async def get_ltx_credential():
    """当前同步凭证状态（**不返回凭证值**）：是否配置 / 到期时间 / 剩余天数 / 来源。"""
    from app.services import ltx_archive

    info = ltx_archive.credential_info()
    info["account"] = ltx_archive.account_info()
    return info


@router.post("/ltx-snapshot/credential")
async def set_ltx_credential(request: Request):
    """自助更新 LTX 同步凭证：保存 → 实测 → 可选立即同步。

    body: ``{"cookie": "...", "verify": true, "refresh": true}``

    凭证写入 ``ltx_archive/_ltx_cookie.txt``（原子写），抓取函数每次请求热读，
    因此**保存后立即生效、无需重启服务**。``refresh`` 为真时直接跑完整同步
    （内部抓取顺带验证凭证，不重复请求源站），把凭证过期期间漏掉的数据补上。
    """
    import asyncio as _asyncio

    from app.services import ltx_archive

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    try:
        info = await _asyncio.to_thread(
            ltx_archive.save_credential, body.get("cookie") or ""
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="保存凭证失败: %s" % e)

    out: dict = {"ok": True, "credential": info, "verify": None, "refresh": None}

    if body.get("refresh", False):
        try:
            res = await _asyncio.to_thread(_do_ltx_refresh, 1)
            out["refresh"] = {
                "ok": True, "count": res.get("count"),
                "with_links": res.get("with_links"), "saved_at": res.get("saved_at"),
            }
            out["verify"] = {"ok": True, "with_links": res.get("with_links")}
        except Exception as e:  # noqa: BLE001
            detail = str(e)[:200]
            out["refresh"] = {"ok": False, "detail": detail}
            out["verify"] = {"ok": False, "detail": detail}
    elif body.get("verify", True):
        try:
            data = await _asyncio.to_thread(_fetch_ltx_catalog_sync, 1)
            items = data.get("items") or []
            out["verify"] = {
                "ok": True, "items": len(items),
                "with_links": sum(1 for it in items if it.get("links")),
            }
        except Exception as e:  # noqa: BLE001
            out["verify"] = {"ok": False, "detail": str(e)[:200]}
    return out


# ---- 2026-12-29 LTX 账号密码与自动登录（重点项目自动化扩展）----------------
@router.get("/ltx-snapshot/account")
async def get_ltx_account():
    """账号配置状态（不返回密码）。"""
    from app.services import ltx_archive

    return ltx_archive.account_info()


@router.post("/ltx-snapshot/account")
async def set_ltx_account(request: Request):
    """保存 LTX 账号密码；``login_now: true`` 时保存后立即尝试登录一次。"""
    import asyncio as _asyncio

    from app.services import ltx_archive, ltx_account

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    try:
        info = await _asyncio.to_thread(
            ltx_archive.save_account,
            body.get("email") or "",
            body.get("password"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    out: dict = {"ok": True, "account": info, "login": None}
    if body.get("login_now"):
        res = await _asyncio.to_thread(ltx_account.login_now)
        out["login"] = res
        out["account"] = ltx_archive.account_info()
        out["credential"] = res.get("credential")
    return out


@router.post("/ltx-snapshot/account/login")
async def login_ltx_account(request: Request):
    """立即用已保存（或本次传入）的账号密码登录一次。"""
    import asyncio as _asyncio

    from app.services import ltx_account

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    res = await _asyncio.to_thread(
        ltx_account.login_now,
        body.get("email"),
        body.get("password"),
        body.get("turnstile_token"),
    )
    res["account"] = ltx_account.ltx_archive.account_info()
    return res


@router.delete("/ltx-snapshot/account")
async def delete_ltx_account():
    """清除已保存的账号密码（不影响现有 Cookie 凭证）。"""
    from app.services import ltx_archive

    return ltx_archive.clear_account()


@router.get("/ltx-snapshot")
async def get_ltx_snapshot():
    """快照元信息（条数/时间）。"""
    from app.services import ltx_archive

    meta = ltx_archive.snapshot_meta()
    if not meta.get("count"):
        raise HTTPException(status_code=404, detail="尚无快照，请先抓取")
    return meta


@router.get("/ltx-gap")
async def get_ltx_gap():
    """仅缺失（按演员分组，含封面/链接）。"""
    import asyncio as _asyncio

    from app.services import ltx_archive

    meta = ltx_archive.snapshot_meta()
    if not meta.get("count"):
        raise HTTPException(status_code=404, detail="尚无快照，请先抓取")
    return await _asyncio.to_thread(ltx_archive.query_gap)


@router.get("/ltx-library")
async def get_ltx_library():
    """完整镜像：演员列表（头像/线上数/本地有/缺失）。"""
    import asyncio as _asyncio

    from app.services import ltx_archive

    meta = ltx_archive.snapshot_meta()
    if not meta.get("count"):
        raise HTTPException(status_code=404, detail="尚无快照，请先抓取")
    return await _asyncio.to_thread(ltx_archive.list_actors)


@router.get("/ltx-library/actor")
async def get_ltx_actor(name: str = Query(..., description="演员名")):
    """某演员名下全部作品（含本地是否已拥有）。"""
    import asyncio as _asyncio

    from app.services import ltx_archive

    return await _asyncio.to_thread(ltx_archive.actor_items, name)


# ---------------- LTX 片单（2026-12-02，本地片单，与站点账号无关） ----------------
class LtxPlaylistCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80, description="片单名称")
    description: str = Field("", max_length=300, description="说明")


class LtxPlaylistUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=80, description="片单名称")
    description: Optional[str] = Field(None, max_length=300, description="说明")


class LtxPlaylistCode(BaseModel):
    code: str = Field(..., min_length=1, max_length=64, description="番号")


@router.get("/ltx-playlists")
async def list_ltx_playlists():
    from app.services import ltx_archive

    return {"lists": await _asyncio.to_thread(ltx_archive.list_playlists)}


@router.post("/ltx-playlists", status_code=201)
async def create_ltx_playlist(req: LtxPlaylistCreate):
    from app.services import ltx_archive

    try:
        return await _asyncio.to_thread(ltx_archive.create_playlist, req.name, req.description)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/ltx-playlists/{list_id}")
async def update_ltx_playlist(list_id: int, req: LtxPlaylistUpdate):
    from app.services import ltx_archive

    try:
        return await _asyncio.to_thread(
            ltx_archive.update_playlist, list_id, req.name, req.description
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/ltx-playlists/{list_id}")
async def delete_ltx_playlist(list_id: int):
    from app.services import ltx_archive

    if not await _asyncio.to_thread(ltx_archive.delete_playlist, list_id):
        raise HTTPException(status_code=404, detail="片单不存在")
    return {"ok": True}


@router.get("/ltx-playlists/{list_id}/items")
async def get_ltx_playlist_items(list_id: int):
    from app.services import ltx_archive

    try:
        return await _asyncio.to_thread(ltx_archive.playlist_items, list_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/ltx-playlists/{list_id}/items")
async def add_ltx_playlist_item(list_id: int, req: LtxPlaylistCode):
    from app.services import ltx_archive

    try:
        return await _asyncio.to_thread(ltx_archive.add_playlist_item, list_id, req.code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/ltx-playlists/{list_id}/items/{code}")
async def remove_ltx_playlist_item(list_id: int, code: str):
    from app.services import ltx_archive

    return {"ok": await _asyncio.to_thread(ltx_archive.remove_playlist_item, list_id, code)}


@router.get("/ltx-cover/{code}")
async def get_ltx_cover(code: str):
    """返回本地已下载的封面图（按演员文件夹存放）；未下载 → 404。"""
    from fastapi.responses import FileResponse

    from app.services import ltx_archive

    p = ltx_archive.get_cover_path(code)
    if p is None:
        raise HTTPException(status_code=404, detail="无本地封面")
    return FileResponse(
        str(p), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"}
    )


@router.get("/ltx-avatar")
async def get_ltx_avatar(name: str = Query(..., description="演员名")):
    """返回本地已下载的演员头像；未下载 → 404。"""
    from fastapi.responses import FileResponse

    from app.services import ltx_archive

    p = ltx_archive.get_avatar_path(name)
    if p is None:
        raise HTTPException(status_code=404, detail="无本地头像")
    return FileResponse(
        str(p), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"}
    )


# ========== 重载 NFO（2026-12-01 补）==========
# 前端 MovieDetail 的「重载 NFO」按钮对所有模块都调这个路由，
# 此前只有 fc2 / uncensored / 通用 movies.py 有 ⇒ 这四个模块点了 404。

@router.post("/movies/{movie_id}/reload-nfo")
async def reload_jav_movie_nfo(movie_id: int):
    """按库里现有元数据重写影片同目录下的 NFO。"""
    from app.db.jav_models import JavMovie
    from app.services.movie_nfo import regenerate_movie_nfo

    db = get_jav_db()
    session = await db.get_session()
    try:
        return await regenerate_movie_nfo(session, JavMovie, movie_id)
    finally:
        await session.close()



@router.post("/ltx/subtitle-rescan")
async def rescan_ltx_local_subtitles(limit: int = 3000):
    """按「本地同目录字幕文件」重算 LTX 影片的 has_subtitle。

    🔴 背景（2026-12-05）：ltx 快照曾把「线上有字幕链接」折算成 has_subtitle=1，
    影片库封面因此对没有本地字幕的片子也显示「字幕」徽标（实测 ATID-657：
    X://LTX//... 既无 .srt 也不是 -C 版本）。线上字幕现在只在「LTX 补全」页展示，
    影片库的 has_subtitle 必须只反映本地文件。

    判定：find_external_subtitle(file_path, code) —— 同目录 .srt/.ass/.vtt 等。
    文件不存在（NAS 掉线）时跳过，不清零，避免误伤。
    """
    import sqlite3
    from pathlib import Path as _Path

    from app.config.manager import get_config_manager
    from app.tasks.base_scanner import find_external_subtitle

    db_file = _Path(get_config_manager().computed.data_dir) / "database" / "jav.db"

    def _work() -> dict:
        stats = {"scanned": 0, "set_1": 0, "set_0": 0, "unchanged": 0, "skipped_no_file": 0}
        conn = sqlite3.connect(str(db_file), timeout=30)
        try:
            rows = conn.execute(
                "SELECT id, code, file_path, coalesce(has_subtitle,0) FROM movies "
                "WHERE is_hd_uncensored=1 AND coalesce(file_path,'')<>'' LIMIT ?",
                (max(1, min(int(limit or 3000), 20000)),),
            ).fetchall()
            for mid, code, fp, cur in rows:
                stats["scanned"] += 1
                try:
                    if not _Path(fp).exists():
                        stats["skipped_no_file"] += 1
                        continue
                except OSError:
                    stats["skipped_no_file"] += 1
                    continue
                has = bool(find_external_subtitle(fp, code))
                if has and not cur:
                    conn.execute("UPDATE movies SET has_subtitle=1 WHERE id=?", (mid,))
                    stats["set_1"] += 1
                elif not has and cur:
                    conn.execute("UPDATE movies SET has_subtitle=0 WHERE id=?", (mid,))
                    stats["set_0"] += 1
                else:
                    stats["unchanged"] += 1
            conn.commit()
        finally:
            conn.close()
        logger.info("[ltx] 本地字幕重算完成: %s", stats)
        return stats

    return await asyncio.to_thread(_work)
