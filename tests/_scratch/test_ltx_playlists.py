# -*- coding: utf-8 -*-
"""离线验证片单 CRUD + 站点片单容错解析（临时库，不碰真实数据）。"""
import os
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"G:\MDCX\MDCX-Server"
os.environ.setdefault("MDCX_DATA_DIR", os.path.join(CODE, "data"))
os.chdir(CODE)
sys.path.insert(0, CODE)

import app.config.manager as mgr  # noqa: E402

tmp = tempfile.mkdtemp(prefix="ltx-playlists-")
mgr.DATA_DIR = os.path.join(tmp, "data")
Path(mgr.DATA_DIR).mkdir(parents=True, exist_ok=True)

from app.services import ltx_archive  # noqa: E402

# 站点真实数据未拿到（WAF），用 3 种字段名变体验证容错
REMOTE = [
    {"id": "u_20681815d", "name": "結城結弦和他的女郎们", "count": 97,
     "createdAt": "2026-11-16 18:35", "items": [{"code": "IPX-811"}, "SSNI-497"]},
    {"listId": "f1d4261713d", "title": "漫画改编H漫", "itemCount": 2,
     "created_at": "2026-11-19", "codes": ["MIDE-906", "ABW-087"]},
    {"description": "缺 id，应跳过", "items": []},
]

r = ltx_archive.upsert_remote_lists(REMOTE)
print("UPSERT:", r)
assert r == {"lists": 2, "items": 4, "skipped": 1}, r

remote = ltx_archive.list_playlists("remote")
print("REMOTE LISTS:", [(p["name"], p["item_count"], p["source"]) for p in remote])
assert len(remote) == 2
assert all(p["source"] == "remote" for p in remote)
assert sum(p["item_count"] for p in remote) == 4

target = next(p for p in remote if p["name"] == "結城結弦和他的女郎们")
det = ltx_archive.playlist_items(target["id"])
print("DETAIL:", det["name"], [i["code"] for i in det["items"]])
assert len(det["items"]) == 2
assert {i["code"] for i in det["items"]} == {"IPX-811", "SSNI-497"}

# 幂等：再跑一次不应翻倍
r2 = ltx_archive.upsert_remote_lists(REMOTE)
assert len(ltx_archive.list_playlists("remote")) == 2
assert len(ltx_archive.playlist_items(target["id"])["items"]) == 2
print("PASS 幂等覆盖")

# 本地片单 CRUD
p = ltx_archive.create_playlist("我的清单", "测试")
ltx_archive.add_playlist_item(p["id"], "IPX-811")
assert [x["code"] for x in ltx_archive.playlist_items(p["id"])["items"]] == ["IPX-811"]
ltx_archive.remove_playlist_item(p["id"], "IPX-811")
assert ltx_archive.playlist_items(p["id"])["items"] == []
assert any(x["source"] == "local" for x in ltx_archive.list_playlists())
print("PASS 本地片单 CRUD")
print("ALL OK")
