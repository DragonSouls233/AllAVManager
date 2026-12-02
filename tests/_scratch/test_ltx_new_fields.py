# -*- coding: utf-8 -*-
"""离线验证 LTX 改版字段落库（临时库，不碰真实数据）。"""
import json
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

tmp = tempfile.mkdtemp(prefix="ltx-newfields-")
mgr.DATA_DIR = os.path.join(tmp, "data")
Path(mgr.DATA_DIR).mkdir(parents=True, exist_ok=True)

from app.services import ltx_archive  # noqa: E402

ED2K = ("ed2k://|file|www.98T.la@IPX-811_LTX_restored.mp4|5410066009|"
        "6B7ADFE58CF3492F4316A8F5BE53F1D6|/")
ITEM = {
    "code": "IPX-811",
    "title": "-媚薬で翌朝まで覚醒絶頂- キメセク相部屋NTR姦",  # 日文原题
    "title_zh": "嗑药做爱住同房NTR姦 田中柠檬",
    "actors": ["田中レモン"],
    "date": "2022-02-08",
    "maker": "IDEA POCKET",
    "cover": "https://c0.jdbstatic.com/covers/qd/QD3n9.jpg",
    "score": "5",
    "director": "前田文豪",
    "genres": ["c7=11", "c5=18", "c4=17"],
    "subtitle": "https://www.subtitlecat.com/subs/825/IPX-811.srt",
    "url": "https://javdb.com/v/QD3n9",
    "rawScore": "4.71",
    "votes": "13515",
    "comments": "8",
    "size": "5410066009",
    "added_at": "1796052464736",
    "link": ED2K,
    "links": [ED2K],
    "linkType": "ed2k",
    "resources": [
        {"link": ED2K, "type": "ed2k", "size": 5410066009, "added_at": 1792432920000},
        {"link": "magnet:?xt=urn:btih:4e4da28e944936ffe17846907532c4f4bdc256e2",
         "type": "magnet", "size": 5333970192, "added_at": 1794532980174},
    ],
}
GMAP = {
    "c7=11": ["戏剧", "Drama", "ドラマ"],
    "c5=18": ["中出", "Creampie", "中出し"],
    "c4=17": ["巨乳", "Big Tits", "巨乳"],
}

n = ltx_archive.upsert_items([ITEM], 1796192986392, GMAP)
assert n == 1, n
res = ltx_archive.actor_items("田中レモン")
it = next((x for x in res["items"] if x["code"] == "IPX-811"), None)
assert it, "未查到入库条目"

checks = {
    "title=中文": it["title"] == ITEM["title_zh"],
    "title_ja=日文原题": it["title_ja"] == ITEM["title"],
    "genres 翻中文": it["genres"] == ["戏剧", "中出", "巨乳"],
    "resources 完整": len(it["resources"]) == 2 and it["resources"][1]["type"] == "magnet",
    "links 仅主链接": it["links"] == [ED2K],
    "director": it["director"] == "前田文豪",
    "size": it["size"] == 5410066009,
    "javdb_url": it["javdb_url"] == "https://javdb.com/v/QD3n9",
    "comments": it["comments"] == 8,
}
for k, ok in checks.items():
    print(("PASS " if ok else "FAIL ") + k)
assert all(checks.values()), "有校验未通过"

# 再跑一次 upsert（模拟每日增量），确认不重复、旧值被覆盖
ITEM2 = dict(ITEM, title_zh="嗑药NTR（改）", genres=["c5=18"])
ltx_archive.upsert_items([ITEM2], 1796192986393, GMAP)
res2 = ltx_archive.actor_items("田中レモン")
assert len(res2["items"]) == 1, "upsert 产生了重复行"
assert res2["items"][0]["title"] == "嗑药NTR（改）"
print("PASS 增量 upsert 不重复且覆盖旧值")
print("ALL OK, tmp db:", ltx_archive.db_path())
