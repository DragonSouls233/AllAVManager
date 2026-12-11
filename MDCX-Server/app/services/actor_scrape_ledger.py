"""演员资料刮削台账（冷却期 + 轮转）。

背景（2026-12-04）
------------------
批量补资料按「核心字段任一为空」选人，并按作品数排序取前 N。问题：
  ① 很多演员（如 涼宮遙香/宮下玲奈/竹内有紀）在 AV联盟 根本没有条目，
     每次抓都是 0 新增，字段永远补不齐 ⇒ 每轮都还是这同一批，
     候选池 454 人里前 50 永远是同一批，新演员永远轮不到；
  ② 用户实测「跑 50 次都是已经刮过的 50 个，新的一个没加」。

解法：记一份台账，按「上次抓取时间 + 是否抓到新字段」判定冷却期。
  - 抓到新字段 → 冷却 rescrape_interval_days（默认 30 天）
  - 一个字段都没抓到 → 冷却 no_new_fields_retry_days（默认 90 天）
批量/自动扫描选人时跳过冷却中的演员，并按「从未抓过 → 抓得最久」排序轮转。

存储：`data/cooldown/actor_profile_ledger.json`，形如
    {"jav:98": {"t": 1764800000, "n": 2}}
不做数据库迁移（6 个模块库各加列风险高、收益低）。
配置：`data/config/actor_profile.json`
    {"rescrape_interval_days": 30, "no_new_fields_retry_days": 90}
环境变量 DMCX_ACTOR_RESCRAPE_DAYS / DMCX_ACTOR_RETRY_DAYS 可覆盖。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_DEF_INTERVAL_DAYS = 30
_DEF_FAIL_DAYS = 90

_lock = threading.Lock()
_cache: dict = {"mtime": 0.0, "data": {}}
_settings_cache: dict = {"mtime": -1.0, "data": None}


def _data_dir() -> Path:
    try:
        from app.config.manager import get_config_manager

        return Path(get_config_manager().computed.data_dir)
    except Exception:
        return Path(os.environ.get("MDCX_DATA_DIR") or "data")


def ledger_path() -> Path:
    return _data_dir() / "cooldown" / "actor_profile_ledger.json"


def _settings_path() -> Path:
    return _data_dir() / "config" / "actor_profile.json"


def settings() -> dict:
    """冷却天数配置（带 mtime 缓存，改文件即生效，不用重启）。"""
    p = _settings_path()
    try:
        mt = p.stat().st_mtime
    except OSError:
        mt = 0.0
    if _settings_cache["mtime"] == mt and _settings_cache["data"] is not None:
        return _settings_cache["data"]

    data = {
        "rescrape_interval_days": _DEF_INTERVAL_DAYS,
        "no_new_fields_retry_days": _DEF_FAIL_DAYS,
    }
    if mt:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            for k in data:
                v = raw.get(k)
                if v not in (None, ""):
                    data[k] = max(0, int(v))
        except Exception as e:
            logger.debug(f"读取 actor_profile.json 失败，用默认值: {e}")
    # 环境变量优先
    for env, key in (("MCDX_ACTOR_RESCRAPE_DAYS", "rescrape_interval_days"),
                     ("MCDX_ACTOR_RETRY_DAYS", "no_new_fields_retry_days")):
        v = os.environ.get(env)
        if v and v.strip().isdigit():
            data[key] = max(0, int(v.strip()))

    _settings_cache.update(mtime=mt, data=data)
    return data


def _load() -> dict:
    p = ledger_path()
    try:
        mt = p.stat().st_mtime
    except OSError:
        return {}
    if _cache["mtime"] == mt:
        return _cache["data"]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception as e:
        logger.debug(f"台账读取失败，按空处理: {e}")
        data = {}
    _cache.update(mtime=mt, data=data)
    return data


def _save(data: dict) -> None:
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, p)
    try:
        _cache.update(mtime=p.stat().st_mtime, data=data)
    except OSError:
        pass


def _key(module: str, actor_id) -> str:
    return f"{module}:{actor_id}"


def last_attempt(module: str, actor_id) -> float:
    """上次抓取时间戳；从未抓过返回 0。"""
    rec = _load().get(_key(module, actor_id))
    if not rec:
        return 0.0
    try:
        return float(rec.get("t") or 0)
    except (TypeError, ValueError):
        return 0.0


def is_cooling(module: str, actor_id, now: Optional[float] = None) -> bool:
    """是否仍在冷却期（可跳过）。"""
    rec = _load().get(_key(module, actor_id))
    if not rec:
        return False
    s = settings()
    try:
        got_new = int(rec.get("n") or 0) > 0
    except (TypeError, ValueError):
        got_new = False
    # 显式冷却天数优先（如 not_found 用较短的 7 天，等源站哪天补上条目还能再试）
    if rec.get("d") is not None:
        try:
            days = int(rec["d"])
        except (TypeError, ValueError):
            days = 0
    else:
        days = s["rescrape_interval_days"] if got_new else s["no_new_fields_retry_days"]
    if days <= 0:
        return False
    try:
        ts = float(rec.get("t") or 0)
    except (TypeError, ValueError):
        return False
    return (now or time.time()) - ts < days * 86400


def mark(module: str, actor_id, new_fields: int = 0, days: Optional[int] = None) -> None:
    """记一次刮削：new_fields 为本次实际写入的字段数（0 = 白抓）。

    days 显式指定冷却天数（None = 按配置，抓到新字段 30 天 / 零新增 90 天）。
    """
    with _lock:
        data = dict(_load())
        rec = {"t": int(time.time()), "n": int(new_fields)}
        if days is not None:
            rec["d"] = max(0, int(days))
        data[_key(module, actor_id)] = rec
        try:
            _save(data)
        except Exception as e:
            logger.warning(f"台账写入失败（不影响刮削结果）: {e}")


def mark_many(module: str, items: list[tuple]) -> None:
    """批量记一次：items = [(actor_id, new_fields), ...]"""
    if not items:
        return
    with _lock:
        data = dict(_load())
        now = int(time.time())
        for actor_id, n in items:
            data[_key(module, actor_id)] = {"t": now, "n": int(n or 0)}
        try:
            _save(data)
        except Exception as e:
            logger.warning(f"台账批量写入失败: {e}")


def stats(module: Optional[str] = None) -> dict:
    data = _load()
    prefix = f"{module}:" if module else ""
    keys = [k for k in data if k.startswith(prefix)]
    now = time.time()
    cooling = sum(1 for k in keys if is_cooling(k.split(":")[0], k.split(":", 1)[1], now))
    return {"total": len(keys), "cooling": cooling, "settings": settings()}
