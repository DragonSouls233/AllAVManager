"""
PORNHUB 演员主页 URL 规范化 / 整改
==================================

背景（2026-12 实测 `data/database/pornhub.db`）：
    633 位演员里，64 条 `profile_url` 含未编码空格（`/model/Abby Lovee7/videos`）、
    64 条 slug 含大写、12 条根本不是 pornhub.com（混进了 javdb.com）、28 条为空。
    这些 URL 直接拿去请求，PornHub 只会返回 404 或「聚合列表页」——
    表现为「演员不存在」。

本模块只做**可离线判定的规范化**，不发起网络请求：
    1. 域名白名单：非 pornhub.com 的一律清空并按名字重建；
    2. slug 合法化：小写 + 连字符，空格/下划线/大写全部收敛；
    3. 去重数字后缀：外部库为了防重名会加尾号（`Abby Lovee7`），
       PornHub 上没有这个后缀，去掉后再试；
    4. 空 URL 按名字重建（只有重建不出有意义的 slug 时才留空）。

注意：规范化只能保证「URL 形态是对的」，不保证这个人是真的存在 ——
是否真存在由后续刮削（`_is_list_page` 判定）或 `profile_status` 标记。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import unquote, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

PH_HOSTS_SUFFIX = "pornhub.com"
_SLUG_PATH_RE = re.compile(r"^/(?:pornstar|model)/([^/]+)(?:/.*)?$", re.I)

# 明显不是人名的垃圾（与 actor_rebuild_service 的判定保持同一口径的最小集）
_JUNK_NAME_RE = re.compile(
    r"onlyfans|chaturbate|fansly|myfans|twitter|tiktok|instagram|patreon",
    re.I,
)


def slugify_actor(name: str) -> str:
    """演员名 → PornHub slug（小写连字符）。"""
    s = (name or "").strip().lower()
    s = re.sub(r"[''`\.]", "", s)          # 去撇号/点：St. Mary → st-mary
    s = re.sub(r"[^a-z0-9]+", "-", s)      # 其余非字母数字一律连字符
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s


def strip_dedup_suffix(name: str) -> str:
    """去掉外部库的防重名尾号：`Abby Lovee7` → `Abby Lovee`。

    只在「去掉后仍是有效名字」时生效：至少 3 个字符，且不是纯数字。
    注意 `798DS`、`C0c0nutandavocad0` 这类中间/尾部数字是名字的一部分，
    不在此列 —— 只有**纯人名 + 单个尾号**才剥。
    """
    base = re.sub(r"\d+$", "", (name or "").strip()).strip()
    if len(base) >= 3 and not re.fullmatch(r"[\d\W]+", base):
        return base
    return (name or "").strip()


def classify_url(name: str, url: str | None) -> dict:
    """判定一条主页 URL 该怎么处理。

    返回 {action, url, reason}，action ∈ keep / rewrite / clear：
      keep    形态合法，原样保留
      rewrite 需要改写（返回新 URL）
      clear   无法得到有意义的 URL，清空
    """
    raw = (url or "").strip()
    clean_name = strip_dedup_suffix(name)
    slug = slugify_actor(clean_name)

    if not raw:
        if slug and len(slug) >= 3 and not _JUNK_NAME_RE.search(name or ""):
            return {"action": "rewrite",
                    "url": f"https://www.pornhub.com/pornstar/{slug}",
                    "reason": "empty_url_rebuilt"}
        return {"action": "clear", "url": "", "reason": "empty_url_no_slug"}

    try:
        parts = urlsplit(raw)
    except ValueError:
        return {"action": "clear", "url": "", "reason": "unparsable_url"}

    host = (parts.netloc or "").lower().split(":")[0]
    if not (host == PH_HOSTS_SUFFIX or host.endswith("." + PH_HOSTS_SUFFIX)):
        return {"action": "clear", "url": "", "reason": f"foreign_domain:{host or '?'}"}

    path_dec = unquote(parts.path or "")
    m = _SLUG_PATH_RE.match(path_dec)
    if not m:
        return {"action": "clear", "url": "", "reason": "not_a_profile_path"}

    old_slug = m.group(1)
    wanted = slugify_actor(old_slug)
    # 用「名字推出来的 slug」优先；名字推不出时退回 URL 里那个
    if slug and len(slug) >= 3 and not _JUNK_NAME_RE.search(name or ""):
        wanted = slug
    if not wanted:
        return {"action": "clear", "url": "", "reason": "empty_slug"}

    route = "pornstar" if "/pornstar/" in path_dec.lower() else "model"
    # 保留原 host（cn / www 决定地区版本，不做跨区改写）
    keep_videos = route == "model" and path_dec.rstrip("/").lower().endswith("/videos")
    path = f"/{route}/{wanted}" + ("/videos" if keep_videos else "")
    new_url = urlunsplit((parts.scheme or "https", parts.netloc, path, "", ""))

    if new_url == raw:
        return {"action": "keep", "url": raw, "reason": "ok"}
    if " " in old_slug or "%20" in raw:
        reason = "space_in_slug"
    elif old_slug != old_slug.lower():
        reason = "uppercase_slug"
    elif old_slug != wanted:
        reason = "slug_normalized"
    else:
        reason = "rebuilt"
    return {"action": "rewrite", "url": new_url, "reason": reason}


def plan_fix(actors: list[dict]) -> dict:
    """批量生成整改方案（纯函数）。

    `actors` 每项含 {id, name, profile_url}。返回统计 + 明细；
    明细里 only `action != keep` 的才需要写库。
    """
    stats = {"total": len(actors), "keep": 0, "rewrite": 0, "clear": 0}
    reasons: dict[str, int] = {}
    changes: list[dict] = []
    for a in actors:
        verdict = classify_url(a.get("name") or "", a.get("profile_url"))
        stats[verdict["action"]] += 1
        reasons[verdict["reason"]] = reasons.get(verdict["reason"], 0) + 1
        if verdict["action"] != "keep":
            changes.append({
                "id": a.get("id"),
                "name": a.get("name"),
                "old_url": a.get("profile_url") or "",
                "new_url": verdict["url"],
                "action": verdict["action"],
                "reason": verdict["reason"],
            })
    return {"stats": stats, "reasons": reasons, "changes": changes}
