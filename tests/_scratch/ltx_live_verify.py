# -*- coding: utf-8 -*-
"""真机只读验证：用服务器真实 cookie+代理拉首包，写临时库验证新字段映射。

不碰业务库、不重启服务、不打印凭证值。
"""
import json
import os
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"E:\MDCX-Server"
os.environ.setdefault("MCDX_CODE_ROOT", CODE)
os.environ.setdefault("MCDX_DATA_ROOT", os.path.join(CODE, "data"))
os.chdir(CODE)
sys.path.insert(0, CODE)

import app.config.manager as mgr  # noqa: E402

tmp = tempfile.mkdtemp(prefix="ltx-live-")
mgr.DATA_DIR = os.path.join(tmp, "data")
os.makedirs(mgr.DATA_DIR, exist_ok=True)

from app.services import ltx_archive  # noqa: E402
from app.services.ltx_remote import LtxClient, ORIGIN, ITEMS_PATH  # noqa: E402
from app.services.proxy_manager import get_effective_proxy_url  # noqa: E402

out: dict = {}
cookie = ltx_archive.credential_value()[0]
proxy = get_effective_proxy_url(url=ORIGIN + ITEMS_PATH)
client = LtxClient(cookie, proxy, timeout=60)
try:
    meta = client._get_json(ITEMS_PATH)
finally:
    client.close()

items = meta.get("items") or []
gmap = meta.get("genres") or {}
out["total"] = meta.get("total")
out["first_page"] = len(items)
out["genres_map_size"] = len(gmap)
out["genres_map_sample"] = dict(list(gmap.items())[:3])
sample = items[0] if items else {}
out["sample_code"] = sample.get("code")
out["sample_title_zh"] = sample.get("title_zh")
out["sample_title_ja"] = sample.get("title")
out["sample_resources"] = len(sample.get("resources") or [])
out["sample_genres"] = sample.get("genres")

n = ltx_archive.upsert_items(items, meta.get("updated_at"), gmap)
out["upserted"] = n
actor = (sample.get("actors") or ["(未知演员)"])[0]
res = ltx_archive.actor_items(actor)
it = next((x for x in res["items"] if x.get("code") == sample.get("code")), None)
out["found"] = bool(it)
if it:
    out["stored_title"] = it["title"]
    out["stored_title_ja"] = it["title_ja"]
    out["stored_genres_zh"] = it["genres"]
    out["stored_resources"] = it["resources"]
    out["stored_director"] = it["director"]
    out["stored_size"] = it["size"]
    out["stored_links"] = it["links"]
    out["checks"] = {
        "中文标题落 title": bool(it["title"]) and it["title"] == (sample.get("title_zh") or sample.get("title")),
        "日文原题落 title_ja": it["title_ja"] == (sample.get("title") or ""),
        "题材翻中文": len(it["genres"]) > 0 and all(isinstance(g, str) for g in it["genres"]),
        "多资源完整落库": len(it["resources"]) == len(sample.get("resources") or []),
        "links 仍为主链接": len(it["links"]) == 1,
    }
    out["all_ok"] = all(out["checks"].values())
else:
    out["all_ok"] = False

with open(os.path.join(CODE, "_ltx_live_verify_out.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("LIVE VERIFY DONE all_ok=%s upserted=%s" % (out.get("all_ok"), n))
