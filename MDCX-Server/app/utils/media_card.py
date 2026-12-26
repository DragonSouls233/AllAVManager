"""成人站列表卡字段与下载失败分类（2026-12-26，F1）

参考来源：
- `ref33-unofficial-api-pornhub` v6.1.0：从列表卡读作者名与预览视频 URL，
  标题缺失时用图片描述兜底；区分 `DownloadFailed` 与 `SourcesUnavailable`。
- `ref95-unofficial-api-for-xvideos` v3.1.0：从 profile JSON 直接读
  `author_name` / `author_link` / `rating`，相对作者链接按列表 host 解析。
"""

from __future__ import annotations

import json
from typing import Any, Optional
from urllib.parse import urljoin

from lxml import etree

from app.scraper.errors import MediaDownloadFailed, SourcesUnavailableError
from app.scraper.failure_reason import FailureInfo, FailureReason, classify_exception


def _first(element: etree._Element, xpaths: tuple[str, ...]) -> str:
    for xp in xpaths:
        values = element.xpath(xp)
        if values:
            text = " ".join(str(values[0]).split()).strip()
            if text:
                return text
    return ""


def resolve_relative_url(url: str, *, host: str) -> str:
    """相对作者链接按列表页 host 解析（XVideos v3.1.0）。"""
    value = str(url or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        return "https:" + value
    if value.startswith(("http://", "https://")):
        return value
    return urljoin(host.rstrip("/") + "/", value.lstrip("/"))


def extract_card_fields(
    card: etree._Element,
    *,
    host: str = "https://www.xvideos.com",
) -> dict[str, Any]:
    """从 Pornhub / XVideos 列表卡提取作者、预览、标题与评分。"""
    title = _first(card, (
        ".//a[contains(@class,'title')]//text()",
        ".//*[contains(@class,'title')]/text()",
        ".//h2//text()",
        ".//h3//text()",
    ))
    # 图片描述兜底缺失标题（Pornhub v6.1.0）
    img_alt = _first(card, (".//img/@alt", ".//img/@title"))
    if not title and img_alt:
        title = img_alt

    author_name = _first(card, (
        ".//a[contains(@class,'author')]/text()",
        ".//*[@data-author]/@data-author",
        ".//*[contains(@class,'username')]/text()",
    ))
    author_href = _first(card, (
        ".//a[contains(@class,'author')]/@href",
        ".//a[contains(@href,'/channels/')]/@href",
        ".//a[contains(@href,'/model/')]/@href",
    ))

    preview = _first(card, (
        ".//video/@data-preview",
        ".//video/@poster",
        ".//video/@data-src",
        ".//*[@data-preview]/@data-preview",
    ))

    rating_raw = _first(card, (
        ".//*[@data-rating]/@data-rating",
        ".//*[contains(@class,'rating')]/text()",
    ))
    rating: Optional[float] = None
    if rating_raw:
        import re
        if m := re.search(r"(\d+(?:\.\d+)?)", rating_raw):
            rating = float(m.group(1))

    return {
        "title": title,
        "author_name": author_name,
        "author_link": resolve_relative_url(author_href, host=host),
        "preview_video_url": resolve_relative_url(preview, host=host),
        "rating": rating,
    }


def extract_profile_json_fields(
    payload: Any,
    *,
    host: str,
) -> dict[str, Any]:
    """从 profile JSON 读取作者与评分；相对链接按列表 host 解析。"""
    if not isinstance(payload, dict):
        return {}
    author_link = resolve_relative_url(
        str(payload.get("author_link") or payload.get("author_url") or ""),
        host=host,
    )
    return {
        "author_name": str(payload.get("author_name") or payload.get("author") or "").strip() or None,
        "author_link": author_link or None,
        "rating": payload.get("rating"),
    }


def classify_media_failure(error: BaseException) -> FailureInfo:
    """把下载/播放失败归一化成 ``FailureInfo``，区分源耗尽与传输失败。

    - ``SourcesUnavailableError`` → ``NO_RESOURCE``（源耗尽，不触发熔断）
    - ``MediaDownloadFailed`` → 按原始 cause 分类（默认 ``NETWORK``），带 watch_url 上下文
    - 其它异常 → 走既有 ``classify_exception``
    """
    if isinstance(error, SourcesUnavailableError):
        return FailureInfo(
            reason=FailureReason.NO_RESOURCE,
            message=str(error),
            exception_type=type(error).__name__,
            matched_rule="sources_unavailable",
        )

    if isinstance(error, MediaDownloadFailed):
        cause = error.cause
        if cause is not None:
            reason, rule = classify_exception(cause)
            return FailureInfo(
                reason=reason,
                message=f"{error} | watch_url={error.watch_url}",
                exception_type=type(error).__name__,
                matched_rule=f"download_failed:{rule or 'cause'}",
                extra={"watch_url": error.watch_url} if error.watch_url else {},
            )
        return FailureInfo(
            reason=FailureReason.NETWORK,
            message=f"{error} | watch_url={error.watch_url}",
            exception_type=type(error).__name__,
            matched_rule="download_failed",
            extra={"watch_url": error.watch_url} if error.watch_url else {},
        )

    return classify_exception(error)


def parse_card_json_attr(card: etree._Element, attr: str = "data-json") -> dict:
    """解析列表卡内嵌 JSON 属性（坏 JSON 返回空字典）。"""
    raw = _first(card, (f".//@{attr}", f"@{attr}"))
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}
