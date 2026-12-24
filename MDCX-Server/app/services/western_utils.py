"""欧美站点专用工具集。

功能：
1. Aylo 品牌 URL 标准化 — 20+ 品牌短名称 ↔ 场景 URL 互转
2. 站点域名 → 品牌映射
3. 标题模糊去重（相似度 > CommunityScrapers 的 0.75 阈值）
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Aylo 品牌站点注册表
# 参考: CommunityScrapers AyloAPI/domains.py
# ---------------------------------------------------------------------------

@dataclass
class AyloBrand:
    name: str
    domain: str
    tags: list[str] = field(default_factory=list)


# 完整的 Aylo 品牌列表（20+ 品牌）
AYLO_BRANDS: list[AyloBrand] = [
    AyloBrand("Brazzers", "brazzers.com", ["Big Tits", "Brazzers"]),
    AyloBrand("Reality Kings", "realitykings.com", ["Reality Kings"]),
    AyloBrand("Mofos", "mofos.com", ["Mofos"]),
    AyloBrand("Digital Playground", "digitalplayground.com", ["Digital Playground"]),
    AyloBrand("Twistys", "twistys.com", ["Twistys"]),
    AyloBrand("Babes", "babes.com", ["Babes"]),
    AyloBrand("Vixen", "vixen.com", ["Vixen"]),
    AyloBrand("Blacked", "blacked.com", ["Blacked", "Black Male"]),
    AyloBrand("Blacked Raw", "blackedraw.com", ["Blacked Raw", "Black Male"]),
    AyloBrand("Tushy", "tushy.com", ["Tushy", "Anal Sex"]),
    AyloBrand("Tushy Raw", "tushyraw.com", ["Tushy Raw", "Anal Sex"]),
    AyloBrand("Deeper", "deeper.com", ["Deeper"]),
    AyloBrand("Milfy", "milfy.com", ["Milfy", "MILF"]),
    AyloBrand("Slayed", "slayed.com", ["Slayed", "Lesbian Sex"]),
    AyloBrand("Wifey", "wifey.com", ["Wifey"]),
    AyloBrand("Naughty America", "naughtyamerica.com", ["Naughty America"]),
    AyloBrand("MYLF", "mylf.com", ["MYLF", "MILF"]),
    AyloBrand("TeamSkeet", "teamskeet.com", ["TeamSkeet"]),
    AyloBrand("Evil Angel", "evilangel.com", ["Evil Angel"]),
    AyloBrand("BangBros", "bangbros.com", ["BangBros"]),
    AyloBrand("PornPros", "pornpros.com", ["PornPros"]),
    AyloBrand("Girlsway", "girlsway.com", ["Girlsway", "Lesbian"]),
    AyloBrand("SexyHub", "sexyhub.com", ["SexyHub"]),
]

# 域名 → 品牌查找
_DOMAIN_TO_BRAND: dict[str, str] = {
    b.domain: b.name for b in AYLO_BRANDS
}
_DOMAIN_TO_TAGS: dict[str, list[str]] = {
    b.domain: b.tags for b in AYLO_BRANDS
}


# ---------------------------------------------------------------------------
# Vixen 网络站点
# ---------------------------------------------------------------------------

VIXEN_SITES: dict[str, str] = {
    "vixen.com": "Vixen",
    "blacked.com": "Blacked",
    "blackedraw.com": "Blacked Raw",
    "tushy.com": "Tushy",
    "tushyraw.com": "Tushy Raw",
    "deeper.com": "Deeper",
    "milfy.com": "Milfy",
    "slayed.com": "Slayed",
    "wifey.com": "Wifey",
}


# ---------------------------------------------------------------------------
# URL 标准化
# ---------------------------------------------------------------------------

def normalize_scene_url(url: str) -> str:
    """标准化欧美场景 URL 为统一格式。

    处理常见变异：
    - 去掉末尾的 /
    - 统一 https
    - 去掉 www.
    - 去掉 URL 中的追踪参数
    - 从短名称还原完整域名

    Examples:
        "brazzers.com/video/123" → "https://www.brazzers.com/video/123"
        "https://vixen.com/trailers/abc" → "https://www.vixen.com/trailers/abc"
    """
    url = url.strip()
    if not url.startswith("http"):
        url = "https://" + url
    url = url.rstrip("/")

    # 去掉追踪参数
    url = re.sub(r"\?.*$", "", url)

    # 标准化域名
    url = re.sub(r"^https?://(www\.)?", "https://www.", url)

    return url


def extract_brand_from_url(url: str) -> Optional[str]:
    """从 URL 中提取品牌名称。

    Examples:
        "https://www.brazzers.com/video/123" → "Brazzers"
        "https://vixen.com/trailers/abc" → "Vixen"
    """
    normalized = normalize_scene_url(url)
    m = re.search(r"https://www\.([^/]+)", normalized)
    if not m:
        return None
    domain = m.group(1).lower()
    return _DOMAIN_TO_BRAND.get(domain)


def get_brand_tags(domain_or_name: str) -> list[str]:
    """获取品牌的默认标签。"""
    for brand in AYLO_BRANDS:
        if brand.name.lower() == domain_or_name.lower() or brand.domain == domain_or_name:
            return brand.tags
    return []


# ---------------------------------------------------------------------------
# 标题相似度匹配（移植自 CommunityScrapers）
# ---------------------------------------------------------------------------

def title_similarity(title1: str, title2: str) -> float:
    """计算两个标题的相似度 (0.0 ~ 1.0)。

    使用 difflib.SequenceMatcher（与 CommunityScrapers 一致）。
    """
    import difflib
    t1 = title1.lower().strip()
    t2 = title2.lower().strip()
    return difflib.SequenceMatcher(None, t1, t2).ratio()


def is_scene_match(title1: str, title2: str, threshold: float = 0.75) -> bool:
    """判断两个场景标题是否匹配（相似度 ≥ threshold）。

    CommunityScrapers 默认使用 0.75。
    """
    return title_similarity(title1, title2) >= threshold


# ---------------------------------------------------------------------------
# 候选评分（标题 + 演员词），2026-12-22 来自 ref43 `fe0f4dd`
# ---------------------------------------------------------------------------

MAX_PERFORMER_NAMES = 6


def candidate_match_terms(scene: dict) -> list[str]:
    """提取候选的匹配词：标题 + 前 6 个演员名（含 parent.name）。

    2026-12-22：此前某些实现在演员 >6 人时整体丢弃演员词，导致多人场景
    排序退化成纯标题比对。这里只取前 6 个，保证幂集规模可控的同时保留演员信息。
    """
    terms: list[str] = []
    title = (scene.get("title") or "").strip()
    if title:
        terms.append(title)
    names: list[str] = []
    for performer in scene.get("performers") or []:
        if not isinstance(performer, dict):
            continue
        value = performer.get("name")
        if value and str(value) not in names:
            names.append(str(value))
        parent = performer.get("parent")
        if isinstance(parent, dict) and parent.get("name") and str(parent["name"]) not in names:
            names.append(str(parent["name"]))
        if len(names) >= MAX_PERFORMER_NAMES:
            break
    for name in names:
        if name not in terms:
            terms.append(name)
    return terms[: 1 + MAX_PERFORMER_NAMES]


def candidate_score(keyword: str, scene: dict) -> float:
    """候选综合评分：标题相似度 + 演员名命中加成。

    基础分是标题相似度；“标题 + 演员”共同出现在搜索词里时，演员名命中
    作为加分项（而非替代标题相似度），避免无关热门场景排到前面。
    """
    score = title_similarity(keyword, scene.get("title") or "")
    kw = (keyword or "").lower()
    for term in candidate_match_terms(scene)[1:]:
        name = (term or "").lower().strip()
        if len(name) >= 3 and name in kw:
            score += 0.05
    return min(score, 1.0)



# ---------------------------------------------------------------------------
# 采集站前缀转义（2026-12-22，来自 ref43 `569cab4`）
# ---------------------------------------------------------------------------

# 常见采集站前缀（如 489155.com@xxx），这些前缀会破坏站点解析与番号匹配。
_COMMON_SITE_PREFIX_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)+[a-z]{2,}[@#]\s*",
    re.IGNORECASE,
)


def strip_escape_strings(text: str, extra_strings: Optional[list[str]] = None) -> str:
    """去除采集站前缀与用户配置的转义字符串。

    2026-12-22：此前带采集站前缀（如 ``489155.com@``）的欧美文件名在
    站点解析/分类时未应用用户配置的转义字符串导致搜索不到。这里：
      1. 去掉形如 ``域名@`` / ``域名#`` 的采集站前缀；
      2. 去掉 extra_strings（用户配置的转义字符串）中每一项。
    只做字符串清理，不内置额外清洗规则（与 ref43 一致）。
    """
    if not text:
        return text
    result = _COMMON_SITE_PREFIX_RE.sub("", str(text).strip())
    for item in extra_strings or []:
        if item:
            result = result.replace(str(item), "")
    return result.strip()


def unique_western_number(
    site: str, release_date: str, title: str, slug: str = "",
) -> str:
    """为同站同日多部欧美作品生成唯一番号（2026-12-22，来自 ref43 `9bddf61`）。

    基础番号是 ``站点.日期``（展示层仍用它）；当同站同日有多部作品时，
    路径/文件名改用追加 slug 派生标题标识的唯一番号，避免撞名导致
    其中一个刮削失败。

    slug 派生规则：取标题前 6 个字母数字词，转小写并用 ``-`` 连接；
    标题为空时回退到 slug 的前 12 位安全字符。
    """
    base = ".".join(x for x in (site.strip(), release_date[:10]) if x)
    if not title and not slug:
        return base
    if not title:
        suffix = re.sub(r"[^A-Za-z0-9-]", "", str(slug))[:12]
    else:
        words = [w for w in re.split(r"[^A-Za-z0-9]+", str(title)) if w][:6]
        suffix = "-".join(w.lower() for w in words)
    return f"{base}.{suffix}" if suffix else base
