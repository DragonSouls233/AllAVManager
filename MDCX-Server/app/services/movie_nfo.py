"""
模块影片 NFO 重生成（共享实现）
============================

前端 MovieDetail 的「重载 NFO」按钮对所有模块调 `POST /{module}/movies/{id}/reload-nfo`，
但只有 fc2 / uncensored / 通用 movies.py 实现了这个路由；
pornhub / jav / western / chinese 一直是 404 —— 按钮点了没反应。

这里把 uncensored_routes 里的实现抽出来，四个模块共用。
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import HTTPException

logger = logging.getLogger(__name__)


async def regenerate_movie_nfo(session, MovieModel, movie_id: int) -> dict:
    """按库里现有元数据重写影片同目录下的 NFO。

    返回 {"status": "ok", "nfo_path": ...}；无 file_path 时返回 error 说明。
    """
    from sqlalchemy import select
    from app.output.nfo import NFOGenerator

    movie = (await session.execute(
        select(MovieModel).where(MovieModel.id == movie_id)
    )).scalar_one_or_none()
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")

    if not movie.file_path:
        return {"status": "error", "message": "无文件路径，无法生成NFO"}

    out_dir = str(Path(movie.file_path).parent)
    gen = NFOGenerator(output_dir=out_dir)
    actor_names = [a.strip() for a in (movie.actor or "").split(",") if a.strip()]
    # 🔴 2026-12-03：必须显式传 movie_dir。此前传 None，生成器会回退到
    # movie.output_dir（库目录 data\movies\...），NFO 落到播放器看不到的位置，
    # 与本函数「重写影片同目录下的 NFO」的语义相反。
    #
    # 历史遗留：库内不少目录放的是 <番号>.nfo / <视频名>.nfo（如 SSNI-546.nfo），
    # 而本接口只写 movie.nfo ⇒ 两个 NFO 并存、播放器可能读到旧日期。这里把这些
    # 同名候选一并覆盖（只改与本片相关的文件名，不动同目录其它 NFO）。
    d = Path(movie.file_path).parent
    names: list[str] = ["movie.nfo"]
    for cand in (f"{movie.code}.nfo", f"{Path(movie.file_path).stem}.nfo"):
        if cand.lower() != "movie.nfo" and (d / cand).exists() and cand not in names:
            names.append(cand)

    written: list[str] = []
    for fn in names:
        try:
            w = gen.generate_from_movie(
                movie=movie, movie_dir=out_dir, filename=fn,
                kodi_compatible=True, actor_names=actor_names,
            )
            if w:
                written.append(w)
        except Exception as e:  # noqa: BLE001
            logger.warning("重写 NFO 失败 %s (%s): %s", movie.code, fn, e)
    return {"status": "ok", "nfo_path": written[0] if written else None, "written": written}
