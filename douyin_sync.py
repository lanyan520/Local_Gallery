#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local Gallery · 抖音关注列表同步引擎
=====================================

做一件事：把「我的关注」里每个人的**图文作品原图**批量存到本地。

设计前提（都是实测踩出来的，别改回去）
--------------------------------------
1. **只走浏览器兜底**。抖音 ArgusSecurityPlugin 对非浏览器直连一律 403
   （Uifid Not Found / Signature Not Found），x-secsdk-web-signature 只能由页面内
   JS SDK 生成，纯 API 路线已死。
2. **Chrome 必须有界面**。同一个 session 的 cookie 注入 headless Chrome，访问
   douyin.com 必跳「验证码中间页」；换成有界面窗口就正常。所以这里不传 --headless。
3. **`?showTab=following` 是无效参数**。拼这个 URL 页面会停在「作品」tab，
   一条列表都不发。必须真实点击左侧导航的「关注」入口。
4. **图文原图在 `url_list`，不在 `download_url_list`**。
   `download_url_list` 带的是 `~tplv-dy-water-v2:...` 模板，那是**带水印**版；
   `url_list` 的 `~tplv-dy-aweme-images:q75.jpeg` 才是无水印原图（实测 2160x2880）。
5. 滑块验证码用 canvas 做 NCC 模板匹配定位缺口，再拟人化拖动。NCC < 0.8 说明
   识别到了渐变背景而不是缺口，此时应刷新换图重来，硬拖只会白费一次机会。

水位（增量同步）
----------------
`follows.last_aweme_time` 记这个人**已解析到的最新作品发布时间**（秒）。
下次同步只处理 `create_time > last_aweme_time` 的图文作品；第一次是 0，即全量。
关注列表本身每次**整体重建**（先清空再写），但水位从旧表带过来，不会丢。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------- 常量

# Chrome 位置与用户数据目录在 macOS / Windows 上完全不同，交给兼容层判断
try:
    from platform_compat import find_chrome, IS_WIN
except Exception:                                   # 单独运行本文件时兜底
    import sys as _sys
    IS_WIN = _sys.platform == "win32"
    find_chrome = lambda: None

CHROME_BIN = find_chrome() or ""
CHROME_SRC = (Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data") if IS_WIN \
    else (Path.home() / "Library/Application Support/Google/Chrome")
CHROME_PROFILE = str(Path(tempfile.gettempdir()) / "dy_gallery_profile")
CDP_PORT = 9333

DB_PATH = ROOT / "data" / "douyin" / "douyin.db"
IMG_ROOT = ROOT / "douyin_images"

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

# 频率控制：抖音对同一 session 的单位时间主页访问数有阈值，
# 实测连开 3 个主页就会弹滑块。这些数字是保守值，别为了快感往下调。
DELAY_BETWEEN_USERS = (3.5, 7.5)     # 每个用户之间
DELAY_EVERY_N_USERS = 12             # 每处理 N 个用户多歇一次
LONG_REST = (18, 35)                 # 那次多歇多久

MAX_FOLLOW_PAGES = 40                # 关注列表最多翻 40 页（20/页，够 800 人）
MAX_WORKS_PAGES = 30                 # 单用户主页最多滚 30 轮（作品多的人如摄影号有 398 条）
IDLE_LIMIT = 3                       # 连续 3 轮没新作品就停


# ---------------------------------------------------------------- CDP 客户端
# 本机没装 websocket-client，用裸 socket 说 WebSocket 协议。

class _WS:
    def __init__(self, url, timeout=60):
        assert url.startswith("ws://"), url
        rest = url[5:]
        hostport, path = rest.split("/", 1)
        path = "/" + path
        host, port = hostport.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {hostport}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(4096)
        assert b"101" in buf.split(b"\r\n")[0], buf[:200]

    def _recv_exact(self, n):
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("closed")
            out += chunk
        return out

    def send(self, obj):
        data = json.dumps(obj).encode()
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        payload = b""
        while True:
            b1, b2 = self._recv_exact(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            chunk = self._recv_exact(n) if n else b""
            if mask:
                chunk = bytes(b ^ mask[i % 4] for i, b in enumerate(chunk))
            if opcode == 0x9:
                continue
            if opcode == 0x8:
                raise ConnectionError("ws closed by peer")
            payload += chunk
            if fin:
                return json.loads(payload.decode())

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class CDP:
    """连到一个 page target。"""

    def __init__(self, port=CDP_PORT, target_index=0):
        self.port = port
        info = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=8))
        pages = [t for t in info if t["type"] == "page"]
        if not pages:
            raise RuntimeError("没有可用的页面标签")
        self.info = pages[target_index]
        self.ws = _WS(self.info["webSocketDebuggerUrl"])
        self.seq = 0
        self._lock = threading.Lock()
        self._pending = {}
        self._events = {}
        self._cv = threading.Condition()
        self._stop = False
        threading.Thread(target=self._reader, args=(self.ws,), daemon=True).start()

    def _reader(self, ws):
        # 把 ws 作为参数传进来，而不是读 self.ws —— reconnect() 会换掉 self.ws，
        # 如果老线程还在 recv 里等着，就会和新线程抢同一个 socket。
        while not self._stop:
            try:
                msg = ws.recv()
            except Exception:
                return
            mid = msg.get("id")
            with self._cv:
                if mid is not None:
                    self._pending[mid] = msg
                else:
                    self._events.setdefault(msg.get("method"), []).append(msg.get("params", {}))
                self._cv.notify_all()

    def reconnect(self, url="about:blank", timeout=15):
        """渲染进程卡死（所有 CDP 调用超时）时的终极手段：换个新标签页重连。

        Input.dispatchMouseEvent 超时是典型症状 —— 页面 target 还在 /json/list 里，
        但渲染进程已经不响应任何事件，reload 也调不动。只能弃掉这个标签。
        """
        old_ids = []
        try:
            info = json.load(urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/list", timeout=6))
            old_ids = [t["id"] for t in info if t["type"] == "page"]
        except Exception:
            pass

        self._stop = True
        try:
            self.ws.close()
        except Exception:
            pass
        time.sleep(0.2)

        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/json/new?{url}", method="PUT")
        tgt = json.load(urllib.request.urlopen(req, timeout=timeout))
        for tid in old_ids:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/close/{tid}", timeout=4)
            except Exception:
                pass

        self.info = tgt
        self.ws = _WS(tgt["webSocketDebuggerUrl"])
        with self._cv:
            self._pending.clear()
            self._events.clear()
            self._cv.notify_all()
        self._stop = False
        threading.Thread(target=self._reader, args=(self.ws,), daemon=True).start()
        self.call("Network.enable", timeout=10)
        self.call("Page.enable", timeout=10)
        return True

    def call(self, method, params=None, timeout=45):
        with self._lock:
            self.seq += 1
            mid = self.seq
        self.ws.send({"id": mid, "method": method, "params": params or {}})
        end = time.time() + timeout
        with self._cv:
            while mid not in self._pending:
                left = end - time.time()
                if left <= 0:
                    raise TimeoutError(f"{method} 超时")
                self._cv.wait(left)
            msg = self._pending.pop(mid)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    def eval(self, expr, await_promise=False, timeout=45):
        r = self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
            "awaitPromise": await_promise, "userGesture": True,
        }, timeout=timeout)
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise RuntimeError(str(d.get("exception", {}).get("description") or d)[:400])
        return (r.get("result") or {}).get("value")

    def events(self, method):
        with self._cv:
            return list(self._events.get(method, []))

    def clear_events(self, method=None):
        with self._cv:
            if method:
                self._events.pop(method, None)
            else:
                self._events.clear()

    def goto(self, url, wait=6.0):
        self.call("Page.navigate", {"url": url})
        time.sleep(wait)

    def reload(self, wait=8.0):
        self.call("Page.reload", {"ignoreCache": False})
        time.sleep(wait)

    def shot(self, path):
        r = self.call("Page.captureScreenshot", {"format": "png"}, timeout=30)
        Path(path).write_bytes(base64.b64decode(r["data"]))
        return path

    def hover_center(self, x, y, timeout=12):
        self.call("Input.dispatchMouseEvent",
                  {"type": "mouseMoved", "x": x, "y": y}, timeout=timeout)

    def click(self, x, y):
        self.hover_center(x, y)
        time.sleep(0.08)
        self.call("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left",
            "buttons": 1, "clickCount": 1})
        time.sleep(random.uniform(0.05, 0.12))
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left",
            "buttons": 0, "clickCount": 1})

    def wheel(self, dy=2500, x=420, y=420, timeout=12):
        # 超时给短一点：渲染进程卡住时 dispatchMouseEvent 会一直不返回，
        # 45 秒的默认值会让整个任务在这儿僵住好几分钟才报错。
        self.call("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy},
            timeout=timeout)


# ---------------------------------------------------------------- Chrome 管理

_CHROME_PROC = None
_BROWSER_LOCK = threading.Lock()


def _port_listening(port=CDP_PORT):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except Exception:
        return False


def _seed_profile():
    """首次启动时给 profile 铺一份最小真实环境（不含缓存）。

    不复制 Cookies 也没关系 —— 登录态一律靠 inject_cookies() 主动注入，
    因为 Chrome 158 下复制来的 cookie 由非交互进程解密会失败。
    这里复制的是 Preferences / Local State 这类**指纹相关**的文件，
    让 profile 看起来更像用户本人的浏览器。
    """
    dst = Path(CHROME_PROFILE)
    flag = dst / ".seeded"
    if flag.exists():
        return
    dst.mkdir(parents=True, exist_ok=True)
    (dst / "Default").mkdir(exist_ok=True)
    try:
        if (CHROME_SRC / "Local State").exists():
            shutil.copy2(CHROME_SRC / "Local State", dst / "Local State")
        for name in ("Preferences", "Secure Preferences"):
            src = CHROME_SRC / "Default" / name
            if src.exists():
                shutil.copy2(src, dst / "Default" / name)
    except Exception as e:
        print(f"[抖音] profile 铺设部分失败（不影响使用）: {e}", flush=True)
    try:
        flag.write_text(str(int(time.time())), encoding="utf-8")
    except Exception:
        pass


def ensure_browser(log=None):
    """确保有一个**有界面**的 Chrome + CDP 端口。返回是否就绪。"""
    global _CHROME_PROC
    with _BROWSER_LOCK:
        if _port_listening():
            return True
        if not Path(CHROME_BIN).exists():
            raise RuntimeError("找不到 Google Chrome，无法启用浏览器兜底")
        _seed_profile()
        args = [
            CHROME_BIN,
            # 注意：这里**故意不加 --headless**。headless 拿不到登录钥匙串，
            # 且访问 douyin.com 必跳验证码中间页（实测）。
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={CHROME_PROFILE}",
            "--no-sandbox", "--disable-gpu", "--disable-software-rasterizer",
            "--no-first-run", "--no-default-browser-check",
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,900", "--window-position=40,40",
            "--hide-crash-restore-bubble",
        ]
        _CHROME_PROC = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if _port_listening():
                time.sleep(1.2)
                if log:
                    log("浏览器已启动")
                return True
            time.sleep(0.5)
        raise RuntimeError("Chrome 启动超时（端口 %d 未就绪）" % CDP_PORT)


def kill_browser():
    global _CHROME_PROC
    try:
        if _CHROME_PROC:
            _CHROME_PROC.terminate()
    except Exception:
        pass
    _CHROME_PROC = None
    try:
        subprocess.run(["pkill", "-f", f"remote-debugging-port={CDP_PORT}"], check=False)
    except Exception:
        pass


def _page_target():
    info = json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=8))
    pages = [t for t in info if t["type"] == "page"
             and "douyin.com" not in (t.get("url") or "")]
    if not pages:
        pages = [t for t in info if t["type"] == "page"]
    if not pages:
        raise RuntimeError("没有可用的标签页")
    return pages[0]


def _captcha_target():
    """真正的验证码 target。

    注意别提 "verifycenter" 就算了事 —— 抖音页面里常驻一个预加载的
    `lf-rc1.yhgfb-cn-static.com/.../rmc-nocaptcha/index.html`，URL 里同样带
    verifycenter，但它是空壳，永远存在。按那个判会得出「一直在验证码页」的假阳，
    连正常页面都被拦住死等。所以只认 rmc.bytedance.com 的 captcha 页。
    """
    try:
        info = json.load(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=5))
    except Exception:
        return None
    for t in info:
        url = t.get("url") or ""
        if "rmc.bytedance.com" in url and "captcha" in url:
            return t
    return None


# ---------------------------------------------------------------- 滑块验证
# 用 canvas 读像素做 NCC（归一化互相关）定位缺口。为什么不用绝对亮度差：
# 背景是大面积渐变，绝对差在很多位置都很小，会匹配到空白处（实测 NCC 0.75 时
# 就是匹配错了）。NCC 会先各自去均值，只对结构敏感。

_NCC_JS = r"""
(async () => {
  function px(img) {
    return new Promise(async (resolve) => {
      try {
        const r = await fetch(img.src, {credentials: 'omit'});
        const b = await r.blob();
        const bmp = await createImageBitmap(b);
        const cv = document.createElement('canvas');
        cv.width = bmp.width; cv.height = bmp.height;
        const cx = cv.getContext('2d');
        cx.drawImage(bmp, 0, 0);
        resolve({w: bmp.width, h: bmp.height, d: cx.getImageData(0, 0, bmp.width, bmp.height).data});
      } catch (e) { resolve({err: String(e)}); }
    });
  }
  const bgImg = document.querySelector('img.captcha-verify-image');
  const blkImg = document.querySelector('img.captcha-verify-image-slide');
  if (!bgImg || !blkImg) return {err: 'no-img'};
  const bg = await px(bgImg), blk = await px(blkImg);
  if (bg.err || blk.err) return {err: bg.err || blk.err};

  const bgR = bgImg.getBoundingClientRect(), blkR = blkImg.getBoundingClientRect();
  const sx = bg.w / bgR.width, sy = bg.h / bgR.height;
  const bw = blk.w, bh = blk.h;
  const gapY = Math.round((blkR.y - bgR.y) * sy);

  const L = (d, i) => (d[i]*299 + d[i+1]*587 + d[i+2]*114) / 1000;
  const bgG = new Float32Array(bg.w * bg.h);
  for (let i = 0, p = 0; i < bg.w * bg.h; i++, p += 4) bgG[i] = L(bg.d, p);

  const tpl = new Float32Array(bw * bh), msk = new Uint8Array(bw * bh);
  for (let i = 0; i < bw * bh; i++) {
    msk[i] = blk.d[i*4+3] > 60 ? 1 : 0;
    tpl[i] = L(blk.d, i*4);
  }
  // 腐蚀一圈去掉白色描边，描边是拼图块独有的，背景里没有
  const er = new Uint8Array(bw * bh);
  for (let y = 1; y < bh-1; y++)
    for (let x = 1; x < bw-1; x++) {
      const i = y*bw + x;
      if (!msk[i]) continue;
      let ok = 1;
      for (let dy = -1; dy <= 1 && ok; dy++)
        for (let dx = -1; dx <= 1; dx++) if (!msk[(y+dy)*bw + (x+dx)]) { ok = 0; break; }
      er[i] = ok;
    }
  const pts = [];
  for (let y = 0; y < bh; y += 2)
    for (let x = 0; x < bw; x += 2) if (er[y*bw+x]) pts.push([x, y]);
  if (pts.length < 50) return {err: 'mask-too-small'};

  let tm = 0;
  for (const [x, y] of pts) tm += tpl[y*bw+x];
  tm /= pts.length;
  let tn = 0;
  const tz = pts.map(([x, y]) => { const v = tpl[y*bw+x] - tm; tn += v*v; return v; });
  tn = Math.sqrt(tn);
  if (tn < 1e-6) return {err: 'flat-template'};

  let best = -2, bestX = -1;
  const scores = [];
  for (let ox = 0; ox <= bg.w - bw; ox++) {
    let bm = 0;
    for (const [x, y] of pts) bm += bgG[(y+gapY)*bg.w + (ox+x)];
    bm /= pts.length;
    let num = 0, den = 0;
    for (let k = 0; k < pts.length; k++) {
      const [x, y] = pts[k];
      const bv = bgG[(y+gapY)*bg.w + (ox+x)] - bm;
      num += bv * tz[k]; den += bv * bv;
    }
    if (den < 1e-6) continue;
    const ncc = num / (Math.sqrt(den) * tn);
    scores.push([ox, ncc]);
    if (ncc > best) { best = ncc; bestX = ox; }
  }
  scores.sort((a, b) => b[1] - a[1]);
  return {
    gapCss: +(bestX / sx).toFixed(1),
    ncc: +best.toFixed(4),
    pts: pts.length,
    top: scores.slice(0, 4).map(([x, s]) => [+(x / sx).toFixed(1), +s.toFixed(3)]),
  };
})()
"""


def _iframe_eval(ws, expr, timeout=25):
    ws.send({"id": 1, "method": "Runtime.evaluate",
             "params": {"expression": expr, "returnByValue": True, "awaitPromise": True}})
    end = time.time() + timeout
    while time.time() < end:
        try:
            m = ws.recv()
        except Exception:
            return None
        if m.get("id") == 1:
            return ((m.get("result") or {}).get("result") or {}).get("value")
    return None


def _human_drag(page, x0, y0, dist):
    """拟人拖动：缓入缓出 + 轻微过冲回拉 + 纵向漂移。"""
    page.hover_center(x0 + random.uniform(-2, 2), y0 + random.uniform(-2, 2))
    time.sleep(random.uniform(0.08, 0.22))
    page.call("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": x0, "y": y0, "button": "left",
        "buttons": 1, "clickCount": 1})
    time.sleep(random.uniform(0.14, 0.28))

    steps = random.randint(34, 46)
    dur = random.uniform(1.1, 1.8)
    over = random.uniform(4, 10)
    total = dist + over
    jy = 0.0
    for i in range(1, steps + 1):
        p = i / steps
        e = 2 * p * p if p < 0.5 else 1 - (-2 * p + 2) ** 2 / 2
        jy += random.uniform(-0.35, 0.35)
        jy = max(-2.4, min(2.4, jy))
        page.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": round(x0 + total * e, 1),
            "y": round(y0 + jy, 1), "button": "left", "buttons": 1})
        time.sleep(max(0.006, dur / steps * random.uniform(0.75, 1.35)))
    for k in range(1, 7):
        page.call("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": round(x0 + dist + over * (1 - k / 6), 1),
            "y": round(y0 + random.uniform(-0.6, 0.6), 1), "button": "left", "buttons": 1})
        time.sleep(random.uniform(0.025, 0.06))
    time.sleep(random.uniform(0.12, 0.26))
    page.call("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": round(x0 + dist, 1), "y": round(y0, 1),
        "button": "left", "buttons": 0, "clickCount": 1})


def has_captcha(page=None):
    if _captcha_target():
        return True
    try:
        if page is not None:
            title = page.eval("document.title") or ""
            return "验证码中间页" in title
    except Exception:
        pass
    return False


def solve_captcha(page, log=None, tries=4, manual_wait=180):
    """自动过滑块；实在过不去就等人手动过（Chrome 是有界面的，用户点得到）。

    返回 True 表示已放行。
    """
    for i in range(tries):
        t = _captcha_target()
        if not t:
            return True
        ws = _WS(t["webSocketDebuggerUrl"])
        try:
            info = _iframe_eval(ws, _NCC_JS)
            # 判据是**峰值锐度**，不是 NCC 绝对值。
            # 实测：NCC 0.718 但 top1-top2=0.177 的那次拖动成功；
            # NCC 0.724 但 top1-top2=0.001 的那次是平的，说明匹配到了渐变背景，必然失败。
            # 只看绝对值会把「图本身对比度低」误判成「识别错」，白刷掉一次机会。
            top = (info or {}).get("top") or []
            if not info or info.get("err"):
                # 图还没渲染出来（no-img）。这时点「刷新」没用，等它一下就行。
                time.sleep(1.8)
                continue
            sharp = (top[0][1] - top[1][1]) if len(top) >= 2 else 0
            ncc = info.get("ncc") or 0
            if ncc < 0.45 or sharp < 0.05:
                # 识别不可信 → 换一张图重来，比硬拖一次强
                if log:
                    log(f"验证码识别置信度低（ncc={ncc} 锐度={sharp:.3f}），换图重试")
                _iframe_eval(ws, "(()=>{const b=[...document.querySelectorAll('*')]"
                                 ".find(e=>e.children.length===0&&e.textContent==='刷新');"
                                 "if(b){b.click();return 1}return 0})()")
                time.sleep(2.2)
                continue
            pos = _iframe_eval(ws, """(() => {
              const b = document.querySelector('.captcha-slider-btn');
              if (!b) return null;
              const r = b.getBoundingClientRect();
              return {x: Math.round(r.x + r.width/2), y: Math.round(r.y + r.height/2)};
            })()""")
            if not pos:
                time.sleep(1.5)
                continue
            rect = page.eval("""(() => {
              const f = [...document.querySelectorAll('iframe')]
                .find(x => (x.src||'').includes('verifycenter'));
              if (!f) return null;
              const r = f.getBoundingClientRect();
              return {x: r.x, y: r.y};
            })()""")
            if not rect:
                time.sleep(1.5)
                continue
            if log:
                log(f"过验证码：缺口 {info['gapCss']}px（置信度 {info['ncc']}）")
            _human_drag(page, rect["x"] + pos["x"], rect["y"] + pos["y"], info["gapCss"])
            for _ in range(12):
                time.sleep(0.5)
                if not _captcha_target():
                    time.sleep(1.5)
                    return True
        except Exception as e:
            if log:
                log(f"过验证码异常: {e}")
            time.sleep(1.5)
        finally:
            ws.close()

    # 自动过不去 —— 交给用户。Chrome 窗口就在屏幕上，拖一下就行。
    if log:
        log("请在浏览器窗口里手动拖动滑块完成验证…")
    end = time.time() + manual_wait
    while time.time() < end:
        if not _captcha_target():
            time.sleep(1.5)
            if log:
                log("验证已通过")
            return True
        time.sleep(1.0)
    raise RuntimeError("验证码未能通过（自动 4 次 + 手动等待 %d 秒都失败）" % manual_wait)


def _guard(page, log=None):
    """导航后立刻检查是否被拦。"""
    if has_captcha(page):
        solve_captcha(page, log=log)
        time.sleep(1.0)


# ---------------------------------------------------------------- SQLite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS follows (
  sec_uid        TEXT PRIMARY KEY,
  nickname       TEXT,
  unique_id      TEXT,
  signature      TEXT,
  avatar         TEXT,
  follower_count INTEGER DEFAULT 0,
  aweme_count    INTEGER DEFAULT 0,
  homepage       TEXT,
  last_aweme_time INTEGER DEFAULT 0,   -- 已解析到的最新作品发布时间（秒）
  image_total    INTEGER DEFAULT 0,    -- 累计下到的图片数
  synced_at      INTEGER DEFAULT 0,
  checked_at     INTEGER DEFAULT 0,
  last_error     TEXT
);
CREATE TABLE IF NOT EXISTS awemes (
  aweme_id    TEXT PRIMARY KEY,
  sec_uid     TEXT,
  nickname    TEXT,
  desc        TEXT,
  create_time INTEGER DEFAULT 0,
  is_image    INTEGER DEFAULT 0,
  image_count INTEGER DEFAULT 0,
  digg_count  INTEGER DEFAULT 0,
  comment_count INTEGER DEFAULT 0,
  share_count INTEGER DEFAULT 0,
  aweme_url   TEXT,
  seen_at     INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_awemes_sec ON awemes(sec_uid, create_time);
CREATE TABLE IF NOT EXISTS images (
  id          TEXT PRIMARY KEY,        -- <aweme_id>_<idx>
  aweme_id    TEXT,
  sec_uid     TEXT,
  nickname    TEXT,
  idx         INTEGER DEFAULT 0,
  url         TEXT,
  width       INTEGER DEFAULT 0,
  height      INTEGER DEFAULT 0,
  local_path  TEXT,
  bytes       INTEGER DEFAULT 0,
  downloaded_at INTEGER DEFAULT 0,
  error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_images_sec ON images(sec_uid);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def db_open():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def db_stats():
    """给前端看的统计。"""
    try:
        c = db_open()
        try:
            q = lambda s: c.execute(s).fetchone()[0]
            meta = lambda k: ((c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone() or [""])[0] or "")
            return {
                "follows": q("SELECT COUNT(*) FROM follows"),
                "awemes": q("SELECT COUNT(*) FROM awemes"),
                "imageWorks": q("SELECT COUNT(*) FROM awemes WHERE is_image=1"),
                "imagesFound": q("SELECT COUNT(*) FROM images"),
                "imagesDone": q("SELECT COUNT(*) FROM images WHERE local_path IS NOT NULL AND local_path<>''"),
                "imagesFailed": q("SELECT COUNT(*) FROM images WHERE error IS NOT NULL AND error<>''"),
                "bytes": q("SELECT COALESCE(SUM(bytes),0) FROM images WHERE local_path IS NOT NULL"),
                "lastSync": meta("last_sync"),          # 最近一次「更新本地图库」
                "followsSync": meta("follows_sync"),    # 最近一次「同步关注列表」
                "dbPath": str(DB_PATH),
                "folder": str(IMG_ROOT),
            }
        finally:
            c.close()
    except Exception as e:
        return {"follows": 0, "awemes": 0, "imageWorks": 0, "imagesFound": 0,
                "imagesDone": 0, "imagesFailed": 0, "bytes": 0,
                "lastSync": "", "followsSync": "", "dbPath": str(DB_PATH),
                "folder": str(IMG_ROOT), "error": str(e)}


# ---------------------------------------------------------------- 抓关注列表

_CLICK_FOLLOW_JS = r"""
(() => {
  // 左侧导航里的「关注」入口。按位置+文案双条件找，避免点到资料区的「关注 182」。
  const cands = [];
  document.querySelectorAll('a,div,span,li').forEach(el => {
    const t = (el.innerText || '').trim();
    if (t !== '关注') return;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 14) return;
    if (r.x > 260) return;              // 只要左侧栏
    cands.push({el, x: r.x, y: r.y, w: r.width, h: r.height});
  });
  if (!cands.length) return null;
  cands.sort((a, b) => a.w * a.h - b.w * b.h);   // 最小的那个是最内层
  const c = cands[0];
  return {x: Math.round(c.x + c.w / 2), y: Math.round(c.y + c.h / 2)};
})()
"""


class PageLost(RuntimeError):
    """渲染进程卡死，当前标签页已经不可用（需要换标签页后重新导航）。"""


def _page_alive(page, timeout=4):
    try:
        page.eval("1+1", timeout=timeout)
        return True
    except Exception:
        return False


def _recover_page(page, log=None):
    """卡死后自愈。能救就 reload，救不回来就换标签页。返回是否恢复成功。"""
    if log:
        log("页面无响应，尝试恢复…")
    if _page_alive(page):
        # 页面还活着（只是刚才某次输入事件卡了），导航到空白页把 DOM 清掉即可
        try:
            page.call("Page.navigate", {"url": "about:blank"}, timeout=10)
            time.sleep(1.2)
            if _page_alive(page):
                return True
        except Exception:
            pass
    for i in range(3):
        try:
            page.reconnect()
            if log:
                log("已换新标签页")
            return True
        except Exception as e:
            if log:
                log(f"换标签页失败（第 {i+1} 次）: {e}")
            time.sleep(1.5)
    return False


_SCROLL_CONTAINER_JS = r"""
(() => {
  let best = null, bestDelta = 0;
  document.querySelectorAll('div,ul,section,main').forEach(el => {
    const s = getComputedStyle(el);
    if (!/auto|scroll/.test(s.overflowY)) return;
    const d = el.scrollHeight - el.clientHeight;
    if (d > bestDelta) { bestDelta = d; best = el; }
  });
  if (best && bestDelta > 200) {
    best.scrollBy(0, Math.round(best.clientHeight * 1.25));
    return 1;
  }
  window.scrollBy(0, 1200);
  return 0;
})()
"""


def _collect_list_responses(page, url_hint, max_rounds, idle_limit, on_round=None,
                            acc=None, stop_below=0, log=None, total_holder=None):
    """通用：反复滚动 + 收集列表接口响应，聚合成去重后的 dict 列表。

    acc 传 (seen_rid, rows, seen_ids) 可以在多次调用之间续着累积 ——
    关注列表要分「探路 2 轮 + 续滚到底」两段，不能重头去重否则页码会重复计数。
    stop_below（时间戳）> 0 时，某页最新作品都早于它就直接收工 —— 主页作品是
    时间倒序的，后面只会更旧。前两页不判（置顶的旧作品会打乱顺序）。
    """
    seen_rid, rows, seen_ids = acc if acc else (set(), [], set())
    last = len(rows)
    idle = 0
    has_more = True
    for rnd in range(max_rounds):
        # 双保险：滚轮派发到视口（走真实的 Input 事件），再滚一遍页面上最长的
        # 那个可滚动容器。关注列表是左侧独立的滚动区，只发滚轮有时打不到它。
        #
        # 滚动是「页面卡死」的唯一信号来源：渲染进程一僵，Input.dispatchMouseEvent
        # 就永远不返回。所以这里必须兜住 —— 甩给 _recover_page 换标签页，
        # 然后把已收到的行交给上层（由上层重新导航后接着滚），绝不能让整个任务
        # 因为第 9 页翻不动就前功尽弃（实测卡在 180/193 就是这么丢的）。
        try:
            page.wheel(random.randint(2200, 3200), x=200, y=400)
        except Exception as e:
            if not _recover_page(page, log=log):
                raise PageLost(f"滚动超时且无法恢复: {e}")
            raise PageLost(f"滚动超时，已换标签页: {e}")
        try:
            # 滚两次：虚拟列表一次只挪一屏，滚少了根本到不了触发加载的位置
            page.eval(_SCROLL_CONTAINER_JS, timeout=10)
            time.sleep(0.35)
            page.eval(_SCROLL_CONTAINER_JS, timeout=10)
        except Exception:
            pass
        time.sleep(random.uniform(1.5, 2.4))
        for e in page.events("Network.responseReceived"):
            url = (e.get("response") or {}).get("url", "")
            if url_hint not in url:
                continue
            rid = e.get("requestId")
            if not rid or rid in seen_rid:
                continue
            seen_rid.add(rid)
            try:
                rr = page.call("Network.getResponseBody", {"requestId": rid}, timeout=20)
                body = json.loads(rr.get("body") or "{}")
            except Exception:
                continue
            lst = body.get("aweme_list") or body.get("followings") or []
            has_more = bool(body.get("has_more"))
            # 关注列表接口会带回 total（真实关注数）。拿它跟实际抓到的条数对账，
            # 才能在"少抓了几个"的时候明确告诉用户，而不是默默写进库。
            if total_holder is not None:
                try:
                    t = int(body.get("total") or 0)
                    if t:
                        total_holder[0] = t
                except (TypeError, ValueError):
                    pass
            page_max_ct = 0
            for it in lst:
                k = str(it.get("aweme_id") or it.get("sec_uid") or "")
                try:
                    page_max_ct = max(page_max_ct, int(it.get("create_time") or 0))
                except Exception:
                    pass
                if k and k not in seen_ids:
                    seen_ids.add(k)
                    rows.append(it)
            if on_round:
                on_round(len(rows))
            # 整页都比水位旧 → 后面只会更旧，收工
            if stop_below and rnd >= 2 and page_max_ct and page_max_ct < stop_below:
                return rows, False
        if len(rows) > last:
            last = len(rows)
            idle = 0
        else:
            idle += 1
            # 以前这里只要连续 idle_limit 轮没新数据就 break，结果在 180/193 收工：
            # 第 10 页还在 has_more=True 的状态下加载得慢了一点，就被当成到底了。
            # 现在只有「接口自己说 has_more=False」才允许按 idle 收工；
            # has_more 还是 True 时把阈值翻倍，再多给几轮机会。
            limit = idle_limit if not has_more else idle_limit * 2
            if idle >= limit:
                if log and has_more:
                    log(f"连续 {idle} 轮没有新数据，先收工（接口仍标 has_more，可能有遗漏）")
                break
        if not has_more and rows:
            break
    return rows, has_more


def _follows_page_ready(acc):
    return len(acc[1]) > 30


def fetch_follows(page, log=None, progress=None, max_retry=3):
    """全量拉「我的关注」。返回 [{sec_uid, nickname, ...}]。

    最关键的一条：**翻页中途页面卡死时不能把已拿到的丢掉**。
    acc 在重试之间复用，已收到的行一直留着；实在救不回来就带着已有的行返回，
    上层照样写库 —— 拿到 180/193 也比 0 强，剩下的下次同步补上。
    """
    if log:
        log("打开抖音，准备读取关注列表")
    page.call("Network.enable")
    page.call("Page.enable")
    page.clear_events()
    page.goto("https://www.douyin.com/", wait=5.5)
    _guard(page, log)

    # 优先直接进 /follow；这个路径是「关注」入口真实点击后的落地页。
    page.clear_events()
    page.goto("https://www.douyin.com/follow", wait=6.5)
    _guard(page, log)

    acc = (set(), [], set())
    total_holder = [0]
    prog = (lambda n: progress(n) if progress else None)
    last_err = None

    for attempt in range(1, max_retry + 1):
        try:
            # 先探两轮：有响应就说明 /follow 是真关注页，接着往下滚到底；
            # 没响应才回个人主页点入口（多点一次就多一次风控机会，别浪费）。
            if not acc[1]:
                _collect_list_responses(page, "following/list", max_rounds=2,
                                        idle_limit=2, on_round=prog, acc=acc, log=log,
                                        total_holder=total_holder)
            if _follows_page_ready(acc):
                if log:
                    log(f"关注列表已在 /follow，继续滚到底（已 {len(acc[1])} 人）")
            elif attempt == 1:
                if log:
                    log("列表未就绪，回到个人主页点击「关注」入口")
                page.clear_events()
                page.goto("https://www.douyin.com/user/self", wait=6.5)
                _guard(page, log)
                time.sleep(1.5)
                pos = page.eval(_CLICK_FOLLOW_JS)
                if not pos:
                    raise RuntimeError("页面上找不到「关注」入口，可能未登录")
                page.click(pos["x"], pos["y"])
                time.sleep(6.0)
                _guard(page, log)

            rows, _ = _collect_list_responses(
                page, "following/list", max_rounds=MAX_FOLLOW_PAGES, idle_limit=4,
                on_round=prog, acc=acc, log=log, total_holder=total_holder)
            return rows, total_holder[0]
        except PageLost as e:
            last_err = e
            if log:
                log(f"关注列表翻页中断（第 {attempt} 次）：{e}")
                if acc[1]:
                    log(f"已拿到 {len(acc[1])} 人，换页后接着翻")
            # acc 保留，重新导航一轮再继续滚（重复的会被去重掉）
            try:
                page.clear_events()
                page.goto("https://www.douyin.com/follow", wait=6.5)
                _guard(page, log)
                time.sleep(1.5)
            except Exception as e2:
                if log:
                    log(f"重新打开关注页失败: {e2}")
                if not _recover_page(page, log=log):
                    break
            if attempt == max_retry and acc[1]:
                break

    if acc[1]:
        if log:
            log(f"关注列表未能完整翻页，先保存已拿到的 {len(acc[1])} 人（{last_err}）")
        return acc[1], total_holder[0]
    raise RuntimeError(f"没能读到关注列表：{last_err or '页面无数据'}")


# ---------------------------------------------------------------- 抓个人主页作品

def fetch_user_awemes(page, sec_uid, log=None, since_ts=0, max_retry=2):
    """打开主页，滚动收集 aweme/post。返回 aweme dict 列表。

    since_ts 传这个人上次解析到的最新作品时间；>0 时滚到整页都比它旧就停。
    页面卡死（PageLost）时换标签页重开一次；重开也只拿到半截的话，
    就把半截交出去 —— 作品是按时间倒序的，先下新的比一张不下强。
    """
    rows = []
    last_err = None
    for attempt in range(1, max_retry + 1):
        page.clear_events()
        # 不要用固定 wait —— 这里踩过坑：等 6.5s 时页面只渲染出左侧导航骨架，
        # 主体还是空的，aweme/post 一个请求都没发，抓回来 0 条；同样的页面等 10s
        # 就正常了。所以改成轮询等首个 post 响应出现，来了就走，不来最多等 16s。
        page.goto(f"https://www.douyin.com/user/{sec_uid}", wait=2.5)
        for _ in range(22):
            if any("aweme/post" in (e.get("response") or {}).get("url", "")
                   for e in page.events("Network.responseReceived")):
                break
            time.sleep(0.7)
        _guard(page, log)
        # 有些主页进来停在「合集」或「喜欢」，点一下「作品」tab 保证发的是 aweme/post
        try:
            page.eval("""(() => {
              const t = [...document.querySelectorAll('*')].filter(
                e => e.children.length === 0 && e.textContent === '作品');
              if (t.length) { t[0].click(); return 1; }
              return 0;
            })()""", timeout=10)
            time.sleep(2.0)
        except Exception:
            pass

        acc = (set(), rows, {str(r.get("aweme_id") or "") for r in rows})
        try:
            _collect_list_responses(
                page, "aweme/post", max_rounds=MAX_WORKS_PAGES, idle_limit=IDLE_LIMIT,
                stop_below=since_ts, acc=acc, log=log)
            return acc[1]
        except PageLost as e:
            last_err = e
            if log:
                log(f"主页滚动中断（第 {attempt} 次，已有 {len(acc[1])} 个作品）")
            if attempt < max_retry:
                time.sleep(2.0)
    if rows:
        if log:
            log(f"主页未能完整滚动，返回已拿到的 {len(rows)} 个作品（{last_err}）")
        return rows
    if last_err:
        raise last_err
    return rows


# ---------------------------------------------------------------- 图片下载

def _safe_name(s, limit=40):
    """把文案洗成能当文件名的字符串。

    白名单而不是黑名单：只留 ASCII 字母数字、中日韩文字，加几个安全符号。
    抖音文案里塞满了「៸៸᳐⦁⩊<៸៸᳐ ੭ﾞ」这类装饰性组合字符，isalnum() 对其中不少
    返回 True，直接放行会得到「泥嚎៸៸៸៸ ੭ﾞ」这种读不出意思的文件名。
    """
    out = []
    for ch in str(s or ""):
        if ch in " _-·#（）()":
            out.append(ch)
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        else:
            o = ord(ch)
            if 0x4E00 <= o <= 0x9FFF:        # CJK 统一表意
                out.append(ch)
            elif 0x3040 <= o <= 0x30FF:      # 日文假名
                out.append(ch)
            elif 0xAC00 <= o <= 0xD7AF:      # 韩文
                out.append(ch)
    s = " ".join("".join(out).split()).strip(" -_·#")
    if not s:
        return "unknown"
    # 洗完只剩符号（比如整条文案都是 emoji，最后剩下 "()"）也当没有文案 ——
    # 叫 "()_01.jpg" 这种名字，用户在图库里根本认不出是什么。
    if not any(ch.isascii() and ch.isalnum() or 0x4E00 <= ord(ch) <= 0x9FFF for ch in s):
        return "unknown"
    return s[:limit]


def _pick_image_url(img):
    """选无水印原图。

    `download_url_list` 是 `~tplv-dy-water-v2:...` —— 那是**带水印**的，
    名字里虽然有 download 但绝对不能拿来当无水印源（实测对比过）。
    `url_list` 里 jpeg 那条是原图，webp 是 q75 压缩版。
    """
    urls = [u for u in (img.get("url_list") or []) if u]
    if not urls:
        return ""
    jpeg = [u for u in urls if ".jpeg" in u.split("?")[0].lower()]
    if jpeg:
        return jpeg[0]
    webp = [u for u in urls if ".webp" in u.split("?")[0].lower()]
    if webp:
        return webp[0]
    return urls[-1]


def _ext_for(url, default="jpg"):
    p = url.split("?")[0].lower()
    for e in ("jpeg", "jpg", "webp", "png", "heic"):
        if p.endswith("." + e):
            return "jpg" if e == "jpeg" else e
    return default


def download_image(url, dest, timeout=40):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": "https://www.douyin.com/",
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if len(data) < 1024:
        raise RuntimeError(f"图片过小（{len(data)} 字节）")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return len(data)


# ---------------------------------------------------------------- 任务编排

class Job:
    """同步任务状态。前端轮询 /api/douyin/sync/status 读它。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {
            "running": False,
            "phase": "idle",          # idle/follows/users/download/done/error
            "message": "",
            "total": 0,
            "done": 0,
            "current": "",
            "follows": 0,
            "worksSeen": 0,
            "imageWorks": 0,
            "newImageWorks": 0,
            "imagesFound": 0,
            "imagesDone": 0,
            "imagesFailed": 0,
            "errors": [],
            "startedAt": "",
            "finishedAt": "",
            "needManual": False,
        }
        self.thread = None

    def update(self, **kw):
        with self.lock:
            self.data.update(kw)

    def bump(self, key, n=1):
        with self.lock:
            self.data[key] = (self.data.get(key) or 0) + n

    def err(self, msg):
        with self.lock:
            self.data["errors"].append(str(msg)[:300])
            if len(self.data["errors"]) > 40:
                del self.data["errors"][:-40]

    def snap(self):
        with self.lock:
            return dict(self.data)

    @property
    def running(self):
        with self.lock:
            return bool(self.data["running"])


JOB = Job()


def _now():
    return int(time.time())


def _fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))
    except Exception:
        return ""


def _reset_job(phase, msg):
    JOB.update(running=True, phase=phase, message=msg, startedAt=_fmt_ts(_now()),
               finishedAt="", total=0, done=0, current="",
               worksSeen=0, imageWorks=0, newImageWorks=0,
               imagesFound=0, imagesDone=0, imagesFailed=0,
               errors=[], needManual=False, stopRequested=False)


def _open_page(cookie_provider, log):
    """起浏览器 + 注入最新登录态，返回 (page, cookie 数)。"""
    ensure_browser(log=log)
    cookie = ""
    if cookie_provider:
        try:
            cookie = cookie_provider() or ""
        except Exception as e:
            log(f"读取登录态失败: {e}")
    if not cookie:
        raise RuntimeError("没有读到抖音登录态，请先在本机 Chrome 登录抖音")
    page = CDP()
    page.call("Network.enable")
    page.call("Page.enable")
    _inject_cookies(page, cookie)
    n = cookie.count(";") + 1
    log(f"已注入 {n} 个 cookie")
    return page, n


# ================================================================
# 功能一：同步关注列表（只碰 follows 表，不下图片）
# ================================================================

def run_follows_sync(cookie_provider=None):
    j = JOB
    _reset_job("follows", "启动浏览器")

    def log(msg):
        j.update(message=str(msg))

    page = None
    conn = None
    try:
        page, _ = _open_page(cookie_provider, log)
        rows, api_total = fetch_follows(
            page, log=log,
            progress=lambda n: j.update(follows=n, message=f"已读取 {n} 个关注"))
        if not rows:
            raise RuntimeError("没能读到关注列表，可能登录态失效")

        seen, follows = set(), []
        for r in rows:
            sec = str(r.get("sec_uid") or "")
            if not sec or sec in seen:
                continue
            seen.add(sec)
            follows.append({
                "sec_uid": sec,
                "nickname": str(r.get("nickname") or ""),
                "unique_id": str(r.get("unique_id") or r.get("short_id") or ""),
                "signature": str(r.get("signature") or ""),
                "avatar": _pick_image_url(r.get("avatar_larger") or {}),
                "follower_count": int(r.get("follower_count") or 0),
                "aweme_count": int(r.get("aweme_count") or 0),
            })
        log(f"关注列表共 {len(follows)} 人")
        j.update(follows=len(follows), total=len(follows))
        # 用接口自报的 total 对账。差几个不能装作没发生 —— 用户会拿手机上的
        # 关注数对比，发现少了却不知道为什么。这里明确记一条警告。
        shortfall = 0
        if api_total and len(follows) < api_total:
            shortfall = api_total - len(follows)
            msg = (f"接口报关注 {api_total} 人，实际只拿到 {len(follows)} 人，"
                   f"差 {shortfall} 个（翻页没走完），再点一次同步可补齐")
            log(msg)
            j.err(msg)

        # 整体重建：旧的成员先清掉，保证库里就是「当前」的关注名单。
        # 但 last_aweme_time / image_total 是从旧表带过来的 —— 那是解析进度，
        # 不是关注关系，清掉的话增量同步会退化成每次全量重下。
        conn = db_open()
        old = {}
        # 三个进度字段都要从旧表带过来：水位（决定下哪些新作品）、
        # 累计图片数（展示用）、上次检查时间（决定下次谁先跑）。
        # 之前 checked_at 被硬编码成 0，等于每次同步关注列表就把
        # 「上次检查」全清空，排序里"最久没查的先跑"就永远失效了。
        for row in conn.execute("SELECT sec_uid,last_aweme_time,image_total,checked_at "
                                "FROM follows"):
            old[row["sec_uid"]] = (int(row["last_aweme_time"] or 0),
                                   int(row["image_total"] or 0),
                                   int(row["checked_at"] or 0))
        old_count = conn.execute("SELECT COUNT(*) FROM follows").fetchone()[0]
        conn.execute("DELETE FROM follows")
        now = _now()
        for f in follows:
            lvl, img_total, chk = old.get(f["sec_uid"], (0, 0, 0))
            conn.execute(
                "INSERT INTO follows (sec_uid,nickname,unique_id,signature,avatar,"
                "follower_count,aweme_count,homepage,last_aweme_time,image_total,"
                "synced_at,checked_at,last_error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (f["sec_uid"], f["nickname"], f["unique_id"], f["signature"], f["avatar"],
                 f["follower_count"], f["aweme_count"],
                 f"https://www.douyin.com/user/{f['sec_uid']}", lvl, img_total, now, chk))
        conn.execute("INSERT OR REPLACE INTO meta (k,v) VALUES ('follows_sync',?)",
                     (_fmt_ts(now),))
        conn.commit()
        log(f"已写入 SQLite：{len(follows)} 人（清掉旧记录 {old_count} 条，"
            f"保留 {len([k for k in old if k in seen])} 人的解析进度）")
        done_msg = "关注列表同步完成" if not shortfall else f"关注列表同步完成（少 {shortfall} 个）"
        j.update(phase="done", message=done_msg, done=len(follows),
                 finishedAt=_fmt_ts(_now()))
    except Exception as e:
        j.update(phase="error", message=str(e)[:400], finishedAt=_fmt_ts(_now()))
        j.err(e)
        import traceback
        traceback.print_exc()
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        if page:
            try:
                page.ws.close()
            except Exception:
                pass
        j.update(running=False, needManual=False)


# ================================================================
# 功能二：更新本地图库（读 follows 表，逐人下图文作品）
# ================================================================

def run_gallery_sync(cookie_provider=None, max_users=0):
    j = JOB
    _reset_job("gallery", "准备中")

    def log(msg):
        j.update(message=str(msg))

    page = None
    conn = None
    try:
        conn = db_open()
        # 排序决定 180 多人里先跑谁，很关键：
        #   1) last_aweme_time=0 的是「从没解析过」的新关注 → 最优先，
        #      他们需要全量下载，早点开始；
        #   2) 其余按 checked_at 升序 —— 越久没检查的越先跑。
        #      这样每次点「更新本地图库」都是先补最可能积压新作品的人，
        #      而不是每次都从头按关注顺序扫一遍、后面的人永远轮不到。
        follows = [dict(r) for r in conn.execute(
            "SELECT sec_uid,nickname,last_aweme_time,checked_at FROM follows "
            "ORDER BY CASE WHEN COALESCE(last_aweme_time,0)=0 THEN 0 ELSE 1 END, "
            "         COALESCE(checked_at,0) ASC")]
        if not follows:
            raise RuntimeError("本地还没有关注列表，请先点「同步关注列表」")

        fresh = sum(1 for f in follows if not int(f["last_aweme_time"] or 0))
        if fresh and log:
            log(f"其中 {fresh} 个是新人（没解析过），优先处理")

        # 把已下过的路径装进内存，同名冲突时才知道那文件到底是谁的
        _IMAGE_OWNER.clear()
        for r in conn.execute("SELECT id,local_path FROM images "
                              "WHERE local_path IS NOT NULL AND local_path<>''"):
            _IMAGE_OWNER[r["local_path"]] = r["id"]

        page, _ = _open_page(cookie_provider, log)
        # 先落一次首页。抖音是重 SPA，直接跳用户主页时初始化没走完会白屏
        # （只剩左侧导航，aweme/post 不发请求）。先在首页停一下再进就正常。
        page.goto("https://www.douyin.com/", wait=5.5)
        _guard(page, log)

        todo = follows[:max_users] if max_users else follows
        j.update(total=len(todo), phase="users", message="开始解析主页作品")
        now0 = _now()
        consecutive_captcha = 0
        for i, f in enumerate(todo, 1):
            if JOB.snap().get("stopRequested"):
                log("收到停止请求，本轮到此为止")
                break
            sec = f["sec_uid"]
            nick = f["nickname"] or sec[:12]
            j.update(current=f"{nick}（{i}/{len(todo)}）", message=f"解析 {nick} 的主页…")
            try:
                if has_captcha(page):
                    j.update(needManual=True)
                    solve_captcha(page, log=log)
                    j.update(needManual=False)
                    consecutive_captcha = 0
                level = int(f["last_aweme_time"] or 0)
                awemes = fetch_user_awemes(page, sec, log=log, since_ts=level)
                consecutive_captcha = consecutive_captcha + 1 if has_captcha(page) else 0
                j.bump("worksSeen", len(awemes))

                newest = level
                got_imgs = 0
                for aw in awemes:
                    aid = str(aw.get("aweme_id") or "")
                    if not aid:
                        continue
                    imgs = aw.get("images") or []
                    ct = int(aw.get("create_time") or 0)
                    is_img = 1 if imgs else 0
                    st = aw.get("statistics") or {}
                    # 水位在循环开头统一推进：只要这次「看到」了就算已解析。
                    # 以前只在跳过分支更新，结果水位停在了最旧那条被跳过的作品上。
                    newest = max(newest, ct)
                    known = conn.execute("SELECT 1 FROM awemes WHERE aweme_id=?",
                                         (aid,)).fetchone() is not None
                    conn.execute(
                        "INSERT OR REPLACE INTO awemes (aweme_id,sec_uid,nickname,desc,"
                        "create_time,is_image,image_count,digg_count,comment_count,"
                        "share_count,aweme_url,seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (aid, sec, nick, (aw.get("desc") or "")[:500], ct, is_img,
                         len(imgs), int(st.get("digg_count") or 0),
                         int(st.get("comment_count") or 0), int(st.get("share_count") or 0),
                         f"https://www.douyin.com/video/{aid}", now0))
                    if not imgs:
                        continue
                    j.bump("imageWorks")
                    # 比水位新 → 新作品；虽然旧但从没见过（上次没翻到）→ 补上
                    if not (ct > level or not known):
                        continue
                    j.bump("newImageWorks")
                    got_imgs += _download_aweme(conn, aw, nick, j, sec)
                conn.execute(
                    "UPDATE follows SET last_aweme_time=?, checked_at=?, "
                    "image_total=image_total+?, last_error=NULL WHERE sec_uid=?",
                    (newest, now0, got_imgs, sec))
                conn.commit()
                j.update(message=f"{nick}：{len(awemes)} 个作品，新下图 {got_imgs} 张")
            except Exception as e:
                conn.execute("UPDATE follows SET checked_at=?, last_error=? WHERE sec_uid=?",
                             (now0, str(e)[:300], sec))
                conn.commit()
                j.err(f"{nick}: {e}")
                log(f"{nick} 失败: {e}")

            j.update(done=i)

            if consecutive_captcha >= 2:
                log("连续触发风控，长休息一会儿")
                time.sleep(random.uniform(*LONG_REST))
                consecutive_captcha = 0
            elif i % DELAY_EVERY_N_USERS == 0:
                rest = random.uniform(*LONG_REST)
                log(f"已处理 {i} 人，休息 {rest:.0f} 秒")
                time.sleep(rest)
            else:
                time.sleep(random.uniform(*DELAY_BETWEEN_USERS))

        conn.execute("INSERT OR REPLACE INTO meta (k,v) VALUES ('last_sync',?)",
                     (_fmt_ts(_now()),))
        conn.commit()
        j.update(phase="done", message="本地图库已更新", finishedAt=_fmt_ts(_now()))
    except Exception as e:
        j.update(phase="error", message=str(e)[:400], finishedAt=_fmt_ts(_now()))
        j.err(e)
        import traceback
        traceback.print_exc()
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        if page:
            try:
                page.ws.close()
            except Exception:
                pass
        j.update(running=False, needManual=False)


def _inject_cookies(page, cookie_str):
    """把 k=v; k=v 注入成 CDP cookie。域同时覆盖 douyin.com 与 .douyin.com。"""
    ok = 0
    for part in cookie_str.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if not k:
            continue
        for dom in (".douyin.com",):
            try:
                page.call("Network.setCookie", {
                    "name": k, "value": v, "domain": dom, "path": "/",
                    "secure": True, "httpOnly": False,
                }, timeout=10)
                ok += 1
                break
            except Exception:
                continue
    return ok


_TAG_RE = re.compile(r"#([^\s#@]+)")


def _clip_bytes(s, max_bytes=110):
    """按 UTF-8 字节截断（中文 3 字节/字，macOS 文件名上限 255 字节，留足余量）。"""
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s
    return b[:max_bytes].decode("utf-8", "ignore").rstrip(" _-·")


def _split_desc(aw):
    """把作品的 desc 拆成 (文案, 话题串)。

    抖音的 desc 里话题就是 #xxx。用户要的文件名是「文案+话题+编号」，
    而 desc 通常两者混在一起写（"泥嚎 #鸣潮 #达妮娅 #cos"），直接整段拿来会重复。
    所以先把 #话题 抠出来，剩下的当文案，再拼回去。
    """
    desc = (aw.get("desc") or "").strip()
    tags = _TAG_RE.findall(desc)
    if not tags:
        # desc 里没写话题时退回 text_extra（抖音把话题单独存了一份）
        for te in (aw.get("text_extra") or []):
            t = (te.get("hashtag_name") or "").strip()
            if t:
                tags.append(t)
    text = _TAG_RE.sub("", desc)
    text = " ".join(text.split()).strip(" -_·|")
    tag_str = " ".join("#" + t for t in tags)
    return text, tag_str


def _file_stem(aw, idx):
    """单个作品单张图的文件名主体：文案_话题_编号（01、02…）。"""
    aid = str(aw.get("aweme_id") or "")
    text, tag_str = _split_desc(aw)
    parts = [p.strip(" _-·") for p in (text, tag_str) if p and p.strip(" _-·")]
    base = "_".join(parts) if parts else (aid[-10:] or "douyin")
    base = _safe_name(base, limit=80)
    if base == "unknown":
        base = aid[-10:] or "douyin"
    # 装饰字符被滤掉后会在原地留空格（"泥嗨 ੭ﾞ_#鸣潮" 洗完是 "泥嗨 _#鸣潮"），
    # 这里把下划线周围的空格收干净，别让文件名里出现莫名的空白。
    base = re.sub(r"\s+", " ", base)
    base = re.sub(r"\s*_\s*", "_", base).strip(" _-·")
    base = _clip_bytes(base, 110)
    return f"{base}_{idx:02d}"


def _resolve_dest(aw, idx, ext, iid):
    """定落盘路径，并处理同名冲突。

    所有图片直接平铺在 douyin_images 下（不再按昵称/作品建子目录）。
    文件名只由「文案+话题+编号」决定，所以两个不同作品撞名是可能的 ——
    撞了就补 -2/-3，并且绝不复用别的作品已经占住的那个文件。
    """
    stem = _file_stem(aw, idx)
    dest = IMG_ROOT / f"{stem}.{ext}"
    aid = str(aw.get("aweme_id") or "")
    n = 2
    while dest.exists():
        # 这个文件是不是「本作品这张图」上次下的？是就直接复用
        owner = _IMAGE_OWNER.get(str(dest))
        if owner == iid:
            return dest
        dest = IMG_ROOT / f"{stem}-{n}.{ext}"
        n += 1
        if n > 60:
            dest = IMG_ROOT / f"{stem}_{aid[-8:]}_{n}.{ext}"
            break
    return dest


# 路径 → images.id，用来判断同名文件到底属于谁（每次下载任务开始时从库里装一次）
_IMAGE_OWNER = {}


def _download_aweme(conn, aw, nick, j, sec):
    """下载一个图文作品的全部图片，直接平铺进 douyin_images。返回成功张数。"""
    aid = str(aw.get("aweme_id") or "")
    got = 0
    for idx, im in enumerate(aw.get("images") or [], 1):
        iid = f"{aid}_{idx}"
        url = _pick_image_url(im)
        if not url:
            conn.execute("INSERT OR REPLACE INTO images (id,aweme_id,sec_uid,nickname,idx,"
                         "url,width,height,local_path,bytes,downloaded_at,error) "
                         "VALUES (?,?,?,?,?,?,?,?,NULL,0,?,?)",
                         (iid, aid, sec, nick, idx, "", 0, 0, _now(), "没有可用 URL"))
            continue
        ext = _ext_for(url)
        dest = _resolve_dest(aw, idx, ext, iid)
        w, h = int(im.get("width") or 0), int(im.get("height") or 0)
        try:
            if dest.exists() and dest.stat().st_size > 1024:
                size = dest.stat().st_size
                _IMAGE_OWNER[str(dest)] = iid
                got += 1
            else:
                size = download_image(url, dest)
                _IMAGE_OWNER[str(dest)] = iid
                got += 1
                j.bump("imagesDone")
            conn.execute("INSERT OR REPLACE INTO images (id,aweme_id,sec_uid,nickname,"
                         "idx,url,width,height,local_path,bytes,downloaded_at,error) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)",
                         (iid, aid, sec, nick, idx, url, w, h, str(dest), size, _now()))
        except Exception as e:
            conn.execute("INSERT OR REPLACE INTO images (id,aweme_id,sec_uid,nickname,"
                         "idx,url,width,height,local_path,bytes,downloaded_at,error) "
                         "VALUES (?,?,?,?,?,?,?,?,NULL,0,?,?)",
                         (iid, aid, sec, nick, idx, url, w, h, _now(), str(e)[:200]))
            j.bump("imagesFailed")
        j.bump("imagesFound")
        time.sleep(random.uniform(0.05, 0.2))
    return got


def _start(target, **kw):
    if JOB.running:
        return False
    t = threading.Thread(target=target, kwargs=kw, daemon=True)
    JOB.thread = t
    t.start()
    return True


def start_follows_sync(cookie_provider=None):
    """功能一：只同步关注列表（更新 SQLite 里的名单）。"""
    return _start(run_follows_sync, cookie_provider=cookie_provider)


def start_gallery_sync(cookie_provider=None, max_users=0):
    """功能二：按 SQLite 里的关注列表去下图文作品。"""
    return _start(run_gallery_sync, cookie_provider=cookie_provider, max_users=max_users)
