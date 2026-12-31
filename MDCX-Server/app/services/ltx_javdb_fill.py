"""JAVDB LTX 磁力补进 LTX 补全库（2026-12-29）。

用户诉求：
  - 优先补「本地已收很多、缺口小」的演员（拥有率 have/total 越高越优先，如 105/109 > 99/109 > 69/96）；
  - JAVDB 里其实也有带 ``LTX`` 标记的破解磁力（如 ``IPZZ-079-LTX.无码破解.LTX模型破解.torrent``），
    查到后写进 LTX 补全库（``ltx_items.links_json``），不消耗 LTX 源站每日领取额度；
  - 只补「库内还没有下载链接、且本地还没有该片」的作品，绝不覆盖/清空已有链接。

防风控与防串号：
  - 走 JavDB App 登录态客户端（``create_app_client_from_config(health_check=False)``）；
  - 番号经 ``reverse_code_check`` 校验一致才取磁力，且磁力名必须带独立的 ``LTX`` 标记；
  - 每条间隔默认 0.8s；查过但没有 LTX 磁力的番号写入 miss 缓存（3 天 TTL），避免每天重复白查；
    网络/接口异常不写入 miss 缓存，下次仍可重试。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_STATE_FILE = "_javdb_fill_state.json"
MISS_TTL_SECONDS = 3 * 86400
_LTX_TAG_RE = re.compile(r"(?<![a-z0-9])ltx(?![a-z0-9])", re.I)

_RUN_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _state_path() -> Path:
    from app.services import ltx_archive

    return ltx_archive.archive_dir() / _STATE_FILE


def _prune_miss(miss: dict, now_ts: float | None = None) -> dict:
    now_ts = time.time() if now_ts is None else now_ts
    out = {}
    for k, v in (miss or {}).items():
        try:
            ts = float(v)
        except Exception:  # noqa: BLE001
            continue
        if now_ts - ts < MISS_TTL_SECONDS:
            out[k] = ts
    return out


def _load_state() -> dict:
    base = {
        "running": False,
        "checked": 0,
        "added": 0,
        "total": 0,
        "current_code": "",
        "last_run_at": "",
        "last_finished_at": "",
        "last_checked": 0,
        "last_added": 0,
        "total_added_all": 0,
        "last_error": "",
        "recent_added": [],
        "miss": {},
    }
    p = _state_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8") or "{}")
            if isinstance(data, dict):
                base.update(data)
        except Exception as e:  # noqa: BLE001
            logger.warning("[ltx-javdb-fill] 读取状态失败: %s", e)
    base["miss"] = _prune_miss(base.get("miss") or {})
    if not isinstance(base.get("recent_added"), list):
        base["recent_added"] = []
    return base


def _save_state(state: dict) -> None:
    p = _state_path()
    tmp = p.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ltx-javdb-fill] 保存状态失败: %s", e)


def _javdb_ban_info() -> dict:
    try:
        from app.services.javdb_app_client import read_ban_state
        return read_ban_state()
    except Exception:  # noqa: BLE001
        return {"active": False, "remaining_seconds": 0}


def status() -> dict:
    """给前端的状态（不返回大体积 miss 字典）。``running`` 以当前进程锁为准。"""
    st = _load_state()
    miss_count = len(st.get("miss") or {})
    st.pop("miss", None)
    st["running"] = _RUN_LOCK.locked()
    st["miss_cached"] = miss_count
    st["javdb_ban"] = _javdb_ban_info()
    return st


class _LookupFailedError(Exception):
    """查询请求本身失败（非空结果），禁止记入 miss 缓存。"""


class _FatalJavdbStopError(Exception):
    """JAVDB 风控/封号/429 限流，立即停止整轮补链保护账号。"""


def _magnet_field(m: Any, key: str, default: Any = None) -> Any:
    if isinstance(m, dict):
        return m.get(key, default)
    return getattr(m, key, default)


def is_ltx_magnet_name(name: str) -> bool:
    """磁力名称是否带 LTX 标记（如 ``xxx-LTX.无码破解`` 或 ``LTX模型破解``）。"""
    return bool(_LTX_TAG_RE.search(str(name or "")))


def pick_ltx_magnets(magnets: list, max_links: int = 3) -> list[str]:
    """从磁力列表筛出 LTX 磁力，按清晰度/大小排序后返回前 ``max_links`` 条磁力 URI。"""
    ltx = [m for m in (magnets or []) if is_ltx_magnet_name(_magnet_field(m, "name", ""))]
    if not ltx:
        return []
    ltx.sort(
        key=lambda m: (
            bool(_magnet_field(m, "cnsub", False)),
            bool(_magnet_field(m, "hd", False)),
            int(_magnet_field(m, "size", 0) or 0),
            int(_magnet_field(m, "files_count", 0) or 0),
        ),
        reverse=True,
    )
    uris: list[str] = []
    for m in ltx:
        uri = str(_magnet_field(m, "magnet_uri", "") or "").strip()
        if not uri:
            h = str(_magnet_field(m, "hash", "") or "").strip()
            if h:
                uri = f"magnet:?xt=urn:btih:{h}"
        if uri.startswith("magnet:") and uri not in uris:
            uris.append(uri)
        if len(uris) >= max(1, max_links):
            break
    return uris


async def find_ltx_links_for_code(client: Any, code: str, max_links: int = 3) -> list[str]:
    """查单个番号在 JAVDB 的 LTX 磁力。

    只有查询明确成功时才返回列表（``[]`` 代表真没有 LTX 磁力）；请求报错/限流/封号
    一律抛异常，防止把「接口失败」误判成「没有磁力」写进 miss 缓存。
    """
    from app.utils.code_verify import reverse_code_check

    def _err_state() -> tuple[str | None, int | None]:
        return (
            getattr(client, "last_error_action", None),
            getattr(client, "last_error_http", None),
        )

    def _check_fatal(act, http_code):
        if act == "BannedUser" or http_code == 429 or act in ("TooManyRequests", "RateLimit"):
            raise _FatalJavdbStopError(f"JAVDB 风控/封禁/限流（action={act} http={http_code}），立即停止保护账号")

    if hasattr(client, "last_error_action"):
        client.last_error_action = None
    if hasattr(client, "last_error_http"):
        client.last_error_http = None

    mv = await client.search_movie(code)
    act, hc = _err_state()
    _check_fatal(act, hc)
    if mv is None:
        if act or hc:
            raise _LookupFailedError(f"搜索失败: action={act} http={hc}")
        return []
    mv_id = _magnet_field(mv, "id", "")
    mv_num = _magnet_field(mv, "number", "")
    if not mv_id or not mv_num:
        return []
    ok, _, _ = reverse_code_check(code, mv_num)
    if not ok:
        logger.info("[ltx-javdb-fill] 番号不一致跳过: 期望 %s，JAVDB 返回 %s", code, mv_num)
        return []

    if hasattr(client, "last_error_action"):
        client.last_error_action = None
    if hasattr(client, "last_error_http"):
        client.last_error_http = None
    mags = await client.get_magnets(mv_id)
    act, hc = _err_state()
    _check_fatal(act, hc)
    if not mags and (act or hc):
        raise _LookupFailedError(f"磁力接口失败: action={act} http={hc}")
    return pick_ltx_magnets(mags, max_links=max_links)


def _broad_candidates(priority_first: list[dict], pool_limit: int) -> list[dict]:
    """优先级缺口演员作品在前；其后补充库内所有其他无链接作品（含本地已收的），实现全库合并。"""
    from app.services import ltx_archive

    out = list(priority_first)
    seen = {str(x["code"]) for x in out}
    if len(out) >= pool_limit:
        return out[:pool_limit]
    ltx_archive.init_db()
    c = ltx_archive._conn()
    try:
        rows = c.execute(
            "SELECT code, primary_actor FROM ltx_items "
            "WHERE links_json IS NULL OR links_json IN ('', '[]') ORDER BY code"
        ).fetchall()
    finally:
        c.close()
    for code, actor in rows:
        if code and str(code) not in seen:
            seen.add(str(code))
            out.append({"code": str(code), "actor": actor or "", "resourceId": ""})
            if len(out) >= pool_limit:
                break
    return out


async def run_once(max_items: int = 40, interval: float = 2.5, client: Any = None) -> dict:
    """慢速跑一轮 JAVDB LTX 补链（并发重入直接跳过；默认间隔 2.5s/部）。"""
    if not _RUN_LOCK.acquire(blocking=False):
        return {"ok": False, "skipped": "running", "status": status()}

    own_client = client is None
    st = _load_state()
    checked = 0
    added = 0
    errors = 0
    consecutive_errors = 0
    blocked_now = _javdb_ban_info()
    if blocked_now.get("active"):
        mins = max(1, int(blocked_now.get("remaining_seconds", 0) // 60))
        msg = f"JAVDB 账号封禁冷却中（剩约 {mins} 分钟），为保护账号暂停补链"
        st.update({"last_error": msg, "last_finished_at": _now_iso(), "running": False})
        _save_state(st)
        _RUN_LOCK.release()
        return {"ok": False, "blocked": True, "error": msg, "added": 0, "checked": 0}
    try:
        max_items = max(1, min(int(max_items or 40), 2000))
        from app.services import ltx_archive

        pool_size = min(15000, max(max_items * 5, 300))
        prio = ltx_archive.priority_unlinked_items(limit=pool_size, require_resources=False)
        candidates = _broad_candidates(prio, pool_size)
        miss = st.get("miss") or {}
        todo = [
            x for x in candidates
            if ltx_archive.norm_ltx_code(x["code"]) not in miss
        ][:max_items]

        st.update({
            "running": True,
            "checked": 0,
            "added": 0,
            "total": len(todo),
            "current_code": "",
            "last_run_at": _now_iso(),
            "last_error": "",
        })
        _save_state(st)

        if own_client:
            from app.services.javdb_app_client import create_app_client_from_config

            client = await create_app_client_from_config(health_check=False)
        if hasattr(client, "has_credentials") and not client.has_credentials():
            st.update({
                "running": False,
                "last_error": "JAVDB App 未配置登录凭据，无法查询磁力",
                "last_finished_at": _now_iso(),
            })
            _save_state(st)
            return {"ok": False, "error": st["last_error"], "added": 0, "checked": 0}

        stopped_by_ban = False
        for idx, item in enumerate(todo):
            code = str(item["code"])
            norm_code = ltx_archive.norm_ltx_code(code)
            st["current_code"] = code
            uris: list[str] = []
            try:
                uris = await find_ltx_links_for_code(client, code)
                consecutive_errors = 0
                if uris:
                    if ltx_archive.merge_links_by_code(code, uris):
                        added += 1
                        st["recent_added"] = (
                            [{
                                "code": code,
                                "actor": item.get("actor") or "",
                                "magnet_name_hint": uris[0][:80],
                                "count": len(uris),
                                "at": _now_iso(),
                            }] + (st.get("recent_added") or [])
                        )[:30]
                else:
                    # 仅确认请求成功且没有 LTX 磁力 → 才记 3 天 miss 缓存
                    miss[norm_code] = time.time()
                checked += 1
            except _FatalJavdbStopError as e:
                st["last_error"] = str(e)[:200]
                logger.warning("[ltx-javdb-fill] %s", st["last_error"])
                stopped_by_ban = True
                break
            except Exception as e:  # noqa: BLE001
                errors += 1
                consecutive_errors += 1
                logger.warning("[ltx-javdb-fill] 查询 %s 异常: %s", code, str(e)[:160])
                if consecutive_errors >= 5:
                    st["last_error"] = f"连续 {consecutive_errors} 次请求异常，为保护账号提前中止（最后：{str(e)[:100]}）"
                    break
                if interval > 0:
                    await asyncio.sleep(max(interval, 10.0))  # 异常时额外退避

            st["checked"] = checked
            st["added"] = added
            if (idx % 2 == 0) or uris:
                _save_state(st)
            if interval > 0 and idx < len(todo) - 1:
                await asyncio.sleep(interval)

        st["miss"] = _prune_miss(miss)
        st.update({
            "running": False,
            "checked": checked,
            "added": added,
            "last_checked": checked,
            "last_added": added,
            "total_added_all": int(st.get("total_added_all") or 0) + added,
            "last_finished_at": _now_iso(),
            "current_code": "",
        })
        _save_state(st)
        logger.info(
            "[ltx-javdb-fill] 本轮完成：检查 %s 部，补入链接 %s 部（异常 %s 次）",
            checked, added, errors,
        )
        return {
            "ok": (not stopped_by_ban) and not (checked == 0 and errors > 0),
            "checked": checked,
            "added": added,
            "errors": errors,
            "stopped_by_ban": stopped_by_ban,
            "error": st.get("last_error") or "",
            "total_added_all": st["total_added_all"],
        }
    except Exception as e:  # noqa: BLE001
        logger.exception("[ltx-javdb-fill] 运行失败")
        st["running"] = False
        st["last_error"] = str(e)[:200]
        st["last_finished_at"] = _now_iso()
        _save_state(st)
        return {"ok": False, "error": str(e)[:200], "checked": checked, "added": added}
    finally:
        if own_client and client is not None and hasattr(client, "close"):
            try:
                await client.close()
            except Exception:  # noqa: BLE001
                pass
        _RUN_LOCK.release()


def run_sync(max_items: int = 40, interval: float = 2.5) -> dict:
    return asyncio.run(run_once(max_items=max_items, interval=interval))


def start_background(max_items: int = 40) -> dict:
    """后台线程跑一轮，立即返回。已在运行则返回 ``started: False``；封禁冷却中直接拦截。"""
    if _RUN_LOCK.locked():
        return {"ok": True, "started": False, "running": True, "status": status()}
    bs = _javdb_ban_info()
    if bs.get("active"):
        mins = max(1, int(bs.get("remaining_seconds", 0) // 60))
        msg = f"JAVDB 账号封禁冷却中（剩约 {mins} 分钟），为保护账号暂不执行补链"
        st = _load_state()
        st.update({"last_error": msg, "running": False})
        _save_state(st)
        return {"ok": False, "blocked": True, "started": False, "running": False, "error": msg, "status": status()}

    def _worker():
        run_sync(max_items=max_items)

    t = threading.Thread(target=_worker, name="ltx-javdb-fill", daemon=True)
    t.start()
    # 给工作线程一点时间把 running 状态落到状态文件（status() 本身也看锁）
    time.sleep(0.05)
    return {"ok": True, "started": True, "running": True, "status": status()}
