"""
JavDB 爬虫
"""

import re
import logging
from datetime import date
from typing import Optional
from urllib.parse import urljoin

from parsel import Selector

from app.crawlers.base import (
    ActorInfo,
    BaseCrawler,
    CrawlerPriority,
    CrawlerStatus,
    ScrapeResult,
)
from app.crawlers.provider import register_crawler
from app.scraper.detail_structure import record_detail_check, record_fallback_result
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)


@register_crawler
class JavDBCrawler(BaseCrawler):
    """JavDB 爬虫"""
    
    name = "javdb"
    display_name = "JavDB"
    base_url = "https://javdb.com"
    
    # 🔴 2026-10-05 用户指定：**主力源 = JavDB API**。
    # ⚠️ 命名陷阱（本轮踩过并纠正）：真正的 JavDB API 是**本类**——
    #   `javdb.scrape()` 内部只走 `_scrape_via_app_api`（JavDB 官方 App 匿名通道，
    #   jdforrepam.com + 匿名 jdsignature，绕 CF），不降级 HTML+cookie。
    #   而 name="thejavdb"/`javdbapi.py` 是**第三方** api.thejavdb.net JSON API，
    #   与 JavDB 官方无关（merger 注释里已警告过），不是用户说的那个 API。
    # 故本类恢复 HIGHEST 并置于主力池首位。
    priority = CrawlerPriority.HIGHEST
    supported_types = ["jav", "jav_uncensored", "fc2"]
    supported_prefixes = []
    description = "JAV数据库站点，支持多语言"
    language = "zh"
    requires_proxy = True  # 通常需要代理
    
    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        """
        刮削指定番号

        Args:
            code: 番号
            ctx: 单次刮削共享上下文（可选，复用 HTTP session / cookies）

        Returns:
            ScrapeResult 刮削结果
        """
        # 只走 JavDB App API 匿名通道（免登录、不绑定 IP、绕 CF）。
        # 不再降级 HTML+cookie 链：javdb.com 直连被 Cloudflare 403 拦截，
        # cookie 链实测全部 403 + 3 次重试 + httpx 降级，只会空转浪费时间。
        return await self._scrape_via_app_api(code, zone=self._infer_zone(code))

    async def scrape_url(self, url: str, code: str, ctx=None) -> Optional[ScrapeResult]:
        """直接抓取指定 JavDB 详情页 URL 刮削（不搜索，避免同番号匹配到错误条目）

        Args:
            url: JavDB 详情页完整链接（如 https://javdb.com/v/xxxx）
            code: 番号（详情页解析结果以调用方传入为准，用于写库）
            ctx: 单次刮削共享上下文（可选）

        Returns:
            ScrapeResult 刮削结果
        """
        detail_text = await self._fetch_with_cloudscraper(url, ctx=ctx)
        if not detail_text:
            return None

        if self._is_cf_blocked(detail_text) or "driver-verify" in detail_text.lower():
            logger.debug(f"JavDB 详情页 {url}: 验证拦截，刮削失败")
            return None

        html = Selector(detail_text)
        result = self._parse_detail_page(html, code, url)
        kind, coverage, missing_anchors, missing_fields = \
            self._inspect_detail_structure(html, result, code)

        # 🔴 2026-11-06：javDB 改版可观测降级。
        # 我方主力 scrape() 走官方 App API，HTML 解析只在 scrape_url()（按指定
        # URL 补刮）使用。一旦站点改掉信息块结构，语义 XPath 会「集体返回空」，
        # 旧实现静默 return None，日志/指标全无，只能等用户发现字段全空。
        # 现在：结构失效 → 打 warning + 计数 + 自动改用 App API 按番号重查。
        if kind == "structure_degraded":
            logger.warning(
                "JavDB 详情页结构疑似改版: code=%s url=%s coverage=%d/%d "
                "missing_anchors=%s missing_fields=%s → 降级到官方 App API",
                code, url, coverage, len(self._DETAIL_CORE_FIELDS),
                missing_anchors, missing_fields,
            )
            api_result = await self._scrape_via_app_api(code, zone=self._infer_zone(code))
            fallback_ok = bool(api_result is not None and api_result.is_valid())
            record_fallback_result(self.name, fallback_ok)
            if fallback_ok:
                return api_result
            logger.warning("JavDB App API 降级未命中: code=%s，保留 HTML 解析结果", code)
        elif kind == "not_detail_page":
            # CF 挑战页 / 404 / 列表页：反爬或链接失效，不是结构改版，别混进指标。
            logger.debug("JavDB 返回非详情页内容: code=%s url=%s", code, url)

        if result:
            self.mark_success()
        # 页面正常但解析无结果 = 详情字段不匹配（正常响应），不 mark_error。
        return result

    # 详情页结构锚点：任一信息标签存在即认为「信息块还在」。
    # 站点改版最典型的表现是整块信息区移位/换标签（ref206 的 nth-of-type 5→4），
    # 那时这些标签会集体消失。中英双语都列，避免语言切换误报。
    _DETAIL_INFO_LABELS = (
        "日期:", "Released Date:", "時長", "Duration:",
        "片商:", "Maker:", "發行:", "Publisher:",
        "類別:", "Tags:", "導演:", "Director:",
    )

    # 用于「字段覆盖度」诊断，只记日志/指标；判定主要看上面的锚点。
    _DETAIL_CORE_FIELDS = (
        "original_title", "cover_url", "release_date", "duration",
        "studio", "maker", "series", "genres", "actors",
        "directors", "rating", "sample_images",
    )

    def _inspect_detail_structure(
        self,
        html: Selector,
        result: Optional[ScrapeResult],
        code: str,
    ) -> tuple[str, int, list[str], list[str]]:
        """检查 HTML 结构，返回 (kind, coverage, missing_anchors, missing_fields)。

        kind:
          ok                 结构正常；
          structure_degraded 详情页面在、但信息块锚点消失或字段几乎全空；
          not_detail_page    不是详情页（CF/404/列表页），不算结构改版。
        """
        title_block = bool(html.xpath(
            "//h2[contains(@class,'title') and contains(@class,'is-4')]"
        ).get())
        labels = " or ".join(
            'contains(text(),"%s")' % t for t in self._DETAIL_INFO_LABELS
        )
        info_block = bool(html.xpath("//strong[%s]" % labels).get())
        cover_img = bool(html.xpath(
            "//img[contains(@class,'video-cover')]"
        ).get())

        anchors = {
            "title_block": title_block,
            "info_block": info_block,
            "cover_img": cover_img,
        }
        missing_anchors = [k for k, v in anchors.items() if not v]

        if result is None:
            missing_fields = list(self._DETAIL_CORE_FIELDS)
        else:
            missing_fields = [
                f for f in self._DETAIL_CORE_FIELDS
                if not getattr(result, f, None)
            ]
        coverage = len(self._DETAIL_CORE_FIELDS) - len(missing_fields)

        if not title_block:
            kind = "not_detail_page"
        elif result is None or not info_block or coverage <= 2:
            kind = "structure_degraded"
        else:
            kind = "ok"

        record_detail_check(
            self.name,
            code=code,
            kind=kind,
            missing_anchors=missing_anchors,
            missing_fields=missing_fields,
        )
        return kind, coverage, missing_anchors, missing_fields

    async def _scrape_via_app_api(self, code: str, zone: Optional[str] = None) -> Optional[ScrapeResult]:
        """通过 JavDB 匿名 App JSON API 刮削（免登录、绕过 Cloudflare）。

        zone 可选：按分区过滤搜索结果（censored/uncensored/western/fc2），
        缩小范围提高精确命中率；无法确定时传 None 全分区搜索。
        返回元数据 + 磁力列表（javdb.py 原本不抓磁力，这里一并补上）。
        """
        try:
            # 2026-12-01：服务端已封死匿名通道，必须走登录态（配置 crawler.javdb_app_*）
            from app.services.javdb_app_client import create_app_client_from_config
            client = await create_app_client_from_config(health_check=False)
            try:
                mv = await client.search_movie(code, zone=zone)
                if not mv:
                    # 搜索未找到 = 该站没收录（正常响应），不 mark_error。
                    # 否则批量补全里连遇 10 个未收录片，本爬虫会被 base.mark_error
                    # 标记为 ERROR 永久下线，导致后续全部秒判"未找到爬虫"。
                    logger.debug(f"JavDB App API {code}: 未找到")
                    return None
                # 反向校验：App API 返回的 number 若与目标番号强不等价，判定为抓错片，拒绝入库防串号。
                if mv.number:
                    from app.utils.code_verify import reverse_code_check
                    is_match, norm_e, norm_g = reverse_code_check(code, mv.number)
                    if not is_match:
                        # 抓错片也是正常业务场景（搜索返回了近似条目），拒绝入库但不 mark_error，
                        # 否则批量任务里本爬虫同样会被误杀下线。
                        logger.warning(
                            f"JavDB App API 番号反向校验失败，拒绝入库: 期望={norm_e} 实际={norm_g} title={mv.title[:30]!r}"
                        )
                        return None
                # 取磁力（App API 特有，HTML 链路拿不到）
                magnets = await client.get_magnets(mv.id)
                # v4 详情补全：搜索接口字段极少（无 studio/series/actors/tags/plot），
                # 2026-08-18 新增调 /api/v4/movies/{id} 补全，解决"NFO 系列只有小部分有"。
                fields = await client.build_scrape_fields(mv, magnets)
                fields["code"] = fields.get("code") or code
                fields["title"] = fields.get("title") or code
                fields["release_date"] = self._parse_date(fields.get("release_date") or "")
                fields["confidence"] = 0.9
                result = ScrapeResult(source=self.name, **fields)
                self.mark_success()
                return result
            finally:
                await client.close()
        except Exception as e:
            logger.debug(f"JavDB App API 兜底失败 {code}: {e}")
            self.mark_error()
            return None

    @staticmethod
    def _infer_zone(code: str) -> Optional[str]:
        """按番号格式推断 JavDB 分区；无法确定返回 None（全分区搜索 + 精确匹配 + 反向校验防串号）。"""
        c = (code or "").upper().replace(" ", "")
        if c.startswith("FC2"):
            return "fc2"
        return None

    @staticmethod
    def _parse_date(s: str) -> Optional[date]:
        """解析 JavDB App API 的 release_date（'2021-05-09' 或 '05/09/2021'）。"""
        from datetime import datetime
        if not s:
            return None
        s = s.strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(s, fmt).date()
            except ValueError:
                continue
        return None

    async def _fetch_with_cloudscraper(self, url: str, ctx=None) -> Optional[str]:
        """访问 JavDB 抓取 HTML（异步主路径 + 快速 CF 放弃 + 重兜底限时下线程）

        Args:
            url: 目标 URL
            ctx: 单次刮削共享上下文（可选，复用 HTTP session / cookies）
        """
        import asyncio

        cookie_headers = None
        if ctx:
            cookie_str = ctx.get_cookies("javdb.com")
            if cookie_str:
                cookie_headers = {"cookie": cookie_str, "User-Agent": "Mozilla/5.0"}
        if not cookie_headers:
            from app.utils.cookie_manager import get_cookie_headers
            cookie_headers = get_cookie_headers("javdb")

        # 1) 主路径：异步 AsyncHttpClient（curl_cffi 指纹 + 代理），最快
        html = await self._fetch_async(url, ctx, cookie_headers)
        if html and not self._is_cf_blocked(html):
            return html
        # Cloudflare 挑战页：本环境 cloudscraper/Chrome/stealth 均无法稳定解开 javdb 的盾，
        # 且会空转 30~100s。确认 CF 后直接放弃，避免级联耗时与误启 Chrome 进程。
        if html and self._is_cf_blocked(html):
            logger.debug(f"JavDB 命中 Cloudflare 挑战页，提前放弃: {url}")
            return None

        # 2) 主路径硬失败（非 CF 阻挡，例如连接错误/403）→ 级联兜底
        # 2a) stealth_fetch（真正的 CF 解法，线程池执行，限时 35s）
        try:
            from app.utils.stealth_fetcher import stealth_fetch, is_available
            if is_available():
                sf = await asyncio.wait_for(stealth_fetch(url), timeout=35)
                if sf and "JavDB" in sf.get("html", ""):
                    return sf["html"]
        except Exception as e:
            logger.debug(f"JavDB stealth_fetch 失败 {url}: {e}")

        # 2b) cloudscraper 兜底（同步 requests 客户端）—— 放入线程池并加超时，避免阻塞事件循环
        try:
            import cloudscraper
        except ImportError:
            cloudscraper = None

        if cloudscraper is not None:
            try:
                if not hasattr(self, "_cloudscraper"):
                    self._cloudscraper = cloudscraper.create_scraper()
                    try:
                        from app.services.proxy_manager import get_effective_proxy_url
                        proxy_url = get_effective_proxy_url()
                        if proxy_url:
                            self._cloudscraper.proxies = {"http": proxy_url, "https": proxy_url}
                            logger.debug(f"JavDB cloudscraper 代理: {proxy_url}")
                    except Exception:
                        pass

                # 带上 over18=1 年龄 cookie（get_cookie_headers 对 javdb 始终返回），
                # 避免 cloudscraper 回退时撞年龄墙。
                _cookie_str = ""
                if cookie_headers and cookie_headers.get("cookie"):
                    _cookie_str = cookie_headers["cookie"]
                response = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._cloudscraper.get, url, timeout=20,
                        cookies=_cookie_str or None,
                    ),
                    timeout=25,
                )
                if response.status_code == 200:
                    if self._is_cf_blocked(response.text):
                        logger.debug(f"JavDB cloudscraper 命中 CF，放弃(不启 chrome): {url}")
                        return None
                    return response.text
                logger.debug(f"JavDB {url} HTTP {response.status_code}")
            except Exception as e:
                logger.debug(f"JavDB cloudscraper 请求失败 {url}: {e}")

        # 2c) undetected-chromedriver 兜底（重，必须放入线程池并加超时，避免卡死事件循环）
        try:
            h = await asyncio.wait_for(
                asyncio.to_thread(self._fetch_with_undetected_chrome, url),
                timeout=60,
            )
            if h:
                return h
        except Exception as e:
            logger.debug(f"JavDB undetected-chromedriver 兜底失败 {url}: {e}")
        return None

    async def _fetch_async(self, url: str, ctx, headers) -> Optional[str]:
        """异步主路径：通过 AsyncHttpClient（curl_cffi，自动代理+指纹）获取 HTML，异常返回 None"""
        try:
            if ctx and ctx.http_client is not None:
                return await ctx.http_client.get_text(url, headers=headers)
            async with AsyncHttpClient() as client:
                return await client.get_text(url, headers=headers)
        except Exception as e:
            logger.debug(f"JavDB AsyncHttpClient 请求失败 {url}: {e}")
            return None

    def _fetch_with_undetected_chrome(self, url: str) -> Optional[str]:
        """v3.1: 使用 undetected-chromedriver 作为最终兜底（同步方法，由调用方 asyncio.to_thread 调度）

        undetected-chromedriver 启动真实 Chrome 浏览器，能绕过最严格的 Cloudflare 检测，
        但资源占用高（每次启动一个 Chrome 进程），仅在 cloudscraper 失败时使用。
        本方法为同步实现（内部全为阻塞调用），必须由 to_thread 在独立线程执行，
        否则会阻塞整个事件循环。
        """
        try:
            import undetected_chromedriver as uc
        except ImportError:
            logger.debug("undetected-chromedriver 未安装，跳过降级方案")
            return None

        driver = None
        try:
            from app.config.manager import get_config
            options = uc.ChromeOptions()
            options.add_argument("--headless=new")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument("--lang=zh-CN")

            # 代理配置
            try:
                from app.services.proxy_manager import get_effective_proxy_url
                proxy_url = get_effective_proxy_url()
                if proxy_url:
                    options.add_argument(f"--proxy-server={proxy_url}")
                    logger.debug(f"JavDB undetected-chromedriver 代理: {proxy_url}")
            except Exception:
                pass

            driver = uc.Chrome(options=options, version_main=None)
            driver.set_page_load_timeout(30)

            # 注入 Cookie（如果配置了）
            from app.utils.cookie_manager import get_cookie_headers
            cookie_headers = get_cookie_headers("javdb")
            if cookie_headers and "cookie" in cookie_headers:
                # 先访问域名以设置 Cookie
                driver.get("https://javdb.com")
                import time
                time.sleep(2)
                for cookie_pair in cookie_headers["cookie"].split(";"):
                    if "=" in cookie_pair:
                        name, value = cookie_pair.strip().split("=", 1)
                        try:
                            driver.add_cookie({"name": name, "value": value, "domain": ".javdb.com"})
                        except Exception:
                            pass

            driver.get(url)
            import time
            time.sleep(3)  # 等待 Cloudflare 5 秒盾跳转
            html = driver.page_source
            if html and "JavDB" in html:
                logger.debug(f"JavDB undetected-chromedriver 成功: {url}")
                return html
            logger.debug(f"JavDB undetected-chromedriver 未获取到有效内容: {url}")
            return None
        except Exception as e:
            logger.debug(f"JavDB undetected-chromedriver 失败 {url}: {e}")
            return None
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass

    @staticmethod
    def _is_cf_blocked(html_text: str) -> bool:
        """判断返回的 HTML 是否为 Cloudflare 挑战/拦截页

        fix23c: 之前 /cdn-cgi/challenge-platform 误判登录页为 CF 挑战页。
        改为只看 CF 挑战页独有的 <title> + 短 body 组合。
        """
        if not html_text:
            return True
        low = html_text.lower()
        # CF 挑战页的 <title> 是固定的 "Just a moment..." / "Attention Required!"
        if "<title>just a moment" in low or "<title>attention required" in low:
            return True
        # CF 拦截页通常很短（< 5KB）+ 含 ray-id
        if "ray-id" in low and len(html_text) < 5000:
            return True
        # JavDB 自有验证页
        if "driver-verify" in low and len(html_text) < 10000:
            return True
        return False

    @staticmethod
    def _is_login_redirect(html_text: str) -> bool:
        """判断是否被重定向到登录页（Cookie 失效）

        fix23c: JavDB Cookie 失效时会 302 重定向到 /login?return_to_url=...
        页面 title 是 "登入 | JavDB" / "Login | JavDB"
        """
        if not html_text:
            return False
        low = html_text.lower()
        # 登录页特征
        if "<title>登入" in low or "<title>login" in low:
            return True
        if "return_to_url" in low and "javdb.com/login" in low:
            return True
        return False

    # 搜索卡片标题里的番号 token（形如 SSIS-698 / abp_0123）。
    # 用它逐项抽番号做精确比较，而不是对整段标题做子串包含判断。
    _TITLE_CODE_TOKEN_RE = re.compile(r"[A-Za-z]{2,8}[-_]?0*\d{2,7}", re.I)

    def _extract_detail_url(self, html_text: str, code: str) -> Optional[str]:
        """从搜索结果 HTML 中提取**精确匹配**番号的详情页 URL。

        🔴 2026-11-06 修正两处错配隐患（与主力 App API 链路的
        ``reverse_code_check`` 口径对齐，见 ``scrape()`` 内注释）：
        1. 旧实现用 ``code.upper() in title.upper()`` 子串包含 ⇒
           ``ABP-123`` 会误命中标题含 ``ABP-1234`` 的别片；
        2. 旧实现「没匹配就取第一个结果」⇒ 站点未收录时会直接进别片。

        当前该方法是备份链路（主力走官方 App API），但保留精确匹配可
        避免日后恢复 HTML 降级时批量串号。无精确匹配时返回 None，
        由调用方决定是否换源，绝不猜测。
        """
        from app.utils.code_verify import reverse_code_check

        html = Selector(html_text)
        # 注意：javdb 搜索卡片 class 实际为 "box ..."（含额外 class），
        # 必须用 contains() 兼容，精确 @class='box' 会匹配不到导致刮削失败。
        items = html.xpath("//a[contains(@class,'box')]")
        if not items:
            return None

        for item in items:
            href = item.xpath("@href").get()
            title = item.xpath("div[@class='video-title']/strong/text()").get()
            if not href or not title:
                continue
            # 标题可能就是纯番号，也可能是「番号 + 标题文字」；逐个 token 校验
            candidates = [title.strip()] + self._TITLE_CODE_TOKEN_RE.findall(title)
            if any(reverse_code_check(code, token)[0] for token in candidates):
                return urljoin(self.base_url, href) + "?locale=zh"
        return None
    
    async def search(self, keyword: str) -> list[ScrapeResult]:
        """
        搜索番号
        """
        html_text = await self._fetch_with_cloudscraper(
            f"{self.base_url}/search?q={keyword}&locale=zh"
        )
        if not html_text:
            return []

        html = Selector(html_text)
        items = html.xpath("//a[contains(@class,'box')]")
        results = []

        for item in items:
            href = item.xpath("@href").get()
            title = item.xpath("div[@class='video-title']/strong/text()").get()
            code_text = item.xpath("div[@class='video-title']/span/text()").get()
            if href and title:
                results.append(ScrapeResult(
                    code=code_text or "",
                    title=title.strip(),
                    source=self.name,
                    confidence=0.8,
                ))
        return results
    
    def _parse_detail_page(
        self,
        html: Selector,
        code: str,
        detail_url: str,
    ) -> Optional[ScrapeResult]:
        """解析详情页"""
        try:
            # 标题
            title = self._get_title(html)
            if not title:
                return None
            
            # 原始标题
            original_title = self._get_original_title(html)
            
            # 封面
            cover_url = self._get_cover(html)
            
            # 海报
            poster_url = self._get_poster(html)
            
            # 发行日期
            release_date = self._get_release_date(html)
            
            # 时长
            duration = self._get_duration(html)
            
            # 制作商
            studio = self._get_studio(html)
            
            # 发行商
            maker = self._get_maker(html)
            
            # 系列
            series = self._get_series(html)
            
            # 标签
            genres = self._get_genres(html)
            
            # 演员
            actors = self._get_actors(html)
            
            # 演员按性别分组：all_actors=女演员, male_actors=男演员
            all_actors, male_actors = self._get_all_actors(html)
            
            # 导演
            directors = self._get_directors(html)
            
            # 简介
            plot = None
            
            # 评分
            rating = self._get_rating(html)
            
            # 想看人数
            wanted = self._get_wanted(html)
            
            # 样图
            sample_images = self._get_sample_images(html)
            
            # 预告片
            trailer_url = self._get_trailer(html)
            
            # 有码/无码判断 - 参考 mdcx javdb_new.py post_process
            is_uncensored = any(kw in title for kw in ["無碼", "無修正", "Uncensored"])
            is_mosaic = not is_uncensored
            
            return ScrapeResult(
                code=code,
                title=title,
                original_title=original_title,
                source=self.name,
                studio=studio,
                maker=maker,
                series=series,
                release_date=release_date,
                duration=duration,
                plot=plot,
                genres=genres,
                actors=actors,
                all_actors=all_actors,
                male_actors=male_actors,
                directors=directors,
                cover_url=cover_url,
                poster_url=poster_url,
                trailer_url=trailer_url,
                sample_images=sample_images,
                extrafanart=sample_images,
                rating=rating,
                wanted=wanted,
                is_uncensored=is_uncensored,
                is_mosaic=is_mosaic,
            )
        
        except Exception:
            return None
    
    def _get_title(self, html: Selector) -> str:
        """获取标题"""
        result = html.xpath('string(//h2[@class="title is-4"]/strong[@class="current-title"])').get()
        return result.strip() if result else ""

    def _get_original_title(self, html: Selector) -> Optional[str]:
        """获取原始标题（日文/英文）- 参考 mdcx javdb_new.py originaltitle"""
        result = html.xpath('string(//h2[@class="title is-4"]/span[@class="origin-title"])').get()
        return result.strip() if result else None
    
    def _get_cover(self, html: Selector) -> Optional[str]:
        """获取封面URL"""
        result = html.xpath("//img[@class='video-cover']/@src").get()
        return result if result else None
    
    def _get_poster(self, html: Selector) -> Optional[str]:
        """获取海报URL"""
        # JavDB 通常封面和海报是同一个
        return self._get_cover(html)
    
    def _get_release_date(self, html: Selector) -> Optional[date]:
        """获取发行日期"""
        result = html.xpath('//strong[contains(text(),"日期:")]/../span/text()').get()
        if not result:
            result = html.xpath('//strong[contains(text(),"Released Date:")]/../span/text()').get()
        
        if not result:
            return None
        
        date_str = result.strip()
        date_str = date_str.replace("/", "-").replace(".", "-")
        
        if match := re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", date_str):
            try:
                return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                return None
        
        return None
    
    def _get_duration(self, html: Selector) -> Optional[int]:
        """获取时长（分钟）"""
        result = html.xpath('//strong[contains(text(),"時長")]/../span/text()').get()
        if not result:
            result = html.xpath('//strong[contains(text(),"Duration:")]/../span/text()').get()
        
        if not result:
            return None
        
        duration_str = result.strip()
        duration_str = duration_str.replace(" 分鍾", "").replace(" minute(s)", "")
        
        if match := re.search(r"(\d+)", duration_str):
            return int(match.group(1))
        
        return None
    
    def _get_studio(self, html: Selector) -> Optional[str]:
        """获取制作商"""
        result = html.xpath('//strong[contains(text(),"片商:")]/../span/a/text()').get()
        if not result:
            result = html.xpath('//strong[contains(text(),"Maker:")]/../span/a/text()').get()
        return result.strip() if result else None
    
    def _get_maker(self, html: Selector) -> Optional[str]:
        """获取发行商"""
        result = html.xpath('//strong[contains(text(),"發行:")]/../span/a/text()').get()
        if not result:
            result = html.xpath('//strong[contains(text(),"Publisher:")]/../span/a/text()').get()
        return result.strip() if result else None
    
    def _get_series(self, html: Selector) -> Optional[str]:
        """获取系列"""
        result = html.xpath('//strong[contains(text(),"系列:")]/../span/a/text()').get()
        if not result:
            result = html.xpath('//strong[contains(text(),"Series:")]/../span/a/text()').get()
        return result.strip() if result else None
    
    def _get_genres(self, html: Selector) -> list[str]:
        """获取标签"""
        results = html.xpath('//strong[contains(text(),"類別:")]/../span/a/text()').getall()
        if not results:
            results = html.xpath('//strong[contains(text(),"Tags:")]/../span/a/text()').getall()
        
        # 清理标签
        genres = []
        for r in results:
            r = r.replace("\xa0", "").replace("'", "").replace(" ", "").strip()
            if r:
                genres.append(r)
        
        return list(dict.fromkeys(genres))  # 去重保持顺序
    
    def _actor_names_in_order(self, html: Selector) -> list[str]:
        """按 javdb 页面原始顺序返回全部演员名（主演在前）"""
        ordered = html.xpath(
            "//strong[contains(text(),'演員') or contains(text(),'演员')]/../span//a/text()"
        ).getall()
        names = [n.strip() for n in ordered if n and n.strip()]
        # 兜底补充：带性别标记却没出现在面板里的（页面结构差异），避免漏演员
        marked = [
            n.strip()
            for n in html.xpath(
                "//strong[contains(@class,'symbol')]"
                "/preceding-sibling::a[1]/text()"
            ).getall()
            if n.strip()
        ]
        if not names:
            names = marked
        else:
            seen = set(names)
            names += [n for n in marked if n not in seen]
        return list(dict.fromkeys(names))

    def _get_actors(self, html: Selector) -> list[ActorInfo]:
        """获取女演员列表（按页面原序，主演在前）

        旧实现只取带 ♀ 标记的女演员，页面上没标性别的女演员会被漏掉，
        导致演员数量不全；这里改为取面板全部演员后剔除已标记男演员。
        """
        male_set = {n.strip() for n in self._get_male_actors(html) if n.strip()}
        return [
            ActorInfo(name=n)
            for n in self._actor_names_in_order(html)
            if n not in male_set
        ]

    def _get_male_actors(self, html: Selector) -> list[str]:
        """获取男演员名 - javdb 用 ``strong.male`` 符号标记

        注意：不能使用 CSS `:has()` 伪类（lxml/parsel 仅支持 XPath 1.0，
        `:has()` 会抛 ValueError 导致整个详情解析被 except 吞掉、刮削返回 None）。
        """
        # 两处坑（都实测踩过）：
        # 1) contains(@class,'male') 会同时命中 'female'（子串匹配）
        #    -> 必须用 token 精确匹配，否则男女演员全被判成男演员；
        # 2) preceding-sibling::a 不带 [1] 会取到该 strong 之前的所有 a 兄弟
        #    -> 同样导致女演员被整体误杀。
        male_names = html.xpath(
            "//strong[contains(concat(' ', normalize-space(@class), ' '), ' male ')]"
            "/preceding-sibling::a[1]/text()"
        ).getall()
        if not male_names:
            # 兜底：部分页面 class 写作 symbol-male 等
            male_names = html.xpath(
                "//strong[contains(@class,'symbol')][contains(@class,'male')]"
                "[not(contains(@class,'female'))]/preceding-sibling::a[1]/text()"
            ).getall()
        seen: set[str] = set()
        out: list[str] = []
        for name in male_names:
            name = name.strip()
            if name and name not in seen:
                seen.add(name)
                out.append(name)
        return out

    def _get_all_actors(self, html: Selector) -> tuple[list[str], list[str]]:
        """获取演员并按性别分组 - 返回 (女演员, 男演员)，均保持页面原序

        参考 mdcx javdb_new.py all_actors。
        需求：演员库只保留女演员，故男演员单独返回，由上层决定是否使用。
        """
        male_set: set[str] = set()
        male: list[str] = []
        for n in self._get_male_actors(html):
            n = n.strip()
            if n and n not in male_set:
                male_set.add(n)
                male.append(n)

        female = [n for n in self._actor_names_in_order(html) if n not in male_set]
        return female, male

    def _get_directors(self, html: Selector) -> list[str]:
        """获取导演列表 - 参考 mdcx javdb_new.py directors"""
        results = html.xpath('//strong[contains(text(),"導演:")]/../span/a/text()').getall()
        if not results:
            results = html.xpath('//strong[contains(text(),"Director:")]/../span/a/text()').getall()
        return [r.strip() for r in results if r.strip()]
    
    def _get_rating(self, html: Selector) -> Optional[float]:
        """获取评分 - 参考 mdcx javdb_new.py score"""
        result = html.xpath("//span[@class='score-stars']/../text()").get()
        if not result:
            result = html.xpath("//span[@class='value']/text()").get()
        if not result:
            return None
        
        rating_str = result.strip()
        if match := re.search(r"(\d+\.?\d*)", rating_str):
            return float(match.group(1))
        
        return None
    
    def _get_sample_images(self, html: Selector) -> list[str]:
        """获取样图列表

        ⚠️ javdb 未登录/被拦时，预览区会退化成登录跳转链接（如 ``/samples//login``），
        若原样返回会被图片下载器当成样图去下 → 稳定 403。这里统一丢弃非图片的
        登录/空路径，与 ``_is_login_redirect`` 同一判定口径。
        """
        results = html.xpath("//div[@class='tile-images preview-images']/a[@class='tile-item']/@href").getall()
        cleaned: list[str] = []
        for r in results:
            if not r:
                continue
            low = r.strip().lower()
            if "login" in low or "return_to_url" in low:
                continue
            # 形如 .../samples/ 或 .../samples// 的目录级空路径不是图片
            tail = low.rstrip("/").rsplit("/", 1)[-1]
            if tail in ("samples", "sample", ""):
                continue
            cleaned.append(r)
        return cleaned
    
    def _get_trailer(self, html: Selector) -> Optional[str]:
        """获取预告片URL"""
        result = html.xpath("//video[@id='preview-video']/source/@src").get()
        if result and result.startswith("//"):
            result = "https:" + result
        return result if result else None

    def _get_wanted(self, html: Selector) -> Optional[str]:
        """获取想看人数 - 参考 mdcx javdb_new.py wanted"""
        html_text = html.get()
        if match := re.search(r"(\d+)(人想看| want to watch it)", html_text):
            return match.group(1)
        return None