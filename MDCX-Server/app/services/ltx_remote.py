"""LTX 线上库抓取（2026-11-16 站点迁到 https://ltxlib.dpdns.org 并升级加密会话）。

协议（逆向前端 dist 得出，均需带 ``Origin`` / ``Referer`` 头）：

1) ``POST /api/crypto/session``  body ``{"v":1,"publicKey":<b64url(ECDH P-256 未压缩公钥 65B)>}``
   需 Cookie ``ltx_pass``（站点 Turnstile 通过后下发，可移植、内嵌到期时间）。
   一并带上 ``ltx_crypto`` / ``ltx_u`` 更稳（2026-12-02 实测：仅 ``ltx_pass`` 也能过，
   所以 ``cf_clearance`` **不是必需**——曾误判为必需，实际是旧 ``ltx_pass`` 被源站
   作废；内嵌到期时间仍写 12-07 但握手 403 ``reason=verify``，所以**别用时间戳
   判断凭证还活着**）。
   响应 ``{"v":1,"sid","publicKey","salt","expiresAt"}``，并 ``Set-Cookie: ltx_crypto``
   （HttpOnly，Path=/api）。缺有效 ltx_pass → 403 ``{"reason":"verify"}``。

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
# 🔴 会话级 cookie：必须由握手响应 ``Set-Cookie`` 下发（Path=/api），
# **绝不能用外部复制来的值预置**。2026-12-03 实测：预置 ltx_crypto 后 jar 里同时存在
# "/"（外部值）与 "/api"（握手新值）两个同名 cookie，服务端判定会话不符 →
# /api/items 返回 428，而握手本身 200——极易被误判成「凭证过期」。
SESSION_MANAGED_COOKIES = {"ltx_crypto"}
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
RETRY_STATUS = {429, 500, 502, 503, 504}
# 🔴 2026-11-18：SOCKS 代理偶发读超时，一次抖动不能让整天同步失败。
# 网络异常（Timeout/ConnectionError）单独重试，且**复用已建立的 sid**
# —— 会话握手端有 1 次/分钟限流，重建会话反而会触发 429。
NET_RETRY = 3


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

    def __init__(self, cookie: str | None, proxy: str | None, timeout: int = 30,
                 handshake_timeout: int | None = None):
        self.cookie = (cookie or "").strip()
        self.timeout = timeout
        # 🔴 2026-11-18：出口节点波动时握手（新 TCP 连接）超时率极高，
        # 但会话一旦建立、分页复用同一 sess 就稳定。故握手用短超时+多次重试，
        # 提高「碰上一次成功连接」的概率；分页仍用正常 timeout。
        self.handshake_timeout = int(handshake_timeout or min(timeout, 12))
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
        """把 ``ltx_pass=...; ltx_u=...`` 串里的 cookie 种进 jar（域名绑定站点）。

        ``SESSION_MANAGED_COOKIES`` 里的名字一律跳过：那些由握手响应下发，
        预置会与 Path=/api 的新值并存、导致 428。
        """
        for part in self.cookie.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, val = part.split("=", 1)
            name = name.strip()
            if not name:
                continue
            if name in SESSION_MANAGED_COOKIES:
                logger.info("[ltx] 忽略外部提供的会话级 cookie %s（由握手自动下发）", name)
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
        # 8 次短超时重试：出口节点波动时单次握手失败率约 2/3，
        # 12s 超时快速放弃、1~2s 后换连接再试，8 次里碰上一次成功概率 >99%。
        # 一旦握手成功，后续分页复用同一 sess（实测稳定），不再逐页重建会话。
        for attempt in range(8):
            try:
                r = self.sess.post(
                    ORIGIN + SESSION_PATH,
                    json=payload,
                    headers=headers,
                    timeout=self.handshake_timeout,
                    verify=False,
                    proxies=self.proxies,
                )
            except (requests.Timeout, requests.ConnectionError) as e:
                logger.warning(
                    "[ltx] 握手网络异常(%s) %d/8，1s 后换连接重试",
                    type(e).__name__, attempt + 1,
                )
                r = None
                time.sleep(1)
                continue
            if r.status_code in RETRY_STATUS:
                try:
                    ra = int(r.headers.get("Retry-After") or 0)
                except Exception:  # noqa: BLE001
                    ra = 0
                wait = min(ra or 2, 15)
                logger.warning("[ltx] 握手 HTTP %s，%ss 后重试 %d/8", r.status_code, wait, attempt + 1)
                time.sleep(wait)
                continue
            break
        if r is None:
            raise LtxRemoteError("LTX 加密会话建立失败（8 次换连接重试均无响应）")
        if r.status_code == 403:
            try:
                info = r.json()
            except Exception:  # noqa: BLE001
                info = {}
            reason = (info or {}).get("reason")
            if reason == "verify":
                raise LtxAuthError(
                    "LTX 站点拒绝了当前凭证（%s）：ltx_pass 虽未到内嵌到期时间，"
                    "但源站已作废它——请在「JAV · LTX 库」页点『凭证设置』，"
                    "从浏览器 Network 里复制 /api/items 的整行 Cookie"
                    "（ltx_pass / ltx_crypto / ltx_u）重新保存" % ORIGIN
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
        net_fail = 0
        for attempt in range(8):
            self._ensure()
            try:
                r, rid, req_path, ct = self._raw_get(path, params)
            except (requests.Timeout, requests.ConnectionError) as e:
                net_fail += 1
                last = LtxRemoteError(
                    "LTX 网络异常 %s: %s" % (type(e).__name__, str(e)[:140])
                )
                if net_fail > NET_RETRY:
                    break
                wait = min(2 * net_fail, 12)
                logger.warning(
                    "[ltx] 请求 %s 网络异常，%ss 后重试(%d/%d)",
                    path, wait, net_fail, NET_RETRY,
                )
                time.sleep(wait)
                continue  # 复用已建立的会话，不触发 1 次/分钟握手限流
            if r.status_code == 428:
                # 只有 428 才代表会话失效：丢弃会话重建（握手 1 次/分钟限流，别多触发）
                last = LtxRemoteError("HTTP 428（会话失效）")
                self.sid = None
                self._key = None
                time.sleep(min(2 ** attempt, 8))
                continue
            if r.status_code in RETRY_STATUS:
                # 🔴 2026-12-16：429/5xx 是服务端临时故障，会话仍有效。
                #   旧实现与 428 共用分支把 sid/key 一并清空 ⇒ 每次抖动都触发
                #   重新握手（1 次/分钟限流）→ 被 429 拒绝 → 再次清会话，雪崩。
                #   保留会话，按 Retry-After / 指数退避重试。
                try:
                    ra = int((r.headers.get("Retry-After") or "0").strip())
                except Exception:  # noqa: BLE001
                    ra = 0
                wait = min(ra or (2 ** attempt), 15)
                last = LtxRemoteError("HTTP %s（临时故障）" % r.status_code)
                logger.warning(
                    "[ltx] 请求 %s HTTP %s（临时故障），%ss 后重试 %d/8（保持会话）",
                    path, r.status_code, wait, attempt + 1,
                )
                time.sleep(wait)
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
        # 2026-12-02 站点改版：每条除主 link 外还带 resources（2~5 个版本，
        # 含 link/type/size/added_at）、title_zh、genres、director、size 等。
        # item 字典整体透传，上层 ltx_archive 按需落列；这里只做 links 兼容归一化，
        # 保证旧链路（复制主链接/字幕标记）读到的仍是「主链接」而非全部资源。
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
            # 站点顶层 223 个题材的中/英/日三语映射：{id: [zh, en, ja]}，
            # 用于把 item.genres 的 ['c5=18',...] 翻成中文标签（本地 upsert 时用）。
            "genres": meta.get("genres") or {},
            "total": total or len(items),
        }

    def fetch_lists(self, max_lists: int = 20) -> list[dict]:
        """复用当前加密会话拉公开片单广场（不额外握手）。

        站点前端调用格式（逆向内联 JS）：
          GET /api/lists?scope=public&offset=&limit=  → {items,total,hasMore}
          GET /api/lists/{id}                        → 片单详情（含 items 数组）

        2026-12-02 站点握手有 1 次/分钟限流 + WAF，故必须复用 fetch_catalog
        已建立的会话；任一详情失败时保留摘要，不中断整批。
        """
        d = self._get_json("/api/lists", {"scope": "public", "offset": 0,
                                          "limit": int(max_lists)})
        summaries = d.get("items") or [] if isinstance(d, dict) else []
        out: list[dict] = []
        for s in summaries[:max_lists]:
            if not isinstance(s, dict):
                continue
            merged = dict(s)
            lid = s.get("id") or s.get("listId") or s.get("list_id")
            if lid:
                try:
                    detail = self._get_json("/api/lists/" + str(lid))
                    if isinstance(detail, dict):
                        merged.update(detail)
                except Exception as e:  # noqa: BLE001
                    logger.warning("[ltx] 片单 %s 详情失败，保留摘要: %s: %s",
                                   lid, type(e).__name__, str(e)[:120])
            out.append(merged)
        return out
