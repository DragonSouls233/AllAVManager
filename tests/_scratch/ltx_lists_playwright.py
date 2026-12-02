# -*- coding: utf-8 -*-
"""用 Playwright + 系统 Edge（走本机全局代理）在页面上下文调片单 API，导出真实 JSON。"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
OUT = r"G:\MDCX\tests\_scratch\ltx_lists_playwright_out.json"
PROXY = "http://127.0.0.1:10808"
USER_DATA = r"G:\MDCX\tests\_scratch\_edge_ltx_profile"

from playwright.sync_api import sync_playwright  # noqa: E402

result: dict = {"via": "playwright-msedge-page-context"}
with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(
        USER_DATA, channel="msedge", headless=False,
        proxy={"server": PROXY},
        args=["--disable-blink-features=AutomationControlled"],
    )
    # 种入服务器上的有效凭证（ltx_pass/ltx_c）
    cred = open(r"G:\MDCX\tests\_scratch\_ltx_cred_tmp.txt", encoding="utf-8").read().strip()
    cookies = []
    for part in cred.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            cookies.append({"name": k.strip(), "value": v.strip(),
                            "domain": "ltxlib.dpdns.org", "path": "/"})
    ctx.add_cookies(cookies)
    result["seeded"] = [c["name"] for c in cookies]
    page = ctx.new_page()
    try:
        page.goto("https://ltxlib.dpdns.org/", wait_until="domcontentloaded", timeout=60000)
        # 等页面 JS 建立加密会话（会话握手 + 首包），最多 20s
        page.wait_for_timeout(8000)
        result["title"] = page.title()
        result["cookies_after"] = [c["name"] for c in ctx.cookies()]
        # 用页面自己的 fetch 调 API（同源、带浏览器指纹与会话）
        js = """async () => {
          const out = {};
          try {
            const r = await fetch('/api/lists?scope=public&offset=0&limit=10', {credentials:'include'});
            out.status = r.status;
            const d = await r.json();
            out.keys = Object.keys(d); out.total = d.total; out.hasMore = d.hasMore;
            const arr = d.items || d.lists || [];
            out.count = arr.length;
            out.summaries = [];
            for (const s of arr.slice(0,5)) {
              const rec = {keys: Object.keys(s), sample: {}};
              for (const [k,v] of Object.entries(s)) rec.sample[k] = String(v).slice(0,300);
              const lid = s.id || s.listId || s.list_id || s.slug;
              if (lid) {
                try {
                  const rr = await fetch('/api/lists/' + encodeURIComponent(lid), {credentials:'include'});
                  rec.detail_status = rr.status;
                  const det = await rr.json();
                  rec.detail_keys = Object.keys(det);
                  const di = det.items || det.codes || [];
                  rec.detail_items_count = Array.isArray(di) ? di.length : null;
                  if (Array.isArray(di) && di.length) {
                    rec.detail_item_keys = typeof di[0] === 'object' ? Object.keys(di[0]) : [];
                    rec.detail_item_sample = typeof di[0] === 'object'
                      ? Object.fromEntries(Object.entries(di[0]).map(([k,v])=>[k,String(v).slice(0,300)]))
                      : String(di[0]).slice(0,300);
                  }
                  rec.detail_sample = Object.fromEntries(Object.entries(det).filter(([k])=>k!=='items').map(([k,v])=>[k,String(v).slice(0,300)]));
                } catch (e) { rec.detail_error = String(e); }
              }
              out.summaries.push(rec);
            }
          } catch (e) { out.error = String(e); }
          return out;
        }"""
        result["api"] = page.evaluate(js)
    except Exception as e:  # noqa: BLE001
        result["page_error"] = "%s: %s" % (type(e).__name__, str(e)[:400])
    finally:
        ctx.close()

with open(OUT, "w", encoding="utf-8") as f:
    json.dump(result, f, ensure_ascii=False, indent=2)
print("DONE title=", result.get("title"), "api=", str(result.get("api"))[:300])
