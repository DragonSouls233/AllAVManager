"""
模块影片通用字段编辑
==================

前端 `MovieDetail.vue` 的「编辑 → 保存」对所有模块走同一个表单，提交字段一致：
code / title / original_title / release_date / duration / rating / director /
maker / studio / series / genre / plot / file_path / actors。

但各模块路由此前只实现了 GET `/movies/{id}`，保存必然 405（前后端没连上）。
这里把「白名单 + 类型转换 + actors→actor 映射」收敛成一份，三个模块共用：

    from app.services.movie_edit import apply_movie_edits
    updated = apply_movie_edits(movie, payload)
    await session.commit()

只改传入的字段，不动封面、NFO、关联表；`code` 置空直接 400。
"""
from __future__ import annotations

from fastapi import HTTPException

# 前端字段 → 模型字段
_FIELD_MAP = {"actors": "actor"}

# 允许编辑的模型字段（**不含** cover_url / poster_url / status 这类由刮削维护的列）
_EDITABLE = {
    "code", "title", "original_title", "title_jp", "release_date", "duration",
    "rating", "director", "maker", "studio", "series", "genre", "plot",
    "file_path", "actor",
}


def _coerce(field: str, raw):
    if field == "code":
        val = (str(raw) if raw is not None else "").strip()
        if not val:
            raise HTTPException(status_code=400, detail="code 不能为空")
        return val
    if field == "duration":
        try:
            return int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None
    if field == "rating":
        try:
            return float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None
    if raw is None:
        return None
    return str(raw).strip() or None


def apply_movie_edits(movie, payload: dict) -> dict:
    """就地修改 ORM 对象，返回 {字段: 新值}（由调用方 commit）。"""
    if not payload:
        raise HTTPException(status_code=400, detail="请求体为空")

    updated: dict = {}
    for key, raw in payload.items():
        target = _FIELD_MAP.get(key, key)
        if target not in _EDITABLE:
            continue  # 非白名单字段静默忽略（避免前端多传字段把请求整单打回）
        val = _coerce(target, raw)
        setattr(movie, target, val)
        updated[target] = val
    if not updated:
        raise HTTPException(status_code=400, detail="没有可修改的字段")
    return updated
