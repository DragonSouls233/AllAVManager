# -*- coding: utf-8 -*-
"""单次握手探测站点公开片单结构（只读，不写业务库）。失败即停，不重试。"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"E:\MDCX-Server"
os.environ.setdefault("MCDX_CODE_ROOT", CODE)
os.environ.setdefault("MCDX_DATA_ROOT", os.path.join(CODE, "data"))
os.chdir(CODE)
sys.path.insert(0, CODE)

from app.services import ltx_archive  # noqa: E402
from app.services.ltx_remote import LtxClient, ORIGIN  # noqa: E402
from app.services.proxy_manager import get_effective_proxy_url  # noqa: E402

out: dict = {}
cookie = ltx_archive.credential_value()[0]
proxy = get_effective_proxy_url(url=ORIGIN)
c = LtxClient(cookie, proxy, timeout=60)
try:
    d = c._get_json("/api/lists", {"scope": "public", "offset": 0, "limit": 10})
    out["list_keys"] = sorted(d.keys()) if isinstance(d, dict) else type(d).__name__
    out["total"] = d.get("total")
    out["has_more"] = d.get("hasMore")
    arr = d.get("items") or []
    out["count"] = len(arr)
    if arr:
        out["item_keys"] = sorted(arr[0].keys())
        out["sample"] = {k: str(v)[:400] for k, v in arr[0].items()}
        lid = arr[0].get("id")
        if lid:
            det = c._get_json("/api/lists/" + str(lid))
            out["detail_keys"] = sorted(det.keys()) if isinstance(det, dict) else type(det).__name__
            out["detail_sample"] = {k: str(v)[:400] for k, v in det.items() if k != "items"}
            di = det.get("items") or []
            out["detail_items_count"] = len(di)
            if di:
                out["detail_item_keys"] = sorted(di[0].keys()) if isinstance(di[0], dict) else []
                out["detail_item_sample"] = {k: str(v)[:300] for k, v in di[0].items()} if isinstance(di[0], dict) else str(di[0])[:300]
except Exception as e:  # noqa: BLE001
    out["error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
finally:
    c.close()

with open(os.path.join(CODE, "_ltx_lists_probe_out.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print("LISTS PROBE DONE keys:", sorted(out.keys()))
