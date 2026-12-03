#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 catalog.json 建出图片分类目录

catalog.json 里只有「名字」，磁盘上没有对应文件夹时界面上看不到这个分类
（分类树是按真实目录扫出来的）。这个脚本把名单一次性落成空目录，第一次
装完跑一回，左侧导航就是完整的分类体系。

用法：
    python3 scripts/init_folders.py          # 建全部缺失目录
    python3 scripts/init_folders.py --dry    # 只看会建哪些，不动磁盘
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "catalog.json"
CONFIG = ROOT / "config.json"

# 这两个是虚拟分类，没有对应磁盘目录
VIRTUAL = {"上传图片", "珍藏馆"}


def image_root() -> Path:
    name = "images"
    if CONFIG.exists():
        try:
            name = json.loads(CONFIG.read_text(encoding="utf-8")).get("image_root") or name
        except Exception:
            pass
    p = Path(name).expanduser()
    return p if p.is_absolute() else ROOT / p


def main() -> int:
    dry = "--dry" in sys.argv[1:]
    if not CATALOG.exists():
        print(f"找不到 {CATALOG}", file=sys.stderr)
        return 1

    cat = json.loads(CATALOG.read_text(encoding="utf-8"))
    order = cat.get("一级顺序") or list(cat.get("一级分类") or {})
    catalog = cat.get("一级分类") or {}
    root = image_root()

    made, skipped = [], 0
    for name in order:
        if name in VIRTUAL:
            continue
        # 一级 + 它的整棵子树（名单里是 "王者荣耀/小乔" 这种斜杠路径）
        targets = [root / name] + [root / name / s for s in catalog.get(name, [])]
        for t in targets:
            if t.exists():
                skipped += 1
                continue
            made.append(t)
            if not dry:
                try:
                    t.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    print(f"  建失败 {t}: {e}", file=sys.stderr)

    print(f"图片根目录: {root}")
    print(f"{'将创建' if dry else '已创建'} {len(made)} 个目录，跳过已存在 {skipped} 个")
    for t in made[:20]:
        print("  +", t.relative_to(root))
    if len(made) > 20:
        print(f"  … 另有 {len(made) - 20} 个")
    if dry:
        print("（--dry 只预览，未改动磁盘）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
