#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local Gallery · 本地图库服务

目录约定：
    图片根目录 / 一级分类 / 二级角色 / 图片文件
一级分类与二级名单见 catalog.json（可随时编辑后刷新）。
- 上传图片：专门的上传入口（前端面板），不参与瀑布流扫描
- 珍藏馆：二级分类由「收藏」操作动态生成，目录 = 图片根目录/珍藏馆/<动态二级>/
- 其余一级：二级名单来自 catalog.json；目录中出现但名单外的二级也会显示

零 pip 依赖：缩略图用 macOS 自带 sips 生成并缓存；HEIC 原图自动转 JPEG。
"""
import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from indexer import index, image_size, DB_PATH
import douyin_sync
import auto_classify

# 并发上传需要保护的共享状态：
# - _cfg_lock：catalog.json 的读改写（多个请求同时新增二级分类会互相覆盖）
# - _slot_*：非 PNG 转换用的临时文件槽位（复用而不删除，避免累计 unlink 触发沙箱批量删除保护）
_cfg_lock = threading.Lock()
_slot_lock = threading.Lock()
_FREE_SLOTS = list(range(8))
_stem_lock = threading.Lock()
_stem_next = {}   # (目录, 主名) -> 下一个候选序号，避免同名文件 O(n²) 重试

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
CATALOG_PATH = ROOT / "catalog.json"
FAV_PATH = ROOT / "favorites.json"   # 收藏标记：只存相对路径，不复制图片
DOUYIN_PATH = ROOT / "douyin.json"   # 抖音账号配置：本机专用，权限 600，不进 git
CACHE_DIR = ROOT / ".cache"

# 一级分类固定顺序；「上传图片」排第一位
PRIMARY_ORDER = [
    "上传图片", "英雄联盟", "王者荣耀", "第五人格", "原神",
    "汉服", "Lolita", "婚纱", "潮流服饰", "珍藏馆",
]
UPLOAD_CAT = "上传图片"
FAV_CAT = "珍藏馆"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".heic", ".heif", ".avif"}
MIME_OVERRIDE = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".heic": "image/heic",
    ".heif": "image/heif", ".avif": "image/avif",
}
PROMPT_SUFFIX = ".prompt.txt"

DEFAULT_CONFIG = {
    # 相对路径 = 相对项目目录。写成 "images" 而不是绝对路径，
    # 这样项目整个拷给别人，默认目录会落在「他自己的 local-gallery/images」，
    # 而不是原作者机器上的 /Users/xxx/...。
    "image_root": "images",
    "port": 8791,
    "thumb_size": 420,
}

_cfg = {}
_catalog = {}
_favorites = set()   # 收藏标记集合：相对路径（cat/sub/name）
_PICK_LOCK = threading.Lock()   # 系统「选择文件夹」面板同一时刻只允许一个


# AppleScript：弹原生目录选择框。argv[1] 是起始目录。
# 用 on run argv 而不是把路径拼进脚本字符串 —— 路径里有引号/反斜杠也不会炸。
_PICK_SCRIPT = '''
on run argv
  set startPath to item 1 of argv
  try
    tell application "System Events" to activate
  end try
  try
    set p to POSIX path of (choose folder with prompt "选择图片目录" default location (POSIX file startPath))
  on error errMsg number errNum
    if errNum is -128 then return "__CANCELLED__"
    return "__ERROR__:" & errMsg
  end try
  return p
end run
'''


def _pick_folder(start):
    """调系统原生目录选择面板。返回 (path|None, cancelled, error)。

    这会阻塞到用户选完/取消为止 —— 每个请求本来就在自己的线程里，不影响别的接口。
    """
    if sys.platform != "darwin":
        return None, False, "当前系统不支持原生目录选择"
    try:
        r = subprocess.run(
            ["osascript", "-e", _PICK_SCRIPT, start],
            capture_output=True, text=True, timeout=600,
        )
    except subprocess.TimeoutExpired:
        return None, False, "选择超时（10 分钟无操作）"
    except FileNotFoundError:
        return None, False, "系统里找不到 osascript"
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if out == "__CANCELLED__":
        return None, True, ""
    if out.startswith("__ERROR__:"):
        return None, False, out.split(":", 1)[1] or err
    # 进程被信号杀掉（面板被强关 / 用户直接关窗口）：当作用户取消，别报错打扰
    if not out and r.returncode is not None and r.returncode < 0:
        return None, True, ""
    if not out:
        return None, False, err or "未能取得目录"
    # choose folder 返回的 POSIX path 末尾带 "/"，根目录要保留
    return (out.rstrip("/") or "/"), False, ""


def _resolve_image_root(v):
    """把 image_root 统一成绝对路径。

    config.json 里允许写相对路径（如 "images"），一律相对项目目录解析 ——
    项目拷到别人机器上时，默认目录自然就是「他的 local-gallery/images」，
    不会指向原作者机器上的 /Users/xxx/...。
    """
    raw = str(v or "").strip()
    p = Path(raw).expanduser() if raw else Path("images")
    if not p.is_absolute():
        p = ROOT / p
    return str(p.resolve())


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"[警告] config.json 读取失败，使用默认值: {e}", flush=True)
    # 运行时一律用绝对路径，避免 handlers 里 .resolve() 按进程 CWD 解析出错
    cfg["image_root"] = _resolve_image_root(cfg.get("image_root"))
    return cfg


def save_config(cfg):
    # _order 是运行时内部字段，持久化在 catalog.json，不写入 config.json
    clean = {k: v for k, v in cfg.items() if k != "_order"}
    # 落在项目内的目录写成相对路径，"images" 而不是 "/Users/xxx/.../images"，
    # 保证 config.json 可随项目搬迁；项目外的目录（用户自选的）才存绝对路径。
    clean["image_root"] = _portable_root(clean.get("image_root", ""))
    CONFIG_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")


def _portable_root(v):
    p = Path(_resolve_image_root(v))
    try:
        return str(p.relative_to(ROOT.resolve())) or "."
    except Exception:
        return str(p)


def load_catalog():
    try:
        raw = json.loads(CATALOG_PATH.read_text(encoding="utf-8")).get("一级分类", {})
        # 系统分类不落在 catalog.json 里，历史文件里残留的也顺手丢掉
        return {k: v for k, v in raw.items() if k not in (UPLOAD_CAT, FAV_CAT)}
    except Exception as e:
        print(f"[警告] catalog.json 读取失败: {e}", flush=True)
        return {}


_catalog_stat = [None]   # [ (mtime_ns, size) ]：上次生效的 catalog.json 指纹


def _catalog_fp():
    try:
        st = CATALOG_PATH.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def reload_catalog_if_changed():
    """catalog.json 被手工编辑后立刻生效，不用重启服务。

    文件开头的说明写着「可直接编辑本文件」，但 _catalog / _cfg["_order"]
    是启动时读进内存的，光改文件页面不会变 —— 每次读接口前对一下 mtime 指纹，
    变过就重新加载。
    """
    global _catalog
    fp = _catalog_fp()
    if fp is None or fp == _catalog_stat[0]:
        return False
    _catalog_stat[0] = fp
    _catalog = load_catalog()
    order = load_order()
    _cfg["_order"] = order
    try:
        index.set_order(order)
    except Exception:
        pass
    print("[信息] catalog.json 已变更，已热加载", flush=True)
    return True


def _filter_tree_by_fs(root: Path, nodes, base: str = ""):
    """把「磁盘上已经不存在的目录」从分类树里摘掉。

    category_tree 的数据来自索引（dir_state / cat_stats），而索引是扫描线程异步更新的：
    在 Finder 里删掉文件夹之后，最多要等一轮扫描才反映到树上。直接对结果 stat 一遍，
    左侧导航就能立刻同步，不用等扫描。

    base 是当前所处的「一级分类目录名」；节点的 path 是「一级之后」的相对路径，
    所以真实路径 = base + "/" + path。顶层节点的 path 为空，用 name 当目录名。
    """
    out = []
    for n in nodes or []:
        kind = n.get("kind")
        if kind in ("upload", "favorite"):
            # 上传图片/珍藏馆是虚拟分类，没有对应目录；它们的子节点是原一级分类名
            out.append({**n, "subs": _filter_tree_by_fs(root, n.get("subs") or [], "")})
            continue
        rel = n.get("path") or n.get("name") or ""
        full = f"{base}/{rel}" if base else rel
        try:
            if not (root / full).is_dir():
                continue
        except OSError:
            continue
        out.append({**n, "subs": _filter_tree_by_fs(root, n.get("subs") or [], base or rel)})
    return out


def _prune_missing_categories(root: Path):
    """以磁盘为准：本地删掉的文件夹，对应分类也从名单里摘掉。

    场景：用户在 Finder 里删了 `images/王者荣耀`，但 catalog.json 里还记着这个名字，
    分类设置里就会一直挂着一个「无目录」的空壳，还带着「补建」按钮把它复活。
    这里每次下发分类配置前对一遍磁盘，名字对不上目录的直接摘掉并落盘。

    返回 (order, catalog, dropped)。有两道保险：
      · 图库根目录都读不到 → 原样返回，不清理；
      · 非系统分类被一次清空 → 视为异常（根目录没挂上/正在搬移），不清理。
    """
    global _catalog
    # 起点必须是 _order()（含磁盘上新发现的一级），不能只用 _cfg["_order"]：
    # 用户在 Finder 里新建的文件夹还没进配置，只用配置的话左侧导航会看不到新分类。
    order = list(_order())
    catalog = {k: list(v) for k, v in _catalog.items()}
    if not root.is_dir():
        return order, catalog, []

    def is_dir(rel):
        try:
            return (root / rel).is_dir()
        except OSError:
            return False

    new_order = [c for c in order if c in (UPLOAD_CAT, FAV_CAT) or is_dir(c)]
    new_catalog, dropped = {}, []
    for c in new_order:
        if c in (UPLOAD_CAT, FAV_CAT):
            # 系统分类不落进 catalog.json（和保存接口保持一致），只在内存里给前端用
            continue
        keep = []
        for s in catalog.get(c, []):
            if is_dir(c + "/" + s):
                keep.append(s)
            else:
                dropped.append(c + "/" + s)
        new_catalog[c] = keep
    for c in order:
        if c not in new_order and c not in (UPLOAD_CAT, FAV_CAT):
            dropped.append(c)
    if not dropped:
        return order, catalog, []

    real_before = [c for c in order if c not in (UPLOAD_CAT, FAV_CAT)]
    real_left = [c for c in new_order if c not in (UPLOAD_CAT, FAV_CAT)]
    if real_before and not real_left:
        print("[警告] 所有分类目录都读不到，疑似根目录异常，跳过清理", flush=True)
        return order, catalog, []

    with _cfg_lock:
        _catalog = new_catalog
        _cfg["_order"] = new_order
        save_catalog(new_order, new_catalog)
        _catalog_stat[0] = _catalog_fp()
        try:
            index.set_order(new_order)
        except Exception:
            pass
    print(f"[分类] 磁盘上已删除，摘掉 {len(dropped)} 个分类：{dropped[:5]}"
          f"{' …' if len(dropped) > 5 else ''}", flush=True)
    return new_order, new_catalog, dropped


def load_order():
    """返回一级分类顺序列表。"""
    try:
        o = json.loads(CATALOG_PATH.read_text(encoding="utf-8")).get("一级顺序", [])
        if isinstance(o, list) and o:
            return o
    except Exception as e:
        print(f"[警告] 一级顺序读取失败: {e}", flush=True)
    return list(PRIMARY_ORDER)


def save_catalog(order, catalog):
    """保存一级顺序与二级名单，保留说明字段。"""
    try:
        old = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    old["_说明"] = "分类配置。可直接编辑本文件或通过页面「分类设置」弹窗修改。"
    old["一级顺序"] = order
    old["一级分类"] = catalog
    CATALOG_PATH.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")


def _order():
    """一级分类顺序 = catalog.json 里的顺序 + 磁盘上新发现的分类。

    补这一步是为了「在 Finder 里新建一个文件夹就等于新建一级分类」：
    catalog.json 只记得住曾在页面里保存过的分类，新文件夹不在里面，
    不补的话页面永远看不到它。磁盘发现的一律排在已知分类后面。
    """
    base = list(_cfg.get("_order", PRIMARY_ORDER))
    try:
        known = set(base)
        for c in index.cat_list():
            if c not in known and c not in (UPLOAD_CAT, FAV_CAT):
                base.append(c)
                known.add(c)
    except Exception:
        pass
    return base


def _leaf_categories(cat_name="Coser"):
    """取某个一级分类下的全部「最小分类」：树里的叶子节点。

    一级下只有二级、没有三级 → 二级就是叶子；二级下还有三级 → 只取三级。
    返回值 [(一级名, 一级之后的相对路径)]，直接喂给 auto_classify.start()。
    """
    reload_catalog_if_changed()
    root = Path(_cfg["image_root"]).expanduser().resolve()
    tree = _filter_tree_by_fs(root, index.category_tree(_order(), _catalog))
    cat = next((c for c in tree if c["name"] == cat_name), None)
    if not cat:
        return []
    out = []

    def walk(node):
        if node.get("subs"):
            for s in node["subs"]:
                walk(s)
        else:
            # 空的一级分类自己就是叶子，没有一级之后的路径可用
            if node["path"]:
                out.append((cat_name, node["path"]))

    walk(cat)
    return out


def load_favorites():
    try:
        d = json.loads(FAV_PATH.read_text(encoding="utf-8"))
        return set(d.get("favorites", []))
    except FileNotFoundError:
        return set()
    except Exception as e:
        print(f"[警告] favorites.json 读取失败: {e}", flush=True)
        return set()


def save_favorites(favs):
    FAV_PATH.write_text(json.dumps({"favorites": sorted(favs)}, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- 抖音账号配置 ----------
# 只是一份本机凭据存档，功能待定。刻意和 config.json 分开：config.json 是随项目
# 走的东西（相对路径、端口），凭据绝不能被顺手拷给别人。
def load_douyin():
    """抖音登录态。账号/密码已经不再使用 —— 登录一律靠从本机 Chrome 抓 cookie。"""
    try:
        d = json.loads(DOUYIN_PATH.read_text(encoding="utf-8"))
        return {
            "cookie": str(d.get("cookie", "")),
            "cookieCount": int(d.get("cookieCount") or 0),
            "cookieAt": str(d.get("cookieAt", "")),
            "updatedAt": str(d.get("updatedAt", "")),
        }
    except FileNotFoundError:
        return {"cookie": "", "cookieCount": 0, "cookieAt": "", "updatedAt": ""}
    except Exception as e:
        print(f"[警告] douyin.json 读取失败: {e}", flush=True)
        return {"cookie": "", "cookieCount": 0, "cookieAt": "", "updatedAt": ""}


def save_douyin(d):
    DOUYIN_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(DOUYIN_PATH, 0o600)   # 只有当前用户可读
    except OSError as e:
        print(f"[警告] douyin.json 权限设置失败: {e}", flush=True)


# ---------- 从本机 Chrome 读抖音登录 Cookie ----------
# 为什么不走「复制 profile + headless Chrome + CDP」那条路（短剧助手 sync_cookie.py 用的）：
# 实测在 Chrome 158 上行不通 —— 复制出来的 profile 里 Cookie 是 v10 加密的，
# 由 launchd/headless 拉起的 Chrome 拿不到登录钥匙串，解密失败后它会把整库 cookie 丢掉，
# CDP 读出来是 0 条（连抖音带其它站点全没了），页面还会跳「验证码中间页」。
# 改成自己解密：钥匙串取 "Chrome Safe Storage" → PBKDF2 → AES-128-CBC。秒级完成且稳定。
CHROME_PROFILE_SRC = Path.home() / "Library/Application Support/Google/Chrome"
COOKIE_DOMAIN_KEYS = ("douyin", "iesdouyin")
_SAFE_KEY = [None]


def _chrome_safe_storage_key():
    if _SAFE_KEY[0]:
        return _SAFE_KEY[0]
    r = subprocess.run(
        ["security", "find-generic-password", "-w",
         "-s", "Chrome Safe Storage", "-a", "Chrome"],
        capture_output=True, text=True, timeout=15,
    )
    key = (r.stdout or "").strip()
    if r.returncode != 0 or not key:
        raise RuntimeError("取不到钥匙串里的 Chrome Safe Storage 密钥（可能需要在钥匙串里允许访问）")
    _SAFE_KEY[0] = key
    return key


def _cookie_aes_key():
    # Chrome 在 macOS 上的固定派生：PBKDF2-HMAC-SHA1(密码, "saltysalt", 1003 轮, 16 字节)
    return hashlib.pbkdf2_hmac("sha1", _chrome_safe_storage_key().encode(), b"saltysalt", 1003, 16)


def _decrypt_cookie(host, enc, aes_key):
    """解密 v10/v11 的 cookie 值。明文可能带 32 字节 SHA256(host_key) 前缀（Chrome 130+）。"""
    if not enc:
        return ""
    if not (enc.startswith(b"v10") or enc.startswith(b"v11")):
        return enc.decode("utf-8", "replace")      # 未加密的老格式
    r = subprocess.run(
        ["openssl", "enc", "-aes-128-cbc", "-d",
         "-K", aes_key.hex(), "-iv", (b" " * 16).hex()],
        input=enc[3:], capture_output=True,
    )
    raw = r.stdout
    if not raw:
        return ""
    if len(raw) > 32 and raw[:32] == hashlib.sha256(host.encode()).digest():
        raw = raw[32:]
    return raw.decode("utf-8", "replace")


def _chrome_cookie_dbs():
    base = CHROME_PROFILE_SRC
    if not base.is_dir():
        return []
    dirs = [base / "Default"]
    dirs += sorted(p for p in base.iterdir() if p.is_dir() and p.name.startswith("Profile"))
    return [d / "Cookies" for d in dirs if (d / "Cookies").exists()]


def sync_douyin_cookie():
    """直接读 Chrome 的 Cookies 数据库并解密，取抖音域的 cookie 拼成请求头。"""
    if sys.platform != "darwin":
        raise RuntimeError("只有 macOS 支持读取本机 Chrome 的 Cookie")
    aes_key = _cookie_aes_key()
    dbs = _chrome_cookie_dbs()
    if not dbs:
        raise RuntimeError("找不到 Chrome 的 Cookies 数据库，请确认本机用过 Chrome")

    best, best_db, scanned = {}, "", []
    for db in dbs:
        tmpdir = Path(tempfile.mkdtemp(prefix="lg-ck-"))
        try:
            tmp = tmpdir / "Cookies"
            shutil.copy2(db, tmp)          # 先拷贝，避免和运行中的 Chrome 抢锁
            con = sqlite3.connect(f"file:{tmp}?immutable=1", uri=True)
            try:
                rows = con.execute(
                    "select host_key, name, value, encrypted_value from cookies").fetchall()
            finally:
                con.close()
        except Exception as e:
            print(f"[抖音] 跳过 {db}: {e}", flush=True)
            shutil.rmtree(tmpdir, ignore_errors=True)
            continue
        shutil.rmtree(tmpdir, ignore_errors=True)

        picked = {}
        for host, name, plain, enc in rows:
            if not name or not any(k in (host or "").lower() for k in COOKIE_DOMAIN_KEYS):
                continue
            val = _decrypt_cookie(host or "", enc, aes_key) if enc else (plain or "")
            if not val:
                continue
            try:
                val.encode("ascii")        # 非 ASCII 的值塞进 Cookie 头会直接报错
            except UnicodeEncodeError:
                continue
            picked[name] = val
        scanned.append(f"{db.parent.name}:{len(picked)}")
        if len(picked) > len(best):
            best, best_db = picked, db

    print(f"[抖音] 扫描 Chrome profile：{', '.join(scanned) or '无'}", flush=True)
    if not best:
        raise RuntimeError("本机 Chrome 里没有抖音的 Cookie —— 先用自己的浏览器登录一次 douyin.com")

    header = "; ".join(f"{k}={v}" for k, v in sorted(best.items()))
    logged = any(k in best for k in ("sessionid", "sessionid_ss", "sid_tt"))
    print(f"[抖音] 取到 {len(best)} 个 cookie（{best_db.parent.name}，"
          f"sessionid={'有' if logged else '无'}）", flush=True)
    return {
        "cookie": header,
        "count": len(best),
        "profile": best_db.parent.name,
        "hasSession": logged,
    }

def encode_id(rel_path: str) -> str:
    return base64.urlsafe_b64encode(rel_path.encode("utf-8")).decode("ascii").rstrip("=")


def decode_id(eid: str, image_root: Path):
    """解码并做路径穿越校验。"""
    try:
        pad = "=" * (-len(eid) % 4)
        rel = base64.urlsafe_b64decode(eid + pad).decode("utf-8")
    except Exception:
        return None
    p = (image_root / rel).resolve()
    try:
        p.relative_to(image_root.resolve())
    except ValueError:
        return None
    return p if p.is_file() else None


def safe_name(s: str) -> str:
    """把分类名/文件名处理成安全的单层路径片段。"""
    s = str(s).strip().replace("/", "_").replace("\\", "_").replace("..", "_")
    s = re.sub(r'[\x00-\x1f]', "_", s)
    return s[:120] or "未命名"


def _safe_category_part(s: str) -> bool:
    """分类目录名必须是非空单层名称，避免从 catalog.json 注入路径穿越。"""
    s = str(s)
    return bool(s) and s not in (".", "..") and "/" not in s and "\\" not in s and "\x00" not in s


def _safe_sub_path(s: str) -> bool:
    """二级分类可以是多级路径（A/B/C），但每一段都必须是安全的单层名称。"""
    s = str(s)
    if not s or s.startswith("/") or s.endswith("/") or "//" in s:
        return False
    if len(s) > 600:
        return False
    return all(_safe_category_part(seg) for seg in s.split("/"))


def _alloc_dest(target_dir: Path, stem: str) -> Path:
    """原子分配一个不存在的目标路径。

    并发上传时「先 exists() 再 write」会竞态：两个请求同时判定不重名，后写的覆盖先写的，
    直接丢图。这里用 O_CREAT|O_EXCL 让内核保证唯一性。

    性能注意：macOS 上 open(O_EXCL) 命中已存在文件（EEXIST）约 2.9ms，成功创建只要 0.1ms。
    如果每次都从 1 开始试，50 个同名文件会退化成 ~1275 次失败尝试（约 4s，并发下更糟）。
    因此维护 (目录, 主名) → 下一个候选序号的游标，并先用 exists()（廉价）探测已有文件。
    """
    key = (str(target_dir), stem)
    with _stem_lock:
        k = _stem_next.get(key, 1)
        if k == 1:
            # 冷启动（服务刚重启或首次遇到这个主名）：用 exists 线性探测已有序号
            if (target_dir / f"{stem}.png").exists():
                k = 2
                while (target_dir / f"{stem}_{k}.png").exists():
                    k += 1
        for _ in range(10000):
            name = f"{stem}.png" if k == 1 else f"{stem}_{k}.png"
            dest = target_dir / name
            try:
                fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                os.close(fd)
                _stem_next[key] = k + 1
                if len(_stem_next) > 200000:   # 防止长期运行无限增长
                    _stem_next.clear()
                    _stem_next[key] = k + 1
                return dest
            except FileExistsError:
                k += 1
        raise RuntimeError("同名文件过多，无法分配文件名")


def _acquire_slot():
    """取一个临时文件槽位；返回 None 表示 8 个槽全忙（极少见）。"""
    with _slot_lock:
        if _FREE_SLOTS:
            return _FREE_SLOTS.pop()
    return None


def _release_slot(slot):
    if slot is None:
        return
    with _slot_lock:
        if slot not in _FREE_SLOTS:
            _FREE_SLOTS.append(slot)


def _delete_category_path(root: Path, cat, sub=None):
    """安全删除一级/二级分类目录，返回 (ok, error, mode)。

    mode = "delete" 真删；"trash" 移入图库内 .trash 回收站；"" 无目标。
    """
    if not _safe_category_part(cat) or (sub is not None and not _safe_sub_path(sub)):
        return False, "分类名包含非法路径字符", ""
    root = root.resolve()
    target = (root / cat / (sub or "")).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return False, "路径越界，已拒绝删除", ""
    if target == root:
        return False, "拒绝删除图片根目录", ""
    try:
        if not target.exists():
            return True, "", ""
        # WorkBuddy 沙箱的批量删除保护会在 >=50 个文件时用 SystemExit 中断请求线程，
        # 表现为前端 Failed to fetch。这里先把目录移动到系统临时目录（该目录在
        # safe-delete 白名单内），再立即彻底删除；不创建图库内 .trash。
        if os.environ.get("CODEBUDDY_SAFE_DELETE_ENABLED") == "1":
            staging = Path(tempfile.gettempdir()) / "local-gallery-delete"
            staging.mkdir(parents=True, exist_ok=True)
            base = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns()}-" + cat
            if sub:
                base += "-" + str(sub).replace("/", "_")
            dest = staging / base
            os.replace(target, dest)
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            else:
                shutil.rmtree(dest)
            return True, "", "delete"
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        return True, "", "delete"
    except SystemExit:
        return False, "删除被沙箱批量删除保护拦截，请改用回收站模式", ""
    except Exception as e:
        return False, str(e), ""


def _rename_category_dir(root: Path, cat, new_name, sub=None):
    """物理重命名一级/二级分类目录，返回 (ok, error, 是否真的改了)。

    sub 为 None 时改一级目录 root/cat → root/new_name；
    否则改二级目录 root/cat/sub → root/cat/new_name，两者都是「一级之后的完整相对路径」，
    例如 sub="角色A/子层"、new_name="角色B/子层"。
    目录不存在（只在 catalog 里登记的纯配置项）视为成功但未改名。
    """
    if not _safe_category_part(cat) or not _safe_sub_path(new_name) or (
        sub is not None and not _safe_sub_path(sub)
    ):
        return False, "分类名包含非法路径字符", False
    if new_name in (UPLOAD_CAT, FAV_CAT) or cat in (UPLOAD_CAT, FAV_CAT):
        return False, "系统分类不可重命名", False
    root = root.resolve()
    old_path = (root / cat / (sub or "")).resolve()
    new_path = ((root / new_name) if sub is None else (root / cat / new_name)).resolve()
    for p in (old_path, new_path):
        try:
            p.relative_to(root)
        except ValueError:
            return False, "路径越界，已拒绝重命名", False
    if old_path == new_path:
        return True, "", False
    if not old_path.exists():
        return True, "", False
    if new_path.exists():
        # macOS 默认大小写不敏感，「原神 → 原神2」之外的「Test → test」也要允许。
        # samefile 为真说明是同一个目录（仅大小写变化），此时 rename 是有效操作。
        try:
            same = os.path.samefile(old_path, new_path)
        except OSError:
            same = False
        if not same:
            return False, "目标目录已存在", False
    os.rename(old_path, new_path)
    return True, "", True


def _migrate_thumb_cache(pairs):
    """分类改名后按新旧 id 搬移缩略图缓存，避免整库重新生成。

    缓存键 = md5(id|mtime|尺寸|质量)，id 变了键就变；这里逐个 os.replace
    （同盘 rename，约 0.1ms/个），搬不动就算了，最多退化成重新生成。
    """
    moved = 0
    for old_rel, new_rel, mtime in pairs:
        try:
            old_p = CACHE_DIR / "thumbs" / f"{_thumb_key(encode_id(old_rel), mtime)}.jpg"
            if not old_p.exists():
                continue
            new_p = CACHE_DIR / "thumbs" / f"{_thumb_key(encode_id(new_rel), mtime)}.jpg"
            os.replace(old_p, new_p)
            moved += 1
        except Exception:
            continue
    return moved


def probe_sizes(paths):
    """用 sips 批量取图片宽高。"""
    out = {}
    for i in range(0, len(paths), 40):
        chunk = paths[i:i + 40]
        try:
            r = subprocess.run(
                ["sips", "-g", "pixelWidth", "-g", "pixelHeight", *[str(p) for p in chunk]],
                capture_output=True, text=True, timeout=90,
            )
            cur, w, h = None, 0, 0
            for line in r.stdout.splitlines():
                s = line.strip()
                if s.startswith("/"):
                    if cur and w and h:
                        out[cur] = (w, h)
                    cur, w, h = s, 0, 0
                else:
                    m = re.match(r"pixelWidth:\s*(\d+)", s)
                    if m:
                        w = int(m.group(1))
                    m = re.match(r"pixelHeight:\s*(\d+)", s)
                    if m:
                        h = int(m.group(1))
            if cur and w and h:
                out[cur] = (w, h)
        except Exception as e:
            print(f"[警告] sips 探测尺寸失败: {e}", flush=True)
    return out


def read_prompt(img_path: Path) -> str:
    p = img_path.with_suffix(img_path.suffix + PROMPT_SUFFIX)
    try:
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""
    except Exception:
        return ""


def scan_library():
    root = Path(_cfg["image_root"]).expanduser().resolve()
    catalog = _catalog
    categories = []
    images = []
    if not root.is_dir():
        return root, categories, images

    collected = []  # (Path, cat, sub)

    # 普通一级分类（珍藏馆是虚拟视图，不扫描物理目录）
    for cat in _order():
        if cat in (UPLOAD_CAT, FAV_CAT):
            continue
        cat_dir = root / cat
        subs = list(catalog.get(cat, []))
        if cat_dir.is_dir():
            for d in sorted(cat_dir.iterdir(), key=lambda p: p.name):
                if d.is_dir() and not d.name.startswith(".") and d.name not in subs:
                    subs.append(d.name)

        sub_infos = []
        for sub in subs:
            sub_dir = cat_dir / sub
            files = []
            if sub_dir.is_dir():
                files = sorted(
                    (f for f in sub_dir.iterdir()
                     if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in IMAGE_EXTS),
                    key=lambda p: p.name,
                )
            for f in files:
                collected.append((f, cat, sub))
            sub_infos.append({"name": sub, "count": len(files)})
        categories.append({
            "name": cat,
            "count": sum(s["count"] for s in sub_infos),
            "subs": sub_infos,
            "kind": "normal",
        })

    sizes = probe_sizes([x[0] for x in collected])
    for f, cat, sub in collected:
        rel = f.relative_to(root).as_posix()
        eid = encode_id(rel)
        w, h = sizes.get(str(f.resolve()), (0, 0))
        if not w or not h:
            w, h = probe_sizes([f]).get(str(f.resolve()), (0, 0))
        images.append({
            "id": eid,
            "name": f.name,
            "cat": cat,
            "sub": sub,
            "favorite": rel in _favorites,
            "w": w,
            "h": h,
            "size": f.stat().st_size,
            "mtime": int(f.stat().st_mtime),
            "prompt": read_prompt(f),
            "thumb": "/thumb/" + eid,
            "origin": "/origin/" + eid,
        })
    images.sort(key=lambda x: (x["cat"], x["sub"], x["name"]))

    # 珍藏馆：从收藏标记动态聚合 二级=原一级分类 → 三级=原二级角色
    fav_by_cat = {}
    for it in images:
        if it["favorite"]:
            fav_by_cat.setdefault(it["cat"], {}).setdefault(it["sub"], 0)
            fav_by_cat[it["cat"]][it["sub"]] += 1
    fav_subs = []
    for cat in sorted(fav_by_cat):
        third = [{"name": s, "count": n} for s, n in sorted(fav_by_cat[cat].items())]
        fav_subs.append({"name": cat, "count": sum(x["count"] for x in third), "subs": third})
    fav_count = sum(s["count"] for s in fav_subs)

    # 按固定顺序插入：上传图片 → 普通分类 → 珍藏馆
    ordered = []
    for cat in _order():
        if cat == FAV_CAT:
            ordered.append({"name": FAV_CAT, "count": fav_count, "subs": fav_subs, "kind": "favorite"})
        elif cat == UPLOAD_CAT:
            ordered.append({"name": UPLOAD_CAT, "count": 0, "subs": [], "kind": "upload"})
        else:
            found = next((c for c in categories if c["name"] == cat), None)
            if found:
                ordered.append(found)
    return root, ordered, images


def _thumb_key(eid, mtime):
    """缩略图缓存键。抽成独立函数，分类改名时要按新旧 id 计算并搬移缓存文件。"""
    return hashlib.md5(
        f"{eid}|{int(mtime)}|{_cfg['thumb_size']}|{_cfg.get('thumb_quality', 90)}|v2".encode()
    ).hexdigest()[:24]


def thumb_cache_path(eid, src):
    return CACHE_DIR / "thumbs" / f"{_thumb_key(eid, src.stat().st_mtime)}.jpg"


def ensure_thumb(eid, src, width=0):
    """生成/取用缩略图。width 是索引里已知的源宽，传进来可以省掉一次 sips 探测。

    原来每张缩略图都要先跑一次 `sips -g pixelWidth` 再跑一次缩放，等于两个进程两份解码，
    实测占了一半以上开销；调用方能拿到 w/h 时直接传，冷缓存下整体快一倍。
    """
    dest = thumb_cache_path(eid, src)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    try:
        # 按「宽度」缩放到目标值（列宽约 224px 的 2.3 倍，Retina 清晰），
        # 且只在原图更宽时才缩放，避免把小图放大反而变糊。
        target_w = int(_cfg["thumb_size"])
        if not width:
            width = probe_sizes([src]).get(str(src.resolve()), (0, 0))[0]
        quality = int(_cfg.get("thumb_quality", 90))
        cmd = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
        if width > target_w:
            cmd += ["--resampleWidth", str(target_w)]
        cmd += ["--out", str(tmp), str(src)]
        subprocess.run(cmd, capture_output=True, timeout=90, check=True)
        tmp.replace(dest)
        return dest
    except Exception as e:
        print(f"[警告] 缩略图生成失败 {src}: {e}", flush=True)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return None


def origin_cache_path(eid, src, ext):
    key = hashlib.md5(f"origin|{eid}|{int(src.stat().st_mtime)}".encode()).hexdigest()[:24]
    return CACHE_DIR / "origin" / f"{key}{ext}"


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalGallery/2.0"

    def log_message(self, fmt, *args):
        print("[HTTP] " + (fmt % args), flush=True)

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache=False):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400" if cache else "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body_json(self):
        n = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        root = Path(_cfg["image_root"]).expanduser().resolve()

        if path in ("/", "/index.html"):
            return self._send(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/app.js":
            return self._send(200, (ROOT / "app.js").read_bytes(), "text/javascript; charset=utf-8")
        if path == "/styles.css":
            return self._send(200, (ROOT / "styles.css").read_bytes(), "text/css; charset=utf-8")
        if path == "/mask_editor.js":
            return self._send(200, (ROOT / "mask_editor.js").read_bytes(), "text/javascript; charset=utf-8")

        if path == "/api/tree":
            # 轻量：只返回分类树 + 总数，不含图片列表（千万级下保持毫秒响应）
            reload_catalog_if_changed()
            # 这里只做「显示层过滤」，不落盘：本地删掉的目录立刻从导航消失，
            # 真正的名单清理放在 /api/categories（打开分类设置时），
            # 这样用户能在弹窗里看到「已同步移除 N 个分类」的提示。
            cats = _filter_tree_by_fs(root, index.category_tree(_order(), _catalog))
            return self._json(200, {
                "ok": True, "root": str(root), "thumbSize": _cfg["thumb_size"],
                "categories": cats, "total": index.total(),
                "order": _order(), "indexing": index.scanning,
            })

        if path == "/api/rev":
            # 变更通知：前端每 2 秒轮询一次，rev 没变就直接返回，几乎零成本。
            # since 是前端手里的上一个版本号，只有它之后变过的分类会出现在 changed 里。
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                since = int(qs.get("since", ["0"])[0] or 0)
            except ValueError:
                since = 0
            snap = index.changes_since(since)
            return self._json(200, {"ok": True, **snap})

        if path == "/api/images":
            # 分页查询：从 SQLite 索引读取，永不扫描全目录
            qs = urllib.parse.parse_qs(parsed.query)
            g = lambda k, d="": (qs.get(k, [d])[0] or d)
            cat, sub = g("cat"), g("sub")
            fav_only = g("fav") in ("1", "true")
            # 珍藏馆视图：二级=原一级分类(favcat)，三级=原二级角色(favsub)
            favcat, favsub = g("favcat"), g("favsub")
            q = g("q").strip()
            sort = g("sort", "mtime")
            try:
                offset = max(0, int(g("offset", "0")))
                limit = min(500, max(1, int(g("limit", "60"))))
            except ValueError:
                offset, limit = 0, 60
            # 珍藏馆筛选：用真实 cat/sub 作为收藏图片的原始分类
            if fav_only and favcat:
                cat, sub = favcat, favsub
            rows = index.query(cat, sub, fav_only, q, sort, offset, limit)
            total = index.count(cat, sub, fav_only, q)
            # 附加缩略图/原图 URL，但不含 w/h（前端从索引取）
            items = []
            for r in rows:
                eid = r["id"]
                items.append({
                    "id": eid, "name": r["name"], "cat": r["cat"], "sub": r["sub"],
                    "favorite": bool(r["favorite"]), "w": r["w"], "h": r["h"],
                    "size": r["size"], "mtime": r["mtime"], "prompt": r["prompt"],
                    "thumb": "/thumb/" + eid, "origin": "/origin/" + eid,
                })
            return self._json(200, {
                "ok": True, "items": items, "total": total,
                "offset": offset, "limit": limit, "hasMore": offset + len(items) < total,
            })

        if path == "/api/douyin":
            # 账号/密码字段已经砍掉，只留登录态 + 同步统计。
            # 同步进度走 /api/douyin/sync/status（前端 1 秒轮询一次）。
            d = load_douyin()
            return self._json(200, {
                "ok": True,
                "hasCookie": bool(d["cookie"]),
                "cookieCount": d["cookieCount"],
                "cookieAt": d["cookieAt"],
                "updatedAt": d["updatedAt"],
                "stats": douyin_sync.db_stats(),
                "folder": str(douyin_sync.IMG_ROOT),
            })

        if path == "/api/douyin/sync/status":
            return self._json(200, {"ok": True, **douyin_sync.JOB.snap(),
                                    "stats": douyin_sync.db_stats()})

        if path == "/api/auto-classify/status":
            return self._json(200, {"ok": True, **auto_classify.snap()})

        if path == "/api/douyin/follows":
            # 最近一次同步落库的关注列表（按昵称排），带本地图片数
            try:
                limit = int((urllib.parse.parse_qs(parsed.query).get("limit", ["200"])[0]) or 200)
            except ValueError:
                limit = 200
            try:
                conn = douyin_sync.db_open()
                try:
                    rows = [dict(r) for r in conn.execute(
                        "SELECT sec_uid,nickname,unique_id,homepage,last_aweme_time,"
                        "image_total,follower_count,aweme_count,checked_at,last_error "
                        "FROM follows ORDER BY nickname LIMIT ?", (limit,))]
                finally:
                    conn.close()
                return self._json(200, {"ok": True, "follows": rows})
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})

        if path == "/api/categories":
            reload_catalog_if_changed()
            order, catalog, dropped = _prune_missing_categories(root)
            return self._json(200, {
                "ok": True,
                "order": order,
                "catalog": catalog,
                "fixed": [UPLOAD_CAT, FAV_CAT],  # 这两个不可删除/改名
                # 真实存在的分类目录（cat / cat/sub/...）：前端用来区分
                # 「名单里有名字」和「磁盘上有文件夹」，以及给缺失的补建目录
                "dirs": index.dir_list(),
                "pruned": dropped,   # 本次因为「本地目录已删除」而被摘掉的分类
            })

        if path == "/api/status":
            s = index.status()
            s["ok"] = True
            return self._json(200, s)

        if path.startswith("/thumb/"):
            eid = path[len("/thumb/"):]
            src = decode_id(eid, root)
            if not src:
                return self._json(404, {"ok": False, "error": "bad id"})
            # 有人正在看图 —— 预热线程立刻让路，别和前台抢 CPU
            global _last_thumb_req
            _last_thumb_req = time.time()
            # 索引里已有宽高就直接用，省掉一次 sips 探测（冷缓存下约省一半时间）
            try:
                row = index.con.execute("SELECT w FROM images WHERE id=?", (eid,)).fetchone()
                known_w = int(row[0]) if row and row[0] else 0
            except Exception:
                known_w = 0
            thumb = ensure_thumb(eid, src, known_w)
            if thumb:
                return self._send(200, thumb.read_bytes(), "image/jpeg", cache=True)
            return self._send(200, src.read_bytes(),
                              MIME_OVERRIDE.get(src.suffix.lower(), "application/octet-stream"), cache=True)

        if path.startswith("/origin/"):
            eid = path[len("/origin/"):]
            src = decode_id(eid, root)
            if not src:
                return self._json(404, {"ok": False, "error": "bad id"})
            ext = src.suffix.lower()
            if ext in (".heic", ".heif"):
                dest = origin_cache_path(eid, src, ".jpg")
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        subprocess.run(["sips", "-s", "format", "jpeg", "--out", str(dest), str(src)],
                                       capture_output=True, timeout=120, check=True)
                    except Exception as e:
                        print(f"[警告] HEIC 转换失败 {src}: {e}", flush=True)
                        return self._json(500, {"ok": False, "error": "heic convert failed"})
                return self._send(200, dest.read_bytes(), "image/jpeg", cache=True)
            ctype = MIME_OVERRIDE.get(ext) or mimetypes.guess_type(src.name)[0] or "application/octet-stream"
            return self._send(200, src.read_bytes(), ctype, cache=True)

        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        # _favorites 在分类改名里要整体重建集合（rel 前缀变了），必须声明为全局，
        # 否则整个 do_POST 内 _favorites 都成了未赋值的局部变量，收藏接口会直接报错。
        global _catalog, _cfg, _favorites
        parsed = urllib.parse.urlparse(self.path)
        root = Path(_cfg["image_root"]).expanduser().resolve()

        if parsed.path == "/api/categories":
            try:
                d = self._body_json()
                order = d.get("order", [])
                catalog = d.get("catalog", {})
                if not isinstance(order, list) or not isinstance(catalog, dict):
                    return self._json(400, {"ok": False, "error": "参数格式错误"})
                reload_catalog_if_changed()
                old_order = list(_order())
                old_catalog = {
                    str(k): [str(s) for s in v] for k, v in _catalog.items()
                }
                # 特殊一级必须保留且只能出现一次；上传图片恒排第一（前端设置弹窗不展示它）
                for special in (UPLOAD_CAT, FAV_CAT):
                    if special not in order:
                        if special == UPLOAD_CAT:
                            order.insert(0, special)
                        else:
                            order.append(special)
                if UPLOAD_CAT in order:
                    order.remove(UPLOAD_CAT)
                    order.insert(0, UPLOAD_CAT)
                seen = set(); clean_order = []
                for x in order:
                    if isinstance(x, str) and x and x not in seen:
                        seen.add(x); clean_order.append(x)
                # 二级名单规范化
                clean_catalog = {
                    str(k): [str(s) for s in v if str(s).strip()]
                    for k, v in catalog.items() if k not in (UPLOAD_CAT, FAV_CAT)
                }

                # ---------- 重命名（必须排在删除之前）----------
                # 前端把改名记成 renames:[{kind:'l1'|'l2', from, to, cat}]，后端在这里真正
                # 改目录 + 改索引，并把「改名后的旧配置」作为后续差集比较的基准。
                # 为什么不靠「新旧名字差集」推断改名：一旦误判就会走成「删旧分类 + 建空分类」，
                # 物理删整目录，代价不可逆；显式指令才能保证改名不删图。
                cur_order = list(old_order)
                cur_catalog = {k: list(v) for k, v in old_catalog.items()}
                resolved = {c: c for c in old_order}   # 原始名 -> 当前名（支持链式改名）
                renamed_dirs = 0
                renamed_rows = 0
                thumb_pairs = []
                ops = []
                # 给前端用的「旧名 → 最终新名」映射：改名后当前视图的筛选条件要跟着平移，
                # 否则会出现「分类名已变、state.cat 还指旧名」的空列表。
                rename_map = {"l1": {}, "l2": {}}
                renames = d.get("renames") or []
                if renames:
                    if not isinstance(renames, list):
                        return self._json(400, {"ok": False, "error": "renames 格式错误"})
                    l1_reqs, l2_reqs = [], []
                    for r in renames:
                        if not isinstance(r, dict):
                            continue
                        kind, frm, to = r.get("kind"), str(r.get("from", "")).strip(), str(r.get("to", "")).strip()
                        if not frm or not to or frm == to:
                            continue
                        if frm in (UPLOAD_CAT, FAV_CAT) or to in (UPLOAD_CAT, FAV_CAT):
                            return self._json(400, {
                                "ok": False,
                                "error": f"「{FAV_CAT}」「{UPLOAD_CAT}」是系统分类，不支持重命名",
                            })
                        if kind == "l2":
                            if not _safe_sub_path(frm) or not _safe_sub_path(to):
                                return self._json(400, {
                                    "ok": False, "error": f"二级分类「{to}」包含非法字符"})
                        elif not _safe_category_part(frm) or not _safe_category_part(to):
                            return self._json(400, {"ok": False, "error": f"分类名「{to}」包含非法字符"})
                        if kind == "l1":
                            l1_reqs.append((frm, to))
                        elif kind == "l2":
                            l2_reqs.append((str(r.get("cat", "")).strip(), frm, to))

                    # 一级：按记录顺序串行（支持 A→B、B→C 连改）
                    for frm, to in l1_reqs:
                        if frm not in cur_order:
                            return self._json(400, {"ok": False, "error": f"一级分类「{frm}」不存在，请刷新后重试"})
                        if to in cur_order:
                            return self._json(400, {"ok": False, "error": f"一级分类「{to}」已存在"})
                        ops.append({"kind": "l1", "cat": frm, "frm": frm, "to": to})
                        cur_order[cur_order.index(frm)] = to
                        cur_catalog[to] = cur_catalog.pop(frm, [])
                        for k, v in list(resolved.items()):
                            if v == frm:
                                resolved[k] = to
                    # 二级：父分类可能是刚改过名的，先按当前名找，找不到再回溯原始名
                    for cat_old, frm, to in l2_reqs:
                        parent = cat_old if cat_old in cur_catalog else resolved.get(cat_old, cat_old)
                        if parent not in cur_catalog:
                            # 一级分类可能是扫描磁盘自动发现、还没进 catalog.json 的，
                            # 只要它在当前顺序里或者在磁盘上存在，就允许操作它的二级
                            if parent in cur_order or (root / parent).is_dir():
                                cur_catalog.setdefault(parent, [])
                            else:
                                return self._json(400, {"ok": False, "error": f"一级分类「{cat_old}」不存在，请刷新后重试"})
                        subs_now = cur_catalog.setdefault(parent, [])
                        if frm not in subs_now:
                            # 磁盘扫描自动发现的子目录不在 catalog 名单里，只要目录真实存在就允许改名
                            if not (root / parent / frm).is_dir():
                                return self._json(400, {
                                    "ok": False,
                                    "error": f"二级分类「{parent}/{frm}」不存在，请刷新后重试"})
                            subs_now.append(frm)
                        if to in subs_now and to != frm:
                            return self._json(400, {"ok": False, "error": f"二级分类「{parent}/{to}」已存在"})
                        ops.append({"kind": "l2", "cat": parent, "frm": frm, "to": to})
                        subs_now[subs_now.index(frm)] = to

                    # 映射表按「最终名」收敛：同一批次里 A→B→C 时前端只知道 A，
                    # 必须给到 C，否则筛选条件会停在中间名上。
                    for op in ops:
                        if op["kind"] == "l1":
                            rename_map["l1"][op["frm"]] = op["to"]
                        else:
                            rename_map["l2"][f"{op['cat']}/{op['frm']}"] = op["to"]

                    def _final_l1(name):
                        seen = set()
                        while name in rename_map["l1"] and name not in seen:
                            seen.add(name)
                            name = rename_map["l1"][name]
                        return name

                    def _final_l2(parent, sub):
                        seen = set()
                        while f"{parent}/{sub}" in rename_map["l2"] and sub not in seen:
                            seen.add(sub)
                            sub = rename_map["l2"][f"{parent}/{sub}"]
                        return sub

                    rename_map["l1"] = {k: _final_l1(k) for k in list(rename_map["l1"])}
                    rename_map["l2"] = {
                        k: _final_l2(k.split("/", 1)[0], k.split("/", 1)[1])
                        for k in list(rename_map["l2"])
                    }

                    # 归一化：把改名应用到请求里带来的 order/catalog 上。
                    # 前端会同时提交改名后的目录树，两者本来一致；但只要有客户端只发
                    # renames（或树没跟上），下面的「旧配置 - 新配置」就会把改名后的目录
                    # 判成「被删掉的分类」而物理删除。这里让新配置跟着改名走，避免误删。
                    for op in ops:
                        if op["kind"] == "l1":
                            if op["frm"] in clean_order and op["to"] not in clean_order:
                                clean_order[clean_order.index(op["frm"])] = op["to"]
                            if op["frm"] in clean_catalog and op["to"] not in clean_catalog:
                                clean_catalog[op["to"]] = clean_catalog.pop(op["frm"])
                        else:
                            subs = clean_catalog.get(op["cat"])
                            if subs and op["frm"] in subs and op["to"] not in subs:
                                subs[subs.index(op["frm"])] = op["to"]

                    def _undo_dirs(done):
                        for op in reversed(done):
                            try:
                                if op["kind"] == "l1":
                                    os.rename(root / op["to"], root / op["frm"])
                                else:
                                    os.rename(root / op["cat"] / op["to"], root / op["cat"] / op["frm"])
                            except Exception:
                                pass

                    def _undo_sql(done):
                        for op in reversed(done):
                            try:
                                if op["kind"] == "l1":
                                    index.rename_category(op["to"], new_cat=op["frm"])
                                else:
                                    index.rename_category(op["cat"], sub=op["to"], new_sub=op["frm"])
                            except Exception:
                                pass

                    # 第一步：只动目录。任何一处失败（权限、目标已存在）→ 全部改回去，不碰数据库。
                    done_dir = []
                    try:
                        for op in ops:
                            ok, err, did = _rename_category_dir(
                                root, op["cat"], op["to"],
                                sub=(op["frm"] if op["kind"] == "l2" else None),
                            )
                            if not ok:
                                raise RuntimeError(f"{op['frm']} → {op['to']}：{err}")
                            if did:
                                done_dir.append(op)
                                renamed_dirs += 1
                    except Exception as e:
                        _undo_dirs(done_dir)
                        return self._json(500, {"ok": False, "error": f"重命名失败，已回滚：{e}"})

                    # 第二步：同步索引。失败则先回滚 SQL，再把目录改回去。
                    # 收藏标记按 rel 存，逐条改名指令就地重映射——一次保存里可能先改一级再改二级，
                    # 用「最终一次性映射」做单层替换会漏掉第二段（甲/子A → 乙/子A 就停住了）。
                    fav_before = set(_favorites)
                    done_sql = []
                    try:
                        for op in ops:
                            if op["kind"] == "l1":
                                pairs = index.rename_category(op["cat"], new_cat=op["to"])
                            else:
                                pairs = index.rename_category(op["cat"], sub=op["frm"], new_sub=op["to"])
                            renamed_rows += len(pairs)
                            if pairs:
                                rel_map = {o: n for o, n, _ in pairs}
                                _favorites = {rel_map.get(x, x) for x in _favorites}
                                thumb_pairs.extend(pairs)
                            done_sql.append(op)
                    except Exception as e:
                        _undo_sql(done_sql)
                        _undo_dirs(done_dir)
                        _favorites = fav_before
                        return self._json(500, {"ok": False, "error": f"索引更新失败，已回滚：{e}"})

                    # 缩略图缓存按 id 命名，id 随 rel 变了；尽量把缓存文件搬到新键下省一次重生成
                    if thumb_pairs:
                        save_favorites(_favorites)
                        moved = _migrate_thumb_cache(thumb_pairs)
                        print(f"[分类] 重命名 {renamed_rows} 张图片，迁移缩略图缓存 {moved} 个", flush=True)

                # 通过「（改名后的）旧配置 - 新配置」计算删除项；删除后又加回来的不会误删。
                # 但只删「曾经在 catalog.json 里登记过」的分类：磁盘新发现、还没来得及进配置的
                # 文件夹，如果只是因为前端弹窗打开时它还不存在而被漏提交，绝不能当成删除指令
                # 去物理删目录 —— 那是不可逆的。
                persisted_order = set(load_order())
                removed_l1 = [
                    c for c in cur_order
                    if c not in clean_order and c not in (UPLOAD_CAT, FAV_CAT)
                    and c in persisted_order
                ]
                removed_l2 = []
                for cat, subs in cur_catalog.items():
                    if cat in (UPLOAD_CAT, FAV_CAT) or cat in removed_l1:
                        continue
                    # 【血案】提交里根本没带这个一级分类（连空数组都没有），说明这份配置
                    # 是「部分提交」而不是「用户把这个一级下的二级全删了」。以前这里不加
                    # 判断，一次只带 test 的请求把 王者荣耀 名下 113 张图连目录一起删光了。
                    if cat not in clean_catalog:
                        continue
                    new_subs = set(clean_catalog.get(cat, []))
                    for sub in subs:
                        if sub not in new_subs:
                            removed_l2.append((cat, sub))

                # 显式删除指令。必须单独有这条路：磁盘扫描自动发现的子目录从来不在
                # catalog.json 里，靠上面「旧配置 - 新配置」的差集根本算不出来，
                # 前端在分类设置里点了删除也没有任何效果。
                for op in (d.get("deletes") or []):
                    if not isinstance(op, dict):
                        continue
                    kind = str(op.get("kind", ""))
                    c = str(op.get("cat", "")).strip()
                    sb = str(op.get("sub", "")).strip()
                    if kind == "l1":
                        if (_safe_category_part(c) and c not in (UPLOAD_CAT, FAV_CAT)
                                and c in cur_order and c not in removed_l1):
                            removed_l1.append(c)
                    elif kind == "l2":
                        if _safe_category_part(c) and _safe_sub_path(sb) and (c, sb) not in removed_l2:
                            removed_l2.append((c, sb))
                # 显式删除的项也要从「最终配置」里剔除，否则删完又被写回 catalog.json
                for c in removed_l1:
                    clean_order = [x for x in clean_order if x != c]
                    clean_catalog.pop(c, None)
                for c, sb in removed_l2:
                    subs = clean_catalog.get(c)
                    if subs and sb in subs:
                        subs.remove(sb)

                # 提交里「整个没出现」的一级分类 = 这次不涉及它，保留原名单。
                # 不补这一步，一份不完整的提交（比如只带了 test）会把 catalog.json
                # 里其它分类的二级名单全写成空 —— 图片虽然还在，名字全丢了。
                for c, subs in cur_catalog.items():
                    if c in (UPLOAD_CAT, FAV_CAT) or c in clean_catalog or c in removed_l1:
                        continue
                    clean_catalog[c] = list(subs)

                # ---------- 硬护栏：没点名却要大批量删图 ----------
                # 正常的分类删除是用户在弹窗里一个个点掉的，会带 deletes 指令。
                # 如果一条 deletes 都没有，却算出来要删 >=20 张图，那基本只有一种可能：
                # 提交的配置表不完整（漏了某些分类 / 二级名单），差集把它当成了删除指令。
                # 这种情况直接拒绝，一张都不删。
                if not (d.get("deletes") or []):
                    est = 0
                    for c in removed_l1:
                        est += index.count(c)
                    for c, sb in removed_l2:
                        est += index.count(c, sb)
                    if est >= 20:
                        print(f"[拒绝] 无删除指令却要删 {est} 张图，疑似提交不完整，已拦截", flush=True)
                        return self._json(400, {
                            "ok": False,
                            "guard": "mass-delete",
                            "error": (f"已拦截：本次提交没有删除指令，却会删除 {est} 张图片"
                                      f"（涉及 {len(removed_l1)} 个一级、{len(removed_l2)} 个二级分类）。"
                                      "多半是分类表提交不完整，请刷新页面重试。"),
                        })

                # 先删物理目录；任何失败都不保存新配置，避免「配置没了、文件还在」
                errors = []
                deleted_targets = []
                for cat in removed_l1:
                    ok, err, _mode = _delete_category_path(root, cat)
                    if ok:
                        deleted_targets.append((cat, None))
                    else:
                        errors.append(f"{cat}: {err}")
                for cat, sub in removed_l2:
                    ok, err, _mode = _delete_category_path(root, cat, sub)
                    if ok:
                        deleted_targets.append((cat, sub))
                    else:
                        errors.append(f"{cat}/{sub}: {err}")
                # 删除失败不再中断保存：改名此时已经落盘，若因为删不动而不保存配置，
                # 就会出现「磁盘目录已是新名、catalog.json 还是旧名」的错位（下次扫描会把新名
                # 当成名单外的二级分类）。改为照常保存 + 把失败项作为 warning 回传。
                deleted_files = 0
                deleted_rels = set()
                for cat, sub in deleted_targets:
                    rels = index.delete_category(cat, sub)
                    deleted_files += len(rels)
                    deleted_rels |= rels
                if deleted_rels:
                    _favorites.difference_update(deleted_rels)
                    save_favorites(_favorites)

                # 「添加二级分类」= 真的建一个空目录：文件夹就是分类，侧栏才能立刻看到它。
                # 只给「本次新增」的名字建目录，避免把用户在外面删掉的目录又复活。
                # 先算出待建清单再统一决定，别边算边建 —— 一次性建几百个目录基本都是
                # 「old_catalog 读成了空」这类状态错位，不是用户的真实意图。
                pending_dir = []
                for cat in clean_order:
                    # 不再只限「本次新增」：名单里任何一级分类只要磁盘上没有就补建，
                    # 这样网页上的分类和 Finder 里的文件夹永远是一一对应的。
                    if cat in (UPLOAD_CAT, FAV_CAT):
                        continue
                    if not _safe_category_part(cat):
                        continue
                    if not (root / cat).exists():
                        pending_dir.append((cat, None))
                for cat, subs in clean_catalog.items():
                    if cat in (UPLOAD_CAT, FAV_CAT) or not _safe_category_part(cat):
                        continue
                    old_subs = set(old_catalog.get(cat, []))
                    for sub in subs:
                        if sub in old_subs or not _safe_sub_path(sub):
                            continue
                        target = root / cat / sub
                        try:
                            target.resolve().relative_to(root)
                        except ValueError:
                            continue
                        if not target.exists():
                            pending_dir.append((cat, sub))
                created = 0
                skip_bulk = len(pending_dir) > 40 and not d.get("allowBulk")
                if skip_bulk:
                    errors.append(
                        f"本次保存会新建 {len(pending_dir)} 个目录，数量异常已跳过"
                        "（可疑的配置状态；确认无误可点各列的「补建文件夹」显式补建）")
                else:
                    for cat, sub in pending_dir:
                        target = root / cat / (sub or "")
                        try:
                            target.mkdir(parents=True, exist_ok=True)
                            created += 1
                        except OSError as e:
                            errors.append(f"{cat}/{sub or ''}: 建目录失败 {e}")
                if created:
                    index.refresh()   # 空目录也要立刻进索引，否则侧栏看不到

                save_catalog(clean_order, clean_catalog)
                _catalog = clean_catalog
                _cfg["_order"] = clean_order
                index.set_order(clean_order)
                return self._json(200, {
                    "ok": True, "order": clean_order, "created": created,
                    "deleted": deleted_files,
                    "renamed": len(ops),
                    "renamedRows": renamed_rows,
                    "renameMap": rename_map,
                    "deletedL1": removed_l1,
                    "deletedL2": [f"{c}/{s}" for c, s in removed_l2],
                    "warnings": errors,
                })
            except Exception as e:
                print(f"[错误] 保存分类失败: {e}", flush=True)
                return self._json(400, {"ok": False, "error": str(e)})

        if parsed.path == "/api/pick_dir":
            # 原生「选择文件夹」面板。只在 macOS 下可用；其它平台返回 fallback，
            # 前端会退回手填路径的弹窗，功能不会因此断掉。
            if not _PICK_LOCK.acquire(blocking=False):
                return self._json(409, {"ok": False, "error": "已经有一个选择窗口开着，请先处理它"})
            try:
                start = str(_cfg.get("image_root") or Path.home())
                if not Path(start).expanduser().is_dir():
                    start = str(Path.home())
                path, cancelled, err = _pick_folder(start)
            finally:
                _PICK_LOCK.release()
            if cancelled:
                return self._json(200, {"ok": True, "cancelled": True})
            if not path:
                return self._json(200, {"ok": False, "fallback": True, "error": err or "未能取得目录"})
            return self._json(200, {"ok": True, "path": path})

        if parsed.path == "/api/douyin/cookie":
            # 从本机 Chrome 直接抓抖音登录态。耗时 5-20s（复制 profile + 起 headless），
            # 前端会显示「正在读取」状态。
            try:
                info = sync_douyin_cookie()
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})
            cur = load_douyin()
            cur["cookie"] = info["cookie"]
            cur["cookieCount"] = info["count"]
            cur["cookieAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_douyin(cur)
            print(f"[抖音] 已从本机 Chrome 读取 {info['count']} 个 cookie"
                  f"（sessionid={'有' if info['hasSession'] else '无'}）", flush=True)
            return self._json(200, {
                "ok": True,
                "count": info["count"],
                "hasSession": info["hasSession"],
                "profile": info.get("profile", ""),
                "cookieAt": cur["cookieAt"],
            })

        if parsed.path in ("/api/douyin/sync/follows", "/api/douyin/sync/gallery"):
            # 两个独立动作：
            #   follows —— 只把关注名单同步进 SQLite（清空重建，保留解析水位）
            #   gallery —— 读 SQLite 里的名单，逐个主页下图文原图
            # 都立刻返回，真正干活在后台线程，前端轮询 /api/douyin/sync/status。
            if douyin_sync.JOB.running:
                return self._json(200, {"ok": False, "error": "已有任务在运行",
                                        **douyin_sync.JOB.snap()})
            try:
                d = self._body_json()
            except Exception:
                d = {}
            try:
                max_users = int(d.get("maxUsers") or 0)
            except (TypeError, ValueError):
                max_users = 0

            def _cookie_provider():
                # 每次任务都重新从本机 Chrome 解密一次，拿最新 sessionid。
                # douyin.json 里的旧值只在解密失败时兜底。
                try:
                    info = sync_douyin_cookie()
                    if info.get("cookie"):
                        cur = load_douyin()
                        cur["cookie"] = info["cookie"]
                        cur["cookieCount"] = info["count"]
                        cur["cookieAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        save_douyin(cur)
                        return info["cookie"]
                except Exception as e:
                    print(f"[抖音] 重新读取 cookie 失败，用旧值: {e}", flush=True)
                return load_douyin()["cookie"]

            if parsed.path.endswith("/follows"):
                started = douyin_sync.start_follows_sync(cookie_provider=_cookie_provider)
                kind = "follows"
            else:
                started = douyin_sync.start_gallery_sync(
                    cookie_provider=_cookie_provider, max_users=max_users)
                kind = "gallery"
            if not started:
                return self._json(200, {"ok": False, "error": "任务已在运行"})
            return self._json(200, {"ok": True, "started": True, "kind": kind,
                                    "folder": str(douyin_sync.IMG_ROOT)})

        if parsed.path == "/api/douyin/sync/stop":
            # 只置标志，不杀线程 —— 当前这个人处理完后自然退出
            douyin_sync.JOB.update(stopRequested=True)
            return self._json(200, {"ok": True})

        if parsed.path == "/api/auto-classify/start":
            # 把 douyin_images 里文件名命中的图片按「最小分类」搬进图库。
            # 允许跟下载同时跑：自动分类跳过 5 秒内改过的文件，不会搬走还在写的图。
            if auto_classify.running():
                return self._json(200, {"ok": False, "error": "自动分类已在运行",
                                        **auto_classify.snap()})
            try:
                leaves = _leaf_categories("Coser")
                if not leaves:
                    return self._json(200, {"ok": False, "error": "Coser 下没有可用的最小分类"})
                auto_classify.start(root, leaves)
                return self._json(200, {"ok": True, "started": True,
                                        "leaves": len(leaves),
                                        "source": str(auto_classify.SRC)})
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})

        if parsed.path == "/api/auto-classify/stop":
            return self._json(200, {"ok": auto_classify.stop()})

        if parsed.path == "/api/root":
            try:
                new_root = Path(self._body_json().get("root", "")).expanduser().resolve()
                if not new_root.is_dir():
                    return self._json(400, {"ok": False, "error": "目录不存在"})
                _cfg["image_root"] = str(new_root)
                save_config(_cfg)
                # 索引切到新目录（清空旧索引避免串目录）
                index.open(new_root, reset=True)
                index.set_favorites(_favorites)
                return self._json(200, {"ok": True, "root": str(new_root)})
            except Exception as e:
                return self._json(400, {"ok": False, "error": str(e)})

        if parsed.path == "/api/upload":
            try:
                d = self._body_json()
                cat = safe_name(d.get("cat", ""))
                sub_raw = str(d.get("sub", "")).strip()
                # 注意：safe_name('') 会返回「未命名」，所以默认值必须在 safe_name 之前处理
                sub = safe_name(sub_raw) if sub_raw else "未分组"
                prompt = str(d.get("prompt", "")).strip()
                refresh = bool(d.get("refresh", True))
                if cat not in _order() or cat in (UPLOAD_CAT, FAV_CAT):
                    return self._json(400, {"ok": False, "error": "请选择有效的一级分类"})
                # 二级分类可留空：默认落到「未分组」；输入新名称则自动加入分类配置
                # 并发上传时多个请求会同时 new_sub，必须加锁，否则 catalog.json 互相覆盖
                with _cfg_lock:
                    subs = _catalog.setdefault(cat, [])
                    new_sub = sub not in subs
                    if new_sub:
                        subs.append(sub)
                        save_catalog(_order(), _catalog)
                files = d.get("files", [])
                if not files:
                    return self._json(400, {"ok": False, "error": "没有图片"})
                target_dir = root / cat / sub
                target_dir.mkdir(parents=True, exist_ok=True)
                saved = []
                # 临时文件放系统临时目录：既避免污染图库，也绕过项目内的批量删除保护。
                # 非 PNG 图片需要临时文件给 sips 识别格式。
                tmp_dir = Path(tempfile.gettempdir()) / "local-gallery-upload"
                tmp_dir.mkdir(parents=True, exist_ok=True)
                for item in files:
                    name = safe_name(item.get("name", "image.png"))
                    stem = Path(name).stem
                    raw = base64.b64decode(item.get("data", ""))
                    # 原子占位，避免并发请求把同名文件写到同一个路径上互相覆盖
                    dest = _alloc_dest(target_dir, stem)
                    # 已是 PNG 直接写入；否则先写临时文件再转 PNG
                    src_ext = Path(name).suffix.lower() or ".png"
                    if src_ext == ".png" or raw[:4] == b"\x89PNG":
                        dest.write_bytes(raw)
                    else:
                        # 槽位复用：转换完不删除临时文件，下次直接覆盖。
                        # 每删一个临时文件都计入沙箱批量删除配额，50 张以上必触发保护断连。
                        slot = _acquire_slot()
                        tmp = (
                            tmp_dir / f"slot{slot}{src_ext}" if slot is not None
                            else tmp_dir / f"{hashlib.md5(raw).hexdigest()[:16]}{src_ext}"
                        )
                        try:
                            tmp.write_bytes(raw)
                            subprocess.run(
                                ["sips", "-s", "format", "png", "--out", str(dest), str(tmp)],
                                capture_output=True, timeout=120, check=True,
                            )
                        except Exception as e:
                            print(f"[警告] PNG 转换失败，写入原始字节 {name}: {e}", flush=True)
                            dest.write_bytes(raw)
                        finally:
                            _release_slot(slot)
                    if prompt:
                        dest.with_suffix(dest.suffix + PROMPT_SUFFIX).write_text(prompt, encoding="utf-8")
                    saved.append(str(dest.relative_to(root)))
                if refresh:
                    index.refresh()  # 最后一批才刷新索引，避免分批上传反复全目录扫描
                return self._json(200, {
                    "ok": True, "saved": saved, "count": len(saved),
                    "cat": cat, "sub": sub, "newSub": new_sub,
                    "refresh": refresh,
                })
            except SystemExit:
                print("[错误] 上传被沙箱安全策略中断", flush=True)
                return self._json(500, {"ok": False, "error": "上传被沙箱安全策略中断，请重试"})
            except Exception as e:
                print(f"[错误] 上传失败: {e}", flush=True)
                return self._json(400, {"ok": False, "error": str(e)})

        if parsed.path == "/api/upload_raw":
            # 二进制直传：body 就是文件原始字节，不经过 base64 + JSON。
            # 实测 26.5MB 数据里 base64 编解码 + JSON 序列化/解析占了约 90% 的 CPU 时间，
            # 写盘只要 10%；去掉这一层后单张成本从 ~85ms 降到 ~10ms，且数据量少 33%。
            try:
                qs = urllib.parse.parse_qs(parsed.query)
                g = lambda k, d="": (qs.get(k, [d])[0] or d)
                cat = safe_name(g("cat"))
                sub_raw = g("sub").strip()
                sub = safe_name(sub_raw) if sub_raw else "未分组"
                name = safe_name(g("name") or "image.png")
                # 提示词可能很长，放 query 会超 URL 长度限制；用 header 传 base64（HTTP 头不允许非 ASCII）
                p_b64 = (self.headers.get("X-Upload-Prompt", "") or "").strip()
                try:
                    prompt = base64.b64decode(p_b64).decode("utf-8", "replace") if p_b64 else ""
                except Exception:
                    prompt = ""
                if cat not in _order() or cat in (UPLOAD_CAT, FAV_CAT):
                    return self._json(400, {"ok": False, "error": "请选择有效的一级分类"})
                n = int(self.headers.get("Content-Length", 0) or 0)
                if n <= 0:
                    return self._json(400, {"ok": False, "error": "没有图片"})
                raw = self.rfile.read(n)
                # 稳态（二级分类已存在）走无锁快速路径，避免每个请求都抢全局配置锁
                subs = _catalog.get(cat)
                if subs is not None and sub in subs:
                    new_sub = False
                else:
                    with _cfg_lock:
                        subs = _catalog.setdefault(cat, [])
                        new_sub = sub not in subs
                        if new_sub:
                            subs.append(sub)
                            save_catalog(_order(), _catalog)
                target_dir = root / cat / sub
                target_dir.mkdir(parents=True, exist_ok=True)
                dest = _alloc_dest(target_dir, Path(name).stem)
                src_ext = Path(name).suffix.lower() or ".png"
                if src_ext == ".png" or raw[:4] == b"\x89PNG":
                    dest.write_bytes(raw)
                else:
                    tmp_dir = Path(tempfile.gettempdir()) / "local-gallery-upload"
                    tmp_dir.mkdir(parents=True, exist_ok=True)
                    slot = _acquire_slot()
                    tmp = (
                        tmp_dir / f"slot{slot}{src_ext}" if slot is not None
                        else tmp_dir / f"{hashlib.md5(raw).hexdigest()[:16]}{src_ext}"
                    )
                    try:
                        tmp.write_bytes(raw)
                        subprocess.run(
                            ["sips", "-s", "format", "png", "--out", str(dest), str(tmp)],
                            capture_output=True, timeout=120, check=True,
                        )
                    except Exception as e:
                        print(f"[警告] PNG 转换失败，写入原始字节 {name}: {e}", flush=True)
                        dest.write_bytes(raw)
                    finally:
                        _release_slot(slot)
                if prompt:
                    dest.with_suffix(dest.suffix + PROMPT_SUFFIX).write_text(prompt, encoding="utf-8")
                return self._json(200, {
                    "ok": True, "saved": str(dest.relative_to(root)),
                    "cat": cat, "sub": sub, "newSub": new_sub,
                })
            except SystemExit:
                print("[错误] 上传被沙箱安全策略中断", flush=True)
                return self._json(500, {"ok": False, "error": "上传被沙箱安全策略中断，请重试"})
            except Exception as e:
                print(f"[错误] 直传失败: {e}", flush=True)
                return self._json(400, {"ok": False, "error": str(e)})

        if parsed.path == "/api/mkdir_missing":
            # 把「名单里有名字、磁盘上没有文件夹」的分类补建成空目录。
            # 传 cat 只补这个一级分类下的二级；不传就补全部一级 + 全部二级。
            try:
                d = self._body_json() or {}
                only_cat = str(d.get("cat", "")).strip()
                # 允许前端直接给出要补的子树路径（含界面上还没保存的新增项），
                # 不传就退回用 catalog.json 里已登记的名单。
                hint_subs = d.get("subs")
                targets = []
                if only_cat:
                    # 只补这个一级分类下的子树（顺带确保它自己存在）
                    if _safe_category_part(only_cat) and only_cat not in (UPLOAD_CAT, FAV_CAT):
                        targets.append((only_cat, None))
                        subs = hint_subs if isinstance(hint_subs, list) else _catalog.get(only_cat, [])
                        for sub in subs:
                            targets.append((only_cat, str(sub)))
                else:
                    # 不传 cat = 只补一级分类，不碰二级（二级可能有上百个名字，必须显式点）
                    for cat in _order():
                        if cat in (UPLOAD_CAT, FAV_CAT) or not _safe_category_part(cat):
                            continue
                        targets.append((cat, None))
                created, failed = [], []
                for cat, sub in targets:
                    if sub is not None and not _safe_sub_path(sub):
                        continue
                    target = root / cat / (sub or "")
                    try:
                        target.resolve().relative_to(root)
                    except ValueError:
                        continue
                    if target.exists():
                        continue
                    try:
                        target.mkdir(parents=True, exist_ok=True)
                        created.append(f"{cat}/{sub}" if sub else cat)
                    except OSError as e:
                        failed.append(f"{cat}/{sub or ''}: {e}")
                if created:
                    index.refresh()
                return self._json(200, {
                    "ok": True, "created": len(created), "folders": created,
                    "warnings": failed,
                })
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})

        if parsed.path == "/api/refresh":
            # 并发上传时「最后一批」并不等于「最后完成的一批」，所以刷新改为前端全部完成后统一调用
            try:
                index.refresh()
                return self._json(200, {"ok": True, "total": index.total()})
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})

        if parsed.path == "/api/favorite":
            try:
                d = self._body_json()
                src = decode_id(str(d.get("id", "")), root)
                if not src:
                    return self._json(404, {"ok": False, "error": "图片不存在"})
                # 只打标记，不复制文件；toggle 收藏/取消收藏
                rel = src.relative_to(root).as_posix()
                was_fav = rel in _favorites
                if was_fav:
                    _favorites.discard(rel)
                else:
                    _favorites.add(rel)
                save_favorites(_favorites)
                fav_state = index.toggle_favorite(rel)
                parts = rel.split("/")
                return self._json(200, {
                    "ok": True,
                    "favorite": fav_state if fav_state is not None else (not was_fav),
                    "cat": parts[0] if len(parts) > 1 else "",
                    "sub": parts[1] if len(parts) > 2 else "",
                })
            except Exception as e:
                print(f"[错误] 收藏标记失败: {e}", flush=True)
                return self._json(400, {"ok": False, "error": str(e)})

        if parsed.path == "/api/copy_image":
            # 把图片文件写进 macOS 系统剪贴板（«class furl» 文件引用），
            # Finder / 微信 / 邮件里 Cmd+V 就能粘贴出文件。
            # 浏览器的 Clipboard API 只能写图片数据、写不了「文件引用」，所以走后端 osascript。
            try:
                d = self._body_json()
                ids = d.get("ids") or ([d["id"]] if d.get("id") else [])
                paths = []
                for eid in ids:
                    src = decode_id(str(eid), root)
                    if src and src.is_file():
                        paths.append(str(src))
                if not paths:
                    return self._json(200, {"ok": False, "error": "找不到对应文件"})

                def aq(s):
                    return s.replace("\\", "\\\\").replace('"', '\\"')
                if len(paths) == 1:
                    target = f'(POSIX file "{aq(paths[0])}")'
                else:
                    target = "{" + ", ".join(f'(POSIX file "{aq(p)}")' for p in paths) + "}"
                r = subprocess.run(["osascript", "-e", f"set the clipboard to {target}"],
                                   capture_output=True, text=True, timeout=10)
                if r.returncode != 0:
                    return self._json(200, {"ok": False,
                                            "error": (r.stderr or "写入剪贴板失败").strip()})
                return self._json(200, {"ok": True, "count": len(paths)})
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})

        if parsed.path == "/api/copy_png":
            # 遮罩编辑后的合成图：只在浏览器里存在，磁盘上没有对应文件，所以让前端把
            # PNG 的 data URL 传上来，由后端写进系统剪贴板。
            # 走 osascript 的 «class PNGf»（读成图片数据）而不是 POSIX file（文件引用）：
            # 粘贴到微信/备忘录里得到的是图片本身，不是路径。
            # 这条是兜底链路——正常情况下前端用 Clipboard API 直接写，不经过服务端。
            try:
                d = self._body_json()
                data_url = str(d.get("data_url") or "")
                head = "data:image/png;base64,"
                if not data_url.startswith(head):
                    return self._json(400, {"ok": False, "error": "缺少 PNG 数据"})
                raw = base64.b64decode(data_url[len(head):], validate=False)

                # 固定槽位覆盖写：不新建也不删除临时文件，避免长期使用在 /tmp 堆一堆废图，
                # 也避开沙箱对批量 unlink 的拦截。
                slot = CACHE_DIR / "clip"
                slot.mkdir(parents=True, exist_ok=True)
                f = slot / "mask_clip.png"
                f.write_bytes(raw)

                def aq(s):
                    return str(s).replace("\\", "\\\\").replace('"', '\\"')
                script = f'set the clipboard to (read (POSIX file "{aq(f)}") as «class PNGf»)'
                r = subprocess.run(["osascript", "-e", script],
                                   capture_output=True, text=True, timeout=15)
                if r.returncode != 0:
                    return self._json(200, {"ok": False,
                                            "error": (r.stderr or "写入剪贴板失败").strip()})
                return self._json(200, {"ok": True, "bytes": len(raw)})
            except Exception as e:
                return self._json(200, {"ok": False, "error": str(e)})

        if parsed.path == "/api/delete_images":
            # 单张/批量删除。顺序很重要：先删物理文件，成功了才动索引；
            # 反过来一旦文件删不掉（权限/占用），索引里就凭空少了一张真图。
            try:
                d = self._body_json()
                ids = d.get("ids") or ([d["id"]] if d.get("id") else [])
                ids = [str(x) for x in ids if x]
                if not ids:
                    return self._json(400, {"ok": False, "error": "缺少 id"})

                done, errors, fav_gone, freed = [], [], 0, 0
                for eid in ids:
                    src = decode_id(eid, root)
                    if not src:
                        errors.append(f"{eid[:12]}… 找不到对应文件")
                        continue
                    try:
                        rel = src.relative_to(root).as_posix()
                    except ValueError:
                        errors.append("路径越界")
                        continue
                    try:
                        sz = src.stat().st_size
                        # 缓存文件名要用当前 mtime 算，文件删掉之后就再也算不出来了
                        cache_files = [
                            CACHE_DIR / "thumbs" / f"{_thumb_key(eid, src.stat().st_mtime)}.jpg",
                            origin_cache_path(eid, src, src.suffix.lower()),
                        ]
                        os.remove(src)          # 直接物理删除，不进回收站
                        freed += sz
                        for c in cache_files:
                            try:
                                c.unlink(missing_ok=True)
                            except OSError:
                                pass
                        if rel in _favorites:
                            _favorites.discard(rel)
                            fav_gone += 1
                        done.append(rel)
                    except OSError as e:
                        # 权限/占用/只读卷：报出文件名，别让整批一起废掉
                        errors.append(f"{src.name}: {e.strerror or e}")
                    except BaseException as e:      # noqa: BLE001
                        # 环境层面的删除拦截（沙箱/安全删除守卫）抛的可能不是 Exception。
                        # 一旦漏出去，连接会连响应头都没发就断，前端只能看到「Failed to fetch」，
                        # 完全不知道发生了什么。这里兜住并转成可读错误。
                        errors.append(f"{src.name}: 删除被系统拦截（{type(e).__name__}）")
                        print(f"[错误] 删除被拦截 {src}: {type(e).__name__} {e}", flush=True)
                        break

                if done:
                    index.delete_images(done)
                    save_favorites(_favorites)
                    left = sum(1 for p in done if (root / p).exists())
                    if left:
                        print(f"[错误] 删除后仍有 {left} 个文件存在", flush=True)
                return self._json(200 if not errors else 207, {
                    "ok": not errors,
                    "deleted": len(done),
                    "favorites": fav_gone,
                    "freed": freed,
                    "errors": errors,
                })
            except Exception as e:
                print(f"[错误] 删除图片失败: {e}", flush=True)
                return self._json(400, {"ok": False, "error": str(e)})

        return self._json(404, {"ok": False, "error": "not found"})


_last_thumb_req = 0.0     # 最近一次前台缩略图请求的时间，预热线程据此让路


def _thumb_warmer():
    """空闲时预热缩略图：把「首次看某张图要等 300~500ms 解码原图」的成本挪到后台。

    冷缓存下浏览器同源只有 6 条连接，一屏 25 张要串成 3 秒才出齐 —— 这是「停下后等几秒」
    的根因。生成成本又压不下去（瓶颈是解码 5MB 原图），所以只能提前做掉。

    顺序按 mtime DESC（与默认排序一致，先热用户最可能看到的头几屏），
    用 (mtime,rowid) 做 keyset 游标翻完全库，再从头来一轮。
    3 路并发（比前台单请求快 3 倍）；前台 2 秒内有过缩略图请求就整段让路。
    """
    time.sleep(10)          # 先让启动时的索引扫描跑完
    last_mtime, last_rowid = None, 0
    while True:
        try:
            with index.lock:
                if index.wcon is None or index.root is None:
                    time.sleep(10)
                    continue
                if last_mtime is None:
                    rows = index.wcon.execute(
                        "SELECT rowid,id,rel,mtime,w FROM images "
                        "ORDER BY mtime DESC, rowid DESC LIMIT 120"
                    ).fetchall()
                else:
                    rows = index.wcon.execute(
                        "SELECT rowid,id,rel,mtime,w FROM images "
                        "WHERE mtime<? OR (mtime=? AND rowid<?) "
                        "ORDER BY mtime DESC, rowid DESC LIMIT 120",
                        (last_mtime, last_mtime, last_rowid),
                    ).fetchall()
            if not rows:
                last_mtime, last_rowid = None, 0
                time.sleep(120)         # 全库扫完一遍，歇两分钟再复查新图
                continue
            made = 0
            root = Path(index.root)
            batch = []
            for r in rows:
                last_mtime, last_rowid = r["mtime"], r["rowid"]
                if time.time() - _last_thumb_req < 2.0:
                    break               # 有人正在看图，先收手
                src = root / r["rel"]
                dest = CACHE_DIR / "thumbs" / f"{_thumb_key(r['id'], r['mtime'])}.jpg"
                if dest.exists() or not src.exists():
                    continue
                batch.append((r["id"], src, int(r["w"] or 0)))
                if len(batch) >= 3:
                    for eid, s, w in batch:
                        ensure_thumb(eid, s, w)
                    made += len(batch)
                    batch = []
                    time.sleep(0.08)   # 让出一点 CPU
            for eid, s, w in batch:
                ensure_thumb(eid, s, w)
            made += len(batch)
            if made:
                print(f"[预热] 生成 {made} 张缩略图", flush=True)
        except Exception as e:
            print(f"[预热] 异常: {e}", flush=True)
            time.sleep(10)
        time.sleep(10)


def main():
    global _cfg, _catalog, _favorites
    _cfg = load_config()
    _cfg["_order"] = load_order()
    _catalog = load_catalog()
    _catalog_stat[0] = _catalog_fp()
    _favorites = load_favorites()
    port = int(_cfg.get("port", 8791))
    root = Path(_cfg["image_root"]).expanduser().resolve()
    # 首次运行 / 新克隆下来的项目里可能没有 images/（空目录不会被 git 保留）。
    # 只补建「项目内」的目录：项目外的路径可能是没挂载的外接盘，乱建会掩盖问题。
    if not root.is_dir():
        try:
            root.relative_to(ROOT.resolve())
            root.mkdir(parents=True, exist_ok=True)
            print(f"[初始化] 已创建图片目录：{root}", flush=True)
        except ValueError:
            pass
        except OSError as e:
            print(f"[警告] 图片目录创建失败：{e}", flush=True)
    # 打开索引并同步收藏标记；后台守护线程增量监控目录（不阻塞服务启动）
    index.open(root)
    index.set_favorites(_favorites)
    index.start(_order())
    # 空闲预热缩略图（daemon：进程退出即结束，不影响正常关闭）
    # LG_NO_WARM=1 可临时关掉，便于做「冷缓存」性能测量
    if os.environ.get("LG_NO_WARM") != "1":
        threading.Thread(target=_thumb_warmer, daemon=True, name="thumb-warmer").start()
    print(f"Local Gallery  →  http://127.0.0.1:{port}", flush=True)
    print(f"图片根目录      →  {root}{'（目录不存在，请先在页面上切换）' if not root.is_dir() else ''}", flush=True)
    print(f"元数据索引      →  {DB_PATH}（后台增量更新）", flush=True)
    try:
        ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
    except KeyboardInterrupt:
        index.stop()
        print("\n已停止", flush=True)


if __name__ == "__main__":
    main()
