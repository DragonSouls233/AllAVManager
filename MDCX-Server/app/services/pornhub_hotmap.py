"""
PORNHUB 榜单（HotMap）
======================

对应 https://hotmap.cam 那套「按播放量增速排行的演员热力图」，在 MDCX 内落地：
每天抓一次 PornHub 官方 top 榜（`/pornstars?o=mv&gender=`），把每位演员的
累计播放量存成快照，再用「今天 vs N 天前」算增速、分档、算百分位。

设计要点（与 ph-heatmap 对齐，但只借用思路，不引第三方依赖）：
  1. `slug` 直接从榜单页的 `href` 里取 —— 这是 PornHub 官方 slug，
     **绝不按演员名猜**（本项目此前 `_slugify(name)` 猜测造成的错配就是这么来的）。
  2. 快照表 `hotmap_snapshots` 与演员表完全解耦：榜单只读外部数据，
     不写 `actors`、不影响本地作品计数。
  3. 所有解析函数都是纯函数（吃 HTML 文本、吐 dict），便于离线单测。
  4. 增速过滤与 hotmap 一致：基准播放量 < 100 万的不参与排名（避免小数抖动）。

用法：
    await refresh_hotmap(gender="female", limit=100)      # 抓一天快照
    data = await build_board(mode="rising", window="1d")  # 算榜单
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

TOP_LIST_URL = "https://www.pornhub.com/pornstars?o=mv&gender={gender}"
PROFILE_URL = "https://www.pornhub.com/pornstar/{slug}"
PH_HOST = "https://www.pornhub.com"

# 基准播放量门槛（与 hotmap 一致：低于 100 万的增长多为噪声）
MIN_BASELINE_VIEWS = 1_000_000

# 分档（名次口径）——与 hotmap 的三个模式一一对应
TIER_CELEBS = (1, 50)
TIER_RISING = (51, 250)
TIER_GEMS = (251, 500)
MODES = {
    "rising": TIER_RISING,     # 上升新星（名次 51-250）
    "gems": TIER_GEMS,         # 遗珠（名次 251-500）
    "celebs": TIER_CELEBS,     # 头部（名次 1-50）
}

WINDOWS = {"1d": 1, "7d": 7, "30d": 30}

GENDERS = ("female", "male")

# 抓取节奏：单页/单资料页之间的间隔（秒）。PornHub 对高频请求很敏感，
# 1.2s 是实测「不触发 429 也能在 5 分钟内抓完 100 人」的折中值。
DEFAULT_DELAY = 1.2

# 榜单页里定位「热门演员」那一块，避免把导航栏里的推荐位混进来
_LIST_BLOCK_RE = re.compile(
    r'id="popularPornstars"(.*?)</ul>', re.S | re.I
)
_SLUG_RE = re.compile(r'href="[^"]*?/pornstar/([^"/?#]+)', re.I)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
_OG_TITLE_RE = re.compile(
    r'<meta[^>]*property="og:title"[^>]*content="([^"]+)"', re.S | re.I
)
_VIEWS_DATA_TITLE_RE = re.compile(
    r'data-title="Video\s*views?\s*:?\s*([\d,]+)"', re.I
)
_VIEWS_LABEL_RE = re.compile(
    r"Video\s*Views?\s*</span>\s*(?:<[^>]+>\s*)*([\d,]+)", re.I
)
_AVATAR_RE = re.compile(
    r'<img[^>]*id="getAvatar"[^>]*(?:data-src|src)="([^"]+)"', re.S | re.I
)
_HEADER_AVATAR_RE = re.compile(
    r'class="topProfileHeader".*?<img[^>]*src="([^"]+)"', re.S | re.I
)
_BIRTH_PLACE_RE = re.compile(
    r"Birth\s*Place\s*:?\s*</span>\s*(?:<[^>]+>\s*)*([^<]{2,120})<", re.I
)
_BACKGROUND_RE = re.compile(
    r"Background\s*:?\s*</span>\s*(?:<[^>]+>\s*)*([^<]{2,60})<", re.I
)


# ────────────────────────── 纯函数：解析 ──────────────────────────

def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def parse_top_slugs(html: str, limit: int = 500) -> list[str]:
    """从 top 榜 HTML 里取官方 slug 列表（保序去重）。

    🔴 关键：slug 来自 `href`，不是从名字推的。PornHub 的 slug 与显示名
    并不总是同构（带数字后缀、撇号、连字符差异），按名字猜必然错。
    """
    if not html:
        return []
    block_match = _LIST_BLOCK_RE.search(html)
    block = block_match.group(1) if block_match else html
    out: list[str] = []
    seen: set[str] = set()
    for slug in _SLUG_RE.findall(block):
        slug = slug.strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
        if len(out) >= limit:
            break
    return out


def parse_views(html: str) -> Optional[int]:
    """累计播放量。取不到返回 None（多半是 PornHub 给了「瘦身页」）。"""
    if not html:
        return None
    m = _VIEWS_DATA_TITLE_RE.search(html) or _VIEWS_LABEL_RE.search(html)
    if not m:
        return None
    digits = re.sub(r"[^\d]", "", m.group(1))
    return int(digits) if digits else None


def parse_profile(html: str) -> Optional[dict]:
    """解析演员资料页：显示名 / 播放量 / 头像 / 国家。

    播放量取不到就整体判失败 —— 缺播放量的页无法参与增速计算，
    而且往往是被限流后返回的半成品页，用它写快照会污染数据。
    """
    views = parse_views(html)
    if views is None:
        return None

    name = ""
    m = _H1_RE.search(html)
    if m:
        name = _strip_tags(m.group(1))
    if not name:
        m = _OG_TITLE_RE.search(html)
        if m:
            name = _strip_tags(m.group(1)).split("|")[0].strip()
    if not name:
        return None

    photo = ""
    m = _AVATAR_RE.search(html) or _HEADER_AVATAR_RE.search(html)
    if m:
        photo = m.group(1).strip()

    country = ""
    m = _BIRTH_PLACE_RE.search(html)
    if m:
        # 出生地取最后一个逗号段（"Los Angeles, California, USA" → "USA"）
        country = m.group(1).split(",")[-1].strip()
    if not country:
        m = _BACKGROUND_RE.search(html)
        if m:
            country = _map_nationality(m.group(1).strip())

    return {
        "name": name,
        "total_views": views,
        "photo_url": photo,
        "country": country,
    }


def _map_nationality(value: str) -> str:
    """把 PornHub 的 Background（"American"）映射成国家名，映射不到就留空。"""
    try:
        from app.scraper.pornhub_actor_scraper import _NATIONALITY_TO_COUNTRY
    except Exception:  # pragma: no cover - 依赖缺失时静默降级
        return ""
    return _NATIONALITY_TO_COUNTRY.get(value, "")


# ────────────────────────── 纯函数：榜单计算 ──────────────────────────

def _parse_day(value: str) -> date:
    return datetime.strptime(value[:10], "%Y-%m-%d").date()


def compute_board(
    rows: Iterable[dict],
    *,
    mode: str = "rising",
    gender: str = "female",
    window: str = "1d",
    min_baseline: int = MIN_BASELINE_VIEWS,
) -> dict:
    """把快照行算成榜单（纯函数，不碰数据库）。

    `rows` 每项需含：snapshot_date / slug / name / gender / rank / total_views /
    photo_url / country。返回：
        {items, top_mover, meta}
    items 已按增速倒序，`percentile` 0~1（1 = 该档最快）。
    """
    if window not in WINDOWS:
        raise ValueError(f"window 必须是 {list(WINDOWS)} 之一")
    if mode not in MODES:
        raise ValueError(f"mode 必须是 {list(MODES)} 之一")
    days = WINDOWS[window]

    # slug → 按日期排序的快照
    by_slug: dict[str, list[dict]] = {}
    for r in rows:
        if (r.get("gender") or gender) != gender:
            continue
        if not r.get("slug") or r.get("total_views") in (None, 0):
            continue
        by_slug.setdefault(r["slug"], []).append(r)
    if not by_slug:
        return {"items": [], "top_mover": None,
                "meta": {"reason": "no_snapshot", "snapshots": 0}}

    for slug in by_slug:
        by_slug[slug].sort(key=lambda x: x["snapshot_date"])
    latest_day = max(s["snapshot_date"] for lst in by_slug.values() for s in lst)

    low_baseline = 0
    no_baseline = 0
    items: list[dict] = []

    for slug, lst in by_slug.items():
        latest = lst[-1]
        # 最新一条必须就是全库最新那天，否则这个 slug 今天没抓到，不参与排名
        if latest["snapshot_date"] != latest_day:
            continue
        target = _parse_day(latest_day) - timedelta(days=days)
        base = None
        for s in reversed(lst[:-1]):
            if _parse_day(s["snapshot_date"]) <= target:
                base = s
                break
        if base is None:
            no_baseline += 1
            continue
        base_views = base.get("total_views") or 0
        cur_views = latest.get("total_views") or 0
        if base_views < min_baseline:
            low_baseline += 1
            continue
        pct = (cur_views - base_views) / base_views * 100.0
        items.append({
            "slug": slug,
            "name": latest.get("name") or slug,
            "rank": latest.get("rank"),
            "total_views": cur_views,
            "baseline_views": base_views,
            "baseline_date": base["snapshot_date"],
            "growth_pct": round(pct, 2),
            "growth_abs": cur_views - base_views,
            "photo_url": latest.get("photo_url") or "",
            "country": latest.get("country") or "",
            "profile_url": f"{PH_HOST}/pornstar/{slug}",
        })

    lo, hi = MODES[mode]
    # 名次缺失（外部导入的行常常没有 rank）→ 先按播放量补一次，再做分档过滤。
    # 注意必须**在过滤之前**补，否则 rank=None 的条目会先被分档条件整批丢掉。
    if any(not it.get("rank") for it in items):
        for i, it in enumerate(
            sorted(items, key=lambda x: x["total_views"], reverse=True), 1
        ):
            if not it.get("rank"):
                it["rank"] = i
    items = [it for it in items if it["rank"] and lo <= it["rank"] <= hi]

    items.sort(key=lambda x: x["growth_pct"], reverse=True)
    n = len(items)
    for i, it in enumerate(reversed(items)):  # 增速越低 percentile 越小
        it["percentile"] = round(i / (n - 1), 4) if n > 1 else 1.0

    return {
        "items": items,
        "top_mover": items[0] if items else None,
        "meta": {
            "reason": "" if items else "no_cohort",
            "snapshots": sum(len(v) for v in by_slug.values()),
            "latest_date": latest_day,
            "gender": gender,
            "window": window,
            "mode": mode,
            "filtered_low_baseline": low_baseline,
            "filtered_no_baseline": no_baseline,
            "min_baseline_views": min_baseline,
        },
    }


# ────────────────────────── 抓取 ──────────────────────────

async def _fetch_html(url: str, *, timeout: int = 30) -> Optional[str]:
    """统一 HTTP 入口（curl_cffi 指纹 + 代理，与全项目一致）。"""
    try:
        from app.utils.http_client import AsyncHttpClient

        client = AsyncHttpClient(timeout=timeout, max_retries=2)
        try:
            resp = await client.get(url, headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            }, timeout=timeout)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass
        if not resp or resp.status_code != 200:
            logger.debug("[hotmap] HTTP %s: %s", getattr(resp, "status_code", "?"), url)
            return None
        return resp.text or ""
    except Exception as e:
        logger.debug("[hotmap] 抓取失败 %s: %s", url, e)
        return None


async def fetch_top_slugs(gender: str = "female", limit: int = 100,
                          delay: float = DEFAULT_DELAY) -> list[str]:
    """逐页抓 top 榜，直到拿满 limit 或翻完。"""
    if gender not in GENDERS:
        raise ValueError(f"gender 必须是 {GENDERS} 之一")
    slugs: list[str] = []
    seen: set[str] = set()
    for page in range(1, 21):
        url = TOP_LIST_URL.format(gender=gender)
        if page > 1:
            url += f"&page={page}"
        html = await _fetch_html(url)
        if not html:
            break
        part = parse_top_slugs(html, limit)
        new = [s for s in part if s not in seen]
        for s in new:
            seen.add(s)
            slugs.append(s)
        if len(slugs) >= limit or not new:
            break
        await asyncio.sleep(delay)
    return slugs[:limit]


async def fetch_profile(slug: str) -> Optional[dict]:
    """抓单个演员资料页。失败返回 None（由调用方计入失败数）。"""
    html = await _fetch_html(PROFILE_URL.format(slug=slug))
    if not html:
        return None
    return parse_profile(html)


# ────────────────────────── 落库 ──────────────────────────

_refresh_lock = asyncio.Lock()


def _today() -> str:
    return date.today().isoformat()


async def _meta_set(session, key: str, value: dict) -> None:
    from sqlalchemy import select
    from app.db.pornhub_models import HotmapMeta

    row = (await session.execute(
        select(HotmapMeta).where(HotmapMeta.key == key)
    )).scalar_one_or_none()
    text = json.dumps(value, ensure_ascii=False)
    if row:
        row.value = text
        row.updated_at = datetime.now()
    else:
        session.add(HotmapMeta(key=key, value=text, updated_at=datetime.now()))


async def get_meta(key: str = "last_run") -> Optional[dict]:
    from sqlalchemy import select
    from app.db.pornhub_models import HotmapMeta

    db = _db()
    session = await db.get_session()
    try:
        row = (await session.execute(
            select(HotmapMeta).where(HotmapMeta.key == key)
        )).scalar_one_or_none()
        if not row or not row.value:
            return None
        try:
            return json.loads(row.value)
        except Exception:
            return {"raw": row.value}
    finally:
        await session.close()


def _db():
    from app.db.module_db import ModuleDatabase

    return ModuleDatabase.get_instance("pornhub")


async def upsert_snapshot(session, *, snapshot_date: str, slug: str, name: str,
                          gender: str, rank: int, total_views: int,
                          photo_url: str = "", country: str = "") -> None:
    """按 (日期, slug, 性别) 幂等写入；重复抓同一天只更新不新增。"""
    from sqlalchemy import select
    from app.db.pornhub_models import HotmapSnapshot

    row = (await session.execute(
        select(HotmapSnapshot).where(
            HotmapSnapshot.snapshot_date == snapshot_date,
            HotmapSnapshot.slug == slug,
            HotmapSnapshot.gender == gender,
        )
    )).scalar_one_or_none()
    if row is None:
        session.add(HotmapSnapshot(
            snapshot_date=snapshot_date, slug=slug, name=name, gender=gender,
            rank=rank, total_views=total_views, photo_url=photo_url,
            country=country, created_at=datetime.now(),
        ))
        return
    row.name = name or row.name
    row.rank = rank or row.rank
    row.total_views = total_views or row.total_views
    row.photo_url = photo_url or row.photo_url
    row.country = country or row.country


async def refresh_hotmap(gender: str = "female", limit: int = 100,
                         delay: float = DEFAULT_DELAY) -> dict:
    """抓一轮榜单并落库。串行 + 限速；重复调用会被锁挡掉。"""
    if gender not in GENDERS:
        raise ValueError(f"gender 必须是 {GENDERS} 之一")
    if _refresh_lock.locked():
        return {"status": "busy", "message": "已有一轮榜单抓取在进行"}

    async with _refresh_lock:
        started = datetime.now()
        snapshot_date = _today()
        result = {
            "status": "ok", "gender": gender, "snapshot_date": snapshot_date,
            "requested": limit, "found": 0, "saved": 0, "failed": 0,
            "errors": [], "started_at": started.isoformat(timespec="seconds"),
            "finished_at": None,
        }

        slugs = await fetch_top_slugs(gender, limit, delay=delay)
        result["found"] = len(slugs)
        if not slugs:
            result["status"] = "error"
            result["errors"].append("榜单页没有解析到任何 slug（可能被 Cloudflare 拦截或改版）")
            result["finished_at"] = datetime.now().isoformat(timespec="seconds")
            await _save_last_run(result)
            return result

        db = _db()
        session = await db.get_session()
        try:
            for i, slug in enumerate(slugs, 1):
                prof = await fetch_profile(slug)
                if not prof:
                    result["failed"] += 1
                    if len(result["errors"]) < 10:
                        result["errors"].append(f"{slug}: 资料页解析失败")
                else:
                    await upsert_snapshot(
                        session,
                        snapshot_date=snapshot_date, slug=slug,
                        name=prof.get("name") or slug, gender=gender,
                        rank=i, total_views=prof.get("total_views") or 0,
                        photo_url=prof.get("photo_url") or "",
                        country=prof.get("country") or "",
                    )
                    result["saved"] += 1
                if i % 21 == 0:
                    await session.commit()
                await asyncio.sleep(delay)
            await session.commit()
        except Exception as e:
            await session.rollback()
            logger.exception("[hotmap] 抓取中断")
            result["status"] = "error"
            result["errors"].append(str(e))
        finally:
            await session.close()

        result["finished_at"] = datetime.now().isoformat(timespec="seconds")
        result["elapsed_sec"] = int((datetime.now() - started).total_seconds())
        await _save_last_run(result)
        logger.info(
            "[hotmap] 完成 gender=%s saved=%s failed=%s 用时 %ss",
            gender, result["saved"], result["failed"], result["elapsed_sec"],
        )
        return result


async def _save_last_run(result: dict) -> None:
    db = _db()
    session = await db.get_session()
    try:
        await _meta_set(session, "last_run", result)
        await session.commit()
    except Exception as e:
        logger.debug("[hotmap] 写入运行状态失败: %s", e)
    finally:
        await session.close()


# ────────────────────────── 查询 ──────────────────────────

async def _load_rows(gender: str, since_days: int = 60) -> list[dict]:
    from sqlalchemy import select
    from app.db.pornhub_models import HotmapSnapshot

    floor = (date.today() - timedelta(days=since_days)).isoformat()
    db = _db()
    session = await db.get_session()
    try:
        rows = (await session.execute(
            select(HotmapSnapshot).where(
                HotmapSnapshot.gender == gender,
                HotmapSnapshot.snapshot_date >= floor,
            )
        )).scalars().all()
        return [{
            "snapshot_date": r.snapshot_date, "slug": r.slug, "name": r.name,
            "gender": r.gender, "rank": r.rank, "total_views": r.total_views,
            "photo_url": r.photo_url, "country": r.country,
        } for r in rows]
    finally:
        await session.close()


async def build_board(mode: str = "rising", gender: str = "female",
                      window: str = "1d") -> dict:
    rows = await _load_rows(gender)
    board = compute_board(rows, mode=mode, gender=gender, window=window)
    board["meta"]["last_run"] = await get_meta("last_run")
    return board


async def get_status() -> dict:
    """数据概览：有哪些日期、各多少条、最近一次抓取结果。"""
    from sqlalchemy import func, select
    from app.db.pornhub_models import HotmapSnapshot

    db = _db()
    session = await db.get_session()
    try:
        rows = (await session.execute(
            select(
                HotmapSnapshot.snapshot_date,
                HotmapSnapshot.gender,
                func.count().label("n"),
            ).group_by(HotmapSnapshot.snapshot_date, HotmapSnapshot.gender)
            .order_by(HotmapSnapshot.snapshot_date.desc())
        )).all()
        dates = [{"date": d, "gender": g, "count": int(n)} for d, g, n in rows]
        total = (await session.execute(
            select(func.count()).select_from(HotmapSnapshot)
        )).scalar() or 0
        return {
            "total_rows": int(total),
            "dates": dates[:60],
            "day_count": len({d["date"] for d in dates}),
            "latest_date": dates[0]["date"] if dates else None,
            "last_run": await get_meta("last_run"),
        }
    finally:
        await session.close()


async def get_performer_history(slug: str) -> dict:
    """单个演员的播放量历史（给详情抽屉画走势）。"""
    from sqlalchemy import select
    from app.db.pornhub_models import HotmapSnapshot

    db = _db()
    session = await db.get_session()
    try:
        rows = (await session.execute(
            select(HotmapSnapshot)
            .where(HotmapSnapshot.slug == slug)
            .order_by(HotmapSnapshot.snapshot_date.asc())
        )).scalars().all()
        if not rows:
            return {"slug": slug, "points": []}
        return {
            "slug": slug,
            "name": rows[-1].name,
            "photo_url": rows[-1].photo_url,
            "country": rows[-1].country,
            "profile_url": f"{PH_HOST}/pornstar/{slug}",
            "points": [
                {"date": r.snapshot_date, "total_views": r.total_views,
                 "rank": r.rank, "gender": r.gender}
                for r in rows
            ],
        }
    finally:
        await session.close()


async def import_rows(rows: list[dict], source: str = "hotmap.cam") -> dict:
    """导入外部榜单快照（hotmap.cam/data.json 的行格式），便于没有 PH 出口时补数据。

    每行需含：snapshot_date / slug / name，可选 total_views / rank / gender。
    """
    if not rows:
        return {"status": "error", "message": "rows 为空", "saved": 0}
    if len(rows) > 50000:
        return {"status": "error", "message": "单次最多 50000 行", "saved": 0}

    db = _db()
    session = await db.get_session()
    saved = skipped = 0
    try:
        for i, r in enumerate(rows, 1):
            slug = (r.get("slug") or "").strip()
            day = str(r.get("snapshot_date") or r.get("date") or "")[:10]
            if not slug or len(day) != 10:
                skipped += 1
                continue
            try:
                views = int(r.get("total_views") or r.get("views") or 0)
            except (TypeError, ValueError):
                views = 0
            if views <= 0:
                skipped += 1
                continue
            await upsert_snapshot(
                session,
                snapshot_date=day, slug=slug,
                name=(r.get("name") or slug), gender=(r.get("gender") or "female"),
                rank=int(r.get("rank") or 0) or None,
                total_views=views,
                photo_url=r.get("photo_url") or r.get("photo") or "",
                country=r.get("country") or "",
            )
            saved += 1
            if i % 200 == 0:
                await session.commit()
        await session.commit()
        await _meta_set(session, "last_import", {
            "source": source, "saved": saved, "skipped": skipped,
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        await session.commit()
        return {"status": "ok", "saved": saved, "skipped": skipped, "source": source}
    except Exception as e:
        await session.rollback()
        logger.exception("[hotmap] 导入失败")
        return {"status": "error", "message": str(e), "saved": saved, "skipped": skipped}
    finally:
        await session.close()
