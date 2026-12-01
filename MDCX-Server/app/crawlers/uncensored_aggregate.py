"""
无码聚合爬虫 — 一站覆盖所有无码站点。

动态检测番号前缀并路由到对应的无码数据源。
支持站点：
- AVSTAR (avstar.me) — 多无码源聚合
- AVSOX — 通用无码元数据
- JavDB (无码版) — 通过番号检测自动路由

数据流：
  code → is_uncensored → 匹配前缀 → 路由到对应刮削器 → 合并结果
"""

import re
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.services.uncensored_utils import is_uncensored_code
from app.utils.http_client import AsyncHttpClient
from app.utils.logger import get_logger
from app.utils.release_date import parse_release_date

logger = get_logger(__name__)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 无码前缀 → 站点适配器映射
_UNCENSORED_ADAPTERS: dict[str, str] = {
    "HEYZO": "https://www.heyzo.com",
    "TOKYO-HOT": "https://my.tokyo-hot.com",
    "1PONDO": "https://www.10musume.com",
    "CARIBBEANCOM": "https://www.caribbeancom.com",
    "10MUSUME": "https://www.10musume.com",
    "PACOPACOMAMA": "https://www.pacopacomama.com",
    "MKD": "https://www.mkd-ko.com",
    "MGR": "https://www.mgstage.com",
    "DQ": "https://www.dogma.co.jp",
    "LAF": "https://www.laf.jp",
    "IK": "https://www.ideal-av.com",
    "SMD": "https://www.smd-av.com",
    "T28": "https://www.t28-tokyo.com",
    "TH101": "https://www.101tokyo.com",
    "XCITY": "https://www.xcity.jp",
    "GACHI": "https://www.gachinet.com",
    "KIN8TENGOKU": "https://www.kin8tengoku.com",
    "MKY": "https://www.mky.tv",
}

# JavDB 无码搜索基址
_JAVDB_SEARCH = "https://javdb.com/search"


@register_crawler
class UncensoredAggregateCrawler(BaseCrawler):
    """无码聚合爬虫 — 自动路由到对应站点。"""

    name = "uncensored_aggregate"
    display_name = "无码聚合"
    base_url = ""

    priority = CrawlerPriority.NORMAL
    supported_types = ["jav_uncensored"]
    description = "无码聚合爬虫（自动站点路由）"
    language = "ja"
    requires_proxy = True

    async def scrape(self, code: str) -> Optional[ScrapeResult]:
        """刮削无码番号，自动路由到对应站点。

        修复:JAVDB 改为首选(匿名 App API 最稳定),AVSOX/站点直连作备用。
        原顺序 AVSOX→前缀→JAVDB,前两步几乎必死导致大量超时。
        """
        uncensored = is_uncensored_code(code)
        prefix = uncensored.prefix.upper() if uncensored else ""

        # 1. 🔑 JAVDB 匿名 App API 首选(免登录、免代理、绕 Cloudflare)
        result = await self._scrape_javdb_generic(code)
        if result:
            return result

        # 2. AVSOX 搜索(备用,站点可能已挂)
        result = await self._scrape_avsox(code)
        if result:
            return result

        # 3. 按前缀路由到专用站点(最后尝试)
        if prefix:
            adapter_url = _UNCENSORED_ADAPTERS.get(prefix)
            if adapter_url:
                result = await self._scrape_prefix(code, prefix, adapter_url)
                if result:
                    return result

        return None

    async def _scrape_avsox(self, code: str) -> Optional[ScrapeResult]:
        """通过 AVSOX 搜索无码元数据。"""
        async with AsyncHttpClient(timeout=30, proxy=self._proxy) as client:
            try:
                search_url = f"https://www.avsox.click/cn/search/{code}"
                html = await client.get_text(search_url, headers={"User-Agent": _USER_AGENT})
                if not html:
                    return None

                soup = BeautifulSoup(html, "html.parser")
                detail_link = soup.select_one("a.movie-box")
                if not detail_link or not detail_link.get("href"):
                    return None

                detail_url = detail_link["href"]
                if not detail_url.startswith("http"):
                    detail_url = f"https://www.avsox.click{detail_url}"

                detail_html = await client.get_text(detail_url, headers={"User-Agent": _USER_AGENT})
                if not detail_html:
                    return None

                return self._parse_avsox_detail(detail_html, code, detail_url)
            except Exception as e:
                logger.debug("avsox scrape failed for %s: %s", code, e)
        return None

    def _parse_avsox_detail(self, html: str, code: str, detail_url: str = "") -> Optional[ScrapeResult]:
        """解析 AVSOX 详情页。"""
        soup = BeautifulSoup(html, "html.parser")
        result = ScrapeResult(code=code.upper(), title=code.upper(), source="avsox", source_url=detail_url)
        result.code = code.upper()
        result.source_url = detail_url

        title_el = soup.select_one("h3, .movie-title, title")
        result.title = title_el.text.strip() if title_el else code

        cover_el = soup.select_one("a.bigImage img, .bigImage img, img.video-cover")
        if cover_el:
            result.cover_url = cover_el.get("src") or cover_el.get("href", "")
            if result.cover_url.startswith("//"):
                result.cover_url = "https:" + result.cover_url
            elif result.cover_url.startswith("/"):
                result.cover_url = f"https://www.avsox.click{result.cover_url}"

        # 演员
        actors_section = soup.find(text=re.compile(r"出演|演員|演員"))
        if actors_section:
            parent = actors_section.parent or actors_section.find_parent()
            if parent:
                actor_links = parent.select("a[href*='actor'], a[href*='star'], a[href*='actress']")
                result.actors = [ActorInfo(name=a.text.strip()) for a in actor_links if a.text.strip()]

        # 标签
        tag_section = soup.find(text=re.compile(r"類別|类别|Tags|Genre"))
        if tag_section:
            parent = tag_section.parent or tag_section.find_parent()
            if parent:
                result.genres = [a.text.strip() for a in parent.select("a") if a.text.strip()]

        # 发行日期
        date_section = soup.find(text=re.compile(r"發行|发行|發售|Date"))
        if date_section:
            parent = date_section.parent or date_section.find_parent()
            if parent:
                # 🔴 契约是 Optional[date]，旧代码赋 str 会一路穿到 DB 才炸
                result.release_date = parse_release_date(parent.text)

        result.source = "avsox"
        return result

    async def _scrape_prefix(self, code: str, prefix: str, base_url: str) -> Optional[ScrapeResult]:
        """按前缀路由到专用站点。

        🔴 2026-10-04 修复：原 `search_urls` 把**搜索页排在第一个**
        （`{base_url}/search/{code}`），而循环里的成功判定只有
        `html 非空 and "404" not in html and len(html) > 500`
        —— 搜索结果页完全满足这三个条件（内容还很长）⇒
        **永远命中第一个 URL 就 return，真正的详情页 URL 根本访问不到**。
        后果是拿到搜索页的 h1（通常是「搜索结果」或站点名）当标题、
        把列表页的 og:image 当封面 ⇒ 产出一条字段全错的条目，且是静默的。

        修法：把搜索页从「当作详情页」的候选里去掉，改成**两阶段**——
        先按详情页 URL 规律取；都取不到时，才用搜索页，并在解析前
        显式校验「页面确实含目标番号」，否则视为未命中。
        """
        async with AsyncHttpClient(timeout=30, proxy=self._proxy) as client:
            try:
                # 阶段 1：直取详情页（这些站点的详情页 URL 是确定的）
                detail_urls = [
                    f"{base_url}/moviepages/{code}/index.html",
                    f"{base_url}/movies/{code}",
                    f"{base_url}/movie/{code}",
                    f"{base_url}/{code}",
                ]
                for url in detail_urls:
                    html = await client.get_text(url, headers={"User-Agent": _USER_AGENT})
                    if html and "404" not in html and len(html) > 500:
                        result = self._build_from_html(html, code, prefix, url)
                        if result:
                            return result

                # 阶段 2：兜底走搜索页，但**必须**校验页面里确实有目标番号，
                # 否则搜索页会被误当详情页（这正是原 bug）。
                search_url = f"{base_url}/search/{code}"
                html = await client.get_text(search_url, headers={"User-Agent": _USER_AGENT})
                if html and "404" not in html and len(html) > 500 and code.upper() in html.upper():
                    result = self._build_from_html(html, code, prefix, search_url)
                    if result:
                        return result
            except Exception as e:
                logger.debug("prefix scrape failed for %s: %s", code, e)
        return None

    def _build_from_html(self, html: str, code: str, prefix: str, url: str) -> Optional[ScrapeResult]:
        """从已抓到的 HTML 构造 ScrapeResult，实质字段缺失时返 None。"""
        soup = BeautifulSoup(html, "html.parser")
        title_el = soup.select_one("h1, title, .title")
        title = title_el.text.strip() if title_el else ""

        # 🔴 空壳防线：标题为空、或标题就是番号本身（说明只抓到了列表/搜索页）
        # ⇒ 返 None 让上层回退到下一个 URL，而不是产出「标题=番号」的假条目。
        if not title or title.upper() == code.upper():
            return None

        result = ScrapeResult(
            code=code.upper(),
            title=title,
            source=prefix.lower(),
            source_url=url,
            studio=prefix,
        )

        cover_el = soup.select_one(
            "img.cover, img.poster, img[src*='cover'], "
            "img[src*='poster'], img[src*='cap'], "
            'meta[property="og:image"]'
        )
        if cover_el:
            if cover_el.name == "meta":
                result.cover_url = cover_el.get("content", "")
            else:
                result.cover_url = cover_el.get("src", "")
            if result.cover_url.startswith("//"):
                result.cover_url = "https:" + result.cover_url
            elif result.cover_url.startswith("/"):
                result.cover_url = urljoin(url, result.cover_url)

        return result

    async def _scrape_javdb_generic(self, code: str) -> Optional[ScrapeResult]:
        """JavDB 通用搜索兜底（登录态 App API，不绑定 IP）。

        原实现走 javdb_api_client（HMAC + 登录 Token），换节点即失效；
        改为 javdb_app_client 通道，与主爬虫 javdb.py 保持一致。
        2026-12-01：服务端已封死匿名通道 ⇒ 必须带登录态（配置 crawler.javdb_app_*）。
        """
        from datetime import datetime
        from app.services.javdb_app_client import create_app_client_from_config
        client = await create_app_client_from_config(health_check=False)
        try:
            movie = await client.search_movie(code, zone="uncensored")
            if movie and movie.title:
                # App API search 仅返回基础字段；actor/genre 由 avsox 等主通道提供
                actors = []
                genres = []
                for a in (movie.raw.get("actors") or []):
                    if isinstance(a, dict) and a.get("name"):
                        avatar = a.get("thumb_url") or a.get("cover_url") or a.get("avatar_url") or ""
                        if avatar and not avatar.startswith("http"):
                            avatar = urljoin("https://cdn-ccover.jdbstatic.com/", avatar)
                        actors.append(ActorInfo(name=a["name"], avatar_url=avatar or None))
                for g in (movie.raw.get("tags") or []):
                    if isinstance(g, dict) and g.get("name"):
                        genres.append(g["name"])
                result = ScrapeResult(code=code.upper(), title=code.upper(), source="javdb_app_api")
                result.code = movie.number or code.upper()
                result.title = movie.title
                result.original_title = movie.origin_title or ""
                result.cover_url = movie.cover_url or movie.thumb_url
                result.source_url = f"https://javdb.com/v/{movie.id}" if movie.id else ""
                result.release_date = None
                if movie.release_date:
                    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
                        try:
                            result.release_date = datetime.strptime(
                                movie.release_date.strip(), fmt
                            ).date()
                            break
                        except ValueError:
                            continue
                result.duration = movie.duration or None
                result.actors = actors
                result.genres = genres
                result.source = "javdb_app_api"
                return result
        except Exception as e:
            logger.debug("javdb scrape failed for %s: %s", code, e)
        finally:
            await client.close()
        return None

    async def search(self, keyword: str) -> list[ScrapeResult]:
        """搜索无码内容。"""
        results: list[ScrapeResult] = []
        r = await self.scrape(keyword)
        if r:
            results.append(r)
        return results


@register_crawler
class HeyzoEnhancedCrawler(BaseCrawler):
    """HEYZO 专用增强爬虫。"""

    name = "heyzo_enhanced"
    display_name = "HEYZO Enhanced"
    base_url = "https://www.heyzo.com"

    priority = CrawlerPriority.NORMAL
    supported_types = ["jav_uncensored"]
    supported_prefixes = ["HEYZO"]
    description = "HEYZO 无码专用爬虫"
    language = "ja"
    requires_proxy = True

    async def scrape(self, code: str) -> Optional[ScrapeResult]:
        movie_id = code.upper().replace("HEYZO-", "").replace("HEYZO", "")
        detail_url = f"{self.base_url}/moviepages/{movie_id}/index.html"

        async with AsyncHttpClient(timeout=30, proxy=self._proxy) as client:
            try:
                html = await client.get_text(detail_url, headers={"User-Agent": _USER_AGENT})
                if not html or "404" in html:
                    return None

                from lxml import etree
                doc = etree.fromstring(html, etree.HTMLParser())

                result = ScrapeResult(code=f"HEYZO-{movie_id}", title=code, source="heyzo", source_url=detail_url)
                result.code = f"HEYZO-{movie_id}"
                result.source = "heyzo"
                result.source_url = detail_url

                title_el = doc.xpath("//h1/text() | //title/text()")
                result.title = title_el[0].strip() if title_el else code

                cover_el = doc.xpath('//img[@class="movie_image"]/@src | //img[contains(@src,"cap")]/@src')
                if cover_el:
                    result.cover_url = cover_el[0]
                    if result.cover_url.startswith("//"):
                        result.cover_url = "https:" + result.cover_url
                    elif result.cover_url.startswith("/"):
                        result.cover_url = f"https://www.heyzo.com{result.cover_url}"
                    elif not result.cover_url.startswith("http"):
                        result.cover_url = f"https://www.heyzo.com{result.cover_url}"

                actor_els = doc.xpath('//a[contains(@href,"actor")]/text() | //a[contains(@href,"star")]/text()')
                result.actors = [ActorInfo(name=a.strip()) for a in actor_els if a.strip()]

                genre_els = doc.xpath('//a[contains(@href,"genre")]/text() | //a[contains(@href,"category")]/text()')
                result.genres = [g.strip() for g in genre_els if g.strip()]

                date_els = doc.xpath('//span[@class="date"]/text() | //span[contains(@class,"release")]/text()')
                # 🔴 旧代码 `= ... if date_els else ""` 违反 Optional[date] 契约
                result.release_date = parse_release_date(date_els[0]) if date_els else None

                result.studio = "HEYZO"
                return result
            except Exception as e:
                logger.debug("heyzo scrape failed for %s: %s", code, e)
        return None

    async def search(self, keyword: str) -> list[ScrapeResult]:
        results: list[ScrapeResult] = []
        r = await self.scrape(keyword)
        if r:
            results.append(r)
        return results


@register_crawler
class OnePondoCrawler(BaseCrawler):
    """1PONDO 专用爬虫。

    🔴 2026-12-01 实测更新：1pondo.tv 官网**没有关闭**，其前端数据源
    `/dyn/phpauto/movie_details/movie_id/<id>.json` 免登录可读（实测 112312_478、
    092415_001 均 200，返回 MovieID/Title/ActressesJa/Duration/UCNAME/封面）。
    旧注释「1pondo.tv 已关闭、改走 10musume.com HTML」是误判——直连会 SSL 失败，
    但走内置 Xray 代理（1pondo.tv 已在白名单）正常。现在优先走官网 JSON（字段全、
    标题/演员/时长是真的），失败再回退原 10musume HTML 老路径。
    """

    name = "1pondo"
    display_name = "1Pondo"
    base_url = "https://www.10musume.com"
    _JSON_BASE = "https://www.1pondo.tv"
    _JSON_PATH = "/dyn/phpauto/movie_details/movie_id/{movie_id}.json"

    priority = CrawlerPriority.NORMAL
    supported_types = ["jav_uncensored"]
    supported_prefixes = ["1PONDO"]
    description = "1Pondo 无码专用爬虫（官网 JSON 优先）"
    language = "ja"
    requires_proxy = True

    async def _scrape_json(self, code: str, movie_id_under: str) -> Optional[ScrapeResult]:
        """走 1pondo.tv 官网 JSON。返回 MovieID 与请求不符/无标题即视为未命中。"""
        import json as _json
        url = self._JSON_BASE + self._JSON_PATH.format(movie_id=movie_id_under)
        async with AsyncHttpClient(timeout=30, proxy=self._proxy) as client:
            raw = await client.get_json(
                url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"}, purpose="api"
            )
        if not isinstance(raw, dict):
            return None
        # 官网答的是同一天发行的另一部片时，MovieID 对不上 ⇒ 一个字都不能用
        if str(raw.get("MovieID") or "").strip() != movie_id_under:
            return None
        title = str(raw.get("Title") or "").strip()
        if not title:
            return None

        result = ScrapeResult(
            code=f"1PONDO-{movie_id_under}", title=title, source="1pondo",
            source_url=f"{self._JSON_BASE}/movies/{movie_id_under}/",
        )
        result.studio = "一本道"
        # 女优：日文名为身份写法，罗马字作 japanese_name 之外的 all_actors 补充
        ja = [str(a).strip() for a in (raw.get("ActressesJa") or []) if str(a).strip()]
        if not ja and str(raw.get("Actor") or "").strip():
            ja = [str(raw.get("Actor")).strip()]
        result.all_actors = list(ja)
        result.actors = [ActorInfo(name=n, japanese_name=n) for n in ja]
        # 官网按秒记时长，ScrapeResult.duration 是分钟
        dur = raw.get("Duration")
        if isinstance(dur, (int, float)) and dur > 0:
            result.duration = round(dur / 60)
        # Release 形如 2015-09-24
        try:
            result.release_date = parse_release_date(str(raw.get("Release") or ""))
        except Exception:
            pass
        # UCNAME 是站内标签
        tags = [str(t).strip() for t in (raw.get("UCNAME") or []) if str(t).strip()]
        if tags:
            result.genres = tags
        desc = str(raw.get("Desc") or "").strip()
        if desc:
            result.plot = desc
        # 封面：四个 Thumb 字段实测同址，按大到小取第一个
        for field in ("ThumbUltra", "ThumbHigh", "ThumbMed", "ThumbLow", "MovieThumb"):
            cov = str(raw.get(field) or "").strip()
            if cov:
                if cov.startswith("//"):
                    cov = "https:" + cov
                elif cov.startswith("/"):
                    cov = self._JSON_BASE + cov
                result.cover_url = cov
                break
        return result

    async def scrape(self, code: str) -> Optional[ScrapeResult]:
        # 番号两种写法：官网 JSON 用下划线（112312_478），10musume HTML 用连字符（112312-478）
        mu = re.search(r"(\d{6,8})[-_](\d{2,5})", code)
        if not mu:
            return None
        movie_id_under = f"{mu.group(1)}_{mu.group(2)}"

        # 第一优先：官网 JSON（实测命中、字段真实）
        try:
            result = await self._scrape_json(code, movie_id_under)
            if result is not None:
                return result
        except Exception as e:
            logger.debug("1pondo JSON scrape failed for %s: %s", code, e)

        # 回退：原 10musume HTML 老路径
        movie_id = f"{mu.group(1)}-{mu.group(2)}"
        detail_url = f"{self.base_url}/moviepages/{movie_id}/index.html"

        async with AsyncHttpClient(timeout=30, proxy=self._proxy) as client:
            try:
                html = await client.get_text(detail_url, headers={"User-Agent": _USER_AGENT})
                if not html:
                    return None

                from lxml import etree
                doc = etree.fromstring(html, etree.HTMLParser())

                title_el = doc.xpath("//h1/text() | //title/text()")
                title_text = title_el[0].strip() if title_el else code
                if "404" in title_text or "Not Found" in title_text:
                    return None

                cover_el = doc.xpath('//img[contains(@class,"movie_image")]/@src | //meta[@property="og:image"]/@content')
                if not cover_el:
                    return None

                result = ScrapeResult(code=f"1PONDO-{movie_id}", title=title_text, source="1pondo", source_url=detail_url)
                result.code = f"1PONDO-{movie_id}"
                result.source = "1pondo"
                result.source_url = detail_url
                result.studio = "1Pondo"
                result.cover_url = cover_el[0]
                if result.cover_url.startswith("//"):
                    result.cover_url = "https:" + result.cover_url
                elif result.cover_url.startswith("/"):
                    result.cover_url = f"https://www.1pondo.tv{result.cover_url}"

                actor_els = doc.xpath('//a[contains(@href,"actor")]/text() | //a[contains(@href,"model")]/text()')
                result.actors = [ActorInfo(name=a.strip()) for a in actor_els if a.strip()]

                return result
            except Exception as e:
                logger.debug("1pondo scrape failed for %s: %s", code, e)
        return None

    async def search(self, keyword: str) -> list[ScrapeResult]:
        results: list[ScrapeResult] = []
        r = await self.scrape(keyword)
        if r:
            results.append(r)
        return results
