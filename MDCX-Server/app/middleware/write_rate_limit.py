"""写操作限流中间件（2026-12-26，F2 接线）

参考 `ref141-javinizer-go` v1.8.6 #952：只读端点（GET/HEAD/OPTIONS，含预览、
缩略图、目标审核 preflight）豁免共享写限流；变更与强制刮削端点（POST/PUT/
DELETE 及 `/scrape`、`/rescrape`、`/scan`、`/compare-nfo` 等 GET 重活）受控。

默认每分钟 300 次写请求（可通过 ``MDCX_WRITE_RATE_LIMIT_PER_MINUTE`` 调整，
设为 0 关闭），超限返回 429 + Retry-After，不影响只读浏览与播放。
"""

from __future__ import annotations

import json
import os
import time
from collections import deque
from typing import Deque, Optional

from starlette.types import ASGIApp, Receive, Scope, Send

from app.utils.write_rate_limit import is_read_only_request

DEFAULT_LIMIT_PER_MINUTE = 300
WINDOW_SECONDS = 60.0


class WriteRateLimitMiddleware:
    """纯 ASGI 写限流中间件（不使用 BaseHTTPMiddleware，避免包装响应体）。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limit_per_minute: Optional[int] = None,
        window_seconds: float = WINDOW_SECONDS,
    ) -> None:
        self.app = app
        if limit_per_minute is None:
            env = os.getenv("MDCX_WRITE_RATE_LIMIT_PER_MINUTE")
            limit_per_minute = int(env) if env and env.strip().lstrip("-").isdigit() else DEFAULT_LIMIT_PER_MINUTE
        self.limit_per_minute = max(0, int(limit_per_minute))
        self.window_seconds = max(1.0, float(window_seconds))
        self._hits: Deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._hits and self._hits[0] <= cutoff:
            self._hits.popleft()

    def check(self, method: str, path: str, *, now: Optional[float] = None) -> tuple[bool, float]:
        """返回 (是否允许, 建议等待秒数)。只读请求恒允许。"""
        if self.limit_per_minute <= 0 or is_read_only_request(method, path):
            return True, 0.0
        ts = time.monotonic() if now is None else now
        self._prune(ts)
        if len(self._hits) < self.limit_per_minute:
            self._hits.append(ts)
            return True, 0.0
        retry_after = max(1.0, self._hits[0] + self.window_seconds - ts)
        return False, retry_after

    def stats(self) -> dict:
        self._prune(time.monotonic())
        return {
            "enabled": self.limit_per_minute > 0,
            "limit_per_minute": self.limit_per_minute,
            "window_seconds": self.window_seconds,
            "current_writes": len(self._hits),
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method") or "GET")
        path = str(scope.get("path") or "/")
        allowed, retry_after = self.check(method, path)
        if not allowed:
            body = json.dumps(
                {"detail": "写操作过于频繁，请稍后重试", "retry_after": round(retry_after, 1)},
                ensure_ascii=False,
            ).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"retry-after", str(int(retry_after + 0.999)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)
