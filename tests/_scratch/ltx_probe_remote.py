# -*- coding: utf-8 -*-
"""只读诊断：经服务器出口查看 LTX 站点首页结构与 /api/items 元数据字段。

不写业务库、不改凭证、不打印任何 cookie 值。
"""
import json
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"E:\MDCX-Server"
os.environ.setdefault("MCDX_CODE_ROOT", CODE)
os.environ.setdefault("MCDX_DATA_ROOT", os.path.join(CODE, "data"))
os.chdir(CODE)
sys.path.insert(0, CODE)

import requests  # noqa: E402

from app.services import ltx_archive  # noqa: E402
from app.services.ltx_remote import LtxClient, ORIGIN, ITEMS_PATH  # noqa: E402
from app.services.proxy_manager import get_effective_proxy_url  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
out: dict = {}

cookie = ltx_archive.credential_value()[0]
out["cookie_present"] = bool(cookie)
proxy = get_effective_proxy_url(url=ORIGIN + ITEMS_PATH)
out["proxy_present"] = bool(proxy)

# ---------- 1. 首页 HTML（看前端是否改版） ----------
s = requests.Session()
s.trust_env = False
try:
    r = s.get(
        ORIGIN + "/",
        headers={"User-Agent": UA, "Accept": "text/html,*/*",
                 "Cookie": cookie or "", "Referer": ORIGIN + "/"},
        proxies={"http": proxy, "https": proxy} if proxy else None,
        timeout=30, verify=False,
    )
    out["home_status"] = r.status_code
    out["home_ct"] = (r.headers.get("content-type") or "")[:80]
    out["home_len"] = len(r.text)
    out["home_title"] = (re.findall(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I) or [""])[0].strip()
    out["scripts"] = re.findall(r'<script[^>]+src=["\']([^"\']+)', r.text)
    out["styles"] = re.findall(r'<link[^>]+href=["\']([^"\']+\.css[^"\']*)', r.text)
    # 首屏可见文案（去标签/script/style）
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", r.text, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    out["home_visible_text"] = txt[:6000]
    out["home_head"] = r.text[:2500]
except Exception as e:  # noqa: BLE001
    out["home_error"] = "%s: %s" % (type(e).__name__, str(e)[:200])

# ---------- 2. /api/items 首包（看数据字段是否新增） ----------
c = LtxClient(cookie, proxy, timeout=60)
try:
    meta = c._get_json(ITEMS_PATH)
    out["meta_keys"] = sorted(meta.keys()) if isinstance(meta, dict) else type(meta).__name__
    out["total"] = meta.get("total")
    out["updated_at"] = meta.get("updated_at")
    items = meta.get("items") or []
    out["first_page_count"] = len(items)
    if items:
        keys = set()
        for it in items[:30]:
            if isinstance(it, dict):
                keys.update(it.keys())
        out["item_keys"] = sorted(keys)
        sample = items[0] if isinstance(items[0], dict) else {}
        out["item_sample"] = {k: str(v)[:400] for k, v in sample.items()}
    for k in ("avatars", "actors", "genres", "stats", "meta", "filters", "categories",
              "tags", "magnets", "versions"):
        if k in meta:
            v = meta[k]
            out["meta_" + k] = {
                "type": type(v).__name__,
                "len": len(v) if hasattr(v, "__len__") else None,
                "sample": (dict(list(v.items())[:8]) if isinstance(v, dict)
                           else (v[:12] if isinstance(v, list) else str(v)[:300])),
            }
except Exception as e:  # noqa: BLE001
    out["api_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
finally:
    c.close()

# ---------- 3. 尝试探测站点公开端点（只读 GET，看是否有新增接口） ----------
probes = ["/api/export", "/api/stats", "/api/health", "/api/config", "/api/version",
          "/api/categories", "/robots.txt", "/sitemap.xml"]
s2 = requests.Session()
s2.trust_env = False
presults = {}
for p in probes:
    try:
        rr = s2.get(ORIGIN + p, headers={"User-Agent": UA, "Cookie": cookie or "",
                                         "Origin": ORIGIN, "Referer": ORIGIN + "/"},
                    proxies={"http": proxy, "https": proxy} if proxy else None,
                    timeout=12, verify=False)
        presults[p] = {"status": rr.status_code, "ct": (rr.headers.get("content-type") or "")[:60],
                       "body": rr.text[:400]}
    except Exception as e:  # noqa: BLE001
        presults[p] = {"error": "%s: %s" % (type(e).__name__, str(e)[:120])}
out["probes"] = presults

with open(os.path.join(CODE, "_ltx_probe_out.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("PROBE DONE -> _ltx_probe_out.json, keys:", sorted(out.keys()))
