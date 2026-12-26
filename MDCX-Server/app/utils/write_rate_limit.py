"""写操作限流判定：只读接口豁免，强制刮削仍受控（2026-12-26，F2）

参考 `ref141-javinizer-go` v1.8.6 #952：只读 `file` / `movie` / `batch` 端点
（含目标审核 preflight、预览、浏览缩略图）豁免共享写限流，而变更与强制刮削
端点（`compare-nfo` / `scrape` / `rescrape` / `scan` 等）保持限流。

纯函数，供限流中间件或具体路由接入。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# 即使是 GET，这些路径也会触发重活/外部请求，不豁免
_FORCED_SCRAPE_RE = re.compile(
    r"(?:^|/)(?:scrape|rescrape|scan|compare-nfo|force[-_]?scrape|refresh[-_]?all)(?:$|[/?_])",
    re.IGNORECASE,
)


def _path_of(target: str) -> str:
    text = str(target or "")
    if text.startswith(("http://", "https://")):
        return urlsplit(text).path
    return text.split("?", 1)[0].split("#", 1)[0]


def is_read_only_request(method: str, path_or_url: str) -> bool:
    """判断请求是否可豁免写限流。"""
    verb = str(method or "").upper()
    if verb not in READ_ONLY_METHODS:
        return False
    path = _path_of(path_or_url)
    # GET /api/v1/movies/{id}/scrape 这类强制操作仍限流
    return not bool(_FORCED_SCRAPE_RE.search(path))


def should_apply_write_rate_limit(method: str, path_or_url: str) -> bool:
    """是否应计入写限流（只读豁免的反向）。"""
    return not is_read_only_request(method, path_or_url)
