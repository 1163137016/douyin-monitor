#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端分享页 H5 全账号作品巡检（Playwright + 登录态 Cookie）。

抖音正常版 /aweme/v1/web/aweme/post/ 自 12-25 起被服务端降级为「非完整结果集」，
最新作品缺失；分享页 H5 的 /web/api/v2/aweme/post/ 由页面自身签名，
在 GitHub Actions 出口实测可拿到最新作品（含 12-30 猛牛妹妹、12-29 那个嘉欣）。
本模块只产出与现有 homepage_snapshot.json 同结构的快照，NAS 侧零改动。
"""
import base64
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
UA = ("Mozilla/5.0 (Linux; Android 12; Pixel 5) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")
API_PATH = "/web/api/v2/aweme/post/"


def _aid_pub(aid):
    """aweme_id 高 32 位为秒级 Unix 时间戳；按 UTC+8 还原北京时间。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.gmtime((int(aid) >> 32) + 8 * 3600))
    except Exception:
        return ""


def _parse_cookie(raw):
    out = {}
    for p in (raw or "").split(";"):
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _ensure_playwright():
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


def _launch(p):
    for kw in ({"channel": "chrome", "headless": True},
               {"headless": True, "args": ["--no-sandbox", "--disable-blink-features=AutomationControlled"]}):
        try:
            return p.chromium.launch(**kw)
        except Exception as e:
            print("[share_homepage] launch fallback", type(e).__name__, str(e)[:80], flush=True)
    return None


def fetch_account(page, sec, nick, wait_ms=7000):
    """打开单个分享页，返回该账号的 rows 与状态。"""
    captured = []
    holder = {"page_sec": sec}

    def on_response(resp):
        u = resp.url
        path = urllib.parse.urlparse(u).path
        if API_PATH in path and holder["page_sec"] == sec:
            try:
                j = resp.json()
                captured.append(j)
            except Exception:
                pass

    page.on("response", on_response)
    try:
        page.goto("https://www.iesdouyin.com/share/user/" + sec,
                  wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        print(f"  [share_homepage] goto {nick or sec[:10]} {type(e).__name__}", flush=True)
    page.wait_for_timeout(wait_ms)
    if not captured:
        try:
            page.evaluate("window.scrollBy(0, 1200)")
        except Exception:
            pass
        page.wait_for_timeout(2500)
    page.remove_listener("response", on_response)

    out, seen = [], set()
    for j in captured:
        for a in (j.get("aweme_list") or []):
            aid = str(a.get("aweme_id") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "aid": aid,
                "sec": sec,
                "nick": (nick or "").strip(),
                "pub": _aid_pub(aid),
                "desc": (a.get("desc") or "").strip(),
            })
    return out


def save_snapshot(rows, source="cloud_share_h5"):
    """与 monitor_run._save_homepage_snapshot 同结构写回仓库。"""
    tok = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not tok or not repo:
        print("==> [分享页快照] 缺少 GITHUB_TOKEN/REPO, 跳过", flush=True)
        return False
    url = f"https://api.github.com/repos/{repo}/contents/homepage_snapshot.json"
    obj = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "accounts": len({r.get("sec") for r in rows if r.get("sec")}),
        "rows": rows,
    }
    content = base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")
    for attempt in range(3):
        try:
            cur = {}
            try:
                req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok,
                                                           "Accept": "application/vnd.github+json",
                                                           "User-Agent": "douyin-share-snapshot"})
                with urllib.request.urlopen(req, timeout=25) as x:
                    cur = json.loads(x.read().decode("utf-8") or "{}")
            except Exception:
                pass
            payload = {"message": "chore: update cloud homepage snapshot (share H5)",
                       "content": content}
            if cur.get("sha"):
                payload["sha"] = cur["sha"]
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                         method="PUT",
                                         headers={"Authorization": "Bearer " + tok,
                                                  "Accept": "application/vnd.github+json",
                                                  "Content-Type": "application/json",
                                                  "User-Agent": "douyin-share-snapshot"})
            with urllib.request.urlopen(req, timeout=30) as x:
                x.read()
            print(f"==> [分享页快照] 已写入 {len(rows)} 条 / {obj['accounts']} 账号", flush=True)
            return True
        except Exception as e:
            print(f"!! [分享页快照] 写入重试 {attempt + 1}: {str(e)[:120]}", flush=True)
            time.sleep(2)
    return False


def run(accounts, cookie_raw="", wait_ms=7000):
    """返回是否成功产出快照。失败时由调用方回退旧的 aweme/post 快照。"""
    if not accounts or not _ensure_playwright():
        return False
    from playwright.sync_api import sync_playwright

    cookie = _parse_cookie(cookie_raw)
    rows, ok, failed = [], 0, []
    t0 = time.time()
    with sync_playwright() as p:
        browser = _launch(p)
        if browser is None:
            return False
        ctx = browser.new_context(
            viewport={"width": 412, "height": 915}, device_scale_factor=2,
            is_mobile=True, has_touch=True, locale="zh-CN", user_agent=UA)
        try:
            if cookie:
                ctx.add_cookies([{"name": k, "value": v, "domain": ".douyin.com", "path": "/"}
                                 for k, v in cookie.items()])
            page = ctx.new_page()
            for i, (sec, nick) in enumerate(accounts, 1):
                try:
                    got = fetch_account(page, sec, nick, wait_ms=wait_ms)
                except Exception as e:
                    got = []
                    failed.append((nick or sec[:10], type(e).__name__))
                if got:
                    ok += 1
                    rows.extend(got)
                else:
                    failed.append((nick or sec[:10], "empty"))
                if i % 10 == 0 or i == len(accounts):
                    print(f"==> [分享页巡检] {i}/{len(accounts)} 成功 {ok} "
                          f"累计作品 {len(rows)} 用时 {int(time.time() - t0)}s", flush=True)
        finally:
            ctx.close()
            browser.close()

    if failed:
        print(f"!! [分享页巡检] 失败 {len(failed)} 个: {failed[:10]}", flush=True)
    if ok < max(1, len(accounts) // 2):
        print("!! [分享页巡检] 覆盖率不足, 保留旧快照", flush=True)
        return False
    return save_snapshot(rows)


if __name__ == "__main__":
    import csv
    accs = []
    with open(ROOT / "accounts.csv", "r", encoding="utf-8-sig", newline="") as f:
        for r in csv.reader(f):
            if len(r) >= 2 and r[0].startswith("MS4wLjABAAA"):
                accs.append((r[0].strip(), r[1].strip()))
    print("SHARE_HOMEPAGE accounts", len(accs), flush=True)
    sys.exit(0 if run(accs, os.environ.get("DOUYIN_COOKIE", "")) else 1)
