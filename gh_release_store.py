#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Releases 存储后端（STORAGE_BACKEND=gh_release，默认）。

把作品媒体上传到**本仓库**的 GitHub Release 附件，返回永久公开直链，
画廊 <video>/<img> 可直接播放。GitHub 官方限制：
  - 单个附件 < 2 GiB
  - 单个 release 最多 1000 个附件
  - 但 release 总大小与下载带宽均无限制，且附件不计入仓库体积
新规则：每轮监测到新作品或 NAS 提出具体作品补抓需求时，只要本轮有真实新附件
上传，就立刻新建一个 release（works-N）并批量写入本轮全部媒体；单个 release
附件数达到上限时自动续开下一个。没有新附件的轮次不会创建空 release。

所需配置（均无需手动创建）：
  GITHUB_TOKEN       Actions 自动生成的令牌（需在 workflow 里显式注入 env）
  GITHUB_REPOSITORY  Actions 自动提供，形如 owner/repo
未配置时 enabled() 返回 False，调用方自动退回本地模式，不会报错。
"""
import os
import mimetypes
import re
import tempfile
import time
import urllib.parse
from pathlib import Path

import requests

API = "https://api.github.com"
UPLOAD_API = "https://uploads.github.com"

# 单个 release 的附件上限（GitHub 限制 1000，留安全余量）
MAX_ASSETS = 950
TAG_PREFIX = "works-"
# 单个附件大小上限 2GiB，留余量
MAX_FILE = int(1.9 * 1024 ** 3)

_TOKEN = ""
_REPO = ""

# 当前正在写入的 release
_cur_tag = ""
_cur_id = None
_cur_count = 0
_ready = False
_batch_created = False

# 附件名 -> 直链，用于上传前幂等复用（回灌时避免重复上传同名文件）
_asset_index = {}

# 上次重建附件索引的时间戳。422 撞名时若每个文件都去重列 6 个 release、
# 几千个附件，API 调用与耗时都会爆掉（实测一轮能被打满 45 分钟预算），
# 因此这里做节流：短时间内最多重建一次。
_last_index_refresh = 0.0
_INDEX_REFRESH_GAP = 120  # 秒

# 单个 release 的 附件名 -> 直链 缓存。422 撞名时只翻这一个 release，
# 且每个 release 只翻一次，避免反复全量列取。
_release_names_cache = {}


_full_index_done = False

def _find_asset_anywhere(name: str) -> str:
    """首次调用一次性建立全部 works-N release 的完整附件索引并缓存。

    GitHub 的 /releases 列表接口每个 release 只带前 30 个 assets，
    _asset_index 覆盖不全；这里通过 /releases/{id}/assets 分页列全，
    只做一次，后续 422 直接命中内存缓存。
    """
    global _full_index_done
    if not _full_index_done:
        ok = False
        try:
            tags = []
            for page in range(1, 6):
                r = requests.get(f"{API}/repos/{_REPO}/releases",
                                 headers=_headers(),
                                 params={"per_page": 100, "page": page}, timeout=30)
                if r.status_code != 200:
                    raise RuntimeError(f"列取 release HTTP {r.status_code}")
                batch = r.json()
                if not batch:
                    break
                tags += [(rel.get("tag_name", ""), rel.get("id"))
                         for rel in batch if _tag_index(rel.get("tag_name", "")) is not None]
                if len(batch) < 100:
                    break
            if tags:
                for tag, rid in tags:
                    names = _release_names(rid)
                    for n, u in names.items():
                        _asset_index.setdefault(safe_name(n), u)
                ok = True
                print(f"    [store] 全量附件索引已建立: {len(tags)} 个 release / {len(_asset_index)} 个附件")
        except Exception as e:
            print(f"    !! 建立全量附件索引失败(下轮重试): {e}")
        if ok:
            _full_index_done = True
    return _asset_index.get(name, "")


def _release_names(rid):
    """懒加载某个 release 的 附件名 -> 直链（命中缓存直接返回）。"""
    if rid in _release_names_cache:
        return _release_names_cache[rid]
    names = {}
    for page in range(1, 13):
        try:
            r = requests.get(f"{API}/repos/{_REPO}/releases/{rid}/assets",
                             headers=_headers(),
                             params={"per_page": 100, "page": page}, timeout=30)
            if r.status_code != 200:
                break
            batch = r.json()
        except Exception:
            break
        if not batch:
            break
        for a in batch:
            n = a.get("name")
            if n:
                names.setdefault(n, a.get("browser_download_url", ""))
        if len(batch) < 100:
            break
    _release_names_cache[rid] = names
    return names

# 最近一次失败的结构化信息（供上层区分「权限不足 / 网络抖动 / 撞名」）
# 形如 {"status": 403, "body": "Resource not accessible by personal access token"}
LAST_ERROR = {}


def reload():
    """重新读取配置（本地 .env 场景用；Actions 已通过 env 注入）。"""
    global _TOKEN, _REPO, _ready, _cur_tag, _cur_id, _cur_count, _batch_created
    _TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
    _REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
    _ready = False
    _cur_tag, _cur_id, _cur_count = "", None, 0
    _batch_created = False


def enabled() -> bool:
    """令牌与仓库名齐全才视为可用；重复调用不重置本轮批次状态。"""
    if not (_TOKEN and _REPO):
        reload()
    return bool(_TOKEN and _REPO and "/" in _REPO)


def _headers():
    return {"Authorization": f"token {_TOKEN}",
            "Accept": "application/vnd.github+json"}


def _list_releases():
    """列出本仓库所有 release（翻页）。

    返回 [{tag_name, id, n_assets, assets:[(name, url)]}]；
    assets 用于幂等判断——回灌历史作品时同名附件若已存在，直接复用其直链。
    """
    out = []
    for page in range(1, 11):  # 最多 1000 个 release，足够
        batch = None
        for attempt in range(1, 4):
            try:
                r = requests.get(f"{API}/repos/{_REPO}/releases", headers=_headers(),
                                 params={"per_page": 100, "page": page}, timeout=30)
                if r.status_code == 200:
                    batch = r.json()
                    break
                print(f"    !! 列取 release 第{attempt}次 HTTP {r.status_code}")
            except Exception as e:
                print(f"    !! 列取 release 第{attempt}次异常: {e}")
            time.sleep(2 * attempt)
        if batch is None:
            return None  # 网络抖动：不要清空已有索引，也不要误判为 works-1
        if not batch:
            break
        for rel in batch:
            assets = rel.get("assets") or []
            out.append({"tag_name": rel.get("tag_name", ""),
                        "id": rel.get("id"),
                        "n_assets": len(assets),
                        "assets": [{"id": a.get("id"),
                                    "name": a.get("name", ""),
                                    "content_type": a.get("content_type", ""),
                                    "url": a.get("browser_download_url", "")}
                                   for a in assets]})
        if len(batch) < 100:
            break
    return out


# GitHub 会把附件名里的非 ASCII/空格/井号等字符规范化成 "."（连续非法字符折叠
# 成一个点，例如 "含中文的文案" -> "."，"hello #tag" -> "hello.tag"）。
# 因此上传前必须自己先按同样规则规范化，否则：
#   1) 与仓库里已存的附件名对不上，幂等判断永远不命中 -> 重复上传
#   2) 撞名时 GitHub 返回 422(already_exists) -> 整条作品归档失败
_ILLEGAL = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(key: str) -> str:
    """把 '昵称/文件夹/文件名' 压成 GitHub 可接受的附件名。"""
    return _ILLEGAL.sub(".", key.replace("/", "__"))


def _load_index(releases):
    """构建 附件名 -> 直链 映射，供上传前做幂等复用。"""
    global _asset_index, _last_index_refresh
    _asset_index = {}
    for rel in releases:
        for a in rel.get("assets", []):
            name, url = a.get("name"), a.get("url")
            if name and url:
                _asset_index.setdefault(safe_name(name), url)
    _last_index_refresh = time.time()


def _tag_index(tag: str):
    """works-3 -> 3；不属于本前缀返回 None。"""
    if not tag.startswith(TAG_PREFIX):
        return None
    try:
        return int(tag[len(TAG_PREFIX):])
    except ValueError:
        return None


def _create_release(idx: int):
    """创建 works-<idx> release，成功返回 (tag, id)。"""
    tag = f"{TAG_PREFIX}{idx}"
    try:
        cn_now = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 8 * 3600))
        r = requests.post(f"{API}/repos/{_REPO}/releases", headers=_headers(),
                          json={"tag_name": tag,
                                "name": f"作品归档 {tag} · {cn_now}（新作品批量发布）",
                                "body": "本轮监测到新作品或 NAS 指定补抓后批量下载归档的作品媒体。"},
                          timeout=30)
        if r.status_code in (200, 201):
            return tag, r.json().get("id")
        # 已存在（422）则直接取回
        if r.status_code == 422:
            r2 = requests.get(f"{API}/repos/{_REPO}/releases/tags/{tag}",
                              headers=_headers(), timeout=30)
            if r2.status_code == 200:
                return tag, r2.json().get("id")
        print(f"    !! 创建 release {tag} 失败: HTTP {r.status_code} "
              f"{r.text[:200]}")
    except Exception as e:
        print(f"    !! 创建 release {tag} 异常: {e}")
    return None, None


def ensure_release():
    """加载附件索引并确定本轮要写入的 works-N tag（不创建空 release）。

    新规则：每轮工作流（云端监测到新作品 / NAS 指定补抓清单）一旦出现真实新
    附件，立即新建一个 Release 并批量写入本轮全部媒体；不再往历史未填满的
    works-27 里一直追加。peek/self_heal 只调用本函数，不会产生空 Release。
    """
    global _cur_tag, _cur_id, _cur_count, _ready
    if _ready:
        return True
    all_rels = _list_releases()
    if all_rels is None:
        return False  # 网络抖动: 保留已有索引, 稍后重试
    _load_index(all_rels)
    mine = [r for r in all_rels if _tag_index(r["tag_name"]) is not None]
    mine.sort(key=lambda r: _tag_index(r["tag_name"]))
    next_idx = (_tag_index(mine[-1]["tag_name"]) + 1) if mine else 1
    _cur_tag = f"{TAG_PREFIX}{next_idx}"
    _cur_id = None
    _cur_count = 0
    _ready = True
    return True


def begin_batch():
    """本轮首次真正需要上传新附件时调用：立刻新建 works-N Release。"""
    global _cur_tag, _cur_id, _cur_count, _batch_created
    if not ensure_release():
        return False
    if _cur_id is not None:
        return True
    tag, rid = _create_release(_tag_index(_cur_tag) or 1)
    if not rid:
        _cur_id, _cur_count = None, 0
        return False
    _cur_tag, _cur_id, _cur_count = tag, rid, 0
    _batch_created = True
    print(f"    [store] 新批次 Releases 已发布: {_cur_tag}")
    return True


def _drop_empty_batch():
    """若本轮新建的 Release 最终没有写入任何附件（撞名复用旧直链），删掉空壳。"""
    global _cur_id, _cur_tag, _ready, _batch_created
    if _cur_id is None or _cur_count > 0 or not _batch_created:
        return
    try:
        requests.delete(f"{API}/repos/{_REPO}/releases/{_cur_id}",
                        headers=_headers(), timeout=30)
    except Exception as e:
        print(f"    !! 删除空 Release 失败(忽略): {e}")
    _cur_id, _cur_tag, _ready, _batch_created = None, "", False, False


def cur_tag() -> str:
    """返回本轮实际创建的 Release tag；未上传新附件时返回空串。"""
    return _cur_tag if _cur_id is not None else ""


def _next_release():
    """当前 release 附件已满，新建下一个并切换过去。"""
    global _cur_tag, _cur_id, _cur_count, _batch_created
    idx = (_tag_index(_cur_tag) or 0) + 1
    tag, rid = _create_release(idx)
    if rid:
        _cur_tag, _cur_id, _cur_count = tag, rid, 0
        _batch_created = True
        print(f"    [store] 附件已满, 续开 Releases: {_cur_tag}")
        return True
    return False


def peek(key: str) -> str:
    """查询该 key（形如 '昵称/时间_文案/视频.mp4'）此前是否已上传过。

    命中返回其公开直链，未上传过返回空串。调用方据此可跳过重复下载，
    直接复用已有直链重建画廊索引（历史作品回灌时大量命中）。
    """
    if not _TOKEN:
        reload()
    if not (_TOKEN and _REPO):
        return ""
    if not _ready:
        ensure_release()
    return _asset_index.get(safe_name(key), "")


def public_url(asset_name: str) -> str:
    """拼装 release 附件直链（作为 API 未返回时的兜底）。"""
    return (f"https://github.com/{_REPO}/releases/download/"
            f"{urllib.parse.quote(_cur_tag, safe='')}/"
            f"{urllib.parse.quote(asset_name, safe='')}")


def upload(path: Path, key: str, retries: int = 3) -> str:
    """上传单个文件到 release，成功返回公开直链，失败返回空串。

    key 形如 '昵称/时间_文案/01.jpg'，这里把 '/' 压平成 '__' 作为附件名
    （release 附件名不允许含路径分隔符）。
    """
    global _cur_count
    # 注意: 这里不能用 enabled(), 它会 reload() 把 _ready 重置为 False,
    # 导致每个文件都重新列一遍全部 release 附件(几百次多余 API 调用)。
    if not _TOKEN:
        reload()
    if not (_TOKEN and _REPO):
        return ""
    try:
        if path.stat().st_size > MAX_FILE:
            print(f"    !! 文件超过 2GiB 上限，跳过: {key}")
            return ""
    except Exception:
        return ""
    if not ensure_release():
        return ""
    asset_name = safe_name(key)
    # 幂等: 同名附件此前已上传过（回灌历史作品时会大量遇到），直接复用已有直链，
    # 不新建本轮 Release
    if asset_name in _asset_index:
        print(f"    [store] 附件已存在, 复用直链: {asset_name}")
        return _asset_index[asset_name]
    # 新作品/新补抓媒体: 立刻发布本轮 Release, 后续文件批量写入同一个 tag
    if not begin_batch():
        return ""

    def name_for_try(n: int) -> str:
        """首次用原名；失败后加序号后缀，规避规范化撞名导致的 422。"""
        if n == 1:
            return asset_name
        stem, dot, ext = asset_name.rpartition(".")
        base = stem if dot else asset_name
        suffix = f"-{n}"
        return f"{base}{suffix}.{ext}" if dot else f"{base}{suffix}"

    for attempt in range(1, retries + 1):
        if _cur_count >= MAX_ASSETS and not _next_release():
            return ""
        name_try = name_for_try(attempt)
        try:
            # 必须显式给 Content-Length: 直接把文件对象交给 requests 会走
            # chunked 编码, GitHub 读不到长度并报 422
            #   "size must be greater than or equal to 1"
            # 同时按扩展名给正确的 Content-Type(如 video/mp4、image/jpeg),
            # 否则 GitHub 默认存 application/octet-stream, 浏览器 <video> 会因
            # MIME 不匹配而拒绝播放(图片因为更宽容仍能显示)。
            size = path.stat().st_size
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            with open(path, "rb") as f:
                r = requests.post(
                    f"{UPLOAD_API}/repos/{_REPO}/releases/{_cur_id}/assets",
                    headers={**_headers(),
                             "Content-Type": ctype,
                             "Content-Length": str(size)},
                    params={"name": name_try}, data=f, timeout=180)
            if r.status_code in (200, 201):
                _cur_count += 1
                url = (r.json().get("browser_download_url")
                       or public_url(name_try))
                _asset_index[asset_name] = url
                print(f"    [store] 已写入 {_cur_tag}: {name_try}")
                return url
            if r.status_code == 422 and attempt == 1:
                # 同名附件已存在(GitHub 规范化名字后撞名)。只翻「当前 release」
                # 的附件表(带缓存)拿直链，不重建全量索引、也不改名重试——改名
                # 重试会不断产生重复附件，让索引越来越臃肿、越跑越慢。
                hit = (_asset_index.get(asset_name)
                       or _release_names(_cur_id).get(asset_name, "")
                       or _find_asset_anywhere(asset_name))
                if hit:
                    _asset_index[asset_name] = hit
                    print(f"    [store] 附件已存在(422), 复用直链: {asset_name}")
                    _drop_empty_batch()
                    return hit
                print(f"    [store] 附件已存在(422)但取不到直链, 改用新文件名重传: {asset_name}")
                continue
            print(f"    !! GH release 上传失败(第{attempt}次) {name_try}: "
                  f"HTTP {r.status_code} {r.text[:600]}")
            LAST_ERROR.clear()
            LAST_ERROR.update({"status": r.status_code, "body": r.text[:300],
                               "name": name_try})
            if r.status_code == 403:
                # 权限问题重试没有意义（同一令牌每次都 403），直接退出
                print("    !! 令牌缺少写权限（需要 Contents: Read and write），"
                      "已停止本轮上传")
                return ""
        except Exception as e:
            print(f"    !! GH release 上传异常(第{attempt}次) {name_try}: {e}")
            LAST_ERROR.clear()
            LAST_ERROR.update({"status": 0, "body": str(e)[:300], "name": name_try})
        time.sleep(2 * attempt)
    return ""


# 旧附件 MIME 修正只处理视频类(图片 octet-stream 仍可正常显示, 无需修正)
_VIDEO_EXTS = {".mp4", ".webm", ".mov"}


def _raw_upload_once(rid, path, name_try):
    """单次上传到指定 release, 返回直链或空串(不做改名重试)。"""
    size = path.stat().st_size
    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    try:
        with open(path, "rb") as f:
            r = requests.post(
                f"{UPLOAD_API}/repos/{_REPO}/releases/{rid}/assets",
                headers={**_headers(),
                         "Content-Type": ctype,
                         "Content-Length": str(size)},
                params={"name": name_try}, data=f, timeout=180)
        if r.status_code in (200, 201):
            return r.json().get("browser_download_url") or public_url(name_try)
        if r.status_code == 422:
            # 同名已存在(极端情况): 刷新索引复用, 避免重复创建
            _load_index(_list_releases())
            hit = _asset_index.get(safe_name(name_try))
            if hit:
                return hit
        print(f"    !! GH release 上传失败 {name_try}: HTTP {r.status_code} "
              f"{r.text[:160]}")
    except Exception as e:
        print(f"    !! GH release 上传异常 {name_try}: {e}")
    return ""


def _delete_asset(aid: int) -> bool:
    """删除指定 asset(旧附件 MIME 修正时先删后重传)。"""
    try:
        r = requests.delete(
            f"{API}/repos/{_REPO}/releases/assets/{aid}",
            headers=_headers(), timeout=30)
        return r.status_code in (200, 204)
    except Exception as e:
        print(f"    !! 删除旧附件失败 {aid}: {e}")
        return False


def _download_tmp(url: str, tmp: Path) -> bool:
    """下载公开 release 附件到临时文件(无需鉴权)。"""
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"},
                         timeout=120, stream=True)
        if r.status_code != 200:
            print(f"    !! 下载旧附件失败 HTTP {r.status_code}")
            return False
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(65536):
                if chunk:
                    f.write(chunk)
        return tmp.stat().st_size > 0
    except Exception as e:
        print(f"    !! 下载旧附件异常: {e}")
        return False


def self_heal_mime(limit: int = 20, budget_min: int = 20) -> int:
    """扫描历史 release 附件, 把 content_type 仍是 application/octet-stream 的
    视频以正确 MIME 重新上传回原 release(同名同 tag, 直链 URL 不变, 画廊无需更新)。

    受 limit 与时间预算约束, 分多轮逐步修正, 避免单次运行超时。
    返回本轮修正的附件数量。
    """
    if not _TOKEN:
        reload()
    if not (_TOKEN and _REPO):
        return 0
    if not ensure_release():
        return 0
    started = time.time()
    rels = _list_releases()
    fixed = 0
    for rel in rels:
        rid = rel.get("id")
        tag = rel.get("tag_name", "")
        if not rid or not tag.startswith(TAG_PREFIX):
            continue
        for a in rel.get("assets", []):
            if fixed >= limit:
                print(f"    [self-heal] 已达本轮上限 {limit}, 剩余下轮继续")
                return fixed
            if time.time() - started > budget_min * 60:
                print(f"    [self-heal] 已达时间预算 {budget_min} 分, 收尾")
                return fixed
            ctype = (a.get("content_type") or "")
            name = a.get("name", "")
            url = a.get("url", "")
            ext = Path(name).suffix.lower()
            if ctype != "application/octet-stream" or ext not in _VIDEO_EXTS:
                continue
            aid = a.get("id")
            want = mimetypes.guess_type(name)[0] or "application/octet-stream"
            print(f"    [self-heal] 修正 {name}: {ctype} -> {want}")
            tmp = Path(tempfile.mktemp(suffix=ext))
            try:
                if not _download_tmp(url, tmp):
                    continue
                if not _delete_asset(aid):
                    continue
                new_url = _raw_upload_once(rid, tmp, name)
                if new_url:
                    _asset_index[safe_name(name)] = new_url
                    fixed += 1
                    print(f"    [self-heal] 已重传 {name}")
                else:
                    print(f"    !! [self-heal] 重传失败 {name} "
                          f"(旧件已删, 请下轮重试或手动检查)")
            finally:
                tmp.unlink(missing_ok=True)
    print(f"    [self-heal] 本轮共修正 {fixed} 个附件")
    return fixed
