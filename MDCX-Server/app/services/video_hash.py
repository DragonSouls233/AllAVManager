"""视频感知哈希去重 — 移植自 videohash + PSP。

用于 PornHub / 欧美等非番号视频的去重：
1. 通过 ffmpeg 提取视频帧
2. 生成拼贴图 → 计算 DWT 小波哈希 (imagehash.whash)
3. 汉明距离比较 → 判断是否重复

轻量版：不依赖 videohash 的完整框架，只保留核心哈希计算 + 比较逻辑。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


try:
    import imagehash
    _HASH_OK = True
except ImportError:
    _HASH_OK = False
    logger.warning("imagehash not installed; legacy whash disabled")

try:
    from PIL import Image
    _PIL_OK = True
except ImportError:
    _PIL_OK = False
    logger.warning("Pillow not installed; video hash disabled")


def _ffmpeg_path() -> Optional[str]:
    """找到 ffmpeg 路径。"""
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    if shutil.which("ffmpeg.exe"):
        return "ffmpeg.exe"
    for candidate in (
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


async def extract_frames(
    video_path: str,
    output_dir: str,
    frame_interval: float = 1.0,
    max_frames: int = 60,
) -> list[str]:
    """用 ffmpeg 从视频中提取帧。

    Args:
        video_path: 视频文件路径
        output_dir: 帧图片输出目录
        frame_interval: 每秒提取帧数 (1=每秒1帧, 0.2=每5秒1帧)
        max_frames: 最多提取帧数

    Returns:
        frame_paths: 帧图片路径列表
    """
    ffmpeg = _ffmpeg_path()
    if not ffmpeg:
        logger.warning("ffmpeg not found; cannot extract frames")
        return []

    os.makedirs(output_dir, exist_ok=True)
    output_pattern = os.path.join(output_dir, "frame_%06d.jpg")

    cmd = [
        ffmpeg,
        "-hide_banner", "-loglevel", "error",
        "-i", video_path,
        "-vf", f"fps={frame_interval}",
        "-frames:v", str(max_frames),
        "-q:v", "5",
        "-y",
        output_pattern,
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=300)
    except (asyncio.TimeoutError, FileNotFoundError, PermissionError) as e:
        logger.warning("ffmpeg frame extraction failed: %s", e)
        return []

    frames = sorted(Path(output_dir).glob("frame_*.jpg"))
    return [str(f) for f in frames]


async def _make_collage(frame_paths: list[str], output_path: str) -> Optional[str]:
    """将多帧图片拼接为拼贴图 (用于哈希计算)。"""
    if not frame_paths or not _HASH_OK:
        return None

    images = []
    for fp in frame_paths:
        try:
            im = Image.open(fp)
            im.thumbnail((256, 256))
            images.append(im)
        except Exception:
            continue

    if not images:
        return None

    # 拼接成网格
    cols = min(8, len(images))
    rows = (len(images) + cols - 1) // cols
    thumb_w, thumb_h = images[0].size
    collage = Image.new("RGB", (cols * thumb_w, rows * thumb_h))

    for idx, im in enumerate(images):
        x = (idx % cols) * thumb_w
        y = (idx // cols) * thumb_h
        collage.paste(im, (x, y))

    collage.save(output_path, "JPEG", quality=85)
    return output_path


async def compute_video_hash(video_path: str) -> Optional[str]:
    """计算视频的感知哈希值。

    流程：
    1. ffmpeg 提取关键帧
    2. 拼接为拼贴图
    3. imagehash.whash (DWT 小波哈希) → 64-bit 哈希字符串

    Returns:
        hash_str: 如 "0b101010..." 的哈希字符串，或 None
    """
    if not _HASH_OK:
        logger.warning("imagehash not available")
        return None

    tmp_dir = tempfile.mkdtemp(prefix="videohash_")
    try:
        frames = await extract_frames(video_path, tmp_dir, frame_interval=0.5, max_frames=40)
        if not frames:
            return None

        collage_path = os.path.join(tmp_dir, "collage.jpg")
        result = await _make_collage(frames, collage_path)
        if not result:
            return None

        img = Image.open(collage_path)
        h = imagehash.whash(img)
        return str(h)
    except Exception as e:
        logger.warning("compute_video_hash failed for %s: %s", video_path, e)
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def hamming_distance(hash1: str, hash2: str) -> int:
    """计算两个哈希字符串的汉明距离。"""
    try:
        h1 = imagehash.hex_to_hash(hash1) if isinstance(hash1, str) else hash1
        h2 = imagehash.hex_to_hash(hash2) if isinstance(hash2, str) else hash2
        return h1 - h2
    except Exception:
        return 999


def is_similar(hash1: str, hash2: str, threshold: int = 10) -> bool:
    """判断两个视频哈希是否相似（汉明距离 ≤ threshold）。"""
    return hamming_distance(hash1, hash2) <= threshold


class VideoHashDB:
    """视频哈希数据库 — 管理已处理视频的哈希值。

    用于 PornHub/欧美的增量去重：新下载的视频先比对哈希库，
    避免重复下载相同内容。
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.path.join(
            os.path.dirname(__file__), "..", "data", "video_hashes.txt"
        )
        self._hashes: dict[str, str] = {}  # video_path -> hash
        self._load()

    def _load(self):
        if os.path.exists(self.db_path):
            with open(self.db_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "|" in line:
                        path, h = line.split("|", 1)
                        self._hashes[path] = h

    def _save(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        with open(self.db_path, "w", encoding="utf-8") as f:
            for path, h in self._hashes.items():
                f.write(f"{path}|{h}\n")

    def add(self, video_path: str, hash_value: str):
        self._hashes[video_path] = hash_value
        self._save()

    def find_similar(self, hash_value: str, threshold: int = 10) -> list[str]:
        """在库中查找相似的视频。"""
        results = []
        for path, h in self._hashes.items():
            if is_similar(hash_value, h, threshold):
                results.append(path)
        return results

    @property
    def count(self) -> int:
        return len(self._hashes)


# ===========================================================================
# ThePornDB pHash（2026-12-22，来自 ref43 `1caab71`）
# 与 ThePornDB/namer 的 PHASH 方案对齐：25 帧(5x5)拼图 → 64x64 灰度 DCT-II
# → 左上 8x8 与中位数比较 → 64bit 十六进制指纹。纯 NumPy/Pillow，无新增依赖。
# ===========================================================================

_PGRID_COLUMNS = 5
_PGRID_ROWS = 5
_PFRAME_COUNT = _PGRID_COLUMNS * _PGRID_ROWS
_PFRAME_WIDTH = 160
_PHASH_SIZE = 8
_PHASH_IMAGE_SIZE = 64
_COS_CACHE: dict[int, object] = {}


def _phash_cos_matrix(size: int):
    """DCT-II 余弦矩阵（按行展开），整体尺度不影响与中位数的大小比较。"""
    cached = _COS_CACHE.get(size)
    if cached is not None:
        return cached
    k = __import__("numpy").arange(size)[:, None]
    n = __import__("numpy").arange(size)[None, :]
    matrix = __import__("numpy").cos(__import__("numpy").pi * (2 * n + 1) * k / (2 * size))
    _COS_CACHE[size] = matrix
    return matrix


def image_phash(image) -> str:
    """按 namer / imagehash.phash 参数计算单张图片的 64bit pHash。"""
    import numpy as np

    grayscale = (
        image.convert("RGB")
        .resize((_PHASH_IMAGE_SIZE, _PHASH_IMAGE_SIZE), Image.Resampling.BILINEAR)
        .convert("L")
    )
    pixels = np.asarray(grayscale, dtype=np.float64)
    matrix = _phash_cos_matrix(_PHASH_IMAGE_SIZE)
    dct = matrix @ pixels @ matrix.T
    low_freq = dct[:_PHASH_SIZE, :_PHASH_SIZE]
    median = float(np.median(low_freq))
    bits = (low_freq > median).flatten()
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    return f"{value:016x}"


def phash_hamming_distance(left: str, right: str) -> int:
    """计算两个十六进制 pHash 的汉明距离；格式异常返回 64。"""
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except (TypeError, ValueError):
        return 64


async def compute_video_phash(video_path: str) -> tuple[str, int] | None:
    """计算视频的 (phash_hex, duration_seconds)；不可用时返回 None。

    用 ffmpeg 提取 5x5 网格的 25 帧（按 fps 采样，覆盖全片），拼图后计算 pHash。
    时长通过 ffprobe 获取（若可用），否则返回 0。
    注：pHash 只用 numpy/Pillow，不依赖 imagehash，故不受 _HASH_OK 门控。
    """
    if not _PIL_OK:
        return None
    tmp_dir = tempfile.mkdtemp(prefix="videophash_")
    try:
        # 采样 25 帧：fps=0.5 最多取 25 帧（约覆盖前 50s）；对短视频足够，
        # 对长视频也在全片不同位置取样，避免只取片头。
        frames = await extract_frames(video_path, tmp_dir, frame_interval=0.5, max_frames=_PFRAME_COUNT)
        if len(frames) < _PFRAME_COUNT:
            return None
        images = []
        for fp in frames:
            im = Image.open(fp).convert("RGB")
            target_h = max(2, int(round(im.height * _PFRAME_WIDTH / im.width / 2)) * 2)
            images.append(im.resize((_PFRAME_WIDTH, target_h), Image.Resampling.BICUBIC))
        cell_w = max(im.width for im in images)
        cell_h = max(im.height for im in images)
        sheet = Image.new("RGB", (cell_w * _PGRID_COLUMNS, cell_h * _PGRID_ROWS))
        for idx, im in enumerate(images):
            row, col = divmod(idx, _PGRID_COLUMNS)
            sheet.paste(im, (col * cell_w, row * cell_h))
        phash = image_phash(sheet)
        # 时长：ffprobe（可选），失败返回 0 表示"未知"，上层按未知处理
        duration = 0
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            try:
                proc = await asyncio.create_subprocess_exec(
                    ffprobe, "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", video_path,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
                duration = int(float(out.decode().strip() or 0))
            except Exception:
                duration = 0
        return phash, duration
    except Exception as e:
        logger.warning("compute_video_phash failed for %s: %s", video_path, e)
        return None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
