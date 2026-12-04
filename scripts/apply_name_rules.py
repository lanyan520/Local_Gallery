#!/usr/bin/env python3
"""把 data/name_rules.json 里的命名规则应用到「整个图库」现有的图上。

什么时候用：
- 新加/修改了一条命名规则，想把已经躺在图库里的图也一次性归位
- 「自动分类」按钮只处理 douyin_images 里新下载的图，这个脚本管存量

用法（在项目根目录执行）：

    python3 scripts/apply_name_rules.py            # 预演，只统计不移动
    python3 scripts/apply_name_rules.py --apply    # 真正移动
    python3 scripts/apply_name_rules.py --apply --root /Volumes/图库/images

安全说明：
- 只做「移动」，不删除任何文件；目标目录已有同名文件时**跳过**并提示，绝不覆盖。
- 图片旁边的同名 .prompt.txt 会跟着一起搬。
- 默认不动 images/珍藏馆（收藏是按路径记的，搬走会掉收藏）。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES_PATH = ROOT / "data" / "name_rules.json"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
              ".tiff", ".tif", ".heic", ".heif", ".avif"}
PROMPT_SUFFIX = ".prompt.txt"


def load_rules():
    try:
        d = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"× 找不到规则文件：{RULES_PATH}")
        return []
    except Exception as e:
        print(f"× 规则文件解析失败：{e}")
        return []
    rules = []
    for r in (d.get("rules") or []):
        if not isinstance(r, dict):
            continue
        target = str(r.get("target") or "").strip().strip("/")
        kws = r.get("keywords")
        if not isinstance(kws, list):
            kws = [r.get("keyword")] if r.get("keyword") else []
        kws = [str(k).strip() for k in kws if str(k or "").strip()]
        if target and kws:
            rules.append({"keywords": kws, "lower": [k.lower() for k in kws], "target": target})
    return rules


def match(stem, rules):
    low = stem.lower()
    for r in rules:
        for k in r["lower"]:
            if k and k in low:
                return r
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行移动（默认只预演）")
    ap.add_argument("--root", default="", help="图片根目录，默认读 config.json 的 image_root")
    args = ap.parse_args()

    rules = load_rules()
    if not rules:
        print("× 没有可用规则，先编辑 data/name_rules.json")
        return 1
    print("规则：")
    for r in rules:
        print(f"  {' / '.join(r['keywords'])}  →  {r['target']}")

    if args.root:
        root = Path(args.root).expanduser().resolve()
    else:
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            root = (ROOT / cfg.get("image_root", "images")).resolve()
        except Exception:
            root = ROOT / "images"
    if not root.is_dir():
        print(f"× 图片根目录不存在：{root}")
        return 1
    print(f"图库根目录：{root}\n")

    files = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
    print(f"扫描 {len(files)} 张图片…")

    todo, skip_dup, already = [], [], 0
    for src in files:
        rel_parent = src.parent.relative_to(root).as_posix()
        if rel_parent.split("/")[0] == "珍藏馆":
            continue
        rule = match(src.stem, rules)
        if not rule:
            continue
        if rel_parent == rule["target"]:
            already += 1
            continue
        dest = root / rule["target"] / src.name
        if dest.exists():
            skip_dup.append((src, dest))
            continue
        todo.append((src, dest, rule))

    from collections import Counter
    per_target = Counter(dest.parent.relative_to(root).as_posix() for _, dest, _ in todo)
    print(f"命中规则但还需移动：{len(todo)} 张")
    for t, n in per_target.most_common():
        print(f"  → {t}: {n} 张")
    print(f"已在目标目录（不用动）：{already} 张")
    if skip_dup:
        print(f"目标已有同名文件（跳过，不覆盖）：{len(skip_dup)} 张")
        for s, d in skip_dup[:5]:
            print(f"    {s.relative_to(root)}  ⟂ 已有 {d.relative_to(root)}")

    if not todo:
        print("\n✓ 没有需要移动的文件")
        return 0
    if not args.apply:
        print("\n这是预演。加 --apply 真正执行：")
        print(f"  python3 scripts/apply_name_rules.py --apply")
        return 0

    moved = failed = 0
    for src, dest, _ in todo:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                src.replace(dest)
            except OSError:
                shutil.move(str(src), str(dest))
            side = Path(str(src) + PROMPT_SUFFIX)
            if side.is_file():
                side.replace(Path(str(dest) + PROMPT_SUFFIX))
            moved += 1
        except Exception as e:
            failed += 1
            print(f"  × {src.relative_to(root)}: {e}")
    print(f"\n✓ 已移动 {moved} 张" + (f"，失败 {failed} 张" if failed else ""))
    print("回到页面点右上角 ⟳「重新扫描目录」，或等几秒自动刷新。")
    return 0 if not failed else 2


if __name__ == "__main__":
    sys.exit(main())
