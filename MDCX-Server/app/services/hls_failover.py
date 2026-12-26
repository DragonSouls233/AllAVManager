"""HLS 分片容错与多 CDN 故障转移（2026-12-26，F2）

参考来源：`ref217-JavdbFusion` 26 日：
- 分片超时收紧到 15s；
- 中段 `tencc3001 → cc3001` 故障转移；
- 403 no-referer 重试；
- 多 CDN failover 与 EOF 重试。

本模块只做**纯策略决策**，不做网络请求，便于单测与播放器/下载器复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Optional
from urllib.parse import urlparse, urlunparse


class HlsFailureKind(str, Enum):
    TIMEOUT = "timeout"
    HTTP_403 = "http_403"
    HTTP_5XX = "http_5xx"
    EOF = "eof"
    MID_SEGMENT = "mid_segment"
    UNKNOWN = "unknown"


@dataclass
class HlsFailoverPolicy:
    segment_timeout: float = 15.0
    max_cdn_failures: int = 3
    max_same_cdn_retries: int = 1
    retry_403_without_referer: bool = True
    eof_retry: bool = True


@dataclass
class RetryDecision:
    action: str                 # "retry" | "next_cdn" | "fail"
    headers: dict = field(default_factory=dict)
    cdn_index: int = 0
    reason: str = ""


def rewrite_mid_segment_host(url: str) -> str:
    """中段故障转移：`tencc3001` → `cc3001`（JavdbFusion 同口径）。"""
    if not url:
        return url
    parsed = urlparse(url)
    netloc = parsed.netloc
    if "tencc3001" in netloc.lower():
        netloc = netloc.replace("tencc3001", "cc3001")
        return urlunparse(parsed._replace(netloc=netloc))
    return url


def iter_hls_candidates(urls: Iterable[str]) -> list[str]:
    """展开候选 URL 列表，自动追加中段故障转移变体（去重保序）。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        for candidate in (str(raw or ""), rewrite_mid_segment_host(str(raw or ""))):
            if candidate and candidate not in seen:
                seen.add(candidate)
                out.append(candidate)
    return out


def decide_retry(
    kind: HlsFailureKind | str,
    *,
    attempt: int = 0,
    cdn_index: int = 0,
    cdn_count: int = 1,
    headers: Optional[dict] = None,
    policy: Optional[HlsFailoverPolicy] = None,
) -> RetryDecision:
    """根据失败类型决定：同 CDN 重试 / 切下一 CDN / 放弃。"""
    policy = policy or HlsFailoverPolicy()
    hdrs = dict(headers or {})
    kind = HlsFailureKind(kind) if not isinstance(kind, HlsFailureKind) else kind
    next_cdn = cdn_index + 1
    has_next_cdn = next_cdn < max(1, cdn_count) and next_cdn <= policy.max_cdn_failures

    # 403 且带 Referer：先去掉 Referer 重试同一 CDN（JavdbFusion no-referer 重试）
    if kind is HlsFailureKind.HTTP_403 and policy.retry_403_without_referer:
        if any(k.lower() == "referer" for k in hdrs):
            hdrs = {k: v for k, v in hdrs.items() if k.lower() != "referer"}
            if attempt < policy.max_same_cdn_retries:
                return RetryDecision("retry", hdrs, cdn_index, "403 no-referer retry")

    # EOF：常见的分片截断，同源重试一次
    if kind is HlsFailureKind.EOF and policy.eof_retry and attempt < policy.max_same_cdn_retries:
        return RetryDecision("retry", hdrs, cdn_index, "EOF retry")

    # 中段故障 / 超时 / 5xx：切下一 CDN
    if has_next_cdn:
        return RetryDecision("next_cdn", hdrs, next_cdn, f"{kind.value} failover to cdn {next_cdn}")

    return RetryDecision("fail", hdrs, cdn_index, f"{kind.value} exhausted")
