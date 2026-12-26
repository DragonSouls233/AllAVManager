"""JavDB 新作品检测 / 批量访问限流与停用保护（2026-12-26，F0-2）

参考来源：`ref144-jhs` 7.0.4 `13e0431`（降低 JavDB 新作品检测访问量与停用保护）：
- 手动和自动检测按最近检测时间筛选；
- 每批最多 5 人、串行请求、翻页与演员之间等待 10 秒；
- 手动检测不再强制全量扫描，5 分钟内不会重复启动同一批次；
- 识别到账号停用或限流后记录恢复时间并暂停检测。

设计要点：
- 全部时间与睡眠可注入（clock / sleeper），单测可用假时钟零等待覆盖 10s/300s/冷却；
- 串行锁保证即使调用方并发触发，也只串行发出请求；
- 命中停用/限流时设置 ``paused_until`` 并记录 ``resume_at``，期间所有 acquire 直接拒绝；
- 纯服务层，不依赖数据库/网络，方便接入 JavDB 检测任务与批量刮削。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable, Iterable, Optional

DEFAULT_BATCH_SIZE = 5
DEFAULT_PAUSE_SECONDS = 10.0
DEFAULT_MIN_BATCH_INTERVAL = 300.0
DEFAULT_BLOCK_COOLDOWN = 1800.0  # 账号停用/限流后默认暂停 30 分钟

# 账号停用 / 限流 / 访问过频的识别规则（先具体后宽泛）
_BLOCK_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"账号已停用|账户已停用|帐号已停用|account\s+(?:is\s+)?disabled|account\s+suspended", re.I), "account_disabled"),
    (re.compile(r"\b429\b|too\s+many\s+requests|rate\s*limit|请求过于频繁|访问过于频繁|访问频率", re.I), "rate_limited"),
    (re.compile(r"try\s+again\s+later|请稍后再试|稍后重试", re.I), "temporary_block"),
)


class GuardDecision(str, Enum):
    ALLOW = "allow"              # 允许本次请求
    BATCH_FULL = "batch_full"    # 本批已达人数上限，结束本轮即可
    TOO_SOON = "too_soon"        # 距上次批次启动不足 min_batch_interval
    PAUSED = "paused"            # 命中账号停用/限流，冷却中


@dataclass
class GuardStatus:
    decision: GuardDecision = GuardDecision.ALLOW
    batch_index: int = 0
    batch_size: int = DEFAULT_BATCH_SIZE
    paused_until: float = 0.0
    pause_reason: str = ""
    next_batch_at: float = 0.0

    @property
    def is_paused(self) -> bool:
        return self.paused_until > self._now

    _now: float = field(default=0.0, repr=False)


def detect_block_reason(status_code: Optional[int], body: Optional[str]) -> str:
    """从 HTTP 状态码与响应文本识别停用/限流；未命中返回空串。"""
    if status_code == 429:
        return "rate_limited"
    text = str(body or "")
    if not text:
        return ""
    for pattern, reason in _BLOCK_PATTERNS:
        if pattern.search(text):
            return reason
    return ""


def select_due_actors(
    actors: Iterable[object],
    *,
    last_checked: dict[str, float],
    now: float,
    min_interval: float,
    limit: int = DEFAULT_BATCH_SIZE,
    id_attr: str = "name",
) -> list[object]:
    """按「最近检测时间」筛选到期演员，最多 ``limit`` 人（JHS 同口径）。"""
    due: list[object] = []
    for actor in actors:
        key = str(getattr(actor, id_attr, actor) or "")
        last = last_checked.get(key, 0.0)
        if now - last < min_interval:
            continue
        due.append(actor)
        if len(due) >= limit:
            break
    return due


class JavDBRateGuard:
    """JavDB 检测串行 + 限流 + 停用冷却护栏。

    典型用法::

        guard = get_javdb_rate_guard()
        while True:
            decision = await guard.acquire()
            if decision is GuardDecision.BATCH_FULL:
                break
            if decision is not GuardDecision.ALLOW:
                break
            try:
                status, body = await fetch_javdb(...)
            finally:
                guard.note_response(status, body)
            await guard.wait_between()
    """

    def __init__(
        self,
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
        min_batch_interval: float = DEFAULT_MIN_BATCH_INTERVAL,
        block_cooldown: float = DEFAULT_BLOCK_COOLDOWN,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self.batch_size = max(1, int(batch_size))
        self.pause_seconds = max(0.0, float(pause_seconds))
        self.min_batch_interval = max(0.0, float(min_batch_interval))
        self.block_cooldown = max(1.0, float(block_cooldown))
        self._clock = clock
        self._sleeper = sleeper or asyncio.sleep
        self._lock = asyncio.Lock()
        self._batch_count = 0
        self._batch_active: bool = False
        self._last_batch_started: float = 0.0
        self._last_batch_attempt: float = 0.0
        self._paused_until: float = 0.0
        self._pause_reason: str = ""
        self._resume_at: float = 0.0

    @property
    def resume_at(self) -> float:
        """停用/限流恢复时间（供前端或日志展示）。"""
        return self._resume_at

    @property
    def pause_reason(self) -> str:
        return self._pause_reason

    def status(self) -> GuardStatus:
        now = self._clock()
        if self._paused_until > now:
            decision = GuardDecision.PAUSED
        elif self._batch_count >= self.batch_size:
            decision = GuardDecision.BATCH_FULL
        elif (
            not self._batch_active
            and self._last_batch_started
            and now - self._last_batch_started < self.min_batch_interval
        ):
            decision = GuardDecision.TOO_SOON
        else:
            decision = GuardDecision.ALLOW
        return GuardStatus(
            decision=decision,
            batch_index=self._batch_count,
            batch_size=self.batch_size,
            paused_until=self._paused_until,
            pause_reason=self._pause_reason,
            next_batch_at=max(
                self._last_batch_started + self.min_batch_interval,
                self._paused_until,
            ),
            _now=now,
        )

    async def acquire(self) -> GuardDecision:
        """串行获取本批次的下一个请求名额（不在此处 sleep）。"""
        async with self._lock:
            st = self.status()
            if st.decision is not GuardDecision.ALLOW:
                return st.decision
            now = self._clock()
            if not self._batch_active:
                self._batch_active = True
                self._last_batch_started = now
            self._batch_count += 1
            return GuardDecision.ALLOW

    async def wait_between(self) -> None:
        """演员之间 / 翻页之间的 10 秒等待（串行锁外执行，不阻塞队列状态读取）。"""
        if self.pause_seconds > 0:
            await self._sleeper(self.pause_seconds)

    def note_response(self, status_code: Optional[int] = None, body: Optional[str] = None) -> str:
        """检查响应是否命中停用/限流；命中则记录恢复时间并暂停后续检测。"""
        reason = detect_block_reason(status_code, body)
        if reason:
            now = self._clock()
            self._paused_until = now + self.block_cooldown
            self._resume_at = self._paused_until
            self._pause_reason = reason
        return reason

    def start_new_batch(self, *, force: bool = False) -> bool:
        """启动新批次；5 分钟内默认拒绝重复启动（防手动重复点击）。"""
        now = self._clock()
        if not force and self._last_batch_attempt and now - self._last_batch_attempt < self.min_batch_interval:
            return False
        if self._paused_until > now:
            return False
        self._batch_count = 0
        self._batch_active = False
        self._last_batch_attempt = now
        return True

    def reset(self) -> None:
        """重置全部状态（测试或手动解除停用后使用）。"""
        self._batch_count = 0
        self._batch_active = False
        self._last_batch_started = 0.0
        self._last_batch_attempt = 0.0
        self._paused_until = 0.0
        self._pause_reason = ""
        self._resume_at = 0.0


_guard: Optional[JavDBRateGuard] = None


def get_javdb_rate_guard() -> JavDBRateGuard:
    global _guard
    if _guard is None:
        _guard = JavDBRateGuard()
    return _guard


def reset_javdb_rate_guard() -> None:
    global _guard
    _guard = None
