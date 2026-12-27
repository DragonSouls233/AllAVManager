"""外部软件专用的 JAV 演员资料查询接口（身高 + 名字识别）

端点：
- GET  /api/v1/actor-lookup?name=<演员名>&module=jav&fuzzy=true
- POST /api/v1/actor-lookup/batch   body: {"names": [...]} 或 ["..."]

height_band 采用服务端既有分档；height_band_transfer 采用 G:\\转移 软件的分档口径
（140-150 / 150-154 / 155-159 / 160-164 / 165-169 / 170-174 / 175-179 / 180-190）。

设计要点：
- 内网免鉴权，供本地其他软件直接调用；
- 名字识别复用 app.utils.actor_name_utils（NFKC/繁简/日文异体字归一化）
  与 app.utils.actor_alias.split_alias（别名清洗），支持主名/日文名/罗马字/中文别名；
- 匹配优先级：exact > contains > fuzzy，返回置信度与匹配方式，未命中给候选。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from fastapi import APIRouter, Body, Query
from pydantic import BaseModel, Field

from app.utils.actor_alias import split_alias
from app.utils.actor_name_utils import (
    actor_name_matches,
    actor_similarity_score,
    is_pure_kana,
    normalize_actor_name,
)
from app.utils.module_helper import get_module_model, get_module_session

logger = logging.getLogger(__name__)
router = APIRouter()

_BANDS = {
    "140_149": (140, 149), "150_155": (150, 155), "156_159": (156, 159),
    "160_165": (160, 165), "166_169": (166, 169),
    "170_175": (170, 175), "176_190": (176, 190),
}
# G:\转移 软件身高分类口径（140-150 按 [140,150) 解释，150 归 150-154，避免与下一档重叠）
_TRANSFER_BANDS = {
    "140-150": (140, 149), "150-154": (150, 154), "155-159": (155, 159),
    "160-164": (160, 164), "165-169": (165, 169), "170-174": (170, 174),
    "175-179": (175, 179), "180-190": (180, 190),
}
_CACHE_TTL = 60.0
_cache: dict[str, tuple[float, dict, list]] = {}


class ActorLookupResult(BaseModel):
    query: str
    matched: bool
    confidence: float = 0.0
    match_type: Optional[str] = None
    matched_name: Optional[str] = None
    actor_id: Optional[int] = None
    name: Optional[str] = None
    name_jp: Optional[str] = None
    name_en: Optional[str] = None
    aliases: list[str] = Field(default_factory=list)
    height: Optional[int] = None
    height_band: str = "unknown"
    height_band_transfer: str = "unknown"
    bust: Optional[int] = None
    waist: Optional[int] = None
    hip: Optional[int] = None
    cup: Optional[str] = None
    birth_date: Optional[str] = None
    age: Optional[int] = None
    birthplace: Optional[str] = None
    movie_count: Optional[int] = None
    avatar_url: Optional[str] = None
    candidates: list[str] = Field(default_factory=list)


class BatchLookupResponse(BaseModel):
    total: int
    matched: int
    results: list[ActorLookupResult]


def _to_int(value) -> Optional[int]:
    if value is None:
        return None
    try:
        s = str(value).strip()
        return int(s) if s and s != "0" else None
    except (ValueError, TypeError):
        return None


def _height_band(height: Optional[int], bands: dict | None = None) -> str:
    if height is None:
        return "unknown"
    for band, (lo, hi) in (bands or _BANDS).items():
        if lo <= height <= hi:
            return band
    return "unknown"


def _actor_variants(actor) -> list[str]:
    """演员的全部检索名（主名 + name_jp/name_en + 清洗后的别名）"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in (getattr(actor, "name", None), getattr(actor, "name_jp", None),
                getattr(actor, "name_en", None)):
        v = str(raw or "").strip()
        if v:
            key = normalize_actor_name(v)
            if key and key not in seen:
                seen.add(key)
                out.append(v)
    for v in split_alias(getattr(actor, "alias", None)):
        key = normalize_actor_name(v)
        if key and key not in seen:
            seen.add(key)
            out.append(v)
    return out


async def _load_index(module: str):
    """构建/获取演员归一化索引（TTL 60s，资料更新后最多 1 分钟可见）"""
    now = time.monotonic()
    cached = _cache.get(module)
    if cached and now - cached[0] < _CACHE_TTL:
        return cached[1], cached[2]

    actor_cls = get_module_model(module, "actor")
    session = await get_module_session(module)
    try:
        rows = (await session.execute(actor_cls.__table__.select())).fetchall()
    finally:
        await session.close()

    exact: dict[str, tuple[object, str]] = {}
    entries: list[tuple[str, object, str]] = []
    for row in rows:
        variants = _actor_variants(row)
        for v in variants:
            key = normalize_actor_name(v)
            if key and key not in exact:
                exact[key] = (row, v)
            if key:
                entries.append((key, row, v))
    _cache[module] = (now, exact, entries)
    return exact, entries


def _result(actor, query: str, matched_name: str, match_type: str,
            confidence: float, candidates: list[str] | None = None) -> ActorLookupResult:
    height = _to_int(getattr(actor, "height", None))
    aliases = [v for v in split_alias(getattr(actor, "alias", None))
               if normalize_actor_name(v) != normalize_actor_name(getattr(actor, "name", ""))]
    return ActorLookupResult(
        query=query,
        matched=True,
        confidence=confidence,
        match_type=match_type,
        matched_name=matched_name,
        actor_id=getattr(actor, "id", None),
        name=getattr(actor, "name", None),
        name_jp=getattr(actor, "name_jp", None),
        name_en=getattr(actor, "name_en", None),
        aliases=aliases,
        height=height,
        height_band=_height_band(height),
        height_band_transfer=_height_band(height, _TRANSFER_BANDS),
        bust=_to_int(getattr(actor, "bust", None)),
        waist=_to_int(getattr(actor, "waist", None)),
        hip=_to_int(getattr(actor, "hip", None)),
        cup=getattr(actor, "cup", None),
        birth_date=getattr(actor, "birth_date", None),
        age=_to_int(getattr(actor, "age", None)),
        birthplace=getattr(actor, "birthplace", None),
        movie_count=_to_int(getattr(actor, "movie_count", None)),
        avatar_url=getattr(actor, "avatar_url", None),
        candidates=candidates or [],
    )


async def _lookup_one(name: str, module: str, fuzzy: bool) -> ActorLookupResult:
    query = (name or "").strip()
    if not query:
        return ActorLookupResult(query=query, matched=False)
    key = normalize_actor_name(query)
    if not key:
        return ActorLookupResult(query=query, matched=False)

    exact, entries = await _load_index(module)

    # ① 精确命中（归一化主名/日文名/罗马字/别名）
    hit = exact.get(key)
    if hit:
        return _result(hit[0], query, hit[1], "exact", 1.0)

    # ② 宽松包含（沿用 actor_name_matches 的短假名防误命中规则）
    contains_hits: list[tuple[int, object, str]] = []
    seen_ids: set[int] = set()
    for entry_key, actor, variant in entries:
        aid = getattr(actor, "id", 0)
        if aid in seen_ids:
            continue
        if actor_name_matches(query, variant):
            seen_ids.add(aid)
            # 长度差越小越可信
            diff = abs(len(entry_key) - len(key))
            contains_hits.append((diff, actor, variant))
    if contains_hits:
        contains_hits.sort(key=lambda x: x[0])
        _, actor, variant = contains_hits[0]
        return _result(actor, query, variant, "contains",
                       round(0.85 - min(contains_hits[0][0], 5) * 0.03, 3))

    # ③ 编辑距离模糊兜底（严格阈值，避免误报身高）
    candidates: list[str] = []
    if fuzzy and len(key) >= 3 and not (is_pure_kana(key) and len(key) <= 3):
        scored: list[tuple[float, object, str]] = []
        seen_ids.clear()
        for entry_key, actor, variant in entries:
            aid = getattr(actor, "id", 0)
            if aid in seen_ids:
                continue
            score = actor_similarity_score(key, entry_key)
            threshold = 0.85 if len(key) >= 5 else 0.9
            if score >= threshold:
                seen_ids.add(aid)
                scored.append((score, actor, variant))
        if scored:
            scored.sort(key=lambda x: -x[0])
            best = scored[0]
            candidates = [f"{v} ({s:.2f})" for s, _, v in scored[1:4]]
            return _result(best[1], query, best[2], "fuzzy", round(best[0], 3), candidates)

    return ActorLookupResult(query=query, matched=False, candidates=candidates)


@router.get("", response_model=ActorLookupResult, tags=["演员资料查询"])
async def lookup_actor(
    name: str = Query(..., description="演员名（主名/日文名/罗马字/中文别名任意写法）"),
    module: str = Query("jav", description="模块名，默认 jav"),
    fuzzy: bool = Query(True, description="允许编辑距离模糊匹配"),
):
    """按演员名识别并返回身高等资料（单次查询）"""
    return await _lookup_one(name, module, fuzzy)


@router.post("/batch", response_model=BatchLookupResponse, tags=["演员资料查询"])
async def lookup_actors_batch(
    payload: object = Body(..., description='名字数组 ["A","B"] 或 {"names": ["A","B"]}'),
    module: str = Query("jav", description="模块名，默认 jav"),
    fuzzy: bool = Query(True, description="允许编辑距离模糊匹配"),
):
    """批量识别演员名并返回身高等资料（顺序与输入一致）"""
    if isinstance(payload, dict):
        names = payload.get("names") or []
    elif isinstance(payload, list):
        names = payload
    else:
        names = []
    if not isinstance(names, list):
        names = []
    names = [str(n) if n is not None else "" for n in names]
    results = await asyncio.gather(*(_lookup_one(n, module, fuzzy) for n in names))
    return BatchLookupResponse(
        total=len(results),
        matched=sum(1 for r in results if r.matched),
        results=results,
    )
