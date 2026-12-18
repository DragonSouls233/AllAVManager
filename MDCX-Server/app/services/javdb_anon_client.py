"""JavDB App API 匿名（免登录）客户端 — X-JD v2 签名 + 匿名设备登记。

2026-12-18 落地。服务端口 v1.9.28 签名已失效（UpgradeRequired）；
v0.9.1 上游改用 X-JD v2 + 匿名设备登记。本客户端复刻其中的**免登录部分**。

能力边界（实测 2026-12-18，见 docs/JavDB_匿名V2方案验证_2026-12-18.md）：
  ✅ 免登录可用：startup / movies/tags / movies/latest / movies/recommend /
     actors（列表+搜索）/ about —— 都是"列表浏览"类。
  ❌ 必须登录：search / advanced_search / search_magnet / movies/{id} 详情 /
     rankings / movies/top / v2/tags —— 返回 JWTVerificationError(Invalid Signature)。

⚠️ 关键限制：免登录端点**无法按番号精确查询**（movies/tags 忽略 q/keyword/code
等参数，只返回固定片单）。因此本客户端用于"批量浏览/补充元数据"，
不能替代按番号刮削的主链路（那需要登录态，见 javdb_app_client / 后续 V2 登录移植）。

设计：
  - 签名复用 app.services.javdb_v2_signature（已 golden 用例验证）。
  - 匿名设备凭据落盘 data/javdb_device_v2.json（权限 0600），进程内缓存，
    失效（DeviceExpired）时重新登记一次。
  - 代理走项目统一 get_effective_proxy_url("javdb.com", url)。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx

from app.services.javdb_v2_signature import (
    APP_KEY, APP_KEY_ID, DEVICE_REGISTER_PATH,
    registration_headers, request_headers,
)

log = logging.getLogger(__name__)

# --- 常量（对齐 ref15 v0.9.1 / APK 1.9.44.21）-------------------------------
BASE_URL = "https://jdforrepam.com"
USER_AGENT = "Dart/3.14 (dart:io)"
APP_VERSION = "1.9.44"
APP_VERSION_NUMBER = "10944"

_DEVICE_FILE = "javdb_device_v2.json"
_DEVICE_CACHE: dict[str, Any] = {"creds": None, "ts": 0}
_DEVICE_LOCK: Optional[asyncio.Lock] = None

# 免登录可用端点（白名单，防止误用于需登录端点）
ANON_ENDPOINTS = {
    "startup": "/api/v1/startup",
    "movies_tags": "/api/v1/movies/tags",
    "movies_latest": "/api/v1/movies/latest",
    "movies_recommend": "/api/v1/movies/recommend",
    "actors": "/api/v1/actors",
    "about": "/api/v1/about",
}


def _device_path() -> Optional[Path]:
    try:
        from app.config.manager import DATA_DIR
        return Path(DATA_DIR) / _DEVICE_FILE
    except Exception:  # noqa: BLE001
        return None


def _load_device() -> Optional[dict]:
    p = _device_path()
    if p is None or not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        if obj.get("device_id") and obj.get("device_secret"):
            return obj
    except Exception:  # noqa: BLE001
        pass
    return None


def _save_device(creds: dict) -> None:
    p = _device_path()
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(creds, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        log.debug("保存 JavDB v2 设备凭据失败: %s", e)


def _proxy() -> Optional[str]:
    try:
        from app.services.proxy_manager import get_effective_proxy_url
        return get_effective_proxy_url("javdb.com", BASE_URL)
    except Exception:  # noqa: BLE001
        return None


class JavDBAnonClient:
    """免登录 V2 客户端。只访问 ANON_ENDPOINTS 白名单端点。"""

    def __init__(self, timeout: float = 20.0, lang: str = "en", device_uuid: Optional[str] = None):
        self._timeout = timeout
        self._lang = lang
        self._device_uuid = device_uuid or "mdcx-anon-0001"
        self._http: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=self._timeout, proxy=_proxy(),
                headers={"user-agent": USER_AGENT}, follow_redirects=True,
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _public_params(self) -> dict[str, str]:
        return {
            "app_channel": "official", "app_version": APP_VERSION,
            "app_version_number": APP_VERSION_NUMBER, "platform": "android",
            "system_version": "13", "device_model": "Pixel 6", "device_name": "Pixel",
            "device_uuid": self._device_uuid,
        }

    async def _device_creds(self, force: bool = False) -> dict:
        global _DEVICE_LOCK
        if _DEVICE_LOCK is None:
            _DEVICE_LOCK = asyncio.Lock()
        async with _DEVICE_LOCK:
            creds = _DEVICE_CACHE.get("creds")
            if creds and not force:
                return creds
            if not force:
                creds = _load_device()
                if creds:
                    _DEVICE_CACHE["creds"] = creds
                    return creds
            # 匿名登记新设备（无需账号）
            c = await self._get_client()
            headers, _, _ = registration_headers(method="POST", path=DEVICE_REGISTER_PATH)
            r = await c.post(BASE_URL + DEVICE_REGISTER_PATH, content=b"", headers=headers)
            r.raise_for_status()
            data = (r.json() or {}).get("data") or {}
            did, dsec = data.get("device_id"), data.get("device_secret")
            if not (did and dsec):
                raise RuntimeError("JavDB v2 匿名设备登记失败：缺 device_id/secret")
            creds = {"device_id": did, "device_secret": dsec}
            _DEVICE_CACHE["creds"] = creds
            _DEVICE_CACHE["ts"] = int(time.time())
            _save_device(creds)
            log.info("JavDB v2 匿名设备登记成功")
            return creds

    async def _get(self, endpoint: str, extra: Optional[dict] = None) -> Optional[dict]:
        """GET 一个白名单端点，返回 data（失败/需登录返回 None）。"""
        if endpoint not in ANON_ENDPOINTS:
            raise ValueError(f"非免登录白名单端点: {endpoint}")
        path = ANON_ENDPOINTS[endpoint]
        params = self._public_params()
        if extra:
            params.update({k: str(v) for k, v in extra.items() if v is not None})
        query = urlencode(sorted(params.items()))

        c = await self._get_client()
        for attempt in range(2):  # 设备失效重登一次
            creds = await self._device_creds(force=(attempt > 0))
            headers = request_headers(
                device_id=creds["device_id"], device_secret=creds["device_secret"],
                method="GET", path=path, query=query,
            )
            try:
                r = await c.get(BASE_URL + path + "?" + query, headers=headers)
            except httpx.HTTPError as e:
                log.debug("JavDB v2 请求失败 %s: %s", path, type(e).__name__)
                return None
            if r.status_code != 200:
                return None
            try:
                j = r.json()
            except Exception:  # noqa: BLE001
                return None
            action = str(j.get("action") or "")
            if action == "DeviceExpired":
                if attempt == 0:
                    continue
                return None
            if str(j.get("success")) not in ("1", "True", "true"):
                # JWTVerificationError 等 = 该端点实际需登录，静默返回 None
                log.debug("JavDB v2 端点 %s 不可用: action=%s", path, action)
                return None
            return j.get("data")
        return None

    # --- 公开 API ---
    async def latest(self, page: int = 1, limit: int = 50, filter_by: str = "all") -> list[dict]:
        """按标签/分区浏览影片列表（最新）。注意：无法按番号过滤。"""
        data = await self._get("movies_tags", {"filter_by": filter_by, "page": page, "limit": limit})
        return (data or {}).get("movies") or []

    async def browse_tags(self, filter_by: str = "all", page: int = 1, limit: int = 50) -> list[dict]:
        """影片列表（movies/tags），filter_by: all/censored/uncensored/western/fc2。"""
        data = await self._get("movies_tags", {"filter_by": filter_by, "page": page, "limit": limit})
        return (data or {}).get("movies") or []

    async def recommend(self) -> list[dict]:
        data = await self._get("movies_recommend")
        return (data or {}).get("movies") or []

    async def actors(self, keyword: Optional[str] = None, actor_type: str = "all", page: int = 1) -> list[dict]:
        extra = {"type": actor_type, "page": page}
        if keyword:
            extra["keyword"] = keyword
        data = await self._get("actors", extra)
        return (data or {}).get("actors") or []

    async def startup(self) -> Optional[dict]:
        return await self._get("startup")


def project_movie(m: dict) -> dict[str, Any]:
    """把免登录影片条目投影为我方刮削字段子集（无 studio/actors/plot）。"""
    out: dict[str, Any] = {
        "code": str(m.get("number") or "").strip(),
        "title": str(m.get("title") or "").strip(),
        "origin_title": str(m.get("origin_title") or "").strip(),
        "cover_url": m.get("cover_url") or "",
        "thumb_url": m.get("thumb_url") or "",
        "release_date": m.get("release_date") or "",
        "duration": m.get("duration"),
        "magnets_count": m.get("magnets_count"),
        "has_cnsub": bool(m.get("has_cnsub")),
        "has_preview_images": bool(m.get("has_preview_images")),
        "preview_images": m.get("preview_images") or [],
    }
    return out
