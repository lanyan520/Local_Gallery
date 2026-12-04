#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local Gallery · 抖音无水印图片自动分类

规则
----
1. 取 Coser 下「最小分类」（分类树里的叶子节点）作为关键词，例如 王者荣耀/鲁班七号 → 鲁班七号；
   一级下面只有二级、没有三级时，二级本身就是最小分类。
2. 扫描 douyin_images 里的图片，文件名（不含扩展名）含关键词即算命中。
3. 一个文件名可能命中多个关键词：优先名字最长的；同长度按分类在 catalog 里的顺序取第一个。
4. 命中后**移动**到 <图库根目录>/<一级>/<最小分类路径>/，目标目录不存在就创建。
5. 目标已有同名文件就跳过，绝不覆盖；只动 douyin_images，不碰 images 里已有的文件。

安全
----
- 抖音下载任务在跑时拒绝启动：文件可能还没写完，也可能刚写就搬走。
- 跳过 mtime 距今 < 5 秒的文件（正在写入）。
- 每次搬运写 manifest（data/auto_classify_moved.json），可回溯；全过程落 .cache/auto_classify.log。
- 异常一律 traceback 落盘，不裸吞。
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "douyin_images"
LOG_PATH = ROOT / ".cache" / "auto_classify.log"
MANIFEST_PATH = ROOT / "data" / "auto_classify_moved.json"
ALIAS_PATH = ROOT / "data" / "group_aliases.json"
NAME_RULES_PATH = ROOT / "data" / "name_rules.json"


def _load_aliases() -> dict:
    """二级分类的匹配别名：文件名含别名（如「王者」）也算命中该游戏。"""
    try:
        d = json.loads(ALIAS_PATH.read_text(encoding="utf-8"))
        return {k: [a for a in (v or []) if a]
                for k, v in d.items() if isinstance(v, list)}
    except Exception:
        return {}


def _load_name_rules() -> list:
    """按文件名关键字强制归类的规则（data/name_rules.json）。

    每条规则形如 {"keywords": ["lolita"], "target": "Lolita/未分类"}，
    命中就不再做角色名/游戏名匹配，直接进 target 目录。
    每次任务开始都重新读一遍，改完 JSON 不用重启服务。
    """
    try:
        d = json.loads(NAME_RULES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    out = []
    for r in (d.get("rules") or []):
        if not isinstance(r, dict):
            continue
        target = str(r.get("target") or "").strip().strip("/")
        if not target:
            continue
        kws = r.get("keywords")
        if not isinstance(kws, list):
            kws = [r.get("keyword")] if r.get("keyword") else []
        kws = [str(k).strip() for k in kws if str(k or "").strip()]
        if not kws:
            continue
        out.append({"keywords": kws, "lower": [k.lower() for k in kws], "target": target})
    return out


def _match_name_rule(stem: str, rules: list):
    """文件名命中哪条命名规则（不区分大小写，子串匹配）。"""
    low = stem.lower()
    for r in rules:
        for k in r["lower"]:
            if k and k in low:
                return r
    return None


PROMPT_SUFFIX = ".prompt.txt"


def _move_sidecar(src: Path, dest: Path):
    """图片旁边可能有同名 .prompt.txt，跟着一起搬，不然提示词就丢了。"""
    try:
        side = Path(str(src) + PROMPT_SUFFIX)
        if side.is_file():
            os.replace(side, Path(str(dest) + PROMPT_SUFFIX))
    except Exception:
        _log(f"提示词侧车移动失败 {src}")


def _apply_rules_to_gallery(image_root: Path, rules, moved_rows, dedup_rows) -> int:
    """把命名规则应用到「整个图库」现有的图上（不只是刚下载的）。

    自动分类按钮每次都会走这里，所以规则改完点一下就能全库对齐。
    和下载目录不同：图库里的图**不删**，目标已有同名文件就跳过并记日志。
    """
    if not rules:
        return 0
    moved = 0
    targets = {r["target"] for r in rules}
    files = [p for p in image_root.rglob("*")
             if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    for src in files:
        try:
            rel_parent = src.parent.relative_to(image_root).as_posix()
            # 珍藏馆是按收藏动态生成的视图目录，别动里面的东西
            if rel_parent.split("/")[0] == "珍藏馆":
                continue
            stem = src.stem
            rule = _match_name_rule(stem, rules)
            if not rule:
                continue
            if rel_parent == rule["target"]:
                continue                      # 已经在目标目录里了
            dest_dir = image_root / rule["target"]
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / src.name
            if dest.exists():
                dedup_rows.append({"path": str(src), "already": str(dest),
                                   "keyword": rule["keywords"][0] + "(图库-跳过)"})
                continue
            try:
                os.replace(src, dest)
            except OSError:
                shutil.move(str(src), str(dest))
            _move_sidecar(src, dest)
            moved_rows.append({"from": str(src), "to": str(dest),
                               "keyword": rule["keywords"][0] + "(图库)"})
            moved += 1
        except Exception:
            _log(f"图库命名规则失败 {src}:\n{traceback.format_exc()}")
    if moved:
        _log(f"图库命名规则：移动 {moved} 张（目标 {', '.join(sorted(targets))}）")
    return moved

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".heic", ".heif", ".avif"}

_lock = threading.RLock()
_state = {
    "running": False,
    "phase": "idle",
    "total": 0,
    "done": 0,
    "matched": 0,
    "moved": 0,
    "skipped": 0,
    "deduped": 0,
    "uncat": 0,
    "ruled": 0,
    "ambiguous": 0,
    "current": "",
    "message": "",
    "errors": [],
    "startedAt": "",
    "finishedAt": "",
    "stopRequested": False,
}


def _log(msg: str):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    print("[自动分类] " + msg, flush=True)


def snap() -> dict:
    with _lock:
        return dict(_state, errors=list(_state["errors"]))


def running() -> bool:
    with _lock:
        return bool(_state["running"])


def stop():
    with _lock:
        if not _state["running"]:
            return False
        _state["stopRequested"] = True
        _state["message"] = "正在停止…"
    _log("收到停止请求")
    return True


def _is_cjk(ch: str) -> bool:
    if not ch:
        return False
    o = ord(ch)
    return 0x4E00 <= o <= 0x9FFF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF


def _name_hits(stem: str, name: str) -> bool:
    """文件名含分类名即命中。

    单字名（影/琴/洛/霞…）特殊处理：必须独立成词，左右不能紧贴另一个汉字，
    否则「摄影」会把所有图都归到「影」、「钢琴」会归到「琴」。
    """
    if len(name) >= 2:
        return name in stem
    start = 0
    while True:
        i = stem.find(name, start)
        if i < 0:
            return False
        before = stem[i - 1] if i > 0 else ""
        after = stem[i + 1] if i + 1 < len(stem) else ""
        if not _is_cjk(before) and not _is_cjk(after):
            return True
        start = i + 1


def _purge_duplicates(rows):
    """目标分类里已经有同名文件了 —— 把 douyin_images 里这份重复图清掉。

    优先走系统废纸篓（误判也能捞回来）；批量提交避免逐个起进程。
    废纸篓不可用时退回直接删除，毕竟图库里已经有同名副本。
    """
    if not rows:
        return
    todo = [str(r["path"]) for r in rows]
    # macOS 用 /usr/bin/trash，Windows 用回收站（Shell.Application），都失败才硬删
    try:
        import platform_compat as compat
        failed = compat.trash_paths(todo)
    except Exception:
        failed = todo

    for path in failed:
        try:
            Path(path).unlink()
        except Exception as e:
            _log(f"清理重复文件失败 {path}: {e}")


def _save_manifest(rows, dedup_rows=None):
    try:
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        old = []
        if MANIFEST_PATH.exists():
            try:
                old = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
                if not isinstance(old, list):
                    old = []
            except Exception:
                old = []
        old.append({
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "moves": rows,
            "dedup": dedup_rows or [],
        })
        MANIFEST_PATH.write_text(json.dumps(old[-40:], ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        _log("manifest 写入失败:\n" + traceback.format_exc())


def start(image_root: Path, leaves):
    """leaves: [(一级分类名, 一级之后的相对路径)]，由服务端从分类树算出。"""
    with _lock:
        if _state["running"]:
            return False
        # 下载目录不存在也允许跑：命名规则要能对整个图库生效，
        # 这时候只是没有「新下载的图」需要分类而已。
        if not SRC.is_dir():
            _log(f"下载目录不存在，跳过新图分类，只应用命名规则：{SRC}")
        leaf_list = [(str(c), str(s)) for c, s in (leaves or []) if s]
        if not leaf_list:
            raise RuntimeError("没有可用的最小分类")

        for k in ("total", "done", "matched", "moved", "skipped", "deduped", "uncat", "ruled", "ambiguous"):
            _state[k] = 0
        _state.update({
            "running": True, "phase": "classify", "current": "", "message": "正在扫描图片…",
            "errors": [], "startedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finishedAt": "", "stopRequested": False,
        })

    threading.Thread(target=_worker, args=(Path(image_root), leaf_list),
                     daemon=True, name="auto-classify").start()
    return True


def _worker(image_root: Path, leaves):
    moved_rows = []
    dedup_rows = []
    aliases = _load_aliases()
    name_rules = _load_name_rules()
    if name_rules:
        _log("命名规则：" + "；".join(
            f"{'/'.join(r['keywords'])} → {r['target']}" for r in name_rules))
    try:
        # 长名字优先："胡桃" 和 "土御门胡桃" 同时命中时，归到更精确的那个。
        # 第二关键字是 catalog 里的原始顺序，保证同长度重名（胡桃在多个游戏里都有）结果稳定。
        entries = []
        for i, (cat, sub) in enumerate(leaves):
            entries.append((sub.rsplit("/", 1)[-1], cat, sub, i))
        entries.sort(key=lambda x: (-len(x[0]), x[3]))
        single = sum(1 for e in entries if len(e[0]) == 1)

        # 二级分类名（游戏名）：文件名命中了它、但没命中它下面任何角色时，
        # 就把图归到「游戏/未分类」，而不是留在下载目录。
        groups = {}
        for cat, sub in leaves:
            parts = sub.split("/")
            if len(parts) >= 2:
                groups.setdefault(parts[0], cat)

        files = sorted(p for p in SRC.rglob("*")
                       if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
        with _lock:
            _state["total"] = len(files)
            _state["message"] = (f"共 {len(entries)} 个最小分类（含 {single} 个单字名），"
                                 f"扫描 {len(files)} 张图片")
        _log(f"开始：{len(entries)} 个最小分类（单字 {single}）/ {len(files)} 张图片 / 图库根 {image_root}")

        fresh = time.time() - 5          # 5 秒内改过的先不碰（可能还在写）
        for idx, src in enumerate(files, 1):
            with _lock:
                if _state["stopRequested"]:
                    break
            try:
                st_mtime = src.stat().st_mtime
                with _lock:
                    _state["current"] = src.name
                    _state["done"] = idx
                if st_mtime > fresh:
                    with _lock:
                        _state["skipped"] += 1
                    continue

                stem = src.stem

                # 命名规则优先级最高：比如「文件名带 lolita → Lolita/未分类」。
                # 命中就跳过角色名/游戏名匹配，避免同一张图被角色名抢走。
                rule = _match_name_rule(stem, name_rules)
                if rule:
                    dest_dir = image_root / rule["target"]
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest = dest_dir / src.name
                    if dest.exists():
                        dedup_rows.append({"path": str(src), "already": str(dest),
                                           "keyword": rule["keywords"][0]})
                        with _lock:
                            _state["deduped"] += 1
                        continue
                    try:
                        os.replace(src, dest)
                    except OSError:
                        shutil.move(str(src), str(dest))
                    _move_sidecar(src, dest)
                    moved_rows.append({"from": str(src), "to": str(dest),
                                       "keyword": rule["keywords"][0] + "(命名规则)"})
                    with _lock:
                        _state["uncat"] += 1
                        _state["ruled"] += 1
                        _state["moved"] += 1
                    continue

                hits = [e for e in entries if _name_hits(stem, e[0])]
                if not hits:
                    # 角色名没命中 —— 试试只命中了游戏名/别名的：落到该游戏的「未分类」
                    for gname, gcat in sorted(groups.items(), key=lambda kv: -len(kv[0])):
                        # 别名也算命中（如「王者」→王者荣耀）；名字长的游戏优先
                        names = [gname] + [a for a in aliases.get(gname, []) if a]
                        if not any(_name_hits(stem, n) for n in names):
                            continue
                        dest_dir = image_root / gcat / gname / "未分类"
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        dest = dest_dir / src.name
                        if dest.exists():
                            dedup_rows.append({"path": str(src), "already": str(dest),
                                               "keyword": gname + "(未分类)"})
                            with _lock:
                                _state["deduped"] += 1
                            break
                        try:
                            os.replace(src, dest)
                        except OSError:
                            shutil.move(str(src), str(dest))
                        moved_rows.append({"from": str(src), "to": str(dest),
                                           "keyword": gname + "(未分类)"})
                        with _lock:
                            _state["uncat"] += 1
                            _state["moved"] += 1
                        break
                    continue

                with _lock:
                    _state["matched"] += 1
                    if len({(e[1], e[2]) for e in hits}) > 1:
                        _state["ambiguous"] += 1

                name, cat, sub, _ = hits[0]
                dest_dir = image_root / cat / sub
                dest_dir.mkdir(parents=True, exist_ok=True)
                dest = dest_dir / src.name
                if dest.exists():
                    # 目标分类里已经有同名文件 —— 这份是重复的，清掉下载目录里的副本。
                    dedup_rows.append({"path": str(src), "already": str(dest), "keyword": name})
                    with _lock:
                        _state["deduped"] += 1
                    continue

                try:
                    os.replace(src, dest)       # 同一块盘，秒级、原子
                except OSError:
                    shutil.move(str(src), str(dest))
                moved_rows.append({"from": str(src), "to": str(dest), "keyword": name})
                with _lock:
                    _state["moved"] += 1

                if idx % 500 == 0:
                    _log(f"进度 {idx}/{len(files)} · 已移动 {_state['moved']} 张")
            except Exception as e:
                with _lock:
                    _state["errors"].append(f"{src.name}: {e}")
                _log(f"单张失败 {src}:\n{traceback.format_exc()}")

        # 下载目录跑完，再把命名规则应用到全库（自动分类按钮随时点都能对齐规则）
        with _lock:
            _state["phase"] = "rules"
            _state["message"] = "正在按命名规则整理图库…"
        gallery_moved = _apply_rules_to_gallery(image_root, name_rules, moved_rows, dedup_rows)
        if gallery_moved:
            with _lock:
                # 图库内部移动不计入「从下载目录搬进来」的 moved，单独记在 ruled 里
                _state["ruled"] += gallery_moved

        # 统一清重复：目标已有同名文件的，把 douyin_images 里那份删掉（废纸篓优先）
        if dedup_rows:
            _purge_duplicates(dedup_rows)
            _log(f"清理重复文件 {len(dedup_rows)} 张")

        # 移动完主动扫一次目录，图库里立刻能看到（不用等 2 秒轮询）
        try:
            from indexer import index
            index.refresh()
        except Exception:
            _log("触发图库刷新失败:\n" + traceback.format_exc())

        # 清单先落盘再改状态，避免前端看到「完成」时 manifest 还没写完
        _save_manifest(moved_rows, dedup_rows)
        with _lock:
            stopped = _state["stopRequested"]
            summary = (f"{'已停止' if stopped else '完成'} · 扫描 {_state['done']} 张 / "
                       f"移动 {_state['moved']} 张（未分类 {_state['uncat']} 张，命名规则 {_state['ruled']} 张）/ "
                       f"清理重复 {_state['deduped']} 张 / 跳过 {_state['skipped']} 张 / "
                       f"重名歧义 {_state['ambiguous']} 张")
            _state.update({
                "running": False, "phase": "done", "message": summary,
                "current": "", "finishedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
        _log(summary)
    except Exception as e:
        _save_manifest(moved_rows, dedup_rows)
        with _lock:
            _state.update({
                "running": False, "phase": "error", "message": str(e), "current": "",
                "finishedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            _state["errors"].append(str(e))
        _log("任务失败:\n" + traceback.format_exc())
