"""列表页 / 卡片解析护栏（2026-12-26，F0-1）

参考来源：CrawlerX 1.12 / jvmeta 1.9.8（JOOXCR-768 / 770 / 780）。

解决三类「源是健康的却被当成失败/错片」的问题：

1. **JavBus 卡片印刷番号优先**：卡片上印的是 `J-99007`，URL slug 却可能是
   `J-99007_2026-09-09`。取 URL 尾段会造出错误番号；标题为空或只有日期时
   还会拼出 `/ 2026-09-09` 这种垃圾标题。
2. **JavMenu 非影片卡片**：`JAVC-` 类卡片没有产品码，把 handle 当番号会
   凭空造出 `KAWOZX-22`，并产生大量无意义的详情请求（1598 条 normalization_failed）。
3. **JAVLibrary 渲染成功的空列表**：页面已渲染 `div.videothumblist > div.videos`
   且 0 条目 = 合法空结果（如空演员作品页），不是 `ready marker missing` 失败。
   按下述 ``raise_for_empty_listing`` 抛 ``ResourceUnavailable(kind="empty")``，
   复用既有 ``FailureReason.NO_RESOURCE`` → 不触发熔断、不重试空页。

纯函数 + 显式异常，不依赖网络与数据库，便于单测。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Iterable, Optional

from lxml import etree

from app.scraper.errors import ResourceUnavailable

# JAVLibrary 列表就绪容器与条目选择器
JAVLIBRARY_READY_XPATH = "//div[contains(@class, 'videothumblist')]/div[contains(@class, 'videos')]"
JAVLIBRARY_ITEM_XPATH = ".//div[contains(@class, 'video')]"

# 页面结构未就绪 / 被拦截的标记 —— 命中时属于「可重试」，绝不当成空列表
_RETRYABLE_MARKERS = (
    "driver-verify",
    "just a moment",
    "cloudflare",
    "ready marker missing",
    "captcha",
    "access denied",
)

# 仅日期标题：2026-09-09 / / 2026-09-09 / 2026/09/09
_DATE_ONLY_RE = re.compile(
    r"^[\s/／\-]*\d{4}[-/.]\d{1,2}[-/.]\d{1,2}[\s/／\-]*$"
)

# 卡片印刷番号（含可选日期后缀）：J-99007 / J-99007_2026-09-09 / SSIS-698
_PRINTED_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{1,8}[-_]?\d{2,5})(?:_\d{4}-\d{2}-\d{2})?(?![A-Za-z0-9])"
)

# URL slug 末尾的日期后缀：J-99007_2026-09-09 → J-99007
_SLUG_DATE_SUFFIX_RE = re.compile(r"_\d{4}[-_.]\d{2}[-_.]\d{2}(?:[-_].*)?$")

# 非影片卡片代号（JavMenu 的 JAVC- 等）；这类卡片不应产出产品码
_NON_MOVIE_CARD_RE = re.compile(r"^(?:JAVC|JAVM|JAVP)[-_]", re.IGNORECASE)


class ListingOutcome(str, Enum):
    """列表页判定结果"""

    ITEMS = "items"         # 容器就绪且有条目
    EMPTY = "empty"         # 容器就绪但 0 条目 = 合法空列表
    RETRYABLE = "retryable" # 容器缺失或页面被拦截 = 可重试失败


def clean_card_title(raw_title: Optional[str]) -> str:
    """清理卡片标题：空 / 仅日期 → 返回空串，避免拼出 `/ 2026-09-09`。"""
    if not raw_title:
        return ""
    text = " ".join(str(raw_title).split()).strip(" /／-")
    if not text or _DATE_ONLY_RE.match(text):
        return ""
    return text


def code_from_slug(slug: str) -> str:
    """从 URL slug 提取番号，剥离日期后缀（J-99007_2026-09-09 → J-99007）。"""
    cleaned = _SLUG_DATE_SUFFIX_RE.sub("", str(slug).strip().strip("/"))
    if _NON_MOVIE_CARD_RE.match(cleaned):
        return ""
    match = _PRINTED_CODE_RE.search(cleaned)
    return match.group(1).upper().replace("_", "-") if match else ""


def code_from_card(
    card: etree._Element,
    *,
    printed_xpath: str = ".//text()",
    url_xpath: str = ".//a/@href",
) -> str:
    """从列表卡片读取番号：**印刷番号优先**，URL slug 兜底。

    JavBus 卡片上印的番号才是最权威的；URL 里常带发行日期后缀。
    """
    # 1) 优先卡片上明确印刷的番号
    for node in card.xpath(printed_xpath):
        text = " ".join(str(node).split())
        if _NON_MOVIE_CARD_RE.search(text):
            return ""
        if match := _PRINTED_CODE_RE.search(text):
            return match.group(1).upper().replace("_", "-")

    # 2) 兜底 URL slug（剥离日期后缀）
    for href in card.xpath(url_xpath):
        slug = str(href).rstrip("/").rsplit("/", 1)[-1]
        code = code_from_slug(slug)
        if code:
            return code
    return ""


def is_non_movie_card(code_or_text: str) -> bool:
    """判断是否为 JavMenu `JAVC-` 等非影片卡片（不得生成产品码）。"""
    text = str(code_or_text or "").strip()
    return bool(_NON_MOVIE_CARD_RE.match(text)) or bool(_NON_MOVIE_CARD_RE.search(text[:24]))


def filter_movie_codes(codes: Iterable[str]) -> list[str]:
    """过滤非影片卡片代号并去重（保持原顺序）。"""
    seen: set[str] = set()
    out: list[str] = []
    for raw in codes:
        code = str(raw or "").strip().upper()
        if not code or is_non_movie_card(code) or code in seen:
            continue
        seen.add(code)
        out.append(code)
    return out


def classify_listing_html(
    html_text_or_element,
    *,
    ready_xpath: str = JAVLIBRARY_READY_XPATH,
    item_xpath: str = JAVLIBRARY_ITEM_XPATH,
    retryable_markers: Iterable[str] = _RETRYABLE_MARKERS,
) -> ListingOutcome:
    """判定列表页是「有条目 / 合法空列表 / 可重试失败」。

    参考 jvmeta：已渲染就绪容器但 0 条目 = 空列表；连容器都没有 = 抓取失败。
    """
    if isinstance(html_text_or_element, etree._Element):
        html = html_text_or_element
        raw = etree.tostring(html, encoding="unicode", errors="ignore")
    else:
        raw = str(html_text_or_element or "")
        if not raw.strip():
            return ListingOutcome.RETRYABLE
        try:
            html = etree.fromstring(raw, etree.HTMLParser())
        except Exception:  # noqa: BLE001
            return ListingOutcome.RETRYABLE

    low = raw[:20000].lower()
    for marker in retryable_markers:
        if marker.lower() in low:
            return ListingOutcome.RETRYABLE

    containers = html.xpath(ready_xpath)
    if not containers:
        return ListingOutcome.RETRYABLE

    for container in containers:
        if container.xpath(item_xpath):
            return ListingOutcome.ITEMS
    return ListingOutcome.EMPTY


def raise_for_empty_listing(
    html_text_or_element,
    *,
    source: str = "javlibrary",
    ready_xpath: str = JAVLIBRARY_READY_XPATH,
    item_xpath: str = JAVLIBRARY_ITEM_XPATH,
) -> ListingOutcome:
    """空列表直接抛 ``ResourceUnavailable(kind="empty")``（不熔断、不重试）。

    有条目返回 ``ITEMS``；容器缺失/拦截则返回 ``RETRYABLE``，由调用方决定重试或
    记为失败。这样空演员页不会污染熔断器，也不会浪费 FlareSolverr 请求。
    """
    outcome = classify_listing_html(
        html_text_or_element, ready_xpath=ready_xpath, item_xpath=item_xpath
    )
    if outcome is ListingOutcome.EMPTY:
        raise ResourceUnavailable(
            f"{source}: 列表容器已渲染但无条目（合法空列表）", kind="empty"
        )
    return outcome
