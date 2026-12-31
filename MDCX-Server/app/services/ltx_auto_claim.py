"""LTX 账号任务：每日签到、按当日额度领取下载链接（定时任务 / 手动领取共用）。

2026-12-29 源站改版：
- 目录接口只返回 resources 元数据，真实下载链接须 POST /api/resources/claim 领取；
- 每日额度按账号等级（tier）计算：Lv.1=120、Lv.2=240、Lv.3=480 … Lv.6 不限；
- 等级靠贡献值升级（每日签到 / 提交资源 / 资源反馈等），签到无需人机验证；
- 领取接口额度耗尽时会在 TLS 握手阶段返回 429，客户端会退避重试多轮，所以先用
  /api/auth/me 确认当日额度，已用尽直接跳过，不请求领取接口。
"""
from __future__ import annotations

import datetime
import logging

from app.services import ltx_archive
from app.services.ltx_remote import LtxAuthError, LtxClient, LtxQuotaError, ORIGIN
from app.services.proxy_manager import get_effective_proxy_url

logger = logging.getLogger(__name__)


def checkin_daily() -> dict:
    """每日签到（+贡献值，长期提升账号等级/每日领取额度）；已签到会安全返回。"""
    cookie = ltx_archive.credential_value()[0]
    if not cookie:
        return {"ok": False, "error": "no_credential"}
    proxy = get_effective_proxy_url(url=ORIGIN + "/api/items")
    client = LtxClient(cookie, proxy, timeout=30)
    try:
        res = client._post_json("/api/auth/checkin", {})
    except Exception as e:  # noqa: BLE001
        logger.warning("[ltx] 每日签到失败: %s: %s", type(e).__name__, str(e)[:160])
        try:
            ltx_archive.write_account_cache(checkin={
                "ok": False, "error": str(e)[:200],
                "at": datetime.datetime.now().isoformat(timespec="seconds"),
            })
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": str(e)[:200]}
    finally:
        client.close()
    contrib = res.get("contribution") or {}
    out = {
        "ok": bool(res.get("ok")),
        "already": bool(res.get("alreadyCheckedIn")),
        "day": res.get("day"),
        "score": contrib.get("score"),
        "checkins": contrib.get("checkins"),
        "quota": res.get("resourceQuota") or {},
    }
    try:
        ltx_archive.write_account_cache(checkin={
            **out, "at": datetime.datetime.now().isoformat(timespec="seconds"),
        })
    except Exception:  # noqa: BLE001
        pass
    return out


def account_info() -> dict:
    """读取当前账号等级/贡献值/当日额度（只读）。"""
    cookie = ltx_archive.credential_value()[0]
    if not cookie:
        return {}
    proxy = get_effective_proxy_url(url=ORIGIN + "/api/items")
    client = LtxClient(cookie, proxy, timeout=30)
    try:
        me = client._get_json("/api/auth/me")
        try:
            contrib = (me or {}).get("contribution") or {}
            ltx_archive.write_account_cache(account={
                "authenticated": bool((me or {}).get("authenticated")),
                "email": (me or {}).get("email"),
                "tier": ((me or {}).get("resourceQuota") or {}).get("tier"),
                "quota": (me or {}).get("resourceQuota") or {},
                "score": contrib.get("score"),
                "checkins": contrib.get("checkins"),
                "checkedInToday": bool(contrib.get("checkedInToday")),
                "at": datetime.datetime.now().isoformat(timespec="seconds"),
            })
        except Exception:  # noqa: BLE001
            pass
        return me
    except Exception as e:  # noqa: BLE001
        logger.debug("[ltx] 读取账号信息失败: %s", e)
        return {}
    finally:
        client.close()


def claim_links_auto(
    items: list[dict] | None = None,
    limit: int = 2000,
    *,
    strict: bool = False,
) -> dict:
    """领取下载链接并写回 ltx.db；额度用尽 / 无凭证 / 无可领项时安全返回。

    Parameters
    ----------
    items: 显式指定 ``[{"code": "...", "resourceId": "..."}]``；为空则自动挑
           「本地缺失 + 有 resources 但尚无 link」的条目。
    limit: 自动挑选时的最大条数（实际受账号当日剩余额度限制，不写死 120，
           账号升级后自动按新额度领取）。
    strict: True 时把 LtxQuotaError / LtxAuthError 原样抛出，供 HTTP 路由转成
            429 / 401；False 时吞掉异常并返回 ``{"ok": False, "error": ...}``，
            供快照刷新和定时任务容错调用。
    """
    try:
        limit = max(1, int(limit or 120))
    except (TypeError, ValueError):
        limit = 120

    quota = ltx_archive.read_claim_status().get("quota") or {}
    today = datetime.datetime.now().date().isoformat()
    remain = quota.get("remaining")
    # 本地已知当天额度用尽：直接跳过，连握手都不发（避免无谓的 429）
    if quota.get("day") == today and isinstance(remain, int) and remain <= 0:
        return {"ok": True, "count": 0, "skipped": "quota_exhausted", "quota": quota}

    cookie = ltx_archive.credential_value()[0]
    if not cookie:
        return {"ok": False, "count": 0, "error": "no_credential", "quota": quota}

    proxy = get_effective_proxy_url(url=ORIGIN + "/api/items")
    client = None
    try:
        client = LtxClient(cookie, proxy, timeout=60)
        # 先确认当日额度/等级；与领取复用同一会话，避免握手限流（1 次/分钟）
        try:
            me = client._get_json("/api/auth/me")
            q2 = (me or {}).get("resourceQuota") or {}
            if isinstance(q2, dict) and q2.get("limit") is not None:
                quota = q2
        except LtxAuthError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug("[ltx] 读取账号额度失败，使用本地缓存: %s", e)

        remain = quota.get("remaining")
        if quota.get("day") == today and isinstance(remain, int) and remain <= 0:
            return {"ok": True, "count": 0, "skipped": "quota_exhausted", "quota": quota}

        if not items:
            cap = limit
            if isinstance(remain, int) and remain > 0:
                cap = min(limit, remain)
            elif isinstance(quota.get("limit"), int):
                cap = min(limit, quota["limit"])
            items = ltx_archive.claimable_items(cap)
        if not items:
            return {"ok": True, "count": 0, "skipped": "nothing_to_claim", "quota": quota}

        res = client.claim_resources(items)
    except LtxQuotaError as e:
        ltx_archive.record_claim_result(e.quota, 0, str(e))
        if strict:
            raise
        logger.warning("[ltx] 自动领取额度耗尽: %s", e)
        return {"ok": False, "count": 0, "error": str(e), "quota": e.quota}
    except LtxAuthError as e:
        ltx_archive.record_claim_result(None, 0, str(e))
        if strict:
            raise
        logger.warning("[ltx] 自动领取凭证失效: %s", e)
        return {"ok": False, "count": 0, "error": str(e), "quota": quota}
    except Exception as e:  # noqa: BLE001
        ltx_archive.record_claim_result(None, 0, str(e))
        if strict:
            raise
        logger.warning("[ltx] 自动领取失败: %s: %s", type(e).__name__, e)
        return {"ok": False, "count": 0, "error": str(e), "quota": quota}
    finally:
        if client is not None:
            client.close()

    n = ltx_archive.apply_claimed_links(res.get("results") or [])
    q = res.get("quota") or quota
    ltx_archive.record_claim_result(q, n)
    return {"ok": True, "count": n, "requested": len(items), "quota": q}
