# -*- coding: utf-8 -*-
"""本机全局代理下探测站点片单 API 真实结构 + 验证本地解析（临时库，不碰业务库）。"""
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

PROXY = "http://127.0.0.1:10808"
CRED = r"G:\MDCX\tests\_scratch\_ltx_cred_tmp.txt"
OUT = r"G:\MDCX\tests\_scratch\ltx_lists_probe_local_out.json"

cookie = open(CRED, encoding="utf-8").read().strip()

from app.services.ltx_remote import LtxClient  # noqa: E402

out: dict = {"proxy": PROXY}
client = LtxClient(cookie, PROXY, timeout=60)
merged: list[dict] = []
try:
    d = client._get_json("/api/lists", {"scope": "public", "offset": 0, "limit": 10})
    out["resp_keys"] = sorted(d.keys()) if isinstance(d, dict) else type(d).__name__
    out["total"] = d.get("total") if isinstance(d, dict) else None
    out["has_more"] = d.get("hasMore") if isinstance(d, dict) else None
    arr = (d.get("items") or d.get("lists") or []) if isinstance(d, dict) else []
    out["count"] = len(arr)
    out["summaries"] = []
    for s in arr[:5]:
        if not isinstance(s, dict):
            continue
        rec: dict = {"keys": sorted(s.keys()),
                     "sample": {k: str(v)[:300] for k, v in s.items()}}
        m = dict(s)
        lid = s.get("id") or s.get("listId") or s.get("list_id") or s.get("slug")
        if lid:
            try:
                det = client._get_json("/api/lists/" + str(lid))
                if isinstance(det, dict):
                    m.update(det)
                    rec["detail_keys"] = sorted(det.keys())
                    rec["detail_sample"] = {k: str(v)[:300] for k, v in det.items() if k != "items"}
                    di = det.get("items") or det.get("codes") or []
                    rec["detail_items_count"] = len(di)
                    if di:
                        rec["detail_item_keys"] = sorted(di[0].keys()) if isinstance(di[0], dict) else []
                        rec["detail_item_sample"] = (
                            {k: str(v)[:300] for k, v in di[0].items()}
                            if isinstance(di[0], dict) else str(di[0])[:300]
                        )
            except Exception as e:  # noqa: BLE001
                rec["detail_error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        out["summaries"].append(rec)
        merged.append(m)
except Exception as e:  # noqa: BLE001
    out["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])
finally:
    client.close()

# 用真实结构验证我们的解析/落库（临时库）
if merged:
    import app.config.manager as mgr  # noqa: E402
    tmp = tempfile.mkdtemp(prefix="ltx-lists-live-")
    mgr.DATA_DIR = os.path.join(tmp, "data")
    Path(mgr.DATA_DIR).mkdir(parents=True, exist_ok=True)
    from app.services import ltx_archive  # noqa: E402
    try:
        out["upsert"] = ltx_archive.upsert_remote_lists(merged)
        out["stored"] = [
            {"name": r["name"], "remote_id": r["remote_id"], "count": r["item_count"]}
            for r in ltx_archive.list_playlists("remote")[:5]
        ]
        first = ltx_archive.list_playlists("remote")
        if first:
            det = ltx_archive.playlist_items(first[0]["id"])
            out["stored_detail"] = {
                "name": det["name"], "count": len(det["items"]),
                "codes": [i["code"] for i in det["items"][:6]],
            }
    except Exception as e:  # noqa: BLE001
        out["upsert_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("PROBE DONE keys:", sorted(out.keys()))
print("error:", out.get("error"), "upsert:", out.get("upsert"))
