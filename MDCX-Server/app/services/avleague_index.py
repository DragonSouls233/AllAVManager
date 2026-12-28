"""AV联盟 女优索引（姓名 -> actress_id）。

背景（2026-12-27）
------------------
av-league 的站内搜索接口 `/search/search.php` 对部分出口 IP 直接返回 403
（自定义「ページを表示できません」页，换 UA / 补 Referer / POST 均无效），
导致 `AvLeagueScraper.search()` 永远拿不到详情页 URL，批量刮削整源被跳过，
身高/三围只能落到维基（维基 infobox 的身高常有误，如水森翠 178 被写成 165）。

而女优列表页 `/actress-list/all-3/all_all_default_{n}.html`（1..84 页）仍可
正常访问，每页含演员名与 `/actress/{id}.html` 链接。这里离线抓一遍列表页，
建立「规范化姓名 -> actress_id」的本地索引，`search()` 优先查索引，
从而绕开被 403 的 search.php。

缓存：`<data_dir>/cache/avleague_actress_index.json`
    {"updated_at": "2026-12-27T08:00:00+08:00", "count": 5030, "pages": 84,
     "entries": [{"id": 8593, "name": "水森翠"}, ...]}
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

BASE_URL = "https://www.av-league.com"
LIST_URL = BASE_URL + "/actress-list/all-3/all_all_default_{page}.html"
DETAIL_URL = BASE_URL + "/actress/{id}.html"
SITEMAP_URL = BASE_URL + "/sitemap-actress-images.xml.gz"
MAX_PAGES = 120
MAX_SITEMAP_EXTRA = 400     # 站点地图补充抓取上限（列表页之外的女优）
DEFAULT_DELAY = 1.0          # 相邻请求间隔（秒），避免触发 Cloudflare 限速
STALE_SECONDS = 7 * 24 * 3600  # 超过 7 天视为过期，下次查询时自动刷新

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8",
}

# 姓名规范化：去掉空白/括号/常见标点，转小写（与 AvLeagueScraper 的匹配口径一致）
_STRIP_RE = re.compile(
    r"[\s\u3000・,，、.。_\-—–~～!！?？:：;；'\"“”‘’()（）\[\]【】<>《》|/\\]+"
)
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")

# 简繁/异体字 → 日文常用写法（库里的中文简体名要能匹配站点的日文汉字名，
# 如「北條麻妃」↔「北条麻妃」、「园田美樱」→「園田美桜」、「雏」→「雛」）
_S2J = str.maketrans({
    "條": "条", "澤": "沢", "邊": "辺", "廣": "広", "濱": "浜", "澁": "渋", "櫻": "桜",
    "龍": "竜", "豐": "豊", "藝": "芸", "齊": "斉", "鐵": "鉄", "亞": "亜", "實": "実",
    "寧": "寧", "繩": "縄", "鄉": "郷", "響": "響", "須": "須", "飯": "飯", "穗": "穂",
    "惠": "恵", "德": "徳", "榮": "栄", "薰": "薫", "遊": "遊", "姬": "姫", "姊": "姉",
    "园": "園", "樱": "桜", "雏": "雛", "泽": "沢", "边": "辺", "广": "広", "滨": "浜",
    "涩": "渋", "叶": "葉", "绫": "綾", "绪": "緒", "绘": "絵", "纱": "紗", "织": "織",
    "濑": "瀬", "户": "戸", "冈": "岡", "桥": "橋", "黑": "黒", "丰": "豊", "龙": "竜",
    "艺": "芸", "齐": "斉", "铁": "鉄", "爱": "愛", "亚": "亜", "优": "優", "华": "華",
    "丽": "麗", "莲": "蓮", "兰": "蘭", "风": "風", "云": "雲", "实": "実", "宫": "宮",
    "宁": "寧", "凉": "涼", "冲": "沖", "绳": "縄", "乡": "郷", "响": "響", "树": "樹",
    "须": "須", "饭": "飯", "岛": "島", "荣": "栄", "药": "薬", "游": "遊", "关": "関",
})

_cache: dict = {"path": "", "mtime": -1.0, "data": None}
_lock: Optional[asyncio.Lock] = None


# ==========================================
# 路径与规范化
# ==========================================

def _data_dir() -> Path:
    env = (os.environ.get("MDCX_DATA_DIR") or "").strip()
    if env:
        return Path(env)
    try:
        from app.config.manager import get_config_manager

        return Path(get_config_manager().computed.data_dir)
    except Exception:
        return Path("data")


def index_path() -> Path:
    return _data_dir() / "cache" / "avleague_actress_index.json"


def normalize_name(name: str) -> str:
    """规范化姓名用于匹配：全角转半角、简繁异体归一、去空白与标点、转小写。"""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", str(name)).strip().translate(_S2J)
    return _STRIP_RE.sub("", s).lower()


def _norm_without_paren(name: str) -> str:
    """去掉括号里的读音/别名后再规范化（如「三上悠亜（かな）」→「三上悠亜」）。"""
    if not name:
        return ""
    s = _PAREN_RE.sub("", unicodedata.normalize("NFKC", str(name)))
    return normalize_name(s)


# ==========================================
# 列表页解析
# ==========================================

def parse_index_page(html_text: str) -> list[dict]:
    """从女优列表页 HTML 解析 [{"id": int, "name": str}, ...]（去重）。"""
    if not html_text:
        return []
    out: list[dict] = []
    seen: set[int] = set()
    for block in html_text.split('<div class="l-box">')[1:]:
        m = re.search(r'href="/actress/(\d+)\.html"[^>]*>([^<]*)</a>', block)
        if not m:
            # 兼容绝对 URL 与带 class 的 <a>
            m = re.search(r'href="(?:https?://[^"]+)?/actress/(\d+)\.html"[^>]*>([^<]*)</a>', block)
        if not m:
            continue
        try:
            aid = int(m.group(1))
        except ValueError:
            continue
        name = m.group(2).strip()
        if not name or aid in seen:
            continue
        seen.add(aid)
        out.append({"id": aid, "name": name})
    return out


# ==========================================
# 缓存读写
# ==========================================

def _build_lookup(entries: list[dict]) -> dict:
    """构造规范化索引：norm -> [(id, name), ...]（一个名字可能对应多个 id）。"""
    by_norm: dict[str, list[tuple[int, str]]] = {}
    for e in entries:
        try:
            aid = int(e.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(e.get("name") or "").strip()
        if not name:
            continue
        for key in {normalize_name(name), _norm_without_paren(name)}:
            if not key:
                continue
            bucket = by_norm.setdefault(key, [])
            if all(x[0] != aid for x in bucket):
                bucket.append((aid, name))
    return {"by_norm": by_norm, "entries": entries}


def _load() -> dict:
    p = index_path()
    try:
        mt = p.stat().st_mtime
    except OSError:
        return {"by_norm": {}, "entries": [], "updated_at": None, "exists": False}
    if _cache["path"] == str(p) and _cache["mtime"] == mt and _cache["data"] is not None:
        return _cache["data"]
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug(f"读取 AV联盟 索引失败 {p}: {e}")
        return {"by_norm": {}, "entries": [], "updated_at": None, "exists": False}
    entries = raw.get("entries") or []
    data = _build_lookup(entries)
    data["updated_at"] = raw.get("updated_at")
    data["exists"] = bool(entries)
    _cache.update(path=str(p), mtime=mt, data=data)
    return data


def status() -> dict:
    """索引状态（供接口/脚本查询）。"""
    data = _load()
    p = index_path()
    updated_at = data.get("updated_at")
    stale = True
    try:
        stale = (time.time() - p.stat().st_mtime) > STALE_SECONDS
    except OSError:
        pass
    return {
        "exists": bool(data.get("exists")),
        "count": len(data.get("entries") or []),
        "updated_at": updated_at,
        "stale": stale,
        "path": str(p),
    }


def lookup(name: str) -> Optional[int]:
    """按姓名查 actress_id；未命中返回 None。

    匹配顺序：
      1. 规范化后完全相等（含去括号读音后的相等）；
      2. 日文名包含关系：查询名整体出现在候选名中（或反之），且候选唯一；
         多个候选时按「候选名最短（最具体）」取，仍有并列则放弃，避免认错人。
    """
    if not name:
        return None
    data = _load()
    by_norm = data.get("by_norm") or {}
    if not by_norm:
        return None

    for key in (normalize_name(name), _norm_without_paren(name)):
        if not key:
            continue
        hits = by_norm.get(key)
        if hits:
            if len(hits) == 1:
                return hits[0][0]
            # 同名多 id：按 id 升序取第一个（通常是主条目），并记日志
            logger.info(f"AV联盟 索引同名多条目 {name}: {hits[:3]}，取 id={hits[0][0]}")
            return hits[0][0]

    q = _norm_without_paren(name) or normalize_name(name)
    if len(q) < 2 or not re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", q):
        return None

    cands: list[tuple[int, str]] = []
    for k, hits in by_norm.items():
        if len(k) < 2:
            continue
        if q in k or k in q:
            cands.extend(hits)
    if not cands:
        return None
    # 去重后若只剩一个 id 直接返回；否则取规范化名最短者，仍并列则放弃
    uniq: dict[int, str] = {}
    for aid, cname in cands:
        uniq.setdefault(aid, cname)
    if len(uniq) == 1:
        return next(iter(uniq))
    ranked = sorted(uniq.items(), key=lambda kv: len(normalize_name(kv[1])))
    if len(ranked) >= 2 and len(normalize_name(ranked[0][1])) == len(normalize_name(ranked[1][1])):
        logger.info(f"AV联盟 索引包含匹配歧义 {name}: {ranked[:4]}")
        return None
    return ranked[0][0]


# ==========================================
# 抓取与刷新
# ==========================================

def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


async def _augment_from_sitemap(
    client, entries: dict, delay: float, alias_entries: Optional[list] = None
) -> int:
    """从 `sitemap-actress-images.xml.gz` 找「列表页之外」的女优 id 并抓 h1 补姓名。

    列表页（/actress-list/all-3/...）只包含参与排行的女优（84 页 ≈ 5000 人）；
    站点地图里另有约 240 个 `/works-list/actress/{id}_images_all_1.html` 条目，
    对应引退/老牌或改名前后的女优（如 新妻ゆうか 37965 → 301 → 39671 YUUKA、
    稲場るか 1471 → 301 → 36853 莉々はるか、高園るりあ 1384 → 一乃瀬るりあ）。

    改过名的条目 h1 形如「主名（读音）別名 : 旧名、别名…」，旧名/别名也作为独立
    条目写入索引（同一 id），这样按库里的旧名也能命中。
    """
    import httpx

    try:
        raw = await client.get_bytes(SITEMAP_URL, headers=_HEADERS)
    except Exception as e:
        logger.debug(f"AV联盟 站点地图下载失败: {e}")
        return 0
    if not raw:
        return 0
    try:
        text = gzip.decompress(raw).decode("utf-8", errors="ignore")
    except Exception:
        text = raw.decode("utf-8", errors="ignore")
    sm_ids = {int(x) for x in re.findall(r"/works-list/actress/(\d+)_", text)}
    # 主 sitemap.xml 里还有少量 `/actress/{id}.html` 条目不在上面的图片站点地图里
    # （约 10 个，多为新收录/改名；其中部分已 410 删除，抓不到就自然跳过）
    try:
        raw2 = await client.get_bytes(BASE_URL + "/sitemap.xml", headers=_HEADERS)
        if raw2:
            sm_ids |= {int(x) for x in re.findall(r"/actress/(\d+)\.html", raw2.decode("utf-8", errors="ignore"))}
    except Exception as e:
        logger.debug(f"AV联盟 主站点地图下载失败: {e}")
    missing = sorted(sm_ids - set(entries))[:MAX_SITEMAP_EXTRA]
    if not missing:
        return 0
    added = 0
    aliases: list[dict] = []
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as hc:
        for aid in missing:
            try:
                r = await hc.get(DETAIL_URL.format(id=aid), headers=_HEADERS)
                html = r.text if r.status_code == 200 and len(r.text) > 2000 else ""
            except Exception:
                html = ""
            if html:
                m = re.search(r'<h1[^>]*id="j-prof"[^>]*>(.*?)</h1>', html, re.S)
                if m:
                    raw_name = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                    extra: list[str] = []
                    if "別名" in raw_name:
                        head, _, tail = raw_name.partition("別名")
                        raw_name = head.strip(" \u3000:：")
                        extra = [x.strip() for x in re.split(r"[、,，/／]", tail.strip(" \u3000:：")) if x.strip()]
                    nm = re.sub(r"[（(][^）)]*[）)]$", "", raw_name).strip()
                    if nm and aid not in entries:
                        entries[aid] = nm
                        added += 1
                    for a in extra:
                        if a and a != nm:
                            aliases.append({"id": aid, "name": a})
            await asyncio.sleep(delay)
    if alias_entries is not None:
        alias_entries.extend(aliases)
    if aliases:
        logger.info(f"AV联盟 站点地图补充别名 {len(aliases)} 条")
    if added:
        logger.info(f"AV联盟 索引站点地图补充 {added} 条（列表页之外的女优）")
    return added


async def refresh_index(
    force: bool = False,
    max_pages: int = MAX_PAGES,
    delay: float = DEFAULT_DELAY,
    timeout: int = 20,
    include_sitemap: bool = True,
) -> dict:
    """抓取女优列表页全量重建索引（幂等；并发调用串行化）。

    include_sitemap=True 时额外读取 `sitemap-actress-images.xml.gz`，把「不在排行
    列表里、但详情页仍存在」的女优（引退/老牌，约 240 人）也补进索引。
    """
    async with _get_lock():
        if not force:
            data = _load()
            try:
                fresh = (time.time() - index_path().stat().st_mtime) < STALE_SECONDS
            except OSError:
                fresh = False
            if fresh and data.get("entries"):
                return {"refreshed": False, "count": len(data["entries"]), **status()}

        from app.utils.http_client import AsyncHttpClient

        entries: dict[int, str] = {}
        alias_entries: list[dict] = []
        pages = 0
        empty_streak = 0
        sitemap_added = 0
        async with AsyncHttpClient(timeout=timeout, proxy="") as client:
            for page in range(1, max_pages + 1):
                url = LIST_URL.format(page=page)
                try:
                    html_text = await client.get_text(url, headers=_HEADERS)
                except Exception as e:
                    msg = str(e)
                    if "404" in msg:
                        break
                    logger.debug(f"AV联盟 索引第 {page} 页抓取失败: {e}")
                    # 单页失败不中断，但连续 3 页失败则停止（站方限流/封禁）
                    empty_streak += 1
                    if empty_streak >= 3:
                        break
                    await asyncio.sleep(delay)
                    continue
                if not html_text:
                    empty_streak += 1
                    if empty_streak >= 3:
                        break
                    await asyncio.sleep(delay)
                    continue
                empty_streak = 0
                items = parse_index_page(html_text)
                if not items:
                    break
                pages = page
                for it in items:
                    entries.setdefault(it["id"], it["name"])
                logger.info(f"AV联盟 索引第 {page} 页: +{len(items)} 条，累计 {len(entries)}")
                await asyncio.sleep(delay)

            if entries and include_sitemap:
                try:
                    sitemap_added = await _augment_from_sitemap(
                        client, entries, delay, alias_entries
                    )
                except Exception as e:
                    logger.debug(f"AV联盟 站点地图补充失败: {e}")

        if not entries:
            logger.warning("AV联盟 索引刷新失败：未抓到任何条目（列表页不可用）")
            return {"refreshed": False, "error": "no entries", **status()}

        payload = {
            "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "count": len(entries) + len(alias_entries),
            "pages": pages,
            "sitemap_added": sitemap_added,
            "entries": [{"id": i, "name": n} for i, n in sorted(entries.items())] + alias_entries,
        }
        p = index_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        _cache.update(path="", mtime=-1.0, data=None)
        logger.info(f"AV联盟 索引已更新: {len(entries)} 条 / {pages} 页 -> {p}")
        return {
            "refreshed": True,
            "count": len(entries),
            "pages": pages,
            "sitemap_added": sitemap_added,
            **status(),
        }


async def ensure_index(max_age_days: Optional[float] = None) -> dict:
    """索引缺失或过期时自动刷新（失败不抛异常）。"""
    data = _load()
    if data.get("entries"):
        try:
            age = time.time() - index_path().stat().st_mtime
        except OSError:
            age = STALE_SECONDS + 1
        limit = STALE_SECONDS if max_age_days is None else max_age_days * 86400
        if age < limit:
            return {"refreshed": False, "count": len(data["entries"]), **status()}
    try:
        return await refresh_index(force=True)
    except Exception as e:
        logger.debug(f"AV联盟 索引刷新异常: {e}")
        return {"refreshed": False, "error": str(e), **status()}


async def resolve_actress_id(name: str) -> Optional[int]:
    """查索引；未命中且索引过期/缺失时刷新一次再查。"""
    aid = lookup(name)
    if aid:
        return aid
    st = status()
    if not st["exists"] or st["stale"]:
        await ensure_index()
        return lookup(name)
    return None
