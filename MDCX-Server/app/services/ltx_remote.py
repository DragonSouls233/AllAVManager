"""LTX 线上库抓取（2026-11-16 站点迁到 https://ltxlib.dpdns.org 并升级加密会话）。

协议（逆向前端 dist 得出，均需带 ``Origin`` / ``Referer`` 头）：

1) ``POST /api/crypto/session``  body ``{"v":1,"publicKey":<b64url(ECDH P-256 未压缩公钥 65B)>}``
   需 Cookie ``ltx_pass``（站点 Turnstile 通过后下发，可移植、内嵌到期时间）。
   响应 ``{"v":1,"sid","publicKey","salt","expiresAt"}``，并 ``Set-Cookie: ltx_crypto``
   （HttpOnly，Path=/api）。缺 ltx_pass 或已过期 → 403 ``{"reason":"verify"}``。

2) 共享密钥 = ECDH(本地私钥, 服务端公钥)。
   AES key = HKDF-SHA256(shared, salt, info="ltx-api-response-v1:<sid>")，32 字节。

3) ``GET /api/items?offset=&limit=``  带 ``X-LTX-Session: sid``、``X-LTX-Request: <b64url(16B 随机)>``。
   响应 ``content-type: application/vnd.ltx.encrypted+json``：
   ``{"v","sid","rid","encoding","iv"(b64url 12B),"body"(b64url 密文)}``
   明文 = AES-GCM 解密，AAD = JSON(["ltx-api-response-v1", sid, rid, "GET",
                                     pathname+search, status, encoding])。
   encoding=="gzip" 时明文是 gzip 流，需解压。单页上限 100，需按 offset 循环拉全量。
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import time
import urllib.parse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger(__name__)

ORIGIN = "https://ltxlib.dpdns.org"
SESSION_PATH = "/api/crypto/session"
ITEMS_PATH = "/api/items"
VERSION_TAG = "ltx-api-response-v1"
PAGE_LIMIT = 100
MAX_PAGES = 500
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
RETRY_STATUS = {429, 500, 502, 503, 504}


class LtxRemoteError(RuntimeError):
    """抓取/解密类错误。"""


class LtxAuthError(LtxRemoteError):
    """需要人机验证 / 凭证失效（不应重试）。"""


def _b64u_enc(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64u_dec(s: str) -> bytes:
    s = str(s).replace("-", "+").replace("_", "/")
    return base64.b64decode(s + "=" * ((4 - len(s) % 4) % 4))


def _aad(sid: str, rid: str, method: str, path_query: str, status: int, encoding: str) -> bytes:
    arr = [VERSION_TAG, sid, rid, str(method).upper(), path_query, int(status), encoding]
    return json.dumps(arr, separators=(",", ":")).encode("utf-8")


class LtxClient:
    """一次性抓取客户端：建立加密会话 → 分页拉取 → 解密合并。"""

    def __init__(self, cookie: str | None, proxy: str | None, timeout: int = 30):
        self.cookie = (cookie or "").strip()
        self.timeout = timeout
        self.proxies = {"http": proxy, "https": proxy} if proxy else None
        self.sess = requests.Session()
        self.sess.trust_env = False
        self.sid: str | None = None
        self._key: bytes | None = None
        self.expires: float = 0.0
        self._seed_cookies()

    def close(self) -> None:
        try:
            self.sess.close()
        except Exception:  # noqa: BLE001
            pass

    def _seed_cookies(self) -> None:
        """把 ``ltx_pass=...; ltx_c=...`` 串里的 cookie 种进 jar（域名绑定站点）。"""
        for part in self.cookie.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, val = part.split("=", 1)
            name = name.strip()
            if not name:
                continue
            self.sess.cookies.set(name, val.strip(), domain="ltxlib.dpdns.org", path="/")

    def _base_headers(self) -> dict:
        return {
            "Accept": "application/json, */*",
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
            "User-Agent": UA,
        }

    def _establish(self) -> None:
        priv = ec.generate_private_key(ec.SECP256R1())
        raw_pub = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        headers = self._base_headers()
        headers["Content-Type"] = "application/json"
        payload = {"v": 1, "publicKey": _b64u_enc(raw_pub)}
        r = None
        for attempt in range(3):
            r = self.sess.post(
                ORIGIN + SESSION_PATH,
                json=payload,
                headers=headers,
                timeout=self.timeout,
                verify=False,
                proxies=self.proxies,
            )
            if r.status_code in RETRY_STATUS:
                try:
                    ra = int(r.headers.get("Retry-After") or 0)
                except Exception:  # noqa: BLE001
                    ra = 0
                wait = min(ra or (3 * (attempt + 1)), 40)
                logger.warning("[ltx] 会话请求 HTTP %s，%ss 后重试", r.status_code, wait)
                time.sleep(wait)
                continue
            break
        if r is None:
            raise LtxRemoteError("LTX 加密会话建立失败（无响应）")
        if r.status_code == 403:
            try:
                info = r.json()
            except Exception:  # noqa: BLE001
                info = {}
            reason = (info or {}).get("reason")
            if reason == "verify":
                raise LtxAuthError(
                    "LTX 站点要求人机验证（站点已迁到 %s）：请在「JAV · LTX 库」页点"
                    "『凭证设置』粘贴最新的 ltx_pass Cookie" % ORIGIN
                )
            raise LtxAuthError("LTX 加密会话被拒（HTTP 403，reason=%s）" % reason)
        if r.status_code != 200:
            raise LtxRemoteError(
                "LTX 加密会话建立失败 HTTP %s: %s" % (r.status_code, (r.text or "")[:160])
            )
        d = r.json()
        sid = d.get("sid")
        try:
            spub = _b64u_dec(d.get("publicKey"))
            salt = _b64u_dec(d.get("salt"))
        except Exception:  # noqa: BLE001
            raise LtxRemoteError("LTX 会话响应 publicKey/salt 非法")
        if not sid or len(spub) != 65 or len(salt) != 32:
            raise LtxRemoteError("LTX 会话响应格式异常（sid/pubkey/salt）")
        server_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), spub)
        shared = priv.exchange(ec.ECDH(), server_pub)
        self._key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=salt,
            info=(VERSION_TAG + ":" + sid).encode("utf-8"),
        ).derive(shared)
        self.sid = sid
        try:
            self.expires = float(d.get("expiresAt") or 0) / 1000.0
        except Exception:  # noqa: BLE001
            self.expires = 0.0
        logger.info(
            "[ltx] 加密会话已建立 sid=%s… 到期=%s",
            sid[:10],
            time.strftime("%Y-%m-%d %H:%M", time.localtime(self.expires)) if self.expires else "?",
        )

    def _ensure(self) -> None:
        # 不依赖 expiresAt 主动判过期（服务端时间口径不稳，且会话握手有 1 次/分钟限流）；
        # 只在缺会话时建立，失效由服务端 428 触发重建。
        if not self.sid or not self._key:
            self._establish()

    def _raw_get(self, path: str, params: dict | None):
        rid = _b64u_enc(os.urandom(16))
        headers = self._base_headers()
        headers["X-LTX-Session"] = self.sid or ""
        headers["X-LTX-Request"] = rid
        r = self.sess.get(
            ORIGIN + path, headers=headers, params=params,
            timeout=self.timeout, verify=False, proxies=self.proxies,
        )
        u = urllib.parse.urlsplit(r.url)
        req_path = u.path + (("?" + u.query) if u.query else "")
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        return r, rid, req_path, ct

    def _get_json(self, path: str, params: dict | None = None) -> dict:
        last: Exception | None = None
        for attempt in range(3):
            self._ensure()
            r, rid, req_path, ct = self._raw_get(path, params)
            if r.status_code == 428 or r.status_code in RETRY_STATUS:
                last = LtxRemoteError("HTTP %s（%s）" % (
                    r.status_code, "会话失效" if r.status_code == 428 else "临时故障"))
                # 会话可能失效 → 丢弃并重建，退避后重试
                self.sid = None
                self._key = None
                time.sleep(min(2 ** attempt, 8))
                continue
            if ct == "application/vnd.ltx.encrypted+json":
                env = r.json()
                enc = env.get("encoding")
                if env.get("sid") != self.sid or env.get("rid") != rid:
                    last = LtxRemoteError("LTX 加密响应 sid/rid 不匹配")
                    self.sid = None
                    self._key = None
                    continue
                try:
                    iv = _b64u_dec(env.get("iv"))
                    data = _b64u_dec(env.get("body"))
                    aad = _aad(self.sid, rid, "GET", req_path, r.status_code, enc)
                    pt = AESGCM(self._key).decrypt(iv, data, aad)
                except Exception as e:  # noqa: BLE001
                    last = LtxRemoteError("LTX 响应解密失败: %s" % type(e).__name__)
                    self.sid = None
                    self._key = None
                    continue
                if enc == "gzip":
                    pt = gzip.decompress(pt)
                return json.loads(pt)
            if r.status_code == 200:
                return r.json()
            raise LtxRemoteError(
                "LTX 请求失败 HTTP %s: %s" % (r.status_code, (r.text or "")[:160])
            )
        raise last or LtxRemoteError("LTX 请求重试耗尽")

    def fetch_catalog(self) -> dict:
        """拉全量作品 + 元数据（avatars/updated_at 取首包）。"""
        meta = self._get_json(ITEMS_PATH)  # 无参数 → 含完整元数据（avatars/actors/genres）
        if not isinstance(meta.get("items"), list):
            raise LtxRemoteError("LTX 返回缺少 items 数组")
        items: list = []
        seen: set = set()
        total = int(meta.get("total") or 0)
        offset = 0
        pages = 0
        while True:
            page = self._get_json(ITEMS_PATH, {"offset": offset, "limit": PAGE_LIMIT})
            batch = page.get("items") or []
            if not batch:
                break
            for it in batch:
                code = it.get("code")
                if code and code in seen:
                    continue
                if code:
                    seen.add(code)
                items.append(it)
            offset += len(batch)
            pages += 1
            if total and offset >= total:
                break
            if pages >= MAX_PAGES:
                logger.warning("[ltx] 分页达到上限 %d，停止（已取 %d / 共 %s）", MAX_PAGES, offset, total)
                break
        # 新站每条只有单个 link + linkType，本地 links_json 约定是 URL 字符串数组，做归一化
        for it in items:
            if isinstance(it.get("links"), list):
                continue
            link = it.get("link")
            if isinstance(link, list):
                it["links"] = [str(x).strip() for x in link if str(x or "").strip()]
            elif isinstance(link, str) and link.strip():
                it["links"] = [link.strip()]
            else:
                it["links"] = []
        return {
            "items": items,
            "updated_at": meta.get("updated_at"),
            "avatars": meta.get("avatars") or {},
            "total": total or len(items),
        }
