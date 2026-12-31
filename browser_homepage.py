#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端真浏览器主页巡检（Playwright + Actions 预装 Chrome）。

让抖音网页自己生成 a_bogus/msToken/设备指纹并发出 aweme/post 请求，
从 Network 响应中收集完整作品列表，绕过脚本签名被判「非完整结果集」的问题。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).parent


def parse_cookie(raw):
    out = {}
    for p in (raw or "").split(";"):
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def ensure_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except ImportError:
        pass
    print("[browser] installing playwright...", flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"], check=True)
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return True
    except ImportError:
        return False


def launch_browser(p):
    for kw in ({"channel": "chrome", "headless": True},
               {"headless": True, "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"]}):
        try:
            return p.chromium.launch(**kw)
        except Exception as e:
            print("[browser] launch fallback", kw.get("channel", "bundled"), type(e).__name__, str(e)[:100], flush=True)
    return None


def fetch_browser_posts(sec_uid, cookie_raw, scrolls=2, wait_ms=6000, verbose=True):
    """返回 (aweme_list, debug_info)。失败返回 ([], info)。"""
    if not ensure_playwright():
        return [], {"error": "playwright_unavailable"}
    from playwright.sync_api import sync_playwright

    cookie = parse_cookie(cookie_raw)
    captured = []
    debug_urls = []
    with sync_playwright() as p:
        browser = launch_browser(p)
        if browser is None:
            return [], {"error": "browser_launch_failed"}
        ctx = browser.new_context(
            viewport={"width": 1536, "height": 864},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
            locale="zh-CN",
        )
        try:
            if cookie:
                ctx.add_cookies([{"name": k, "value": v, "domain": ".douyin.com", "path": "/"}
                                 for k, v in cookie.items()])
            page = ctx.new_page()

            def on_response(resp):
                u = resp.url
                path = urllib.parse.urlparse(u).path
                if "aweme" in path or "api" in path or "post" in path:
                    if len(debug_urls) < 50:
                        debug_urls.append((resp.status, path,
                                           resp.headers.get("content-length", "?")))
                if "aweme/v1/web/aweme/post/" in u:
                    try:
                        j = resp.json()
                        captured.append(j)
                    except Exception:
                        pass

            page.on("response", on_response)
            try:
                page.goto(f"https://www.douyin.com/user/{sec_uid}",
                          wait_until="domcontentloaded", timeout=45000)
            except Exception as e:
                if verbose:
                    print("[browser] goto", type(e).__name__, str(e)[:100], flush=True)
            page.wait_for_timeout(wait_ms)
            for i in range(scrolls):
                try:
                    page.mouse.wheel(0, 2400)
                except Exception:
                    pass
                page.wait_for_timeout(2500)
            title = page.title()
            url = page.url
            try:
                body = page.inner_text("body")[:300].replace("\n", " ")
            except Exception:
                body = ""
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
    return out, {"responses": len(captured), "title": title[:80], "url": url[:120],
                 "cookie_keys": len(cookie), "body": body[:160], "urls": debug_urls}


def probe():
    cfg = json.loads((ROOT / "browser_probe.json").read_text("utf-8"))
    for item in cfg.get("accounts", []):
        sec = item["sec"]
        target = str(item.get("target") or "")
        rows, info = fetch_browser_posts(sec, os.environ.get("DOUYIN_COOKIE", ""),
                                         scrolls=cfg.get("scrolls", 2),
                                         wait_ms=cfg.get("wait_ms", 6000))
        pubs = sorted([time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime((r.get("create_time") or 0) + 8 * 3600))
                       for r in rows], reverse=True)
        hit = any(str(r.get("aweme_id")) == target for r in rows)
        print("[BROWSER_PROBE]", item.get("nick", ""), "info",
              {k: v for k, v in info.items() if k != "urls"},
              "rows", len(rows), "latest", pubs[:3], "TARGET_HIT", hit, flush=True)
        for st, path, clen in info.get("urls", []):
            print("   API", st, path, "len", clen, flush=True)
        for r in rows[:5]:
            print("   ", r.get("aweme_id"),
                  time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime((r.get("create_time") or 0) + 8 * 3600)),
                  (r.get("desc") or "")[:60].replace("\n", " "), flush=True)


if __name__ == "__main__":
    probe()
