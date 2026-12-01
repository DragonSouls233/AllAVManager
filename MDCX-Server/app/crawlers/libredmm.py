"""LibreDMM 开放 API 爬虫（https://www.libredmm.com/api/v1/movies/{code}）。

2026-12-01 从参考项目 ref141-javinizer-go 发现并实测接入：
- 该站提供公开 JSON API，**无需 Cookie / Token**，实测 MIDE-980 / SSIS-001 / ABP-998
  全部 HTTP 200 返回完整日文标题/演员/厂牌/标签/导演/评分/封面/预览图。
- 字段极全（DMM 官方数据镜像），可作为 JAV 有码的高质量补充源。
- 只处理有码 JAV 番号（libredmm 收录 DMM 作品），不碰无码/FC2/PH。

来源: javinizer/javinizer-go ref141 internal/scraper/libredmm/libredmm.go
  - buildMovieAPIURL: {base}/api/v1/movies/{code}
失效信号: HTTP 非 200 / 响应缺 movie 字段 / 持续超时
"""
from __future__ import annotations

import logging
from datetime import date
from typing import Optional

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.scraper.errors import ResourceUnavailable
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

API_BASE = "https://www.libredmm.com/api/v1"

LIBREDMM_META = {
    "source_repo": "javinizer/javinizer-go (ref141)",
    "source_file": "internal/scraper/libredmm/libredmm.go",
    "api_base": API_BASE,
    "auth": "无（公开 API，免 Cookie）",
    "deprecated_after": None,
}


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return date(*map(int, str(s).strip().replace("/", "-").replace(".", "-").split("-")[:3]))
        except (ValueError, TypeError):
            continue
    return None


@register_crawler
class LibreDmmCrawler(BaseCrawler):
    """LibreDMM 公开 API 爬虫（JAV 有码，字段齐全）。"""

    name = "libredmm"
    display_name = "LibreDMM (DMM 镜像)"
    base_url = "https://www.libredmm.com"
    priority = CrawlerPriority.NORMAL
    supported_types = ["jav"]
    supported_prefixes = []
    description = "LibreDMM 开放 JSON API（DMM 作品镜像，字段齐全，免登录）"
    language = "ja"
    requires_proxy = True

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code:
            return None
        url = f"{API_BASE}/movies/{code}"
        client = (ctx.http_client if ctx and ctx.http_client is not None else None)
        try:
            async def _fetch(c):
                return await c.get_text(url, headers={"Accept": "application/json"})

            if client is not None:
                text = await _fetch(client)
            else:
                async with AsyncHttpClient() as own:
                    text = await _fetch(own)
            import json
            data = json.loads(text)
        except ResourceUnavailable:
            raise
        except Exception as e:
            # 404 / 反爬 / 网络错误统一当源不可用（不喂熔断，同 PH 口径）
            logger.debug("LibreDMM %s 请求失败: %s", code, e)
            raise ResourceUnavailable("libredmm:unavailable", kind="not_found")

        movie = data.get("movie") if isinstance(data, dict) else None
        if not movie or not movie.get("title"):
            # 源站明确应答但无该番号数据 ⇒ 不喂熔断（同 PH empty_metadata 口径）
            raise ResourceUnavailable("libredmm:not_found", kind="not_found")

        cover = movie.get("cover") or {}
        sample_images = movie.get("sample_images") or []
        review = movie.get("review") or {}
        try:
            rating = float(review.get("average")) if review.get("average") else None
            votes = int(review.get("count")) if review.get("count") else None
        except (ValueError, TypeError):
            rating, votes = None, None

        def names(key: str) -> list[str]:
            return [str(x.get("name")) for x in (movie.get(key) or []) if isinstance(x, dict) and x.get("name")]

        actors = [ActorInfo(name=n) for n in names("actresses")]

        return ScrapeResult(
            code=code,
            title=str(movie.get("title") or ""),
            source="libredmm",
            source_url=f"https://www.libredmm.com/movies/{code}",
            original_title=str(movie.get("title") or ""),
            studio=names("makers")[0] if names("makers") else None,
            maker=names("makers")[0] if names("makers") else None,
            label=names("labels")[0] if names("labels") else None,
            series=names("series")[0] if names("series") else None,
            release_date=_parse_date(movie.get("release_date")),
            duration=int(movie.get("runtime_minutes")) if movie.get("runtime_minutes") else None,
            plot=str(movie.get("description") or "") or None,
            genres=names("genres"),
            tags=names("labels"),
            actors=actors,
            all_actors=[a.name for a in actors],
            directors=names("directors"),
            rating=rating,
            votes=votes,
            cover_url=str(cover.get("url") or "") or None,
            poster_url=str(cover.get("url") or "") or None,
            thumb_url=str(cover.get("thumb_url") or "") or None,
            sample_images=[str(u) for u in sample_images if u],
            raw_data={"source": "libredmm", "code": code, "work_anchor": movie.get("work_anchor")},
        )

    async def search(self, keyword: str) -> list[ScrapeResult]:
        # 精确番号 API；搜索用同端点（libredmm 也接受 pseudo_code）
        r = await self.scrape(keyword)
        return [r] if r else []
