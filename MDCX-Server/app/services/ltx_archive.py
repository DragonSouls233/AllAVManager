# -*- coding: utf-8 -*-
"""LTX 线上资源库本地镜像（SQLite + 封面/头像文件 + 按演员归档）。

目录：<安装根>/ltx_archive（与 data/ 平级的独立新文件夹）
  - ltx.db                     : 作品(ltx_items) + 演员头像(ltx_avatars)
  - covers/<演员>/<CODE>.jpg   : 封面（按演员分文件夹）
  - avatars/<演员>.jpg          : 演员头像
  - by_actor/<演员>.json/.txt   : 每个演员的 番号+标题+下载链接

要点：
  * 按 code UPSERT（增量，不整包重写）；
  * primary_actor = actors[0]，用于"一个作品归一个演员"（对齐线上库的演员分类）；
  * 服务端计算 本地已拥有/缺失，前端只拉需要的；
  * 封面/头像后台限并发下载，可断点续（跳过已存在）。
"""
from __future__ import annotations

import datetime
import json
import logging
import re
import sqlite3
import threading
from pathlib import Path

# 2026-11-06：只读查询统一走语句级超时（timeout=10 只是锁等待，管不住慢 SQL）。
from app.utils.sqlite_ro import connect_ro, fetch_all

logger = logging.getLogger(__name__)

_dl_lock = threading.Lock()
_downloading = False

_CODE_RE = re.compile(r"[^A-Z0-9\-_.]")
_NAME_RE = re.compile(r'[\\/:*?"<>|]')

# 2026-12-02 站点改版新增列（(列名, SQLite 类型)），init_db 逐列 ALTER 兼容存量库。
_NEW_ITEM_COLUMNS: tuple[tuple[str, str], ...] = (
    ("title_ja", "TEXT"),          # 日文原标题（title 列仍存中文，保持旧前端不变）
    # 站点 shot 是「精灵图/雪碧图」：一张拼接长图，前端按固定常量切成 2 列 N 行预览帧
    ("shot", "TEXT"),
    ("resources_json", "TEXT"),    # 完整多资源数组：[{link,type,size,added_at},...]
    ("genres_json", "TEXT"),       # 站点原始题材 ID：['c5=18',...]
    ("genres_zh", "TEXT"),         # 由顶层映射翻译后的中文题材：['中出',...]
    ("director", "TEXT"),
    ("size_bytes", "INTEGER"),
    ("added_at", "TEXT"),
    ("javdb_url", "TEXT"),
    ("score_raw", "REAL"),
    ("votes", "INTEGER"),
    ("comments", "INTEGER"),
)


def _as_int(v) -> int | None:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _as_float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _genre_zh(genres, genres_map: dict | None) -> list[str]:
    """把站点题材 ID 列表翻成中文名（映射缺失时跳过，不猜）。

    站点顶层 ``genres`` 形如 ``{ "c5=18": ["中出","Creampie","中出し"], ... }``；
    item.genres 是 ID 字符串数组。兼容 dict/字符串两种入参。
    """
    if isinstance(genres, str):
        try:
            genres = json.loads(genres)
        except Exception:  # noqa: BLE001
            genres = []
    if not isinstance(genres, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for g in genres:
        key, zh = str(g or ""), ""
        if isinstance(g, dict):
            key = str(g.get("id") or g.get("code") or g.get("key") or "")
            zh = str(g.get("zh") or g.get("name") or g.get("label") or "")
        if not zh:
            m = (genres_map or {}).get(key)
            if isinstance(m, (list, tuple)) and m:
                zh = str(m[0] or "")
            elif isinstance(m, dict):
                zh = str(m.get("zh") or m.get("name") or m.get("label") or "")
        if zh and zh not in seen:
            seen.add(zh)
            out.append(zh)
    return out


def _safe_code(v: str) -> str:
    return _CODE_RE.sub("_", str(v or "").upper())


def _safe_name(v: str) -> str:
    s = _NAME_RE.sub("_", str(v or "").strip())
    return s or "_"


def archive_dir() -> Path:
    from app.config.manager import DATA_DIR

    d = Path(DATA_DIR).parent / "ltx_archive"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ============================================================
# LTX 站点验证凭证（ltx_pass）管理 —— 单一真源
# ------------------------------------------------------------
# 2026-11-12：源站对 /api/* 加了 Cloudflare Turnstile gate，验证通过后
# POST /api/verify 下发 HttpOnly 的 ltx_pass（值内嵌 13 位毫秒时间戳=到期时间，
# 实测约 7 天）。**实测站点在后续请求里不会 Set-Cookie 续签**，所以到期只能
# 重新从浏览器导出一次。能自动化的部分是：
#   * 每次同步自动读取注入，保存后立即生效（热读文件）、无需重启；
#   * 页头显示到期日/剩余天数，剩余 ≤3 天预警，过期时同步失败原因直说；
#   * 用户在 LTX 补全页自助粘贴更新，不必回控制台找运维。
# ============================================================
_LTX_COOKIE_FILE = "_ltx_cookie.txt"
_CF_CLEARANCE_FILE = "_cf_clearance.txt"  # 旧版兼容：通用 CF challenge 凭证
_LTX_PASS_TS_RE = re.compile(r"\.(\d{13})\.")


def credential_path() -> Path:
    return archive_dir() / _LTX_COOKIE_FILE


def _clean_cookie(raw: str) -> str:
    """清洗从 DevTools 直接复制的 Cookie（可能带 ``Cookie:`` 前缀、引号、换行）。

    2026-11-23：手工粘贴常把 cookie 之间的分号误写成空格（如
    ``ltx_c=xxx ltx_pass=yyy``），而下游 ``_seed_cookies`` 按分号切分——
    整串会被当成一个 ltx_c，导致「Cookie 里没有 ltx_pass」。这里统一规范化
    为 ``k=v; k=v``。ltx_pass / ltx_c / cf_clearance 的值均不含空白，安全。
    纯值（无 ``=``）原样保留，交给 ``_wrap_cookie`` 包装。
    """
    s = re.sub(r"^\s*cookie\s*:\s*", "", str(raw or "").strip(), flags=re.I)
    s = " ".join(s.splitlines()).strip().strip('"').strip()
    parts = [p.strip() for p in re.split(r"[;\s]+", s) if p.strip()]
    kv = [p for p in parts if "=" in p]
    if kv:
        s = "; ".join(kv)
    return s


def _wrap_cookie(v: str, legacy: bool = False) -> str:
    """完整串原样返回；单值按来源包装成 ltx_pass= / cf_clearance=。"""
    return v if "=" in v else (("cf_clearance=" if legacy else "ltx_pass=") + v)


def credential_value() -> tuple[str | None, str]:
    """返回 ``(可直接放进 Cookie 头的串, 生效来源)``。

    顺序与旧版 ``jav_routes._ltx_sync_cookie`` 一致：环境变量优先、其次文件。
    环境变量是容器化部署留的口子；页面自助保存写的是 ``_ltx_cookie.txt``。
    """
    import os

    env = os.environ.get("MDCX_LTX_COOKIE")
    if env and env.strip():
        return _wrap_cookie(_clean_cookie(env), False), "env:MDCX_LTX_COOKIE"
    legacy_env = os.environ.get("MDCX_LTX_CF_CLEARANCE")
    if legacy_env and legacy_env.strip():
        return _wrap_cookie(_clean_cookie(legacy_env), True), "env:MDCX_LTX_CF_CLEARANCE"
    for fname, legacy in ((_LTX_COOKIE_FILE, False), (_CF_CLEARANCE_FILE, True)):
        p = archive_dir() / fname
        try:
            if p.exists():
                v = _clean_cookie(p.read_text(encoding="utf-8"))
                if v:
                    return _wrap_cookie(v, legacy), "file:" + fname
        except Exception:
            logger.debug("[ltx] 读凭证文件失败 %s", p, exc_info=True)
    return None, "none"


def credential_info() -> dict:
    """凭证状态（**绝不返回凭证值**，供前端展示与预警）。

    ⚠️ ``expires_at`` 只解析 ``ltx_pass`` 内嵌的到期时间戳，**不代表凭证仍有效**：
    2026-12-02 实测就出现过「剩余 5 天但握手 403 reason=verify」——源站提前作废了
    该值。判断死活的唯一可靠办法是真握手一次（``/ltx-snapshot/credential`` 的
    verify/refresh 路径），这里的时间信息只用于临期提醒。
    """
    value, source = credential_value()
    info = {
        "configured": bool(value),
        "source": source,
        "cookie_names": [],
        "expires_at": "",
        "expires_in_days": None,
        "expired": False,
        "needs_renew": False,   # 过期或剩余 ≤3 天
        "updated_at": "",
        "env_override": source.startswith("env:"),
    }
    if not value:
        info["needs_renew"] = True
        return info
    info["cookie_names"] = [
        p.split("=", 1)[0].strip() for p in value.split(";") if p.strip()
    ]
    m = re.search(r"(?:^|;)\s*ltx_pass=([^;]+)", value)
    if m:
        ts = _LTX_PASS_TS_RE.search(m.group(1).strip())
        if ts:
            try:
                exp = datetime.datetime.fromtimestamp(int(ts.group(1)) / 1000)
                days = (exp - datetime.datetime.now()).total_seconds() / 86400.0
                info["expires_at"] = exp.strftime("%Y-%m-%d %H:%M:%S")
                info["expires_in_days"] = round(days, 1)
                info["expired"] = days <= 0
                # 每日 08:10 有定时同步，留 3 天缓冲，避免周末/出差期间失效
                info["needs_renew"] = days <= 3
            except (ValueError, OverflowError, OSError):
                pass
    try:
        p = credential_path()
        if p.exists():
            info["updated_at"] = datetime.datetime.fromtimestamp(
                p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        pass
    if "ltx_pass" not in info["cookie_names"]:
        # 只有 cf_clearance / ltx_c 的旧凭证对该站的 gate 无效
        info["needs_renew"] = True
    return info


def save_credential(raw: str) -> dict:
    """保存凭证（原子写，避免每日定时任务读到半截文件），返回 ``credential_info()``。

    会**剥掉会话级 cookie**（``SESSION_MANAGED_COOKIES``，如 ``ltx_crypto``）：
    那类值由握手响应下发、且绑定单次会话，用户从浏览器复制过来存进去会造成
    同名 cookie 并存 → ``/api/items`` 428（2026-12-03 实测踩过）。
    """
    from app.services.ltx_remote import SESSION_MANAGED_COOKIES

    v = _clean_cookie(raw)
    if not v:
        raise ValueError("Cookie 内容为空")
    kept, dropped = [], []
    for part in v.split(";"):
        part = part.strip()
        if not part:
            continue
        name = part.split("=", 1)[0].strip()
        if name in SESSION_MANAGED_COOKIES:
            dropped.append(name)
            continue
        kept.append(part)
    v = "; ".join(kept)
    if dropped:
        logger.info("[ltx] 已忽略会话级 cookie %s（由握手自动下发）", dropped)
    names = [p.split("=", 1)[0].strip() for p in v.split(";") if p.strip()]
    if "ltx_pass" not in names:
        if "=" not in v:
            v = "ltx_pass=" + v  # 只贴了 ltx_pass 的值
        else:
            raise ValueError(
                "Cookie 里没有 ltx_pass；请在浏览器 Network 面板复制 "
                "/api/items 请求的完整 Cookie 头"
            )
    # 2026-12-29：「已保存的不要轻易丢失」——用户粘贴新 Cookie 若没带 ltx_u（账号登录
    # 标识）或 cf_clearance，默认沿用旧文件里的值，防止丢掉 ltx_u 导致账号降级成游客
    # （每日额度从 120 掉到 60、自动签到失效）。显式传入同名项则以新值为准。
    kept_names = {p.split("=", 1)[0].strip() for p in v.split(";") if p.strip()}
    old_value, _ = credential_value()
    preserved = []
    if old_value and not str(old_value).startswith("env:"):
        for part in old_value.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            pname = part.split("=", 1)[0].strip()
            if pname in ("ltx_u", "cf_clearance") and pname not in kept_names:
                preserved.append(part)
    if preserved:
        v = v + "; " + "; ".join(preserved)
        logger.info("[ltx] 新凭证未提供的字段已沿用旧值: %s",
                    [x.split("=", 1)[0] for x in preserved])
    p = credential_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(v, encoding="utf-8")
    tmp.replace(p)
    info = credential_info()
    if dropped:
        info["ignored_cookies"] = dropped
    logger.info("[ltx] 验证凭证已更新（页面自助保存，立即生效，无需重启）")
    return info


# ------------------------------------------------------------
# 2026-12-29：LTX 账号密码存储（重点项目自动化，供自动登录刷新凭证用）
#   _ltx_account.json  : {"email","password","updated_at","last_login_at",
#                         "last_login_ok","last_error"}
#   对外只返回 account_info()（绝不含密码）；登录逻辑在 ltx_account.py。
# ------------------------------------------------------------
_LTX_ACCOUNT_FILE = "_ltx_account.json"


def account_path() -> Path:
    return archive_dir() / _LTX_ACCOUNT_FILE


def read_account() -> dict:
    """内部读取账号（**含明文密码**，禁止直接透传给前端）。"""
    p = account_path()
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
    except Exception:
        logger.debug("[ltx] 读取账号文件失败", exc_info=True)
    return {}


def account_info() -> dict:
    """账号配置状态（**绝不返回密码**）。"""
    d = read_account()
    email = str(d.get("email") or "").strip()
    has_pwd = bool(str(d.get("password") or ""))
    return {
        "configured": bool(email and has_pwd),
        "email": email,
        "has_password": has_pwd,
        "auto_login": bool(email and has_pwd),
        "updated_at": d.get("updated_at") or "",
        "last_login_at": d.get("last_login_at") or "",
        "last_login_ok": d.get("last_login_ok"),
        "last_error": d.get("last_error") or "",
    }


def save_account(email: str, password: str | None = None) -> dict:
    """保存/更新 LTX 账号（密码留空表示保持原密码不变）。"""
    email = str(email or "").strip()
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("邮箱格式不正确")
    cur = read_account()
    if password is not None and str(password).strip():
        pwd = str(password).strip()
        if len(pwd) < 8:
            raise ValueError("密码至少 8 位（与源站要求一致）")
    else:
        pwd = str(cur.get("password") or "")
    if not pwd:
        raise ValueError("请填写账号密码")
    data = {
        "email": email,
        "password": pwd,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_login_at": cur.get("last_login_at") or "",
        "last_login_ok": cur.get("last_login_ok"),
        "last_error": "",
    }
    p = account_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    logger.info("[ltx] 账号信息已更新（%s），自动登录可用", email)
    return account_info()


_ACCOUNT_CACHE_FILE = "_account_cache.json"


def account_cache_path() -> Path:
    return archive_dir() / _ACCOUNT_CACHE_FILE


def read_account_cache() -> dict:
    p = account_cache_path()
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
    except Exception:
        pass
    return {}


def write_account_cache(**patch) -> dict:
    """合并写入本地账号/签到状态缓存（仅供前端展示，不请求源站）。"""
    d = read_account_cache()
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(d.get(k), dict):
            d[k] = {**d[k], **v}
        else:
            d[k] = v
    p = account_cache_path()
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        logger.debug("[ltx] 写账号缓存失败", exc_info=True)
    return d


def clear_account() -> dict:
    """清除已保存的账号密码（直接覆盖为空对象，避免文件删除被占用/拦截）。"""
    p = account_path()
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text("{}", encoding="utf-8")
        tmp.replace(p)
    except Exception:
        logger.debug("[ltx] 清空账号文件失败", exc_info=True)
    return account_info()


def record_login_result(ok: bool, error: str = "") -> None:
    """记录最近一次自动登录结果（只写状态，不动账号密码）。"""
    d = read_account()
    if not d:
        return
    d["last_login_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    d["last_login_ok"] = bool(ok)
    d["last_error"] = "" if ok else str(error or "")[:300]
    try:
        p = account_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    except Exception:
        logger.debug("[ltx] 写入登录结果失败", exc_info=True)


def merge_credential_cookie(raw: str) -> dict:
    """把登录响应下发的新 cookie 合并进现有凭证（保留 cf_clearance 等其余项）。"""
    incoming = _clean_cookie(raw)
    pairs = []
    for part in incoming.split(";"):
        part = part.strip()
        if part and "=" in part:
            pairs.append(part)
    if not pairs:
        raise ValueError("没有可合并的 cookie")
    incoming_names = {p.split("=", 1)[0].strip() for p in pairs}
    if "ltx_pass" not in incoming_names:
        raise ValueError("登录响应未下发 ltx_pass，无法更新凭证")
    old = ""
    try:
        p = credential_path()
        if p.exists():
            old = _clean_cookie(p.read_text(encoding="utf-8"))
    except Exception:
        old = ""
    kept = [
        part for part in old.split(";")
        if part.strip() and part.split("=", 1)[0].strip() not in incoming_names
    ]
    merged = "; ".join(kept + pairs)
    return save_credential(merged)


def db_path() -> Path:
    return archive_dir() / "ltx.db"


def covers_root() -> Path:
    d = archive_dir() / "covers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def avatars_dir() -> Path:
    d = archive_dir() / "avatars"
    d.mkdir(parents=True, exist_ok=True)
    return d


def by_actor_dir() -> Path:
    d = archive_dir() / "by_actor"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(db_path()), timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    return c


def init_db() -> None:
    c = _conn()
    try:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS ltx_items(
                code TEXT PRIMARY KEY,
                code_norm TEXT,
                title TEXT,
                actors_json TEXT,
                primary_actor TEXT,
                cover_url TEXT,
                cover_file TEXT,
                cover_source TEXT,
                links_json TEXT,
                release_date TEXT,
                maker TEXT,
                score REAL,
                remote_updated_at TEXT,
                fetched_at TEXT,
                subtitle_url TEXT
            )
            """
        )
        cols = [r[1] for r in c.execute("PRAGMA table_info(ltx_items)").fetchall()]
        if "primary_actor" not in cols:
            c.execute("ALTER TABLE ltx_items ADD COLUMN primary_actor TEXT")
        if "cover_source" not in cols:
            c.execute("ALTER TABLE ltx_items ADD COLUMN cover_source TEXT")
        # 2026-11-12：线上 LTX 站新增「中文SRT字幕下载」，/api/items 每条带 subtitle 直链。
        if "subtitle_url" not in cols:
            c.execute("ALTER TABLE ltx_items ADD COLUMN subtitle_url TEXT")
        # 2026-12-02 站点改版新增字段：多资源、日文原标题、中文题材、导演/大小/评分细项。
        # 全部用 ALTER 追加，存量库零迁移、零数据丢失。
        for col, typ in _NEW_ITEM_COLUMNS:
            if col not in cols:
                c.execute("ALTER TABLE ltx_items ADD COLUMN %s %s" % (col, typ))
        c.execute("CREATE INDEX IF NOT EXISTS idx_ltx_code_norm ON ltx_items(code_norm)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ltx_primary ON ltx_items(primary_actor)")
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS ltx_avatars(
                name TEXT PRIMARY KEY,
                avatar_url TEXT,
                avatar_file TEXT
            )
            """
        )
        # 2026-12-02 片单（对齐站点「片单广场/我的片单」）：本地自建，
        # 与线上账号无关，存的是本地 ltx_items.code 引用。
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS ltx_lists(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                source TEXT DEFAULT 'local',
                remote_id TEXT UNIQUE,
                item_count INTEGER DEFAULT 0,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        lc = [r[1] for r in c.execute("PRAGMA table_info(ltx_lists)").fetchall()]
        for col, typ in (("source", "TEXT DEFAULT 'local'"),
                         ("remote_id", "TEXT"), ("item_count", "INTEGER DEFAULT 0")):
            if col not in lc:
                c.execute("ALTER TABLE ltx_lists ADD COLUMN %s %s" % (col, typ))
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_ltx_lists_remote ON ltx_lists(remote_id)")
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS ltx_list_items(
                list_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                added_at TEXT,
                PRIMARY KEY(list_id, code)
            )
            """
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_ltx_list_items_code ON ltx_list_items(code)")
        c.commit()
    finally:
        c.close()


def upsert_items(items: list[dict], remote_updated_at=None, genres_map: dict | None = None) -> int:
    """按 code 增量写入线上片单。

    2026-12-02：站点改版后新增多资源/日文原题/中文题材等字段。
    ``title`` 列继续存中文（旧前端零改动），日文原题另存 ``title_ja``；
    ``links_json`` 仍只存主链接（复制/播放链路不变），完整资源存 ``resources_json``。

    🔴 2026-12-29 防回归：源站一旦返回 ``metadataIncluded=False`` 的降级响应，
    全量 UPSERT 会把历史已存的所有下载链接覆盖成 ``[]``（正是本次「下载链接
    全部消失」的直接原因）。现改为**链接空值不覆盖旧非空值**，只有源站明确给出
    新链接才更新；修复数据需先跑通 ``POST /api/items/query`` 完整元数据同步。
    """
    init_db()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    c = _conn()
    n = 0
    try:
        # 2026-12-29：预取旧链接/资源做并集与回填，彻底保证「已保存的链接绝不丢」
        codes_in = [
            str(it.get("code") or "").strip() for it in items
            if str(it.get("code") or "").strip()
        ]
        old_map: dict = {}
        for i in range(0, len(codes_in), 500):
            chunk = codes_in[i:i + 500]
            qs = ",".join("?" * len(chunk))
            for r in c.execute(
                "SELECT code, links_json, resources_json FROM ltx_items WHERE code IN (%s)" % qs,
                chunk,
            ):
                old_map[r[0]] = (r[1], r[2])
        for it in items:
            code = str(it.get("code") or "").strip()
            if not code:
                continue
            norm = code.upper()
            actors = it.get("actors") or []
            primary = actors[0] if actors else "(未知演员)"
            raw_genres = it.get("genres") or []
            new_links = list(it.get("links") or [])
            new_resources = [
                dict(r) if isinstance(r, dict) else r for r in (it.get("resources") or [])
            ]
            old = old_map.get(code)
            if old:
                try:
                    old_links = json.loads(old[0] or "[]")
                except Exception:  # noqa: BLE001
                    old_links = []
                for lk in old_links:
                    if lk and lk not in new_links:
                        new_links.append(lk)
                try:
                    old_res = json.loads(old[1] or "[]")
                except Exception:  # noqa: BLE001
                    old_res = []
                old_by_id = {
                    str(r.get("id")): r.get("link") for r in old_res
                    if isinstance(r, dict) and r.get("id") and r.get("link")
                }
                for r in new_resources:
                    if isinstance(r, dict) and not r.get("link") and old_by_id.get(str(r.get("id"))):
                        r["link"] = old_by_id[str(r.get("id"))]
            c.execute(
                """INSERT INTO ltx_items(code, code_norm, title, title_ja, shot, actors_json, primary_actor,
                        cover_url, links_json, resources_json, genres_json, genres_zh, director,
                        release_date, maker, score, score_raw, votes, comments, size_bytes,
                        added_at, javdb_url, remote_updated_at, fetched_at, subtitle_url)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(code) DO UPDATE SET
                        code_norm=excluded.code_norm, title=excluded.title,
                        title_ja=excluded.title_ja, shot=excluded.shot,
                        actors_json=excluded.actors_json, primary_actor=excluded.primary_actor,
                        cover_url=excluded.cover_url,
                        links_json=CASE WHEN excluded.links_json IN ('', '[]')
                                        AND COALESCE(links_json, '') NOT IN ('', '[]')
                                        THEN links_json ELSE excluded.links_json END,
                        resources_json=CASE WHEN excluded.resources_json IN ('', '[]')
                                        AND COALESCE(resources_json, '') NOT IN ('', '[]')
                                        THEN resources_json ELSE excluded.resources_json END,
                        genres_json=excluded.genres_json,
                        genres_zh=excluded.genres_zh, director=excluded.director,
                        release_date=excluded.release_date, maker=excluded.maker, score=excluded.score,
                        score_raw=excluded.score_raw, votes=excluded.votes, comments=excluded.comments,
                        size_bytes=excluded.size_bytes, added_at=excluded.added_at,
                        javdb_url=excluded.javdb_url,
                        remote_updated_at=excluded.remote_updated_at, fetched_at=excluded.fetched_at,
                        subtitle_url=excluded.subtitle_url""",
                (
                    code, norm, it.get("title_zh") or it.get("title") or "",
                    str(it.get("title") or ""),  # 站点 title = 日文原题
                    str(it.get("shot") or "").strip(),  # 预览精灵图 URL
                    json.dumps(actors, ensure_ascii=False), primary,
                    it.get("cover") or "",                     json.dumps(new_links, ensure_ascii=False),
                    json.dumps(new_resources, ensure_ascii=False),
                    json.dumps(raw_genres, ensure_ascii=False),
                    json.dumps(_genre_zh(raw_genres, genres_map), ensure_ascii=False),
                    str(it.get("director") or ""),
                    it.get("date"), it.get("maker"), it.get("score"),
                    _as_float(it.get("rawScore")), _as_int(it.get("votes")),
                    _as_int(it.get("comments")), _as_int(it.get("size")),
                    str(it.get("added_at") or ""), str(it.get("url") or ""),
                    remote_updated_at, now,
                    str(it.get("subtitle") or "").strip(),
                ),
            )
            n += 1
        c.commit()
    finally:
        c.close()
    return n


def save_avatars(avatars: dict) -> int:
    """保存 演员名→头像URL 映射（已下载的 avatar_file 保留）。"""
    init_db()
    n = 0
    if not isinstance(avatars, dict):
        return 0
    c = _conn()
    try:
        for name, url in avatars.items():
            if not name:
                continue
            if isinstance(url, dict):
                url = url.get("url") or url.get("src") or ""
            c.execute(
                """INSERT INTO ltx_avatars(name, avatar_url) VALUES(?,?)
                   ON CONFLICT(name) DO UPDATE SET avatar_url=excluded.avatar_url""",
                (str(name), str(url or "")),
            )
            n += 1
        c.commit()
    finally:
        c.close()
    return n


_LTX_CODE_ALPHA_RE = re.compile(r"^([A-Z]+)-0*(\d+)$")
_LTX_CODE_ALPHA_NODASH_RE = re.compile(r"^([A-Z]+)0*(\d+)$")


def norm_ltx_code(code) -> str:
    """番号归一化，用于「线上 vs 本地」比对。

    🔴 2026-12-06：线上库写 ``AJBD-001``，本地扫描出来的番号是 ``AJBD-0001``
      （前导零位数不同），直接字符串比较永远不相等 ⇒ 明明有 LTX 却一直显示缺失
      （用户实测 AJBD-0001 絶対少女 葵つかさ）。这里把数字段的前导零统一去掉。
    """
    c = str(code or "").strip().upper().replace("_", "-")
    if not c:
        return ""
    m = _LTX_CODE_ALPHA_RE.match(c) or _LTX_CODE_ALPHA_NODASH_RE.match(c)
    if m:
        return f"{m.group(1)}-{int(m.group(2))}"
    return c


def local_jav_ltx_codes() -> set[str]:
    from app.config.manager import DATA_DIR

    p = Path(DATA_DIR) / "database" / "jav.db"
    if not p.exists():
        return set()
    try:
        c = connect_ro(p)
        try:
            rows = fetch_all(
                c,
                "SELECT code FROM movies WHERE COALESCE(is_hd_uncensored,0)=1",
                label="ltx:local_jav_ltx_codes",
            )
            return {norm_ltx_code(r[0]) for r in rows if r[0]}
        finally:
            c.close()
    except Exception:
        logger.warning("[ltx] 读取本地 jav LTX 番号失败", exc_info=True)
        return set()


def _jav_db_path() -> Path | None:
    from app.config.manager import DATA_DIR

    p = Path(DATA_DIR) / "database" / "jav.db"
    return p if p.exists() else None


def local_jav_cover_map(codes: set[str]) -> dict[str, Path]:
    """番号 → 本地 JAV 封面文件（复用，省下载）。只查传入的 codes。"""
    p = _jav_db_path()
    if not p or not codes:
        return {}
    from app.config.manager import DATA_DIR

    out: dict[str, Path] = {}
    try:
        c = connect_ro(p)
        try:
            rows = fetch_all(
                c,
                "SELECT code, cover_url FROM movies WHERE cover_url IS NOT NULL AND cover_url<>''",
                label="ltx:local_jav_cover_map",
            )
        finally:
            c.close()
    except Exception:
        return {}
    movies_root = Path(DATA_DIR) / "movies" / "jav"
    for code, cover in rows:
        if not code:
            continue
        norm = str(code).upper()
        if norm not in codes or norm in out:
            continue
        cp = None
        try:
            cp = Path(str(cover))
        except Exception:
            cp = None
        if cp and cp.is_file() and cp.stat().st_size > 0:
            out[norm] = cp
            continue
        d = movies_root / str(code)
        for fn in ("poster.jpg", "poster.png", "cover.jpg", "thumb.jpg"):
            f = d / fn
            if f.is_file() and f.stat().st_size > 0:
                out[norm] = f
                break
    return out


def local_jav_id_map(codes: set[str]) -> dict[str, int]:
    """番号 → 本地 JAV 影片 id（仅 is_hd_uncensored=1），供页面回链本地详情。"""
    p = _jav_db_path()
    if not p or not codes:
        return {}
    out: dict[str, int] = {}
    try:
        c = connect_ro(p)
        try:
            rows = fetch_all(
                c,
                "SELECT id, code FROM movies WHERE COALESCE(is_hd_uncensored,0)=1",
                label="ltx:local_jav_id_map",
            )
        finally:
            c.close()
    except Exception:
        return {}
    for mid, code in rows:
        if code and str(code).upper() in codes:
            out[str(code).upper()] = mid
    return out


def sync_jav_ltx_subtitles() -> int:
    """把 ltx.db 里有字幕链接的 LTX 番号，映射到 jav.db 对应影片 ``has_subtitle=1``。

    目的：LTX 影片的「字幕」是线上可下载的 SRT 直链（``ltx_items.subtitle_url``），
    云端可访问、**不依赖本地 NAS 媒体盘**。对于服务器当前访问不到 NAS（X:/Y:/Z: 掉线）
    的情况，扫描器按「本地 SRT 文件」判定的 ``has_subtitle`` 恒为 0，封面不显示字幕徽标。
    此处把「线上有字幕」也折算成 ``has_subtitle=1``，让 JAV 有码 LTX 影片库封面统一显示
    『字幕』徽标（与筛选 TAB、列表接口共用该字段，前端零改动）。

    范围：仅更新 ``is_hd_uncensored=1`` 的影片，不误伤普通 JAV；只增不减、幂等。
    """
    init_db()
    try:
        c = _conn()
        try:
            rows = c.execute(
                "SELECT code_norm FROM ltx_items "
                "WHERE subtitle_url IS NOT NULL AND subtitle_url<>''"
            ).fetchall()
        finally:
            c.close()
    except Exception:
        logger.warning("[ltx] 读 ltx 字幕列表失败", exc_info=True)
        return 0
    codes = [str(r[0]).upper() for r in rows if r[0]]
    if not codes:
        return 0
    jp = _jav_db_path()
    if not jp:
        return 0
    updated = 0
    try:
        import sqlite3 as _sq

        con = _sq.connect(str(jp), timeout=60)
        try:
            con.execute("PRAGMA busy_timeout=60000")
            batch = 400
            for i in range(0, len(codes), batch):
                chunk = codes[i : i + batch]
                ph = ",".join("?" * len(chunk))
                cur = con.execute(
                    "UPDATE movies SET has_subtitle=1 "
                    "WHERE COALESCE(is_hd_uncensored,0)=1 "
                    "AND (has_subtitle IS NULL OR has_subtitle=0) "
                    "AND UPPER(code) IN (%s)" % ph,
                    chunk,
                )
                updated += cur.rowcount
            con.commit()
        finally:
            con.close()
    except Exception:
        logger.warning("[ltx] 映射 jav 字幕标记失败", exc_info=True)
        return 0
    if updated:
        logger.info("[ltx] 已将 %d 部线上有字幕的 LTX 影片标记为 has_subtitle=1", updated)
    return updated


_STATUS_FILE = "_sync_status.json"


def _status_path() -> Path:
    return archive_dir() / _STATUS_FILE


def read_sync_status() -> dict:
    """读「最近一次同步尝试」的状态文件（不存在/损坏 → {}）。"""
    p = _status_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def record_sync_result(
    ok: bool,
    http: int | None = None,
    count: int | None = None,
    items: int | None = None,
    attempts: int = 1,
    error: str = "",
    with_links: int | None = None,
    snapshot: str = "",
) -> dict:
    """把「最近一次同步尝试」写盘，成功和失败都写。

    为什么要单独一个文件：同步失败时 ``ltx_items`` 一行都不会变，
    ``snapshot_meta()`` 的 ``saved_at``（= MAX(fetched_at)）就停在旧日期，
    前端看起来像「从来没自动同步过」——2026-11-09/10 的 429 限流就是这样
    （11-08 之后两天没更新，但每天 04:00 的任务其实都跑了）。
    有了这个文件才能区分「没跑」和「跑了但失败（429）」。
    """
    now = datetime.datetime.now().isoformat(timespec="seconds")
    prev = read_sync_status()
    st = {
        "at": now,
        "ok": bool(ok),
        "http": http,
        "count": count,
        "items": items,
        # 2026-12-29：记录本次源站实际返回的带链接条数，用来识别
        # 「同步 200 成功但链接为空」的降级响应（不再只看 HTTP 状态）。
        "with_links": with_links,
        # 2026-12-29：源站目录版本号（顶层 snapshot），用于下次同步做增量判断
        "snapshot": snapshot or (prev.get("snapshot") or ""),
        "attempts": attempts,
        "error": (error or "")[:300],
        # 上次「成功」的时间要保留，否则失败时无从判断到底多久没成功过
        "last_ok_at": now if ok else (prev.get("last_ok_at") or ""),
    }
    try:
        _status_path().write_text(
            json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        logger.debug("[ltx] 写同步状态失败", exc_info=True)
    return st


def _stale_hours(since: str) -> float | None:
    """距上次成功多少小时（解析失败返回 None）。"""
    if not since:
        return None
    try:
        t = datetime.datetime.fromisoformat(str(since))
    except Exception:
        return None
    return round((datetime.datetime.now() - t).total_seconds() / 3600.0, 1)


def snapshot_meta() -> dict:
    init_db()
    c = _conn()
    try:
        row = c.execute(
            "SELECT COUNT(*), MAX(fetched_at), "
            "SUM(CASE WHEN links_json IS NOT NULL AND links_json NOT IN ('', '[]') THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN resources_json IS NOT NULL AND resources_json NOT IN ('', '[]') THEN 1 ELSE 0 END) "
            "FROM ltx_items"
        ).fetchone()
    finally:
        c.close()
    meta = {
        "count": row[0] or 0, "saved_at": row[1] or "",
        "with_links": row[2] or 0, "with_resources": row[3] or 0,
    }
    st = read_sync_status()
    if st:
        meta.update(
            {
                "last_try_at": st.get("at") or "",
                "last_ok_at": st.get("last_ok_at") or "",
                "last_try_ok": bool(st.get("ok")),
                "last_http": st.get("http"),
                "last_error": st.get("error") or "",
                "last_with_links": st.get("with_links"),
                "snapshot": st.get("snapshot") or "",
                "stale_hours": _stale_hours(st.get("last_ok_at") or ""),
            }
        )
    # 2026-11-12：凭证状态随快照一起下发，页头可直接显示「X 天后过期」并预警，
    # 免得每日定时任务失败时用户还得回控制台查原因。
    meta["credential"] = credential_info()
    # 2026-12-29：分批快照断点进度（进行中时前端显示「已同步 X / Y」）
    prog = read_sync_progress()
    if prog:
        meta["progress"] = {
            "snapshot": prog.get("snapshot") or "",
            "next_offset": int(prog.get("next_offset") or 0),
            "total": int(prog.get("total") or 0),
            "done": bool(prog.get("done")),
            "updated_at": prog.get("updated_at") or "",
        }
    else:
        meta["progress"] = None
    return meta


def _cover_view(norm: str, cover_file: str | None, remote: str) -> str:
    if cover_file:
        return "/api/v1/jav/ltx-cover/%s" % _safe_code(norm)
    return remote or ""


def get_cover_path(code: str) -> Path | None:
    c = _conn()
    try:
        row = c.execute(
            "SELECT cover_file FROM ltx_items WHERE code_norm=?", (str(code).upper(),)
        ).fetchone()
    finally:
        c.close()
    if not row or not row[0]:
        return None
    p = archive_dir() / row[0]
    return p if p.exists() and p.stat().st_size > 0 else None


def get_avatar_path(name: str) -> Path | None:
    c = _conn()
    try:
        row = c.execute(
            "SELECT avatar_file FROM ltx_avatars WHERE name=?", (name,)
        ).fetchone()
    finally:
        c.close()
    if not row or not row[0]:
        return None
    p = archive_dir() / row[0]
    return p if p.exists() and p.stat().st_size > 0 else None


def list_actors() -> dict:
    """演员列表（头像 + 线上数 + 本地有 + 缺失），按线上数降序。"""
    init_db()
    local = local_jav_ltx_codes()
    c = _conn()
    try:
        rows = c.execute(
            "SELECT primary_actor, code_norm FROM ltx_items"
        ).fetchall()
        avatars = {
            r[0]: (r[1], r[2])
            for r in c.execute(
                "SELECT name, avatar_file, avatar_url FROM ltx_avatars"
            ).fetchall()
        }
    finally:
        c.close()

    agg: dict[str, dict] = {}
    for actor, norm in rows:
        actor = actor or "(未知演员)"
        a = agg.setdefault(actor, {"count": 0, "have": 0, "missing": 0})
        a["count"] += 1
        if norm_ltx_code(norm) in local:
            a["have"] += 1
        else:
            a["missing"] += 1

    actors = []
    new_cnt = 0
    for name, a in agg.items():
        if a["have"] == 0:
            new_cnt += 1
        file, url = avatars.get(name, (None, None))
        if file:
            avatar = "/api/v1/jav/ltx-avatar?name=%s" % _q(name)
        else:
            avatar = url or ""
        actors.append(
            {
                "name": name,
                "count": a["count"],
                "have": a["have"],
                "missing": a["missing"],
                "is_new": a["have"] == 0,
                "avatar": avatar,
            }
        )
    actors.sort(key=lambda x: (-x["count"], x["name"]))
    meta = snapshot_meta()
    return {
        "snapshot": meta,
        "online_total": len(rows),
        "local_total": len(local),
        "actor_total": len(agg),
        "new_actor_total": new_cnt,
        "actors": actors,
    }


def _q(s: str) -> str:
    from urllib.parse import quote

    return quote(str(s), safe="")


def actor_items(actor: str) -> dict:
    """某演员名下所有作品（含本地是否已拥有）。"""
    init_db()
    local = local_jav_ltx_codes()
    c = _conn()
    try:
        rows = c.execute(
            "SELECT code, code_norm, title, title_ja, shot, cover_url, cover_file, links_json, "
            "resources_json, genres_zh, director, size_bytes, javdb_url, comments, "
            "release_date, maker, score, subtitle_url "
            "FROM ltx_items WHERE primary_actor=? ORDER BY release_date DESC",
            (actor,),
        ).fetchall()
    finally:
        c.close()
    items = []
    norms = set()
    for (code, norm, title, title_ja, shot, cover_url, cover_file, lj, rj, gj,
         director, size_bytes, javdb_url, comments, rdate, maker, score, subtitle_url) in rows:
        norm = norm or str(code).upper()
        norms.add(norm)
        try:
            links = json.loads(lj or "[]")
        except Exception:  # noqa: BLE001
            links = []
        try:
            resources = json.loads(rj or "[]")
        except Exception:  # noqa: BLE001
            resources = []
        try:
            genres_zh = json.loads(gj or "[]")
        except Exception:  # noqa: BLE001
            genres_zh = []
        items.append(
            {
                "code": code,
                "title": title or "",
                "title_ja": title_ja or "",
                "shot": shot or "",
                "cover": _cover_view(norm, cover_file, cover_url),
                "links": links,
                "resources": resources,
                "genres": genres_zh,
                "director": director or "",
                "size": size_bytes,
                "javdb_url": javdb_url or "",
                "subtitle_url": subtitle_url or "",
                "comments": comments,
                "owned": norm_ltx_code(norm) in local,
                "date": rdate or "",
                "maker": maker or "",
                "score": score,
                "_norm": norm,
            }
        )
    idmap = local_jav_id_map(norms)
    for it in items:
        it["jav_id"] = idmap.get(it.pop("_norm"))
    return {"actor": actor, "items": items}


# ---------------- 片单（2026-12-02，对齐站点「我的片单」） ----------------
def list_playlists(source: str | None = None) -> list[dict]:
    """片单列表（带作品数）。source='remote' 为站点快照，'local' 为本地自建。"""
    init_db()
    c = _conn()
    try:
        sql = (
            "SELECT l.id, l.name, l.description, l.created_at, l.updated_at, "
            "MAX(COALESCE(l.item_count,0), COUNT(li.code)), COALESCE(l.source,'local'), l.remote_id "
            "FROM ltx_lists l LEFT JOIN ltx_list_items li ON li.list_id = l.id "
        )
        if source:
            sql += "WHERE COALESCE(l.source,'local')=? "
            sql += "GROUP BY l.id ORDER BY l.updated_at DESC, l.id DESC"
            rows = c.execute(sql, (source,)).fetchall()
        else:
            sql += "GROUP BY l.id ORDER BY l.updated_at DESC, l.id DESC"
            rows = c.execute(sql).fetchall()
    finally:
        c.close()
    return [
        {"id": r[0], "name": r[1], "description": r[2] or "",
         "created_at": r[3], "updated_at": r[4], "item_count": r[5],
         "source": r[6], "remote_id": r[7] or ""}
        for r in rows
    ]


def _remote_list_fields(d: dict) -> tuple[str, str, str, str]:
    """容错解析站点片单字段（站点 API 未能实测，按多个候选键兼容）。"""
    lid = str(d.get("id") or d.get("listId") or d.get("list_id") or d.get("slug") or "").strip()
    name = str(d.get("name") or d.get("title") or d.get("listName") or "").strip()
    desc = str(d.get("description") or d.get("desc") or "").strip()
    created = str(d.get("createdAt") or d.get("created_at") or d.get("created") or d.get("date") or "")
    return lid, name, desc, created


def _remote_codes(d: dict) -> list[str]:
    arr = d.get("items")
    if arr is None:
        arr = d.get("codes") or d.get("list") or d.get("movieCodes") or []
    out: list[str] = []
    for it in arr or []:
        code = ""
        if isinstance(it, str):
            code = it
        elif isinstance(it, dict):
            code = it.get("code") or it.get("number") or it.get("code_norm") or it.get("dvd_id") or ""
        code = str(code or "").strip().upper()
        if code:
            out.append(code)
    return out


def upsert_remote_lists(remote: list[dict]) -> dict:
    """把站点快照的公开片单落库（按 remote_id 幂等覆盖）。

    封面不单独存：片单项 code 关联 ltx_items，复用既有封面离线机制
    （后台下载器按演员目录把 cover_url 落成本地 jpg）。
    """
    init_db()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    c = _conn()
    nl = ni = skipped = 0
    try:
        for d in remote or []:
            if not isinstance(d, dict):
                skipped += 1
                continue
            lid, name, desc, created = _remote_list_fields(d)
            if not lid or not name:
                skipped += 1
                continue
            codes = _remote_codes(d)
            # 数量以「实际落到本地的番号数」为准：站点声明的 count 可能大于详情
            # 返回的 items（分页/限流），显示 97 却只能点开 2 个会误导用户。
            cnt = len(codes)
            if not cnt:
                try:
                    cnt = int(d.get("count") or d.get("itemCount") or d.get("codeCount") or 0)
                except (TypeError, ValueError):
                    cnt = 0
            c.execute(
                """INSERT INTO ltx_lists(name, description, source, remote_id, item_count,
                        created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(remote_id) DO UPDATE SET
                        name=excluded.name, description=excluded.description,
                        item_count=excluded.item_count, updated_at=excluded.updated_at""",
                (name, desc, "remote", lid, cnt, created, now),
            )
            row = c.execute("SELECT id FROM ltx_lists WHERE remote_id=?", (lid,)).fetchone()
            if not row:
                skipped += 1
                continue
            rid = row[0]
            # 快照是权威：整组替换，避免站点删项后本地残留
            c.execute("DELETE FROM ltx_list_items WHERE list_id=?", (rid,))
            for code in codes:
                c.execute(
                    "INSERT OR IGNORE INTO ltx_list_items(list_id, code, added_at) VALUES(?,?,?)",
                    (rid, code, now),
                )
                ni += 1
            nl += 1
        c.commit()
    finally:
        c.close()
    return {"lists": nl, "items": ni, "skipped": skipped}


def create_playlist(name: str, description: str = "") -> dict:
    name = str(name or "").strip()
    if not name:
        raise ValueError("片单名称不能为空")
    init_db()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    c = _conn()
    try:
        cur = c.execute(
            "INSERT INTO ltx_lists(name, description, created_at, updated_at) VALUES(?,?,?,?)",
            (name, str(description or "").strip(), now, now),
        )
        c.commit()
        return {"id": cur.lastrowid, "name": name, "description": description,
                "created_at": now, "updated_at": now, "item_count": 0}
    finally:
        c.close()


def update_playlist(list_id: int, name: str | None = None, description: str | None = None) -> dict:
    init_db()
    c = _conn()
    try:
        row = c.execute("SELECT name, description FROM ltx_lists WHERE id=?", (list_id,)).fetchone()
        if not row:
            raise KeyError("片单不存在")
        new_name = str(name).strip() if name is not None else row[0]
        if not new_name:
            raise ValueError("片单名称不能为空")
        new_desc = str(description).strip() if description is not None else (row[1] or "")
        now = datetime.datetime.now().isoformat(timespec="seconds")
        c.execute(
            "UPDATE ltx_lists SET name=?, description=?, updated_at=? WHERE id=?",
            (new_name, new_desc, now, list_id),
        )
        c.commit()
        return {"id": list_id, "name": new_name, "description": new_desc, "updated_at": now}
    finally:
        c.close()


def delete_playlist(list_id: int) -> bool:
    init_db()
    c = _conn()
    try:
        cur = c.execute("DELETE FROM ltx_lists WHERE id=?", (list_id,))
        c.execute("DELETE FROM ltx_list_items WHERE list_id=?", (list_id,))
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def playlist_items(list_id: int) -> dict:
    """片单内作品（带本地库标题/封面/拥有状态），按加入时间倒序。"""
    init_db()
    local = local_jav_ltx_codes()
    c = _conn()
    try:
        lst = c.execute("SELECT id, name FROM ltx_lists WHERE id=?", (list_id,)).fetchone()
        if not lst:
            raise KeyError("片单不存在")
        rows = c.execute(
            # 片单可能含站点未收录的番号（ltx_items 无对应行），必须回落到 li.code，
            # 否则整行 code=None，前端 key/复制/下载全废。
            "SELECT COALESCE(m.code, li.code), m.code_norm, COALESCE(m.title,''), "
            "COALESCE(m.title_ja,''), m.cover_url, m.cover_file, "
            "m.resources_json, COALESCE(m.subtitle_url,''), COALESCE(m.maker,''), m.score, li.added_at "
            "FROM ltx_list_items li LEFT JOIN ltx_items m ON m.code = li.code "
            "WHERE li.list_id=? ORDER BY li.added_at DESC, li.code",
            (list_id,),
        ).fetchall()
    finally:
        c.close()
    items = []
    for (code, norm, title, title_ja, cover_url, cover_file, rj, sub, maker, score, added_at) in rows:
        norm = norm or str(code).upper()
        try:
            resources = json.loads(rj or "[]")
        except Exception:  # noqa: BLE001
            resources = []
        items.append({
            "code": code, "title": title or "", "title_ja": title_ja or "",
            "cover": _cover_view(norm, cover_file, cover_url),
            "resources": resources, "subtitle_url": sub or "",
            "maker": maker or "", "score": score, "owned": norm_ltx_code(norm) in local,
            "added_at": added_at or "",
        })
    return {"id": lst[0], "name": lst[1], "items": items}


def add_playlist_item(list_id: int, code: str) -> bool:
    code = str(code or "").strip()
    if not code:
        raise ValueError("番号不能为空")
    init_db()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM ltx_lists WHERE id=?", (list_id,)).fetchone():
            raise KeyError("片单不存在")
        c.execute(
            "INSERT OR IGNORE INTO ltx_list_items(list_id, code, added_at) VALUES(?,?,?)",
            (list_id, code.upper(), now),
        )
        c.execute("UPDATE ltx_lists SET updated_at=? WHERE id=?", (now, list_id))
        c.commit()
        return True
    finally:
        c.close()


def remove_playlist_item(list_id: int, code: str) -> bool:
    init_db()
    c = _conn()
    try:
        cur = c.execute(
            "DELETE FROM ltx_list_items WHERE list_id=? AND code=?",
            (list_id, str(code or "").upper()),
        )
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def playlists_of_code(code: str) -> list[int]:
    init_db()
    c = _conn()
    try:
        rows = c.execute(
            "SELECT list_id FROM ltx_list_items WHERE code=?", (str(code or "").upper(),)
        ).fetchall()
    finally:
        c.close()
    return [r[0] for r in rows]


def _sync_progress_path() -> Path:
    """分批快照的断点进度文件（2026-12-29：避免一次全量抓取触发源站 429）。"""
    return archive_dir() / "_sync_progress.json"


def read_sync_progress() -> dict:
    try:
        p = _sync_progress_path()
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def write_sync_progress(data: dict) -> dict:
    try:
        _sync_progress_path().write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        logger.debug("[ltx] 写快照进度失败", exc_info=True)
    return data


def _claim_status_path() -> Path:
    return archive_dir() / "_claim_status.json"


def read_claim_status() -> dict:
    try:
        p = _claim_status_path()
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def record_claim_result(quota: dict | None, count: int, error: str = "") -> dict:
    """落盘最近一次领取结果与当日额度，供前端显示「今日剩余 N/120」。"""
    st = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "count": count,
        "quota": quota or {},
        "error": (error or "")[:300],
    }
    try:
        _claim_status_path().write_text(
            json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        logger.debug("[ltx] 写领取状态失败", exc_info=True)
    return st


def existing_codes(codes: list) -> set:
    """返回给定番号里已经存在于本地 ltx.db 的番号集合（用于增量快照停止判断）。"""
    want = sorted({str(c or "").strip() for c in (codes or []) if str(c or "").strip()})
    if not want:
        return set()
    init_db()
    out: set = set()
    c = _conn()
    try:
        for i in range(0, len(want), 500):
            chunk = want[i:i + 500]
            qs = ",".join("?" * len(chunk))
            for r in c.execute("SELECT code FROM ltx_items WHERE code IN (%s)" % qs, chunk):
                out.add(r[0])
    finally:
        c.close()
    return out


def apply_claimed_links(results: list[dict]) -> int:
    """把 ``/api/resources/claim`` 返回的真实链接写回 ltx_items。

    同时更新 ``resources_json`` 里对应 ``id`` 的 ``link`` 字段和 ``links_json`` 主链接，
    这样详情页多资源列表与卡片「复制链接」都能直接拿到链接，无需重复领取。
    """
    init_db()
    c = _conn()
    n = 0
    try:
        for r in results or []:
            code = str(r.get("code") or "").strip()
            link = str(r.get("link") or "").strip()
            rid = str(r.get("resourceId") or "").strip()
            if not code or not link:
                continue
            row = c.execute(
                "SELECT links_json, resources_json FROM ltx_items WHERE code=?", (code,)
            ).fetchone()
            if not row:
                continue
            try:
                links = json.loads(row[0] or "[]")
            except Exception:  # noqa: BLE001
                links = []
            try:
                resources = json.loads(row[1] or "[]")
            except Exception:  # noqa: BLE001
                resources = []
            for res in resources:
                if isinstance(res, dict) and (not rid or res.get("id") == rid) and not res.get("link"):
                    res["link"] = link
                    if rid:
                        break
            if link not in links:
                links = [link] + links
            c.execute(
                "UPDATE ltx_items SET links_json=?, resources_json=? WHERE code=?",
                (json.dumps(links, ensure_ascii=False),
                 json.dumps(resources, ensure_ascii=False), code),
            )
            n += 1
        c.commit()
    finally:
        c.close()
    return n


def priority_unlinked_items(limit: int = 100, require_resources: bool = True) -> list[dict]:
    """按「最值得先补齐」的优先级挑尚未有链接、且本地还没有的演员作品。

    排序规则（2026-12-29 用户要求，对照演员列表卡片「本地 have / 总数 count」）：
      1. 所属演员的本地拥有率 ``have / count`` **越高越优先**
         （例如 105/109≈96% 的新ありな 优先于 99/109≈91% 的桃乃木かな，再优先于 69/96 的森日向子）；
      2. 拥有率相同时，演员缺口 ``missing = count - have`` **越小越优先**；
      3. 再按演员本地拥有数 ``have`` 降序、番号升序。

    ``require_resources=True`` 供 LTX 源站领取用（必须有可领的 resources）；
    ``False`` 供 JAVDB 补链用（只要本地没有、库内还没链接即可尝试）。
    """
    init_db()
    local = local_jav_ltx_codes()
    c = _conn()
    try:
        all_rows = c.execute(
            "SELECT code, code_norm, primary_actor, resources_json, links_json FROM ltx_items"
        ).fetchall()
    finally:
        c.close()

    # 先按演员统计 have / count（与 list_actors 完全同一口径）
    actor_tot: dict[str, int] = {}
    actor_have: dict[str, int] = {}
    for code, norm, actor, rj, lj in all_rows:
        a = actor or "(未知演员)"
        actor_tot[a] = actor_tot.get(a, 0) + 1
        if norm_ltx_code(norm or str(code).upper()) in local:
            actor_have[a] = actor_have.get(a, 0) + 1

    candidates = []
    for code, norm, actor, rj, lj in all_rows:
        a = actor or "(未知演员)"
        norm_c = norm_ltx_code(norm or str(code).upper())
        # 本地已经下载有的不需要下载链接
        if norm_c in local:
            continue
        # 已有主链接的跳过
        if lj and lj not in ("", "[]"):
            continue
        try:
            resources = json.loads(rj or "[]")
        except Exception:  # noqa: BLE001
            resources = []
        rid = ""
        if resources and isinstance(resources[0], dict):
            if resources[0].get("link"):
                continue
            rid = str(resources[0].get("id") or "")
        if require_resources and not rid:
            continue
        tot = actor_tot.get(a, 1)
        have = actor_have.get(a, 0)
        ratio = have / max(1, tot)
        missing = tot - have
        candidates.append({
            "code": code,
            "resourceId": rid,
            "actor": a,
            "have": have,
            "total": tot,
            "missing": missing,
            "_ratio": ratio,
        })

    candidates.sort(key=lambda x: (-round(x["_ratio"], 6), x["missing"], -x["have"], x["code"]))
    out = candidates[:max(1, int(limit or 60))]
    for x in out:
        x.pop("_ratio", None)
    return out


def claimable_items(limit: int = 60) -> list[dict]:
    """挑供 LTX 源站领取的条目：缺口小/本地拥有率高的演员优先（已修复重复领取 bug）。"""
    return [
        {"code": x["code"], "resourceId": x["resourceId"], "actor": x["actor"]}
        for x in priority_unlinked_items(limit, require_resources=True)
    ]


def merge_links_by_code(code: str, links: list[str]) -> bool:
    """把外部来源（如 JAVDB 磁力）的链接合并进 ``links_json``，保留原有链接、不动 resources。"""
    code = str(code or "").strip()
    clean = [str(x).strip() for x in (links or []) if str(x or "").strip()]
    if not code or not clean:
        return False
    init_db()
    c = _conn()
    try:
        row = c.execute("SELECT links_json FROM ltx_items WHERE code=?", (code,)).fetchone()
        if not row:
            return False
        try:
            cur = json.loads(row[0] or "[]")
            if not isinstance(cur, list):
                cur = []
        except Exception:  # noqa: BLE001
            cur = []
        merged = list(cur)
        added = 0
        for lk in clean:
            if lk not in merged:
                merged.append(lk)
                added += 1
        if added:
            c.execute(
                "UPDATE ltx_items SET links_json=? WHERE code=?",
                (json.dumps(merged, ensure_ascii=False), code),
            )
            c.commit()
        return added > 0
    finally:
        c.close()


def query_gap() -> dict:
    """缺失作品（按 primary_actor 分组），供"补全"使用。

    2026-12-29：源站目录接口不再返回 link，只给 resources（含 id/name/type/size），
    真实链接须 /api/resources/claim 按需领取。因此有 resources 的缺失作品也纳入列表，
    前端展示「领取链接」按钮；``missing_with_links`` 仍单独统计已带链接条数。
    """
    init_db()
    local = local_jav_ltx_codes()
    c = _conn()
    try:
        rows = c.execute(
            "SELECT code, code_norm, title, primary_actor, cover_url, cover_file, "
            "links_json, resources_json FROM ltx_items"
        ).fetchall()
    finally:
        c.close()
    by_actor: dict[str, dict] = {}
    total = 0
    missing_with_links = 0
    missing_with_resources = 0
    for code, norm, title, actor, cover_url, cover_file, lj, rj in rows:
        total += 1
        norm = norm or str(code).upper()
        actor = actor or "(未知演员)"
        try:
            links = json.loads(lj or "[]")
        except Exception:  # noqa: BLE001
            links = []
        try:
            resources = json.loads(rj or "[]")
        except Exception:  # noqa: BLE001
            resources = []
        g = by_actor.setdefault(actor, {"online": 0, "have": 0, "missing": []})
        g["online"] += 1
        if norm_ltx_code(norm) in local:
            g["have"] += 1
        elif links or resources:
            if links:
                missing_with_links += 1
            if resources:
                missing_with_resources += 1
                # 关键字段透传，供前端「领取链接」按 resourceId 精确领取
                resources = [
                    {k: v for k, v in r.items() if k in ("id", "name", "type", "size", "added_at", "link")}
                    for r in resources[:5] if isinstance(r, dict)
                ]
            g["missing"].append(
                {
                    "code": code,
                    "title": title or "",
                    "cover": _cover_view(norm, cover_file, cover_url),
                    "links": links,
                    "resources": resources,
                }
            )
    groups = []
    new_cnt = 0
    for actor, g in by_actor.items():
        is_new = g["have"] == 0
        if is_new:
            new_cnt += 1
        groups.append(
            {
                "actor": actor,
                "online": g["online"],
                "have": g["have"],
                "missing_total": g["online"] - g["have"],
                "items": g["missing"],
                "is_new": is_new,
            }
        )
    groups.sort(key=lambda x: (0 if x["is_new"] else 1, -len(x["items"]), -x["missing_total"]))
    return {
        "snapshot": snapshot_meta(),
        "online_total": total,
        "local_total": len(local),
        "actor_total": len(by_actor),
        "new_actor_total": new_cnt,
        "missing_with_links": missing_with_links,
        "missing_with_resources": missing_with_resources,
        "claim_status": read_claim_status(),
        "groups": groups,
    }


# ---------------- 后台下载：封面(按演员) + 头像 + 每演员数据文件 ----------------
def start_download(max_workers: int = 8) -> bool:
    global _downloading
    with _dl_lock:
        if _downloading:
            return False
        _downloading = True
    t = threading.Thread(target=_download_worker, args=(max_workers,), daemon=True)
    t.start()
    return True


# 兼容旧名
def start_cover_download(max_workers: int = 8) -> bool:
    return start_download(max_workers)


def _download_worker(max_workers: int) -> None:
    global _downloading
    try:
        from concurrent.futures import ThreadPoolExecutor

        import requests

        from app.services.proxy_manager import get_effective_proxy_url

        init_db()
        proxy = get_effective_proxy_url(url="https://c0.jdbstatic.com/")
        proxies = {"http": proxy, "https": proxy} if proxy else None
        tl = threading.local()

        def sess():
            s = getattr(tl, "s", None)
            if s is None:
                s = requests.Session()
                s.trust_env = False
                tl.s = s
            return s

        def fetch_bytes(url):
            r = sess().get(
                url, timeout=25, verify=False, proxies=proxies,
                headers={"Referer": "https://javdb.com/", "User-Agent": "Mozilla/5.0"},
            )
            if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
                return r.content
            return None

        # --- 封面（按演员文件夹，索引 0 优先）---
        c = _conn()
        try:
            crow = c.execute(
                "SELECT code_norm, primary_actor, cover_url, cover_file FROM ltx_items WHERE cover_url<>''"
            ).fetchall()
        finally:
            c.close()

        import shutil

        # 复用本地 JAV 封面（有番号+封面就不下载）
        local_map = local_jav_cover_map({str(r[0]).upper() for r in crow})

        def dl_cover(row):
            norm, actor, url, cover_file = row
            rel = "covers/%s/%s.jpg" % (_safe_name(actor), _safe_code(norm))
            target = archive_dir() / rel
            if target.exists() and target.stat().st_size > 0:
                return (norm, rel, "jav" if norm in local_map else None)
            target.parent.mkdir(parents=True, exist_ok=True)
            # 1) 优先复制本地 JAV 封面（不下载）
            src = local_map.get(norm)
            if src is not None:
                try:
                    shutil.copyfile(src, target)
                    return (norm, rel, "jav")
                except Exception:
                    pass
            # 2) 旧扁平文件迁移
            old = archive_dir() / "covers" / ("%s.jpg" % _safe_code(norm))
            if old.exists() and old.stat().st_size > 0:
                try:
                    old.replace(target)
                    return (norm, rel, "remote")
                except Exception:
                    pass
            # 3) 网络下载
            try:
                b = fetch_bytes(url)
                if b:
                    target.write_bytes(b)
                    return (norm, rel, "remote")
            except Exception:
                pass
            return (norm, None, None)

        done = []
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for i, (norm, rel, src) in enumerate(ex.map(dl_cover, crow)):
                if rel:
                    done.append((rel, src, norm))
                if (i + 1) % 200 == 0:
                    logger.info("[ltx] 封面 %d/%d", i + 1, len(crow))
                    _commit_cover(done)
                    done = []
        _commit_cover(done)

        # --- 头像 ---
        c = _conn()
        try:
            arow = c.execute(
                "SELECT name, avatar_url FROM ltx_avatars WHERE avatar_url<>'' AND (avatar_file IS NULL OR avatar_file='')"
            ).fetchall()
        finally:
            c.close()

        def dl_avatar(row):
            name, url = row
            rel = "avatars/%s.jpg" % _safe_name(name)
            target = archive_dir() / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and target.stat().st_size > 0:
                return (name, rel)
            try:
                b = fetch_bytes(url)
                if b:
                    target.write_bytes(b)
                    return (name, rel)
            except Exception:
                pass
            return (name, None)

        adone = []
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            for name, rel in ex.map(dl_avatar, arow):
                if rel:
                    adone.append((rel, name))
        if adone:
            c = _conn()
            try:
                c.executemany("UPDATE ltx_avatars SET avatar_file=? WHERE name=?", adone)
                c.commit()
            finally:
                c.close()
        logger.info("[ltx] 头像下载完成 %d/%d", len(adone), len(arow))

        _write_by_actor()
        logger.info("[ltx] 镜像下载任务完成")
    except Exception:
        logger.warning("[ltx] 镜像下载失败", exc_info=True)
    finally:
        with _dl_lock:
            _downloading = False


def _commit_cover(pairs):
    if not pairs:
        return
    c = _conn()
    try:
        c.executemany(
            "UPDATE ltx_items SET cover_file=?, cover_source=COALESCE(?, cover_source) "
            "WHERE code_norm=?",
            pairs,
        )
        c.commit()
    finally:
        c.close()


def _write_by_actor():
    """每个演员一份 by_actor/<演员>.json 与 .txt（番号 + 标题 + 下载链接）。"""
    c = _conn()
    try:
        rows = c.execute(
            "SELECT primary_actor, code, title, links_json FROM ltx_items"
        ).fetchall()
    finally:
        c.close()
    groups: dict[str, list] = {}
    for actor, code, title, lj in rows:
        actor = actor or "(未知演员)"
        try:
            links = json.loads(lj or "[]")
        except Exception:
            links = []
        groups.setdefault(actor, []).append({"code": code, "title": title or "", "links": links})
    d = by_actor_dir()
    for actor, items in groups.items():
        safe = _safe_name(actor)
        obj = {"actor": actor, "count": len(items), "items": items}
        try:
            (d / ("%s.json" % safe)).write_text(
                json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            lines = ["# %s (%d)" % (actor, len(items)), ""]
            for it in items:
                lines.append("%s\t%s" % (it["code"], (it["links"] or [""])[0]))
            (d / ("%s.txt" % safe)).write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            logger.debug("[ltx] 写 by_actor 失败 %s", actor, exc_info=True)
    logger.info("[ltx] by_actor 数据文件已生成: %d 个演员", len(groups))
