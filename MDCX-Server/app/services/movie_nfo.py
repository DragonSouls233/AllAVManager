"""
模块影片 NFO 重生成（共享实现）
============================

前端 MovieDetail 的「重载 NFO」按钮对所有模块调 `POST /{module}/movies/{id}/reload-nfo`，
但只有 fc2 / uncensored / 通用 movies.py 实现了这个路由；
pornhub / jav / western / chinese 一直是 404 —— 按钮点了没反应。

这里把 uncensored_routes 里的实现抽出来，四个模块共用。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException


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
    nfo_path = gen.generate_from_movie(
        movie=movie, movie_dir=None, kodi_compatible=True, actor_names=actor_names,
    )
    return {"status": "ok", "nfo_path": nfo_path}
