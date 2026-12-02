"""
PornHub 演员「职业 / 素人」判定
=============================

PornHub 用两套路由区分身份：
  /pornstar/{slug}  —— 职业演员（片商发行、官方档案）
  /model/{slug}     —— 认证模特 / 自上传（素人向）

本项目的演员大多是扫描文件夹或从外部库种进来的，`profile_url` 直接带着路由，
所以按 URL 判类型即可，不需要额外抓取。

注意：判不出来时返回 `unknown`，不要默认当成职业或素人 —— 老数据里有一批
`profile_url` 是空的，硬猜会把类型统计弄脏。
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

PERSONA_LABELS = {
    "pornstar": "职业演员",
    "model": "认证模特",
    "unknown": "未知",
}

_ROUTE_RE = re.compile(r"^/(pornstar|model)/", re.I)


def performer_type(profile_url: str | None) -> str:
    """从主页 URL 判断身份：pornstar / model / unknown。"""
    if not profile_url:
        return "unknown"
    try:
        path = urlsplit(str(profile_url).strip()).path
    except ValueError:
        return "unknown"
    m = _ROUTE_RE.match(path or "")
    return m.group(1).lower() if m else "unknown"


def performer_slug(profile_url: str | None) -> str:
    """从主页 URL 里取 slug（与 hotmap 快照的 slug 对齐，便于反向匹配）。"""
    if not profile_url:
        return ""
    try:
        path = urlsplit(str(profile_url).strip()).path
    except ValueError:
        return ""
    m = re.match(r"^/(?:pornstar|model)/([^/?#]+)", path or "", re.I)
    return m.group(1).strip().lower() if m else ""
