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
# 认证模特 / 素人榜（Amateur models）—— 与 /pornstars 是两个独立目录
MODEL_LIST_URL = "https://www.pornhub.com/models?o=mv&gender={gender}"
LIST_URLS = {"pornstar": TOP_LIST_URL, "model": MODEL_LIST_URL}
PH_TYPES = ("pornstar", "model")
TYPE_LABELS = {"pornstar": "职业演员", "model": "认证模特"}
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
# 资料页并发数（2026-12-11）。串行时单人 3~14s（PH 出网抖动），
# 100 人要 12.8 分钟；4 路并发 + 每人仍限速 1.2s，200 位压到 ~8 分钟。
# 上限 8：再高容易吃 429，反而更慢。
DEFAULT_CONCURRENCY = 4

# 榜单页里定位「热门演员」那一块，避免把导航栏里的推荐位混进来
_LIST_BLOCK_RE = re.compile(
    r'id="popularPornstars"(.*?)</ul>', re.S | re.I
)
_SLUG_RE = re.compile(r'href="[^"]*?/pornstar/([^"/?#]+)', re.I)
# 榜单页里职业(`/pornstar/`)与模特(`/model/`)混排，一次抓全
_SLUG_ANY_RE = re.compile(r'href="[^"]*?/(pornstar|model)/([^"/?#]+)', re.I)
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


def parse_top_entries(html: str, limit: int = 500) -> list[tuple[str, str]]:
    """从 top 榜 HTML 里取 `(slug, 类型)` 列表（保序去重）。

    🔴 2026-12-02 实测：PornHub 的 `/pornstars` 目录页标题就是
    "Famous Female Pornstars and Models" —— **同一页里职业演员(`/pornstar/`)和
    认证模特(`/model/`)是混排的**（实测 109 条 pornstar + 34 条 model）。
    `/models` 是 404，没有独立的素人目录页。

    所以这里两种路由都认，类型由链接路由决定；这正是「榜单里谁是素人谁是模特」的答案。
    """
    if not html:
        return []
    block_match = _LIST_BLOCK_RE.search(html)
    block = block_match.group(1) if block_match else html
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for ptype, slug in _SLUG_ANY_RE.findall(block):
        ptype = ptype.lower()
        slug = slug.strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        out.append((slug, ptype))
        if len(out) >= limit:
            break
    return out


def parse_top_slugs(html: str, limit: int = 500, list_type: str = "pornstar") -> list[str]:
    """兼容旧调用：只取某一类型的 slug（保序去重）。"""
    return [s for s, t in parse_top_entries(html, limit) if t == list_type]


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

    # 各分档各有多少条 —— 前端据此提示「当前档位没数据，去看哪一档」。
    # 典型场景：只抓了榜单前 100 位时，第 51-250 的「上升新星」是空的，
    # 但页面默认就停在这一档 ⇒ 用户看到一片空白以为坏了。
    mode_counts = {
        key: sum(1 for it in items if it["rank"] and lo2 <= it["rank"] <= hi2)
        for key, (lo2, hi2) in MODES.items()
    }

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
            "mode_counts": mode_counts,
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


async def fetch_top_entries(gender: str = "female", limit: int = 100,
                            delay: float = DEFAULT_DELAY) -> list[tuple[str, str]]:
    """逐页抓 top 榜，返回 [(slug, 类型)]，直到拿满 limit 或翻完。

    职业与模特混在同一页（见 parse_top_entries 说明），所以只翻 `/pornstars`
    一个目录即可，类型由每条链接的路由决定。
    """
    if gender not in GENDERS:
        raise ValueError(f"gender 必须是 {GENDERS} 之一")
    base_url = TOP_LIST_URL
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for page in range(1, 21):
        url = base_url.format(gender=gender)
        if page > 1:
            url += f"&page={page}"
        html = await _fetch_html(url)
        if not html:
            break
        new_count = 0
        for slug, ptype in parse_top_entries(html, limit):
            if slug in seen:
                continue
            seen.add(slug)
            out.append((slug, ptype))
            new_count += 1
            if len(out) >= limit:
                break
        if len(out) >= limit or new_count == 0:
            break
        await asyncio.sleep(delay)
    return out[:limit]


async def fetch_top_slugs(gender: str = "female", limit: int = 100,
                          delay: float = DEFAULT_DELAY,
                          list_type: str | None = None) -> list[str]:
    """兼容旧接口：只返回 slug（`list_type` 给定时按类型过滤）。"""
    entries = await fetch_top_entries(gender, limit, delay)
    if list_type in PH_TYPES:
        entries = [e for e in entries if e[1] == list_type]
    return [s for s, _ in entries]


async def fetch_profile(slug: str, list_type: str = "pornstar") -> Optional[dict]:
    """抓单个演员资料页。失败返回 None（由调用方计入失败数）。

    资料页路由跟着榜单走：职业榜用 `/pornstar/`，素人榜用 `/model/`。
    """
    route = "model" if list_type == "model" else "pornstar"
    url = f"https://www.pornhub.com/{route}/{slug}"
    html = await _fetch_html(url)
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


async def _set_progress(data: dict) -> None:
    """写抓取进度（独立短会话，避免和抓取主事务互相拖住）。"""
    db = _db()
    session = await db.get_session()
    try:
        await _meta_set(session, "progress", data)
        await session.commit()
    except Exception as e:
        logger.debug("[hotmap] 写进度失败: %s", e)
    finally:
        await session.close()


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
                          photo_url: str = "", country: str = "",
                          performer_type: str = "pornstar") -> None:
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
            performer_type=performer_type,
        ))
        return
    row.name = name or row.name
    row.rank = rank or row.rank
    row.total_views = total_views or row.total_views
    row.photo_url = photo_url or row.photo_url
    row.country = country or row.country
    row.performer_type = performer_type or row.performer_type


async def refresh_hotmap(gender: str = "female", limit: int = 100,
                         delay: float = DEFAULT_DELAY,
                         list_type: str = "both",
                         concurrency: int = DEFAULT_CONCURRENCY) -> dict:
    """抓一轮榜单并落库。限速 + 小并发；重复调用会被锁挡掉。

    榜单页里职业(`/pornstar/`)与模特(`/model/`)混排，一次抓全；
    每种类型各自从第 1 名开始计数（rank 是「该类型内」的名次）。
    `list_type` 仅为兼容旧调用保留。

    🔴 2026-12-11：串行改小并发。
      实测单个资料页 3~14s（PH 出网抖动），串行 100 人跑了 767s（7.7s/人），
      抓 200 位要 26 分钟 —— 页面上就是「进度条十几分钟不动、像卡死」。
      现在默认 4 路并发（每任务各自 sleep `delay`），写库仍在主协程串行，
      SQLite 单写者不受影响；实测 200 位可压到 ~8 分钟。
    """
    if gender not in GENDERS:
        raise ValueError(f"gender 必须是 {GENDERS} 之一")
    if _refresh_lock.locked():
        return {"status": "busy", "message": "已有一轮榜单抓取在进行"}

    workers = max(1, min(8, int(concurrency or 1)))

    async with _refresh_lock:
        started = datetime.now()
        snapshot_date = _today()
        result = {
            "status": "ok", "gender": gender, "snapshot_date": snapshot_date,
            "list_type": "both", "requested": limit, "found": 0,
            "saved": 0, "failed": 0, "by_type": {},
            "concurrency": workers,
            "errors": [], "started_at": started.isoformat(timespec="seconds"),
            "finished_at": None,
        }

        entries = await fetch_top_entries(gender, limit, delay)
        result["found"] = len(entries)
        if not entries:
            result["status"] = "error"
            result["errors"].append("榜单页没有解析到任何 slug（可能被 Cloudflare 拦截或改版）")
            result["finished_at"] = datetime.now().isoformat(timespec="seconds")
            await _save_last_run(result)
            return result

        # 进度写进 hotmap_meta["progress"]：200 人要跑好几分钟，
        # 光靠"抓取完成后才更新 last_run"会让页面看起来一直没动静。
        progress = {
            "running": True, "gender": gender, "requested": limit,
            "found": len(entries), "saved": 0, "failed": 0, "by_type": {},
            "concurrency": workers, "elapsed_sec": 0, "eta_sec": None,
            "started_at": result["started_at"],
            "updated_at": result["started_at"],
        }
        await _set_progress(progress)

        db = _db()
        session = await db.get_session()
        sem = asyncio.Semaphore(workers)
        type_counter = {"pornstar": 0, "model": 0}
        jobs: list[asyncio.Task] = []
        finished_all = False
        last_write_at = 0.0
        last_write_n = 0

        async def _fetch_one(_slug: str, _ptype: str, _rank: int):
            """单个人：等并发额度 → 限速 sleep → 抓资料页。异常不外抛。"""
            async with sem:
                await asyncio.sleep(delay)
                try:
                    prof = await fetch_profile(_slug, list_type=_ptype)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[hotmap] %s 抓取异常: %s", _slug, exc)
                    prof = None
                return _rank, _slug, _ptype, prof

        try:
            for slug, ptype in entries:
                type_counter[ptype] = type_counter.get(ptype, 0) + 1
                jobs.append(asyncio.create_task(
                    _fetch_one(slug, ptype, type_counter[ptype])
                ))

            # asyncio.wait(FIRST_COMPLETED)：3.13+ 仍稳定，别用 as_completed（已弃用）
            pending = set(jobs)
            done_n = 0
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    rank, slug, ptype, prof = task.result()
                    done_n += 1
                    if not prof:
                        result["failed"] += 1
                        if len(result["errors"]) < 10:
                            result["errors"].append(f"{slug}({ptype}): 资料页解析失败")
                    else:
                        await upsert_snapshot(
                            session,
                            snapshot_date=snapshot_date, slug=slug,
                            name=prof.get("name") or slug, gender=gender,
                            rank=rank, total_views=prof.get("total_views") or 0,
                            photo_url=prof.get("photo_url") or "",
                            country=prof.get("country") or "",
                            performer_type=ptype,
                        )
                        result["saved"] += 1
                        result["by_type"][ptype] = result["by_type"].get(ptype, 0) + 1

                if done_n % 20 == 0:
                    await session.commit()

                # 进度：每 2 个或每 2 秒写一次（原来每 10 个、约 70 秒才跳一格）。
                # ⚠️ 必须用**同一个 session** 写：抓取主事务里已有未提交的写，
                # 另开连接写 meta 会被 SQLite 写锁挡住（之前进度停在 0 就是这个原因）。
                now = datetime.now()
                elapsed = (now - started).total_seconds()
                if done_n != last_write_n and (done_n - last_write_n >= 2 or elapsed - last_write_at >= 2):
                    remain = max(0, len(entries) - done_n)
                    progress.update({
                        "saved": result["saved"], "failed": result["failed"],
                        "by_type": dict(result["by_type"]),
                        "elapsed_sec": int(elapsed),
                        "eta_sec": int(elapsed / done_n * remain) if done_n else None,
                        "updated_at": now.isoformat(timespec="seconds"),
                    })
                    await _meta_set(session, "progress", progress)
                    await session.commit()
                    last_write_at = elapsed
                    last_write_n = done_n
            await session.commit()
        except Exception as e:
            await session.rollback()
            logger.exception("[hotmap] 抓取中断")
            result["status"] = "error"
            result["errors"].append(str(e))
        finally:
            # 未跑完的任务（异常/取消）先收掉，别留着继续打 PH
            for t in jobs:
                if not t.done():
                    t.cancel()
            try:
                await session.close()
            except BaseException:  # noqa: BLE001
                pass
            if not finished_all:
                # 兜底：异常/取消时也别让 progress 永远停在 running=True，
                # 否则前端会一直显示「抓取中」、按钮永久禁用。
                progress.update({
                    "running": False, "saved": result["saved"],
                    "failed": result["failed"], "by_type": dict(result["by_type"]),
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                })
                try:
                    await _set_progress(progress)
                except BaseException:  # noqa: BLE001
                    pass

        finished_all = True
        result["finished_at"] = datetime.now().isoformat(timespec="seconds")
        result["elapsed_sec"] = int((datetime.now() - started).total_seconds())
        progress.update({
            "running": False, "saved": result["saved"], "failed": result["failed"],
            "by_type": dict(result["by_type"]), "eta_sec": 0,
            "elapsed_sec": result["elapsed_sec"],
            "updated_at": result["finished_at"],
        })
        await _set_progress(progress)
        await _save_last_run(result)
        logger.info(
            "[hotmap] 完成 gender=%s saved=%s failed=%s 并发=%s 用时 %ss",
            gender, result["saved"], result["failed"], workers, result["elapsed_sec"],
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

async def _load_rows(gender: str, since_days: int = 60,
                     performer_type: str | None = "pornstar") -> list[dict]:
    from sqlalchemy import or_, select
    from app.db.pornhub_models import HotmapSnapshot

    floor = (date.today() - timedelta(days=since_days)).isoformat()
    db = _db()
    session = await db.get_session()
    try:
        conds = [
            HotmapSnapshot.gender == gender,
            HotmapSnapshot.snapshot_date >= floor,
        ]
        if performer_type == "pornstar":
            # 老数据没有 performer_type 列（NULL），一律视为职业榜 —— 否则加列后历史榜单会凭空消失
            conds.append(or_(HotmapSnapshot.performer_type == "pornstar",
                             HotmapSnapshot.performer_type.is_(None)))
        elif performer_type in PH_TYPES:
            conds.append(HotmapSnapshot.performer_type == performer_type)
        rows = (await session.execute(
            select(HotmapSnapshot).where(*conds)
        )).scalars().all()
        return [{
            "snapshot_date": r.snapshot_date, "slug": r.slug, "name": r.name,
            "gender": r.gender, "rank": r.rank, "total_views": r.total_views,
            "photo_url": r.photo_url, "country": r.country,
            "performer_type": r.performer_type or "pornstar",
        } for r in rows]
    finally:
        await session.close()


def _slug_from_profile_url(url: str | None) -> str:
    """从本地演员的 profile_url 里抠 slug（`/pornstar/x` 或 `/model/x/videos`）。"""
    if not url:
        return ""
    m = re.search(r"/(?:pornstar|model)/([^/?#]+)", str(url), re.I)
    return m.group(1).strip().lower() if m else ""


async def attach_local_library(items: list[dict]) -> dict:
    """给榜单条目挂上「本地库有没有这个人 / 有几部作品」。

    匹配优先级：profile_url 里的 slug（最可靠）→ 演员名（忽略大小写）。
    返回汇总 {"owned": n, "known": n, "missing": n}：
      owned  本地有作品
      known  本地有演员记录但 0 部作品
      missing 本地完全没有
    """
    from sqlalchemy import select
    from app.db.pornhub_models import PornhubActor

    summary = {"owned": 0, "known": 0, "missing": 0}
    if not items:
        return summary

    db = _db()
    session = await db.get_session()
    try:
        actors = (await session.execute(
            select(PornhubActor.id, PornhubActor.name, PornhubActor.profile_url,
                   PornhubActor.movie_count)
        )).all()
    finally:
        await session.close()

    from app.utils.pornhub_actor_type import performer_type as _ptype

    by_slug: dict[str, tuple] = {}
    by_name: dict[str, tuple] = {}
    for a in actors:
        slug = _slug_from_profile_url(a.profile_url)
        if slug:
            by_slug.setdefault(slug, a)
        if a.name:
            by_name.setdefault(str(a.name).strip().lower(), a)

    for it in items:
        slug = (it.get("slug") or "").strip().lower()
        name = (it.get("name") or "").strip().lower()
        hit = by_slug.get(slug) or by_name.get(name)
        if hit is None:
            it["local"] = {"status": "missing"}
            summary["missing"] += 1
            continue
        count = int(hit.movie_count or 0)
        status = "owned" if count > 0 else "known"
        it["local"] = {
            "status": status,
            "actor_id": hit.id,
            "name": hit.name,
            "movie_count": count,
            "performer_type": _ptype(hit.profile_url),
        }
        summary[status] += 1

    return summary


async def build_board(mode: str = "rising", gender: str = "female",
                      window: str = "1d",
                      performer_type: str = "pornstar") -> dict:
    rows = await _load_rows(gender, performer_type=performer_type)
    board = compute_board(rows, mode=mode, gender=gender, window=window)
    board["meta"]["performer_type"] = performer_type
    board["meta"]["performer_type_label"] = TYPE_LABELS.get(performer_type, performer_type)
    board["meta"]["last_run"] = await get_meta("last_run")
    # 与本地演员库挂钩：哪些已入库、哪些没有（对齐 LTX「已拥有 / 缺失」的体验）
    board["meta"]["local_summary"] = await attach_local_library(board["items"])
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
                HotmapSnapshot.performer_type,
                func.count().label("n"),
            ).group_by(HotmapSnapshot.snapshot_date, HotmapSnapshot.gender,
                       HotmapSnapshot.performer_type)
            .order_by(HotmapSnapshot.snapshot_date.desc())
        )).all()
        dates = [{"date": d, "gender": g, "type": t or "pornstar", "count": int(n)}
                 for d, g, t, n in rows]
        total = (await session.execute(
            select(func.count()).select_from(HotmapSnapshot)
        )).scalar() or 0
        # 按身份汇总（前端用来显示「职业榜 / 素人榜各多少条」）
        by_type = {}
        for d in dates:
            by_type[d["type"]] = by_type.get(d["type"], 0) + d["count"]

        # 进度：进程重启会留下 running=true 的残留，用「抓取锁是否真的被占用」兜底
        prog = await get_meta("progress") or {}
        if prog.get("running") and not _refresh_lock.locked():
            prog = {**prog, "running": False, "stale": True}

        return {
            "total_rows": int(total),
            "dates": dates[:60],
            "day_count": len({d["date"] for d in dates}),
            "latest_date": dates[0]["date"] if dates else None,
            "by_type": by_type,
            "type_labels": TYPE_LABELS,
            "progress": prog or None,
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
                performer_type=(r.get("performer_type") or "pornstar"),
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
