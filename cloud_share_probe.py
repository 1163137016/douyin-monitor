#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端分享页 H5 探针：Playwright 打开 iesdouyin 分享页，抓 /web/api/v2/aweme/post/ 响应。"""
import json
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).parent
UA = ("Mozilla/5.0 (Linux; Android 12; Pixel 5) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")


def ensure_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
            return True
        except ImportError:
            return False


def parse_cookie(raw):
    out = {}
    for p in (raw or "").split(";"):
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def fetch_share_posts(sec_uid, cookie_raw, wait_ms=7000):
    if not ensure_playwright():
        return [], {"error": "playwright_unavailable"}
    from playwright.sync_api import sync_playwright
    cookie = parse_cookie(cookie_raw)
    captured = []
    debug = []
    with sync_playwright() as p:
        browser = None
        for kw in ({"channel": "chrome", "headless": True},
                   {"headless": True, "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"]}):
            try:
                browser = p.chromium.launch(**kw)
                break
            except Exception as e:
                print("[share] launch fallback", type(e).__name__, str(e)[:80], flush=True)
        if browser is None:
            return [], {"error": "browser_launch_failed"}
        ctx = browser.new_context(
            viewport={"width": 412, "height": 915}, device_scale_factor=2,
            is_mobile=True, has_touch=True, locale="zh-CN", user_agent=UA)
        try:
            if cookie:
                ctx.add_cookies([{"name": k, "value": v, "domain": ".douyin.com", "path": "/"}
                                 for k, v in cookie.items()])
            page = ctx.new_page()

            def on_response(resp):
                u = resp.url
                path = urllib.parse.urlparse(u).path
                if "/web/api/v2/aweme/post/" in path:
                    try:
                        j = resp.json()
                        captured.append(j)
                        debug.append((resp.status, len(j.get("aweme_list") or []),
                                      j.get("status_code")))
                    except Exception as e:
                        debug.append((resp.status, "json_err", str(e)[:40]))
                elif "aweme" in path and len(debug) < 25:
                    debug.append((resp.status, path[:80], resp.headers.get("content-length", "?")))

            page.on("response", on_response)
            try:
                page.goto("https://www.iesdouyin.com/share/user/" + sec_uid,
                          wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                print("[share] goto", type(e).__name__, str(e)[:100], flush=True)
            page.wait_for_timeout(wait_ms)
            try:
                page.evaluate("window.scrollBy(0, 1200)")
            except Exception:
                pass
            page.wait_for_timeout(2000)
            title = page.title()
            body = page.inner_text("body")[:160].replace("\n", " ") if page.locator("body").count() else ""
        finally:
            ctx.close()
            browser.close()
    out, seen = [], set()
    for j in captured:
        for a in (j.get("aweme_list") or []):
            aid = str(a.get("aweme_id") or "")
            if aid and aid not in seen:
                seen.add(aid)
                out.append(a)
    return out, {"title": title[:80], "body": body, "cookie_keys": len(cookie),
                 "responses": debug}


def probe():
    cfg = json.loads((ROOT / "share_probe.json").read_text("utf-8"))
    for item in cfg.get("accounts", []):
        sec = item["sec"]
        target = str(item.get("target") or "")
        rows, info = fetch_share_posts(sec, os.environ.get("DOUYIN_COOKIE", ""),
                                       wait_ms=cfg.get("wait_ms", 7000))
        hit = any(str(r.get("aweme_id")) == target for r in rows)
        print("[SHARE_PROBE]", item.get("nick", ""), "rows", len(rows),
              "TARGET_HIT", hit, "info", info, flush=True)
        for r in rows[:8]:
            print("   ", r.get("aweme_id"), (r.get("desc") or "")[:60].replace("\n", " "), flush=True)


if __name__ == "__main__":
    probe()
