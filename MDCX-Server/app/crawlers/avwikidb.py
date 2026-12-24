"""avwikidb.com 刮削源（2026-12-22 D1，移植自 ref43 `mdcx/crawlers/avwikidb.py`）。

站点特点：
- 搜索 ``/search?q={code}``，精确命中时服务端直接返回详情页；
- 数据在 ``__NEXT_DATA__.props.pageProps.movie``；
- 图片在 JSON-LD ``Movie.image``，MGS 的 ``/mgsimg/`` 需还原到 image.mgstage.com。

2026-12-22 实测：直连与现有 socks 代理均返回 Cloudflare 403 ``Just a moment...``。
因此本爬虫已实现但默认加入 ``DISABLED_CRAWLERS``，待配置过盾/日本出口后再启用，
避免每次 JAV 刮削都白跑一轮 CF 挑战并污染熔断器。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any, Optional
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

BASE_URL = "https://avwikidb.com"
MGS_IMAGE_HOST = "https://image.mgstage.com"
CLOUDFLARE_MARKERS = (
    "Just a moment", "__cf_chl_opt", "cf-browser-verification", "challenge-platform",
)
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def normalize_code(value: Any) -> str:
    """番号比对键：忽略大小写与分隔符。"""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def movie_code_candidates(movie: dict) -> list[str]:
    """收集站点原生编号字段。"""
    candidates: list[str] = []
    for key in (
        "adultVideoId", "adultVideoAlias", "mgsProductCode",
        "fanzaContentId", "fanzaId", "fanzaMonoId", "fc2ppv",
    ):
        value = movie.get(key)
        if isinstance(value, str):
            items = [value]
        elif isinstance(value, (list, tuple)):
            items = [str(item) for item in value]
        else:
            items = []
        for item in items:
            text = str(item).strip()
            if text and text not in candidates:
                candidates.append(text)
    return candidates


def match_movie_number(input_number: str, movie: dict) -> bool:
    """判断作品是否与输入番号对应（精确优先，再忽略分隔符）。"""
    target = str(input_number or "").strip().upper()
    if not target:
        return False
    candidates = movie_code_candidates(movie)
    if any(c.upper() == target for c in candidates):
        return True
    key = normalize_code(target)
    return bool(key) and any(normalize_code(c) == key for c in candidates)


def find_matching_movie(input_number: str, movies: Any) -> Optional[dict]:
    """在候选列表里先全局精确匹配，再全局忽略分隔符匹配。"""
    valid = [m for m in (movies or []) if isinstance(m, dict)]
    target = str(input_number or "").strip().upper()
    if not target:
        return None
    for movie in valid:
        if any(c.upper() == target for c in movie_code_candidates(movie)):
            return movie
    key = normalize_code(target)
    if not key:
        return None
    for movie in valid:
        if any(normalize_code(c) == key for c in movie_code_candidates(movie)):
            return movie
    return None


def is_cloudflare_challenge(html: str) -> bool:
    text = str(html or "")
    return any(marker in text for marker in CLOUDFLARE_MARKERS)


def load_next_data(html: str) -> dict:
    """读取 __NEXT_DATA__，CF 挑战页给出明确错误。"""
    soup = BeautifulSoup(html or "", "html.parser")
    node = soup.find("script", id="__NEXT_DATA__")
    raw = node.string or node.get_text() if node else ""
    if not raw:
        if is_cloudflare_challenge(html):
            raise RuntimeError("avwikidb: 被 Cloudflare 挑战页拦截，请检查过盾配置")
        raise RuntimeError("avwikidb: 页面缺少 __NEXT_DATA__")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"avwikidb: __NEXT_DATA__ 解析失败: {exc}") from exc
    return data if isinstance(data, dict) else {}


def page_props(next_data: dict) -> dict:
    props = next_data.get("props")
    pp = props.get("pageProps") if isinstance(props, dict) else None
    return pp if isinstance(pp, dict) else {}


def parse_release(value: Any) -> Optional[date]:
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(value or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_runtime(value: Any) -> Optional[int]:
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        return None
    return minutes if minutes > 0 else None


def clean_text(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_names(items: Any, nested_key: str) -> list[str]:
    """从 [{"actor":{"name":..}}] 或 [{"name":..}] 取名称。"""
    names: list[str] = []
    for item in items or []:
        if isinstance(item, str):
            name = item.strip()
        elif isinstance(item, dict):
            nested = item.get(nested_key)
            name = str(nested.get("name") or "").strip() if isinstance(nested, dict) else ""
            if not name:
                name = str(item.get("name") or "").strip()
        else:
            continue
        if name and name not in names:
            names.append(name)
    return names


def _normalize_image_url(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    if raw.startswith("/mgsimg/"):
        return f"{MGS_IMAGE_HOST}{raw[len('/mgsimg'):]}"
    if not re.match(r"^https?://", raw, re.I):
        raw = urljoin(BASE_URL + "/", raw.lstrip("/"))
    return raw


def extract_image_urls(html: str, movie: dict) -> list[str]:
    """JSON-LD Movie.image → VideoObject.thumbnailUrl → MGS 字段 → og:image。"""
    soup = BeautifulSoup(html or "", "html.parser")
    raw_urls: list[Any] = []
    for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(node.string or node.get_text() or "{}")
        except json.JSONDecodeError:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if not isinstance(item, dict):
                continue
            kinds = item.get("@type")
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if "Movie" in kinds:
                image = item.get("image")
                if isinstance(image, str):
                    raw_urls.append(image)
                elif isinstance(image, (list, tuple)):
                    raw_urls.extend(image)
            elif "VideoObject" in kinds:
                thumbs = item.get("thumbnailUrl")
                if isinstance(thumbs, str):
                    raw_urls.append(thumbs)
                elif isinstance(thumbs, (list, tuple)):
                    raw_urls.extend(thumbs)
    if not raw_urls:
        raw_urls.extend([movie.get("mgsImageUrl")] + list(movie.get("mgsSampleImages") or []))
    if not raw_urls:
        og = soup.find("meta", attrs={"property": "og:image"})
        if og and og.get("content"):
            raw_urls.append(og["content"])
    out: list[str] = []
    for raw in raw_urls:
        url = _normalize_image_url(raw)
        if url and url not in out:
            out.append(url)
    return out


def parse_detail(html: str, code: str, detail_url: str) -> ScrapeResult:
    """把详情页 HTML 解析为 ScrapeResult。"""
    data = load_next_data(html)
    movie = page_props(data).get("movie")
    if not isinstance(movie, dict) or not movie:
        raise RuntimeError("avwikidb: 详情页未返回影片数据")
    title = str(movie.get("title") or movie.get("mgsTitle") or "").strip()
    if not title:
        raise RuntimeError("avwikidb: 详情页缺少标题")
    if not match_movie_number(code, movie):
        raise RuntimeError(
            f"avwikidb: 番号不一致（输入={code} 站点={movie_code_candidates(movie)}）"
        )

    actors = extract_names(movie.get("actor"), "actor")
    outline = clean_text(movie.get("summary") or movie.get("notes"))
    release = parse_release(movie.get("dateOfPublication"))
    images = extract_image_urls(html, movie)
    cover = images[0] if images else ""

    try:
        average = float(movie.get("reviewAverage")) if movie.get("reviewAverage") is not None else None
        votes = int(movie.get("reviewCount") or 0)
    except (TypeError, ValueError):
        average, votes = None, 0
    rating = average * 2 if average and 0 < average <= 5 and votes > 0 else None

    return ScrapeResult(
        code=code,
        title=title,
        source="avwikidb",
        source_url=detail_url,
        original_title=title,
        plot=outline or None,
        actors=[ActorInfo(name=n) for n in actors],
        all_actors=actors,
        directors=extract_names(movie.get("director"), "director"),
        genres=extract_names(movie.get("genre"), "genre"),
        studio=extract_names(movie.get("maker"), "maker")[0] or None,
        maker=extract_names(movie.get("label"), "label")[0] or None,
        series=extract_names(movie.get("series"), "series")[0] or None,
        release_date=release,
        duration=parse_runtime(movie.get("durationMin")),
        rating=rating,
        votes=votes or None,
        cover_url=cover or None,
        poster_url=cover or None,
        thumb_url=cover or None,
        sample_images=images[1:],
        extrafanart=images[1:],
        is_mosaic=True,
        raw_data={"source": "avwikidb", "movie": movie},
    )


@register_crawler
class AvwikidbCrawler(BaseCrawler):
    """avwikidb 爬虫（默认禁用，待过盾后启用）。"""

    name = "avwikidb"
    display_name = "AVWikiDB"
    base_url = BASE_URL
    priority = CrawlerPriority.LOWEST
    supported_types = ["jav"]
    supported_prefixes = []
    description = "AVWikiDB（__NEXT_DATA__，真实演员/厂牌/系列；当前 CF 403 默认禁用）"
    language = "ja"
    requires_proxy = True

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code:
            return None
        search_url = f"{BASE_URL}/search?q={quote(code, safe='')}"
        client = ctx.http_client if ctx and ctx.http_client is not None else None
        if client is not None:
            return await self._run(client, code, search_url)
        async with AsyncHttpClient() as own:
            return await self._run(own, code, search_url)

    async def _run(self, client, code: str, search_url: str) -> Optional[ScrapeResult]:
        search_html = await client.get_text(search_url, headers={"User-Agent": _UA})
        if is_cloudflare_challenge(search_html):
            raise RuntimeError("avwikidb: 被 Cloudflare 挑战页拦截")
        data = load_next_data(search_html)
        props = page_props(data)
        movie = props.get("movie")
        if isinstance(movie, dict) and movie:
            if not match_movie_number(code, movie):
                return None
            query_slug = str((data.get("query") or {}).get("slug") or "").strip() if isinstance(data.get("query"), dict) else ""
            slug = query_slug or movie.get("adultVideoAlias") or movie.get("mgsProductCode") or movie.get("adultVideoId") or ""
            if not slug:
                return None
            detail_url = f"{BASE_URL}/work/{quote(str(slug).strip(), safe='')}/"
            return parse_detail(search_html, code, detail_url)

        candidate = find_matching_movie(code, props.get("movies"))
        if not candidate:
            return None
        slug = candidate.get("adultVideoAlias") or candidate.get("mgsProductCode") or candidate.get("adultVideoId")
        if not slug:
            return None
        detail_url = f"{BASE_URL}/work/{quote(str(slug).strip(), safe='')}/"
        detail_html = await client.get_text(detail_url, headers={"User-Agent": _UA})
        return parse_detail(detail_html, code, detail_url)

    async def search(self, keyword: str) -> list[ScrapeResult]:
        try:
            result = await self.scrape(keyword)
        except Exception as exc:  # noqa: BLE001
            logger.warning("avwikidb 搜索失败: %s", exc)
            return []
        return [result] if result else []
