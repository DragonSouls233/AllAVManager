"""javtxt 中文元数据补充源（https://javtxt.com）。

2026-12-01 从 GitHub 搜索 JavDB App API 新项目时发现的免登录中文源：
- amufeng/javdb-api 项目用 javtxt 补 JavDB 官方 API 不返回的中文标题/简介，
  解析规则源自 ssmengyan/MoviePilot-Plugins-AV（AVHelper）。
- 本站免登录、免 Cookie/Token；实测 SSIS-001 / MIDE-980 番号全命中，
  返回中文标题、日文原题、中文剧情简介、片商、导演、厂牌、类别、发行日。
- 核心价值：JavDB 匿名 App API 2026-11 起全要登录，中文标题/简介拿不到；
  javtxt 作为**中文补充源**填这个缺口，不碰 JavDB 登录红线。

只处理有码 JAV 番号（javtxt 收录 DMM 作品），不碰无码/FC2/PH。
在 merger 中属中文源通道：title=中文、original_title=日文、plot=中文简介；

来源: github.com/amufeng/javdb-api（GPL-3.0）→ /javtxt 端点思路
      github.com/ssmengyan/MoviePilot-Plugins-AV（GPL-3.0）→ 解析规则
失效信号: HTTP 非 200 / 搜索页无精确番号结果 / 持续超时
"""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Optional

from bs4 import BeautifulSoup

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.scraper.errors import ResourceUnavailable
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

BASE_URL = "https://javtxt.com"
JAVTXT_META = {
    "source_repo": "amufeng/javdb-api + ssmengyan/MoviePilot-Plugins-AV",
    "site": BASE_URL,
    "auth": "无（免登录）",
    "role": "中文标题/简介补充源（JavDB 匿名失效后的缺口）",
    "deprecated_after": None,
}

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
# 番号形态（有码主流：ABC-123 / ABC123 / 123ABC-123 等）
_CODE_RE = re.compile(r"^[0-9A-Z]{3,8}-?[0-9]{2,5}$", re.I)


def _norm_code(s: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", (s or "").upper())


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    m = re.search(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})", s)
    if m:
        try:
            return date(*map(int, m.groups()))
        except ValueError:
            return None
    return None


@register_crawler
class JavTxtCrawler(BaseCrawler):
    """javtxt 中文元数据爬虫（JAV 有码，免登录）。"""

    name = "javtxt"
    display_name = "javtxt (中文补充)"
    base_url = BASE_URL
    priority = CrawlerPriority.LOW
    supported_types = ["jav"]
    supported_prefixes = []
    description = "javtxt 中文标题/简介补充源（免登录，JavDB 匿名失效后的中文缺口）"
    language = "zh"
    requires_proxy = True

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code or not _CODE_RE.match(code):
            raise ResourceUnavailable("javtxt:bad_code", kind="not_listed")

        client = (ctx.http_client if ctx and ctx.http_client is not None else None)
        headers = {"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"}

        async def _get(path: str, params: dict | None = None) -> str:
            url = BASE_URL + path
            if params:
                from urllib.parse import urlencode
                url += "?" + urlencode(params)
            if client is not None:
                return await client.get_text(url, headers=headers)
            async with AsyncHttpClient() as own:
                return await own.get_text(url, headers=headers)

        try:
            search_html = await _get("/search", {"q": code})
        except ResourceUnavailable:
            raise
        except Exception as e:
            logger.debug("javtxt %s 搜索请求失败: %s", code, e)
            raise ResourceUnavailable("javtxt:search_unavailable", kind="not_found")

        # 搜索页找 /v/<id> 链接，并用页面文本做精确番号校验
        soup = BeautifulSoup(search_html, "html.parser")
        want = _norm_code(code)
        detail_path = None
        for a in soup.select('a[href^="/v/"]'):
            href = a.get("href", "")
            text = a.get_text(" ", strip=True)
            # 卡片文本通常含番号（SSIS-001 ...）
            if _norm_code(text.split()[0] if text else "") == want or want in _norm_code(text):
                detail_path = href
                break
        if not detail_path:
            # 用 URL 兜底（首个 /v/ 结果）
            first = soup.select_one('a[href^="/v/"]')
            detail_path = first.get("href") if first else None
        if not detail_path:
            raise ResourceUnavailable("javtxt:not_found", kind="not_listed")

        try:
            detail_html = await _get(detail_path)
        except ResourceUnavailable:
            raise
        except Exception as e:
            logger.debug("javtxt %s 详情请求失败: %s", code, e)
            raise ResourceUnavailable("javtxt:detail_unavailable", kind="not_found")

        doc = BeautifulSoup(detail_html, "html.parser")
        h1 = doc.select_one("h1.text-jp")
        h2 = doc.select_one("h2.text-zh")
        if not h1 and not h2:
            raise ResourceUnavailable("javtxt:empty_detail", kind="not_found")

        jp_title = h1.get_text(" ", strip=True) if h1 else None
        zh_title = h2.get_text(" ", strip=True) if h2 else None

        # 中文简介：div.text-zh 里的大段文本（排除等于 h2 中文标题的短文本）
        zh_plot = None
        for el in doc.select(".text-zh"):
            t = el.get_text(" ", strip=True)
            if len(t) >= 30 and t != zh_title:
                zh_plot = t
                break

        # dt/dd 结构：dd 是字段名、dt 是值（页面把 label 放 dd、value 放 dt）
        fields: dict[str, str] = {}
        for dd in doc.select("dd"):
            label = dd.get_text(" ", strip=True)
            dt = dd.find_next_sibling("dt")
            if dt and label:
                fields[label] = dt.get_text(" ", strip=True)

        def pick(*keys: str) -> Optional[str]:
            for k in keys:
                for label, v in fields.items():
                    if k in label:
                        return v or None
            return None

        release = _parse_date(pick("发行"))
        maker = pick("片商")
        director = pick("导演") or None
        label_name = pick("厂牌") or None
        category_raw = pick("类别") or ""

        # 演员：第一个 dt（"出演女优" dd 的下一个 dt），日文名，空格分隔
        actor_names: list[str] = []
        for dd in doc.select("dd"):
            if "出演女优" in dd.get_text(" ", strip=True):
                dt = dd.find_next_sibling("dt")
                if dt:
                    actor_names = [x.strip() for x in re.split(r"[\s、,，]+", dt.get_text(" ", strip=True)) if x.strip()]
                break

        actors = [ActorInfo(name=n) for n in actor_names]
        return ScrapeResult(
            code=code,
            title=zh_title or jp_title or "",
            source="javtxt",
            source_url=BASE_URL + detail_path,
            original_title=jp_title,
            studio=maker,
            maker=maker,
            label=label_name,
            directors=[director] if director else [],
            release_date=release,
            plot=zh_plot,
            genres=[g.strip() for g in re.split(r"[\s、,，]+", category_raw) if g.strip()][:10],
            actors=actors,
            all_actors=[a.name for a in actors],
            raw_data={"source": "javtxt", "detail_path": detail_path},
        )

    async def search(self, keyword: str) -> list[ScrapeResult]:
        try:
            r = await self.scrape(keyword)
        except ResourceUnavailable:
            return []
        return [r] if r else []
