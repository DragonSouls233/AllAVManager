"""
演员资料刮削器核心实现

当前**启用**的来源（2026-12-04 服务器实测后确定）：
- AV联盟 av-league.com        ✅ 资料最全（三围/生日/出身/出道/社交/标签），第一来源
- Wikidata                    ✅ 结构化数据（出生日期/出生地/图片/官网）
- Wikipedia（ja→zh→en）        ✅ 简介/头像/生日，中文条目覆盖好
- Gfriends                    ✅ 头像库，放最后

已**注销**的来源（URL 实测不可用，类保留但不再进源序，将来源站恢复可加回）：
- JavWiki   javwiki.com        ❌ 域名废弃，DNS 无解析（本地/服务器均 getaddrinfo failed）
- DMM Actress dmm.co.jp/idol   ❌ /idol/-/list/=/keyword=X/ 对全部测试演员返回 404
- AV Open   avopen.com         ❌ /search?q=X 恒返回同一 7KB 空壳页，0 个演员链接
- AVWikiDB  avwikidb.com       ❌ 服务器出口被 TLS 指纹封禁（403），直连亦被重置

用户会补充新的资料源 URL 到这里。
"""

import asyncio
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote

from lxml import etree
from parsel import Selector

from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

#: 各来源页面用这些占位符表示「没有数据」，不能当真实资料写库。
#: 2026-12-27：AV联盟 的 出身 一栏缺省是 "-"，此前只过滤了 "不明"，
#: 导致服务器库里有 41 个演员的 birthplace 被写成 "-"。
_PLACEHOLDER_TEXTS = {
    "-", "－", "—", "–", "‐", "―", "−", "ー",
    "不明", "非公開", "未公開", "なし", "無", "无", "未定", "不詳",
    "n/a", "na", "none", "null", "?", "？",
}


def clean_profile_text(value) -> Optional[str]:
    """清洗文本字段：空白与占位符（- / 不明 / 非公開 等）一律返回 None。"""
    if value is None:
        return None
    s = str(value).replace("\u3000", " ").strip()
    if not s or s in _PLACEHOLDER_TEXTS or s.lower() in _PLACEHOLDER_TEXTS:
        return None
    return s


class _SourceBreaker:
    """源级熔断：某源连续失败达阈值后，冷却期内直接跳过，不再逐人白试。

    2026-12-04：avwikidb.com 对服务器出口 IP 全量 403（TLS 指纹被封），
    每个演员仍要白试 4 次（3 次轮换指纹 + 1 次 httpx 降级）⇒ 批量 200 人
    凭空多出约 800 个无效请求、日志刷屏。改为源级熔断，冷却 30 分钟后半开重试。
    """

    def __init__(self, threshold: int = 3, cooldown: float = 1800.0):
        self.threshold = threshold
        self.cooldown = cooldown
        self._fails: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def should_skip(self, name: str) -> bool:
        until = self._open_until.get(name)
        if not until:
            return False
        if time.monotonic() >= until:
            self._open_until.pop(name, None)
            self._fails[name] = 0
            return False
        return True

    def record_failure(self, name: str) -> None:
        n = self._fails.get(name, 0) + 1
        self._fails[name] = n
        if n >= self.threshold:
            self._open_until[name] = time.monotonic() + self.cooldown
            logger.warning(
                f"来源 {name} 连续失败 {n} 次，熔断 {int(self.cooldown)} 秒内跳过该源"
            )

    def record_success(self, name: str) -> None:
        self._fails[name] = 0
        self._open_until.pop(name, None)


SOURCE_BREAKER = _SourceBreaker()


# 星座计算表（月,日 -> 星座名）
_ZODIAC_RANGES = [
    ((3, 21), (4, 19), "白羊座"),
    ((4, 20), (5, 20), "金牛座"),
    ((5, 21), (6, 21), "双子座"),
    ((6, 22), (7, 22), "巨蟹座"),
    ((7, 23), (8, 22), "狮子座"),
    ((8, 23), (9, 22), "处女座"),
    ((9, 23), (10, 23), "天秤座"),
    ((10, 24), (11, 22), "天蝎座"),
    ((11, 23), (12, 21), "射手座"),
    ((12, 22), (1, 19), "摩羯座"),
    ((1, 20), (2, 18), "水瓶座"),
    ((2, 19), (3, 20), "双鱼座"),
]


def compute_zodiac(birth_date: Optional[str]) -> Optional[str]:
    """根据出生日期计算星座

    支持格式：YYYY-MM-DD / YYYY/MM/DD / YYYY年MM月DD日
    """
    if not birth_date:
        return None
    try:
        digits = re.findall(r"\d+", birth_date)
        if len(digits) < 3:
            return None
        month, day = int(digits[1]), int(digits[2])
    except (ValueError, IndexError):
        return None
    for start, end, name in _ZODIAC_RANGES:
        if start <= end:
            if start <= (month, day) <= end:
                return name
        else:  # 跨年（摩羯座）
            if (month, day) >= start or (month, day) <= end:
                return name
    return None


def parse_debut_year(text: str) -> Optional[int]:
    """从文本中解析出道年份（支持"2018年出道"/"debut: 2018"/"出道: 2018"等）"""
    if not text:
        return None
    patterns = [
        r"出道[：:\s]*(\d{4})",
        r"デビュー[：:\s]*(\d{4})",
        r"debut[：:\s]*(\d{4})",
        r"(\d{4})\s*年\s*出道",
        r"(\d{4})\s*年\s*デビュー",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            year = int(m.group(1))
            if 1980 <= year <= 2030:
                return year
    return None


@dataclass
class ActorProfile:
    """演员资料"""
    name: str                           # 姓名
    name_jp: Optional[str] = None       # 日文名
    name_en: Optional[str] = None        # 英文名
    alias: Optional[str] = None          # 别名
    avatar_url: Optional[str] = None     # 头像URL
    birth_date: Optional[str] = None     # 出生日期
    age: Optional[int] = None            # 年龄
    height: Optional[int] = None         # 身高
    bust: Optional[int] = None           # 胸围
    waist: Optional[int] = None          # 腰围
    hip: Optional[int] = None            # 臀围
    cup: Optional[str] = None            # 罩杯
    birthplace: Optional[str] = None      # 出生地
    hobby: Optional[str] = None          # 爱好
    intro: Optional[str] = None         # 简介
    zodiac: Optional[str] = None         # 星座（v3.4 新增）
    debut_year: Optional[int] = None     # 出道年份（v3.4 新增）
    social_links: Optional[dict] = None  # 社交账号（v3.4 新增，{twitter/instagram/blog/...: url}）
    tags: Optional[list[str]] = None     # 荣誉/风格标签（v3.5 新增，来自 AV联盟 タグ、Wiki 受賞歴等）
    source: str = ""                     # 来源站点
    source_url: Optional[str] = None     # 来源URL


class BaseActorProfileScraper(ABC):
    """演员资料刮削器基类"""

    name: str = "base"
    display_name: str = "Base"
    base_url: str = ""

    @abstractmethod
    async def search(self, name: str) -> Optional[str]:
        """
        搜索演员并返回详情页URL

        Args:
            name: 演员姓名

        Returns:
            详情页URL，未找到返回None
        """
        pass

    @abstractmethod
    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """
        抓取演员资料

        Args:
            url: 演员详情页URL

        Returns:
            演员资料，未抓取到返回None
        """
        pass

    async def get_profile(self, name: str, name_jp: Optional[str] = None) -> Optional[ActorProfile]:
        """
        获取演员资料（搜索+抓取）

        Args:
            name: 演员姓名
            name_jp: 日文名

        Returns:
            演员资料
        """
        # 优先使用日文名搜索
        search_name = name_jp or name
        url = await self.search(search_name)
        if not url and name != search_name:
            url = await self.search(name)

        if not url:
            return None

        return await self.scrape_profile(url)


# ==========================================
# DMM Actress 刮削器
# ==========================================

class DMMActressScraper(BaseActorProfileScraper):
    """
    DMM Actress 刮削器

    DMM 是日本最大的成人内容平台，演员资料非常全面
    搜索: https://www.dmm.co.jp/idol/-/list/=/keyword={name}/
    详情: https://www.dmm.co.jp/idol/-/detail/=/id={id}/
    """

    name = "dmm_actress"
    display_name = "DMM Actress"
    base_url = "https://www.dmm.co.jp/idol"

    async def search(self, name: str) -> Optional[str]:
        """搜索 DMM Actress"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        encoded_name = quote(name)
        search_url = f"{self.base_url}/-/list/=/keyword={encoded_name}/"

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(search_url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 查找演员列表中的第一个结果
                # 格式: <a href="/idol/-/detail/=/id=xxx/">
                links = html.xpath('//a[contains(@href, "/idol/-/detail/=/id=")]')
                for link in links[:5]:
                    href = link.get("href", "")
                    text = "".join(link.xpath(".//text()")).strip()
                    if name in text or text in name:
                        return f"https://www.dmm.co.jp{href}"

                # 取第一个结果
                if links:
                    href = links[0].get("href", "")
                    return f"https://www.dmm.co.jp{href}"

            except Exception as e:
                logger.debug(f"DMM Actress 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 DMM Actress 详情"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 姓名
                name_elem = html.xpath('//*[contains(@class, "mntl-item-title")]/text()')
                name = name_elem[0].strip() if name_elem else ""

                if not name:
                    # 备用选择器
                    name_elem = html.xpath('//h1[@class="heading"]//text()')
                    name = "".join(name_elem).strip()

                # 头像
                avatar = None
                avatar_elems = html.xpath('//img[contains(@class, "lazyload")]/@data-src')
                if avatar_elems:
                    avatar = avatar_elems[0]
                else:
                    avatar_elems = html.xpath('//img[@class="pics"]/@src')
                    if avatar_elems:
                        avatar = avatar_elems[0]

                # 资料表格
                profile = ActorProfile(name=name, source=self.name, source_url=url)

                # 解析表格
                table_rows = html.xpath('//table[@class="d-table table-spacing-m"]//tr')
                for row in table_rows:
                    th = "".join(row.xpath('.//th//text()')).strip()
                    td = "".join(row.xpath('.//td//text()')).strip()

                    if "誕生日" in th or "生年月日" in th:
                        if match := re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", td):
                            profile.birth_date = f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
                        elif match := re.search(r"(\d{4})-(\d{2})-(\d{2})", td):
                            profile.birth_date = td
                    elif "年齢" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.age = int(match.group(1))
                    elif "身長" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.height = int(match.group(1))
                    elif "サイズ" in th or "三圍" in th or "スリーサイズ" in th:
                        # 格式: B86 W58 H85 (C Cup)
                        sizes = re.findall(r"(\d+)", td)
                        cups = re.findall(r"([A-Z])[\s-]?Cup", td, re.I)
                        if len(sizes) >= 1:
                            profile.bust = int(sizes[0])
                        if len(sizes) >= 2:
                            profile.waist = int(sizes[1])
                        if len(sizes) >= 3:
                            profile.hip = int(sizes[2])
                        if cups:
                            profile.cup = cups[0].upper()
                    elif "出身地" in th:
                        profile.birthplace = clean_profile_text(td)
                    elif "血液型" in th:
                        pass  # 暂不存储
                    elif "趣味" in th or "特技" in th:
                        profile.hobby = td

                if avatar and avatar.startswith("//"):
                    avatar = "https:" + avatar
                profile.avatar_url = avatar

                return profile

            except Exception as e:
                logger.debug(f"DMM Actress 抓取失败 {url}: {e}")

        return None


# ==========================================
# JavWiki 刮削器
# ==========================================

class JavWikiScraper(BaseActorProfileScraper):
    """
    JavWiki 刮削器

    JavWiki 是一个 JAV 演员百科站
    搜索: https://javwiki.com/search?q={name}
    详情: https://javwiki.com/actress/{id}
    """

    name = "javwiki"
    display_name = "JavWiki"
    base_url = "https://javwiki.com"

    async def search(self, name: str) -> Optional[str]:
        """搜索 JavWiki"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }

        encoded_name = quote(name)
        search_url = f"{self.base_url}/search?q={encoded_name}"

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(search_url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 查找演员链接
                links = html.xpath('//a[contains(@href, "/actress/")]')
                for link in links[:5]:
                    href = link.get("href", "")
                    text = "".join(link.xpath(".//text()")).strip()
                    if name.lower() in text.lower() or text.lower() in name.lower():
                        return href if href.startswith("http") else f"{self.base_url}{href}"

                # 取第一个结果
                if links:
                    href = links[0].get("href", "")
                    return href if href.startswith("http") else f"{self.base_url}{href}"

            except Exception as e:
                logger.debug(f"JavWiki 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 JavWiki 详情"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 姓名
                name_elem = html.xpath('//h1[@class="actress-name"]//text()')
                if not name_elem:
                    name_elem = html.xpath('//h1//text()')
                name = "".join(name_elem).strip() if name_elem else ""

                if not name:
                    return None

                profile = ActorProfile(name=name, source=self.name, source_url=url)

                # 头像
                avatar_elems = html.xpath('//img[@class="actress-photo"]/@src')
                if not avatar_elems:
                    avatar_elems = html.xpath('//div[@class="actress-info"]//img/@src')
                if avatar_elems:
                    avatar = avatar_elems[0]
                    if avatar.startswith("//"):
                        avatar = "https:" + avatar
                    profile.avatar_url = avatar

                # 资料
                info_items = html.xpath('//div[@class="actress-detail"]//tr')
                for item in info_items:
                    th = "".join(item.xpath('.//th//text()')).strip()
                    td = "".join(item.xpath('.//td//text()')).strip()

                    if "Birthday" in th or "生日" in th:
                        if match := re.search(r"(\d{4})-(\d{2})-(\d{2})", td):
                            profile.birth_date = match.group(0)
                    elif "Age" in th or "年龄" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.age = int(match.group(1))
                    elif "Height" in th or "身高" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.height = int(match.group(1))
                    elif "Bust" in th or "胸围" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.bust = int(match.group(1))
                    elif "Waist" in th or "腰围" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.waist = int(match.group(1))
                    elif "Hip" in th or "臀围" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.hip = int(match.group(1))
                    elif "Cup" in th or "罩杯" in th:
                        if match := re.search(r"([A-Z])", td, re.I):
                            profile.cup = match.group(1).upper()
                    elif "Birthplace" in th or "出生地" in th:
                        profile.birthplace = clean_profile_text(td)

                return profile

            except Exception as e:
                logger.debug(f"JavWiki 抓取失败 {url}: {e}")

        return None


# ==========================================
# AV Open 刮削器
# ==========================================

class AVOpenScraper(BaseActorProfileScraper):
    """
    AV Open 刮削器

    AV Open 提供演员详细资料
    搜索: https://avopen.com/search?q={name}
    详情: https://avopen.com/actress/{id}
    """

    name = "avopen"
    display_name = "AV Open"
    base_url = "https://avopen.com"

    async def search(self, name: str) -> Optional[str]:
        """搜索 AV Open"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        encoded_name = quote(name)
        search_url = f"{self.base_url}/search?q={encoded_name}"

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(search_url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 查找演员链接
                links = html.xpath('//a[contains(@href, "/actress/")]')
                for link in links[:5]:
                    href = link.get("href", "")
                    text = "".join(link.xpath(".//text()")).strip()
                    if name in text or text in name:
                        return href if href.startswith("http") else f"{self.base_url}{href}"

                if links:
                    href = links[0].get("href", "")
                    return href if href.startswith("http") else f"{self.base_url}{href}"

            except Exception as e:
                logger.debug(f"AV Open 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 AV Open 详情"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 姓名
                name_elem = html.xpath('//h2[@class="actress-name"]/text()')
                if not name_elem:
                    name_elem = html.xpath('//h1//text()')
                name = "".join(name_elem).strip() if name_elem else ""

                if not name:
                    return None

                profile = ActorProfile(name=name, source=self.name, source_url=url)

                # 头像
                avatar_elems = html.xpath('//img[@class="actress-image"]/@src')
                if avatar_elems:
                    avatar = avatar_elems[0]
                    if avatar.startswith("//"):
                        avatar = "https:" + avatar
                    profile.avatar_url = avatar

                # 资料表
                info_items = html.xpath('//table[@class="actress-table"]//tr')
                for item in info_items:
                    th = "".join(item.xpath('.//th//text()')).strip()
                    td = "".join(item.xpath('.//td//text()')).strip()

                    if "誕生日" in th:
                        if match := re.search(r"(\d{4})-(\d{2})-(\d{2})", td):
                            profile.birth_date = match.group(0)
                    elif "年齢" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.age = int(match.group(1))
                    elif "身長" in th:
                        if match := re.search(r"(\d+)", td):
                            profile.height = int(match.group(1))
                    elif "サイズ" in th:
                        sizes = re.findall(r"(\d+)", td)
                        cups = re.findall(r"([A-Z])", td)
                        if len(sizes) >= 1:
                            profile.bust = int(sizes[0])
                        if len(sizes) >= 2:
                            profile.waist = int(sizes[1])
                        if len(sizes) >= 3:
                            profile.hip = int(sizes[2])
                        if cups:
                            profile.cup = cups[0].upper()
                    elif "出身地" in th:
                        profile.birthplace = clean_profile_text(td)

                return profile

            except Exception as e:
                logger.debug(f"AV Open 抓取失败 {url}: {e}")

        return None


# ==========================================
# AVWikiDB 刮削器
# ==========================================

class AVWikiDBSraper(BaseActorProfileScraper):
    """
    AVWikiDB 刮削器

    AVWikiDB 提供详细的演员资料
    搜索: https://avwikidb.com/actor/search/?q={name}
    详情: https://avwikidb.com{id}
    """

    name = "avwikidb"
    display_name = "AVWikiDB"
    base_url = "https://avwikidb.com"

    async def search(self, name: str) -> Optional[str]:
        """搜索 AVWikiDB"""
        # 2026-12-04：该站对服务器出口 IP 全量 403，连续失败即熔断，避免批量时逐人白试
        if SOURCE_BREAKER.should_skip(self.name):
            return None
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        encoded_name = quote(name)
        search_url = f"{self.base_url}/actor/search/?q={encoded_name}"

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(search_url, headers=headers)
                if not html_text:
                    return None
                SOURCE_BREAKER.record_success(self.name)

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 查找演员链接
                links = html.xpath('//a[contains(@href, "/actor/") and not contains(@href, "/search")]')
                for link in links[:5]:
                    href = link.get("href", "")
                    text = "".join(link.xpath(".//text()")).strip()
                    if name.lower() in text.lower() or text.lower() in name.lower():
                        return href if href.startswith("http") else f"{self.base_url}{href}"

                if links:
                    href = links[0].get("href", "")
                    return href if href.startswith("http") else f"{self.base_url}{href}"

            except Exception as e:
                if "403" in str(e):
                    SOURCE_BREAKER.record_failure(self.name)
                logger.debug(f"AVWikiDB 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 AVWikiDB 详情"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9",
        }

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 姓名
                name_elem = html.xpath('//h1[@class="title"]//text()')
                if not name_elem:
                    name_elem = html.xpath('//div[@class="mt-2 mb-3 h1"]//text()')
                name = "".join(name_elem).strip() if name_elem else ""

                if not name:
                    return None

                profile = ActorProfile(name=name, source=self.name, source_url=url)

                # 头像
                avatar_elems = html.xpath('//img[@class="rounded-lg"]/@src')
                if not avatar_elems:
                    avatar_elems = html.xpath('//div[@class="mt-2 mb-3 img"]/@src')
                if avatar_elems:
                    avatar = avatar_elems[0]
                    if avatar.startswith("//"):
                        avatar = "https:" + avatar
                    profile.avatar_url = avatar

                # 资料 - 从文本中解析
                page_text = "".join(html.xpath('//body//text()'))

                # 身高 T160
                if match := re.search(r"身高[:：]?\s*T(\d+)", page_text):
                    profile.height = int(match.group(1))
                elif match := re.search(r"T(\d+)\s*cm", page_text):
                    profile.height = int(match.group(1))

                # 三围 B88-W59-H87 (C)
                if match := re.search(r"B(\d+)", page_text):
                    profile.bust = int(match.group(1))
                if match := re.search(r"W(\d+)", page_text):
                    profile.waist = int(match.group(1))
                if match := re.search(r"H(\d+)", page_text):
                    profile.hip = int(match.group(1))
                if match := re.search(r"B\d+\(?([A-Z])\)?", page_text, re.I):
                    profile.cup = match.group(1).upper()

                # 别名
                if match := re.search(r"別名[:：]\s*(.+?)(?=身高|$)", page_text):
                    profile.alias = match.group(1).strip()

                return profile

            except Exception as e:
                logger.debug(f"AVWikiDB 抓取失败 {url}: {e}")

        return None


# ==========================================
# TheMovieDB 刮削器
# ==========================================

class TheMovieDBScraper(BaseActorProfileScraper):
    """
    TheMovieDB 刮削器

    国际通用的演员数据库
    搜索: https://www.themoviedb.org/search/person?query={name}
    详情: https://www.themoviedb.org/person/{id}
    """

    name = "themoviedb"
    display_name = "TheMovieDB"
    base_url = "https://www.themoviedb.org"

    async def search(self, name: str) -> Optional[str]:
        """搜索 TheMovieDB"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }

        encoded_name = quote(name)
        search_url = f"{self.base_url}/search/person?query={encoded_name}"

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(search_url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 查找演员链接
                links = html.xpath('//a[contains(@href, "/person/")]')
                for link in links[:5]:
                    href = link.get("href", "")
                    text = "".join(link.xpath(".//text()")).strip()
                    if name.lower() in text.lower() or text.lower() in name.lower():
                        return f"https://www.themoviedb.org{href}"

                if links:
                    href = links[0].get("href", "")
                    return f"https://www.themoviedb.org{href}"

            except Exception as e:
                logger.debug(f"TheMovieDB 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 TheMovieDB 详情"""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        }

        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await client.get_text(url, headers=headers)
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 姓名
                name_elem = html.xpath('//h2[@class="title"]//text()')
                if not name_elem:
                    name_elem = html.xpath('//h1//text()')
                name = "".join(name_elem).strip() if name_elem else ""

                if not name:
                    return None

                profile = ActorProfile(name=name, source=self.name, source_url=url)

                # 头像
                avatar_elems = html.xpath('//img[@class="profile"]/@src')
                if avatar_elems:
                    avatar = avatar_elems[0]
                    if avatar.startswith("//"):
                        avatar = "https:" + avatar
                    profile.avatar_url = avatar

                # 生日
                birthday_elems = html.xpath('//p[contains(@class, "birthday")]/text()')
                if birthday_elems:
                    date_text = birthday_elems[0].strip()
                    if match := re.search(r"(\d{4})-(\d{2})-(\d{2})", date_text):
                        profile.birth_date = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"

                # 简介
                intro_elems = html.xpath('//div[@class="biography"]//p/text()')
                if intro_elems:
                    profile.intro = "".join(intro_elems).strip()

                return profile

            except Exception as e:
                logger.debug(f"TheMovieDB 抓取失败 {url}: {e}")

        return None


# ==========================================
# Gfriends 头像库
# ==========================================

class GfriendsScraper(BaseActorProfileScraper):
    """
    Gfriends 头像库

    GitHub 上的演员头像集合
    API: https://raw.githubusercontent.com/gfriends/gfriends/master/Filetree.json
    """

    name = "gfriends"
    display_name = "Gfriends"
    base_url = "https://github.com/gfriends/gfriends"

    _index: Optional[dict] = None
    _index_loaded: bool = False

    async def _load_index(self) -> dict:
        """加载头像索引"""
        if self._index_loaded and self._index is not None:
            return self._index or {}

        self._index_loaded = True

        try:
            import json
            from urllib.request import Request, urlopen

            # 使用代理下载
            from app.config.manager import get_config
            from app.services.proxy_manager import get_effective_proxy_url
            proxy_url = get_effective_proxy_url()

            url = "https://raw.githubusercontent.com/gfriends/gfriends/master/Filetree.json"

            if proxy_url:
                proxy_handler = __import__("urllib.request").request.ProxyHandler({
                    "http": proxy_url,
                    "https": proxy_url,
                })
                opener = __import__("urllib.request").build_opener(proxy_handler)
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                response = opener.open(req, timeout=30)
            else:
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                response = urlopen(req, timeout=30)

            data = json.loads(response.read().decode())
            index = {}

            for folder, files in data.get("Content", {}).items():
                if isinstance(files, dict):
                    for fname in files:
                        name = fname.rsplit(".", 1)[0] if "." in fname else fname
                        index[name.lower()] = f"{folder}/{fname}"

            self._index = index
            logger.info(f"Gfriends 加载了 {len(index)} 个演员头像")
            return index

        except Exception as e:
            logger.debug(f"Gfriends 索引加载失败: {e}")
            self._index = {}
            return {}

    async def search(self, name: str) -> Optional[str]:
        """搜索 Gfriends 头像"""
        index = await self._load_index()

        name_lower = name.lower()
        if name_lower in index:
            return f"https://raw.githubusercontent.com/gfriends/gfriends/master/{index[name_lower]}"

        # 模糊匹配
        for actor_name, path in index.items():
            if name.lower() in actor_name or actor_name in name.lower():
                return f"https://raw.githubusercontent.com/gfriends/gfriends/master/{path}"

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """Gfriends 只返回头像URL"""
        profile = ActorProfile(name="", source=self.name, source_url=url)
        profile.avatar_url = url
        return profile

    async def get_profile(self, name: str, name_jp: Optional[str] = None) -> Optional[ActorProfile]:
        """获取头像URL"""
        url = await self.search(name_jp or name)
        if not url:
            url = await self.search(name)

        if url:
            profile = ActorProfile(name=name, name_jp=name_jp, source=self.name, source_url=url)
            profile.avatar_url = url
            return profile

        return None


# ==========================================
# AVリーグ（AV联盟）刮削器
# ==========================================

class AvLeagueScraper(BaseActorProfileScraper):
    """
    AVリーグ（AV联盟）刮削器

    日本 AV 女优人气排名站，新人资料更新快，三围/身高/生日/出身/出道/社交账号齐全。
    搜索: https://www.av-league.com/search/search.php?k={name}
    详情: https://www.av-league.com/actress/{id}.html
    """

    name = "avleague"
    display_name = "AV联盟"
    base_url = "https://www.av-league.com"

    # 限速：搜索接口短时间内高频请求会返回 429。
    # 🔴 2026-12-04 实测：09:03 那轮批量在「约 34 个请求 / 90 秒」时就被
    #    Cloudflare 封了（429，cf-ray），封禁持续 2 小时以上才恢复。
    #    因此单次请求间隔放宽到 5 秒并加随机抖动（固定间隔也容易被识别）。
    #    代价：200 人 × 2 请求 × 5s ≈ 35 分钟，但比封禁 2 小时划算得多。
    _MIN_INTERVAL = 5.0        # 相邻请求最小间隔（秒）
    _JITTER = (0.3, 1.2)       # 额外随机抖动，避免固定节奏
    _RATE_LIMIT_BACKOFF = 60.0  # 命中 429 后暂停时长（秒）
    _last_request_ts = 0.0
    _backoff_until = 0.0

    # 资料表字段标签：日文原文 -> 中文含义（解析统一按中文语义处理，不使用日文原文）
    _TH_FIELD_MAP = {
        "3サイズ": "三围",
        "身長": "身高",
        "血液型": "血型",
        "生年月日": "出生日期",
        "出身": "出生地",
        "デビュー": "出道",
        "Twitter": "推特",
        "インスタ": "Instagram",
        "タグ": "标签",
    }

    def _headers(self) -> dict:
        return {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8",
        }

    async def _throttled_get(
        self, client, url: str, count_failure: bool = True
    ) -> Optional[str]:
        """带节流与 429 退避的 GET。

        2026-12-04 实测：批量 200 人时前 17 个成功后 search.php 持续返回 429，
        整轮停滞。这里做两件事：
        1. 相邻请求间隔 ≥ _MIN_INTERVAL（2s）；
        2. 命中 429 后进入 _RATE_LIMIT_BACKOFF（60s）冷却，冷却后重试一次。

        count_failure=False：仅用于 search.php 兜底探测。2026-12-27 起该接口对
        部分出口 IP 恒定 403，但详情页/列表页仍 200 —— 不能因此把整个 avleague
        源熔断掉（否则索引命中的演员也会被 should_skip 跳过）。
        """
        now = time.monotonic()
        if now < self._backoff_until:
            await asyncio.sleep(self._backoff_until - now)
        wait = self._last_request_ts + self._MIN_INTERVAL - time.monotonic()
        wait += random.uniform(*self._JITTER)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            text = await client.get_text(url, headers=self._headers())
            SOURCE_BREAKER.record_success(self.name)
            return text
        except Exception as e:
            if "403" in str(e):
                if not count_failure:
                    logger.debug(f"AV联盟 搜索接口 403（详情页/索引不受影响）: {url}")
                    return None
                # 🔴 2026-12-04：403 = Cloudflare 直接封 IP（不是限速）。当天 200+ 请求后
                #    直连/项目代理/日本节点全部 403，且短时间内不会恢复。
                #    这里记一次失败并让熔断器长时间打开（1 小时），批量期间直接跳过该源，
                #    避免每个演员都白打 3 次重试 + 降级 httpx（实测一轮 109 次 403）。
                SOURCE_BREAKER.record_failure(self.name)
                if SOURCE_BREAKER.should_skip(self.name):
                    logger.warning("AV联盟 返回 403（IP 被封），本轮跳过该源")
                    return None
                raise
            if "429" in str(e):
                # 429 也计入熔断：限速期内逐个演员干等 60s 会把整批拖死，
                # 连续 3 次就整源跳过 30 分钟（期间走其他源补字段）。
                if not count_failure:
                    return None
                SOURCE_BREAKER.record_failure(self.name)
                if SOURCE_BREAKER.should_skip(self.name):
                    logger.warning(
                        f"AV联盟 连续限速，熔断 {int(SOURCE_BREAKER.cooldown)} 秒内跳过该源"
                    )
                    return None
                AvLeagueScraper._backoff_until = time.monotonic() + self._RATE_LIMIT_BACKOFF
                logger.warning(
                    f"AV联盟 触发限速(429)，暂停 {int(self._RATE_LIMIT_BACKOFF)}s 后重试: {url}"
                )
                await asyncio.sleep(self._RATE_LIMIT_BACKOFF)
                return await client.get_text(url, headers=self._headers())
            raise
        finally:
            AvLeagueScraper._last_request_ts = time.monotonic()

    async def search(self, name: str) -> Optional[str]:
        """按姓名找演员详情页 URL。

        2026-12-27 起优先查本地女优索引（`avleague_index`，由可正常访问的女优
        列表页离线建立）：站内搜索 `/search/search.php` 对部分出口 IP 恒定 403，
        以前整源被跳过 → 身高只能落到维基（维基 infobox 常写错，如水森翠 178→165）。
        索引未命中时再退回 search.php 探测一次（不记熔断失败）。
        """
        try:
            from app.services import avleague_index

            aid = await avleague_index.resolve_actress_id(name)
            if aid:
                return f"{self.base_url}/actress/{aid}.html"
        except Exception as e:
            logger.debug(f"AV联盟 索引查询失败 {name}: {e}")

        encoded = quote(name)
        search_url = f"{self.base_url}/search/search.php?k={encoded}"

        # 🔴 2026-12-04：AVリーグ /search/search.php 对内置 xray 出口（实测美国节点）
        # 返回 403，直连反而 200。该站为日本公开站、无需代理，故这里显式直连
        # （proxy=""），避免走 get_effective_proxy_url() 被代理出口封禁。
        # 同时详情页标签已由 <div class="l-box"> 改为 <article class="l-box">，
        # 旧 xpath 只匹配 div ⇒ boxes 恒空 ⇒ 搜索永远返回 None。改为通配 tag。
        async with AsyncHttpClient(timeout=20, proxy="") as client:
            try:
                html_text = await self._throttled_get(
                    client, search_url, count_failure=False
                )
                if not html_text:
                    return None

                html = etree.fromstring(html_text, etree.HTMLParser())

                # 结果块: <article class="l-box"><div class="l-name"><a href="/actress/{id}.html">名字</a></div></article>
                # 🔴 2026-12-04：匹配规则收紧。原来用裸子串比较，
                #    "Rio" 命中 "RION（りおん）"（另一个 105J 的女优）⇒ 会写错人。
                #    现在：规范化后完全相等才算；日文名允许包含（容忍「三上 悠亜」空格、
                #    后缀「（かな）」等），拉丁字母名要求完全相等。
                def _norm(s: str) -> str:
                    return re.sub(r"[\s　・,，、.。_\-—–~～!！?？:：;；'\"“”‘’()（）\[\]【】<>《》|/\\]+", "", s or "").lower()

                q = _norm(name)
                has_cjk = bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", name or ""))

                def _match(text: str) -> bool:
                    t = _norm(text)
                    if not t or not q:
                        return False
                    if t == q:
                        return True
                    # 日文名：允许页面名更完整（含别名/后缀），但仍要求查询名整体出现
                    return has_cjk and q in t

                boxes = html.xpath('//*[contains(@class, "l-box")]')
                for box in boxes:
                    link = box.xpath('.//a[contains(@href, "/actress/")][1]')
                    if not link:
                        continue
                    href = link[0].get("href", "")
                    text = "".join(link[0].xpath(".//text()")).strip()
                    if _match(text):
                        return href if href.startswith("http") else f"{self.base_url}{href}"

                # 兜底：整页直接找 /actress/{id}.html 链接（l-box 结构再变也不失效）
                for link in html.xpath('//a[contains(@href, "/actress/")]'):
                    text = "".join(link.xpath(".//text()")).strip()
                    if not text:
                        continue
                    if _match(text):
                        href = link.get("href", "")
                        return href if href.startswith("http") else f"{self.base_url}{href}"

                # 🔴 删掉「无精确匹配取第一个结果」的兜底：
                #    搜不到就该返回 None 让其他源补，取第一条等于随机抓一个人。
                if boxes:
                    logger.info(f"AV联盟 无精确匹配，放弃（不做首条兜底）: {name}")

            except Exception as e:
                logger.debug(f"AV联盟 搜索失败 {name}: {e}")

        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        """抓取 AV联盟 演员详情页"""
        async with AsyncHttpClient(timeout=20) as client:
            try:
                html_text = await self._throttled_get(client, url)
            except Exception as e:
                logger.debug(f"AV联盟 抓取失败 {url}: {e}")
                return None
        if not html_text:
            return None
        return self.parse_profile_html(html_text, url)

    def parse_profile_html(self, html_text: str, url: str) -> Optional[ActorProfile]:
        """解析 AV联盟 演员详情页 HTML（与抓取分离，便于离线批量脚本/单测复用）。"""
        try:
            html = etree.fromstring(html_text, etree.HTMLParser())

            # 姓名与读音: <h1 id="j-prof">天神羽衣（あまがみうい）</h1>
            h1_elems = html.xpath('//h1[@id="j-prof"]//text()')
            if not h1_elems:
                h1_elems = html.xpath('//h1//text()')
            raw_name = "".join(h1_elems).strip()
            if not raw_name:
                return None

            # h1 可能是「主名（读音）別名 : 旧名、别名…」格式（改名前后的条目会这样写）
            extra_aliases: list[str] = []
            if "別名" in raw_name:
                head, _, tail = raw_name.partition("別名")
                raw_name = head.strip(" \u3000:：")
                tail = tail.strip(" \u3000:：")
                extra_aliases = [x.strip() for x in re.split(r"[、,，/／]", tail) if x.strip()]

            name = raw_name
            reading = None
            if match := re.search(r"^(.*?)[（(]([^）)]*)[）)]$", raw_name):
                name = match.group(1).strip()
                reading = match.group(2).strip()

            profile = ActorProfile(name=name, source=self.name, source_url=url)
            aliases: list[str] = []
            if reading:
                # 读音写入别名，便于按读音匹配；不覆盖 name_jp（保持日文名=汉字名，利于后续搜索）
                aliases.append(reading)
            for a in extra_aliases:
                if a and a not in aliases and a != name:
                    aliases.append(a)
            if aliases:
                profile.alias = ",".join(aliases)

            # 头像：顔写真（-s.jpg 脸部小图）优先
            avatar_elems = html.xpath('//img[contains(@alt, "顔写真")]/@src')
            if not avatar_elems:
                avatar_elems = html.xpath('//img[contains(@src, "/image/act/")][1]/@src')
            if avatar_elems:
                avatar = avatar_elems[0]
                if avatar.startswith("/"):
                    avatar = f"{self.base_url}{avatar}"
                profile.avatar_url = avatar

            # 资料表: <tr><th>日文标签</th><td>值</td></tr>
            social_links = {}
            for row in html.xpath('//tr[th]'):
                th = "".join(row.xpath(".//th//text()")).strip()
                td = "".join(row.xpath(".//td//text()")).strip()
                field_key = self._TH_FIELD_MAP.get(th, th)

                if field_key == "三围":
                    # 格式: B:80（E） / W:56 / H:75
                    if match := re.search(r"B[:：]?\s*(\d+)", td):
                        profile.bust = int(match.group(1))
                    if match := re.search(r"W[:：]?\s*(\d+)", td):
                        profile.waist = int(match.group(1))
                    if match := re.search(r"H[:：]?\s*(\d+)", td):
                        profile.hip = int(match.group(1))
                    if match := re.search(r"[（(]([A-Za-z])[）)]", td):
                        profile.cup = match.group(1).upper()
                elif field_key == "身高":
                    if match := re.search(r"(\d+)", td):
                        profile.height = int(match.group(1))
                elif field_key == "出生日期":
                    # 格式: 2004年9月1日（21歳）
                    if match := re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", td):
                        profile.birth_date = (
                            f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
                        )
                    if match := re.search(r"(\d{1,3})歳", td):
                        profile.age = int(match.group(1))
                elif field_key == "出生地":
                    profile.birthplace = clean_profile_text(td)
                elif field_key == "出道":
                    if match := re.search(r"(\d{4})", td):
                        profile.debut_year = int(match.group(1))
                elif field_key in ("推特", "Instagram"):
                    link_elems = row.xpath('.//td//a/@href')
                    if link_elems:
                        key = "twitter" if field_key == "推特" else "instagram"
                        social_links[key] = link_elems[0]
                elif field_key == "标签":
                    # AV联盟"タグ"行: <a>可愛い</a>、<a>20代</a>…（风格/年龄类标签）
                    tag_elems = row.xpath('.//td//a//text()')
                    tags = [t for t in (clean_profile_text(x) for x in tag_elems) if t]
                    if tags:
                        profile.tags = tags

            if social_links:
                profile.social_links = social_links

            return profile

        except Exception as e:
            logger.debug(f"AV联盟 解析失败 {url}: {e}")
            return None


# ==========================================
# DMM 官方 Affiliate API（ActressSearch）
# ==========================================

class DMMApiActressScraper(BaseActorProfileScraper):
    """FANZA/DMM 官方 Affiliate API v3 —— 演员资料（ActressSearch）。

    🔴 为什么用 API 而不是抓页面（2026-12-04 实测）：
      dmm.co.jp 已改成 Next.js 前端渲染 + JS 年龄确认，服务端 HTML 里
      `三上`/`出演`/`actress` 出现 0 次，带 age_check_done=1 仍被 20 次
      重定向打回年龄页。所以「换日本出口」解决不了，只能走官方 API。

    返回字段：生日 / 身高 / 三围 / 罩杯 / 出身 / 头像 —— 正好补 AV联盟 的缺口。

    凭据（二选一，都没有则本源静默跳过，不产生任何请求）：
      1. 环境变量 DMM_API_ID / DMM_AFFILIATE_ID
      2. data/config/dmm_api.json：{"api_id": "...", "affiliate_id": "..."}
    申请地址：https://affiliate.dmm.com/ （免费）
    """

    name = "dmm_api_actress"
    display_name = "DMM 官方 API"
    base_url = "https://api.dmm.com/affiliate/v3"

    _creds_cache: Optional[tuple[str, str]] = None

    @classmethod
    def load_credentials(cls) -> tuple[str, str]:
        if cls._creds_cache is not None:
            return cls._creds_cache
        api_id = (os.environ.get("DMM_API_ID") or "").strip()
        aff = (os.environ.get("DMM_AFFILIATE_ID") or "").strip()
        if not (api_id and aff):
            candidates = []
            try:
                from app.config.manager import get_config_manager
                candidates.append(
                    Path(get_config_manager().computed.data_dir) / "config" / "dmm_api.json"
                )
            except Exception:
                pass
            candidates.append(Path("data/config/dmm_api.json"))
            for p in candidates:
                try:
                    if p.exists():
                        d = json.loads(p.read_text(encoding="utf-8"))
                        api_id = api_id or str(d.get("api_id") or "").strip()
                        aff = aff or str(d.get("affiliate_id") or "").strip()
                        if api_id and aff:
                            break
                except Exception as e:
                    logger.debug(f"读取 DMM API 凭据失败 {p}: {e}")
        cls._creds_cache = (api_id, aff)
        return cls._creds_cache

    async def search(self, name: str) -> Optional[str]:
        # API 版在 get_profile 内一步完成（搜索即详情），这里不单独使用
        return None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        return None

    async def get_profile(self, name: str, name_jp: Optional[str] = None) -> Optional[ActorProfile]:
        api_id, aff = self.load_credentials()
        if not (api_id and aff):
            return None  # 未配置凭据：静默跳过

        seen: set[str] = set()
        for query in [q for q in (name_jp, name) if q]:
            q = query.strip()
            if not q or q in seen:
                continue
            seen.add(q)
            url = (
                f"{self.base_url}/ActressSearch?api_id={quote(api_id)}"
                f"&affiliate_id={quote(aff)}&keyword={quote(q)}&hits=10&output=json"
            )
            try:
                async with AsyncHttpClient(timeout=20) as client:
                    data = await client.get_json(
                        url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
                    )
            except Exception as e:
                logger.debug(f"DMM API 查询失败 {q}: {e}")
                continue

            result = (data or {}).get("result") or {}
            items = result.get("actress") or []
            if not items:
                continue
            hit = next(
                (it for it in items if (it.get("name") or "").strip() == q), None
            ) or items[0]

            def _int(v):
                try:
                    n = int(str(v).strip())
                    return n if 0 < n < 300 else None
                except (TypeError, ValueError):
                    return None

            birthday = (hit.get("birthday") or "").strip()
            name_val = (hit.get("name") or q).strip()
            return ActorProfile(
                name=name_val,
                name_jp=name_val,
                avatar_url=(hit.get("image") or "").strip() or None,
                birth_date=birthday or None,
                height=_int(hit.get("height")),
                bust=_int(hit.get("bust")),
                waist=_int(hit.get("waist")),
                hip=_int(hit.get("hip")),
                cup=(hit.get("cup") or "").strip() or None,
                birthplace=(hit.get("prefectures") or "").strip() or None,
                source="dmm_api",
                source_url=(hit.get("listurl") or "").strip() or None,
            )
        return None


# ==========================================
# JavBus 演员页刮削器（2026-12-07 新增）
# ==========================================

class JavBusActressScraper(BaseActorProfileScraper):
    """JavBus 演员页 —— AV联盟 被 403 时的三围备用源。

    🔴 背景：avleague 会按 IP 封禁（2026-12-05 / 12-07 两次实测 403，一封数小时），
      封禁期间整批「资料补充」只能靠 Wikidata/Wikipedia，只能补生日/简介，
      **身高/三围/罩杯一个都补不到**（440/503 人长期缺三围）。
      实测 javbus 演员页稳定可用且字段齐全：
        河北彩花 → 身高 169cm / 罩杯 E / 胸圍 88 / 腰圍 59 / 臀圍 89 + 头像
      故作为三围主源之一，排在 AV联盟 之后。
    """

    name = "javbus_actress"
    display_name = "JavBus 演员"
    base_url = "https://www.javbus.com"
    _MIN_INTERVAL = 3.0     # 站内请求间隔，避免被封
    _last_ts = 0.0

    _HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
    }

    async def _throttle(self) -> None:
        wait = JavBusActressScraper._last_ts + self._MIN_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        JavBusActressScraper._last_ts = time.monotonic()

    async def _get(self, url: str) -> Optional[str]:
        await self._throttle()
        async with AsyncHttpClient(timeout=25) as client:
            return await client.get_text(url, headers=self._HEADERS)

    async def search(self, name: str) -> Optional[str]:
        """站内搜索演员：/searchstar/{name} → 第一个 /star/xxx 链接。"""
        try:
            html = await self._get(f"{self.base_url}/searchstar/{quote(name)}")
        except Exception as e:
            logger.debug(f"JavBus 演员搜索失败 {name}: {type(e).__name__} {e}")
            return None
        if not html:
            return None
        try:
            doc = etree.fromstring(html, etree.HTMLParser())
        except Exception:
            return None
        links = doc.xpath('//a[contains(@href, "/star/")]')
        if not links:
            return None
        try:
            from app.scraper.wikipedia_scraper import names_match

            for a in links:
                text = "".join(a.xpath(".//text()")).strip()
                href = a.get("href", "")
                if href and text and names_match(name, text):
                    return href if href.startswith("http") else f"{self.base_url}{href}"
        except Exception:
            pass
        href = links[0].get("href", "")
        return (href if href.startswith("http") else f"{self.base_url}{href}") if href else None

    async def scrape_profile(self, url: str) -> Optional[ActorProfile]:
        try:
            html = await self._get(url)
        except Exception as e:
            logger.debug(f"JavBus 演员页抓取失败 {url}: {type(e).__name__} {e}")
            return None
        if not html:
            return None
        try:
            doc = etree.fromstring(html, etree.HTMLParser())
        except Exception:
            return None

        boxes = doc.xpath('//div[contains(@class, "avatar-box")]')
        if not boxes:
            return None
        box = boxes[0]
        text = " | ".join(t.strip() for t in box.xpath(".//text()") if t.strip())

        def _num(label: str) -> Optional[int]:
            # label 支持 "胸圍|胸围" 这种多写法交替
            m = re.search(rf"(?:{label})\s*[:：]\s*(\d{{2,3}})", text)
            return int(m.group(1)) if m else None

        cup_m = re.search(r"罩杯\s*[:：]\s*([A-K])", text, re.IGNORECASE)
        hobby_m = re.search(r"愛好\s*[:：]\s*([^|]+)", text)

        title = (doc.xpath("//title/text()") or [""])[0]
        page_name = title.split(" - ")[0].strip() or (text.split(" | ")[0] if text else "")

        avatar_url = None
        imgs = box.xpath(".//img/@src")
        if imgs and imgs[0]:
            src = imgs[0]
            # 无头像时站点给占位图 nowprinting.gif，别当头像写进库
            if "nowprinting" not in src.lower():
                avatar_url = src if src.startswith("http") else f"{self.base_url}{src}"

        profile = ActorProfile(
            name=page_name,
            height=_num("身高"),
            bust=_num("胸圍|胸围"),
            waist=_num("腰圍|腰围"),
            hip=_num("臀圍|臀围"),
            cup=cup_m.group(1).upper() if cup_m else None,
            hobby=hobby_m.group(1).strip() if hobby_m else None,
            avatar_url=avatar_url,
            source=self.name,
            source_url=url,
        )
        # 只有头像、没有三围/身高/罩杯的页面（如仅有占位页）不算有效资料
        if not any((profile.height, profile.bust, profile.cup)):
            return None
        return profile



_DISPLAY_PAREN_RE = re.compile(r"[（(]([^）)]*)[）)]")


def split_display_name(name: str) -> tuple[str, list[str]]:
    """把「森沢かな（飯岡かなこ）」拆成主名 + 别名列表。

    🔴 2026-12-04：库里不少演员名是把别名塞在括号里的（扫描时按文件夹名拼的），
      直接整串拿去站内搜索必然 0 结果（实测：森沢かな（飯岡かなこ）42 部、
      Rio（柚木ティナ）43 部、北條麻妃 等全部 not_found）。
      这里拆出主名优先搜，别名在主名无结果时再逐个补搜。
    """
    if not name:
        return "", []
    raw = str(name).strip()
    primary = _DISPLAY_PAREN_RE.sub("", raw).strip(" 　-—_·")
    alts: list[str] = []
    _STOP = {"旧名", "別名", "本名", "又名", "原名", "旧芸名", "別名義", "旧名義"}
    for inner in _DISPLAY_PAREN_RE.findall(raw):
        for part in re.split(r"[、,，/／;；・]", inner):
            p = part.strip(" 　-—_·：:")
            if not p or p in _STOP or p == primary or p in alts:
                continue
            alts.append(p)
    return (primary or raw), alts

class ActorProfileScraper:
    """
    统一演员资料刮削器

    自动尝试多个来源获取演员资料
    """

    def __init__(self):
        # 延迟导入避免循环依赖
        from app.scraper.wikipedia_scraper import WikidataScraper, WikipediaScraper
        self._scrapers: list[BaseActorProfileScraper] = [
            AvLeagueScraper(),      # AV联盟：三围/生日/出身/出道/社交/标签最全
            JavBusActressScraper(),  # JavBus 演员页：AV联盟 403 时的三围/身高/罩杯备用源
            DMMApiActressScraper(),  # DMM 官方 API：补 AV联盟 缺的字段（需 api_id/affiliate_id）
            # 🔴 2026-12-04 服务器实测后注销以下源（类保留，源站恢复可加回源序）：
            #   DMMActressScraper  → /idol/-/list/=/keyword=X/ 全 404；dmm.co.jp 已改
            #                        Next.js + JS 年龄确认，服务端 HTML 无任何演员数据
            #   JavWikiScraper     → javwiki.com 域名废弃，DNS 无解析
            #   AVOpenScraper      → /search?q=X 恒返回同一 7KB 空壳页，0 个 /actress/ 链接
            #   AVWikiDBSraper     → 服务器出口 IP 被 TLS 指纹封禁，403；直连也被重置
            # 每多留一个死源，每个演员就多花 10~40 秒无效重试并刷屏错误日志。
            WikidataScraper(),   # Wikidata（结构化：出生日期/出生地/图片）
            WikipediaScraper(),  # Wikipedia ja→zh→en（简介/头像/生日）
            GfriendsScraper(),   # 头像库放最后
        ]

    #: 逐源合并的字段（只填空值，已有值一律不覆盖）
    MERGE_FIELDS = (
        "name_jp", "name_en", "alias", "avatar_url", "birth_date", "height",
        "bust", "waist", "hip", "cup", "birthplace", "hobby", "intro",
        "zodiac", "debut_year",
    )
    #: 这些字段都齐了就不再请求后续源（省时间、避开 avleague 限速）
    CORE_FIELDS = (
        "birth_date", "height", "bust", "waist", "hip", "cup", "birthplace", "avatar_url",
    )

    async def get_profile(
        self,
        name: str,
        name_jp: Optional[str] = None,
        preferred_sources: Optional[list[str]] = None,
        strict_sources: bool = False,
    ) -> Optional[ActorProfile]:
        """按源序**逐字段合并**演员资料（2026-12-04 改造）。

        原实现「第一个返回资料的源即整份采用」：AV联盟 没有出道年份时，
        即使 DMM/百科 有也永远补不进来。现改为：
          1. 按源序依次请求；
          2. 每个源只用来**填空字段**（已有值不覆盖，先到先得）；
          3. 核心字段（生日/身高/三围/罩杯/出身/头像）齐了就停止请求后续源；
          4. 全部源都没有任何字段 → 返回 None。
        """
        # 按优先级尝试
        scrapers_to_use = []

        if preferred_sources:
            for src in preferred_sources:
                for scraper in self._scrapers:
                    if scraper.name == src:
                        scrapers_to_use.append(scraper)
                        break

        # strict_sources=True：只用 preferred_sources 指定的源（如「只用 AV联盟 复核身高」），
        # 不再追加其他源兜底 —— 否则 AV联盟 未收录的演员会落到维基写入低可信数据。
        if not strict_sources:
            for scraper in self._scrapers:
                if scraper not in scrapers_to_use:
                    scrapers_to_use.append(scraper)

        if strict_sources and not scrapers_to_use:
            logger.warning(f"严格来源模式但未匹配到任何来源: {preferred_sources}")
            return None

        merged = ActorProfile(name=name)
        used: list[str] = []
        last_error = None

        # 主名优先，括号里的别名作为后备（多数情况主名就能命中，不额外发请求）
        # ⚠️ 例外：主名是「纯英文短名」（Rio / MINAMO / JULIA）时歧义极大，
        #    实测 Rio（柚木ティナ）用主名匹配到另一个同名女优（105cm/J 完全不是她），
        #    这类改为先用括号里的日文别名搜。
        primary, alt_names = split_display_name(name)
        _cjk = re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", primary or "")
        variants_alias_first = bool(alt_names) and not _cjk and len(primary or "") <= 10
        if variants_alias_first:
            search_variants = alt_names + [primary]
        else:
            search_variants = [primary] + [a for a in alt_names if a != primary]

        for scraper in scrapers_to_use:
            if all(getattr(merged, f, None) for f in self.CORE_FIELDS):
                break  # 核心字段已齐，省掉后续请求
            if SOURCE_BREAKER.should_skip(scraper.name):
                continue
            profile = None
            for vi, query in enumerate(search_variants):
                try:
                    profile = await scraper.get_profile(
                        query, name_jp if vi == 0 else None
                    )
                except Exception as e:
                    last_error = e
                    logger.debug(f"来源 {scraper.name} 获取失败 {query}: {e}")
                    profile = None
                if profile and profile.name:
                    if vi > 0:
                        logger.info(f"演员 {name} 主名无结果，用别名「{query}」命中 {scraper.name}")
                    break
                profile = None
            if not profile or not profile.name:
                continue

            got = False
            for f in self.MERGE_FIELDS:
                if getattr(merged, f, None):
                    continue
                value = getattr(profile, f, None)
                if value:
                    setattr(merged, f, value)
                    got = True
            if profile.social_links:
                before = dict(merged.social_links or {})
                before.update({k: v for k, v in profile.social_links.items() if v})
                if before != (merged.social_links or {}):
                    merged.social_links = before
                    got = True
            if getattr(profile, "tags", None):
                merged.tags = list(dict.fromkeys((merged.tags or []) + list(profile.tags))) or None
                got = True

            used.append(scraper.name)
            if not merged.source:
                merged.source = profile.source or scraper.name
                merged.source_url = profile.source_url

            # 来源标题与演员名不同 ⇒ 多半是「艺名/曾用名」（如 田中レモン → 楓カレン）。
            # 记进 alias 供人工识别合并，避免下次又被判成「查无此人」。
            try:
                from app.scraper.wikipedia_scraper import names_match

                pname = (profile.name or "").strip()
                if pname and not names_match(name, pname):
                    parts = [x.strip() for x in (merged.alias or "").split(",") if x.strip()]
                    if pname not in parts and pname != (name or "").strip():
                        parts.append(pname)
                        merged.alias = ",".join(parts)
                        logger.info(f"演员 {name} 来源标题为「{pname}」，按艺名记入 alias")
            except Exception:
                pass
            logger.info(
                f"演员 {name} 资料命中 {scraper.name}"
                f"（{'新增字段' if got else '无新增字段'}，累计来源 {len(used)} 个）"
            )

        if not used:
            if last_error:
                logger.debug(f"所有来源获取失败: {last_error}")
            return None

        # 后处理：星座按生日补算；出道年份尝试从简介解析
        if not merged.zodiac and merged.birth_date:
            merged.zodiac = compute_zodiac(merged.birth_date)
        if not merged.debut_year and merged.intro:
            merged.debut_year = parse_debut_year(merged.intro)

        if not any(getattr(merged, f, None) for f in self.MERGE_FIELDS):
            return None

        if len(used) > 1:
            logger.info(f"演员 {name} 资料由 {len(used)} 个来源合并: {'+'.join(used)}")
        return merged

    async def get_avatar(self, name: str, name_jp: Optional[str] = None) -> Optional[str]:
        """
        获取演员头像URL（优先使用头像库）

        Args:
            name: 演员姓名
            name_jp: 日文名

        Returns:
            头像URL
        """
        # 优先从 Gfriends 获取
        gfriends = GfriendsScraper()
        avatar_url = await gfriends.search(name_jp or name)
        if avatar_url:
            return avatar_url

        # 其他来源
        for scraper in self._scrapers:
            if scraper.name == "gfriends":
                continue
            try:
                profile = await scraper.get_profile(name, name_jp)
                if profile and profile.avatar_url:
                    return profile.avatar_url
            except Exception:
                continue

        return None


def get_actor_profile_scraper() -> ActorProfileScraper:
    """获取统一刮削器实例"""
    return ActorProfileScraper()
