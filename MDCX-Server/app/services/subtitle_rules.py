"""字幕口径（本地文件）统一实现。

背景（2026-12-05）
------------------
影片库「字幕」徽标/筛选只应反映**本地**情况：
  ① 外挂字幕：同目录 .srt/.ass/.vtt —— 扫描器落库 ``movies.has_subtitle``
  ② 内置字幕：**文件名带 -C**（-C / -C-LTX / -CH / -CN / -CHS / -CHT / -UC / [中字]）

🔴 不能用 ``movies.is_chinese``：该列会被刮削元数据写入（实测 MEYD-479-LTX.mp4
   文件名无 -C，is_chinese 可能是 1）。
🔴 也不能用 ltx 快照折算的 has_subtitle：线上可下载字幕不代表本地有，
   2026-12-05 已停用该折算（用户实测 ATID-657 误显示字幕），线上字幕只在
   「LTX 补全」页展示。

两个列表端点（通用 /movies 与 /jav/movies）都从这里取口径，避免行为漂移。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

#: -C 标记：C 后面必须是非字母或结束，避免 -CD1（分卷）误判
_INNER_SUB_RE = re.compile(r"[-_\s](?:C|CH|CN|CHS|CHT|UC)(?=[-_.\s]|LTX|$)", re.IGNORECASE)
#: 文件名里的中文字幕字样
_CN_WORD_RE = re.compile(r"中字|中文|chinese|chs|cht", re.IGNORECASE)

_cache: dict = {"ts": 0.0, "codes": set()}


def filename_has_inner_subtitle(file_path: str) -> bool:
    """文件名是否带内置字幕标记（-C 等）。"""
    if not file_path:
        return False
    try:
        stem = Path(str(file_path)).stem
    except Exception:
        return False
    if _CN_WORD_RE.search(stem):
        return True
    return bool(_INNER_SUB_RE.search(stem))


def _jav_db_path() -> Path:
    try:
        from app.config.manager import get_config_manager

        return Path(get_config_manager().computed.data_dir) / "database" / "jav.db"
    except Exception:
        root = os.environ.get("MDCX_DATA_ROOT") or os.environ.get("MDCX_DATA_DIR") or "data"
        return Path(root) / "database" / "jav.db"


def jav_inner_subtitle_codes(ttl: float = 60.0) -> set[str]:
    """jav 库里「文件名带内置字幕标记」的番号集合（默认 60 秒缓存）。"""
    if time.time() - _cache["ts"] < ttl:
        return _cache["codes"]
    codes: set[str] = set()
    try:
        db = _jav_db_path()
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute(
                "SELECT UPPER(code), file_path FROM movies WHERE coalesce(file_path,'')<>''"
            ).fetchall()
        finally:
            conn.close()
        codes = {str(c) for c, fp in rows if c and filename_has_inner_subtitle(fp)}
    except Exception as e:
        logger.debug(f"读取内置字幕番号失败（按空处理）: {e}")
    _cache.update(ts=time.time(), codes=codes)
    return codes


def clear_cache() -> None:
    _cache.update(ts=0.0, codes=set())
