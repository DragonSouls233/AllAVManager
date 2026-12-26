"""scraperutil — 网页结构化数据统一解析封装（2026-12-26，F1 / E1 起步）

参考来源：
- `ref24-CommunityScrapers` 26 日：TwistedFactory（JSON-LD VideoObject 优先）、
  CockyBoys（`?type=vids` + `-full.jpg` 海报回退）、PlayboyPlus→Playmuses（双域回退）、
  KBProductions（演员缩略图缺失防护）、ZexyVR（XPath 与 Images 兼容）
- `ref141-javinizer-go` 的 scraperutil 统一封装思路

设计原则：
1. **JSON-LD 优先于页面内嵌脚本与易变 XPath**：站点改版时 `ld+json` 通常最稳定。
2. **海报/头像多级回退**：优先高清变体（-full.jpg / CB_TOUR_POSTER），再 og:image，
   且跳过站点 logo / no-image 占位图。
3. **纯函数、零网络**：便于离线单测与所有爬虫复用。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from lxml import etree

_PLACEHOLDER_ARTWORK_RE = re.compile(
    r"(?:^|/)(?:logo|no_?image|placeholder|default|blank|favicon|thumb[_-]?small)[^/]*$",
    re.IGNORECASE,
)
_TRAILING_COMMA_RE = re.compile(r",\s*$")


def to_element(html_text_or_element) -> Optional[etree._Element]:
    """把 HTML 文本或 lxml 元素统一转成可 xpath 的元素。"""
    if isinstance(html_text_or_element, etree._Element):
        return html_text_or_element
    text = str(html_text_or_element or "")
    if not text.strip():
        return None
    try:
        return etree.fromstring(text, etree.HTMLParser())
    except Exception:  # noqa: BLE001
        return None


def parse_json_ld(
    html_text_or_element,
    *,
    type_filter: Optional[str] = None,
) -> list[dict[str, Any]]:
    """解析页面全部 `<script type="application/ld+json">`，支持对象/数组/`@graph`。

    坏 JSON 逐块跳过，不影响其它块；`type_filter` 可传 `VideoObject` / `Person`。
    """
    html = to_element(html_text_or_element)
    if html is None:
        return []

    blocks: list[dict[str, Any]] = []
    for raw in html.xpath("//script[@type='application/ld+json']/text()"):
        try:
            data = json.loads(str(raw))
        except (ValueError, TypeError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph")
            if isinstance(graph, list):
                candidates.extend(x for x in graph if isinstance(x, dict))
            node_type = str(item.get("@type", ""))
            if type_filter and type_filter.lower() not in node_type.lower():
                continue
            blocks.append(item)
    return blocks


def extract_meta(html_text_or_element, *, property: Optional[str] = None, name: Optional[str] = None) -> str:
    """读取 og:image / og:title 等 meta content。"""
    html = to_element(html_text_or_element)
    if html is None:
        return ""
    if property:
        vals = html.xpath(
            f"//meta[@property='{property}']/@content | //meta[@name='{property}']/@content"
        )
        if vals:
            return str(vals[0]).strip()
    if name:
        vals = html.xpath(f"//meta[@name='{name}']/@content")
        if vals:
            return str(vals[0]).strip()
    return ""


def is_placeholder_artwork(url: Optional[str]) -> bool:
    """判断是否为站点 logo / no-image 占位图。"""
    if not url:
        return True
    text = str(url).strip()
    if not text or text.startswith("data:"):
        return True
    return bool(_PLACEHOLDER_ARTWORK_RE.search(text.split("?", 1)[0].rstrip("/")))


def pick_best_image(
    candidates: Iterable[Optional[str]],
    *,
    prefer_suffixes: tuple[str, ...] = ("-full.jpg",),
) -> Optional[str]:
    """多级图片回退：高清变体优先，跳过占位图与 data URI。"""
    valid: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        url = str(raw).strip()
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            continue  # 相对路径由调用方结合 base_url 补全
        if not url.startswith("http") or is_placeholder_artwork(url):
            continue
        valid.append(url)

    if not valid:
        return None
    for suffix in prefer_suffixes:
        for url in valid:
            if url.split("?", 1)[0].lower().endswith(suffix.lower()):
                return url
    return valid[0]


def scene_fields_from_jsonld(ld: dict[str, Any]) -> dict[str, Any]:
    """从 VideoObject 提取统一字段（缺项保持 None / 空列表）。"""
    def _first(value):
        if isinstance(value, list):
            return value[0] if value else None
        return value

    actors = []
    for item in ld.get("actor") or []:
        obj = _first(item) if isinstance(item, list) else item
        if isinstance(obj, dict) and obj.get("name"):
            actors.append(str(obj["name"]).strip())
        elif isinstance(obj, str) and obj.strip():
            actors.append(obj.strip())

    studio = _first(ld.get("productionCompany") or ld.get("publisher"))
    if isinstance(studio, dict):
        studio = studio.get("name")

    return {
        "title": str(ld.get("name") or "").strip() or None,
        "date": str(ld.get("uploadDate") or ld.get("datePublished") or "").strip()[:10] or None,
        "details": str(ld.get("description") or "").strip() or None,
        "thumbnail_url": str(_first(ld.get("thumbnailUrl")) or "").strip() or None,
        "actors": actors,
        "studio": str(studio).strip() if studio else None,
    }


def enrich_scene_with_jsonld(scene: dict[str, Any], html_text_or_element) -> dict[str, Any]:
    """用 JSON-LD VideoObject 补齐场景字典中的缺失字段（不覆盖已有值）。

    供欧美爬虫在 XPath 解析前后调用；JSON-LD 是权威来源之一。
    """
    blocks = parse_json_ld(html_text_or_element, type_filter="VideoObject")
    if not blocks:
        return scene
    fields = scene_fields_from_jsonld(blocks[0])
    for key, value in fields.items():
        if not value:
            continue
        if key == "actors":
            existing = list(scene.get("actors") or [])
            names = {str(a).strip().lower() for a in existing}
            for name in value:
                if name.lower() not in names:
                    existing.append(name)
                    names.add(name.lower())
            scene["actors"] = existing
        elif not scene.get(key):
            scene[key] = value
    return scene


def normalize_actor_name(raw: Optional[str]) -> str:
    """演员名去尾逗号与空白（TwistedFactory / ZexyVR 常见 `Name,`）。"""
    return _TRAILING_COMMA_RE.sub("", str(raw or "")).strip()


def normalize_actor_url(href: Optional[str], *, base: str = "https://", canonical_host: str = "") -> str:
    """演员链接补协议；如指定 canonical_host 则重写老的跨站域名。"""
    value = str(href or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    elif value.startswith("/"):
        value = base.rstrip("/") + value
    elif not value.startswith(("http://", "https://")):
        value = base.rstrip("/") + "/" + value.lstrip("/")
    if canonical_host:
        value = re.sub(
            r"^(https?://)(?:www\.)?[a-z0-9.-]+",
            rf"\g<1>{canonical_host}",
            value,
            count=1,
            flags=re.IGNORECASE,
        )
    return value


def lb_to_kg(value: Any) -> Optional[str]:
    """磅转公斤字符串（PlayboyPlus 演员资料）；无效值返回 None。"""
    try:
        pounds = float(str(value).strip())
    except (ValueError, TypeError, AttributeError):
        return None
    if pounds <= 0 or pounds > 1000:
        return None
    return str(round(pounds * 0.45359237))
