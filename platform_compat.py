#!/usr/bin/env python3
"""跨平台兼容层 —— 让同一套代码在 macOS 和 Windows 上都能跑。

设计原则
--------
1. **零第三方依赖**：macOS 用系统自带的 `sips` / `osascript`；Windows 用系统自带的
   `PowerShell` + `System.Drawing`（Win10 起都在，不需要 pip install 任何东西）。
2. **失败只降级、不抛异常**：所有函数出错时返回 False / None，由调用方决定退路
   （缩略图失败就回原始图、剪贴板失败就提示用户），保证单个功能坏掉不影响整个程序。
3. **路径与编码**：Windows 上不把路径拼进命令行字符串，统一经环境变量或临时文件传递，
   避免盘符冒号、空格、中文目录名被 shell 截断；PowerShell 回传结果也走 UTF-8 文件，
   不受控制台代码页影响。

平台能力对照
------------
| 能力            | macOS                    | Windows                          |
|----------------|--------------------------|----------------------------------|
| 缩略图 / 格式转换 | sips                     | PowerShell + System.Drawing      |
| 读图片宽高       | sips -g                  | 纯 Python 读文件头（零子进程）        |
| 复制文件引用到剪贴板 | osascript (POSIX file)   | Set-Clipboard -Path              |
| 复制图片数据到剪贴板 | osascript (「class PNGf」) | Clipboard::SetImage              |
| 选目录面板       | osascript choose folder  | FolderBrowserDialog              |
| 废纸篓          | /usr/bin/trash           | Shell.Application 回收站          |
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Windows 上起子进程不要弹黑框
_NO_WINDOW = 0x08000000 if IS_WIN else 0


def platform_name() -> str:
    return "Windows" if IS_WIN else "macOS" if IS_MAC else "Linux"


# ---------------------------------------------------------------- 图片宽高

def _img_size_header(p: Path):
    """纯 Python 读图片文件头拿宽高（JPEG/PNG/GIF/BMP/WebP/HEIC）。

    sips 在 Windows 上没有，所以这条路两边都能用；indexer.py 里也有一份等价实现，
    这里独立实现是为了让本模块不依赖项目内其他文件。
    """
    try:
        with open(p, "rb") as f:
            head = f.read(32)
            if len(head) < 12:
                return None
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return struct.unpack(">II", head[16:24])
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return struct.unpack("<HH", head[6:10])
            if head[:2] == b"BM":
                w, h = struct.unpack("<ii", head[18:26])
                return (abs(w), abs(h))
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                f.seek(12)
                while True:
                    tag = f.read(4)
                    if len(tag) < 4:
                        return None
                    size = struct.unpack("<I", f.read(4))[0]
                    if tag == b"VP8X":
                        d = f.read(10)
                        return (int.from_bytes(d[4:7], "little") + 1,
                                int.from_bytes(d[7:10], "little") + 1)
                    if tag == b"VP8 ":
                        d = f.read(10)
                        return (struct.unpack("<H", d[6:8])[0] & 0x3FFF,
                                struct.unpack("<H", d[8:10])[0] & 0x3FFF)
                    if tag == b"VP8L":
                        d = f.read(5)
                        b = int.from_bytes(d[1:5], "little")
                        return ((b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1)
                    f.seek(size + (size & 1), 1)
            if head[:2] == b"\xff\xd8":                      # JPEG：扫段找 SOF
                f.seek(2)
                while True:
                    b = f.read(1)
                    if not b:
                        return None
                    if b != b"\xff":
                        continue
                    marker = f.read(1)
                    while marker == b"\xff":
                        marker = f.read(1)
                    if marker in (b"\xc0", b"\xc1", b"\xc2", b"\xc3", b"\xc5",
                                  b"\xc6", b"\xc7", b"\xc9", b"\xca", b"\xcb",
                                  b"\xcd", b"\xce", b"\xcf"):
                        f.read(3)
                        h, w = struct.unpack(">HH", f.read(4))
                        return (w, h)
                    seg = f.read(2)
                    if len(seg) < 2:
                        return None
                    f.seek(struct.unpack(">H", seg)[0] - 2, 1)
            if head[4:8] == b"ftyp":                         # HEIC / AVIF
                f.seek(0)
                data = f.read()
                for box in (b"ispe",):
                    i = data.find(box)
                    if i > 0:
                        w, h = struct.unpack(">II", data[i + 8:i + 16])
                        if w and h:
                            return (w, h)
    except Exception:
        pass
    return None


def probe_sizes(paths) -> dict:
    """批量取宽高，返回 {路径字符串: (w, h)}。

    macOS 优先用 sips 一次批量探测（比逐个读文件头快，且能吃 HEIC 的旋转信息）；
    其他平台走纯 Python 读文件头，零子进程。
    """
    out = {}
    plist = [Path(p) for p in paths]
    if IS_MAC and shutil.which("sips"):
        for i in range(0, len(plist), 40):
            chunk = plist[i:i + 40]
            try:
                r = subprocess.run(
                    ["sips", "-g", "pixelWidth", "-g", "pixelHeight", *[str(p) for p in chunk]],
                    capture_output=True, text=True, timeout=90,
                )
                cur, w, h = None, 0, 0
                for line in (r.stdout or "").splitlines():
                    s = line.strip()
                    if s.startswith("/"):
                        if cur and w and h:
                            out[cur] = (w, h)
                        cur, w, h = s, 0, 0
                    elif s.startswith("pixelWidth:"):
                        w = int(s.split(":")[1])
                    elif s.startswith("pixelHeight:"):
                        h = int(s.split(":")[1])
                if cur and w and h:
                    out[cur] = (w, h)
            except Exception as e:
                print(f"[warn] sips 探测尺寸失败: {e}", flush=True)
        if out:
            return out
    for p in plist:
        wh = _img_size_header(p)
        if wh and wh[0] and wh[1]:
            out[str(p)] = wh
            try:
                out[str(p.resolve())] = wh
            except Exception:
                pass
    return out


# ---------------------------------------------------------------- PowerShell

def _ps_exe():
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if exe:
        return exe
    cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / \
        "System32/WindowsPowerShell/v1.0/powershell.exe"
    return str(cand) if cand.exists() else None


def _ps(script: str, timeout: int = 120, sta: bool = False, env: dict | None = None):
    """跑一段 PowerShell，返回 CompletedProcess；找不到 PowerShell 时返回 None。"""
    exe = _ps_exe()
    if not exe:
        return None
    args = [exe, "-NoProfile", "-NonInteractive"]
    if sta:
        args.append("-Sta")
    args += ["-ExecutionPolicy", "Bypass", "-Command", script]
    full_env = dict(os.environ)
    if env:
        full_env.update({k: str(v) for k, v in env.items()})
    kw = {"capture_output": True, "timeout": timeout, "env": full_env}
    if IS_WIN:
        kw["creationflags"] = _NO_WINDOW
    try:
        return subprocess.run(args, **kw)
    except Exception as e:
        print(f"[warn] PowerShell 调用失败: {e}", flush=True)
        return None


# PowerShell 里做一次图片变换（thumb / jpeg / png 三合一）。
# 参数全部走环境变量，避免路径里的空格、中文、盘符冒号被命令行解析吃掉。
_PS_IMAGE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$mode = $env:LG_MODE; $src = $env:LG_SRC; $dst = $env:LG_DST
$maxw = [int]$env:LG_W; $q = [int]$env:LG_Q
$img = [System.Drawing.Image]::FromFile($src)
try {
  if ($mode -eq 'png') {
    # 保留 alpha，遮罩合成图靠这个
    $img.Save($dst, [System.Drawing.Imaging.ImageFormat]::Png)
  }
  elseif ($mode -eq 'jpeg') {
    $img.Save($dst, [System.Drawing.Imaging.ImageFormat]::Jpeg)
  }
  else {
    # 缩略图：等比缩到 maxw 宽，白底合成（透明 PNG 直接存 JPEG 会变黑）
    $w = $img.Width; $h = $img.Height
    if ($w -gt $maxw) {
      $h = [int][Math]::Round($img.Height * $maxw / $img.Width)
      $w = $maxw
    }
    $bmp = New-Object System.Drawing.Bitmap($w, $h)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.Clear([System.Drawing.Color]::White)
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
    $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
    $g.CompositingQuality = [System.Drawing.Drawing2D.CompositingQuality]::HighQuality
    $g.DrawImage($img, 0, 0, $w, $h)
    $g.Dispose()
    $codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() |
             Where-Object { $_.MimeType -eq 'image/jpeg' }
    $ps = New-Object System.Drawing.Imaging.EncoderParameters(1)
    $ps.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter(
        [System.Drawing.Imaging.Encoder]::Quality, [long]$q)
    $bmp.Save($dst, $codec, $ps)
    $bmp.Dispose()
  }
  'OK'
}
finally { $img.Dispose() }
"""


def _win_image_op(mode: str, src, dst, max_w: int = 0, quality: int = 90, timeout: int = 120) -> bool:
    if not IS_WIN:
        return False
    r = _ps(_PS_IMAGE, timeout=timeout, env={
        "LG_MODE": mode, "LG_SRC": str(src), "LG_DST": str(dst),
        "LG_W": max_w, "LG_Q": quality,
    })
    return bool(r and r.returncode == 0 and Path(dst).exists() and Path(dst).stat().st_size > 0)


# ---------------------------------------------------------------- 图片变换

def make_thumb(src, dst, target_w: int, quality: int = 90, src_w: int = 0) -> bool:
    """生成缩略图（JPEG）。src_w 是已知源宽，传了可以省一次探测。"""
    src, dst = Path(src), Path(dst)
    try:
        if IS_MAC and shutil.which("sips"):
            cmd = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
            if src_w and src_w > target_w:
                cmd += ["--resampleWidth", str(target_w)]
            cmd += ["--out", str(dst), str(src)]
            subprocess.run(cmd, capture_output=True, timeout=90, check=True)
            return dst.exists() and dst.stat().st_size > 0
        if IS_WIN:
            return _win_image_op("thumb", src, dst, max_w=target_w, quality=quality)
        # 其他平台：有 Pillow 就用，没有就放弃（调用方会回原始图）
        try:
            from PIL import Image
            im = Image.open(src)
            im = im.convert("RGB")
            if im.width > target_w:
                im = im.resize((target_w, round(im.height * target_w / im.width)), Image.LANCZOS)
            im.save(dst, "JPEG", quality=quality)
            return True
        except Exception:
            return False
    except Exception as e:
        print(f"[warn] 缩略图生成失败 {src}: {e}", flush=True)
        return False


def to_jpeg(src, dst, quality: int = 92) -> bool:
    """转 JPEG（HEIC 原图预览用）。macOS 的 sips 能吃 HEIC，Windows 需要系统 HEIF 扩展。"""
    src, dst = Path(src), Path(dst)
    try:
        if IS_MAC and shutil.which("sips"):
            subprocess.run(
                ["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality),
                 "--out", str(dst), str(src)],
                capture_output=True, timeout=120, check=True)
            return dst.exists() and dst.stat().st_size > 0
        if IS_WIN:
            return _win_image_op("jpeg", src, dst, quality=quality)
        from PIL import Image
        Image.open(src).convert("RGB").save(dst, "JPEG", quality=quality)
        return True
    except Exception as e:
        print(f"[warn] 转 JPEG 失败 {src}: {e}", flush=True)
        return False


def to_png(src, dst) -> bool:
    """转 PNG（上传时统一格式、遮罩合成图落盘用）。"""
    src, dst = Path(src), Path(dst)
    try:
        if IS_MAC and shutil.which("sips"):
            subprocess.run(["sips", "-s", "format", "png", "--out", str(dst), str(src)],
                           capture_output=True, timeout=120, check=True)
            return dst.exists() and dst.stat().st_size > 0
        if IS_WIN:
            return _win_image_op("png", src, dst)
        from PIL import Image
        Image.open(src).save(dst, "PNG")
        return True
    except Exception as e:
        print(f"[warn] 转 PNG 失败 {src}: {e}", flush=True)
        return False


# ---------------------------------------------------------------- 剪贴板

def copy_file_refs(paths) -> tuple[bool, str]:
    """把「文件引用」写进剪贴板 —— Finder / 资源管理器 / 微信里 ⌘V / Ctrl+V 能直接粘出文件。

    注意这跟「复制图片数据」是两回事：这里粘出来的是磁盘上的文件本身。
    """
    paths = [str(Path(p)) for p in paths if p]
    if not paths:
        return False, "没有文件"
    if IS_MAC:
        def aq(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')
        if len(paths) == 1:
            target = f'(POSIX file "{aq(paths[0])}")'
        else:
            target = "{" + ", ".join(f'(POSIX file "{aq(p)}")' for p in paths) + "}"
        try:
            r = subprocess.run(["osascript", "-e", f"set the clipboard to {target}"],
                               capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            return False, "系统里找不到 osascript"
        except Exception as e:
            return False, str(e)
        if r.returncode != 0:
            return False, (r.stderr or "osascript 执行失败").strip()
        return True, ""
    if IS_WIN:
        # 走临时清单文件传路径，避免命令行长度与转义问题
        tmp = Path(tempfile.gettempdir()) / f"lg-clip-{os.getpid()}.txt"
        try:
            tmp.write_text("\n".join(paths), encoding="utf-8")
            r = _ps(r"""
$ErrorActionPreference = 'Stop'
$list = Get-Content -LiteralPath $env:LG_LIST -Encoding UTF8 | Where-Object { $_ -ne '' }
Set-Clipboard -Path $list
'OK'
""", timeout=30, sta=True, env={"LG_LIST": str(tmp)})
            if r is None:
                return False, "找不到 PowerShell"
            if r.returncode != 0:
                err = (r.stderr or b"").decode("utf-8", "replace").strip()
                return False, err or "Set-Clipboard 执行失败"
            return True, ""
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    return False, f"{platform_name()} 暂不支持写文件引用到剪贴板"


def copy_png_file(path) -> tuple[bool, str]:
    """把一张 PNG 的「图片数据」写进剪贴板（⌘V / Ctrl+V 粘出的是图片，不是文件）。"""
    path = str(path)
    if not Path(path).exists():
        return False, "文件不存在"
    if IS_MAC:
        def aq(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')
        try:
            script = f'set the clipboard to (read (POSIX file "{aq(path)}") as «class PNGf»)'
            r = subprocess.run(["osascript", "-e", script],
                               capture_output=True, text=True, timeout=20)
        except FileNotFoundError:
            return False, "系统里找不到 osascript"
        except Exception as e:
            return False, str(e)
        if r.returncode != 0:
            return False, (r.stderr or "osascript 执行失败").strip()
        return True, ""
    if IS_WIN:
        r = _ps(r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$img = [System.Drawing.Image]::FromFile($env:LG_SRC)
try { [System.Windows.Forms.Clipboard]::SetImage($img); 'OK' } finally { $img.Dispose() }
""", timeout=30, sta=True, env={"LG_SRC": path})
        if r is None:
            return False, "找不到 PowerShell"
        if r.returncode != 0:
            err = (r.stderr or b"").decode("utf-8", "replace").strip()
            return False, err or "写入剪贴板失败"
        return True, ""
    return False, f"{platform_name()} 暂不支持写图片到剪贴板"


# ---------------------------------------------------------------- 目录选择

_PS_PICK = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '选择图片目录'
$d.ShowNewFolderButton = $true
if ($env:LG_START -and (Test-Path -LiteralPath $env:LG_START)) { $d.SelectedPath = $env:LG_START }
$r = $d.ShowDialog()
if ($r -eq [System.Windows.Forms.DialogResult]::OK) {
  [System.IO.File]::WriteAllText($env:LG_OUT, $d.SelectedPath, (New-Object System.Text.UTF8Encoding($false)))
  'PICKED'
} else { 'CANCELLED' }
"""


def pick_folder(start="") -> tuple[str | None, bool, str]:
    """弹系统原生目录选择框。返回 (路径 | None, 是否取消, 错误信息)。

    这个函数会阻塞到用户选完或取消 —— 跟原来的 osascript 实现行为一致。
    """
    if IS_MAC:
        script = '''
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
        try:
            r = subprocess.run(["osascript", "-e", script, str(start or "")],
                               capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            return None, False, "选择超时（10 分钟无操作）"
        except FileNotFoundError:
            return None, False, "系统里找不到 osascript"
        out = (r.stdout or "").strip()
        if out == "__CANCELLED__":
            return None, True, ""
        if out.startswith("__ERROR__:"):
            return None, False, out.split(":", 1)[1] or (r.stderr or "").strip()
        if not out:
            return None, True, ""
        return out, False, ""
    if IS_WIN:
        out_file = Path(tempfile.gettempdir()) / f"lg-pick-{os.getpid()}.txt"
        try:
            out_file.unlink(missing_ok=True)
            r = _ps(_PS_PICK, timeout=600, sta=True,
                    env={"LG_START": start or "", "LG_OUT": str(out_file)})
            if r is None:
                return None, False, "找不到 PowerShell"
            if r.returncode != 0:
                err = (r.stderr or b"").decode("utf-8", "replace").strip()
                return None, False, err or "选择面板启动失败"
            if out_file.exists():
                return out_file.read_text(encoding="utf-8").strip(), False, ""
            return None, True, ""
        finally:
            try:
                out_file.unlink(missing_ok=True)
            except Exception:
                pass
    return None, False, f"{platform_name()} 暂不支持原生目录选择，请手动填写路径"


# ---------------------------------------------------------------- 杂项

def open_url(url: str) -> bool:
    """用系统默认浏览器打开链接。"""
    try:
        if IS_MAC:
            subprocess.Popen(["open", url])
        elif IS_WIN:
            os.startfile(url)  # noqa: S606  仅 Windows 存在
        else:
            subprocess.Popen(["xdg-open", url])
        return True
    except Exception:
        return False


def find_chrome() -> str | None:
    """找本机 Chrome 可执行文件（抖音同步要拉起真实浏览器）。"""
    if IS_MAC:
        p = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        return p if Path(p).exists() else None
    if IS_WIN:
        cands = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        for c in cands:
            if c.exists():
                return str(c)
        return None
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


def trash_paths(paths) -> list:
    """把文件丢进系统废纸篓，返回失败的列表。

    fallback=True 交给调用方决定要不要直接删除 —— 这里不擅自删用户的文件。
    """
    paths = [str(p) for p in paths if p]
    if not paths:
        return []
    if IS_MAC and Path("/usr/bin/trash").exists():
        failed = []
        for i in range(0, len(paths), 100):
            batch = paths[i:i + 100]
            try:
                r = subprocess.run(["/usr/bin/trash"] + batch, capture_output=True, timeout=120)
                if r.returncode != 0:
                    failed.extend(batch)
            except Exception:
                failed.extend(batch)
        return failed
    if IS_WIN:
        tmp = Path(tempfile.gettempdir()) / f"lg-trash-{os.getpid()}.txt"
        try:
            tmp.write_text("\n".join(paths), encoding="utf-8")
            r = _ps(r"""
$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName Microsoft.VisualBasic
$list = Get-Content -LiteralPath $env:LG_LIST -Encoding UTF8 | Where-Object { $_ -ne '' }
foreach ($f in $list) {
  try { [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($f, 'OnlyErrorDialogs', 'SendToRecycleBin') }
  catch { Write-Output "FAIL:$f" }
}
""", timeout=300, env={"LG_LIST": str(tmp)})
            if r is None:
                return paths
            bad = [ln[5:] for ln in (r.stdout or b"").decode("utf-8", "replace").splitlines()
                   if ln.startswith("FAIL:")]
            return bad
        except Exception:
            return paths
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    failed = []
    for p in paths:
        try:
            gio = shutil.which("gio")
            if gio:
                if subprocess.run([gio, "trash", p], capture_output=True).returncode != 0:
                    failed.append(p)
            else:
                failed.append(p)
        except Exception:
            failed.append(p)
    return failed


def selftest() -> int:
    """本机能力自检：python3 platform_compat.py"""
    import base64

    print(f"平台        : {platform_name()} ({sys.platform})")
    print(f"Python      : {sys.version.split()[0]}")
    print(f"sips        : {shutil.which('sips') or '-'}")
    print(f"PowerShell  : {_ps_exe() or '-'}")
    print(f"Chrome      : {find_chrome() or '-'}")

    tmp = Path(tempfile.mkdtemp(prefix="lg-selftest-"))
    # 1x1 PNG，纯标准库造一个测试图
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    src = tmp / "t.png"
    src.write_bytes(png)
    print(f"测试图      : {src}")

    th = make_thumb(src, tmp / "t_thumb.jpg", 224, 90)
    print(f"缩略图      : {'OK' if th else 'FAIL'}")
    jp = to_jpeg(src, tmp / "t.jpg")
    print(f"转 JPEG     : {'OK' if jp else 'FAIL'}")
    pn = to_png(src, tmp / "t2.png")
    print(f"转 PNG      : {'OK' if pn else 'FAIL'}")
    print(f"宽高探测    : {probe_sizes([src])}")

    ok, err = copy_png_file(src)
    print(f"剪贴板·图片 : {'OK' if ok else 'FAIL ' + err}")
    ok, err = copy_file_refs([src])
    print(f"剪贴板·文件 : {'OK' if ok else 'FAIL ' + err}")

    failed = trash_paths([str(tmp / "t_thumb.jpg")])
    print(f"废纸篓      : {'OK' if not failed else 'FAIL'}")
    print(f"其余文件    : {sorted(p.name for p in tmp.iterdir())}")
    return 0


if __name__ == "__main__":
    sys.exit(selftest())
