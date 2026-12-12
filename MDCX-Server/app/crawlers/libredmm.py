"""LibreDMM 开放 API 爬虫（https://www.libredmm.com/api/v1/movies/{code}）。

2026-12-01 从参考项目 ref141-javinizer-go 发现并实测接入：
- 该站提供公开 JSON API，**无需 Cookie / Token**，实测 MIDE-980 / SSIS-001 / ABP-998
  全部 HTTP 200 返回完整日文标题/演员/厂牌/标签/导演/评分/封面/预览图。
- 字段极全（DMM 官方数据镜像），可作为 JAV 有码的高质量补充源。
- 只处理有码 JAV 番号（libredmm 收录 DMM 作品），不碰无码/FC2/PH。

来源: javinizer/javinizer-go ref141 internal/scraper/libredmm/libredmm.go
  - buildMovieAPIURL: {base}/api/v1/movies/{code}
  - pollMovieCtx: 202「处理中」按 retry-after 轮询；works 消歧（movie 为空但有 works 时
    取首个 work code 重取一次）；404=不存在；502=源站临时不可用；其余非 200 视为错误。
失效信号: 持续 404 / 响应缺 movie 字段 / 持续超时
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date
from typing import Optional

from app.crawlers.base import ActorInfo, BaseCrawler, CrawlerPriority, ScrapeResult
from app.crawlers.provider import register_crawler
from app.scraper.errors import ResourceUnavailable
from app.utils.http_client import AsyncHttpClient

logger = logging.getLogger(__name__)

API_BASE = "https://www.libredmm.com/api/v1"
# 202「处理中」最多轮询次数与默认等待（源站会带 retry-after，缺失时用默认值）
POLL_MAX_ATTEMPTS = 3
POLL_WAIT_DEFAULT = 2.0

LIBREDMM_META = {
    "source_repo": "javinizer/javinizer-go (ref141)",
    "source_file": "internal/scraper/libredmm/libredmm.go",
    "api_base": API_BASE,
    "auth": "无（公开 API，免 Cookie）",
    "deprecated_after": None,
}


def _normalize_code(value) -> str:
    """番号归一用于精确比对：忽略大小写与所有分隔符。"""
    return re.sub(r"[^0-9A-Z]", "", str(value or "").upper())


def _codes_match(expected: str, site_code: str) -> bool:
    """判断站点返回番号是否就是请求的番号（防站点归一错片）。

    🔴 2026-12-12 实测（ref43-Hazard804-mdcx 8ae13f8 同样记录）：
      `GET /api/v1/movies/SSIS-001-4K` 返回 HTTP 200，但 ``movie.code = SSIS-014``
      —— 站点把 ``SSIS-001-4K`` 归一成了 ``SSIS-014``，是**完全不同的另一部作品**
      （梦乃あいか）。若直接采用会把我方 SSIS-001-4K 文件的标题/演员/封面写成错片数据。
    判定规则（对齐 ref43 ``codes_match``）：归一后完全相等才通过；只额外容忍输入带
    字母后缀（``-C`` 中文字幕版 / ``-UC`` 破解版，同一作品）；**数字后缀一律视为不同作品**
    （``SSIS-001-4K``→归一 ``SSIS0014K`` ≠ ``SSIS014`` ⇒ 拒绝）。
    """
    target = _normalize_code(expected)
    code = _normalize_code(site_code)
    if not target or not code:
        return False
    if target == code:
        return True
    # 仅容忍纯字母后缀（C/UC 等版本标识，仍属同一作品）
    return bool(target.startswith(code) and re.fullmatch(r"[A-Z]{1,3}", target[len(code):]))


def _map_review_rating(review) -> tuple[Optional[float], Optional[int]]:
    """LibreDMM 的 ``review``（DMM 星级 1~5）→ 本仓 10 分制的 (rating, votes)。

    🔴 2026-12-12（ref141-javinizer-go 2ce36f7「scale LibreDMM ratings」）：
      ``review.average`` 是 **5 分制**，而本仓全链路（merger 的 0-10 过滤、
      前端展示、NFO rating）都按 10 分制。不 ×2 会让 4.2 星的片子在库里
      显示 4.2 分，并在多源合并时被当成低分源输给别的源。
      参考实现同样乘 2：``internal/scraper/libredmm/libredmm.go`` → ``Score: Average * 2``。
    """
    if not isinstance(review, dict):
        return None, None
    try:
        avg = review.get("average")
        count = review.get("count")
        rating = float(avg) * 2 if avg else None
        votes = int(count) if count else None
    except (ValueError, TypeError):
        return None, None
    return rating, votes


def _parse_date(s: Optional[str]) -> Optional[date]:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return date(*map(int, str(s).strip().replace("/", "-").replace(".", "-").split("-")[:3]))
        except (ValueError, TypeError):
            continue
    return None


def _retry_after_seconds(resp, default: float) -> float:
    """解析 retry-after（秒数形式），缺失/非法用默认值，封顶 10s 避免拖死整个刮削。"""
    try:
        raw = (getattr(resp, "headers", {}) or {}).get("retry-after")
        val = float(str(raw).strip()) if raw else default
    except (TypeError, ValueError):
        val = default
    return max(0.5, min(val, 10.0))


def _preferred_work_code(data: dict) -> str:
    """works 消歧：取首个非空 code（对应 ref141 selectPreferredWorkCode）。"""
    for w in (data.get("works") or []):
        if isinstance(w, dict):
            c = str(w.get("code") or "").strip()
            if c:
                return c
    return ""


@register_crawler
class LibreDmmCrawler(BaseCrawler):
    """LibreDMM 公开 API 爬虫（JAV 有码，字段齐全）。"""

    name = "libredmm"
    display_name = "LibreDMM (DMM 镜像)"
    base_url = "https://www.libredmm.com"
    priority = CrawlerPriority.NORMAL
    supported_types = ["jav"]
    supported_prefixes = []
    description = "LibreDMM 开放 JSON API（DMM 作品镜像，字段齐全，免登录）"
    language = "ja"
    requires_proxy = True

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        code = (code or "").strip().upper()
        if not code:
            return None
        url = f"{API_BASE}/movies/{code}"
        client = (ctx.http_client if ctx and ctx.http_client is not None else None)
        if client is not None:
            data = await self._fetch_movie_payload(client, url, code)
        else:
            # 自建客户端必须走 async with（init_session 在 __aenter__ 里做）
            async with AsyncHttpClient() as own:
                data = await self._fetch_movie_payload(own, url, code)

        movie = data.get("movie") if isinstance(data, dict) else None
        if not movie or not movie.get("title"):
            # 源站明确应答但无该番号数据 ⇒ 不喂熔断（同 PH empty_metadata 口径）
            raise ResourceUnavailable("libredmm:not_found", kind="not_found")

        # 🔴 番号严格比对（2026-12-12）：站点会把 SSIS-001-4K 归一成 SSIS-014 返回
        # 另一部作品，HTTP 仍是 200。校验失败是「确定性不匹配」，按铁律抛
        # ResourceUnavailable（绝不 return None，否则被 engine 记失败+触发熔断）。
        site_code = str(movie.get("code") or movie.get("base_code") or "")
        if site_code and not _codes_match(code, site_code):
            logger.warning(
                "LibreDMM 番号比对失败，丢弃错片: 请求=%s 站点返回=%s 标题=%s",
                code, site_code, str(movie.get("title") or "")[:60],
            )
            raise ResourceUnavailable(
                f"libredmm:code_mismatch(request={code},site={site_code})", kind="not_found"
            )

        cover = movie.get("cover") or {}
        sample_images = movie.get("sample_images") or []
        review = movie.get("review") or {}
        rating, votes = _map_review_rating(review)

        def names(key: str) -> list[str]:
            return [str(x.get("name")) for x in (movie.get(key) or []) if isinstance(x, dict) and x.get("name")]

        actors = [ActorInfo(name=n) for n in names("actresses")]

        return ScrapeResult(
            code=code,
            title=str(movie.get("title") or ""),
            source="libredmm",
            source_url=f"https://www.libredmm.com/movies/{code}",
            original_title=str(movie.get("title") or ""),
            studio=names("makers")[0] if names("makers") else None,
            maker=names("makers")[0] if names("makers") else None,
            label=names("labels")[0] if names("labels") else None,
            series=names("series")[0] if names("series") else None,
            release_date=_parse_date(movie.get("release_date")),
            duration=int(movie.get("runtime_minutes")) if movie.get("runtime_minutes") else None,
            plot=str(movie.get("description") or "") or None,
            genres=names("genres"),
            tags=names("labels"),
            actors=actors,
            all_actors=[a.name for a in actors],
            directors=names("directors"),
            rating=rating,
            votes=votes,
            cover_url=str(cover.get("url") or "") or None,
            poster_url=str(cover.get("url") or "") or None,
            thumb_url=str(cover.get("thumb_url") or "") or None,
            sample_images=[str(u) for u in sample_images if u],
            raw_data={"source": "libredmm", "code": code, "work_anchor": movie.get("work_anchor")},
        )

    async def _fetch_movie_payload(self, client, url: str, code: str) -> dict:
        """取 movie JSON，处理 202 轮询与 works 消歧。

        状态码语义（对齐 ref141 pollMovieCtx）：
        - 200：正常，返回 JSON（可能含 movie 或仅 works）
        - 202：源站在处理，按 retry-after 等待后重试，最多 POLL_MAX_ATTEMPTS 次
        - 404：该番号不存在 ⇒ ResourceUnavailable(not_found)（确定性，不喂熔断）
        - 其它 4xx（403/429 等）/5xx/网络错误：**可重试错误，原样抛出**
          （绝不能归成 not_found，否则会把限流/宕机误判为「源不收录」）
        """
        target = url
        disambiguated = False
        for attempt in range(1, POLL_MAX_ATTEMPTS + 1):
            try:
                resp = await client.get(target, headers={"Accept": "application/json"})
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if "HTTP 404" in msg:
                    raise ResourceUnavailable("libredmm:not_found", kind="not_found") from e
                # 403/429/5xx/超时等：可重试，交给上层与熔断器判断
                logger.debug("LibreDMM %s 请求异常（可重试）: %s", code, msg[:120])
                raise

            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 202:
                if attempt >= POLL_MAX_ATTEMPTS:
                    raise RuntimeError(f"libredmm 仍在处理中（202，{code}，已轮询 {attempt} 次）")
                wait = _retry_after_seconds(resp, POLL_WAIT_DEFAULT)
                logger.debug("LibreDMM %s 处理中(202)，%.1fs 后重试", code, wait)
                await asyncio.sleep(wait)
                continue

            try:
                data = json.loads(resp.text or "{}")
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"libredmm 响应非 JSON（{code}）: {e}") from e
            if not isinstance(data, dict):
                raise RuntimeError(f"libredmm 响应结构异常（{code}）")

            # works 消歧：movie 缺失但有 works 候选时，取首个 work code 重取一次
            if not (data.get("movie") or {}).get("title") and not disambiguated:
                work_code = _preferred_work_code(data)
                if work_code and work_code.upper() != code.upper():
                    disambiguated = True
                    target = f"{API_BASE}/movies/{work_code}"
                    logger.debug("LibreDMM %s → works 消歧重取 %s", code, work_code)
                    continue
            return data

        raise RuntimeError(f"libredmm 轮询未完成（{code}）")

    async def search(self, keyword: str) -> list[ScrapeResult]:
        # 精确番号 API；搜索用同端点（libredmm 也接受 pseudo_code）
        r = await self.scrape(keyword)
        return [r] if r else []
