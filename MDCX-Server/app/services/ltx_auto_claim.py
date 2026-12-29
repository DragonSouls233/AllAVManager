"""LTX 按需领取下载链接的公共入口（快照刷新 / 手动领取 / 每日定时任务共用）。

2026-12-29 源站改版：目录接口（GET /api/items 与 POST /api/items/query）只返回
resources 元数据（id/name/type/size），真实下载链接须逐个 POST /api/resources/claim
领取，按账号等级限制每日额度（当前 tier=1，120 条/天，00:00 重置）。

注意：领取接口在额度耗尽时会在 TLS 握手阶段返回 429，客户端会退避重试多轮，
所以这里先读本地额度状态，已用尽直接跳过，不请求源站。
"""
from __future__ import annotations

import datetime
import logging

from app.services import ltx_archive
from app.services.ltx_remote import LtxAuthError, LtxClient, LtxQuotaError, ORIGIN
from app.services.proxy_manager import get_effective_proxy_url

logger = logging.getLogger(__name__)


def claim_links_auto(
    items: list[dict] | None = None,
    limit: int = 120,
    *,
    strict: bool = False,
) -> dict:
    """领取下载链接并写回 ltx.db；额度用尽 / 无凭证 / 无可领项时安全返回。

    Parameters
    ----------
    items: 显式指定 ``[{"code": "...", "resourceId": "..."}]``；为空则自动挑
           「本地缺失 + 有 resources 但尚无 link」的条目。
    limit: 自动挑选时的最大条数（上限 120）。
    strict: True 时把 LtxQuotaError / LtxAuthError 原样抛出，供 HTTP 路由转成
            429 / 401；False 时吞掉异常并返回 ``{"ok": False, "error": ...}``，
            供快照刷新和定时任务容错调用。
    """
    try:
        limit = max(1, min(int(limit or 60), 120))
    except (TypeError, ValueError):
        limit = 60

    status = ltx_archive.read_claim_status()
    quota = status.get("quota") or {}
    today = datetime.datetime.now().date().isoformat()
    remain = quota.get("remaining")
    if quota.get("day") == today and isinstance(remain, int) and remain <= 0:
        return {"ok": True, "count": 0, "skipped": "quota_exhausted", "quota": quota}

    cookie = ltx_archive.credential_value()[0]
    if not cookie:
        return {"ok": False, "count": 0, "error": "no_credential", "quota": quota}

    if not items:
        cap = limit
        if isinstance(remain, int) and remain > 0:
            cap = min(limit, remain)
        items = ltx_archive.claimable_items(cap)
    if not items:
        return {"ok": True, "count": 0, "skipped": "nothing_to_claim", "quota": quota}

    proxy = get_effective_proxy_url(url=ORIGIN + "/api/items")
    client = LtxClient(cookie, proxy, timeout=60)
    try:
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
        client.close()

    n = ltx_archive.apply_claimed_links(res.get("results") or [])
    q = res.get("quota") or quota
    ltx_archive.record_claim_result(q, n)
    return {"ok": True, "count": n, "requested": len(items), "quota": q}
