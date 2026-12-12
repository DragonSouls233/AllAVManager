"""Wikipedia / Wikidata 演员资料刮削器

通过 Wikidata SPARQL 查询和 Wikipedia API 获取演员的权威资料：
- 中文名 / 日文名 / 英文名 / 别名
- 出生日期 / 出生地
- 简介（Wikipedia 摘要）
- 头像（Wikidata P18 图片属性）

数据流：
1. Wikidata SPARQL 查询：按演员名匹配 QID（实体 ID）
2. Wikidata REST API：获取 P18（图片）、P19（出生地）、P569（出生日期）等属性
3. Wikipedia API：获取简介摘要

参考 Hazard804-mdcx 的 Wikipedia 演员资料集成思路。
"""

import re
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from app.config.manager import get_config
from app.utils.logger import get_logger
from app.utils.http_client import get_http_client
from app.utils.wiki_rate_limiter import wiki_json

from app.scraper.actor_profile_scrapers import BaseActorProfileScraper, ActorProfile

logger = get_logger(__name__)

# Wikidata SPARQL 端点
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
# Wikidata REST API（获取实体详情）
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
# Wikipedia API（获取摘要）
WIKIPEDIA_API = "https://{lang}.wikipedia.org/api/rest_v1/page/summary/{title}"
WIKIPEDIA_SEARCH = "https://{lang}.wikipedia.org/w/api.php"

# User-Agent（Wikidata/Wikipedia 要求标识）
USER_AGENT = "MDCX/3.0 (https://github.com/mdcx)"

# 受賞歴 章节标题（日文维基荣誉段落）
HONOR_SECTION_RE = re.compile(r"^=+\s*受賞(?:歴|賞)?.{0,8}=+$", re.M)
# wiki 链接 [[A]] / [[A|B]] -> B
WIKI_LINK_RE = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
# 无引用 ref、模板、HTML 注释（简单清洗）
WIKI_REF_RE = re.compile(r"<ref[^>]*>.*?</ref>|<ref[^>]*/>", re.S)
WIKI_TEMPLATE_RE = re.compile(r"\{\{[^{}]*\}\}")
WIKI_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def clean_wiki_markup(text: str) -> str:
    """清洗维基标记，保留纯文本"""
    if not text:
        return ""
    text = WIKI_REF_RE.sub("", text)
    text = WIKI_TEMPLATE_RE.sub("", text)
    text = WIKI_COMMENT_RE.sub("", text)
    text = WIKI_LINK_RE.sub(r"\1", text)
    text = text.replace("'''", "").replace("''", "").replace("&nbsp;", " ")
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


_NAME_STRIP_RE = re.compile(r"[\s　・,，、.。_\-—–~～!！?？:：;；'\"“”‘’()（）\[\]【】<>《》|/\\]+")

#: 人物简介的典型句式：「X は、日本のAV女優／タレント／モデル…」
_PERSONA_RE = re.compile(
    r"(AV女優|AV男優|アダルトビデオ女優|女優|男優|タレント|モデル|俳優|芸能人|YouTuber|アイドル|声優)"
)
#: 机构/作品类条目特征 —— 出现这些就不是演员本人
_ORG_RE = re.compile(
    r"(メーカー|株式会社|有限会社|レーベル|シリーズ|ゲーム|アニメ|映画|作品|ブランド|出版社|雑誌|"
    r"事務所|プロダクション|グループ|楽曲|アルバム|ドラマ|漫画|小説)"
)


def _looks_like_person(extract: str, query: str, title: str) -> bool:
    """标题与姓名不一致时，判断该页面到底是不是这个人（而不是厂商/作品/游戏）。

    🔴 2026-12-04 二次事故：只按「正文提到姓名」就接受，结果 春陽モカ 命中了
      「株式会社ワンズファクトリー」页面（厂页会列一堆专属女优，必然提到她）。
    现在要求同时满足：
      ① 摘要（前 200 字）里出现姓名；
      ② 摘要是人名句式（含 女優/タレント/モデル…）；
      ③ 摘要开头不是机构/作品词（メーカー/株式会社/ゲーム/アニメ…）。
    """
    if not extract:
        return False
    head = extract[:200]
    # 姓名可能出现在条目的「旧芸名/別名」位置，放宽到前 500 字
    if _norm_name(query) not in _norm_name(extract[:500]):
        return False
    if not _PERSONA_RE.search(head):
        return False
    if _ORG_RE.search(extract[:120]):
        return False
    return True


def _norm_name(s: Optional[str]) -> str:
    if not s:
        return ""
    return _NAME_STRIP_RE.sub("", str(s)).lower()


def names_match(query: str, title: Optional[str]) -> bool:
    """标题是否确实指向这个演员。

    🔴 2026-12-04 事故：Wikipedia 搜索取第一条结果、不校验标题，导致
      - 涼宮遙香 → 命中动画《君が望む永遠》，把游戏发售日写进生日、游戏介绍写进简介
      - 田中レモン → name_jp 被写成「楓カレン」（另一个演员），简介也串了
    规则：去空白/标点后，其一包含另一方即认为匹配（容忍「三上悠亜/三上悠亞」
    这类异体字差异不在此列，宁缺毋滥——写错资料的代价远高于少补一个人）。
    """
    a, b = _norm_name(query), _norm_name(title)
    if not a or not b:
        return False
    return a in b or b in a


def _extract_infobox_measurements(wikitext: str):
    """从日文维基 infobox 提取 身高/三围/罩杯。

    常见写法（不同条目格式不一，都要兼容）：
        身長 = 163
        カップ = G
        スリーサイズ = 88-59-89 / 88 - 59 - 89 / B88・W59・H89 / 88・59・89
    返回 (height, bust, waist, hip, cup)，缺失为 None。
    """
    if not wikitext:
        return None, None, None, None, None

    height = None
    m = re.search(r"身長\s*=\s*(\d{2,3})", wikitext)
    if m:
        height = int(m.group(1))

    cup = None
    m = re.search(r"カップ\s*=\s*([A-K])", wikitext, re.IGNORECASE)
    if m:
        cup = m.group(1).upper()

    bust = waist = hip = None
    m = re.search(
        r"スリーサイズ\s*=\s*(?:B)?\s*(\d{2,3})\s*[-・ー/]\s*(?:W)?\s*(\d{2,3})\s*[-・ー/]\s*(?:H)?\s*(\d{2,3})",
        wikitext,
    )
    if m:
        bust, waist, hip = int(m.group(1)), int(m.group(2)), int(m.group(3))

    return height, bust, waist, hip, cup


def extract_honor_tags(wikitext: str, limit: int = 15) -> list[str]:
    """从日文维基 wikitext 的『受賞歴』章节提取荣誉标签

    典型内容:
        === 受賞歴 ===
        * 2019年、[[FANZAアダルトアワード2019]] 優秀女優賞
        * 2022年、'''キングスコート 年間売上ランキング 第1位'''
    """
    if not wikitext:
        return []
    tags: list[str] = []
    in_honor = False
    for raw in wikitext.splitlines():
        line = raw.strip()
        if not line:
            continue
        if HONOR_SECTION_RE.search(line):
            in_honor = True
            continue
        if in_honor:
            # 到达下一个章节则结束
            if line.startswith("="):
                break
            if not line.startswith("*"):
                continue
            clean = clean_wiki_markup(line.lstrip("* "))
            # 去掉行内列标记（; 序号: 说明 形式）与冗余空项
            clean = re.sub(r"^\d+[.:、]\s*", "", clean)
            if clean and clean not in tags:
                tags.append(clean)
                if len(tags) >= limit:
                    break
    return tags


async def fetch_wikipedia_intro_and_tags(
    name: str, name_jp: Optional[str], client
) -> tuple[Optional[str], list[str]]:
    """从 Wikipedia 获取演员简介摘要 + 荣誉标签（受賞歴）

    优先日文维基（AV 女优资料更全，受賞歴 通常只有日文条目有），
    摘要回退中文/英文。返回 (intro, tags)。
    """
    intro = None
    tags: list[str] = []
    for lang, query_name in [("ja", name_jp), ("zh", name), ("en", name)]:
        if not query_name:
            continue
        try:
            # 1) 搜索精确匹配的页面标题
            search_url = (
                f"{WIKIPEDIA_SEARCH.format(lang=lang)}?action=query"
                f"&list=search&srsearch={quote(query_name)}&srlimit=5&format=json"
            )
            headers = {"User-Agent": USER_AGENT}
            search_data = await wiki_json(client, search_url, headers=headers)
            results = search_data.get("query", {}).get("search", [])
            if not results:
                continue
            # 🔴 同 WikipediaScraper.search：必须校验标题，否则会把同名动漫/厂商的介绍
            #    写进演员 intro（2026-12-04 事故）。
            title = None
            # 与 search() 同一顺序：先精确同名，再退回正文提及（2026-12-07 修正）
            exact_t, fuzzy_t = None, None
            for r in results[:5]:
                t = r.get("title") or ""
                if not t:
                    continue
                if names_match(query_name, t):
                    exact_t = t
                    break
                if fuzzy_t is None:
                    snip = re.sub(r"<[^>]+>", "", r.get("snippet") or "")
                    if _norm_name(query_name) and _norm_name(query_name) in _norm_name(snip):
                        fuzzy_t = t  # 候选，下面用摘要复核
            title = exact_t or fuzzy_t
            if not title:
                logger.debug(f"Wikipedia {lang} 摘要标题不匹配，跳过: {query_name}")
                continue

            # 2) 摘要（rest_v1）
            summary_url = WIKIPEDIA_API.format(lang=lang, title=quote(title))
            summary_data = await wiki_json(client, summary_url, headers=headers)
            extract = summary_data.get("extract")
            # 标题不一致时必须是「人物条目」才采信（厂商页/游戏条目会提到姓名）
            if extract and not names_match(query_name, title):
                if not _looks_like_person(extract, query_name, title):
                    logger.debug(f"Wikipedia 摘要拒绝非人物条目: {query_name} -> {title}")
                    continue
            if extract and not intro:
                intro = extract[:500] + ("..." if len(extract) > 500 else "")

            # 3) 日文维基完整 wikitext -> 受賞歴 荣誉标签
            if lang == "ja" and not tags:
                wt_url = (
                    f"{WIKIPEDIA_SEARCH.format(lang=lang)}?action=parse"
                    f"&page={quote(title)}&prop=wikitext&format=json&formatversion=2"
                )
                wt_data = await wiki_json(client, wt_url, headers=headers)
                wikitext = wt_data.get("parse", {}).get("wikitext")
                if wikitext:
                    tags = extract_honor_tags(wikitext)

            # 日文维基是权威来源，拿到即停
            if lang == "ja" or intro:
                break
        except Exception as e:
            logger.debug(f"Wikipedia {lang} 获取失败 {query_name}: {e}")
            continue
    return intro, tags


class WikidataScraper(BaseActorProfileScraper):
    """Wikidata 演员资料刮削器

    通过 Wikidata SPARQL 查询匹配演员实体，再获取详细属性。
    Wikidata 提供结构化的多语言数据，包括：
    - P1477: 出生名
    - P1449: 别名
    - P569: 出生日期
    - P19: 出生地
    - P18: 图片
    - P856: 官方网站
    """

    name = "wikidata"
    display_name = "Wikidata"
    base_url = "https://www.wikidata.org"

    def __init__(self):
        self._http = None
        #: search_key -> 原始查询姓名（标题不一致时用来复核是不是同一个人）
        self._query_map: dict[str, str] = {}

    async def _get_client(self):
        if self._http is None:
            # 🔴 2026-12-04：get_http_client() 是 async，漏了 await 会让 _http 变成
            # coroutine → 后续 get_json 抛 AttributeError → 被 except 静默吞掉 →
            # 该源永远返回 None（等于从未生效）。
            self._http = await get_http_client()
        return self._http

    async def search(self, name: str) -> Optional[str]:
        """搜索演员，返回 Wikidata QID（如 Q123456）

        2026-12-04：改用官方 wbsearchentities（Wikidata 全站索引检索），
        不再走 SPARQL —— 旧 SPARQL 是 4 段 UNION + 职业约束：
          ① URL 约 1.6KB，服务器实测连续 3 次超时；
          ② 很多女优职业标为タレント/モデル，被 P106=AV女優 约束过滤成 0 结果。
        wbsearchentities 返回带 description，可直接按 AV/女優 关键词判重。
        """
        client = await self._get_client()
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

        keywords = ("AV", "女優", "actress", "adult", "モデル")
        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()

        for lang in ("ja", "zh", "en"):
            try:
                url = (
                    f"{WIKIDATA_API}?action=wbsearchentities&search={quote(name)}"
                    f"&language={lang}&uselang={lang}&limit=10&format=json"
                )
                data = await wiki_json(client, url, headers=headers)
            except Exception as e:
                logger.debug(f"Wikidata 检索失败 {name}@{lang}: {e}")
                continue
            for item in data.get("search", []):
                qid = item.get("id") or ""
                if not qid or qid in seen:
                    continue
                seen.add(qid)
                desc = item.get("description") or ""
                # 🔴 只接受「按标签直接命中」且标签与姓名一致的结果。
                #    仅按别名/模糊命中时容易抓到同名素人、男优甚至作品条目，
                #    写错资料的代价高于少补一个人（2026-12-04 事故）。
                match = item.get("match") or {}
                mtext = match.get("text") or item.get("label") or ""
                # 标签一致 → 同一人；match.type == "alias" → 曾用名/艺名（如 田中レモン→楓カレン）
                if not names_match(name, mtext) and match.get("type") != "alias":
                    continue
                candidates.append((qid, desc))
            if candidates:
                break  # 日文检索有结果就不必再翻中/英

        if not candidates:
            logger.debug(f"Wikidata 未找到匹配: {name}")
            return None

        for qid, desc in candidates:
            if any(k.lower() in desc.lower() for k in keywords):
                logger.info(f"Wikidata 匹配: {name} → {qid} ({desc[:40]})")
                return qid

        # 没有任何描述命中时保守放弃（同名素人/男优误配代价高于收益）
        logger.debug(f"Wikidata 命中但描述不含 AV/女優，跳过: {name} {[d for _, d in candidates[:3]]}")
        return None

    async def scrape_profile(self, qid: str) -> Optional[ActorProfile]:
        """抓取 Wikidata 实体详情

        通过 wbgetentities API 获取属性，包括：
        - labels（多语言名称）
        - aliases（别名）
        - claims（P569 出生日期、P19 出生地、P18 图片等）
        """
        client = await self._get_client()

        try:
            url = f"{WIKIDATA_API}?action=wbgetentities&ids={qid}&format=json&languages=zh|ja|en&props=labels|aliases|claims|descriptions"
            headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

            data = await wiki_json(client, url, headers=headers)
            entities = data.get("entities", {})
            entity = entities.get(qid)
            if not entity:
                return None

            # 提取多语言名称
            labels = entity.get("labels", {})
            name_jp = labels.get("ja", {}).get("value")
            name_zh = labels.get("zh", {}).get("value")
            name_en = labels.get("en", {}).get("value")
            name = name_zh or name_jp or name_en or ""

            # 提取别名（多语言）
            aliases = entity.get("aliases", {})
            alias_list = []
            for lang in ("ja", "zh", "en"):
                for alias in aliases.get(lang, []):
                    val = alias.get("value")
                    if val and val not in alias_list and val != name:
                        alias_list.append(val)
            alias_str = ", ".join(alias_list[:5]) if alias_list else None

            # 提取属性（claims）
            claims = entity.get("claims", {})

            # P569: 出生日期
            birth_date = self._extract_date_claim(claims, "P569")

            # P19: 出生地（取地名）
            birthplace = await self._extract_entity_label(claims, "P19", client)

            # P18: 图片
            avatar_url = None
            if "P18" in claims:
                p18 = claims["P18"][0]
                img_filename = p18.get("mainsnak", {}).get("datavalue", {}).get("value")
                if img_filename:
                    # Wikimedia 图片 URL 需要特殊计算（md5 前缀）
                    avatar_url = self._build_commons_url(img_filename)

            # 获取简介与荣誉标签（从 Wikipedia，日文维基受賞歴优先）
            intro, tags = await fetch_wikipedia_intro_and_tags(name, name_jp, client)

            # 社交账号（v3.4 新增，从 Wikidata claims 提取）
            social_links = self._extract_social_links(claims)

            profile = ActorProfile(
                name=name,
                name_jp=name_jp,
                name_en=name_en,
                alias=alias_str,
                avatar_url=avatar_url,
                birth_date=birth_date,
                birthplace=birthplace,
                intro=intro,
                tags=tags or None,
                social_links=social_links,
                source="wikidata",
                source_url=f"https://www.wikidata.org/wiki/{qid}",
            )
            logger.info(f"Wikidata 抓取完成: {name} ({qid})")
            return profile

        except Exception as e:
            logger.error(f"Wikidata 详情抓取失败 {qid}: {e}")
            return None

    def _extract_date_claim(self, claims: dict, prop: str) -> Optional[str]:
        """从 claims 中提取日期值（格式化为 YYYY-MM-DD）"""
        if prop not in claims:
            return None
        try:
            claim = claims[prop][0]
            value = claim.get("mainsnak", {}).get("datavalue", {}).get("value", {})
            time_str = value.get("time", "")
            # Wikidata 时间格式：+2000-01-01T00:00:00Z
            match = re.match(r"\+[+-]?(\d{4}-\d{2}-\d{2})", time_str)
            if match:
                return match.group(1)
            # 仅年份
            match = re.match(r"\+[+-]?(\d{4})", time_str)
            if match:
                return match.group(1)
        except Exception:
            pass
        return None

    async def _extract_entity_label(self, claims: dict, prop: str, client) -> Optional[str]:
        """从 claims 中提取实体引用的标签（如出生地地名）"""
        if prop not in claims:
            return None
        try:
            claim = claims[prop][0]
            qid = claim.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
            if not qid:
                return None
            # 查询该实体的标签
            url = f"{WIKIDATA_API}?action=wbgetentities&ids={qid}&format=json&languages=zh|ja|en&props=labels"
            headers = {"User-Agent": USER_AGENT}
            data = await wiki_json(client, url, headers=headers)
            entity = data.get("entities", {}).get(qid, {})
            labels = entity.get("labels", {})
            return labels.get("zh", {}).get("value") or labels.get("ja", {}).get("value") or labels.get("en", {}).get("value")
        except Exception:
            return None

    def _build_commons_url(self, filename: str) -> str:
        """构造 Wikimedia Commons 图片 URL

        格式：https://commons.wikimedia.org/wiki/Special:FilePath/<filename>
        """
        # 去掉前导 "File:"
        if filename.startswith("File:"):
            filename = filename[5:]
        encoded = quote(filename)
        return f"https://commons.wikimedia.org/wiki/Special:FilePath/{encoded}"

    def _extract_social_links(self, claims: dict) -> Optional[dict]:
        """从 Wikidata claims 提取社交账号链接（v3.4 新增）

        支持的 Wikidata 属性：
        - P2002: Twitter 用户名
        - P2003: Instagram 用户名
        - P2013: Facebook 用户名
        - P2397: YouTube 频道 ID
        - P4264: LinkedIn 公司名
        - P856: 官方网站
        """
        social = {}
        # 属性 -> (平台名, URL 模板)
        prop_map = {
            "P2002": ("twitter", "https://twitter.com/{}"),
            "P2003": ("instagram", "https://www.instagram.com/{}"),
            "P2013": ("facebook", "https://www.facebook.com/{}"),
            "P2397": ("youtube", "https://www.youtube.com/channel/{}"),
            "P4264": ("linkedin", "https://www.linkedin.com/company/{}"),
        }
        for prop, (platform, url_template) in prop_map.items():
            if prop in claims:
                try:
                    value = claims[prop][0].get("mainsnak", {}).get("datavalue", {}).get("value")
                    if value:
                        social[platform] = url_template.format(value)
                except (IndexError, KeyError, TypeError):
                    pass
        # P856: 官方网站（直接是 URL）
        if "P856" in claims:
            try:
                official = claims["P856"][0].get("mainsnak", {}).get("datavalue", {}).get("value")
                if official:
                    social["official"] = official
            except (IndexError, KeyError, TypeError):
                pass
        return social if social else None

    async def _fetch_wikipedia_summary(
        self, name: str, name_jp: Optional[str], client
    ) -> Optional[str]:
        """从 Wikipedia 获取演员简介摘要

        优先日文维基（AV 女优资料更全），回退中文和英文
        """
        # 按优先级尝试不同语言
        for lang, query_name in [("ja", name_jp), ("zh", name), ("en", name)]:
            if not query_name:
                continue
            try:
                # 先搜索精确匹配的页面标题
                search_url = f"{WIKIPEDIA_SEARCH.format(lang=lang)}?action=query&list=search&srsearch={quote(query_name)}&srlimit=1&format=json"
                headers = {"User-Agent": USER_AGENT}
                search_data = await wiki_json(client, search_url, headers=headers)
                search_results = search_data.get("query", {}).get("search", [])
                if not search_results:
                    continue
                title = search_results[0].get("title")
                if not title:
                    continue

                # 获取摘要
                summary_url = WIKIPEDIA_API.format(lang=lang, title=quote(title))
                summary_data = await wiki_json(client, summary_url, headers=headers)
                extract = summary_data.get("extract")
                if extract:
                    # 截断到 500 字符
                    return extract[:500] + ("..." if len(extract) > 500 else "")
            except Exception as e:
                logger.debug(f"Wikipedia {lang} 摘要获取失败 {query_name}: {e}")
                continue
        return None


class WikipediaScraper(BaseActorProfileScraper):
    """Wikipedia 演员资料刮削器

    仅使用 Wikipedia API（不依赖 Wikidata SPARQL），
    适合 Wikidata 查询失败时的轻量级兜底。
    """

    name = "wikipedia"
    display_name = "Wikipedia"
    base_url = "https://wikipedia.org"

    def __init__(self):
        self._http = None
        #: search_key -> 原始查询姓名（标题不一致时用来复核是不是同一个人）
        self._query_map: dict[str, str] = {}

    async def _get_client(self):
        if self._http is None:
            # 🔴 2026-12-04：get_http_client() 是 async，漏了 await 会让 _http 变成
            # coroutine → 后续 get_json 抛 AttributeError → 被 except 静默吞掉 →
            # 该源永远返回 None（等于从未生效）。
            self._http = await get_http_client()
        return self._http

    async def search(self, name: str) -> Optional[str]:
        """搜索演员，返回 Wikipedia 页面标题"""
        client = await self._get_client()
        headers = {"User-Agent": USER_AGENT}

        # 优先日文维基
        for lang in ("ja", "zh", "en"):
            try:
                url = f"{WIKIPEDIA_SEARCH.format(lang=lang)}?action=query&list=search&srsearch={quote(name)}&srlimit=5&format=json"
                data = await wiki_json(client, url, headers=headers)
                results = data.get("query", {}).get("search", [])
                # 🔴 必须校验标题：搜索结果第一条往往是同名动漫/游戏/厂商条目。
                # 🔴 2026-12-07 修正顺序：**先全文找精确同名，再退回"正文提及"**。
                #    之前是按结果顺序逐个判断，第 1 条是厂商页且 snippet 里提到该姓名就
                #    立刻返回（春陽モカ → ワンズファクトリー），后面真正的演员条目
                #    （ワンズファクトリー 之后的第 2~5 条）根本没被看到 ⇒ 身高/罩杯全丢。
                #    实测：春陽モカ 维基页面 身長=163，却一直补不到。
                exact = []
                fuzzy = []
                for r in results[:5]:
                    title = r.get("title") or ""
                    if not title:
                        continue
                    if names_match(name, title):
                        exact.append(title)
                        continue
                    snippet = re.sub(r"<[^>]+>", "", r.get("snippet") or "")
                    if _norm_name(name) and _norm_name(name) in _norm_name(snippet):
                        fuzzy.append(title)

                if exact:
                    title = exact[0]
                    self._query_map[f"{lang}:{title}"] = name
                    return f"{lang}:{title}"
                if fuzzy:
                    title = fuzzy[0]
                    logger.info(
                        f"Wikipedia {lang} 标题不匹配但正文提及姓名，待摘要复核: {name} -> {title}"
                    )
                    self._query_map[f"{lang}:{title}"] = name
                    return f"{lang}:{title}"
                if results:
                    logger.debug(
                        f"Wikipedia {lang} 结果与演员名不匹配，跳过: {name} -> "
                        f"{[r.get('title') for r in results[:3]]}"
                    )
            except Exception:
                continue
        return None

    async def scrape_profile(self, search_key: str) -> Optional[ActorProfile]:
        """抓取 Wikipedia 页面摘要"""
        if not search_key or ":" not in search_key:
            return None

        lang, title = search_key.split(":", 1)
        client = await self._get_client()
        headers = {"User-Agent": USER_AGENT}

        try:
            # 获取摘要
            summary_url = WIKIPEDIA_API.format(lang=lang, title=quote(title))
            data = await wiki_json(client, summary_url, headers=headers)

            extract = data.get("extract")
            if not extract:
                return None

            # 🔴 标题与姓名不一致时，用摘要复核：必须是「人名句式」的人才算数，
            #    否则拒绝（厂商页/游戏条目都会提到姓名，2026-12-04 二次事故）。
            query = self._query_map.get(search_key)
            page_title = data.get("title") or title
            if query and not names_match(query, page_title):
                if not _looks_like_person(extract, query, page_title):
                    logger.info(
                        f"Wikipedia 拒绝非人物条目: {query} -> {page_title}"
                        f"（摘要开头: {extract[:40]}）"
                    )
                    return None
                logger.info(f"Wikipedia 校验通过（艺名条目）: {query} -> {page_title}")

            # 尝试从原始数据提取更多信息
            name = data.get("title") or title
            description = data.get("description") or ""

            # 尝试提取出生日期（从描述或摘要）
            birth_date = self._extract_date_from_text(extract + " " + description)

            # 头像（thumbnail）
            avatar_url = data.get("thumbnail", {}).get("source")

            # 🔴 2026-12-07：身高优先补 —— 日文维基 infobox 的「身長」相当可靠
            #    （实测 春陽モカ 163 / 八木奈々 156 / 佐々木あき 165 / 河北彩花 169），
            #    而 AV联盟 经常 403、JavBus 只有约 4 成页面写了身高。
            height, bust, waist, hip, cup = None, None, None, None, None
            if lang == "ja":
                try:
                    wt_url = (
                        f"{WIKIPEDIA_SEARCH.format(lang=lang)}?action=parse"
                        f"&page={quote(title)}&prop=wikitext&format=json&formatversion=2"
                    )
                    wt_data = await wiki_json(client, wt_url, headers=headers)
                    wikitext = (wt_data.get("parse") or {}).get("wikitext") or ""
                    height, bust, waist, hip, cup = _extract_infobox_measurements(wikitext)
                except Exception as e:
                    logger.debug(f"Wikipedia infobox 解析失败 {title}: {e}")

            profile = ActorProfile(
                name=name,
                intro=extract[:500] + ("..." if len(extract) > 500 else ""),
                avatar_url=avatar_url,
                birth_date=birth_date,
                height=height,
                bust=bust,
                waist=waist,
                hip=hip,
                cup=cup,
                source="wikipedia",
                source_url=data.get("content_urls", {}).get("desktop", {}).get("page"),
            )
            logger.info(f"Wikipedia 抓取完成: {name}")
            return profile

        except Exception as e:
            logger.error(f"Wikipedia 详情抓取失败 {search_key}: {e}")
            return None

    def _extract_date_from_text(self, text: str) -> Optional[str]:
        """从文本中提取日期（简化版）"""
        # 匹配 YYYY年MM月DD日 格式
        match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
        if match:
            y, m, d = match.groups()
            return f"{y}-{int(m):02d}-{int(d):02d}"
        # 匹配 YYYY-MM-DD 格式
        match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
        if match:
            return match.group(0)
        # 仅年份
        match = re.search(r"(\d{4})年", text)
        if match:
            return match.group(1)
        return None


__all__ = ["WikidataScraper", "WikipediaScraper"]
