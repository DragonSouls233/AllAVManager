"""
AI 观影报告服务

基于 PlayHistory 表生成观影分析报告：
- 总观看时长 / 总观看影片数 / 完成率
- 最常观看的演员 Top N
- 最常观看的标签 / 系列 / 厂商
- 观看时间分布（按小时/星期/月份）
- 评分分布
- 近期观看趋势
- AI 洞察文本（基于规则生成，可对接 LLM 插件）

设计要点：
- 不修改现有 Movie 模型
- 复用 PlayHistory 表（与 user_manager.py 共用）
- 报告生成纯查询，无副作用
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import select, func, and_, cast, Date, extract

from app.utils.module_helper import get_module_model, get_module_session

logger = logging.getLogger(__name__)


# ===== 观影历史记录 =====

async def record_play(
    movie_id: int,
    user_id: Optional[int],
    duration_watched: int,
    progress: float,
    completed: bool,
    total_duration: Optional[int],
    ip_address: Optional[str],
    module: str = "jav",
) -> None:
    """记录一次播放"""
    session = await get_module_session(module)
    MovieModel = get_module_model(module, "movie")
    PlayHistoryModel = get_module_model(module, "play_history")

    # 取 movie_code 冗余存储
    movie = await session.get(MovieModel, movie_id)
    if movie is None:
        return
    record = PlayHistoryModel(
        user_id=user_id,
        movie_id=movie_id,
        movie_code=movie.code,
        duration_watched=duration_watched,
        total_duration=total_duration or movie.duration,
        progress=progress,
        completed=completed,
        ip_address=ip_address,
    )
    session.add(record)
    await session.commit()


async def list_play_history(
    user_id: Optional[int],
    module: str = "jav",
    limit: int = 50,
    offset: int = 0,
    movie_id: Optional[int] = None,
) -> dict:
    """查询观影历史"""
    session = await get_module_session(module)
    PlayHistoryModel = get_module_model(module, "play_history")

    base = select(PlayHistoryModel)
    if user_id is not None:
        base = base.where((PlayHistoryModel.user_id == user_id) | (PlayHistoryModel.user_id.is_(None)))
    if movie_id is not None:
        base = base.where(PlayHistoryModel.movie_id == movie_id)

    # 总数
    count_stmt = select(func.count()).select_from(base.subquery())
    total = (await session.execute(count_stmt)).scalar_one()

    # 分页
    stmt = (
        base.order_by(PlayHistoryModel.played_at.desc())
        .limit(limit).offset(offset)
    )
    result = await session.execute(stmt)
    items = []
    for h in result.scalars().all():
        items.append({
            "id": h.id,
            "user_id": h.user_id,
            "movie_id": h.movie_id,
            "movie_code": h.movie_code,
            "duration_watched": h.duration_watched,
            "total_duration": h.total_duration,
            "progress": h.progress,
            "completed": h.completed,
            "played_at": h.played_at.isoformat() if h.played_at else None,
            "ip_address": h.ip_address,
        })
    return {"total": total, "items": items}


async def list_resume(
    module: str = "jav",
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """续播列表：每部影片取其最近一条「未看完且已开播」的播放记录

    - 跳过 completed=True（看完了不再续）
    - 跳过 progress >= 0.98（接近片尾视为看完）
    - 返回影片摘要 + 续播位置，供前端"继续观看"行 / 起播自动续播
    """
    session = await get_module_session(module)
    PlayHistoryModel = get_module_model(module, "play_history")
    MovieModel = get_module_model(module, "movie")

    latest = (
        select(
            PlayHistoryModel.movie_id,
            func.max(PlayHistoryModel.id).label("latest_id"),
        )
        .where(
            PlayHistoryModel.completed.is_(False),
            PlayHistoryModel.progress > 0,
            PlayHistoryModel.progress < 0.98,
        )
        .group_by(PlayHistoryModel.movie_id)
        .subquery()
    )

    total = (
        await session.execute(
            select(func.count()).select_from(
                # 🔴 2026-12-01：原先直接 count(latest)，而 latest 只读 play_history。
                # 影片被删除（或换库/清理）后，它的播放记录还在表里 ⇒ 「继续观看」显示的
                # 卡片数是对的（下面 stmt 有 INNER JOIN movies 过滤掉了），但 total 多算，
                # 前端出现「共 N 条 / 只渲染出 M 条」且翻页翻到空页。
                # 修法：统计口径与列表口径对齐 —— 同样 JOIN movies。
                select(latest.c.movie_id)
                .join(MovieModel, MovieModel.id == latest.c.movie_id)
                .subquery()
            )
        )
    ).scalar_one() or 0

    stmt = (
        select(PlayHistoryModel, MovieModel)
        .join(latest, PlayHistoryModel.id == latest.c.latest_id)
        .join(MovieModel, MovieModel.id == PlayHistoryModel.movie_id)
        .order_by(PlayHistoryModel.played_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(stmt)).all()

    items = []
    for h, m in rows:
        total_sec = (h.total_duration or 0) or (getattr(m, "duration", None) or 0)
        progress = float(h.progress or 0.0)
        items.append({
            "movie_id": h.movie_id,
            "module": module,
            "module_type": module,
            "code": getattr(m, "code", None),
            "title": getattr(m, "title", None),
            "cover_url": getattr(m, "cover_url", None),
            "duration": total_sec,
            "progress": round(progress, 4),
            "position": int(round(progress * total_sec)) if total_sec else 0,
            "played_at": h.played_at.isoformat() if h.played_at else None,
        })
    return {"total": total, "items": items}


async def batch_view_status(module: str, ids: list[int]) -> dict:
    """批量查询影片观看状态 + 续播进度（海报角标/进度条用）

    一次查出：
    - movie.view_status（browsed/watched/wanted）
    - 每片最近一条「未看完且已开播」播放记录 → progress/position（用于续播进度条）

    Args:
        module: 模块名（jav/fc2/.../anime）
        ids: 影片 id 列表

    Returns:
        {"items": [{"movie_id", "code", "view_status", "progress",
                    "position", "duration", "played_at"}]}
    """
    if not ids:
        return {"items": []}
    session = await get_module_session(module)
    MovieModel = get_module_model(module, "movie")
    PlayHistoryModel = get_module_model(module, "play_history")

    movies = (
        await session.execute(
            select(MovieModel).where(MovieModel.id.in_(ids))
        )
    ).scalars().all()

    # 每片最近一条未看完记录（与 list_resume 相同口径，限 ids 范围）
    latest = (
        select(
            PlayHistoryModel.movie_id,
            func.max(PlayHistoryModel.id).label("latest_id"),
        )
        .where(
            PlayHistoryModel.movie_id.in_(ids),
            PlayHistoryModel.completed.is_(False),
            PlayHistoryModel.progress > 0,
            PlayHistoryModel.progress < 0.98,
        )
        .group_by(PlayHistoryModel.movie_id)
        .subquery()
    )
    hist_rows = (
        await session.execute(
            select(PlayHistoryModel).join(latest, PlayHistoryModel.id == latest.c.latest_id)
        )
    ).scalars().all()
    hist_by_movie = {r.movie_id: r for r in hist_rows}

    items = []
    for m in movies:
        h = hist_by_movie.get(m.id)
        total_sec = (h.total_duration or 0) if h else (getattr(m, "duration", None) or 0)
        progress = float(h.progress or 0.0) if h else 0.0
        items.append({
            "movie_id": m.id,
            "code": getattr(m, "code", None),
            "view_status": getattr(m, "view_status", None),
            "progress": round(progress, 4),
            "position": int(round(progress * total_sec)) if h and total_sec else 0,
            "duration": int(total_sec) if total_sec else None,
            "played_at": h.played_at.isoformat() if h and h.played_at else None,
        })
    return {"items": items}


# ===== 报告生成 =====

async def generate_report(
    user_id: Optional[int],
    module: str = "jav",
    days: int = 30,
) -> dict:
    """
    生成观影报告

    Args:
        user_id: 用户 ID，None 表示全部
        module: 模块名
        days: 统计最近多少天

    Returns:
        报告 dict
    """
    session = await get_module_session(module)
    PlayHistoryModel = get_module_model(module, "play_history")
    MovieModel = get_module_model(module, "movie")
    MovieActorModel = get_module_model(module, "movie_actor")
    ActorModel = get_module_model(module, "actor")
    MovieTagModel = get_module_model(module, "movie_tag")
    TagModel = get_module_model(module, "tag")
    StudioModel = get_module_model(module, "studio")
    SeriesModel = get_module_model(module, "series")

    since = datetime.utcnow() - timedelta(days=days)

    base_filter = [
        PlayHistoryModel.played_at >= since,
    ]
    if user_id is not None:
        base_filter.append(
            (PlayHistoryModel.user_id == user_id) | (PlayHistoryModel.user_id.is_(None))
        )

    # ===== 基础统计 =====
    base_query = select(
        func.count(PlayHistoryModel.id).label("play_count"),
        func.coalesce(func.sum(PlayHistoryModel.duration_watched), 0).label("total_duration"),
        func.count(PlayHistoryModel.movie_id.distinct()).label("unique_movies"),
        func.avg(PlayHistoryModel.progress).label("avg_progress"),
    ).where(*base_filter)
    row = (await session.execute(base_query)).one()
    play_count = row.play_count or 0
    total_duration = int(row.total_duration or 0)
    unique_movies = row.unique_movies or 0
    avg_progress = float(row.avg_progress or 0)

    # 完成数
    completed_query = select(func.count(PlayHistoryModel.id)).where(
        *base_filter, PlayHistoryModel.completed.is_(True)
    )
    completed_count = (await session.execute(completed_query)).scalar_one() or 0

    # ===== Top 演员 =====
    actor_stmt = (
        select(
            ActorModel.name,
            func.count(PlayHistoryModel.id).label("play_count"),
            func.coalesce(func.sum(PlayHistoryModel.duration_watched), 0).label("duration"),
        )
        .join(MovieModel, PlayHistoryModel.movie_id == MovieModel.id)
        .join(MovieActorModel, MovieModel.id == MovieActorModel.movie_id)
        .join(ActorModel, MovieActorModel.actor_id == ActorModel.id)
        .where(*base_filter)
        .group_by(ActorModel.id, ActorModel.name)
        .order_by(func.count(PlayHistoryModel.id).desc())
        .limit(10)
    )
    top_actors = [
        {"name": r.name, "play_count": r.play_count, "duration": int(r.duration)}
        for r in (await session.execute(actor_stmt)).all()
    ]

    # ===== Top 标签 =====
    tag_stmt = (
        select(
            TagModel.name,
            TagModel.is_user,
            func.count(PlayHistoryModel.id).label("play_count"),
        )
        .join(MovieTagModel, TagModel.id == MovieTagModel.tag_id)
        .join(MovieModel, MovieTagModel.movie_id == MovieModel.id)
        .join(PlayHistoryModel, PlayHistoryModel.movie_id == MovieModel.id)
        .where(*base_filter)
        .group_by(TagModel.id, TagModel.name, TagModel.is_user)
        .order_by(func.count(PlayHistoryModel.id).desc())
        .limit(15)
    )
    top_tags = [
        {
            "name": r.name,
            "is_user": r.is_user,
            "play_count": r.play_count,
        }
        for r in (await session.execute(tag_stmt)).all()
    ]

    # ===== Top 系列 =====
    series_stmt = (
        select(
            SeriesModel.name,
            func.count(PlayHistoryModel.id).label("play_count"),
        )
        .join(MovieModel, PlayHistoryModel.movie_id == MovieModel.id)
        .join(SeriesModel, MovieModel.series_id == SeriesModel.id)
        .where(*base_filter, SeriesModel.id.isnot(None))
        .group_by(SeriesModel.id, SeriesModel.name)
        .order_by(func.count(PlayHistoryModel.id).desc())
        .limit(10)
    )
    top_series = [
        {"name": r.name, "play_count": r.play_count}
        for r in (await session.execute(series_stmt)).all()
    ]

    # ===== Top 厂商 =====
    studio_stmt = (
        select(
            StudioModel.name,
            func.count(PlayHistoryModel.id).label("play_count"),
        )
        .join(MovieModel, PlayHistoryModel.movie_id == MovieModel.id)
        .join(StudioModel, MovieModel.studio_id == StudioModel.id)
        .where(*base_filter, StudioModel.id.isnot(None))
        .group_by(StudioModel.id, StudioModel.name)
        .order_by(func.count(PlayHistoryModel.id).desc())
        .limit(10)
    )
    top_studios = [
        {"name": r.name, "play_count": r.play_count}
        for r in (await session.execute(studio_stmt)).all()
    ]

    # ===== 时间分布 =====
    hour_dist = await _time_distribution(
        session, base_filter, extract("hour", PlayHistoryModel.played_at), range(24)
    )
    weekday_dist = await _time_distribution(
        session, base_filter, extract("dow", PlayHistoryModel.played_at), range(1, 8)
    )

    # ===== 评分分布 =====
    rating_stmt = (
        select(MovieModel.rating, func.count(PlayHistoryModel.id).label("cnt"))
        .join(MovieModel, PlayHistoryModel.movie_id == MovieModel.id)
        .where(*base_filter, MovieModel.rating.isnot(None))
        .group_by(MovieModel.rating)
        .order_by(MovieModel.rating)
    )
    rating_dist = [
        {"rating": float(r.rating), "count": r.cnt}
        for r in (await session.execute(rating_stmt)).all()
    ]

    # ===== 趋势（按天） =====
    day_expr = func.date(PlayHistoryModel.played_at).label("day")
    daily_stmt = (
        select(
            day_expr,
            func.count(PlayHistoryModel.id).label("play_count"),
            func.coalesce(func.sum(PlayHistoryModel.duration_watched), 0).label("duration"),
        )
        .where(*base_filter)
        .group_by(day_expr)
        .order_by(day_expr)
    )
    daily_trend = [
        {
            "date": r.day if r.day else None,
            "play_count": r.play_count,
            "duration": int(r.duration),
        }
        for r in (await session.execute(daily_stmt)).all()
    ]

    # ===== AI 洞察文本（规则生成） =====
    insights = _generate_insights(
        play_count=play_count,
        total_duration=total_duration,
        unique_movies=unique_movies,
        completed_count=completed_count,
        avg_progress=avg_progress,
        top_actors=top_actors,
        top_tags=top_tags,
        hour_dist=hour_dist,
        days=days,
    )

    return {
        "period_days": days,
        "since": since.isoformat(),
        "summary": {
            "play_count": play_count,
            "total_duration_seconds": total_duration,
            "total_duration_human": _humanize_duration(total_duration),
            "unique_movies": unique_movies,
            "completed_count": completed_count,
            "completion_rate": round(completed_count / play_count, 2) if play_count else 0,
            "avg_progress": round(avg_progress, 2),
        },
        "top_actors": top_actors,
        "top_tags": top_tags,
        "top_series": top_series,
        "top_studios": top_studios,
        "time_distribution": {
            "by_hour": hour_dist,
            "by_weekday": weekday_dist,
        },
        "rating_distribution": rating_dist,
        "daily_trend": daily_trend,
        "insights": insights,
    }


async def _time_distribution(
    session,
    base_filter,
    field,
    keys_range,
) -> dict:
    """通用时间分布查询"""
    PlayHistoryModel = get_instance_of_playhistory(session)
    stmt = (
        select(field.label("k"), func.count().label("cnt"))
        .where(*base_filter)
        .group_by(field)
    )
    rows = (await session.execute(stmt)).all()
    result = {int(r.k) if r.k is not None else -1: r.cnt for r in rows}
    return {str(k): result.get(k, 0) for k in keys_range}


def get_instance_of_playhistory(session):
    """获取 session 对应的 PlayHistory 模型（从 session bind 推断）"""
    # 简化：返回 session 绑定的模型
    # 实际从 model registry 查找
    from app.utils.module_helper import MODULE_MODELS
    import importlib
    for module_name in MODULE_MODELS:
        try:
            mod_path, _, _ = MODULE_MODELS[module_name]
            mod = importlib.import_module(mod_path)
            if hasattr(mod, "PlayHistory"):
                return getattr(mod, "PlayHistory")
        except Exception:
            continue
    return None


def _humanize_duration(seconds: int) -> str:
    """时长人性化"""
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours = minutes // 60
    remain_minutes = minutes % 60
    if hours < 24:
        return f"{hours} 小时 {remain_minutes} 分钟"
    days = hours // 24
    remain_hours = hours % 24
    return f"{days} 天 {remain_hours} 小时"


def _generate_insights(
    play_count: int,
    total_duration: int,
    unique_movies: int,
    completed_count: int,
    avg_progress: float,
    top_actors: list,
    top_tags: list,
    hour_dist: dict,
    days: int,
) -> list[str]:
    """基于规则生成洞察文本"""
    insights: list[str] = []

    if play_count == 0:
        insights.append(f"最近 {days} 天没有观影记录，开始享受你的影片库吧。")
        return insights

    # 总览
    insights.append(
        f"最近 {days} 天你共观看了 {play_count} 次，"
        f"涉及 {unique_movies} 部不同影片，"
        f"总时长 {_humanize_duration(total_duration)}。"
    )

    # 完成率
    if play_count > 0:
        rate = completed_count / play_count
        if rate >= 0.7:
            insights.append(f"完成率 {rate*100:.0f}%，你倾向于把影片看完。")
        elif rate >= 0.3:
            insights.append(f"完成率 {rate*100:.0f}%，你看完了一部分影片，其余可能只是浏览。")
        else:
            insights.append(f"完成率 {rate*100:.0f}%，你更像在快速浏览而非完整观看。")

    # 偏好演员
    if top_actors:
        top3 = top_actors[:3]
        names = "、".join(a["name"] for a in top3)
        insights.append(f"你最喜欢的演员是 {names}。")

    # 偏好标签
    if top_tags:
        user_tags = [t for t in top_tags if t.get("is_user")]
        if user_tags:
            names = "、".join(t["name"] for t in user_tags[:5])
            insights.append(f"你添加的用户标签中，最常匹配的是：{names}。")
        scraped_tags = [t for t in top_tags if not t.get("is_user")]
        if scraped_tags:
            names = "、".join(t["name"] for t in scraped_tags[:5])
            insights.append(f"抓取标签中你常看的是：{names}。")

    # 观看时段
    if hour_dist:
        try:
            max_hour = max(hour_dist.items(), key=lambda x: x[1] if isinstance(x[1], int) else 0)
            hour = int(max_hour[0])
            if 0 <= hour < 6:
                period = "深夜"
            elif 6 <= hour < 12:
                period = "上午"
            elif 12 <= hour < 18:
                period = "下午"
            else:
                period = "晚上"
            insights.append(f"你最常在 {period}（{hour} 点前后）观看影片。")
        except Exception:
            pass

    # 平均进度
    if avg_progress < 0.3:
        insights.append("平均观看进度较低，你似乎更注重浏览筛选而非完整观看。")
    elif avg_progress > 0.8:
        insights.append("平均观看进度很高，你倾向于沉浸式观影。")

    return insights
