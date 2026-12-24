"""
统一播放器 API 路由

整合：
- 缩略图进度条（精灵图 + VTT）
- GIF 动图生成
- 章节标记管理
- 字幕匹配

挂载在 /api/v1/player，所有端点都需要影片 ID。
"""
import logging
import os
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.module_helper import get_module_model, get_module_session, MODULE_MODELS
from app.services import ffmpeg_thumbnail, gif_generator, chapter_marker, subtitle_matcher
from app.services import subtitle_online
from app.utils.bin_tools import get_ffprobe_path

logger = logging.getLogger(__name__)
router = APIRouter()


def _resolve_module(module: str) -> str:
    """解析模块名，无效时回退到 jav"""
    return module if module in MODULE_MODELS else "jav"


# ===== 共用工具 =====

async def _get_movie(module: str, movie_id: int):
    module = _resolve_module(module)
    MovieModel = get_module_model(module, "movie")
    session = await get_module_session(module)
    movie = await session.get(MovieModel, movie_id)
    if not movie:
        raise HTTPException(status_code=404, detail="影片不存在")
    return movie


# ===== 缩略图进度条 =====

@router.get("/{movie_id}/thumbnail-sprite")
async def get_thumbnail_sprite_meta(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取缩略图进度条元数据"""
    _ = await _get_movie(module, movie_id)
    meta = ffmpeg_thumbnail.get_thumbnail_sprite(movie_id)
    if not meta:
        raise HTTPException(status_code=404, detail="未生成缩略图进度条")
    return meta


@router.post("/{movie_id}/thumbnail-sprite/generate")
async def generate_thumbnail_sprite(
    movie_id: int,
    interval: int = Query(30, ge=5, le=300),
    thumb_width: int = Query(160, ge=80, le=400),
    thumb_height: int = Query(90, ge=45, le=300),
    cols: int = Query(10, ge=2, le=20),
    force: bool = Query(False),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """生成或刷新缩略图进度条"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    result = ffmpeg_thumbnail.generate_thumbnail_sprite(
        movie_id, movie.file_path,
        interval=interval, thumb_width=thumb_width, thumb_height=thumb_height,
        cols=cols, force=force,
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@router.get("/{movie_id}/thumbnail-sprite/{filename}")
async def serve_thumbnail_sprite_file(
    movie_id: int,
    filename: str,
):
    """提供精灵图 / VTT 文件"""
    if filename not in ("sprite.jpg", "sprite.vtt"):
        raise HTTPException(status_code=404, detail="文件不存在")
    path = ffmpeg_thumbnail.get_sprite_file_path(movie_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="文件不存在")
    media_type = "image/jpeg" if filename.endswith(".jpg") else "text/vtt"
    return FileResponse(str(path), media_type=media_type)


# ===== GIF 生成 =====

class GifRequest(BaseModel):
    start: float = Field(0.0, ge=0, description="起始时间（秒）")
    duration: float = Field(3.0, ge=0.5, le=30, description="GIF 时长（秒）")
    width: int = Field(480, ge=120, le=800, description="输出宽度")
    fps: int = Field(12, ge=2, le=30, description="帧率")


@router.get("/{movie_id}/gifs")
async def list_gifs(movie_id: int):
    """列出影片所有 GIF"""
    return {"items": gif_generator.list_gifs(movie_id)}


@router.post("/{movie_id}/gifs/generate")
async def generate_gif(
    movie_id: int,
    req: GifRequest,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """生成 GIF"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    result = gif_generator.generate_gif(
        movie_id, movie.file_path,
        start=req.start, duration=req.duration,
        width=req.width, fps=req.fps,
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@router.get("/{movie_id}/gifs/{filename}")
async def serve_gif_file(movie_id: int, filename: str):
    """提供 GIF 文件"""
    path = gif_generator.get_gif_file_path(movie_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="GIF 不存在")
    return FileResponse(str(path), media_type="image/gif")


@router.delete("/{movie_id}/gifs/{filename}")
async def delete_gif(movie_id: int, filename: str):
    """删除 GIF"""
    if gif_generator.delete_gif(movie_id, filename):
        return {"ok": True}
    raise HTTPException(status_code=404, detail="GIF 不存在")


# ===== 章节标记 =====

class ChapterCreate(BaseModel):
    start: float = Field(..., ge=0, description="起始时间（秒）")
    title: Optional[str] = Field(None, description="章节标题")


class ChapterUpdate(BaseModel):
    start: Optional[float] = Field(None, ge=0)
    title: Optional[str] = None


@router.get("/{movie_id}/chapters")
async def list_chapters(movie_id: int):
    """列出所有章节"""
    return {"items": chapter_marker.load_chapters(movie_id)}


@router.post("/{movie_id}/chapters")
async def add_chapter(
    movie_id: int,
    req: ChapterCreate,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """添加章节"""
    movie = await _get_movie(module, movie_id)
    duration = None
    if movie.duration:
        duration = float(movie.duration)
    chapter = chapter_marker.add_chapter(
        movie_id, req.start, title=req.title, source="manual", duration=duration
    )
    return chapter


@router.put("/{movie_id}/chapters/{chapter_id}")
async def update_chapter(
    movie_id: int,
    chapter_id: str,
    req: ChapterUpdate,
):
    """更新章节"""
    updates = req.model_dump(exclude_none=True)
    result = chapter_marker.update_chapter(movie_id, chapter_id, updates)
    if not result:
        raise HTTPException(status_code=404, detail="章节不存在")
    return result


@router.delete("/{movie_id}/chapters/{chapter_id}")
async def delete_chapter(movie_id: int, chapter_id: str):
    """删除章节"""
    if chapter_marker.delete_chapter(movie_id, chapter_id):
        return {"ok": True}
    raise HTTPException(status_code=404, detail="章节不存在")


@router.post("/{movie_id}/chapters/auto-detect")
async def auto_detect_chapters(
    movie_id: int,
    threshold: float = Query(0.4, ge=0.05, le=1.0),
    min_duration: float = Query(10.0, ge=2.0, le=120.0),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """自动检测章节（基于场景变化）"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    result = chapter_marker.auto_detect_chapters(
        movie_id, movie.file_path,
        threshold=threshold, min_duration=min_duration,
    )
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@router.post("/{movie_id}/chapters/generate-thumbnails")
async def generate_chapter_thumbnails(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """为所有章节生成缩略图"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    result = chapter_marker.generate_chapter_thumbnails(movie_id, movie.file_path)
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@router.get("/{movie_id}/chapters/thumbnails/{filename}")
async def serve_chapter_thumbnail(movie_id: int, filename: str):
    """提供章节缩略图"""
    path = chapter_marker.get_chapter_thumbnail_path(movie_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="缩略图不存在")
    return FileResponse(str(path), media_type="image/jpeg")


# ===== 字幕 =====

#: 各字幕扩展名的 MIME 映射
_SUBTITLE_MEDIA_TYPES = {
    ".srt": "application/x-subrip",
    ".ass": "text/plain",
    ".ssa": "text/plain",
    ".vtt": "text/vtt",
    ".sub": "text/plain",
    ".smi": "text/plain",
    ".lrc": "text/plain",
}


@router.get("/{movie_id}/subtitles")
async def list_subtitles(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub/anime"),
):
    """列出所有可用字幕（内嵌 + 外挂）"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    result = subtitle_matcher.list_all_subtitles(movie_id, movie.file_path)
    return result


@router.get("/{movie_id}/subtitles/file")
async def serve_subtitle_file(
    movie_id: int,
    path: str = Query(..., description="字幕文件绝对路径"),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub/anime"),
):
    """
    提供字幕文件内容。

    关键：非 UTF-8 字幕（GBK/Big5 等）在此**转码为 UTF-8** 后再下发。
    直接 FileResponse 原始字节时浏览器一律按 UTF-8 解码，中文字幕会整片乱码。
    """
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")

    # 安全检查：字幕必须在该影片的可用列表中（防止任意文件读取）
    available = subtitle_matcher.find_local_subtitles(movie.file_path)
    target_path = Path(path).resolve()
    matched = next(
        (s for s in available if Path(s["path"]).resolve() == target_path),
        None,
    )
    if matched is None:
        raise HTTPException(status_code=404, detail="字幕文件不在可用列表中")
    if not target_path.is_file():
        raise HTTPException(status_code=404, detail="字幕文件不存在")

    ext = target_path.suffix.lower()
    media_type = _SUBTITLE_MEDIA_TYPES.get(ext, "application/octet-stream")

    # 转码为 UTF-8（已经是 UTF-8/UTF-8-SIG 的原样返回，仅统一去掉 BOM）
    try:
        text, source_enc = subtitle_matcher.read_subtitle_text(target_path)
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"字幕读取失败: {e}")

    headers = {
        # 明确 charset，防止浏览器/播放器猜错编码
        "Content-Type": f"{media_type}; charset=utf-8",
        # 原文件名供前端按名展示（RFC 5987 编码，兼容中文文件名）
        "X-Subtitle-Filename": quote(target_path.name),
        "X-Subtitle-Source-Encoding": source_enc,
    }
    return Response(content=text.encode("utf-8"), media_type=media_type, headers=headers)


@router.get("/{movie_id}/subtitles/quality")
async def check_subtitle_quality(
    movie_id: int,
    path: str | None = Query(None, description="字幕绝对路径；不传则检查该片全部外挂字幕"),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub/anime"),
    record: bool = Query(True, description="是否把结果写入 data/subtitle_quality.json 登记"),
):
    """外挂字幕质检（只读分析，不改文件、不拦截播放）。

    对比末条字幕时间与视频真实时长，识别「字幕是另一个版本」这类
    播放器不会报错、但看到后半段才发现对不上的静默错误；同时给出
    条数/时间轴/乱码/空文本的 0-100 质量分。

    安全检查与 ``/subtitles/file`` 一致：只允许检查该影片可用列表里的字幕。
    """
    from app.services import subtitle_quality

    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")

    available = subtitle_matcher.find_local_subtitles(movie.file_path)
    if path:
        target = Path(path).resolve()
        available = [
            s for s in available if Path(s["path"]).resolve() == target
        ]
        if not available:
            raise HTTPException(status_code=404, detail="字幕文件不在可用列表中")

    duration_s, duration_source = subtitle_quality.probe_video_duration(
        movie.file_path, getattr(movie, "duration", None),
    )

    items = []
    for sub in available:
        report = subtitle_quality.check_subtitle_file(
            sub["path"], duration_s, record=record,
        )
        report["language"] = sub.get("language")
        report["source"] = sub.get("source")
        items.append(report)

    return {
        "movie_id": movie_id,
        "video_duration_s": duration_s,
        "duration_source": duration_source,
        "checked": len(items),
        "items": items,
        "registry_path": str(subtitle_quality.registry_path()),
    }


# ===== 在线字幕（SubtitleCat，移植自 peach） =====

class OnlineSubtitleSearch(BaseModel):
    """在线字幕搜索请求体（也支持 query 直接传）"""
    q: str = Field(..., description="番号或关键字，如 SSIS-001")
    offset: int = Field(0, ge=0, description="分页偏移，步长 6")


@router.get("/{movie_id}/subtitles/online/search")
async def online_subtitle_search(
    movie_id: int,
    q: str | None = Query(None, description="番号或关键字；缺省时取影片 code"),
    offset: int = Query(0, ge=0, description="分页偏移，步长 6"),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub/anime"),
):
    """按番号/关键字搜索 SubtitleCat 在线中文字幕。"""
    if not q:
        movie = await _get_movie(module, movie_id)
        q = getattr(movie, "code", None)
    if not q:
        raise HTTPException(status_code=400, detail="缺少搜索词且影片无番号")
    try:
        return await subtitle_online.search(q, offset=offset)
    except subtitle_online.SubtitleSearchError as e:
        raise HTTPException(status_code=502, detail=str(e))


@router.get("/{movie_id}/subtitles/online/files")
async def online_subtitle_files(
    movie_id: int,
    id: str = Query(..., description="搜索返回的字幕条目 id"),
    module: str = Query("jav", description="模块名"),
):
    """列出某个在线字幕条目的可用语言文件。"""
    try:
        return await subtitle_online.files(id)
    except subtitle_online.SubtitleSearchError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{movie_id}/subtitles/online/load")
async def online_subtitle_load(
    movie_id: int,
    id: str = Query(..., description="字幕条目 id"),
    index: int = Query(0, ge=0, description="文件下标（0=简中，1=繁中）"),
    module: str = Query("jav", description="模块名"),
):
    """下载并转码某个在线字幕文件为 WebVTT 文本返回。"""
    try:
        text, encoding, filename = await subtitle_online.load(id, index)
    except subtitle_online.SubtitleSearchError as e:
        raise HTTPException(status_code=400, detail=str(e))
    headers = {
        "Content-Type": "text/vtt; charset=utf-8",
        "X-Subtitle-Filename": quote(filename),
        "X-Subtitle-Source-Encoding": encoding,
    }
    return Response(content=text.encode("utf-8"), media_type="text/vtt", headers=headers)


# ===== 播放器配置 =====

@router.get("/{movie_id}/config")
async def get_player_config(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """获取影片的播放器配置（一次性返回所有元数据，减少前端请求次数）"""
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")

    # 缩略图进度条
    sprite = ffmpeg_thumbnail.get_thumbnail_sprite(movie_id)

    # 章节
    chapters = chapter_marker.load_chapters(movie_id)

    # 字幕
    subtitles = subtitle_matcher.list_all_subtitles(movie_id, movie.file_path)

    # GIF 列表
    gifs = gif_generator.list_gifs(movie_id)

    # 视频流 URL
    play_url = f"/api/v1/movies/{movie_id}/play/file"

    # 音轨列表（v3.5 新增，支持音轨切换）
    audio_tracks = get_audio_tracks_info(movie.file_path)

    return {
        "movie_id": movie_id,
        "play_url": play_url,
        "play_url_external": f"/api/v1/movies/{movie_id}/play/external",
        "hls_master_url": f"/api/v1/movies/{movie_id}/hls/master.m3u8",
        "thumbnail_sprite": sprite,
        "chapters": chapters,
        "subtitles": subtitles,
        "gifs": gifs,
        "audio_tracks": audio_tracks,
        "duration": movie.duration,
        # 跨机路径对照：远端路径 → 本机路径（openaver 0.17.7）
        "file_path": _map_if_needed(movie.file_path),
    }


def _map_if_needed(path: str) -> str:
    try:
        from app.services import path_map

        return path_map.map_to_local(path)
    except Exception:  # noqa: BLE001
        return path


# ===== 音轨切换（v3.5 新增） =====

def get_audio_tracks_info(file_path: str) -> list[dict]:
    """
    使用 ffprobe 获取视频文件的所有音轨信息

    返回:
        [
            {
                "index": 1,
                "codec": "aac",
                "channels": 2,
                "channel_layout": "stereo",
                "language": "jpn",
                "title": "日语",
                "default": True,
                "bitrate": 128000,
                "sample_rate": 48000,
                "label": "音轨 1 (日语)",
            },
            ...
        ]
    """
    import json
    import subprocess

    ffprobe = get_ffprobe_path()
    if not ffprobe or not os.path.isfile(ffprobe):
        return []

    try:
        cmd = [
            ffprobe, "-v", "quiet",
            "-print_format", "json",
            "-show_streams",
            "-select_streams", "a",
            file_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15,
                                encoding="utf-8", errors="replace")
        if result.returncode != 0:
            return []
        info = json.loads(result.stdout)
    except Exception:
        return []

    tracks = []
    for idx, stream in enumerate(info.get("streams", [])):
        tags = stream.get("tags", {}) or {}
        language = tags.get("language", "und") or "und"
        title = tags.get("title", "") or ""
        codec = stream.get("codec_name", "unknown")
        channels = stream.get("channels", 0)
        channel_layout = stream.get("channel_layout", "")
        sample_rate = int(stream.get("sample_rate", 0) or 0)
        bitrate = int(stream.get("bit_rate", 0) or 0) or None
        is_default = stream.get("disposition", {}).get("default", 0) == 1

        lang_map = {
            "jpn": "日语", "chi": "中文", "eng": "英语",
            "kor": "韩语", "fra": "法语", "deu": "德语",
            "spa": "西班牙语", "ita": "意大利语", "und": "未知",
        }
        lang_label = lang_map.get(language, language)
        title_part = f" - {title}" if title else ""
        label = f"音轨 {idx + 1} ({lang_label}{title_part})"

        tracks.append({
            "index": idx,
            "stream_index": stream.get("index", idx),
            "codec": codec,
            "channels": channels,
            "channel_layout": channel_layout,
            "language": language,
            "title": title,
            "default": is_default,
            "bitrate": bitrate,
            "sample_rate": sample_rate,
            "label": label,
        })

    return tracks


@router.get("/{movie_id}/audio-tracks")
async def list_audio_tracks(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """
    列出影片所有音轨（v3.5 新增）

    返回音轨列表，前端通过 HLS audioTrack 或 video.audioTracks API 切换。
    - 直接播放（MP4）：浏览器需支持 HTMLAudioTrack API（Chrome/Edge 支持，Firefox 有限）
    - HLS 播放：通过 hls.js 的 audioTrack 切换（推荐）
    """
    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    tracks = get_audio_tracks_info(movie.file_path)
    return {"movie_id": movie_id, "items": tracks, "count": len(tracks)}


@router.post("/{movie_id}/audio-tracks/{track_index}/switch")
async def switch_audio_track(
    movie_id: int,
    track_index: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """
    记录音轨切换偏好（v3.5 新增）

    实际切换由前端完成：
    - HLS：hls.audioTrack = track_index
    - 直接播放：video.audioTracks[track_index].enabled = true

    后端仅记录用户偏好（可选，持久化到 Movie 元数据）。
    """
    movie = await _get_movie(module, movie_id)
    tracks = get_audio_tracks_info(movie.file_path) if movie.file_path else []
    if track_index < 0 or track_index >= len(tracks):
        raise HTTPException(status_code=400, detail=f"音轨索引越界（0-{len(tracks) - 1}）")
    track = tracks[track_index]
    return {
        "movie_id": movie_id,
        "track_index": track_index,
        "track": track,
        "hint": "前端请通过 hls.audioTrack 或 video.audioTracks[track_index].enabled 切换",
    }


# ===== 网页播放兼容层（avm v1.13.1 移植）=====

def _stream_file_with_range(
    request: Request, file_path: Path, *, media_type: str, force_inline: bool = False
):
    """带 Range 支持的文件流式输出（复用 movies.play_video_file 的逻辑）。"""
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")

    file_size = file_path.stat().st_size
    range_header = request.headers.get("range") or request.headers.get("Range")
    range_start, range_end = 0, file_size - 1
    status_code = 200
    content_range = None

    if range_header:
        try:
            units, _, spec = range_header.partition("=")
            if units.strip() == "bytes" and spec:
                start_str, _, end_str = spec.partition("-")
                if start_str == "":
                    suffix = int(end_str) if end_str else 0
                    range_start = max(0, file_size - suffix)
                else:
                    range_start = int(start_str)
                    range_end = int(end_str) if end_str else file_size - 1
                    range_end = min(range_end, file_size - 1)
                if range_start > range_end or range_start >= file_size:
                    raise HTTPException(status_code=416, detail="Range Not Satisfiable")
                status_code = 206
                content_range = f"bytes {range_start}-{range_end}/{file_size}"
        except HTTPException:
            raise
        except Exception:
            range_start, range_end, status_code = 0, file_size - 1, 200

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

    return StreamingResponse(iter_range(), status_code=status_code,
                             media_type=media_type, headers=headers)


@router.get("/{movie_id}/remux-info")
async def get_remux_info(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """分析影片是否可在网页直接播放，并给出兼容层入口。

    Returns:
        {
          "movie_id": ...,
          "mode": "native"|"remux"|"system",
          "playable": bool,
          "reason": null|"hevc"|"10bit"|"video_codec"|"audio_codec"|...,
          "native_url": "/api/v1/movies/{id}/play/file",
          "remux_url": "/api/v1/player/{id}/remux-file?force=1" (仅 remux/system 时),
          "system_play_url": "/api/v1/movies/{id}/play/external" (仅 system 时),
          "video_codec"/"audio_codec"/"bit_depth": ...
        }
    """
    from app.services import remux

    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")

    src = Path(movie.file_path)
    if not src.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    if not remux.find_ffmpeg():
        # 没有 ffmpeg：只能判定，无法转封装；HEVC/10bit 直接系统播放器
        streams = remux.probe_streams(str(src)) if remux.find_ffprobe() else None
        analysis = remux.analyze_playability(streams)
        analysis["playable"] = analysis["mode"] == "native"
    else:
        streams = remux.probe_streams(str(src))
        analysis = remux.analyze_playability(streams)

    info = {
        "movie_id": movie_id,
        "mode": analysis["mode"],
        "playable": analysis["playable"],
        "reason": analysis["reason"],
        "video_codec": analysis["video_codec"],
        "audio_codec": analysis["audio_codec"],
        "bit_depth": analysis["bit_depth"],
        "native_url": f"/api/v1/movies/{movie_id}/play/file",
    }
    if analysis["mode"] in ("remux", "system"):
        info["remux_url"] = f"/api/v1/player/{movie_id}/remux-file?force=1"
    if analysis["mode"] == "system":
        info["system_play_url"] = f"/api/v1/movies/{movie_id}/play/external"
        info["message"] = "该影片编码（HEVC/10bit）浏览器无法直接播放，请用系统播放器"
    return info


@router.get("/{movie_id}/remux-file")
async def serve_remux_file(
    movie_id: int,
    request: Request,
    force: bool = Query(False, description="强制转封装（即便原生可播）"),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """输出浏览器可播放的视频文件。

    - 原生可播且未 force → 直接流式输出原文件（原封装）。
    - 需要转封装 → 输出 data/remux 下的 MP4。
    - HEVC/10bit 且未 force → 返回 415 + JSON，提示用系统播放器。
    - 转封装仍失败 → 降级 415 + JSON。
    """
    from app.services import remux

    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")

    if not remux.find_ffmpeg():
        raise HTTPException(status_code=503, detail="未安装 ffmpeg，无法转封装；请用系统播放器")

    try:
        result = remux.request_remux(movie.file_path, force=force)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))

    if result["mode"] == "system":
        # HEVC/10bit：浏览器放不了，交给系统播放器
        return JSONResponse(
            status_code=415,
            content={
                "mode": "system",
                "reason": result["reason"],
                "message": "该影片编码浏览器无法播放，请用系统播放器打开",
                "system_play_url": f"/api/v1/movies/{movie_id}/play/external",
            },
        )

    out = Path(result["path"])
    media_type = "video/mp4" if out.suffix.lower() == ".mp4" else "video/x-matroska"
    return _stream_file_with_range(request, out, media_type=media_type)


# ===== 多段片 / 虚拟 MP4（2026-12-22 D6/D7） =====

@router.get("/{movie_id}/multipart-info")
async def get_multipart_info(
    movie_id: int,
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """识别当前影片是否属于分集组，并给出虚拟 MP4 连播入口。

    成组条件：同目录、去分集标记后 stem 相同、至少两段且段号唯一。
    无标记文件、重复段号（同一片多容器）都不会误并。
    """
    from app.services import multipart_video

    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    src = Path(movie.file_path)
    if not src.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    parts = multipart_video.discover_group(src)
    info = {
        "movie_id": movie_id,
        "is_multipart": len(parts) > 1,
        "part_count": len(parts),
        "parts": [
            {"name": p.name, "part": multipart_video.part_info(p)[1]}
            for p in parts
        ],
    }
    if len(parts) > 1:
        info["virtual_url"] = (
            f"/api/v1/player/{movie_id}/virtual-file?module={quote(module)}"
        )
    return info


@router.get("/{movie_id}/virtual-file")
async def serve_virtual_file(
    movie_id: int,
    request: Request,
    force: bool = Query(False, description="强制重新拼接（忽略缓存）"),
    module: str = Query("jav", description="模块名: jav/fc2/uncensored/chinese/western/pornhub"),
):
    """把分集组拼成单个虚拟 MP4 后流式输出（原文件不改动）。"""
    from app.services import multipart_video

    movie = await _get_movie(module, movie_id)
    if not movie.file_path:
        raise HTTPException(status_code=400, detail="影片无关联文件")
    src = Path(movie.file_path)
    if not src.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")

    parts = multipart_video.discover_group(src)
    if len(parts) < 2:
        raise HTTPException(status_code=400, detail="当前影片不属于分集组")

    try:
        result = multipart_video.request_virtual_remux(parts, force=force)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if result["mode"] == "error":
        return JSONResponse(
            status_code=415,
            content={
                "mode": "error",
                "message": "分集拼接失败，请用系统播放器打开原文件",
                "reason": result["reason"],
            },
        )
    return _stream_file_with_range(request, Path(result["path"]), media_type="video/mp4")
