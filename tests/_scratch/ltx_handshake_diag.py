# -*- coding: utf-8 -*-
"""单次握手诊断：对比本机代理 / 直连的原始响应（不重试，不写业务库）。"""
import os
import sys
import warnings
warnings.filterwarnings("ignore")

sys.stdout.reconfigure(encoding="utf-8")
CODE = r"G:\MDCX\MDCX-Server"
sys.path.insert(0, CODE)
os.chdir(CODE)

import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from app.services.ltx_remote import ORIGIN, SESSION_PATH, UA, VERSION_TAG, _b64u_enc

cookie = open(r"G:\MDCX\tests\_scratch\_ltx_cred_tmp.txt", encoding="utf-8").read().strip()
jar_cookies = {}
for part in cookie.split(";"):
    if "=" in part:
        k, v = part.split("=", 1)
        jar_cookies[k.strip()] = v.strip()

print("COOKIE KEYS:", sorted(jar_cookies.keys()), "ORIGIN:", ORIGIN, "PATH:", SESSION_PATH)

priv = ec.generate_private_key(ec.SECP256R1())
pub = priv.public_key().public_bytes(
    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
)
payload = {"v": 1, "publicKey": _b64u_enc(pub)}
headers = {
    "Accept": "application/json, */*",
    "Origin": ORIGIN,
    "Referer": ORIGIN + "/",
    "User-Agent": UA,
    "Content-Type": "application/json",
}
for label, proxies in [("PROXY", {"http": "http://127.0.0.1:10808",
                                  "https": "http://127.0.0.1:10808"}),
                       ("DIRECT", None)]:
    s = requests.Session()
    s.trust_env = False
    for k, v in jar_cookies.items():
        s.cookies.set(k, v, domain="ltxlib.dpdns.org", path="/")
    try:
        r = s.post(ORIGIN + SESSION_PATH, json=payload, headers=headers,
                   timeout=20, verify=False, proxies=proxies)
        print("\n=== %s ===" % label)
        print("STATUS:", r.status_code)
        print("HEADERS:", {k: v[:120] for k, v in r.headers.items()
                           if k.lower() in ("content-type", "server", "cf-ray", "retry-after",
                                            "set-cookie", "x-frame-options")})
        print("BODY:", r.text[:1200])
    except Exception as e:  # noqa: BLE001
        print("\n=== %s === ERR %s: %s" % (label, type(e).__name__, str(e)[:300]))
    finally:
        s.close()
