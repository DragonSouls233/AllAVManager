"""分集影片识别 + 虚拟 MP4 拼接（2026-12-22 D6/D7）。

参考 ref97-openaver `core/multipart_group.py` 与 ref43/javdex 的多光盘播放思路，
但这里做**纯后端、无 DB 依赖**的最小实现：

1. 从文件名识别 ``-CD1`` / ``-part2`` / ``-disc1`` / ``-1`` / ``-A`` 等分集标记；
2. 只把「同目录 + 去标记后 stem 相同 + 每个成员都有标记 + 段号唯一」的文件视为一组；
3. 用 ffmpeg concat demuxer 把一组文件拼成 ``data/remux/virtual/*.mp4`` 缓存，
   原文件不动 —— 这就是「虚拟 MP4 重交错」；前端拿到一个普通 MP4 URL 即可连播。

⚠️ 成组条件刻意严格：``ABC-123.mp4`` + ``ABC-123-cd2.mp4`` 不是一组；
``ABC-123-cd1.mp4`` + ``ABC-123-cd1.mkv`` 也不是一组（同一片的两个版本）。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".ts", ".m2ts", ".webm",
    # 2026-12-26（F2，参考 openaver 0.20.10）：默认多认 8 种容器/索引格式
    ".strm", ".iso", ".mpg", ".mpeg", ".asf", ".divx", ".rm", ".rmvb",
}

# 显式强段号：-CD1 / .part02 / _disc1 / partA
_STRONG_DIGIT_RE = re.compile(
    r"[-_. ](?:cd|dvd|part|pt|disc|disk)[-_. ]?(0?[1-9])(?!\d)\s*$",
    re.IGNORECASE,
)
_STRONG_LETTER_RE = re.compile(
    r"[-_. ]part[-_. ]?([A-I])(?![A-Za-z0-9])\s*$",
    re.IGNORECASE,
)
# 弱段号：-1 / .2 / -A（不含显式 cd/part 关键字）
_WEAK_DIGIT_RE = re.compile(r"[-_. ](0?[1-9])(?!\d)\s*$")
_WEAK_LETTER_RE = re.compile(r"[-_. ]([A-I])(?![A-Za-z0-9])\s*$")

# 画质 / 版本标签：含这些标签的 stem 不把尾部 `-1`/`-A` 当段号，
# 避免 `SSIS-698-4K-1` 这类「番号后接画质与版本」被误识别成分段（F2）。
_VERSION_TAG_RE = re.compile(
    r"(?:^|[-_. ])(?:4K|8K|2160P|1080P|720P|480P|HDR10?|FHD|UHD|LTX|UNCEN|UNCENSORED|"
    r"CENSORED|VR|中字|字幕|无码|有码|字幕组)(?:$|[-_. ])",
    re.IGNORECASE,
)
# 弱段号总标记集合（供 strip_part_token 使用）
_PART_DIGIT_RE = re.compile(
    r"(?:[-_. ](?:cd|dvd|part|pt|disc|disk)[-_. ]?|[-_. ])"
    r"(0?[1-9])(?!\d)\s*$",
    re.IGNORECASE,
)
_PART_LETTER_RE = re.compile(
    r"(?:[-_. ](?:part[-_. ]?)?|[-_. ])([A-I])(?![A-Za-z0-9])\s*$",
    re.IGNORECASE,
)


def part_info(path: str | Path) -> tuple[Optional[str], int]:
    """返回 (段标记原文, 段号)；无标记或疑似版本后缀时返回 (None, 1)。"""
    stem = Path(path).stem
    if match := _STRONG_DIGIT_RE.search(stem):
        return match.group(0).strip(" -_."), int(match.group(1))
    if match := _STRONG_LETTER_RE.search(stem):
        return match.group(0).strip(" -_."), ord(match.group(1).upper()) - 64

    # 弱段号：去掉尾部候选后再检查是否含画质/版本标签
    for weak, conv in ((_WEAK_DIGIT_RE, lambda s: int(s)), (_WEAK_LETTER_RE, lambda s: ord(s.upper()) - 64)):
        if match := weak.search(stem):
            head = stem[:match.start()]
            if _VERSION_TAG_RE.search(head):
                return None, 1
            return match.group(0).strip(" -_."), conv(match.group(1))
    return None, 1


def strip_part_token(stem: str) -> str:
    """去掉分集标记，得到用于分组的 stem。"""
    text = str(stem or "")
    text = _PART_DIGIT_RE.sub("", text)
    text = _PART_LETTER_RE.sub("", text)
    return text.strip(" -_.")


def group_key(path: str | Path) -> tuple[str, str]:
    p = Path(path)
    return str(p.parent.resolve()), re.sub(r"\s+", "", strip_part_token(p.stem)).lower()


def _is_video(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS


def discover_group(path: str | Path) -> list[Path]:
    """发现 path 所属的分集组；不成组时返回 ``[path]``。"""
    target = Path(path)
    if not target.is_file():
        return [target]
    # 当前文件本身没有分集标记时，永远单飞（即使同目录有 cd1/cd2 组）。
    if part_info(target)[0] is None:
        return [target]
    key = group_key(target)
    try:
        siblings = [p for p in target.parent.iterdir() if _is_video(p)]
    except OSError:
        return [target]
    bucket = [p for p in siblings if group_key(p) == key]
    if len(bucket) < 2:
        return [target]
    # 无标记文件不参与分集组；剩下至少两段且段号唯一才成组。
    # 这样 `ABC-123.mp4` + `ABC-123-cd2.mp4` 仍各自单飞，
    # 而 `cd1 + cd2 + 无标记原片` 能正确把 cd1/cd2 组成一组。
    valid = [(p, token, number) for p in bucket for token, number in [part_info(p)] if token]
    if len(valid) < 2:
        return [target]
    # 同一段号有多个容器版本时，优先保留与当前文件同扩展名的那个，
    # 避免 `cd1.mp4` + `cd1.mkv` 被当成两段连播。
    by_number: dict[int, tuple[Path, str, int]] = {}
    for item in valid:
        path, token, number = item
        current = by_number.get(number)
        if current is None or path.suffix.lower() == target.suffix.lower():
            by_number[number] = item
    if len(by_number) < 2:
        return [target]
    return [item[0] for _, item in sorted(by_number.items(), key=lambda pair: pair[0])]


def is_multipart(path: str | Path) -> bool:
    return len(discover_group(path)) > 1


def _concat_escape(path: str | Path) -> str:
    """ffmpeg concat list 的单引号转义。"""
    return str(path).replace("'", "'\\''")


def build_concat_list(paths: Iterable[str | Path], list_path: str | Path) -> Path:
    """写 ffmpeg concat demuxer 所需的列表文件。"""
    out = Path(list_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines = ["ffconcat version 1.0"]
    for path in paths:
        lines.append(f"file '{_concat_escape(path)}'")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def build_concat_cmd(
    list_path: str | Path,
    out_path: str | Path,
    ffmpeg_path: Optional[object] = None,
) -> list[str]:
    """生成 concat → MP4 命令（视频流 copy，音轨转 AAC，faststart）。"""
    if ffmpeg_path is None:
        from app.utils.bin_tools import get_ffmpeg_path

        base = [get_ffmpeg_path()]
    elif isinstance(ffmpeg_path, (list, tuple)):
        base = [str(x) for x in ffmpeg_path]
    else:
        base = [str(ffmpeg_path)]
    return base + [
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(list_path),
        "-c:v", "copy",
        "-c:a", "aac",
        "-movflags", "+faststart",
        str(out_path),
    ]


def _virtual_cache_dir() -> Path:
    from app.config.manager import DATA_DIR

    d = Path(DATA_DIR) / "remux" / "virtual"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_key(paths: list[Path]) -> str:
    digest = hashlib.sha1()
    for p in paths:
        st = p.stat()
        digest.update(f"{p.resolve()}|{st.st_size}|{st.st_mtime:.3f}\n".encode("utf-8"))
    return digest.hexdigest()[:24]


def request_virtual_remux(
    paths: list[str | Path],
    *,
    force: bool = False,
    ffmpeg_path: Optional[object] = None,
    timeout: float = 600.0,
) -> dict:
    """把一组分集文件拼成浏览器可播放的单个 MP4（不改动原文件）。"""
    parts = [Path(p) for p in paths]
    if len(parts) < 2:
        raise ValueError("分集数量不足，无法拼接")
    for p in parts:
        if not p.is_file():
            raise FileNotFoundError(f"分集文件不存在: {p}")

    cache = _virtual_cache_dir()
    key = _cache_key(parts)
    out = cache / f"{key}.mp4"
    if out.is_file() and out.stat().st_size > 0 and not force:
        return {"mode": "virtual", "path": str(out), "cached": True, "parts": [str(p) for p in parts]}

    list_path = cache / f"{key}.ffconcat"
    build_concat_list(parts, list_path)
    cmd = build_concat_cmd(list_path, out, ffmpeg_path=ffmpeg_path)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"mode": "error", "reason": f"ffmpeg 执行失败: {exc}", "parts": [str(p) for p in parts]}
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        reason = (proc.stderr or proc.stdout or "ffmpeg 拼接失败").strip()[-500:]
        return {"mode": "error", "reason": reason, "parts": [str(p) for p in parts]}

    # 列表文件不需要保留，输出 MP4 已含完整拼接信息
    try:
        list_path.unlink()
    except OSError:
        pass
    return {"mode": "virtual", "path": str(out), "cached": False, "parts": [str(p) for p in parts]}


__all__ = [
    "VIDEO_EXTENSIONS",
    "part_info",
    "strip_part_token",
    "group_key",
    "discover_group",
    "is_multipart",
    "build_concat_list",
    "build_concat_cmd",
    "request_virtual_remux",
]
