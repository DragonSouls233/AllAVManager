# -*- coding: utf-8 -*-
"""用站点真实片单数据（从浏览器 DOM + JS bundle 逆向确认的字段名）验证落库解析。"""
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
tmp = tempfile.mkdtemp(prefix="ltx-lists-real-")
mgr.DATA_DIR = os.path.join(tmp, "data")
Path(mgr.DATA_DIR).mkdir(parents=True, exist_ok=True)

from app.services import ltx_archive  # noqa: E402
from app.services.ltx_remote import LtxClient  # noqa: E402

# 站点 JS bundle 确认的字段：id / name / items[].code / count / likes / version
# 用户提供的两个真实片单 URL，番号取自浏览器渲染 DOM（zumg4bcS=64部，vkvjpEVM=37部，取前若干）
L1_CODES = ["SSNI-326", "300MAAN-691", "BGN-040", "HMN-755", "JUR-351",
            "IPZZ-922", "SSNI-604", "ABP-598", "STAR-783", "SYBI-001",
            "SSIS-070", "SSIS-045", "AKDLD-349", "DASD-572"]
L2_CODES = ["DASS-092", "HMN-459", "DASS-492", "HMN-639", "MFYD-050",
            "MIAA-968", "MIAB-502"]

# 上游 fetch_lists 合并后的形状（摘要 + 详情 update）
REMOTE = [
    {"id": "zumg4bcS", "name": "结城结弦精选", "count": 64, "likes": 8,
     "version": 3, "items": [{"code": c} for c in L1_CODES]},
    {"id": "vkvjpEVM", "name": "美谷朱里合集", "count": 37, "likes": 5,
     "version": 2, "items": [{"code": c} for c in L2_CODES]},
]

print("=== 1. 字段解析（JS 确认的 id/name/items[].code）===")
for d in REMOTE:
    lid, name, desc, created = ltx_archive._remote_list_fields(d)
    codes = ltx_archive._remote_codes(d)
    print("  %s | %s | codes=%d" % (lid, name, len(codes)))
    assert lid and name and codes

print("=== 2. 落库 ===")
r = ltx_archive.upsert_remote_lists(REMOTE)
print("  ", r)
assert r["lists"] == 2 and r["items"] == 21, r

print("=== 3. 回读（按实际落库数，非站点 count）===")
rows = ltx_archive.list_playlists("remote")
for row in rows:
    print("  %s: %s -> %d 部" % (row["remote_id"], row["name"], row["item_count"]))
assert sorted(x["item_count"] for x in rows) == [7, 14]

print("=== 4. 详情页 code 列表 ===")
by_id = {r["remote_id"]: r for r in rows}
det1 = ltx_archive.playlist_items(by_id["zumg4bcS"]["id"])
codes1 = [i["code"] for i in det1["items"]]
det2 = ltx_archive.playlist_items(by_id["vkvjpEVM"]["id"])
codes2 = [i["code"] for i in det2["items"]]
print("  zumg4bcS:", codes1[:6], "...")
print("  vkvjpEVM:", codes2[:6], "...")
assert set(codes1) == set(L1_CODES) and set(codes2) == set(L2_CODES)

print("=== 5. 幂等重跑（快照覆盖不重复）===")
r2 = ltx_archive.upsert_remote_lists(REMOTE)
rows2 = ltx_archive.list_playlists("remote")
assert len(rows2) == 2 and all(x["item_count"] in (7, 14) for x in rows2)
print("  OK", r2)

print("\nALL OK — 真实片单字段结构 + 番号能被本项目正确解析落库")
