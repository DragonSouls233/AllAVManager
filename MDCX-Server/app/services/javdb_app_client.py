"""JavDB App JSON API 客户端（登录态，绕 Cloudflare 抓元数据/磁力）。

================================================================================
🔴 2026-12-01 重要变更：**服务端已封死匿名通道**
- 匿名（不带 Bearer）调用 search/detail/magnets 一律返回
  `{"success":0,"action":"JWTVerificationError","message":"請登錄帳號"}`。
- 因此本客户端改为**登录态**：POST /api/v1/sessions（form: 公共参数 + 账号密码）
  换 JWT，之后所有请求带 `authorization: Bearer <token>`。
- 凭据来源：config.yaml `crawler.javdb_app_token` 或 `javdb_app_username/password`
  （用户 2026-12-01 注册了专用登录号，避免主号被风控）。
- token 缓存：进程内 `_PROCESS_TOKEN` → `data/javdb_app_token.json` → 账号登录，
  只在鉴权失效（JWTVerificationError 等）时重登一次，避免高频登录触发风控。
================================================================================

来源：逆向 javdb-cli（Go）的 jdsignature 签名 + auth endpoint。
- Host: https://jdforrepam.com （App 镜像域名）
- 签名：jdsignature = f"{ts}.{SUFFIX}.{md5(str(ts) + PREFIX)}"
- 每个请求必须带全套 public query 参数（app_channel/app_version/platform/device_uuid...），否则服务端返回 ParameterInvalid。
- 自动选线（auto_host=True，默认）：通过 /api/v1/startup 探测 + 解密 backup_domains_data
  自动选择最快 API 域名，避免单域名失效导致全挂（见 javdb_autohost.py）。

================================================================================
⚠️ JavDB App API 来源与版本追踪（更新前必读）======================================
权威参考:   https://github.com/FlanChanXwO/javdb-cli   (Go, NOT github.com/javinfo/cli)
本地副本:   G:\\MDCX\\.references\\MDCX-Project-Reference\\ref15-javdb-cli   (submodule, v0.7.2)
            ├── internal/javdb/appapi/endpoint/route/decrypt.go  ← backup_domains 解密
            ├── internal/javdb/appapi/endpoint/route/selector.go ← 自动选线
            ├── internal/javdb/appapi/endpoint/auth/auth.go      ← 登录 POST /api/v1/sessions
            ├── sdk/reversesearch.go                             ← 以图搜番
            └── internal/javdb/appapi/endpoint/magnets/magnets.go← 磁力排序
App 镜像:   https://jdforrepam.com
逆向版本:   JavDB.apk 1.9.28  (app_version=1.9.28, app_version_number=10928)
版本差异:   bdvajstudio 官方 App 已到 v1.9.35 (2026-03-11)，
            但 jdforrepam.com 服务端仍接受 v1.9.28 签名（2026-08 实测通过）。
            何时更新？当 check_command_hint 失败、API 持续返回 ParameterInvalid。
失效信号:   所有 API 调用持续返回 ParameterInvalid / success:false
            （若是 JWTVerificationError = 登录态失效，会自动重登一次；
              账号被风控/封禁才是真失效，需换号）
替代方案:   走 HTML 爬虫降级（javdb.py 内已有）
================================================================================
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

# 维护元数据：给后续更新/排障用的集中入口（单点修改）
JAVDB_APP_API_META = {
    # 在线参考源：github.com/FlanChanXwO/javdb-cli（注意：不是 github.com/javinfo/cli，那是商业 API CLI）
    "source_repo": "https://github.com/FlanChanXwO/javdb-cli",
    "source_version": "v0.7.2",
    # 本地参考副本（git submodule，位于参考项目集中目录，可批量更新）：
    #   G:\MDCX\.references\MDCX-Project-Reference\ref15-javdb-cli
    #   ├─ internal/javdb/appapi/endpoint/route/decrypt.go   # backup_domains_data 解密
    #   ├─ internal/javdb/appapi/endpoint/route/selector.go  # 自动选线
    #   ├─ internal/javdb/appapi/endpoint/magnets/magnets.go # 磁力排序
    #   └─ sdk/reversesearch.go                              # 以图搜番
    "local_reference": r"G:\MDCX\.references\MDCX-Project-Reference\ref15-javdb-cli",
    "synced_features": [
        "自动选线 (v0.6.0)  → javdb_autohost.py + auto_host",
        "以图搜番 (v0.7.0)  → javdb_reverse_search.py (AVScan)",
        "磁力排序筛选 (v0.7.2)→ rank_magnets/filter_magnets",
        "统一投影 (v0.6.0)  → project_movie/project_magnet",
        "演员别名补全 (mdcx-diy) → fetch_actor_aliases + app/utils/actor_name_utils.py",
    ],
    "mirror_host": "https://jdforrepam.com",
    "app_version": "1.9.28",
    "app_version_number": "10928",
    "reverse_target": "JavDB.apk 1.9.28",
    "deprecated_after": None,           # 一旦确认上游常量失效，在此填失效日期
    "check_command_hint":
        "python -c \"import asyncio; from app.services.javdb_app_client import JavDBAppClient;"
        "asyncio.run((lambda c: (print('OK'), c.close()))(JavDBAppClient()))\"",
    "update_steps": [
        "1. 拉取最新参考: git clone https://github.com/FlanChanXwO/javdb-cli (或同步到 .references/GitHub/)",
        "2. 看 internal/javdb/protocol/signature/sign.go 的 Prefix / Suffix 是否变了",
        "3. 同步到下方 _JAVDB_APP_SIGN_PREFIX / _JAVDB_APP_SIGN_SUFFIX",
        "4. 看 internal/javdb/appapi/device.go 是否改了 app_version / device_id 生成规则",
        "5. 同步到 _APP_VERSION / _APP_VERSION_NUMBER / _build_device_uuid()",
        "6. 跑 check_command_hint 确认",
    ],
}

log = logging.getLogger(__name__)

# --- 签名常量（逆向自 JavDB.apk 1.9.28，与 App 版本强绑定） -------------------
_JAVDB_APP_SIGN_PREFIX = (
    "71cf27bb3c0bcdf207b64abecddc970098c7421ee7203b9cdae54478478a199e7d5a6e1a"
    "57691123c1a931c057842fb73ba3b3c83bcd69c17ccf174081e3d8aa"
)
_JAVDB_APP_SIGN_SUFFIX = "lpw6vgqzsp"

_BASE_URL = "https://jdforrepam.com"
_USER_AGENT = "Dart/3.4 (dart:io)"
_APP_VERSION = "1.9.28"
_APP_VERSION_NUMBER = "10928"
_LANG = "en"

# --- 登录态（2026-12-01）------------------------------------------------------
# 服务端已封死匿名通道：search/detail/magnets 不带 Bearer 一律
# `{"success":0,"action":"JWTVerificationError","message":"請登錄帳號"}`。
# 登录端点（逆向自 ref15-javdb-cli internal/javdb/appapi/endpoint/auth/auth.go）：
#   POST /api/v1/sessions  form: 公共参数 + username + password
#   → data.token（JWT，无 exp claim，服务端可随时失效）
# 之后所有请求带 header `authorization: Bearer <token>`。
_LOGIN_PATH = "/api/v1/sessions"
# 命中这些 action 视为登录态失效 ⇒ 清 token 重登一次
_AUTH_ERROR_ACTIONS = {
    "JWTVerificationError",
    "Unauthorized",
    "TokenExpired",
    "TokenInvalid",
    "LoginRequired",
}
# token 落盘缓存（跨进程/重启复用，减少登录次数以降低风控风险）。
# 存 data/javdb_app_token.json，与 config.yaml 分离，避免动生产配置。
_TOKEN_CACHE_FILE = "javdb_app_token.json"

# 进程级 token 复用：刮削每次都会 new 一个 client，若只靠落盘缓存仍要读文件；
# 这里再存一份内存 token，同一进程内多次刮削只登录一次（避免触发风控）。
_PROCESS_TOKEN: dict = {"token": None, "username": None}


def _token_cache_path() -> Optional[Path]:
    """token 缓存文件路径；解析失败返回 None（不缓存，仅进程内）。"""
    try:
        from app.config.manager import DATA_DIR

        return Path(DATA_DIR) / _TOKEN_CACHE_FILE
    except Exception:  # noqa: BLE001
        return None


def _load_cached_token(username: Optional[str]) -> Optional[str]:
    """读取落盘 token；账号不匹配或文件损坏则忽略。"""
    p = _token_cache_path()
    if p is None or not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        tok = str(obj.get("token") or "").strip()
        cached_user = str(obj.get("username") or "").strip()
        if not tok:
            return None
        if username and cached_user and cached_user != username:
            # 换了账号，旧 token 不可复用
            return None
        return tok
    except Exception:  # noqa: BLE001
        return None


def _save_cached_token(token: str, username: Optional[str]) -> None:
    """写入落盘 token（失败仅告警，不影响主链路）。"""
    p = _token_cache_path()
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(
                {"token": token, "username": username or "", "ts": int(time.time())},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001
        log.debug("写入 JavDB token 缓存失败: %s", e)


# --- BannedUser 熔断与登录冷却（2026-12-29）--------------------------------
# 背景：账号被 JAVDB 判定浏览过快返回 BannedUser（临时封禁、自动解封）时，
# 若继续反复提交验证码登录会延长封禁；此前 _login_v2 一次最多重试 10 次、
# _request 外层重试还会重复触发 login，导致单次请求放大成几十次登录请求。
_BAN_CACHE_FILE = "javdb_app_ban.json"
_BAN_DEFAULT_COOLDOWN_SEC = 6 * 3600
_PROCESS_BAN_UNTIL: list[float] = [0.0]
_LOGIN_FAIL_UNTIL: list[float] = [0.0]


def _ban_cache_path() -> Optional[Path]:
    try:
        from app.config.manager import DATA_DIR
        return Path(DATA_DIR) / _BAN_CACHE_FILE
    except Exception:  # noqa: BLE001
        return None


def read_ban_state() -> dict:
    """返回当前 JAVDB 账号封禁冷却状态（``active=True`` 时禁止一切自动重登/请求）。"""
    until = float(_PROCESS_BAN_UNTIL[0] or 0.0)
    msg = ""
    p = _ban_cache_path()
    if p is not None and p.exists():
        try:
            obj = json.loads(p.read_text(encoding="utf-8") or "{}")
            until = max(until, float(obj.get("banned_until") or 0))
            msg = str(obj.get("message") or "")
        except Exception:  # noqa: BLE001
            pass
    now = time.time()
    if until > now:
        return {
            "active": True,
            "banned_until": until,
            "remaining_seconds": int(until - now),
            "message": msg,
        }
    return {"active": False, "banned_until": 0, "remaining_seconds": 0, "message": msg if until > 0 else ""}


def _record_ban(message: str) -> dict:
    """记录 BannedUser 冷却截止时间并落盘（默认 6 小时，能从消息解析时长则按消息）。"""
    import re as _re
    cooldown = float(_BAN_DEFAULT_COOLDOWN_SEC)
    m = _re.search(r"(\d+(?:\.\d+)?)\s*(day|days|hour|hours|hr|hrs|minute|minutes|min|mins)\b", str(message or ""), _re.I)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        if unit.startswith("day"):
            cooldown = val * 86400
        elif unit.startswith(("hour", "hr")):
            cooldown = val * 3600
        else:
            cooldown = val * 60
    cooldown = max(1800.0, min(cooldown, 172800.0))  # 30 分钟 ~ 48 小时之间
    until = time.time() + cooldown
    _PROCESS_BAN_UNTIL[0] = until
    p = _ban_cache_path()
    if p is not None:
        try:
            p.write_text(
                json.dumps({"banned_until": until, "message": str(message or "")[:400], "ts": int(time.time())}, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as e:  # noqa: BLE001
            log.debug("写入 JavDB 封禁冷却文件失败: %s", e)
    return read_ban_state()


def _clear_ban_state() -> None:
    _PROCESS_BAN_UNTIL[0] = 0.0
    p = _ban_cache_path()
    if p is not None:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"banned_until": 0, "message": "", "ts": int(time.time())}, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

# search movie_type 分区掩码
ZONES = {
    "censored": 0,    # 有码
    "uncensored": 1,  # 无码
    "western": 2,     # 西方
    "fc2": 3,         # FC2
}


def make_signature(ts: int) -> str:
    """生成 jdsignature。

    >>> make_signature(1784134914)
    '1784134914.lpw6vgqzsp.85b53cc0034eff62f361723615a3b8e3'
    """
    return f"{ts}.{_JAVDB_APP_SIGN_SUFFIX}." + hashlib.md5(
        f"{ts}{_JAVDB_APP_SIGN_PREFIX}".encode("utf-8")
    ).hexdigest()


@dataclass
class JavDBAppMagnet:
    name: str = ""
    hash: str = ""
    size: int = 0            # JavDB 以 MB 为单位
    cnsub: bool = False      # 是否有中文字幕
    hd: bool = False         # 是否高清
    files_count: int = 0
    created_at: str = ""     # 形如 "09/05/2021"
    pikpak_url: str = ""
    magnet_uri: str = ""     # 由 hash 构造的标准 magnet 链接


@dataclass
class JavDBAppMovie:
    id: str = ""
    number: str = ""         # 番号（如 ABP-123）
    title: str = ""
    origin_title: str = ""
    thumb_url: str = ""
    cover_url: str = ""
    duration: int = 0
    magnets_count: int = 0
    release_date: str = ""
    has_cnsub: bool = False
    has_preview_video: bool = False
    raw: dict = field(default_factory=dict)


def _safe_int(v: Any) -> int:
    """宽松整数解析：兼容 int/float/带前缀数字字符串（如 '1.2GB'、'123MB'）。

    移植自 javdb-cli magnets.go anyInt 语义（只取前导数字）。
    """
    if v is None:
        return 0
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    m = re.match(r"\d+", s)
    return int(m.group()) if m else 0


def _parse_magnet(raw: dict) -> JavDBAppMagnet:
    h = (raw.get("hash") or "").strip()
    return JavDBAppMagnet(
        name=raw.get("name") or "",
        hash=h,
        size=_safe_int(raw.get("size")),
        cnsub=bool(raw.get("cnsub") or False),
        hd=bool(raw.get("hd") or False),
        files_count=_safe_int(raw.get("files_count")),
        created_at=raw.get("created_at") or "",
        pikpak_url=raw.get("pikpak_url") or "",
        magnet_uri=f"magnet:?xt=urn:btih:{h}" if h else "",
    )


# --- 统一投影（移植 javdb-cli v0.6.0 统一 movie/magnet 投影语义）----------------

def project_movie(raw: dict) -> dict:
    """宽松影片行投影：任意原始 dict → 统一字段（JavDBAppMovie 结构）。"""
    return {
        "id": raw.get("id") or "",
        "number": raw.get("number") or "",
        "title": raw.get("title") or "",
        "origin_title": raw.get("origin_title") or "",
        "thumb_url": raw.get("thumb_url") or "",
        "cover_url": raw.get("cover_url") or "",
        "duration": _safe_int(raw.get("duration")),
        "magnets_count": _safe_int(raw.get("magnets_count")),
        "release_date": raw.get("release_date") or "",
        "has_cnsub": bool(raw.get("has_cnsub") or False),
        "has_preview_video": bool(raw.get("has_preview_video") or False),
    }


def project_magnet(raw: dict) -> dict:
    """宽松磁力行投影：任意原始 dict → 统一字段（JavDBAppMagnet 结构）。"""
    h = (raw.get("hash") or "").strip()
    return {
        "name": raw.get("name") or "",
        "hash": h,
        "size": _safe_int(raw.get("size")),
        "cnsub": bool(raw.get("cnsub") or False),
        "hd": bool(raw.get("hd") or False),
        "files_count": _safe_int(raw.get("files_count")),
        "created_at": raw.get("created_at") or "",
        "pikpak_url": raw.get("pikpak_url") or "",
        "magnet_uri": f"magnet:?xt=urn:btih:{h}" if h else "",
    }


# --- 磁力排序/筛选（移植 javdb-cli v0.7.2 magnets.go）----------------------------

def magnet_better(a: "JavDBAppMagnet", b: "JavDBAppMagnet") -> bool:
    """a 是否优于 b：cnsub > hd > size > files_count（MagnetBetter）。"""
    return (bool(a.cnsub), bool(a.hd), a.size, a.files_count) > (
        bool(b.cnsub), bool(b.hd), b.size, b.files_count)


def rank_magnets(magnets: list["JavDBAppMagnet"], count: int = 0) -> list["JavDBAppMagnet"]:
    """稳定排序磁力列表并按 count 截取；count<=0 返回全部排序结果。不修改输入。"""
    if not magnets:
        return magnets
    ranked = sorted(magnets, key=lambda m: (bool(m.cnsub), bool(m.hd), m.size, m.files_count), reverse=True)
    if count > 0 and count < len(ranked):
        ranked = ranked[:count]
    return ranked


def filter_magnets(
    magnets: list["JavDBAppMagnet"],
    cnsub: bool = False,
    hd: bool = False,
    min_size: int = 0,
) -> list["JavDBAppMagnet"]:
    """按 cnsub/hd/最小体积筛选（FilterMagnets）。"""
    out: list[JavDBAppMagnet] = []
    for m in magnets:
        if cnsub and not m.cnsub:
            continue
        if hd and not m.hd:
            continue
        if min_size > 0 and m.size < min_size:
            continue
        out.append(m)
    return out


# 自动选线进程内缓存：选线结果 + 上次线路（下次优先验证复用，对应 selector 的
# PreferredHost 语义）。跨进程持久化由上层（如 config 或独立存储）自行处理。
class _AutoHostStore:
    def __init__(self) -> None:
        self._value: Optional[str] = None

    def get(self) -> Optional[str]:
        return self._value

    def set(self, host: str) -> None:
        self._value = host


_AUTO_HOST_CACHE = _AutoHostStore()
_AUTO_HOST_PREFERRED = _AutoHostStore()


class JavDBAppClient:
    """JavDB 匿名 App API 客户端。

    用法：
        client = JavDBAppClient()
        movie = await client.search_movie("ABP-123")      # 精确匹配番号
        magnets = await client.get_magnets(movie.id)      # 取磁力
    """

    def __init__(
        self,
        base_url: str = _BASE_URL,
        proxy: Optional[str] = None,
        timeout: float = 30.0,
        retries: int = 2,
        lang: str = _LANG,
        auto_host: bool = False,
        username: Optional[str] = None,
        password: Optional[str] = None,
        token: Optional[str] = None,
        use_v2: bool = True,
    ):
        self._auto_host = auto_host or (base_url == "auto")
        self._base: Optional[str] = None if self._auto_host else base_url.rstrip("/")
        self._proxy = proxy
        self._timeout = timeout
        self._retries = retries
        self._lang = lang
        self._device_uuid = str(uuid.uuid4())
        self._http: Optional[httpx.AsyncClient] = None
        # 2026-12-18：v1.9.28 jdsignature 已被服务端拒绝（UpgradeRequired），
        # 默认使用 X-JD v2 签名 + 匿名设备登记。use_v2=False 可回退旧签名（排障用）。
        self._use_v2 = use_v2
        self._v2_creds: Optional[dict] = None
        self._v2_creds_lock: Optional[asyncio.Lock] = None
        # 登录态：预置 token 优先，其次落盘缓存，最后用账号密码登录
        self._username = (username or "").strip() or None
        self._password = password or None
        self._token: Optional[str] = (token or "").strip() or None
        self._token_lock: Optional[asyncio.Lock] = None
        # 最近一次请求错误分类（供调用方区分「真的没有数据」与「请求失败/被封」）
        self.last_error_action: Optional[str] = None
        self.last_error_http: Optional[int] = None
        self.last_error_message: str = ""

    def has_credentials(self) -> bool:
        """是否具备登录能力（预置 token 或账号密码）。"""
        return bool(self._token or (self._username and self._password))

    async def ensure_base(self) -> str:
        """确保已选定 API host（自动选线模式惰性完成一次，结果进程内缓存）。

        返回最终 base url。自动选线失败回退官方镜像 _BASE_URL。
        """
        if self._base is not None:
            return self._base
        # 2026-12-18：v2 模式下跳过 v1 startup 自动选线——服务端已对 v1 探测
        # 全部返回 UpgradeRequired，探测纯属浪费（实测 ~12s）。v2 默认域名
        # jdforrepam.com 稳定，且客户端有 DeviceExpired 重试兜底。
        if self._use_v2:
            self._base = _BASE_URL
            return self._base
        from app.services.javdb_autohost import select_auto_host

        cached = _AUTO_HOST_CACHE.get()
        if cached is not None:
            self._base = cached
            return self._base
        try:
            result = await select_auto_host(
                preferred=_AUTO_HOST_PREFERRED.get(),
                proxy=self._proxy,
                timeout=min(self._timeout, 8.0),
                lang=self._lang,
            )
            host = result.host
            _AUTO_HOST_CACHE.set(host)
            _AUTO_HOST_PREFERRED.set(host)
            log.info("JavDB App API 自动选线: %s (%.0fms)", host, result.latency * 1000)
        except Exception as e:  # noqa: BLE001
            log.warning("JavDB App API 自动选线失败，回退 %s: %s", _BASE_URL, e)
            host = _BASE_URL
        self._base = host
        return self._base

    async def _get_client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=self._timeout,
                proxy=self._proxy,
                headers={"User-Agent": _USER_AGENT},
                follow_redirects=True,
            )
        return self._http

    def _public_params(self) -> dict[str, str]:
        return {
            "app_channel": "official",
            "app_version": _APP_VERSION,
            "app_version_number": _APP_VERSION_NUMBER,
            "platform": "android",
            "system_version": "13",
            "device_model": "Pixel 6",
            "device_name": "Pixel",
            "device_uuid": self._device_uuid,
        }

    # --- X-JD v2 支持（2026-12-18）-----------------------------------------
    async def _v2_device(self, force: bool = False) -> Optional[dict]:
        """获取匿名设备凭据：内存 → 落盘 → 匿名登记。失败返回 None。"""
        if self._v2_creds and not force:
            return self._v2_creds
        if self._v2_creds_lock is None:
            self._v2_creds_lock = asyncio.Lock()
        async with self._v2_creds_lock:
            if self._v2_creds and not force:
                return self._v2_creds
            try:
                from app.services.javdb_anon_client import (
                    _load_device, _save_device,
                )
                from app.services.javdb_v2_signature import (
                    APP_KEY, APP_KEY_ID, DEVICE_REGISTER_PATH, registration_headers,
                )
                if not force:
                    cached = _load_device()
                    if cached:
                        self._v2_creds = cached
                        return cached
                c = await self._get_client()
                headers, _, _ = registration_headers(method="POST", path=DEVICE_REGISTER_PATH)
                r = await c.post(_BASE_URL + DEVICE_REGISTER_PATH, content=b"", headers=headers)
                data = (r.json() or {}).get("data") or {}
                did, dsec = data.get("device_id"), data.get("device_secret")
                if not (did and dsec):
                    log.warning("JavDB v2 设备登记失败: %s", str(data)[:120])
                    return None
                self._v2_creds = {"device_id": did, "device_secret": dsec}
                _save_device(self._v2_creds)
                log.info("JavDB v2 匿名设备登记成功")
                return self._v2_creds
            except Exception as e:  # noqa: BLE001
                log.warning("JavDB v2 设备凭据获取失败: %s: %s", type(e).__name__, e)
                return None

    def _v2_headers(
        self, creds: dict, method: str, path: str, query: str,
        body: bytes, token: Optional[str] = None,
    ) -> dict[str, str]:
        from app.services.javdb_v2_signature import request_headers
        h = request_headers(
            device_id=creds["device_id"], device_secret=creds["device_secret"],
            method=method, path=path, query=query, body=body, token=token,
            language=self._lang, user_agent="Dart/3.14 (dart:io)",
        )
        h["Accept"] = "application/json"
        return h

    async def login(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Optional[str]:
        """登录 JavDB App，成功后缓存 token 并返回；失败返回 None。

        端点 `POST /api/v1/sessions`（form: 公共参数 + username/password）。
        服务端返回 `{"success":1,"data":{"token":...}}`。
        """
        user = (username or self._username or "").strip()
        pwd = password or self._password or ""
        if not user or not pwd:
            log.warning("JavDB App 登录跳过：未配置用户名/密码")
            return None
        bs = read_ban_state()
        if bs.get("active"):
            self.last_error_action = "BannedUser"
            self.last_error_message = bs.get("message") or ""
            log.info("JavDB 账号处于封禁冷却中（剩 %s 分钟），跳过重登保护账号", int(bs["remaining_seconds"] / 60))
            return None
        if _LOGIN_FAIL_UNTIL[0] > time.time():
            self.last_error_action = self.last_error_action or "LoginCooldown"
            log.debug("JavDB 登录失败冷却中，暂不重登")
            return None

        # ---- X-JD v2 登录（服务端要求图形验证码）----
        if self._use_v2:
            return await self._login_v2(user, pwd)

        base = await self.ensure_base()
        client = await self._get_client()
        ts = int(time.time())
        form = self._public_params()
        form["username"] = user
        form["password"] = pwd
        headers = {
            "Accept": "application/json",
            "accept-language": self._lang,
            "jdsignature": make_signature(ts),
        }
        try:
            r = await client.post(f"{base}{_LOGIN_PATH}", data=form, headers=headers)
        except httpx.HTTPError as e:
            log.warning("JavDB App 登录请求失败: %s: %s", type(e).__name__, e)
            return None
        if r.status_code >= 400:
            log.warning("JavDB App 登录 HTTP %s: %s", r.status_code, r.text[:200])
            return None
        try:
            env = r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("JavDB App 登录响应非 JSON: %s", e)
            return None
        if not env.get("success"):
            act = str(env.get("action") or "")
            msg = str(env.get("message") or "")
            self.last_error_action = act or None
            self.last_error_message = msg[:300]
            log.warning(
                "JavDB App 登录失败: action=%s message=%s",
                env.get("action"), env.get("message"),
            )
            if act == "BannedUser":
                _record_ban(msg)
            _LOGIN_FAIL_UNTIL[0] = time.time() + 90
            return None
        data = env.get("data") or {}
        tk = str(data.get("token") or data.get("access_token") or "").strip()
        if not tk:
            log.warning("JavDB App 登录响应缺少 token")
            return None
        self._token = tk
        self._username = user
        if password:
            self._password = password
        _PROCESS_TOKEN["token"] = tk
        _PROCESS_TOKEN["username"] = user
        _save_cached_token(tk, user)
        uid = (data.get("user") or {}).get("id") if isinstance(data.get("user"), dict) else None
        log.info("JavDB App 登录成功: user=%s uid=%s", user, uid)
        return tk

    async def _login_v2(
        self, user: str, pwd: str, max_retry: int = 2
    ) -> Optional[str]:
        """X-JD v2 登录：验证码挑战 → OCR → 提交 → token。

        2026-12-29 风控保护：默认最多 2 次尝试（原 10 次），遇到 ``BannedUser``
        立即熔断停止，``InvalidCaptcha`` 间隔 2s 再试；全部失败后设 90s 登录冷却。
        """
        import base64
        from urllib.parse import urlencode
        from app.services.javdb_login_v2 import CAPTCHA_PATH, LOGIN_PATH, _ocr

        creds = await self._v2_device()
        if not creds:
            return None
        client = await self._get_client()
        for attempt in range(max_retry):
            if read_ban_state().get("active"):
                self.last_error_action = "BannedUser"
                return None
            # 1) 取验证码（POST，公共参数做 form，body 即签名输入）
            body = urlencode(sorted(self._public_params().items())).encode()
            h = self._v2_headers(creds, "POST", CAPTCHA_PATH, "", body)
            h["content-type"] = "application/x-www-form-urlencoded"
            try:
                cr = await client.post(_BASE_URL + CAPTCHA_PATH, content=body, headers=h)
                ch = (cr.json() or {}).get("data") or {}
            except Exception as e:  # noqa: BLE001
                log.debug("v2 验证码获取失败: %s", type(e).__name__)
                return None
            if not ch.get("image") or not ch.get("captcha_key"):
                log.debug("v2 验证码响应缺字段")
                return None
            # 2) OCR（可插拔）
            answer = _ocr(base64.b64decode(ch["image"]))
            if not answer:
                log.warning("JavDB v2 验证码无法识别（%d/%d）", attempt + 1, max_retry)
                if attempt + 1 < max_retry:
                    await asyncio.sleep(2.0)
                continue
            # 3) 提交登录
            params = self._public_params()
            params.update({
                "username": user, "password": pwd,
                "captcha_key": ch["captcha_key"], "captcha": answer,
            })
            body = urlencode(sorted(params.items())).encode()
            h = self._v2_headers(creds, "POST", LOGIN_PATH, "", body)
            h["content-type"] = "application/x-www-form-urlencoded"
            try:
                r = await client.post(_BASE_URL + LOGIN_PATH, content=body, headers=h)
                env = r.json()
            except Exception as e:  # noqa: BLE001
                log.debug("v2 登录请求失败: %s", type(e).__name__)
                return None
            if str(env.get("success")) in ("1", "True", "true"):
                data = env.get("data") or {}
                tk = str(data.get("token") or data.get("access_token") or "").strip()
                if tk:
                    self._token = tk
                    self._username = user
                    self._password = pwd
                    _PROCESS_TOKEN["token"] = tk
                    _PROCESS_TOKEN["username"] = user
                    _save_cached_token(tk, user)
                    log.info("JavDB v2 登录成功（第 %d 次）", attempt + 1)
                    return tk
            action = str(env.get("action") or "")
            msg = str(env.get("message") or "")
            self.last_error_action = action or None
            self.last_error_message = msg[:300]
            if action == "BannedUser":
                _record_ban(msg)
                log.warning("JavDB 账号触发临时封禁（BannedUser），已熔断停止登录：%s", msg[:200])
                return None
            log.debug("v2 登录未成功: action=%s（%d/%d）", action, attempt + 1, max_retry)
            if attempt + 1 < max_retry:
                await asyncio.sleep(2.0)
        _LOGIN_FAIL_UNTIL[0] = time.time() + 90
        return None

    async def _ensure_token(self) -> Optional[str]:
        """取登录 token：进程内 → 进程级共享 → 落盘缓存 → 账号密码登录。"""
        if self._token:
            return self._token
        if self._token_lock is None:
            self._token_lock = asyncio.Lock()
        async with self._token_lock:
            if self._token:
                return self._token
            shared = _PROCESS_TOKEN.get("token")
            shared_user = _PROCESS_TOKEN.get("username")
            if shared and (not self._username or not shared_user or shared_user == self._username):
                self._token = shared
                return shared
            cached = _load_cached_token(self._username)
            if cached:
                self._token = cached
                _PROCESS_TOKEN["token"] = cached
                _PROCESS_TOKEN["username"] = self._username
                return cached
            if self._username and self._password:
                return await self.login()
            return None

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        form: Optional[dict] = None,
        auth: bool = True,
    ) -> Optional[dict]:
        """发送带签名 + public 参数的请求，返回 data 字段；失败返回 None。

        auth=True（默认）自动携带登录态，鉴权失效时清 token 重登一次。
        """
        self.last_error_action = None
        self.last_error_http = None
        self.last_error_message = ""
        if auth and read_ban_state().get("active"):
            self.last_error_action = "BannedUser"
            return None
        base = await self.ensure_base()
        client = await self._get_client()
        last_err: Optional[Exception] = None
        relogged = False
        v2_creds = await self._v2_device() if self._use_v2 else None
        device_relogged = False
        for _ in range(self._retries + 1):
            token = await self._ensure_token() if auth else None
            q = self._public_params()
            if params:
                q.update({k: str(v) for k, v in params.items() if v is not None})

            if self._use_v2 and v2_creds:
                # v2：query 必须排序编码，且签名用完全相同的串
                from urllib.parse import urlencode
                query = urlencode(sorted(q.items()))
                url = f"{base}{path}?" + query
                form_body = urlencode(sorted(form.items())).encode() if form else b""
                headers = self._v2_headers(v2_creds, method, path, query, form_body, token)
            else:
                ts = int(time.time())
                url = f"{base}{path}?" + "&".join(f"{k}={v}" for k, v in q.items())
                headers = {
                    "Accept": "application/json",
                    "accept-language": self._lang,
                    "jdsignature": make_signature(ts),
                }
                if token:
                    headers["Authorization"] = f"Bearer {token}"
            try:
                if form is not None:
                    r = await client.request(method, url, headers=headers, data=dict(form))
                else:
                    r = await client.request(method, url, headers=headers)
            except httpx.HTTPError as e:
                last_err = e
                self.last_error_http = 0
                self.last_error_action = "NetworkError"
                continue
            if r.status_code >= 400:
                last_err = RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
                self.last_error_http = r.status_code
                self.last_error_action = "HTTPError"
                if r.status_code == 429:
                    log.warning("JavDB app api 返回 HTTP 429 限流，立即停止本轮重试")
                    return None
                continue
            try:
                env = r.json()
            except Exception as e:  # noqa: BLE001
                last_err = e
                self.last_error_action = "InvalidJson"
                continue
            if not env.get("success"):
                action = str(env.get("action") or "")
                self.last_error_action = action or None
                self.last_error_message = str(env.get("message") or "")[:300]
                if action == "BannedUser":
                    _record_ban(self.last_error_message)
                    log.warning("JavDB 接口返回 BannedUser（账号临时封禁），立即熔断：%s", self.last_error_message[:200])
                    return None
                # v2 设备失效 ⇒ 强制重登设备一次并重试（不占传输重试）
                if self._use_v2 and action == "DeviceExpired" and not device_relogged:
                    log.info("JavDB v2 设备失效，重新登记后重试")
                    fresh = await self._v2_device(force=True)
                    if fresh:
                        v2_creds = fresh
                        device_relogged = True
                        continue
                # 登录态失效 ⇒ 清 token 重登一次（只一次，避免账号异常时死循环）
                if (
                    auth and not relogged
                    and action in _AUTH_ERROR_ACTIONS
                    and self._username and self._password
                ):
                    log.info("JavDB App 登录态失效(%s)，重新登录后重试", action)
                    self._token = None
                    _PROCESS_TOKEN["token"] = None
                    _PROCESS_TOKEN["username"] = None
                    relogged = True
                    if await self.login():
                        continue
                # 服务端业务错误（success:0）：ParameterInvalid / ResourceNotFound 等
                log.debug("JavDB app api biz error: %s", action)
                return None
            return env.get("data")
        if last_err:
            log.warning("JavDB app api request failed after retries: %s", last_err)
        return None

    async def search_movie(
        self, code: str, zone: Optional[str] = None
    ) -> Optional[JavDBAppMovie]:
        """按番号搜索，返回精确匹配（number==code）的电影；无精确匹配则返回首个相关项。

        若传了 zone（分区过滤）但未命中精确匹配，自动去掉分区限制全量重搜一次，
        避免 JavDB 分区索引不全导致漏判——调用方无需感知。
        """
        cu = code.upper().replace("-", "")
        movies = await self._search_raw(code, zone)
        best = self._find_exact(movies, cu)
        if best is None and zone and zone in ZONES:
            movies = await self._search_raw(code, None)
            best = self._find_exact(movies, cu)
        if best is None and movies:
            best = movies[0]
        if best is None:
            return None
        return JavDBAppMovie(
            id=best.get("id") or "",
            number=best.get("number") or "",
            title=best.get("title") or "",
            origin_title=best.get("origin_title") or "",
            thumb_url=best.get("thumb_url") or "",
            cover_url=best.get("cover_url") or "",
            duration=int(best.get("duration") or 0),
            magnets_count=int(best.get("magnets_count") or 0),
            release_date=best.get("release_date") or "",
            has_cnsub=bool(best.get("has_cnsub") or False),
            has_preview_video=bool(best.get("has_preview_video") or False),
            raw=best,
        )

    async def _search_raw(self, code: str, zone: Optional[str]) -> list[dict]:
        """按番号 + 可选分区执行一次搜索，返回原始 movie 列表。"""
        params: dict[str, Any] = {"q": code, "page": 1}
        if zone and zone in ZONES:
            params["movie_type"] = ZONES[zone]
        data = await self._request("GET", "/api/v2/search", params)
        if not data:
            return []
        return (data.get("movies") or []) if isinstance(data, dict) else []

    @staticmethod
    def _find_exact(movies: list[dict], code_upper_clean: str) -> Optional[dict]:
        """在搜索结果中找番号精确匹配的条目。"""
        for m in movies:
            num = (m.get("number") or "").upper().replace("-", "")
            if num == code_upper_clean:
                return m
        return None

    async def fetch_actor_index(
        self,
        zone: str = "censored",
        max_pages: int = 100,
        limit: int = 50,
        with_gender: bool = False,
    ) -> dict[str, list[str]]:
        """翻页抓取演员目录，返回 {actor_id: [全部名字]}（匿名 App API，免登录不绑 IP）。

        端点 /api/v1/actors?type={zone}&page=N&limit=M：
        - type 分区：censored=0 / uncensored=1 / western=2 / fc2=3
        - 每条含 name（主名）、name_zht（繁体名）、other_name（曾用名，逗号分隔）
        - 2026-10-05 实测：目录项**带 `gender` 字段**（0=女 / 1=男），
          with_gender=True 时返回 {actor_id: {names:[...], gender:int, avatar_url:str}}，
          供一次性构建男演员排除名单（见 scripts/_fetch_male_actor_index.py）。
        翻页直到 actors 为空或达到 max_pages。
        """
        if zone not in ZONES:
            raise ValueError(f"未知分区: {zone}")
        index: dict = {}
        for page in range(1, max_pages + 1):
            data = await self._request(
                "GET",
                "/api/v1/actors",
                {"page": page, "type": ZONES[zone], "limit": limit},
            )
            if not data:
                break
            actors = data.get("actors") or []
            if not actors:
                break
            for a in actors:
                aid = (a.get("id") or "").strip()
                if not aid:
                    continue
                names: list[str] = []
                for raw in (
                    a.get("name") or "",
                    a.get("name_zht") or "",
                    (a.get("other_name") or "").replace("，", ","),
                ):
                    for n in raw.split(","):
                        n = n.strip()
                        if n and n not in names:
                            names.append(n)
                if not names:
                    continue
                if with_gender:
                    try:
                        g = int(a.get("gender") or 0)
                    except (TypeError, ValueError):
                        g = 0
                    index[aid] = {
                        "names": names,
                        "gender": g,
                        "avatar_url": str(a.get("avatar_url") or ""),
                    }
                else:
                    index[aid] = names
            if page % 20 == 0:
                log.info(f"JavDB App API 演员目录已抓取 {page} 页，累计 {len(index)} 人")
        return index

    async def get_magnets(
        self,
        movie_id: str,
        limit: Optional[int] = None,
        sort: bool = True,
    ) -> list[JavDBAppMagnet]:
        """按 App movie id 取磁力列表。

        默认按优先规则（cnsub > hd > size > files_count）稳定排序（v0.7.2 磁力排序）；
        limit>0 时截取前 N 条（对应 search --magnets N 语义）。
        """
        if not movie_id:
            return []
        data = await self._request("GET", f"/api/v1/movies/{movie_id}/magnets")
        if not data:
            return []
        raw_list = data.get("magnets") or []
        magnets = [_parse_magnet(r) for r in raw_list if isinstance(r, dict)]
        if sort:
            magnets = rank_magnets(magnets)
        if limit and limit > 0:
            magnets = magnets[:limit]
        return magnets

    async def search_movie_exact(self, code: str) -> Optional[str]:
        """严格番号精确解析：zone=all 搜索，大小写不敏感完整相等（去连字符）。

        零匹配与多重精确匹配都返回 None（不沿用首项回退）。移植自
        javdb-cli v0.7.2 ResolveMovieIDExact。返回 movie id 供以图搜番联动。
        """
        cu = code.upper().replace("-", "")
        movies = await self._search_raw(code, None)
        exact = [
            m for m in movies
            if (m.get("number") or "").upper().replace("-", "") == cu
        ]
        if len(exact) != 1:
            return None
        return exact[0].get("id") or None

    async def get_movie_detail(self, movie_id: str) -> Optional[dict]:
        """取电影详情（/api/v4/movies/{id}）。"""
        if not movie_id:
            return None
        return await self._request("GET", f"/api/v4/movies/{movie_id}")

    async def fetch_actor_movies(
        self,
        actor_id: str,
        zone: str = "censored",
        page: int = 1,
        limit: int = 20,
    ) -> dict:
        """按演员页抓取影片列表（/api/v1/movies/tags + filter_by）。

        移植自 ref15-javdb-cli EntityMovies（entity.go / masks.go）：
        filter_by mask 格式 `{zone}:a:{actor_id}`，其中 zone: censored=0/uncensored=1/western=2/fc2=3，
        "a" 为 actor 实体字母（EntityLetters）。

        返回 {"movies": [dict...], "current_page": int}；失败返回空 dict。
        movies 每项含 id/number/title/thumb_url/cover_url/release_date 等字段。
        """
        zone_map = {"censored": 0, "uncensored": 1, "western": 2, "fc2": 3}
        z = zone_map.get((zone or "censored").lower(), 0)
        if not actor_id:
            return {}
        params = {
            "filter_by": f"{z}:a:{actor_id}",
            "sort_by": "release",
            "order_by": "desc",
            "page": str(max(1, page)),
            "limit": str(min(50, max(1, limit))),
        }
        data = await self._request("GET", "/api/v1/movies/tags", params)
        if not data:
            return {}
        movies = (data.get("movies") or []) if isinstance(data, dict) else []
        return {
            "movies": movies,
            "current_page": int(data.get("current_page") or 0),
        }

    async def fetch_actor_card(
        self,
        actor_name: str,
        max_movies: int = 5,
    ) -> Optional[dict]:
        """按演员名反查完整名片（搜索 → 影片详情定位演员 → 演员详情）。

        实测（2026-10-05）：
          - `/api/v1/actors/{id}` **不含 gender**（keys 里只有 name/name_zht/other_name/
            avatar_url/age/birthday/birthplace/blood_type/bust/...），gender 只出现在
            v4 影片详情的 actors[] 里 ⇒ 性别必须从影片详情那一跳取。
          - `other_name` 用**半角逗号 + 空格**分隔（如 `'橋本ありな, 上乃木まな, 岩谷志季'`）。
          - JavDB 主名**可能是罗马字**：`三上悠亜` 搜到的 actor.name 是 `Mikami Yua`
            而 name_zht 才是 `三上悠亜` ⇒ 归一时**以库里的名字为准**，JavDB 的 name
            只能当别名加进去，绝不能反过来改写库里的主名。

        返回 {"id","name","name_zht","other_name","aliases","gender","avatar_url"}，
        任一跳失败返回 None。
        """
        from app.utils.actor_name_utils import actor_name_matches, split_aliases

        target = (actor_name or "").strip()
        if not target:
            return None
        data = await self._request("GET", "/api/v2/search", {"q": target, "page": 1})
        if not data:
            return None
        movies = data.get("movies") or []
        for movie in movies[:max_movies]:
            mid = (movie.get("id") or "").strip()
            if not mid:
                continue
            detail = await self.get_movie_detail(mid)
            if not detail:
                continue
            actors = (detail.get("movie") or {}).get("actors") or []
            for actor in actors:
                if not isinstance(actor, dict):
                    continue
                cand_name = (actor.get("name") or "").strip()
                if not cand_name or not actor_name_matches(target, cand_name):
                    continue
                aid = (actor.get("id") or "").strip()
                if not aid:
                    continue
                # gender 只在这一跳有（v4 详情），单独解析并容错
                try:
                    gender = int(actor.get("gender") or 0)
                except (TypeError, ValueError):
                    gender = 0
                actor_data = await self._request("GET", f"/api/v1/actors/{aid}")
                if not actor_data:
                    continue
                a = (actor_data.get("actor") or {}) if isinstance(actor_data, dict) else {}
                jav_name = (a.get("name") or cand_name).strip()
                return {
                    "id": aid,
                    # JavDB 侧主名/繁体名/曾用名原样保留，归一由调用方按「库名优先」处理
                    "name": jav_name,
                    "name_zht": (a.get("name_zht") or "").strip(),
                    "other_name": a.get("other_name") or "",
                    "aliases": split_aliases(
                        a.get("other_name") or "",
                        a.get("name_zht") or "",
                        target,
                        jav_name,
                    ),
                    "gender": gender,
                    "avatar_url": (a.get("avatar_url") or "").strip(),
                }
        return None

    async def fetch_actor_aliases(
        self,
        actor_name: str,
        max_movies: int = 5,
    ) -> list[str]:
        """按演员名查询别名（JavDB App API 演员详情 other_name 字段）。

        移植自 mdcx-diy（cdlongbow/mdcx-diy）`mdcx/crawlers/javdb_app.py`
        fetch_javdb_aliases（ref22-mdcx-diy）：
        流程: /api/v2/search 搜索演员名 → 前 max_movies 部影片详情 → 匹配演员
        → /api/v1/actors/{id} 详情 other_name 字段拆分别名；并并入 name_zht。
        搜索无结果、未匹配到演员、无别名均返回空列表，由调用方决定如何降级。

        实现已委托给 :meth:`fetch_actor_card`（同一跳取回 gender），避免两处
        匹配逻辑各自漂移。
        """
        card = await self.fetch_actor_card(actor_name, max_movies=max_movies)
        return list(card.get("aliases") or []) if card else []

    async def build_scrape_fields(
        self,
        mv: JavDBAppMovie,
        magnets: list[JavDBAppMagnet],
    ) -> dict:
        """聚合搜索 + v4 详情字段，返回可直接构造 ScrapeResult 的 dict（不含 source）。

        2026-08-18 新增：搜索接口字段极少（无 studio/series/actors/tags/plot），
        v4 详情接口补齐，解决 NFO 系列/演员/标签/简介缺失。
        """
        import re as _re

        detail = await self.get_movie_detail(mv.id) or {}
        dm = (detail.get("movie") or {}) if isinstance(detail, dict) else {}

        # 演员
        from app.crawlers.base import ActorInfo  # 局部导入避免循环依赖

        actors: list[ActorInfo] = []
        # 2026-10-05：JavDB v4 详情 actors[] 明确带 `gender`（0=女 / 1=男，实测
        # MIDE-980 → 森林原人=1、貞松大輔=1、花芽ありす=0）。此前只取 name、丢弃
        # gender ⇒ 男演员被当女演员入库并写进 NFO。这里按性别分流。
        male_actors: list[str] = []
        for a in (dm.get("actors") or []) if isinstance(dm.get("actors"), list) else []:
            if isinstance(a, dict) and a.get("name"):
                # gender 缺失/异常一律当女演员（高精度不追召回，见 actor_gender 设计原则）
                try:
                    is_male = int(a.get("gender") or 0) == 1
                except (TypeError, ValueError):
                    is_male = False
                if is_male:
                    male_actors.append(str(a.get("name")))
                    continue
                actors.append(ActorInfo(
                    name=str(a.get("name")),
                    avatar_url=str(a.get("avatar_url") or "") or None,
                ))

        # 标签/类型（JavDB tag name 常为 "中文名、日文名" 顿号分隔，拆分）
        genres: list[str] = []
        tags: list[str] = []
        for t in (dm.get("tags") or []) if isinstance(dm.get("tags"), list) else []:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            parts = [p.strip() for p in _re.split(r"[、,，/]", str(t.get("name"))) if p.strip()]
            genres.extend(parts)
            tags.extend(parts)
        genres = list(dict.fromkeys(genres))
        tags = list(dict.fromkeys(tags))

        # 样图（v4 详情 preview_images 为 large_url；搜索接口为 thumb）
        sample_images: list[str] = []
        previews = dm.get("preview_images")
        if isinstance(previews, list):
            for p in previews:
                if isinstance(p, dict) and p.get("large_url"):
                    sample_images.append(str(p["large_url"]))
                elif isinstance(p, dict) and p.get("thumb_url"):
                    sample_images.append(str(p["thumb_url"]))
        if not sample_images:
            raw_previews = mv.raw.get("preview_images")
            if isinstance(raw_previews, list):
                for p in raw_previews:
                    if isinstance(p, dict) and p.get("thumb_url"):
                        sample_images.append(str(p["thumb_url"]))

        rating = None
        try:
            if dm.get("score"):
                rating = float(dm["score"])
        except (TypeError, ValueError):
            rating = None

        return {
            "code": mv.number or "",
            "title": mv.title or mv.origin_title or "",
            "original_title": mv.origin_title or "",
            "release_date": dm.get("release_date") or mv.release_date or "",
            "duration": mv.duration or None,
            "plot": str(dm.get("summary") or "") or None,
            "genres": genres,
            "tags": tags,
            "actors": actors,
            "all_actors": [a.name for a in actors],
            "male_actors": male_actors,
            "directors": [str(dm["director_name"])] if dm.get("director_name") else [],
            "studio": str(dm.get("maker_name") or "") or None,
            "maker": str(dm.get("maker_name") or "") or None,
            "label": str(dm.get("publisher_name") or "") or None,
            "series": str(dm.get("series_name") or "") or None,
            "rating": rating,
            "cover_url": mv.cover_url or mv.thumb_url or "",
            "poster_url": mv.cover_url or "",
            "thumb_url": mv.thumb_url or "",
            "sample_images": sample_images,
            "raw_data": {
                "javdb_id": mv.id,
                "source": "javdb_app_api",
                "magnets": [
                    {
                        "name": m.name,
                        "hash": m.hash,
                        "size": m.size,
                        "cnsub": m.cnsub,
                        "hd": m.hd,
                        "magnet_uri": m.magnet_uri,
                    }
                    for m in magnets
                ],
            },
        }

    async def close(self):
        if self._http:
            await self._http.aclose()
            self._http = None


def _read_app_creds() -> tuple[Optional[str], Optional[str], Optional[str]]:
    """从配置读取 JavDB App 凭据：返回 (token, username, password)。"""
    try:
        from app.config.manager import get_config

        crawler = getattr(get_config(), "crawler", None)
        if crawler is None:
            return None, None, None
        return (
            getattr(crawler, "javdb_app_token", None) or None,
            getattr(crawler, "javdb_app_username", None) or None,
            getattr(crawler, "javdb_app_password", None) or None,
        )
    except Exception as e:  # noqa: BLE001
        log.debug("读取 JavDB App 凭据失败: %s", e)
        return None, None, None


async def create_app_client_from_config(health_check: bool = True) -> JavDBAppClient:
    """从 MDCX 配置创建已登录客户端（取代理 + 登录凭据）。

    凭据优先级：crawler.javdb_app_token > crawler.javdb_app_username/password。
    两者都为空时退化为匿名（服务端已封死匿名 ⇒ search/detail 全返回 None）。
    默认启用自动选线（auto_host=True）：启动时通过 /api/v1/startup 探测选择
    最快 API 域名并进程内缓存；失败自动回退官方镜像。
    """
    proxy = None
    try:
        from app.services.proxy_manager import get_effective_proxy_url
        # 统一走项目代理唯一入口：优先内置 xray 实际端口，回退 config.proxy
        proxy = get_effective_proxy_url()
    except Exception:  # noqa: BLE001
        log.debug("create_app_client_from_config: 读取代理配置失败，使用直连")
    token, username, password = _read_app_creds()
    client = JavDBAppClient(
        proxy=proxy,
        auto_host=True,
        username=username,
        password=password,
        token=token,
    )
    if not client.has_credentials():
        log.warning(
            "JavDB App 未配置登录凭据（crawler.javdb_app_username/password）——"
            "服务端已封死匿名通道，该源将全部 not_listed"
        )
    # 启动时做一次轻量健康检查（不阻塞调用方；失败仅打 WARNING）
    # 注意：刮削路径传 health_check=False，避免每部片多打一次探测请求。
    if health_check:
        try:
            asyncio.create_task(_async_health_check(client))
        except RuntimeError:
            # 无事件循环（CLI/测试环境）则跳过
            pass
    return client


async def _async_health_check(client: "JavDBAppClient") -> None:
    """单次轻量探测：搜索 1 部常见番号 + 校验成功 → 确认签名常量未失效

    - 成功：DEBUG 日志
    - 失败：WARNING 日志（说明需重新逆向 javdb-cli 更新 PREFIX/SUFFIX）
    """
    try:
        mv = await client.search_movie("ABP-123", zone="censored")
        if mv and mv.id:
            log.debug("JavDBAppClient 健康检查通过 (PREFIX/SUFFIX 仍有效)")
        else:
            log.warning(
                "JavDBAppClient 健康检查未通过：可能需重新逆向 javdb-cli 更新 "
                "_JAVDB_APP_SIGN_PREFIX / _JAVDB_APP_SIGN_SUFFIX (当前版本: %s)",
                JAVDB_APP_API_META.get("app_version"),
            )
    except Exception as e:  # noqa: BLE001
        log.warning("JavDBAppClient 健康检查异常: %s", e)


if __name__ == "__main__":
    # 自测：python -m app.services.javdb_app_client ABP-123
    import sys

    async def _self_test(code: str):
        c = JavDBAppClient()
        try:
            mv = await c.search_movie(code)
            print("movie:", mv.number, mv.title, "magnets_count=", mv.magnets_count)
            if mv:
                mags = await c.get_magnets(mv.id)
                print(f"got {len(mags)} magnets, first:", mags[0].magnet_uri if mags else None)
        finally:
            await c.close()

    asyncio.run(_self_test(sys.argv[1] if len(sys.argv) > 1 else "ABP-123"))
