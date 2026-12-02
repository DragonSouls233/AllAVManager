# -*- coding: utf-8 -*-
"""只抓 LTX 公开首页 HTML 到文件（GET / 不需要握手，不碰 API）。"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"E:\MDCX-Server"
os.chdir(CODE)
sys.path.insert(0, CODE)

import requests  # noqa: E402
from app.services.proxy_manager import get_effective_proxy_url  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
proxy = get_effective_proxy_url()
s = requests.Session()
s.trust_env = False
r = s.get("https://ltxlib.dpdns.org/", headers={"User-Agent": UA},
          proxies={"http": proxy, "https": proxy} if proxy else None,
          timeout=30, verify=False)
p = os.path.join(CODE, "_ltx_home_snapshot.html")
with open(p, "w", encoding="utf-8") as f:
    f.write(r.text)
print("HOME", r.status_code, len(r.text), "->", p)
