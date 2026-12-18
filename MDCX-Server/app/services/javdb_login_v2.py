"""JavDB V2 登录客户端（X-JD v2 签名 + 图形验证码）。

2026-12-18 落地。攻克 `UpgradeRequired` 根因：
  服务端要求图形验证码登录——直接账号密码登录返回 `UpgradeRequired`，
  这是"需要验证码"的信号（ref15 session/auth.go captchaLoginRequired 确认），
  不是版本问题。正确流程：
    1) POST /api/v1/auth/captcha   → captcha_key + base64 GIF（免登录，V2 签名）
    2) OCR 识别 5 位小写字母
    3) POST /api/v1/sessions (公共参数 + username/password + captcha_key + captcha)
       → data.token
  全部请求用 X-JD v2 签名（device_secret），设备匿名登记一次并复用。

验证码 OCR：可插拔。优先 ddddocr（若已安装），否则调用方传入 answer_cb 回调
（可接人工输入 / 云端 OCR）。默认 ddddocr 首次使用会下载模型。

拿到 token 后复用 javdb_app_client（其业务请求仍用旧签名会失败）——
⚠️ 注意：完整业务链路还需把 javdb_app_client 的请求签名换成 V2（见方案 B 移植）；
本模块只负责"登录拿 token + 提供 V2 签名的会话"，供后续业务请求使用。
"""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any, Callable, Optional

import httpx

from app.services.javdb_v2_signature import APP_KEY, APP_KEY_ID, DEVICE_REGISTER_PATH, registration_headers

log = logging.getLogger(__name__)

BASE_URL = "https://jdforrepam.com"
USER_AGENT = "Dart/3.14 (dart:io)"
APP_VERSION = "1.9.44"
APP_VERSION_NUMBER = "10944"
CAPTCHA_PATH = "/api/v1/auth/captcha"
LOGIN_PATH = "/api/v1/sessions"


def _public_params(device_uuid: str) -> dict[str, str]:
    return {
        "app_channel": "official", "app_version": APP_VERSION,
        "app_version_number": APP_VERSION_NUMBER, "platform": "android",
        "system_version": "13", "device_model": "Pixel 6", "device_name": "Pixel",
        "device_uuid": device_uuid,
    }


# ddddocr 单例（模型加载较慢，避免每次重建）
_OCR_INSTANCE = None


def _ocr(image: bytes) -> Optional[str]:
    """识别验证码：5 位小写字母。优先 ddddocr。失败返回 None。

    注意：ddddocr 有时只输出 3~4 位，仍返回让服务端判定（重试机制兜底）；
    只有完全无字母才返回 None。
    """
    global _OCR_INSTANCE
    try:
        import ddddocr  # type: ignore
        if _OCR_INSTANCE is None:
            _OCR_INSTANCE = ddddocr.DdddOcr(show_ad=False)
        result = _OCR_INSTANCE.classification(image)
        result = "".join(ch for ch in str(result).lower() if ch.isalpha())
        if result:
            return result[:5]
        log.debug("ddddocr 识别验证码无字母: %r", result)
    except ImportError:
        log.debug("ddddocr 未安装，验证码需外部回调")
    except Exception as e:  # noqa: BLE001
        log.debug("ddddocr 识别失败: %s", type(e).__name__)
    return None


class JavDBLoginV2:
    def __init__(self, device_id: str, device_secret: str, device_uuid: str,
                 timeout: float = 20.0):
        self._did = device_id
        self._secret = device_secret
        self._uuid = device_uuid
        self._timeout = timeout
        self._http: Optional[httpx.AsyncClient] = None

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            proxy = None
            try:
                from app.services.proxy_manager import get_effective_proxy_url
                proxy = get_effective_proxy_url("javdb.com", BASE_URL)
            except Exception:  # noqa: BLE001
                pass
            self._http = httpx.AsyncClient(
                timeout=self._timeout, proxy=proxy,
                headers={"user-agent": USER_AGENT}, follow_redirects=True,
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _headers(self, method: str, path: str, query: str, body: bytes,
                 token: Optional[str] = None) -> dict[str, str]:
        from app.services.javdb_v2_signature import request_headers
        return request_headers(
            device_id=self._did, device_secret=self._secret,
            method=method, path=path, query=query, body=body,
            token=token, language="en", user_agent=USER_AGENT,
        )

    async def fetch_captcha(self) -> Optional[dict]:
        """POST 获取验证码挑战（注意：必须 POST，GET 会 404）。"""
        from urllib.parse import urlencode
        params = _public_params(self._uuid)
        body = urlencode(sorted(params.items())).encode()
        h = self._headers("POST", CAPTCHA_PATH, "", body)
        h["content-type"] = "application/x-www-form-urlencoded"
        c = await self._client()
        try:
            r = await c.post(BASE_URL + CAPTCHA_PATH, content=body, headers=h)
            j = r.json()
        except Exception as e:  # noqa: BLE001
            log.debug("获取 JavDB 验证码失败: %s", type(e).__name__)
            return None
        if str(j.get("success")) not in ("1", "True", "true"):
            log.debug("获取 JavDB 验证码被拒: action=%s", j.get("action"))
            return None
        data = j.get("data") or {}
        if not data.get("captcha_key") or not data.get("image"):
            return None
        return data

    async def login(self, username: str, password: str,
                    answer_cb: Optional[Callable[[bytes], Optional[str]]] = None,
                    max_retry: int = 5) -> Optional[str]:
        """带验证码登录，返回 JWT token（失败 None）。

        answer_cb: 可选验证码识别回调（入参 GIF 字节，返回 5 位字母）；
        不传则尝试内置 ddddocr。
        """
        from urllib.parse import urlencode
        for attempt in range(max_retry):
            challenge = await self.fetch_captcha()
            if not challenge:
                return None
            image = base64.b64decode(challenge["image"])
            answer = None
            if answer_cb is not None:
                try:
                    answer = answer_cb(image)
                except Exception as e:  # noqa: BLE001
                    log.debug("验证码回调失败: %s", type(e).__name__)
            if not answer:
                answer = _ocr(image)
            if not answer:
                log.warning("无法识别 JavDB 验证码（第 %d/%d 次）", attempt + 1, max_retry)
                continue
            params = _public_params(self._uuid)
            params.update({
                "username": username, "password": password,
                "captcha_key": challenge["captcha_key"], "captcha": answer,
            })
            body = urlencode(sorted(params.items())).encode()
            h = self._headers("POST", LOGIN_PATH, "", body)
            h["content-type"] = "application/x-www-form-urlencoded"
            c = await self._client()
            try:
                r = await c.post(BASE_URL + LOGIN_PATH, content=body, headers=h)
                j = r.json()
            except Exception as e:  # noqa: BLE001
                log.debug("JavDB 登录请求失败: %s", type(e).__name__)
                return None
            action = str(j.get("action") or "")
            if str(j.get("success")) in ("1", "True", "true"):
                data = j.get("data") or {}
                token = data.get("token") or data.get("access_token")
                if token:
                    log.info("JavDB V2 登录成功（第 %d 次尝试）", attempt + 1)
                    return token
            log.debug("JavDB 登录未成功: action=%s msg=%s（第 %d/%d 次）",
                      action, str(j.get("message"))[:40], attempt + 1, max_retry)
        return None
