"""jubei.jp 辅助检索（2026-12-22 D2，移植自 ref43 `mdcx/core/jubei.py`）。

jubei 只当 **ASIN 候选来源**：用番号/日文标题定位 Amazon ASIN，
真正的封面有效性仍由 Amazon 图片下载 + Content-Type/魔数校验决定。

2026-12-22 实测：直连与现有 socks 出口均返回 Cloudflare 403；
已把 ``jubei.jp`` 加入日本出口域名列表，默认功能开关关闭，
避免无日本节点时每条海报都多跑一轮请求。
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from html import unescape
from typing import Optional

from app.utils.http_client import AsyncHttpClient

JUBEI_SEARCH_RESULT_URL = "https://jubei.jp/search_result"
JUBEI_TIMEOUT_SECONDS = 10.0
JUBEI_COOLDOWN_SECONDS = 300.0
JUBEI_REQUEST_INTERVAL_SECONDS = 0.35

_state_lock = threading.Lock()
_unavailable_until = 0.0
_next_request_at = 0.0


@dataclass(frozen=True)
class JubeiSearchItem:
    asin: str
    title: str
    media: str = ""
    actors: str = ""
    release: str = ""


def reset_jubei_state() -> None:
    """测试用：重置冷却与节流状态。"""
    global _unavailable_until, _next_request_at
    with _state_lock:
        _unavailable_until = 0.0
        _next_request_at = 0.0


def is_jubei_available() -> bool:
    with _state_lock:
        return time.monotonic() >= _unavailable_until


def _mark_jubei_unavailable(reason: str) -> None:
    global _unavailable_until
    now = time.monotonic()
    with _state_lock:
        first_time = now >= _unavailable_until
        _unavailable_until = now + JUBEI_COOLDOWN_SECONDS
    if first_time:
        text = re.sub(r"\s+", " ", str(reason or "请求失败")).strip()[:160]
        print(f"⚠️ Jubei 辅助搜索不可用（需日本节点），已回退原搜索：{text}")


async def _wait_request_turn() -> bool:
    global _next_request_at
    with _state_lock:
        now = time.monotonic()
        if now < _unavailable_until:
            return False
        scheduled_at = max(now, _next_request_at)
        _next_request_at = scheduled_at + JUBEI_REQUEST_INTERVAL_SECONDS
    while True:
        remaining = scheduled_at - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 0.25))
        if not is_jubei_available():
            return False
    return is_jubei_available()


def parse_jubei_search_result(html_content: str) -> tuple[Optional[int], list[JubeiSearchItem]]:
    """解析搜索结果页；返回 (结果数, 候选列表)。"""
    text = str(html_content or "")
    count_match = re.search(r"検索結果 …\s*([\d,]+)件", text)
    count = int(count_match.group(1).replace(",", "")) if count_match else None
    items: list[JubeiSearchItem] = []
    for block in re.findall(r'<div class="item-row14">.*?</div><!-- \.item-row14 -->', text, re.S):
        asin_match = re.search(r'href="https://jubei\.jp/dt/([^/"]+)/"', block)
        title_match = re.search(r'<h3><a class="title"[^>]*>([^<]*)</a></h3>', block)
        if not asin_match or not title_match:
            continue
        title = unescape(title_match.group(1)).strip()
        rest = block[title_match.end():]
        media_match = re.search(r"</h3>\s*([^<\n]*?)(?=\s*出演:|\s*\(|$)", block)
        actor_match = re.search(r"出演:\s*([^<]+?)(?=\s*\(|$)", rest)
        date_match = re.search(r"\((\d{4}-\d{2}-\d{2})\)", rest)
        items.append(
            JubeiSearchItem(
                asin=asin_match.group(1).strip().upper(),
                title=title,
                media=unescape(media_match.group(1)).strip() if media_match else "",
                actors=unescape(actor_match.group(1)).strip() if actor_match else "",
                release=date_match.group(1) if date_match else "",
            )
        )
    return count, items


async def search_jubei(keyword: str, *, client=None) -> Optional[list[JubeiSearchItem]]:
    """按关键词查询 jubei。

    返回 ``None`` 表示不可用/失败（调用方应回退），`[]` 表示明确 0 结果。
    """
    keyword = re.sub(r"\s+", " ", keyword or "").strip()
    if not keyword or not is_jubei_available():
        return None
    if not await _wait_request_turn():
        return None

    params = {
        "ci": 5, "b": 0, "k": keyword, "t": "", "a": "", "art": "", "act": "",
        "br": "", "min": "", "max": "", "per": "", "si": 5, "stnew": "", "p": 1,
    }
    url = f"{JUBEI_SEARCH_RESULT_URL}?{urllib.parse.urlencode(params)}"
    async def _fetch(active_client) -> str:
        return await active_client.get_text(
            url,
            headers={"Accept-Language": "ja,en;q=0.8,zh-CN;q=0.6"},
            timeout=JUBEI_TIMEOUT_SECONDS,
            retry_count=1,
        )

    try:
        if client is None:
            async with AsyncHttpClient() as own_client:
                html = await _fetch(own_client)
        else:
            html = await _fetch(client)
    except Exception as exc:  # noqa: BLE001
        _mark_jubei_unavailable(f"{type(exc).__name__}: {exc}")
        return None

    if "検索結果" not in html and "item-row14" not in html:
        _mark_jubei_unavailable("返回页面异常或被拦截")
        return None
    _, items = parse_jubei_search_result(html)
    return items


def longest_jubei_segment(keyword: str) -> str:
    """从标题中取最长有效片段，绕开遮罩符号导致的整句检索失败。"""
    keyword = re.sub(r"\s+", " ", keyword or "").strip()
    segments = [
        seg for seg in re.split(r"[\s!！?？●○◯〇◎◉◆◇■□△▲▽▼※＊*…\.・、。,，]+", keyword)
        if len(seg) >= 5
    ]
    if not segments:
        return ""
    longest = max(segments, key=len).strip()
    return "" if longest == keyword else longest


def amazon_image_candidates(asin: str) -> list[str]:
    """ASIN → Amazon 高清封面候选（仍由下载侧校验有效性）。"""
    value = str(asin or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}", value):
        return []
    return [
        f"https://m.media-amazon.com/images/P/{value}.01.LZZZZZZZ.jpg",
        f"https://images-na.ssl-images-amazon.com/images/P/{value}.01.L.jpg",
    ]
