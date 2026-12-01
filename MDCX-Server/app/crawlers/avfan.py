"""AVFan 爬虫（https://avfan.com）。

2026-12-01 从参考项目 ref43-Hazard804-mdcx 移植并实测接入（MIDE-980 全字段命中）。

站点特点：
- 固定简体中文站 `/zh-CN`，详情页字段标签才稳定。
- 搜索 `/zh-CN/search?q={code}`：卡片 `<a title="[MIDE-980] 标题…">` → `/zh-CN/movies/{id}`，
  番号在 title 属性的 `[番号]` 里，用它做精确校验。
- 详情页有两套数据：
  - `script[type=application/ld+json]` 的 VideoObject：name / description(简介) /
    duration(PT184M) / thumbnailUrl / contentUrl(预告片)；
  - `dl.movie-info`：番号 / 发行日期 / 片长 / 制作商 / 发行商 / 导演 / 演员 / 标签。
- **匿名只能访问有码内容**：FC2 / 无码详情会 302 到 `/zh-CN/sign_in`，
  这种情况按「本链路不覆盖」处理（ResourceUnavailable），不当作源故障。
- 站点只有横版封面（c1.avfan.com），无竖版海报。
- 🔴 数据质量坑（2026-12-01 实测）：站内条目存在**标题与演员错配**——`SSIS-001` 的
  title 是「交わる体液…香水じゅん」而演员字段是「葵つかさ, 乙白さやか」（后者才是真
  SSIS-001）。因此本源只当**最低优先级补位**：merger 里 title/plot 给很低的权重，
  绝不允许覆盖 javdb/javbus 等主源；主要价值是封面、剧照、预告片、结构化的厂牌/导演。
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

BASE_URL = "https://avfan.com"
LANG_PREFIX = "/zh-CN"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 中文标签 → 内部字段（站点固定简体中文，标签稳定）
_LABEL_MAP = {
    "番号": "code",
    "发行日期": "release_date",
    "片长": "duration",
    "制作商": "maker",
    "发行商": "label",
    "导演": "director",
    "演员": "actors",
    "标签": "genres",
    "类型": "genres",
    "系列": "series",
}


def _norm_code(s: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", (s or "").upper())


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


def _parse_iso_duration(s: str) -> Optional[int]:
    """ISO8601 时长（PT184M / PT1H24M / PT3720S）→ 分钟。"""
    if not s:
        return None
    m = re.match(r"^P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", str(s).strip().upper())
    if not m:
        return None
    h, mi, sec = (int(x) if x else 0 for x in m.groups())
    total = h * 60 + mi + (1 if sec >= 30 else 0)
    return total or None


def _minutes(txt: str) -> Optional[int]:
    m = re.search(r"(\d+)", txt or "")
    return int(m.group(1)) if m else None


def _split_multi(txt: str) -> list[str]:
    """出演者/标签字段：站点用「空格 + 顿号/逗号」分隔（如 `葵つかさ , 乙白さやか`）。"""
    parts = [p.strip() for p in re.split(r"[\s、,，/|]+", txt or "") if p.strip()]
    return list(dict.fromkeys(parts))


@register_crawler
class AvfanCrawler(BaseCrawler):
    """AVFan 爬虫（有码，含中文简介与完整结构化字段）。"""

    name = "avfan"
    display_name = "AVFan"
    base_url = BASE_URL
    priority = CrawlerPriority.LOW
    supported_types = ["jav"]
    supported_prefixes = []
    description = "AVFan 中文站（有码，含中文简介/标签/导演/演员）"
    language = "zh"
    requires_proxy = True

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code:
            return None
        client = (ctx.http_client if ctx and ctx.http_client is not None else None)
        if client is not None:
            return await self._run(client, code)
        async with AsyncHttpClient() as own:
            return await self._run(own, code)

    async def _get(self, client, url: str) -> str:
        try:
            return await client.get_text(url, headers={"User-Agent": _UA})
        except Exception as e:  # noqa: BLE001
            if "HTTP 404" in str(e):
                raise ResourceUnavailable("avfan:not_found", kind="not_found") from e
            raise

    async def _run(self, client, code: str) -> Optional[ScrapeResult]:
        html = await self._get(client, f"{BASE_URL}{LANG_PREFIX}/search?q={quote(code)}")
        detail = self._find_detail_url(html, code)
        if not detail:
            raise ResourceUnavailable("avfan:not_listed", kind="not_found")
        page = await self._get(client, detail)
        return self._parse(code, detail, page)

    @staticmethod
    def _find_detail_url(html: str, code: str) -> Optional[str]:
        doc = BeautifulSoup(html, "html.parser")
        target = _norm_code(code)
        for a in doc.select(f"a[href*='{LANG_PREFIX}/movies/']"):
            title = (a.get("title") or "").strip()
            m = re.match(r"^\[([^\]]+)\]", title)
            cand = _norm_code(m.group(1)) if m else ""
            if not cand:
                # 退一步：用封面图 alt 的首段
                img = a.select_one("img")
                alt = (img.get("alt") if img else "") or ""
                cand = _norm_code(alt.split(" ")[0]) if alt else ""
            if cand and cand == target:
                href = a.get("href") or ""
                if href:
                    return href if href.startswith("http") else BASE_URL + href
        return None

    def _parse(self, code: str, url: str, html: str) -> ScrapeResult:
        doc = BeautifulSoup(html, "html.parser")
        dl = doc.select_one("dl.movie-info")
        if dl is None:
            # 无码/FC2 会被 302 到登录页，页面结构完全不同 ⇒ 本链路不覆盖
            raise ResourceUnavailable("avfan:not_supported", kind="not_found")

        fields: dict[str, str] = {}
        for dt in dl.select("dt"):
            key = _LABEL_MAP.get(dt.get_text(strip=True))
            dd = dt.find_next_sibling("dd")
            if key and dd is not None:
                fields[key] = dd.get_text(" ", strip=True)

        ld: dict = {}
        for sc in doc.select("script[type='application/ld+json']"):
            try:
                obj = json.loads(sc.string or "{}")
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict) and obj.get("@type") in ("VideoObject", "Movie"):
                ld = obj
                break

        raw_title = str(ld.get("name") or "").strip()
        if not raw_title:
            h1 = doc.select_one("h1")
            raw_title = h1.get_text(" ", strip=True) if h1 else ""
        if not raw_title:
            raise ResourceUnavailable("avfan:empty_metadata", kind="not_found")

        actors = _split_multi(fields.get("actors", ""))
        genres = _split_multi(fields.get("genres", ""))

        title = raw_title
        m = re.match(rf"^\s*{re.escape(code)}\s*", title, re.IGNORECASE)
        if m:
            title = title[m.end():]
        for name in sorted(actors, key=len, reverse=True):
            if name and title.endswith(name):
                title = title[: -len(name)].rstrip(" 　-")
                break
        title = title.strip() or raw_title

        duration = _parse_iso_duration(str(ld.get("duration") or "")) or _minutes(fields.get("duration", ""))
        cover = str(ld.get("thumbnailUrl") or "") or None
        trailer = str(ld.get("contentUrl") or "") or None

        return ScrapeResult(
            code=code,
            title=title,
            source="avfan",
            source_url=url,
            original_title=title,
            studio=fields.get("maker"),
            maker=fields.get("maker"),
            label=fields.get("label"),
            series=fields.get("series"),
            release_date=_parse_date(fields.get("release_date") or ld.get("uploadDate")),
            duration=duration,
            plot=str(ld.get("description") or "") or None,
            directors=[fields["director"]] if fields.get("director") else [],
            genres=genres,
            tags=genres,
            actors=[ActorInfo(name=n) for n in actors],
            all_actors=actors,
            cover_url=cover,
            thumb_url=cover,
            trailer_url=trailer,
            raw_data={"source": "avfan", "code": code, "detail_url": url},
        )

    async def search(self, keyword: str) -> list[ScrapeResult]:
        try:
            r = await self.scrape(keyword)
        except ResourceUnavailable:
            return []
        return [r] if r else []
