"""
欧美模块刮削器 - ThePornDB API

参考来源：
- P0: mdcx-master/mdcx/crawlers/theporndb.py (MIT License, ~310行)
- P0: CommunityScrapers-master/scrapers/py_common/types.py (数据类型)

整合说明：
- API 调用逻辑: 参考 P0 theporndb.py 的 read_data() 解析逻辑
- 代理集成: 通过 MDCX 内置代理 (强制)
- 数据模型: 适配 MDCX ScrapeResult
- 认证: 支持 ThePornDB API Key (从配置读取)
"""

import re
from datetime import date
from typing import Optional

from app.crawlers.base import (
    ActorInfo,
    BaseCrawler,
    CrawlerPriority,
    ScrapeResult,
)
from app.crawlers.provider import register_crawler
from app.utils.logger import get_logger

logger = get_logger(__name__)

# ThePornDB API 端点
THEPORNDB_API_BASE = "https://api.theporndb.net"
THEPORNDB_SEARCH = f"{THEPORNDB_API_BASE}/scenes?q={{query}}"
THEPORNDB_DETAIL = f"{THEPORNDB_API_BASE}/scenes/{{slug}}"
# 2026-12-22：ThePornDB pHash 查询端点（来自 ref43 `1caab71`）
THEPORNDB_HASH_SEARCH = f"{THEPORNDB_API_BASE}/{{kind}}?hash={{hash}}&hashType=PHASH&per_page=25"

# pHash 匹配阈值（来自 ref43：64bit 汉明距离 + 时长容差）
PHASH_MAX_DISTANCE = 10
PHASH_DURATION_TOLERANCE = 2

# 未配置 API Key 时只告警一次，避免批量刮削刷屏
_NO_KEY_WARNED = False


def select_phash_match(items: list, phash: str, duration: int, kind: str, log=None) -> Optional[dict]:
    """在 pHash 查询结果里按汉明距离 + 时长确认命中；无法区分时拒绝。

    2026-12-22（ref43 `1caab71`）：服务端返回的候选未必真的带 PHASH，
    只认「距离 + 时长」都通过的条目；多条都通过且无法区分时拒绝自动匹配，
    不退化成"服务端返回就直接信任"。
    """
    from app.services.video_hash import phash_hamming_distance

    def _log(msg):
        if log:
            log(msg)

    verified: list[tuple[int, dict]] = []
    unverified: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        hashes = item.get("hashes") or []
        matched_hash = None
        for h in hashes:
            if isinstance(h, dict) and str(h.get("type") or "").upper() == "PHASH":
                matched_hash = h.get("hash")
                break
        if matched_hash is None:
            unverified.append(item)
            continue
        distance = phash_hamming_distance(str(matched_hash), phash)
        item_duration = item.get("duration")
        try:
            item_duration = int(float(item_duration))
        except (TypeError, ValueError):
            item_duration = None
        if distance > PHASH_MAX_DISTANCE:
            continue
        if duration > 0 and item_duration is not None and abs(item_duration - duration) > PHASH_DURATION_TOLERANCE:
            continue
        verified.append((distance, item))

    if verified:
        verified.sort(key=lambda x: x[0])
        best_distance = verified[0][0]
        # 多个候选且最小距离接近（差异 <2）→ 无法区分，拒绝
        near = [it for dist, it in verified if dist <= best_distance + 1]
        if len(near) > 1:
            _log(f"pHASH 命中但距离接近，拒绝自动匹配: {len(near)} 条候选")
            return None
        return verified[0][1]

    if unverified:
        _log(f"pHASH 返回 {len(unverified)} 条且无哈希可用于区分，拒绝自动匹配")
    return None


def _pick_matching_scene(scenes: list, query: str) -> Optional[dict]:
    """从搜索结果里挑**标题真正匹配**的一条。

    🔴 2026-10-04：ThePornDB 的 ?q= 是模糊搜索，直接取 scenes[0] 会返回
    完全无关的热门场景（写进库就是一部错的电影）。必须逐条用
    is_scene_match()（difflib ≥ 0.75，与 CommunityScrapers 同阈值）校验。
    标题完全相等时优先。
    """
    from app.services.western_utils import is_scene_match

    if not scenes:
        return None
    q = (query or "").strip().lower()
    fallback = None
    for s in scenes[:20]:
        t = (s.get("title") or "").strip()
        if not t:
            continue
        if t.lower() == q:
            return s
        if fallback is None and is_scene_match(query, t):
            fallback = s
    return fallback


def _parse_theporndb_response(data: dict) -> Optional[ScrapeResult]:
    """解析 ThePornDB API 响应（参考 mdcx theporndb.py read_data）"""
    if not data:
        return None

    title = data.get("title") or ""
    outline = data.get("description") or ""
    outline = outline.replace("<p>", "").replace("</p>", "")

    release = data.get("date") or ""
    release_date = None
    if release:
        try:
            release_date = date.fromisoformat(release[:10]).strftime("%Y-%m-%d")
        except (ValueError, IndexError):
            pass

    # 封面（参考 mdcx: data["background"]["large"] -> fallback data["image"]）
    cover_url = ""
    try:
        cover_url = data["background"]["large"]
    except (KeyError, TypeError):
        cover_url = data.get("image") or ""

    # 海报
    poster_url = ""
    try:
        poster_url = data["posters"]["large"]
    except (KeyError, TypeError):
        poster_url = data.get("poster") or ""

    # 时长（ThePornDB API 返回**秒**，而 ScrapeResult.duration 契约是**分钟**
    #——见 javbus._get_duration / javdb._get_duration，两者都返回整数分钟，
    #  NFO <runtime> 也是分钟。不转换会造成 60 倍偏差。）
    duration = None
    try:
        duration = int(data.get("duration", 0)) // 60 or None
    except (ValueError, TypeError):
        pass

    # 站点和品牌网络（参考 mdcx: data["site"]["name"] / data["site"]["network"]["name"]）
    site = ""
    try:
        site = data["site"]["name"]
    except (KeyError, TypeError):
        pass

    # 2026-12-22（ref43 `fe0f4dd`）：network 为顶层厂牌，parent 为上级站点；
    # 独立站点两者都可能为空，此时回退到站点名本身，避免 studio 恒空。
    studio = ""
    site_obj = data.get("site") if isinstance(data.get("site"), dict) else {}
    network = site_obj.get("network")
    parent = site_obj.get("parent")
    if isinstance(network, dict) and network.get("name"):
        studio = str(network["name"])
    elif isinstance(parent, dict) and parent.get("name"):
        studio = str(parent["name"])
    elif site:
        studio = str(site)

    # 标签
    tags = []
    try:
        tags = [t["name"] for t in data.get("tags", [])]
    except (KeyError, TypeError):
        pass

    # 演员
    # 2026-12-22（ref43 `fe0f4dd`）：性别优先取 parent.extras.gender；部分演员
    # parent 为空（如男演员 Milan），真实性别在顶层 extra.gender。此前男演员
    # 会混入 actors；这里过滤 male，但性别取不到时仍按演员保留，避免脏数据
    # 截断后续演员。全部演员（含男演员）保留在 raw_data 供上层使用。
    actors = []
    try:
        for performer in data.get("performers", []):
            name = performer.get("name") or ""
            if not name:
                continue
            gender = ""
            p_parent = performer.get("parent")
            if isinstance(p_parent, dict):
                extras = p_parent.get("extras")
                if isinstance(extras, dict):
                    gender = str(extras.get("gender") or "")
            if not gender:
                extra = performer.get("extra")
                if isinstance(extra, dict):
                    gender = str(extra.get("gender") or "")
            if gender.lower() == "male":
                continue
            actor = ActorInfo(name=name)
            try:
                actor.avatar_url = performer.get("image") or ""
                actor.extra = {
                    "id": performer.get("id"),
                    "slug": performer.get("slug"),
                    "gender": gender,
                }
            except Exception:
                pass
            actors.append(actor)
    except (KeyError, TypeError):
        pass

    # 编码（参考 mdcx: slug 作为 code）
    slug = data.get("slug") or ""
    code = slug or title

    # trailer
    trailer = data.get("trailer") or ""

    result = ScrapeResult(
        code=code,
        title=title,
        source="theporndb",
        original_title=title,
        studio=studio,
        release_date=release_date,
        duration=duration if duration and duration > 0 else None,
        genres=[],  # ThePornDB 不区分类别
        tags=tags,
        actors=actors,
        cover_url=cover_url,
    )
    result.raw_data = data

    return result


@register_crawler
class ThePornDBCrawler(BaseCrawler):
    """ThePornDB 欧美刮削器

    参考: mdcx-master/mdcx/crawlers/theporndb.py (P0)
    使用 ThePornDB API 获取欧美影片元数据。
    所有请求通过 MDCX 内置代理。
    """

    name = "theporndb"
    display_name = "ThePornDB"
    base_url = THEPORNDB_API_BASE

    priority = CrawlerPriority.NORMAL
    supported_types = ["western"]
    supported_prefixes = []
    description = "ThePornDB API 欧美影片元数据刮削"
    language = "en"
    requires_proxy = True  # 强制使用内置代理

    def _get_api_key(self) -> str:
        """从配置获取 API Key"""
        try:
            from app.config.manager import get_config
            config = get_config()
            return getattr(config.modules.western, "theporndb_api_key", "") or ""
        except Exception:
            return ""

    def _ensure_api_key(self) -> Optional[str]:
        """校验 API Key 是否已配置。

        ThePornDB 的 scenes 接口**必须**带 Bearer Token，未配置时请求必定 401。
        旧实现仍会发出请求，导致每次刮削都打一条 ERROR 日志并白耗一次代理连接
        （批量刮削时会刷屏，且让人误以为是网络/站点故障）。

        现在改为：未配置即短路返回，只 warning 一次，让刮削流程继续走其它源。
        """
        api_key = self._get_api_key()
        if api_key:
            return api_key
        global _NO_KEY_WARNED
        if not _NO_KEY_WARNED:
            _NO_KEY_WARNED = True
            logger.warning(
                "ThePornDB 未配置 API Key，已跳过该数据源"
                "（请在「设置」-「网络」-「API Token」中填写 theporndb_api_key 后生效）"
            )
        return None

    def _get_headers(self) -> dict:
        """构建请求头"""
        headers = {
            "Accept": "application/json",
            "User-Agent": "MDCX/3.0",
        }
        api_key = self._get_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    async def _scrape_by_phash(
        self, video_path: str, kind: str, headers: dict, client
    ) -> Optional[dict]:
        """用视频 pHash 查询 ThePornDB，返回确认命中的场景（否则 None）。

        2026-12-22（ref43 `1caab71`）：文件名搜索全未命中/歧义时的兜底。
        """
        from app.services.video_hash import compute_video_phash

        phash_result = await compute_video_phash(video_path)
        if not phash_result:
            return None
        phash, duration = phash_result
        url = THEPORNDB_HASH_SEARCH.format(kind=kind, hash=phash)
        try:
            resp = await client.get_json(url, headers=headers)
        except Exception as e:
            logger.warning("ThePornDB pHash 查询失败: %s", e)
            return None
        items = (resp or {}).get("data", []) if isinstance(resp, dict) else []
        matched = select_phash_match(items, phash, duration, kind, log=logger.debug)
        if matched:
            logger.info("ThePornDB pHash 命中: %s (distance≤%d)", video_path, PHASH_MAX_DISTANCE)
        return matched

    async def scrape(self, code: str, ctx=None) -> Optional[ScrapeResult]:
        """刮削指定影片

        Args:
            code: 影片 slug 或标题
            ctx: 单次刮削上下文（可选，2026-12-22 用于 pHash 兜底取 local video_path）
        """
        from app.services.proxy_manager import get_effective_proxy_url
        from app.utils.http_client import AsyncHttpClient

        # 未配置 Key 时直接短路，不发无意义的 401 请求
        if not self._ensure_api_key():
            return None

        proxy = get_effective_proxy_url()
        headers = self._get_headers()

        async with AsyncHttpClient(proxy=proxy) as client:
            try:
                # 先搜索
                search_url = THEPORNDB_SEARCH.format(query=code)
                resp = await client.get_json(search_url, headers=headers)

                scenes = resp.get("data", []) if resp else []
                scene_data = None
                if scenes:
                    # 🔴 2026-10-04：旧代码直接取 scenes[0] ⇒ 模糊搜索必返**假数据**
                    #    （实测无关关键词也会命中一条热门场景）。改为逐条校验标题。
                    scene_data = _pick_matching_scene(scenes, code)

                # 2026-12-22（D3，ref43 `569cab4`）：带采集站前缀（489155.com@）
                # 的番号未应用转义字符串导致搜索不到。原 query 无匹配时，
                # 去掉前缀后重搜一次。
                if not scene_data:
                    from app.services.western_utils import strip_escape_strings
                    cleaned = strip_escape_strings(code)
                    if cleaned and cleaned != code:
                        logger.info("ThePornDB 用清理前缀后的 query 重试: %s -> %s", code, cleaned)
                        resp2 = await client.get_json(
                            THEPORNDB_SEARCH.format(query=cleaned), headers=headers
                        )
                        scenes2 = resp2.get("data", []) if resp2 else []
                        scene_data = _pick_matching_scene(scenes2, cleaned)

                # 2026-12-22：标题搜索无结果/无匹配时，pHash 兜底。
                # 本地文件路径优先从 ctx.video_path 取，其次 code 本身是路径时。
                if not scene_data:
                    from pathlib import Path as _Path
                    local_path = getattr(ctx, "video_path", None) if ctx else None
                    if not local_path and _Path(str(code)).is_file():
                        local_path = str(code)
                    if local_path and _Path(str(local_path)).is_file():
                        scene_data = await self._scrape_by_phash(
                            str(local_path), "scenes", headers, client
                        )
                    if not scene_data:
                        logger.info(f"ThePornDB 无匹配项（含 pHash 兜底）: {code}")
                        self.mark_error()
                        return None

                result = _parse_theporndb_response(scene_data)
                if not result:
                    self.mark_error()
                    return None

                self.mark_success()
                return result

            except Exception as e:
                # 401/403 是 Token 问题而非站点故障，单独提示，避免被当成网络错误反复排查
                if "401" in str(e) or "403" in str(e):
                    logger.warning(f"ThePornDB Token 无效或已过期 [{code}]，请检查 API Key 配置")
                else:
                    logger.error(f"ThePornDB 刮削失败 [{code}]: {e}")
                self.mark_error()
                return None

    async def search(self, keyword: str) -> list[ScrapeResult]:
        """搜索欧美影片"""
        from app.services.proxy_manager import get_effective_proxy_url
        from app.utils.http_client import AsyncHttpClient

        results = []
        if not self._ensure_api_key():
            return results

        proxy = get_effective_proxy_url()
        headers = self._get_headers()

        async with AsyncHttpClient(proxy=proxy) as client:
            try:
                search_url = THEPORNDB_SEARCH.format(query=keyword)
                resp = await client.get_json(search_url, headers=headers)

                scenes = resp.get("data", []) if resp else []
                # 🔴 2026-10-04：search() 语义是「返回候选列表」，
                #    保持最多 20 条不变（供上层做人工挑选）；
                #    但**排序**改为匹配度优先，避免无关条目排在最前被误选。
                if scenes:
                    # 2026-12-22（ref43 `fe0f4dd`）：改用「标题 + 演员词」
                    # 综合评分，避免多人场景演员信息被丢弃、无关热门场景排前面。
                    from app.services.western_utils import candidate_score
                    scenes = sorted(
                        scenes[:20],
                        key=lambda s: candidate_score(keyword, s),
                        reverse=True,
                    )
                for scene_data in scenes:
                    result = _parse_theporndb_response(scene_data)
                    if result:
                        results.append(result)
            except Exception as e:
                if "401" in str(e) or "403" in str(e):
                    logger.warning(f"ThePornDB Token 无效或已过期 [{keyword}]，请检查 API Key 配置")
                else:
                    logger.error(f"ThePornDB 搜索失败 [{keyword}]: {e}")

        return results
