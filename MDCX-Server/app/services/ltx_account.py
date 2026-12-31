"""LTX 账号自动化：账号密码登录与凭证自维护（2026-12-29）。

源站认证接口（从 core.js 逆向确认）：
- ``POST /api/auth/login`` body ``{"email", "password", "turnstileToken"?}``
- ``POST /api/auth/register`` 同参；``POST /api/auth/recover`` 用恢复码
- 所有 ``/api/*`` 都在加密会话内，而握手 ``POST /api/crypto/session`` 需要有效
  ``ltx_pass``（站点 Turnstile 验证后下发）。因此：
  * 自动登录在 ltx_pass 仍有效时可独立完成，用于换取/刷新登录态与账号 cookie；
  * 若 ltx_pass 已被源站作废（握手 403 verify），登录接口本身也进不去，
    必须先在浏览器过一次人机验证拿新 Cookie（页面「凭证设置」可自助粘贴），
    本模块会明确返回 ``gate_required`` 而不是含糊报「登录失败」。
- 登录成功后若响应 ``Set-Cookie`` 下发了新的 ``ltx_pass`` / ``ltx_u``，会自动合并
  进 ``_ltx_cookie.txt``（保留 cf_clearance 等既有项），无需人工再复制。

对外安全约束：所有返回值都不含密码；密码只落盘到 ``_ltx_account.json``。
"""
from __future__ import annotations

import logging

from app.services import ltx_archive
from app.services.ltx_remote import (
    LtxAuthError,
    LtxClient,
    LtxRateLimitedError,
    ORIGIN,
)
from app.services.proxy_manager import get_effective_proxy_url

logger = logging.getLogger(__name__)

LOGIN_PATH = "/api/auth/login"


def _capture_cookies(client: LtxClient) -> str:
    """从客户端 cookie jar 收集登录态 cookie（不含会话级 ltx_crypto）。"""
    want = ("ltx_pass", "ltx_u", "cf_clearance")
    vals: dict[str, str] = {}
    try:
        for c in client.sess.cookies:
            if c.name in want and c.value:
                vals[c.name] = c.value
    except Exception:  # noqa: BLE001
        pass
    return "; ".join("%s=%s" % (k, vals[k]) for k in want if k in vals)


def login_now(
    email: str | None = None,
    password: str | None = None,
    turnstile_token: str | None = None,
    timeout: int = 45,
) -> dict:
    """用账号密码登录一次；成功且下发新 cookie 时自动写回凭证存储。

    参数留空则使用 ``_ltx_account.json`` 中已保存的账号密码。
    返回值绝不包含密码。
    """
    acc = ltx_archive.read_account()
    email = (str(email or "").strip() or str(acc.get("email") or "").strip())
    password = str(password if password is not None else (acc.get("password") or ""))
    if not email or not password:
        return {"ok": False, "error": "no_account", "detail": "尚未配置账号密码"}

    cookie = ltx_archive.credential_value()[0]
    proxy = get_effective_proxy_url(url=ORIGIN + "/api/items")
    client = LtxClient(cookie, proxy, timeout=timeout)
    try:
        body: dict = {"email": email, "password": password}
        if turnstile_token:
            body["turnstileToken"] = str(turnstile_token)
        res = client._post_json(LOGIN_PATH, body)

        cookies = _capture_cookies(client)
        cred_info = None
        if cookies and "ltx_pass=" in cookies:
            try:
                cred_info = ltx_archive.merge_credential_cookie(cookies)
            except Exception as e:  # noqa: BLE001
                logger.warning("[ltx] 登录后合并凭证失败: %s", e)

        # 顺带验证会话可用（复用同一会话，不额外握手）
        verify: dict
        try:
            fp = client.fetch_catalog_fingerprint()
            verify = {"ok": True, "total": fp.get("total"), "snapshot": (fp.get("snapshot") or "")[:12]}
        except Exception as e:  # noqa: BLE001
            verify = {"ok": False, "detail": str(e)[:160]}

        ltx_archive.record_login_result(True, "")
        logger.info("[ltx] 账号自动登录成功（%s），凭证是否刷新=%s", email, bool(cred_info))
        safe_user = {
            k: res.get(k) for k in ("ok", "userId", "email", "displayName", "hasSyncCode")
            if isinstance(res, dict) and k in res
        }
        return {
            "ok": True,
            "email": email,
            "user": safe_user,
            "cookie_updated": bool(cred_info),
            "credential": cred_info or ltx_archive.credential_info(),
            "verify": verify,
        }
    except LtxAuthError as e:
        detail = (
            "当前 ltx_pass 已被源站拒绝（站点验证未通过），登录接口也需要先通过站点验证："
            "请在浏览器打开站点通过验证后，把新的 Cookie 粘贴到「凭证设置」"
        )
        ltx_archive.record_login_result(False, detail)
        logger.warning("[ltx] 账号登录被站点 gate 拦截: %s", str(e)[:120])
        return {"ok": False, "error": "gate_required", "detail": detail}
    except LtxRateLimitedError as e:
        ltx_archive.record_login_result(False, str(e))
        return {"ok": False, "error": "rate_limited", "detail": str(e)[:200]}
    except Exception as e:  # noqa: BLE001
        msg = str(e)[:220]
        low = msg.lower()
        if "captcha" in low or "turnstile" in low or "人机验证" in msg:
            err, detail = "captcha_required", "源站本次登录要求人机验证（Turnstile）：" + msg
        elif "401" in low or "credentials" in low or "invalid" in low:
            err, detail = "bad_credentials", "邮箱或密码不正确（源站返回 401）：" + msg
        else:
            err, detail = "login_failed", msg
        ltx_archive.record_login_result(False, detail)
        logger.warning("[ltx] 账号登录失败: %s", detail)
        return {"ok": False, "error": err, "detail": detail}
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


def ensure_credential() -> dict:
    """凭证临期/过期且已配置账号密码时，尝试自动登录刷新；否则保持现状。

    每日任务在签到/快照前先调用一次，避免「凭证快到期 → 整条自动化链停摆」。
    """
    info = ltx_archive.credential_info()
    acc = ltx_archive.account_info()
    if info.get("configured") and not info.get("needs_renew"):
        return {"ok": True, "action": "none", "credential": info}
    if not acc.get("auto_login"):
        return {
            "ok": bool(info.get("configured")),
            "action": "none",
            "credential": info,
            "reason": "no_account",
        }
    res = login_now()
    return {
        "ok": bool(res.get("ok")),
        "action": "auto_login",
        "login": res,
        "credential": res.get("credential") or ltx_archive.credential_info(),
    }
