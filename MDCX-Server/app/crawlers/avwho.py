"""AVWho 爬虫（https://avwho.com）。

2026-12-01 从参考项目 ref190-miyabi（internal/metadata/providers/avwho.go）移植并实测接入。

站点特点：
- **直连详情页**：`/product/{code}`，不需要搜索；站点会自动补零跳转
  （`MIDE-980` → 302 `/product/MIDE-00980`），所以原番号直接用即可。
- 数据在 `script[type=application/ld+json]` 的 `@graph` 里，`@type == Movie` 的节点含：
  name / identifier / datePublished / image(pics.dmm.co.jp 竖版 pl.jpg) /
  actor[{name,url}] / productionCompany.name。
- 🔴 它的**演员表准确**（实测 SSIS-001 两位演员齐全且正确，而 avfan 该片标题错配），
  因此本源的主要价值是「权威演员表 + 竖版海报 + 制作商」，本身不给时长/类型/简介。
- 只支持有码 JAV：参考实现明确排除 FC2 / HEYZO 前缀（站点不收录）。
- 未知番号返回 404 页面（`ページが見つかりません`）⇒ ResourceUnavailable(not_listed)。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Optional
from urllib.parse import quote

from bs4 import BeautifulSoup

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.scraper.errors import ResourceUnavailable
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

BASE_URL = "https://avwho.com"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(s))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


@register_crawler
class AvwhoCrawler(BaseCrawler):
    """AVWho 爬虫（有码，权威演员表 + 竖版海报）。"""

    name = "avwho"
    display_name = "AVWho"
    base_url = BASE_URL
    priority = CrawlerPriority.LOW
    supported_types = ["jav"]
    supported_prefixes = []
    description = "AVWho（ld+json，权威演员表 + 竖版海报 + 制作商）"
    language = "ja"
    requires_proxy = True

    @staticmethod
    def _supports(code: str) -> bool:
        """站点不收录 FC2 / HEYZO（对齐 ref190 Supports）。"""
        c = (code or "").upper()
        return bool(c) and not c.startswith("FC2") and not c.startswith("HEYZO")

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code:
            return None
        if not self._supports(code):
            raise ResourceUnavailable("avwho:not_supported", kind="not_found")
        url = f"{BASE_URL}/product/{quote(code)}"
        client = (ctx.http_client if ctx and ctx.http_client is not None else None)
        if client is not None:
            return await self._run(client, code, url)
        async with AsyncHttpClient() as own:
            return await self._run(own, code, url)

    async def _run(self, client, code: str, url: str) -> Optional[ScrapeResult]:
        try:
            html = await client.get_text(url, headers={"User-Agent": _UA})
        except Exception as e:  # noqa: BLE001
            if "HTTP 404" in str(e):
                raise ResourceUnavailable("avwho:not_found", kind="not_found") from e
            raise
        return self._parse(code, url, html)

    def _parse(self, code: str, url: str, html: str) -> ScrapeResult:
        doc = BeautifulSoup(html, "html.parser")
        movie: dict = {}
        for sc in doc.select("script[type='application/ld+json']"):
            try:
                obj = json.loads(sc.string or "{}")
            except Exception:  # noqa: BLE001
                continue
            graph = obj.get("@graph") if isinstance(obj, dict) else None
            if isinstance(graph, list):
                for node in graph:
                    if isinstance(node, dict) and node.get("@type") == "Movie":
                        movie = node
                        break
            elif isinstance(obj, dict) and obj.get("@type") == "Movie":
                movie = obj
            if movie:
                break

        raw_title = str(movie.get("name") or "").strip()
        if not raw_title:
            # 404 页面同样没有 Movie 节点
            raise ResourceUnavailable("avwho:empty_metadata", kind="not_found")

        actors = [
            str(a.get("name")).strip()
            for a in (movie.get("actor") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        actors = list(dict.fromkeys(actors))

        title = raw_title
        m = re.match(rf"^\s*{re.escape(code)}\s*", title, re.IGNORECASE)
        if m:
            title = title[m.end():]
        for name in sorted(actors, key=len, reverse=True):
            if name and title.endswith(name):
                title = title[: -len(name)].rstrip(" 　-")
                break
        title = title.strip() or raw_title

        # image 可能是字符串或 [{"url": ...}]
        img = movie.get("image")
        cover = ""
        if isinstance(img, str):
            cover = img
        elif isinstance(img, list) and img:
            first = img[0]
            cover = first.get("url") if isinstance(first, dict) else str(first)
        elif isinstance(img, dict):
            cover = str(img.get("url") or "")
        cover = cover or ""

        # 剧照：页面里的 pics.dmm.co.jp/...jp-N.jpg
        samples: list[str] = []
        for mm in re.finditer(r"https?://pics\.dmm\.co\.jp/[^\s\"'<>]+?jp-\d+\.jpg", html):
            u = mm.group(0)
            if u not in samples:
                samples.append(u)
        samples = samples[:10]

        company = (movie.get("productionCompany") or {})
        maker = str(company.get("name") or "").strip() or None

        return ScrapeResult(
            code=code,
            title=title,
            source="avwho",
            source_url=url,
            original_title=title,
            maker=maker,
            studio=maker,
            release_date=_parse_date(movie.get("datePublished")),
            actors=[ActorInfo(name=n) for n in actors],
            all_actors=actors,
            cover_url=cover or None,
            poster_url=cover or None,   # pl.jpg 是竖版海报
            thumb_url=cover or None,
            sample_images=samples,
            raw_data={
                "source": "avwho",
                "code": code,
                "identifier": movie.get("identifier"),
                "actor_urls": [a.get("url") for a in (movie.get("actor") or []) if isinstance(a, dict)],
            },
        )

    async def search(self, keyword: str) -> list[ScrapeResult]:
        try:
            r = await self.scrape(keyword)
        except ResourceUnavailable:
            return []
        return [r] if r else []
