"""JavArchive 爬虫（https://javarchive.com）。

2026-12-01 从参考项目 ref43-Hazard804-mdcx 移植并实测接入（该源此前我们只能拿到
200 但解析不出结果，本实现补上了站点特有的三条规则）。

站点特点（实测 MIDE-980 / SSIS-001 / ABP-998）：
- 搜索 `/search?q={code}` **是模糊匹配**（SSIS-001 会返回上千条近似结果），
  必须自行做番号精确校验：卡片 `<h3><a>CODE 标题…</a></h3>` 首个 token 归一化后比对。
- 同一番号常有多篇（不同清晰度/字幕/降码/泄漏版本）；英文版标题含 ENGSUB / English Sub，
  自动搜索时跳过（参考实现在 appoint_url 明确指定时才解析）。
- 详情页信息块**没有独立容器**：是 `.news` 里的 tab 分隔裸文本行
  （`発売日\t2021-10-19` / `収録時間\t180 分` / `メーカー\t…`），按白名单取值。
- 封面 `.Recipepod img[itemprop=image]`（ps.jpg），竖图 `.fisrst_sc img`（pl.jpg），
  剧照 `#lightgallery li[data-src]`。
- 站点**不提供简介**；详情页的 ratingValue 实际是点赞数，一律不采信。
"""
from __future__ import annotations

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

BASE_URL = "https://javarchive.com"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 英文/英字版标题特征：自动搜索直接跳过（参考 ref43 javarchive 的行为）
_ENGSUB_MARKS = ("engsub", "english sub", "english-sub", "英字幕")

# 信息块字段白名单（站点混用多套模板：日文制表符 / 中文冒号 / FC2 模板）
_FIELD_ALIASES = {
    "release_date": ("発売日", "發片日期", "发行日期", "發行日期", "配信開始日"),
    "duration": ("収録時間", "収录时间", "时长", "片長"),
    "director": ("監督", "监督", "导演", "導演"),
    "maker": ("メーカー", "メーカ", "メーカー名", "制作", "製作", "片商", "发行商", "發行商"),
    "label": ("レーベル", "レーベル名", "厂牌", "廠牌", "標籤"),
    "series": ("シリーズ", "系列"),
    "actor": ("出演者", "出演女優", "出演女优", "演员", "演員", "女优", "女優"),
    "genre": ("ジャンル", "ジャンル名", "类型", "類型", "分类", "分類", "標籤", "标签"),
}


def _norm_code(s: str) -> str:
    """番号归一化：只留字母数字并大写（MIDE-980 / mide980 / MIDE 980 视为同号）。"""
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


def _minutes(txt: str) -> Optional[int]:
    m = re.search(r"(\d+)", txt or "")
    return int(m.group(1)) if m else None


def _split_multi(txt: str) -> list[str]:
    """出演者/类型字段可能用 、,，/ 空格 分隔，也可能多个同名链接。"""
    parts = [p.strip() for p in re.split(r"[、,，/|]", txt or "") if p.strip()]
    return list(dict.fromkeys(parts))


@register_crawler
class JavArchiveCrawler(BaseCrawler):
    """JavArchive 爬虫（有码/无码/FC2 混合库，补封面/剧照/厂牌/导演）。"""

    name = "javarchive"
    display_name = "JavArchive"
    base_url = BASE_URL
    priority = CrawlerPriority.LOW
    supported_types = ["jav"]
    supported_prefixes = []
    description = "JavArchive 片库（模糊搜索需精确校验，含泄漏/无码版本，补剧照与厂牌）"
    language = "ja"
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

    async def _run(self, client, code: str) -> Optional[ScrapeResult]:
        detail_url = await self._find_detail_url(client, code)
        if not detail_url:
            raise ResourceUnavailable("javarchive:not_listed", kind="not_found")
        return await self._parse_detail(client, code, detail_url)

    async def _get(self, client, url: str) -> str:
        """取 HTML：404 视为不收录（确定性），其余异常原样抛出（可重试）。"""
        try:
            return await client.get_text(url, headers={"User-Agent": _UA})
        except Exception as e:  # noqa: BLE001
            if "HTTP 404" in str(e):
                raise ResourceUnavailable("javarchive:not_found", kind="not_found") from e
            raise

    async def _find_detail_url(self, client, code: str) -> Optional[str]:
        """搜索并做番号精确校验，返回详情页 URL；多版本时优先非英字版。"""
        html = await self._get(client, f"{BASE_URL}/search?q={quote(code)}")
        doc = BeautifulSoup(html, "html.parser")
        target = _norm_code(code)
        hits: list[tuple[bool, str]] = []
        for li in doc.select("li"):
            a = li.select_one("h3 a[href$='-pn.html']")
            if a is None:
                continue
            text = a.get_text(" ", strip=True)
            if not text:
                continue
            head = _norm_code(text.split(" ")[0])
            if head != target:
                continue
            href = a.get("href") or ""
            if not href:
                continue
            is_eng = any(m in text.lower() for m in _ENGSUB_MARKS)
            hits.append((is_eng, "https://javarchive.com" + href))
        if not hits:
            return None
        # 非英字版优先；同为非英字版时取搜索排序更靠前的那篇
        hits.sort(key=lambda x: x[0])
        return hits[0][1]

    async def _parse_detail(self, client, code: str, url: str) -> ScrapeResult:
        html = await self._get(client, url)
        doc = BeautifulSoup(html, "html.parser")

        title_el = doc.select_one(".first_des")
        raw_title = title_el.get_text(" ", strip=True) if title_el else ""
        if not raw_title:
            raise ResourceUnavailable("javarchive:empty_metadata", kind="not_found")

        # 信息块：.news 内 tab 分隔行 → 白名单字段
        fields: dict[str, str] = {}
        news = doc.select_one(".news")
        if news is not None:
            for line in news.get_text("\n", strip=True).splitlines():
                if "\t" not in line:
                    continue
                k, _, v = line.partition("\t")
                k, v = k.strip(), v.strip()
                if not k or not v:
                    continue
                for key, aliases in _FIELD_ALIASES.items():
                    if k in aliases and key not in fields:
                        fields[key] = v
                        break

        actors = _split_multi(fields.get("actor", ""))
        genres = _split_multi(fields.get("genre", ""))

        # 标题去掉开头的番号；再剥掉被站点拼在末尾的演员名
        title = raw_title
        m = re.match(rf"^\s*{re.escape(code)}\s*", title, re.IGNORECASE)
        if m:
            title = title[m.end():]
        elif title.upper().startswith(code.upper()):
            title = title[len(code):]
        for name in sorted(actors, key=len, reverse=True):
            if name and title.endswith(name):
                title = title[: -len(name)].rstrip(" 　-")
                break
        title = title.strip() or raw_title

        cover_el = doc.select_one(".Recipepod img[itemprop='image']")
        poster_el = doc.select_one(".fisrst_sc img")
        cover = (cover_el.get("src") if cover_el else "") or ""
        poster = (poster_el.get("src") if poster_el else "") or ""

        samples: list[str] = []
        for li in doc.select("#lightgallery li[data-src]"):
            src = (li.get("data-src") or "").strip()
            if src and src not in samples:
                samples.append(src)

        return ScrapeResult(
            code=code,
            title=title,
            source="javarchive",
            source_url=url,
            original_title=title,
            studio=fields.get("maker"),
            maker=fields.get("maker"),
            label=fields.get("label"),
            series=fields.get("series"),
            release_date=_parse_date(fields.get("release_date")),
            duration=_minutes(fields.get("duration", "")),
            directors=[fields["director"]] if fields.get("director") else [],
            genres=genres,
            tags=genres,
            actors=[ActorInfo(name=n) for n in actors],
            all_actors=actors,
            cover_url=cover or None,
            thumb_url=cover or None,
            poster_url=poster or None,
            sample_images=samples,
            raw_data={"source": "javarchive", "code": code, "detail_url": url},
        )

    async def search(self, keyword: str) -> list[ScrapeResult]:
        try:
            r = await self.scrape(keyword)
        except ResourceUnavailable:
            return []
        return [r] if r else []
