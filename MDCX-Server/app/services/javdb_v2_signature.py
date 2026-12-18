"""JavDB App API 的 X-JD v2 请求签名（纯函数，无 I/O、无账号依赖）。

来源：ref15-javdb-cli v0.9.1（2026-12-18 同步）
  internal/javdb/protocol/signature/sign.go
  internal/javdb/appapi/client/transport.go  headers()/registerDevice()

背景（2026-12-18 实测）：
  - v1（jdsignature = ts.SUFFIX.md5(ts+PREFIX)，app 1.9.28）已被服务端拒绝：
    GET /api/v1/startup → success:0, action=UpgradeRequired。
  - v2（本模块）已上线：POST /api/v2/devices 用 AppKey 签名可成功登记设备。

协议要点：
  - 业务端点不变（仍是 /api/v1/*），只换签名方式；旧 jdsignature 彻底移除。
  - 待签串 8 行，以单个换行连接，末尾无换行：
        JD2
        {METHOD}
        {path}
        {urlencoded query}      # 不含前导 ?，需按服务端顺序
        {sha256hex(body)}       # 空 body 的 sha256
        {ts}                    # 秒级 Unix
        {nonce}                 # 32 位小写 hex（16 随机字节）
        {id}                    # 已登记设备=device_id；登记请求=AppKeyID
  - 普通请求：HMAC-SHA256(device_secret, message) → hex
  - 登记请求：HMAC-SHA256(AppKey, message) → hex，id 用 AppKeyID

设计约定：
  - 本模块只负责"算签 / 组头"，不做网络请求、不落盘、不管重试；
  - 设备凭据的登记/缓存/失效重登由调用方（javdb_app_client）负责；
  - query 必须与真实请求的 urlencoded 串**逐字一致**，否则签名不匹配。

自测：python -m app.services.javdb_v2_signature
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Optional

# --- 协议常量（与 ref15 sign.go 一致，单点维护）------------------------------
VERSION = "JD2"
APP_KEY_ID = "zgderkluz0"
APP_KEY = "e1184d85e8e82e466ecc6d6932462eeae0ef6856f15288222234d107b1f812b6"

HEADER_DEVICE = "x-jd-device"
HEADER_KEY = "x-jd-key"
HEADER_NONCE = "x-jd-nonce"
HEADER_SIGN = "x-jd-sign"
HEADER_TS = "x-jd-ts"

DEVICE_REGISTER_PATH = "/api/v2/devices"
_NONCE_BYTES = 16


def new_nonce() -> str:
    """32 位小写十六进制随机串（16 字节）。"""
    return secrets.token_hex(_NONCE_BYTES)


def sign(
    *,
    device_id: str,
    secret: str,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    ts: Optional[int] = None,
    nonce: str,
) -> str:
    """返回 X-JD v2 的 x-jd-sign 值（HMAC-SHA256 hex）。

    device_id / secret：已登记设备的 device_id/device_secret；登记请求传
    APP_KEY_ID / APP_KEY。query 不含前导 '?'。body 必须与实际发送的字节一致。
    """
    if ts is None:
        ts = int(time.time())
    body_hex = hashlib.sha256(body or b"").hexdigest()
    message = "\n".join(
        [VERSION, method, path, query or "", body_hex, str(ts), nonce, device_id]
    )
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def registration_headers(
    *, method: str = "POST", path: str = DEVICE_REGISTER_PATH,
    body: bytes = b"", ts: Optional[int] = None, nonce: Optional[str] = None,
    language: str = "en", user_agent: str = "Dart/3.4 (dart:io)",
) -> tuple[dict[str, str], int, str]:
    """构造"登记新设备"请求头（用公开 AppKey 签名，无需账号）。

    返回 (headers, ts, nonce)。对应 ref15 registerDevice()。
    """
    ts = int(time.time()) if ts is None else ts
    nonce = nonce or new_nonce()
    sig = sign(
        device_id=APP_KEY_ID, secret=APP_KEY, method=method, path=path,
        query="", body=body, ts=ts, nonce=nonce,
    )
    return {
        HEADER_TS: str(ts),
        HEADER_NONCE: nonce,
        HEADER_SIGN: sig,
        HEADER_KEY: APP_KEY_ID,
        "accept-language": language,
        "connection": "keep-alive",
        "user-agent": user_agent,
    }, ts, nonce


def request_headers(
    *,
    device_id: str,
    device_secret: str,
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
    token: Optional[str] = None,
    language: str = "en",
    user_agent: str = "Dart/3.4 (dart:io)",
    ts: Optional[int] = None,
    nonce: Optional[str] = None,
) -> dict[str, str]:
    """构造"已登记设备"的普通 API 请求头。对应 ref15 headers()。

    token 非空时带 Bearer（登录态）；query 不含前导 '?' 且须与实际 URL 一致。
    """
    ts = int(time.time()) if ts is None else ts
    nonce = nonce or new_nonce()
    sig = sign(
        device_id=device_id, secret=device_secret, method=method, path=path,
        query=query, body=body, ts=ts, nonce=nonce,
    )
    h = {
        HEADER_TS: str(ts),
        HEADER_NONCE: nonce,
        HEADER_SIGN: sig,
        HEADER_DEVICE: device_id,
        "accept-language": language,
        "connection": "keep-alive",
        "user-agent": user_agent,
    }
    if token:
        h["authorization"] = "Bearer " + token
    return h


# --- 自测：golden 用例移植自 ref15 sign_test.go ------------------------------
def _self_test() -> None:
    secret = "0123456789abcdef" * 4
    cases = [
        dict(name="request", device_id="zgderkluz0.testdevice", secret=secret,
             method="GET", path="/api/v1/movies/EbQDbA/reviews",
             query="limit=1&page=1&sort_by=hotly", body=b"", ts=1784134914,
             nonce="abcdefghijklmnop",
             want="dc76b723bf1ae315f1e4a10fa6641f8e48a97552fb1988f2262c9673e34fe93e"),
        dict(name="form", device_id="dev-1", secret="secret", method="POST",
             path="/api/v1/sessions", query="", body=b"username=fixture&password=pw",
             ts=1784134914, nonce="0123456789abcdef",
             want="e0fe1b8fff2cdaf0d32563087324868ebca0e243caae795bf7a9a7bec70a69d5"),
        dict(name="register", device_id=APP_KEY_ID, secret=APP_KEY, method="POST",
             path=DEVICE_REGISTER_PATH, query="", body=b"", ts=1784134914,
             nonce="abcdefghijklmnop",
             want="46a2d29d2c75c50bb24ab8e1aad8409427f767863d61a2e4a442013c379a0f07"),
    ]
    for c in cases:
        got = sign(device_id=c["device_id"], secret=c["secret"], method=c["method"],
                   path=c["path"], query=c["query"], body=c["body"], ts=c["ts"],
                   nonce=c["nonce"])
        assert got == c["want"], f"{c['name']}: {got} != {c['want']}"
        print(f"  PASS {c['name']}")
    # new_nonce 形态
    n = new_nonce()
    assert len(n) == 32 and all(ch in "0123456789abcdef" for ch in n), n
    print("  PASS nonce(32hex)")
    print("javdb_v2_signature 自测全部通过")


if __name__ == "__main__":
    _self_test()
