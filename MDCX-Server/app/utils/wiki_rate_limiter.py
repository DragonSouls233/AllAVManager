"""Wikimedia API 限流器（2026-12-12，ref43 fb863a6）。

Wikimedia 官方要求：合理 User-Agent（已有）+ 约 1 req/s + 429 退避，
wikipedia.org 与 wikidata.org 分别计桶。此前本仓两个 wiki 模块直接并发请求，
批量补演员资料时会打到官方限流（429）却无退避，导致补全失败。

设计：
- 按 bucket（域名族）分锁：`wikipedia` / `wikidata` 互不阻塞；
- 同桶串行：两次请求间隔 >= MIN_INTERVAL（默认 1.0s，用单调时钟）；
- 429 退避：请求抛 "HTTP 429" 时按指数退避（1s→2s→4s，上限 30s），
  退避计入下次同桶请求的间隔；成功一次后重置退避计数。
- 纯进程内、零依赖；只在 wiki 模块调用，不影响其它站点。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

logger = logging.getLogger(__name__)

MIN_INTERVAL = 1.0       # 同桶最小请求间隔（秒）
MAX_BACKOFF = 30.0       # 429 退避上限
_INITIAL_BACKOFF = 1.0


class _BucketState:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.last_request = 0.0     # 单调时钟，上次实际发请求时间
        self.next_allowed = 0.0     # 429 退避后的最早可发时间
        self.consecutive_429 = 0


_states: dict[str, _BucketState] = {}


def _get_bucket_state(bucket: str) -> _BucketState:
    if bucket not in _states:
        _states[bucket] = _BucketState()
    return _states[bucket]


def bucket_for_url(url: str) -> str:
    """按域名族分桶：wikidata.org → wikidata，其余 wikipedia.org → wikipedia。"""
    u = (url or "").lower()
    if "wikidata.org" in u:
        return "wikidata"
    return "wikipedia"


def _is_429(exc: BaseException) -> bool:
    """识别 429：http_client 抛的 'HTTP 429' 或含 429 的状态码异常。"""
    msg = str(exc)
    return "429" in msg


async def wiki_json(client, url: str, headers: Optional[dict] = None, **kwargs):
    """wiki 模块的 get_json 替代：调用点把 `client.get_json(url, ...)` 换成
    `wiki_json(client, url, ...)` 即可，其余参数原样透传。"""
    return await wiki_request(
        lambda: client.get_json(url, headers=headers, **kwargs),
        url,
    )


async def wiki_request(get_json_coro_factory, url: str, *, bucket: Optional[str] = None):
    """带限流地执行一次 wiki get_json 请求。

    Args:
        get_json_coro_factory: 无参可调用，返回 `await client.get_json(url, ...)` 的协程。
            用工厂而非协程对象，确保限流等待后才真正构造请求。
        url: 请求 URL（用于分桶与日志）。
        bucket: 覆盖分桶名（默认按 URL 推断）。

    Returns:
        get_json 的返回值（dict）。

    Raises:
        原样抛出底层异常（含 429），由调用方决定是否忽略该次补全。
    """
    b = bucket or bucket_for_url(url)
    st = _get_bucket_state(b)
    async with st.lock:
        now = time.monotonic()
        wait = max(
            st.next_allowed - now,
            st.last_request + MIN_INTERVAL - now,
        )
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            result = await get_json_coro_factory()
        except Exception as exc:
            if _is_429(exc):
                st.consecutive_429 += 1
                backoff = min(_INITIAL_BACKOFF * (2 ** (st.consecutive_429 - 1)), MAX_BACKOFF)
                st.next_allowed = time.monotonic() + backoff
                logger.warning(
                    "Wikimedia [%s] 命中 429，退避 %.0fs（连续 %d 次）: %s",
                    b, backoff, st.consecutive_429, url[:100],
                )
            raise
        else:
            if st.consecutive_429:
                logger.info("Wikimedia [%s] 请求恢复，重置退避", b)
            st.consecutive_429 = 0
            st.last_request = time.monotonic()
            return result
