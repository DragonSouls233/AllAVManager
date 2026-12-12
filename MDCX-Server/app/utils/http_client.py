"""
HTTP 客户端工具类
基于 curl_cffi 实现，支持浏览器指纹模拟

v3.1 增强：
- 集成 browser_fingerprint 指纹池（6 个预定义指纹）
- 按 host + 用途选择指纹（document/api/asset/download）
- 同一 host 在会话内复用同一指纹（减少漂移）
- Amazon.co.jp 自动切换日语 Accept-Language
- 本地地址与 CF bypass URL 跳过指纹注入
"""

import asyncio
import logging
import os
import random
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse

from curl_cffi import AsyncSession
from curl_cffi.requests import Response

from app.services.jp_proxy import get_jp_proxy_url, needs_jp_proxy
from app.config.manager import get_config
from app.scraper.http_record import get_active_http_recorder
# 🔴 循环导入防护：app.scraper.errors 只有异常类、无第三方依赖，
#    但它若将来反过来 import 本模块就会成环。这里做降级：导入失败时
#    就地定义一个等价类，保证 http_client 永不因它而 import 失败。
try:  # pragma: no cover - 仅为防御性降级
    from app.scraper.errors import ResourceUnavailable
except Exception:  # pragma: no cover

    class ResourceUnavailable(Exception):  # type: ignore[no-redef]
        kind: str = "unavailable"

        def __init__(self, message: str = "", *, kind: str = "unavailable") -> None:
            super().__init__(message or "资源不可用")
            self.kind = kind
from app.utils.browser_fingerprint import (
    BrowserFingerprint,
    RequestPurpose,
    build_fingerprint_headers,
    infer_request_purpose,
    should_rotate_fingerprint,
    mark_fingerprint_blocked,
    merge_headers,
    select_fingerprint,
    should_apply_fingerprint,
)

logger = logging.getLogger(__name__)

# 确定性失败状态码：源站/CDN 明确拒绝或不可达（Cloudflare 521-524、内容级
# 403/404/405/410/451）。重试无意义，命中即跳过重试与 httpx 降级，立即失败，
# 避免每张图浪费 3 次重试（每次约 20s）+ 降级 httpx 的双倍时间。
# 2026-09-29 补入 401：theporndb / missav_api 未配 Token 时源站恒返 401，
# 此前不在集合内导致每个番号都要跑满 3 次重试 + httpx 降级（约 20s/番号），
# 占批量刮削总耗时的绝大部分。
#
# 🔴 2026-10-14 补入 **471**（实测证据，PH 图片 CDN）：
#   pix-egi/pix-fl.phncdn.com 对过期签名的图返回 **HTTP 471** + `content-type: text/html`
#   正文 `<title>Unauthorized!</title>`（仅 173 字节）。471 是 PH 自定义的
#   "签名校验失败"，同一个 URL 重试多少次都是 471 —— 属于确定性失败。
#   此前不在集合内 ⇒ 每张签名过期的图白白跑 3 次重试 + 1 次 httpx 降级
#   = **4 次全废的网络往返**（实测单个 app.log 轮转周期 6565 次「降级 httpx 再试」，
#   远超其余所有站点之和），是 PORNHUB 补刮迟迟跑不完的主要拖累之一。
#   同理，那批 471 响应落到 images.py 会被判「下载内容不是有效图片」（173B HTML），
#   两个症状同源，加入本集合可一次性消除。
#
# ⚠️ 471 **不要**加进 _ROTATABLE_NO_RETRY_STATUS：它是签名/时效问题，
#    轮换 TLS 指纹换不来有效签名（实测 471 连续 3 次指纹轮换仍是 471）。
_NO_RETRY_STATUS = {401, 403, 404, 405, 410, 451, 471, 521, 522, 523, 524}

# 「不重试集合」里**可能是 WAF / TLS 指纹封禁**的那几个（amane #364）。
# 背景：403 当初进 _NO_RETRY_STATUS 是为了省时间——theporndb/missav_api 未配 Token
# 时源站恒返 403，重试 3 次纯浪费。但 403 同时也是 Cloudflare/站点拦 TLS 指纹的
# **标准返回码**，一刀切不重试 ⇒ 指纹被封时永远没有翻身机会。
# 折中：这些状态码**只有正文命中挑战页特征**时才判为「被拦」并轮换指纹重试；
# 普通业务 403（正文无挑战特征）保持原样立即失败，不额外花钱。
# 521-524 是 Cloudflare 边缘错误（源站不可达/WAF 拦截），同样值得换指纹再试。
# 401（缺 Token）/404/410/451 与指纹无关，永不轮换。
_ROTATABLE_NO_RETRY_STATUS = {403, 405, 521, 522, 523, 524}


def _is_timeout_error(exc: BaseException) -> bool:
    """判定是否为网络超时异常（curl_cffi / httpx / asyncio 三种来源）。

    🔴 2026-12-12 P2（ref141-javinizer-go f46cb7c「stop retrying scraper requests
    that timed out」）：engine 外层 wait_for 硬超时 60s，而 http_client 单次
    timeout=30s × max_retries=3 + sleep ≈ 93s ⇒ 内层第 2/3 次重试必然被外层
    掐断，纯属浪费网络往返 + 白占 semaphore 名额。超时属瞬时故障，重试同一个
    不可用出口通常仍超时，故超时后不再重试，交给上层决定换源/换出口。
    """
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    if "timeout" in name or "timedout" in name:
        return True
    # httpx.TimeoutException / curl_cffi.ConnectTimeout|ReadTimeout 都命中上面；
    # curl_cffi 底层 CurlError 用错误码 28 表示 operation timed out。
    code = getattr(exc, "code", None)
    return code == 28


# 会话级默认指纹（最现代的 Chrome 136 Windows）
# 每个请求可通过 impersonate 参数覆盖
_SESSION_DEFAULT_IMPERSONATE = "chrome136"

# 兼容旧代码：保留 BROWSER_IMPERSONATES 列表
BROWSER_IMPERSONATES = [
    "chrome120", "chrome123", "chrome124", "chrome131", "chrome136",
    "firefox133", "firefox135",
    "edge99", "edge101",
    "safari15_3", "safari15_5", "safari17_0", "safari18_0",
]


# ── curl_cffi 原生层降级（进程级共享）──────────────────────────────────────
# ⚠️ 必须背景（2026-10-02 事故，根因已由 faulthandler 锁定）：
#   curl_cffi 0.11.4 的 C 扩展在 socket 事件回调里访问已失效 handle →
#   `curl_cffi/aio.py:209 socket_action ← _asyncio_selector.py:250 _handle_event`
#   恶性时直接 access violation（0xC0000005）整进程崩溃；
#   良性时抛 `TypeError: initializer for ctype 'void *' must be a cdata pointer,
#   not NoneType`，把整部片子（元数据+图片）打成 FAILED（实测持续出现 319 部）。
#
# 旧实现把 `_curl_failed` 放在**实例**上，而刮削每部片子都会新建一个
# AsyncHttpClient → 探测到的降级状态无法跨实例共享，每片重踩一次。
# 实测后果：「curl_cffi 不可用」日志 count=0（从未触发），只有
# 「降级 httpx 再试」355 次 —— 说明整批片子一直在反复踩同一个坑。
#
# 现改为**进程级**：原生库一旦损坏就是全局损坏，全进程统一切换 httpx。
# 另注：升级 curl_cffi 0.16.3 后该缺陷应已消除，此处作为兜底防线保留。
_CURL_DISABLED: bool = False
_CURL_DISABLED_REASON: str = ""
_CURL_DISABLED_LOCK = threading.Lock()

# 判定「致命 curl_cffi C 层错误」的特征串。命中即说明原生扩展已不可用，
# 继续用下去只会重复失败（甚至段错误），应立即全局降级。
#
# ⚠️ 措辞必须精确：**不能**用 "libcurl" / "curl" 这类宽泛串 —— 普通超时错误的
# 提示里就带 `See https://curl.se/libcurl/c/libcurl-errors.html`（实测），
# 一旦误判就会把「网络超时」当成「原生库损坏」→ 全进程错误降级、白丢指纹。
# 因此只匹配 cffi/原生层特有的措辞。
_CURL_FATAL_MARKERS = (
    "initializer for ctype",       # cffi: initializer for ctype 'void *' must be a cdata pointer
    "must be a cdata pointer",
    "cdata pointer",
    "ffi.error",                   # cffi 层错误
    "access violation",            # 原生层内存访问违规
    "0xC0000005",
)


def is_fatal_curl_error(exc: BaseException) -> bool:
    """判断异常是否属于「curl_cffi 原生扩展已不可用」的致命错误。

    只在能明确归因于原生层时才返回 True，避免把普通业务异常
    （如 4xx/5xx、超时、DNS 失败）误判为需要全局降级。
    供本模块以外的直连调用点（如 crawlers/md/src/fc2ppvdb.py）复用。
    """
    if isinstance(exc, BaseException) and type(exc).__name__.startswith("Curl"):
        return True
    msg = str(exc)
    return any(m in msg for m in _CURL_FATAL_MARKERS)


def mark_curl_unavailable(reason: str = "") -> None:
    """把 curl_cffi 标记为**进程级**不可用，后续所有请求一律降级 httpx。

    幂等：首次置位时打一条 error 日志，之后静默（避免刷屏）。
    """
    global _CURL_DISABLED, _CURL_DISABLED_REASON
    with _CURL_DISABLED_LOCK:
        if _CURL_DISABLED:
            return
        _CURL_DISABLED = True
        _CURL_DISABLED_REASON = str(reason)[:300]
    logger.warning(
        f"[curl_cffi] 原生扩展已被标记为进程级不可用，全部请求降级 httpx。原因: "
        f"{_CURL_DISABLED_REASON}"
    )


def is_curl_disabled() -> bool:
    """curl_cffi 是否已在进程级被禁用（供其它直连调用点查询）。"""
    return _CURL_DISABLED


def curl_disabled_reason() -> str:
    """返回进程级禁用的原因（未禁用时为空串），用于诊断。"""
    return _CURL_DISABLED_REASON


def reset_curl_state() -> None:
    """清除进程级降级标记。仅供测试/诊断热切换使用，生产路径不要调用。"""
    global _CURL_DISABLED, _CURL_DISABLED_REASON
    with _CURL_DISABLED_LOCK:
        _CURL_DISABLED = False
        _CURL_DISABLED_REASON = ""



# ── 站点级速率限制（进程级共享）────────────────────────────────────────────
# ⚠️ 必修背景（2026-09-30）：原实现的域名限速状态挂在实例上（self._domain_limiters），
# 而刮削时**每个番号都会新建一个 AsyncHttpClient** → 各实例状态互不可见，
# 并发下等于完全没有域名限速。实测后果：并发 24 打 javbus → HTTP 429 限流 3226 次。
# 修复：状态提到模块级，所有实例共享同一份「该域名上次请求时刻」。
_GLOBAL_LAST_REQUEST: float = 0.0
_GLOBAL_REQUEST_LOCK = asyncio.Lock()
_GLOBAL_DOMAIN_LAST: dict = {}
_GLOBAL_DOMAIN_LOCK = asyncio.Lock()

# 未单独配置的域名使用的 QPS 上限
DEFAULT_DOMAIN_QPS = 20.0

# 站点级 QPS 覆盖表（req/s）—— 对并发/频率敏感的站点单独降速
SITE_QPS_OVERRIDES: dict = {
    "www.javbus.com": 3.0,      # javbus 对并发敏感，20 req/s 实测触发 429 限流
    "javbus.com": 3.0,
    "jdforrepam.com": 8.0,      # JavDB 官方 App API 镜像
    "javdb.com": 8.0,
    "api.thejavdb.net": 8.0,    # 第三方开放 API（thejavdb / dmm_api 共用）
}


def site_qps(domain: str) -> float:
    """取域名的 QPS 上限（逐级回溯匹配子域，如 a.b.javbus.com → b.javbus.com）"""
    if not domain:
        return DEFAULT_DOMAIN_QPS
    d = (domain or "").lower().strip(".")
    if d in SITE_QPS_OVERRIDES:
        return SITE_QPS_OVERRIDES[d]
    parts = d.split(".")
    for i in range(1, len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in SITE_QPS_OVERRIDES:
            return SITE_QPS_OVERRIDES[cand]
    return DEFAULT_DOMAIN_QPS


# ── 自适应降压（进程级共享）─────────────────────────────────────────────
# 每个域名维护一个压力信号 P∈[0,1]，按 90s 半衰期指数衰减：
#   · 遇 429 / 503 / 5xx（含被 ban 的迹象）→ P += 0.5（封顶 1）
#   · 成功 / 确定性 4xx（404 等，站点正常响应）→ P *= 0.7（轻微降压）
# 有效请求间隔 = 基础间隔 × 抖动(0.65~1.25) × (1 + 3P)  （倍率 ∈ [1, 4]）
# 约 1/8 概率再插入 1.5~2.2×「阅读停顿」，消解并发同步冲击、更像真人。
#
# 设计来源 ref99-javorganizer（MIT，C# 需转写）。与现有的漏桶单调预约
# （_GLOBAL_DOMAIN_LAST 那段）是正交的两层：预约保证「不超过 QPS 上限」，
# 自适应降压在「已经撞限流」时温和地把间隔拉长，避免整体封源（breaker）
# 这种一刀切。两层叠加：预约负责硬上限，降压负责软减速。
_PRESSURE: dict[str, tuple[float, float]] = {}   # domain -> (last_ts, pressure)
_PRESSURE_LOCK = threading.Lock()
_PRESSURE_HALFLIFE = 90.0          # 秒，压力信号半衰期
_PRESSURE_READING_PAUSE_PROB = 1.0 / 8.0
_PRESSURE_MAX_MULTIPLIER = 4.0


def _pressure_now(domain: str, now: float) -> float:
    """带衰减地取域名当前压力（调用方须持 _PRESSURE_LOCK）。"""
    v = _PRESSURE.get(domain)
    if not v:
        return 0.0
    ts, p = v
    if p <= 0:
        return 0.0
    return p * (0.5 ** ((now - ts) / _PRESSURE_HALFLIFE))


def _observe_response(url: str, status: Optional[int]) -> None:
    """反馈一次请求结果，更新对应域名的压力信号。

    ``status`` 为 None 表示请求根本没拿到响应（超时/连接失败）——这类交给
    breaker 处理，这里不升压（避免把「网络抖」误判成「被限流」而过度减速）。
    """
    if not url:
        return
    host = urlparse(url).hostname
    if not host:
        return
    if status is None:
        return
    # 429 限流 / 5xx 服务端错误 / 503 维护 → 升压；其余（含 404 等确定性 4xx、
    # 2xx/3xx 成功）视为站点正常响应 → 降压。
    rate_limited = status == 429 or 500 <= status < 600
    now = time.monotonic()
    with _PRESSURE_LOCK:
        p = _pressure_now(host, now)
        if rate_limited:
            p = min(1.0, p + 0.5)
        else:
            p *= 0.7
        _PRESSURE[host] = (now, p)


def _domain_pressure_multiplier(domain: str) -> float:
    """域名当前降压倍率 = 1 + 3P，∈ [1, 4]。"""
    now = time.monotonic()
    with _PRESSURE_LOCK:
        p = _pressure_now(domain, now)
    return 1.0 + 3.0 * p


def _record_exchange_if_active(
    method: str,
    url: str,
    request_headers: Optional[dict],
    params: Optional[Any],
    response: Any,
    *,
    error: Optional[str] = None,
) -> None:
    """透明录制：仅在 `http_record.set_active_http_recorder` 开启时落盘。

    生产路径默认 `_active` 为 None → 本函数直接 return，**零文件 IO、零额外读体**。
    任何异常都吞掉：录制失败绝不能变成一次刮削失败。
    """
    rec = get_active_http_recorder()
    if rec is None:
        return
    try:
        rec.record_exchange(method, url, request_headers, params, response, error=error)
    except Exception as e:  # 录制写入失败非致命
        logger.debug("HTTP 录制写入失败（已忽略）: %s", e)


def _domain_jittered_interval(domain: str, qps: float) -> float:
    """域名请求间隔：基础间隔 × 抖动 × 压力倍率，偶尔叠加阅读停顿。

    抖动（0.65~1.25）刻意让并发请求的间隔不再精确相等 —— 原来所有并发协程
    都预约在 1/qps 的整数倍边界上、到点一起冲，正是 javbus 被打出 429 的
    同步根因之一（叠加在漏桶之上）。压力倍率在撞限流后把间隔拉长到 4 倍，
    但不触发 breaker 的整体封源。
    """
    if qps <= 0:
        return 0.0
    base = 1.0 / qps
    jitter = random.uniform(0.65, 1.25)
    mult = _domain_pressure_multiplier(domain)
    interval = base * jitter * mult
    if random.random() < _PRESSURE_READING_PAUSE_PROB:
        interval *= random.uniform(1.5, 2.2)
    return interval


def _strip_accept_encoding(headers: Optional[dict]) -> Optional[dict]:
    """去掉请求头里的 ``Accept-Encoding``，让 httpx 用自己实际支持的编码。

    httpx 默认只声明"装了对应解码器"的编码（gzip/deflate 永远支持，
    br 需 brotli/brotlicffi，zstd 需 zstandard）。而调用方传的 headers
    来自 curl_cffi 浏览器指纹，恒带 ``br, zstd`` —— 一旦运行环境没装对应
    解码器，响应体就是未解压的二进制，且**不报任何错**，只是内容全是乱码。

    返回新字典，不改原对象（指纹 headers 是进程内共享的，不能就地改）。
    """
    if not headers:
        return headers
    cleaned = {
        k: v for k, v in headers.items()
        if k.lower() != "accept-encoding"
    }
    return cleaned


class AsyncHttpClient:
    """
    异步 HTTP 客户端
    
    基于 curl_cffi 实现，支持：
    - 浏览器指纹模拟（绕过 Cloudflare）
    - 自动重试
    - 请求限流
    - 代理支持
    """
    
    def __init__(
        self,
        proxy: Optional[str] = None,
        timeout: int = 30,
        max_retries: int = 3,
        rate_limit: float = 20.0,  # 请求/秒
        base_url: str = "",
    ):
        # 如果没有传入代理，则从配置中读取
        if proxy is None:
            # 统一走项目唯一定义源：优先内置 xray 实际端口，回退旧版 config.proxy
            from app.services.proxy_manager import get_effective_proxy_url
            proxy = get_effective_proxy_url()

        # 日本出口分流：FANZA/DMM 等按地区封锁的站点，境外 IP 只能拿到海外版页面
        # （实测 10808 出口 = 23.94.112.121 / US）。这里把 base_url 传进来判断，
        # 命中日本域名时改走 jp_proxy 的链式 xray（前置代理 → 日本节点）。
        self._default_proxy = proxy
        if base_url and needs_jp_proxy(base_url):
            jp = get_jp_proxy_url()
            if jp:
                proxy = jp
                self._is_jp = True
            else:
                self._is_jp = False
        else:
            self._is_jp = False

        self.proxy = proxy
        self.timeout = timeout
        self.max_retries = max_retries
        self.rate_limit = rate_limit

        self._session: Optional[AsyncSession] = None
        self._httpx_client: Optional[httpx.AsyncClient] = None  # httpx 持久客户端（复用连接）
        self._last_request_time: float = 0.0
        self._lock = asyncio.Lock()
        # 域名级速率限制（来自 Hazard804 MDCX）
        self._domain_limiters: dict[str, float] = {}
        self._domain_lock = asyncio.Lock()
        # 上一次使用的指纹 ID（用于排除连续重复）
        self._last_fingerprint_id: str = ""
        # ⚠️ 注意：curl_cffi 是否可用**不是实例状态**，而是进程级状态
        # （见模块顶部 `_CURL_DISABLED`）。本类通过只读属性 `_curl_failed`
        # 暴露它，读写都落到全局，跨实例共享。此处不再持有实例副本。

        # === 全局并发 Semaphore（防 hang 死）===
        # 2026-09-03 事故：6:48 站群瞬时断流 → 数千个下载请求同时跑 3×30s 重试 →
        # 累积死等协程占满 asyncio 信号量 → 事件循环锁死 → uvicorn handler 拿不到
        # 调度 → 客户端全 504/超时。修复：所有 get/post 必须先 acquire Semaphore，
        # 限制同时在途请求数。即使下游全挂，最多 N 个协程挂在 socket 上等超时，
        # 不会耗光 asyncio 默认 1024 协程槽位。
        # 拆分：document/api 走 _api_sem（限 16）；download 走 _download_sem（限 8）。
        # 两路独立，单一图片洪水不会挤垮 API 刮削。
        self._api_sem: asyncio.Semaphore = asyncio.Semaphore(16)
        self._download_sem: asyncio.Semaphore = asyncio.Semaphore(8)

    # ── curl_cffi 可用性（进程级，跨实例共享）─────────────────────────────
    # 保留 `self._curl_failed` 这个旧名字，让既有读写点无需改动即可
    # 升级为「进程级」语义：读 → 查全局；写 True → 全局置位。
    @property
    def _curl_failed(self) -> bool:  # type: ignore[override]
        return _CURL_DISABLED

    @_curl_failed.setter
    def _curl_failed(self, value: bool) -> None:  # type: ignore[override]
        if value:
            mark_curl_unavailable("实例在使用 curl_cffi 时探测到致命原生错误")
        # 写 False 视为 no-op：降级是不可逆的进程级决策，
        # 不允许某个实例把它"复位"回去，否则又会踩同一个坑。

    async def __aenter__(self) -> "AsyncHttpClient":
        """上下文管理器入口"""
        await self.init_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """上下文管理器退出"""
        await self.close_session()

    async def init_session(self) -> None:
        """初始化会话（使用 Chrome 136 作为默认 TLS 指纹）"""
        if self._session is None and not self._curl_failed:
            # 允许通过环境变量强制禁用 curl_cffi（本环境 Python3.14 + 预编译 native
            # 库损坏时会报 "initializer for ctype 'void *' must be a cdata pointer"）。
            if os.environ.get("MDCX_DISABLE_CURL_CFFI", "").lower() in ("1", "true", "yes"):
                self._curl_failed = True
                logger.warning("curl_cffi 已通过 MDCX_DISABLE_CURL_CFFI 强制禁用，将使用 httpx 降级")
                return
            try:
                self._session = AsyncSession(
                    max_clients=300,
                    verify=False,
                    max_redirects=20,
                    timeout=self.timeout,
                    impersonate=_SESSION_DEFAULT_IMPERSONATE,
                    proxy=self.proxy,
                )
            except Exception as e:
                self._curl_failed = True
                logger.warning(
                    f"curl_cffi 会话初始化失败（{e}），进程内后续请求将降级到 httpx"
                )

    def _select_fingerprint_for_request(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[dict] = None,
        json_data: object = None,
        stream: bool = False,
        purpose: Optional[RequestPurpose] = None,
        exclude_ids: Optional[set] = None,
        use_cache: bool = True,
    ) -> Optional[BrowserFingerprint]:
        """为单次请求选择浏览器指纹。

        Args:
            exclude_ids: 额外排除的指纹 ID（TLS 被拦后重试轮换时，把本轮已试过的全排掉）
            use_cache: 是否复用 host 缓存。轮换请求必须传 False，否则会拿回刚被封的那个。

        Returns:
            BrowserFingerprint 实例，若应跳过指纹注入则返回 None
        """
        if not should_apply_fingerprint(url):
            return None

        # 推断用途（若调用方未指定）
        if purpose is None:
            purpose = infer_request_purpose(
                url,
                method=method,
                headers=headers,
                stream=stream,
                json_data=json_data,
            )

        host = ""
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            pass

        fp = select_fingerprint(
            host,
            purpose=purpose,
            exclude_fingerprint_id=self._last_fingerprint_id,
            exclude_ids=exclude_ids,
            use_cache=use_cache,
        )
        self._last_fingerprint_id = fp.fingerprint_id
        return fp

    def _rotate_fingerprint_after_block(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[dict] = None,
        purpose: RequestPurpose = "document",
        tried_ids: set,
        blocked_id: str = "",
        host: str = "",
    ) -> Optional[BrowserFingerprint]:
        """TLS 指纹被判定封禁后的轮换（amane #364）。

        1) 把刚失败的指纹记入 host 级封禁表（后续请求自动避开）
        2) 立刻换一个「本轮没试过」的指纹

        Returns:
            新指纹；若该 URL 不适用指纹（本地地址等）或无从轮换则返回 None。
        """
        if blocked_id:
            mark_fingerprint_blocked(host, blocked_id)
        if not should_apply_fingerprint(url):
            return None
        fp = self._select_fingerprint_for_request(
            url,
            method=method,
            headers=headers,
            purpose=purpose,
            exclude_ids=set(tried_ids),
            use_cache=False,  # 🔴 轮换必须绕开 host 缓存，否则拿回同一个指纹
        )
        if fp is not None:
            self._last_fingerprint_id = fp.fingerprint_id
        return fp

    @staticmethod
    def _body_snippet(body: object, limit: int = 4096) -> str:
        """取响应正文前 N 字节的可比对文本（用于识别 WAF 挑战页）。

        只扫开头：挑战页特征（Just a moment / __cf_chl 等）都在 <head> 附近，
        没必要为几十 MB 的页面做全量 decode。任一环节出错都返回空串——判不出来
        就当作「不是挑战页」，走原有逻辑，绝不因此改变既有行为。
        """
        if body is None:
            return ""
        try:
            raw = body[:limit] if isinstance(body, (bytes, bytearray)) else str(body)[:limit]
            if isinstance(raw, (bytes, bytearray)):
                return raw.decode("utf-8", "replace")
            return str(raw)
        except Exception:
            return ""

    def _build_request_headers(
        self,
        url: str,
        fingerprint: Optional[BrowserFingerprint],
        explicit_headers: Optional[dict],
        purpose: RequestPurpose = "document",
    ) -> dict:
        """合并指纹 headers 与显式 headers（显式优先）"""
        if fingerprint is None:
            # 跳过指纹注入，使用最小默认 headers
            fp_headers = {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            }
        else:
            fp_headers = build_fingerprint_headers(url, fingerprint=fingerprint, purpose=purpose)
        return merge_headers(fp_headers, None, explicit_headers)
    
    async def close_session(self) -> None:
        """关闭所有会话"""
        if self._session:
            await self._session.close()
            self._session = None
        if self._httpx_client:
            await self._httpx_client.aclose()
            self._httpx_client = None

    async def _httpx_request(
        self,
        method: str,
        url: str,
        headers: Optional[dict],
        cookies: Optional[dict],
        kwargs: dict,
    ):
        """curl_cffi 不可用时的降级实现（使用 httpx 持久连接池）。

        返回 httpx.Response，接口与 curl_cffi Response 兼容。
        使用持久客户端复用 TCP 连接，避免每次创建/销毁的开销（尤其在高并发补刮时）。
        """
        import httpx

        if self._httpx_client is None:
            limits = httpx.Limits(max_connections=300, max_keepalive_connections=100)
            transport = httpx.AsyncHTTPTransport(
                limits=limits,
                retries=1,  # httpx 内置重试（仅安全幂等方法）
            )
            self._httpx_client = httpx.AsyncClient(
                proxy=self.proxy or None,
                timeout=httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=10.0),
                verify=False,
                follow_redirects=True,
                limits=limits,
                transport=transport,
            )

        params = kwargs.get("params")
        data = kwargs.get("data")
        json_body = kwargs.get("json")

        # 🔴 2026-10-13 修复「httpx 降级路径拿到的是压缩后的二进制」：
        #   调用方 headers 来自 curl_cffi 浏览器指纹，Accept-Encoding 里带
        #   `br` / `zstd`；但 httpx 只有在装了 brotli / zstandard 包时才解得动，
        #   服务器 venv 实测**三个都没装** ⇒ 站点回 `content-encoding: br`，
        #   而 `resp.content` / `resp.text` 是**未解压的原始字节**。
        #   症状极隐蔽：状态码 200、无异常，但爬虫拿到 195KB 乱码，
        #   正则一律匹配不上 ⇒ "刮削成功但字段全空、封面也下不到"。
        #   做法：把 Accept-Encoding 交给 httpx 自己决定（它只声明真能解码的编码）。
        headers = _strip_accept_encoding(headers)

        try:
            if method == "POST":
                resp = await self._httpx_client.post(
                    url, headers=headers, cookies=cookies or {},
                    data=data, json=json_body, params=params,
                )
            else:
                resp = await self._httpx_client.get(
                    url, headers=headers, cookies=cookies or {}, params=params,
                )
            await resp.aread()
            # 降级路径也反馈状态码（429/5xx 升压，其余降压），与 curl 路径一致
            _observe_response(url, getattr(resp, "status_code", None))
            _record_exchange_if_active("GET", url, headers, kwargs.get("params"), resp)
        except Exception as e:
            # 连接池可能因代理断开等原因损坏 / 半开连接，重建客户端再试一次
            logger.warning(
                f"httpx {method} {url} 失败，重建连接池重试: {type(e).__name__}: {e}"
            )
            try:
                await self._httpx_client.aclose()
            except Exception:
                pass
            self._httpx_client = httpx.AsyncClient(
                proxy=self.proxy or None,
                timeout=httpx.Timeout(connect=15.0, read=30.0, write=30.0, pool=10.0),
                verify=False,
                follow_redirects=True,
                limits=httpx.Limits(max_connections=300, max_keepalive_connections=100),
            )
            if method == "POST":
                resp = await self._httpx_client.post(
                    url, headers=headers, cookies=cookies or {},
                    data=data, json=json_body, params=params,
                )
            else:
                resp = await self._httpx_client.get(
                    url, headers=headers, cookies=cookies or {}, params=params,
                )
            await resp.aread()
            _observe_response(url, getattr(resp, "status_code", None))
            _record_exchange_if_active(method, url, headers, params, resp)

        # 🔴 状态码判定放在 try 之外：放在 try 内抛出的异常会被上面的
        #    「重建连接池重试」except 吞掉，反而把确定性失败变成又一次网络请求。
        self._raise_on_deterministic_status(resp)
        return resp

    @staticmethod
    def _raise_on_deterministic_status(resp: Any) -> None:
        """确定性失败状态码 → 抛异常（404/410 抛 ResourceUnavailable）。

        🔴 2026-10-14：此前 httpx 降级路径**完全不检查状态码**，把 4xx/5xx 响应
        原样当成功返回。实测后果（PH 图片 CDN）：
          过期签名 URL 返回 `HTTP 471` + `text/html`（173B `<title>Unauthorized!</title>`）
          → 降级路径 return resp → 调用方 `images.download_image` 只看到「不是图片」，
            **根因（签名过期）在日志里彻底消失**，471 这个码永远打不出来。
          同理源站 404 也会被当成「有响应的成功」，破坏 ResourceUnavailable 的
            死片判定（熔断器又会被无谓触发，PH 刮削整体停摆）。
        做法：与 curl 路径共用同一套语义 —— 404/410 → ResourceUnavailable，
        其余确定性失败 → Exception("HTTP N")，让调用方能区分「源坏了」与「资源没了」。
        429 / 5xx 不在此转换：交给调用方按既有逻辑处理。
        """
        code = getattr(resp, "status_code", None)
        if not code or code < 400:
            return
        if code in (404, 410):
            raise ResourceUnavailable(
                f"HTTP {code}",
                kind="gone" if code == 410 else "not_found",
            )
        if code in _NO_RETRY_STATUS:
            raise Exception(f"HTTP {code}")
    
    async def _wait_for_rate_limit(self, url: str = "") -> None:
        """等待以遵守速率限制（全局 + 域名级，状态均为【进程级共享】）

        ⚠️ 域名限速状态必须全局共享：刮削每个番号都新建一个 AsyncHttpClient，
        若状态挂在实例上，并发时各实例互不可见 → 等于不限速
        （历史 bug → javbus 429 限流 3226 次）。站点级 QPS 见 SITE_QPS_OVERRIDES。

        🔴 2026-10-04 修复并发穿透（实测 8 并发间隔全部 = 0ms，等于不限速）：
        原实现是「锁内 读 last → await sleep(wait) → 写 last = now」。
        asyncio.Lock 只保证**同一时刻只有一个协程进入**，但 `await asyncio.sleep()`
        会把锁让出 —— 后继协程此时读到的仍是**旧的 last**（还没被前一个写回），
        于是大家都算出"不需要等"，一起冲出去。
        javbus 3 QPS 配 24 并发，就是这样打出 429 的。

        正确做法：**锁内单调递增地预约时刻**（不留 await 间隙），
            预约值 = max(now, 上次预约值 + interval)；
        锁外只 await 到自己的预约时刻。锁内无 await ⇒ 天然串行，无法穿透。
        这等价于一个容量为 1 的漏桶（amane/net/http.py 用的就是 AsyncLimiter(1, 1/rate)）。
        """
        global _GLOBAL_LAST_REQUEST
        if self.rate_limit <= 0 and not url:
            return

        # 全局速率限制（进程级，锁内预约、锁外等待）
        if self.rate_limit > 0:
            interval = 1.0 / self.rate_limit
            async with _GLOBAL_REQUEST_LOCK:
                now = time.monotonic()
                last = _GLOBAL_LAST_REQUEST
                # 首次：直接放行（否则第一个请求白等 1/rate_limit）
                if not last:
                    _GLOBAL_LAST_REQUEST = now
                    return
                target = max(now, last + interval)
                _GLOBAL_LAST_REQUEST = target
            delay = target - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)

        # 域名级速率限制（进程级共享 + 站点级 QPS 覆盖 + 抖动 + 自适应降压）
        if url:
            domain = urlparse(url).hostname or ""
            if domain:
                qps = site_qps(domain)
                interval = _domain_jittered_interval(domain, qps)
                if interval > 0:
                    async with _GLOBAL_DOMAIN_LOCK:
                        now = time.monotonic()
                        last = _GLOBAL_DOMAIN_LAST.get(domain, 0.0)
                        # 首次访问该域名：不等待，直接放行并记为"刚刚发生过"。
                        # ⚠️ 不能无条件 `last + interval`——那会让第一个请求
                        # 白等 1/qps（javbus = 333ms），纯属浪费。
                        if not last:
                            _GLOBAL_DOMAIN_LAST[domain] = now
                            return
                        # 锁内单调预约：next = max(now, last + interval)
                        # 🔴 interval 已含抖动与压力倍率，每次预约的间隔可变，
                        # 天然打散并发同步；用当前 interval 预约，下个协程再按其
                        # 当下的 interval 续约，整体仍不超过 QPS 上限。
                        target = max(now, last + interval)
                        _GLOBAL_DOMAIN_LAST[domain] = target
                    delay = target - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
    
    async def get(
        self,
        url: str,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        purpose: Optional[RequestPurpose] = None,
        **kwargs,
    ) -> Response:
        """
        GET 请求

        Args:
            url: 请求URL
            headers: 请求头（与指纹 headers 合并，显式优先）
            cookies: Cookies
            purpose: 请求用途（document/api/asset/download），None 则自动推断
            **kwargs: 其他参数

        Returns:
            Response 响应对象

        Raises:
            Exception: 当响应状态码为 4xx 或 5xx 时抛出异常
        """
        # 2026-09-03 防 hang 死：按 purpose 选 Semaphore。
        # 9/3 06:48 站群断流时数千图片下载同时挂起，吃光 asyncio 协程槽位。
        # 限 8 个 download + 16 个 document/api 同时在途，剩余排队等 acquire。
        is_download = purpose == "download"
        sem = self._download_sem if is_download else self._api_sem
        async with sem:
            return await self._get_impl(url, headers, cookies, purpose, **kwargs)

    async def _get_impl(
        self,
        url: str,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        purpose: Optional[RequestPurpose] = None,
        **kwargs,
    ) -> Response:
        await self.init_session()
        await self._wait_for_rate_limit(url)

        # 选择指纹并构建 headers
        fingerprint = self._select_fingerprint_for_request(
            url, method="GET", headers=headers, purpose=purpose
        )
        req_purpose: RequestPurpose = purpose or (
            fingerprint and infer_request_purpose(url, method="GET", headers=headers) or "document"
        )
        req_headers = self._build_request_headers(url, fingerprint, headers, req_purpose)

        # TLS 指纹轮换状态（amane #364）
        host = ""
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            pass
        tried_ids: set[str] = set()
        if fingerprint is not None:
            tried_ids.add(fingerprint.fingerprint_id)

        # 重试逻辑
        no_retry_status: Optional[int] = None
        if not self._curl_failed and self._session is not None:
            for attempt in range(self.max_retries):
                try:
                    # 传入 per-request impersonate 覆盖会话默认值
                    request_kwargs = dict(kwargs)
                    if fingerprint is not None and "impersonate" not in request_kwargs:
                        request_kwargs["impersonate"] = fingerprint.impersonate

                    response = await self._session.get(  # type: ignore
                        url,
                        headers=req_headers,
                        cookies=cookies,
                        **request_kwargs,
                    )
                    # 关键修复：在受保护块内【立即读取响应体】。
                    # curl_cffi 在 Python3.14 + 预编译 native 库损坏时，C 层错误
                    # "initializer for ctype 'void *' must be a cdata pointer" 发生在
                    # 读取响应体（response.content/.text）时，而该步骤在 get_text/
                    # get_html 内、已离开本 try —— 导致降级逻辑永不触发、
                    # _curl_failed 永远不置位，批量刮削整批失败。提前读体能确保该
                    # 错误被本 try 捕获并切到 httpx 降级。
                    body = response.content
                    snippet = self._body_snippet(body)
                    # 检查响应状态码
                    if response.status_code and response.status_code in _NO_RETRY_STATUS:
                        # 确定性失败：跳过剩余重试与 httpx 降级，直接失败。
                        # 站点**正常响应**（如 404），不算限流 → 降压。
                        #
                        # 🔴 例外（amane #364）：403/405/521-524 也可能是 WAF/TLS 指纹封禁。
                        # 仅当**正文命中挑战页特征**时才判为被拦 → 轮换指纹重试；
                        # 普通业务 403（如 theporndb 缺 Token）不改动既有行为，仍立即失败。
                        if (
                            response.status_code in _ROTATABLE_NO_RETRY_STATUS
                            and should_rotate_fingerprint(response.status_code, snippet, response.headers)
                            and fingerprint is not None
                        ):
                            _observe_response(url, response.status_code)
                            new_fp = self._rotate_fingerprint_after_block(
                                url, method="GET", headers=headers,
                                purpose=req_purpose, tried_ids=tried_ids,
                                blocked_id=fingerprint.fingerprint_id, host=host,
                            )
                            if new_fp is not None:
                                tried_ids.add(new_fp.fingerprint_id)
                                fingerprint = new_fp
                                req_headers = self._build_request_headers(
                                    url, fingerprint, headers, req_purpose
                                )
                                self._last_fingerprint_id = fingerprint.fingerprint_id
                            raise Exception(
                                f"HTTP {response.status_code}（疑似 TLS 指纹被拦，已轮换指纹重试）"
                            )
                        _observe_response(url, response.status_code)
                        no_retry_status = response.status_code
                        logger.warning(
                            f"GET {url} 确定性失败 HTTP {no_retry_status}，跳过重试"
                        )
                        break
                    if response.status_code and 400 <= response.status_code < 600:
                        # 429 限流 / 5xx 服务端错误 → 升压（自适应降压）
                        _observe_response(url, response.status_code)
                        # 429/503 且是挑战页 → 同样轮换指纹（纯限流不受益，但不会变差）
                        if should_rotate_fingerprint(response.status_code, snippet, response.headers) and fingerprint is not None:
                            new_fp = self._rotate_fingerprint_after_block(
                                url, method="GET", headers=headers,
                                purpose=req_purpose, tried_ids=tried_ids,
                                blocked_id=fingerprint.fingerprint_id, host=host,
                            )
                            if new_fp is not None:
                                tried_ids.add(new_fp.fingerprint_id)
                                fingerprint = new_fp
                                req_headers = self._build_request_headers(
                                    url, fingerprint, headers, req_purpose
                                )
                                self._last_fingerprint_id = fingerprint.fingerprint_id
                        raise Exception(f"HTTP {response.status_code}")
                    # 2xx / 3xx 成功 → 降压
                    _observe_response(url, response.status_code or 200)
                    _record_exchange_if_active("GET", url, req_headers, kwargs.get("params"), response)
                    return response

                except Exception as e:
                    # 记录每次失败（超时/连接失败/5xx），否则“刮削失败但不知为何”
                    logger.warning(
                        f"GET 失败 ({attempt + 1}/{self.max_retries}) {url}: "
                        f"{type(e).__name__}: {e}"
                    )
                    # 致命的 curl_cffi C 层错误（native 库损坏 / handle 失效）：
                    # 直接全局禁用 curl_cffi，进程内后续请求全部走 httpx 降级。
                    if is_fatal_curl_error(e):
                        self._curl_failed = True  # → 进程级置位
                        logger.warning(
                            f"curl_cffi 不可用（{e}），进程内全部请求将降级到 httpx"
                        )
                        break
                    # 🔴 2026-12-12：超时不重试（见 _is_timeout_error 注释）——
                    # 内层重试会被 engine 外层 60s wait_for 掐断，白耗出口名额。
                    if _is_timeout_error(e):
                        logger.debug("请求超时，跳过剩余重试（交给上层换源）: %s", url)
                        break
                    if attempt < self.max_retries - 1:
                        await asyncio.sleep(1.0 * (attempt + 1))

        # 确定性失败：直接抛给调用方，不再降级 httpx（降级结果相同，纯浪费时间）
        if no_retry_status is not None:
            # 🔴 2026-10-14：404/410 = 站点**确认没有这个资源**，源本身是健康的。
            #    此前这里抛的是裸 ``Exception("HTTP 404")``，与 5xx/429/403 完全无法
            #    区分 ⇒ engine 把它记成源失败并喂给熔断器。PH 约 52% 的 pending 是
            #    死片，刮几部就把 pornhub / pornhub_api 两个源一起熔断 30 分钟，
            #    此后**所有** PH 刮削（含本可成功的活片）瞬间短路返回 None。
            #    抛 ResourceUnavailable 让 engine 能把两者分开处置。
            if no_retry_status in (404, 410):
                raise ResourceUnavailable(
                    f"HTTP {no_retry_status}",
                    kind="gone" if no_retry_status == 410 else "not_found",
                )
            raise Exception(f"HTTP {no_retry_status}")

        # curl_cffi 不可用或本次失败 → 降级到 httpx（接口兼容 Response）
        if self.max_retries > 0:
            logger.warning(f"GET {url} 重试 {self.max_retries} 次均失败，降级 httpx 再试")
        return await self._httpx_request("GET", url, req_headers, cookies, dict(kwargs))
    
    async def get_text(
        self,
        url: str,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        encoding: Optional[str] = None,
        **kwargs,
    ) -> str:
        """
        GET 请求并返回文本
        
        Args:
            url: 请求URL
            headers: 请求头
            cookies: Cookies
            encoding: 编码（默认自动检测）
            **kwargs: 其他参数
            
        Returns:
            响应文本
        """
        response = await self.get(url, headers, cookies, **kwargs)
        
        if encoding:
            return response.content.decode(encoding)
        
        return response.text

    async def get_bytes(
        self,
        url: str,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        **kwargs,
    ) -> bytes:
        """
        GET 请求并返回原始字节

        Args:
            url: 请求URL
            headers: 请求头
            cookies: Cookies
            **kwargs: 其他参数

        Returns:
            响应字节
        """
        response = await self.get(url, headers, cookies, **kwargs)
        return response.content

    async def get_json(
        self,
        url: str,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        **kwargs,
    ) -> dict:
        """
        GET 请求并返回 JSON

        Returns:
            响应 JSON 字典
        """
        response = await self.get(url, headers, cookies, **kwargs)
        try:
            return response.json()
        except Exception:
            import json as _json
            return _json.loads(response.text)

    async def post(
        self,
        url: str,
        data: Optional[dict] = None,
        json: Optional[dict] = None,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        purpose: Optional[RequestPurpose] = None,
        **kwargs,
    ) -> Response:
        """
        POST 请求

        Args:
            url: 请求URL
            data: 表单数据
            json: JSON数据
            headers: 请求头（与指纹 headers 合并，显式优先）
            cookies: Cookies
            purpose: 请求用途，默认推断为 api（POST 多为 API 调用）
            **kwargs: 其他参数

        Returns:
            Response 响应对象
        """
        # 2026-09-03 防 hang 死：POST 默认走 API 限流。
        is_download = purpose == "download"
        sem = self._download_sem if is_download else self._api_sem
        async with sem:
            return await self._post_impl(
                url, data, json, headers, cookies, purpose, **kwargs
            )

    async def post_json(
        self,
        url: str,
        data: Optional[Any] = None,
        json: Optional[dict] = None,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        purpose: Optional[RequestPurpose] = None,
        **kwargs,
    ) -> dict:
        """POST 请求并返回 JSON（与 get_json 对称）。

        2026-09-29 新增：app/crawlers/missav_api.py 与 app/crawlers/md/hdouban.py
        调用了 ``client.post_json(...)``，但本类此前只有 ``post()``，导致这两处
        每次调用都抛 ``AttributeError: 'AsyncHttpClient' object has no attribute
        'post_json'`` —— 爬虫 100% 失败且被 try/except 静默吞掉，日志里只显示
        "request failed"，看不到真实原因。补齐该方法即可修复。

        Returns:
            响应 JSON 字典
        """
        response = await self.post(url, data, json, headers, cookies, purpose, **kwargs)
        try:
            return response.json()
        except Exception:
            import json as _json

            return _json.loads(response.text)

    async def _post_impl(
        self,
        url: str,
        data: Optional[Any] = None,
        json: Optional[dict] = None,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        purpose: Optional[RequestPurpose] = None,
        **kwargs,
    ) -> Response:
        await self.init_session()
        await self._wait_for_rate_limit(url)

        # 选择指纹并构建 headers（POST 默认推断为 api 用途）
        inferred_purpose: RequestPurpose = purpose or "api"
        fingerprint = self._select_fingerprint_for_request(
            url, method="POST", headers=headers, json_data=json, purpose=inferred_purpose
        )
        req_headers = self._build_request_headers(url, fingerprint, headers, inferred_purpose)

        # TLS 指纹轮换状态（amane #364，与 GET 同款）
        host = ""
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            pass
        tried_ids: set[str] = set()
        if fingerprint is not None:
            tried_ids.add(fingerprint.fingerprint_id)

        no_retry_status: Optional[int] = None
        if not self._curl_failed and self._session is not None:
            for attempt in range(self.max_retries):
                try:
                    request_kwargs = dict(kwargs)
                    if fingerprint is not None and "impersonate" not in request_kwargs:
                        request_kwargs["impersonate"] = fingerprint.impersonate

                    response = await self._session.post(  # type: ignore
                        url,
                        data=data,
                        json=json,
                        headers=req_headers,
                        cookies=cookies,
                        **request_kwargs,
                    )
                    # 与 get() 同理：在受保护块内提前读取响应体，确保 curl_cffi
                    # C 层错误能被捕获并降级到 httpx。
                    body = response.content
                    # 2026-09-29 补：与 get() 对齐。此前 POST 完全不检查状态码，
                    # 401/403/404 这类确定性失败也会跑满 3 次重试 + httpx 降级。
                    if response.status_code and response.status_code in _NO_RETRY_STATUS:
                        # 与 GET 同款例外：命中挑战页特征时判为 TLS 指纹被拦 → 轮换重试
                        if (
                            response.status_code in _ROTATABLE_NO_RETRY_STATUS
                            and should_rotate_fingerprint(
                                response.status_code, self._body_snippet(body), response.headers
                            )
                            and fingerprint is not None
                        ):
                            new_fp = self._rotate_fingerprint_after_block(
                                url, method="POST", headers=headers,
                                purpose=inferred_purpose, tried_ids=tried_ids,
                                blocked_id=fingerprint.fingerprint_id, host=host,
                            )
                            if new_fp is not None:
                                tried_ids.add(new_fp.fingerprint_id)
                                fingerprint = new_fp
                                req_headers = self._build_request_headers(
                                    url, fingerprint, headers, inferred_purpose
                                )
                                self._last_fingerprint_id = fingerprint.fingerprint_id
                            raise Exception(
                                f"HTTP {response.status_code}（疑似 TLS 指纹被拦，已轮换指纹重试）"
                            )
                        no_retry_status = response.status_code
                        logger.warning(
                            f"POST {url} 确定性失败 HTTP {no_retry_status}，跳过重试"
                        )
                        break
                    _record_exchange_if_active("POST", url, req_headers, kwargs.get("params"), response)
                    return response

                except Exception as e:
                    # 记录每次失败，便于定位批量刮削整批失败的原因
                    logger.warning(
                        f"POST 失败 ({attempt + 1}/{self.max_retries}) {url}: "
                        f"{type(e).__name__}: {e}"
                    )
                    # 致命的 curl_cffi C 层错误：全局禁用 curl_cffi，降级 httpx
                    if is_fatal_curl_error(e):
                        self._curl_failed = True  # → 进程级置位
                        logger.warning(
                            f"curl_cffi 不可用（{e}），进程内全部请求将降级到 httpx"
                        )
                        break
                    # 🔴 2026-12-12：超时不重试（见 _is_timeout_error 注释）——
                    # 内层重试会被 engine 外层 60s wait_for 掐断，白耗出口名额。
                    if _is_timeout_error(e):
                        logger.debug("请求超时，跳过剩余重试（交给上层换源）: %s", url)
                        break
                    if attempt < self.max_retries - 1:
                        await asyncio.sleep(1.0 * (attempt + 1))

        # 确定性失败：直接抛给调用方，不再降级 httpx（降级结果相同，纯浪费时间）
        if no_retry_status is not None:
            # 🔴 2026-10-14：404/410 = 站点**确认没有这个资源**，源本身是健康的。
            #    此前这里抛的是裸 ``Exception("HTTP 404")``，与 5xx/429/403 完全无法
            #    区分 ⇒ engine 把它记成源失败并喂给熔断器。PH 约 52% 的 pending 是
            #    死片，刮几部就把 pornhub / pornhub_api 两个源一起熔断 30 分钟，
            #    此后**所有** PH 刮削（含本可成功的活片）瞬间短路返回 None。
            #    抛 ResourceUnavailable 让 engine 能把两者分开处置。
            if no_retry_status in (404, 410):
                raise ResourceUnavailable(
                    f"HTTP {no_retry_status}",
                    kind="gone" if no_retry_status == 410 else "not_found",
                )
            raise Exception(f"HTTP {no_retry_status}")

        # curl_cffi 不可用或本次失败 → 降级到 httpx
        if self.max_retries > 0:
            logger.warning(f"POST {url} 重试 {self.max_retries} 次均失败，降级 httpx 再试")
        return await self._httpx_request(
            "POST", url, req_headers, cookies,
            {"data": data, "json": json, **kwargs},
        )

    # ============================================
    # HTML 解析辅助方法(移植自 JavSP web/base.py)
    # 集中处理编码检测与链接绝对化,减少爬虫重复代码
    # ============================================

    @staticmethod
    def resp_to_text(response: Response, encoding: Optional[str] = None) -> str:
        """从 Response 提取文本,支持 apparent_encoding 回退

        移植自 JavSP get_resp_text

        curl_cffi 的 response.text 在日文/中文站点可能编码错误,
        此方法提供 apparent_encoding 自动检测作为兜底。

        Args:
            response: curl_cffi Response 对象
            encoding: 强制指定编码(优先级最高)

        Returns:
            解码后的文本
        """
        if encoding:
            try:
                return response.content.decode(encoding, errors="replace")
            except (LookupError, UnicodeDecodeError):
                pass

        # 优先用 response 自带的 encoding
        if response.encoding:
            try:
                return response.content.decode(response.encoding, errors="replace")
            except (LookupError, UnicodeDecodeError):
                pass

        # 兜底:apparent_encoding 自动检测
        try:
            from charset_normalizer import from_bytes
            result = from_bytes(response.content).best()
            if result:
                return str(result)
        except ImportError:
            pass

        # 最终兜底:UTF-8 + replace
        return response.content.decode("utf-8", errors="replace")

    @staticmethod
    def resp_to_html(
        response: Response,
        encoding: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        """Response → lxml HTML 文档,链接绝对化

        移植自 JavSP resp2html

        Args:
            response: curl_cffi Response 对象
            encoding: 强制指定编码
            base_url: 基础 URL(默认用 response.url)

        Returns:
            lxml.html.HtmlElement
        """
        from lxml import html as lxml_html

        text = AsyncHttpClient.resp_to_text(response, encoding)
        if not text:
            from lxml.html import HtmlElement
            return lxml_html.fromstring("<html></html>")

        # 解析为 HTML 文档
        doc = lxml_html.fromstring(text)

        # 链接绝对化(用 response.url 或显式 base_url)
        if base_url:
            url = base_url
        elif response.url:
            url = str(response.url)
        else:
            url = None
        if url:
            try:
                doc.make_links_absolute(url, resolve_base_href=True)
            except Exception:
                pass

        return doc

    async def get_html(
        self,
        url: str,
        encoding: Optional[str] = None,
        headers: Optional[dict] = None,
        cookies: Optional[dict] = None,
        **kwargs,
    ):
        """GET 请求并返回 lxml HTML 文档

        移植自 JavSP get_html

        集中处理编码检测与链接绝对化,减少爬虫重复代码。

        Args:
            url: 请求 URL
            encoding: 强制指定编码(如 'utf-8', 'shift_jis')
            headers: 请求头
            cookies: Cookies
            **kwargs: 其他参数

        Returns:
            lxml.html.HtmlElement
        """
        response = await self.get(url, headers, cookies, **kwargs)
        return AsyncHttpClient.resp_to_html(response, encoding, base_url=url)


# 全局客户端实例（懒加载）
_client: Optional[AsyncHttpClient] = None


async def get_http_client() -> AsyncHttpClient:
    """获取全局 HTTP 客户端实例"""
    global _client

    if _client is None:
        # 开发调试开关：设置 MDCX_HTTP_RECORD_DIR 即把本次进程所有出站 HTTP
        # 录到该目录（仅本地调试用，生产不要设置）。录制经 http_record 的
        # ContextVar 透明接入，不影响未开启时的是零开销。
        try:
            from app.scraper.http_record import auto_begin_from_env

            auto_begin_from_env()
        except Exception:
            pass
        config = get_config()
        # 统一走项目唯一定义源：优先内置 xray 实际端口，回退旧版 config.proxy
        from app.services.proxy_manager import get_effective_proxy_url
        proxy = get_effective_proxy_url()
        _client = AsyncHttpClient(
            proxy=proxy,
            timeout=config.scraper.timeout,
            max_retries=config.scraper.retry_count,
        )
        await _client.init_session()
    
    return _client


async def close_http_client() -> None:
    """关闭全局 HTTP 客户端"""
    global _client
    
    if _client:
        await _client.close_session()
        _client = None
