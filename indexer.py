#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local Gallery · SQLite 元数据索引

设计目标：千万级图片下，页面加载与查询 < 1 秒。
- 图片元数据入 SQLite，查询走索引 + 分页，不再每次请求全目录扫描
- 后台守护线程增量监控目录变化（mtime/size 对比），漂移自动更新
- FTS5 trigram 全文索引支持中文子串搜索
- 宽高用纯 Python 读图片头（零子进程），比 sips 快几个数量级
"""
import base64
import os
import re
import sqlite3
import struct
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / ".cache" / "gallery.db"

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".tif", ".heic", ".heif", ".avif"}
FAV_CAT = "珍藏馆"

# 固定一级（与 server.py 保持一致，避免循环 import）
FIXED_CATS = ("上传图片", "珍藏馆")


def encode_id(rel: str) -> str:
    return base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii").rstrip("=")


def decode_id(eid: str) -> str:
    try:
        pad = "=" * (-len(eid) % 4)
        return base64.urlsafe_b64decode(eid + pad).decode("utf-8")
    except Exception:
        return ""


def image_size(path: Path):
    """纯 Python 读图片头取宽高，零子进程；失败返回 (0,0)。"""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
        if len(head) < 16:
            return (0, 0)
        # PNG
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", head[16:24]); return (w, h)
        # GIF
        if head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10]); return (w, h)
        # JPEG: 扫描 SOF 标记
        if head[:2] == b"\xff\xd8":
            with open(path, "rb") as f:
                f.read(2)
                while True:
                    b = f.read(1)
                    if not b: break
                    if b != b"\xff": continue
                    marker = f.read(1)
                    while marker == b"\xff": marker = f.read(1)
                    if not marker or marker[0] in (0xD8, 0xD9): continue
                    seg = f.read(2)
                    if len(seg) < 2: break
                    n = struct.unpack(">H", seg)[0]
                    if marker[0] in (0xC0,0xC1,0xC2,0xC3,0xC5,0xC6,0xC7,0xC9,0xCA,0xCB,0xCD,0xCE,0xCF):
                        d = f.read(5)
                        if len(d) >= 5:
                            h, w = struct.unpack(">HH", d[1:5]); return (w, h)
                        break
                    f.seek(n - 2, 1)
        # WebP
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            fmt = head[12:16]
            if fmt == b"VP8X":
                w = int.from_bytes(head[24:27], "little") + 1
                h = int.from_bytes(head[27:30], "little") + 1
                return (w, h)
            if fmt == b"VP8 ":
                w, h = struct.unpack("<HH", head[26:30]); return (w & 0x3FFF, h & 0x3FFF)
            if fmt == b"VP8L":
                b = head[21:25]
                bits = int.from_bytes(b, "little")
                return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
        # BMP
        if head[:2] == b"BM":
            w, h = struct.unpack("<ii", head[18:26]); return (abs(w), abs(h))
    except Exception:
        pass
    return (0, 0)


class GalleryIndex:
    # 宽高补全最多回卷几轮；真读不出的坏文件不该把线程一直空转
    SIZE_MAX_SWEEPS = 3

    def __init__(self):
        self.lock = threading.RLock()
        self.con = None       # 只读连接（HTTP 查询）
        self.wcon = None      # 写连接（扫描 / FTS / 尺寸补全）
        self.root = None
        self.running = False
        self._thread = None
        self._fts_thread = None
        self._size_thread = None
        self.poll_interval = 2.0      # 磁盘轮询间隔：越小越"实时"，代价只是 scandir
        self.last_scan = 0.0
        self.scanning = False
        self.progress = {"scanned": 0, "total": 0}
        # 变更版本号：磁盘上新增/删除目录或图片时自增，前端靠它判断"要不要刷新"。
        # cat_rev 记录每个一级分类最后一次变更对应的版本，前端据此只刷新受影响的视图。
        self.rev = 0
        self.cat_rev = {}
        self.favorites = set()
        self.fts_available = True
        self.fts_running = False
        self.size_running = False
        self.fts_indexed = 0
        self.fts_total = 0
        self.fts_repair_done = False  # 缺口修复是否已收敛
        self._fts_err = 0             # FTS 连续写入失败次数
        self._refresh_lock = threading.Lock()  # 并发触发的扫描合并成一次
        self._bulk_rows = 20000

    def _connect(self):
        con = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute("PRAGMA cache_size=-65536")
        con.execute("PRAGMA busy_timeout=30000")
        try:
            con.execute("PRAGMA mmap_size=268435456")
        except Exception:
            pass
        return con

    def open(self, root: Path, reset: bool = False):
        with self.lock:
            new_root = Path(root).resolve()
            if self.con is not None and self.root == new_root and not reset:
                return  # 同目录无需重开
            for c in (self.con, self.wcon):
                try:
                    if c is not None:
                        c.close()
                except Exception:
                    pass
            self.con = self.wcon = None
            self.root = new_root
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            if reset and DB_PATH.exists():
                DB_PATH.unlink()
                for suffix in ("-wal", "-shm"):
                    p = Path(str(DB_PATH) + suffix)
                    if p.exists():
                        p.unlink()
            self.con = self._connect()
            self.wcon = self._connect()
            self._create_schema()
            # 确保索引定义与当前版本一致（同名旧定义不会自动更新）。
            # 只在版本升级时重建，避免每次启动都在千万行上 DROP/CREATE。
            if self._meta_get("idx_schema_v4", "") != "1":
                self.wcon.execute("DROP INDEX IF EXISTS idx_fav")
                self.wcon.execute("DROP INDEX IF EXISTS idx_fav_cat")
                self.wcon.execute("DROP INDEX IF EXISTS idx_fav_only")
                self.wcon.execute("CREATE INDEX idx_fav ON images(favorite, mtime DESC)")
                self.wcon.execute("CREATE INDEX idx_fav_cat ON images(favorite, cat, sub, mtime DESC)")
                self._meta_set("idx_schema_v4", "1")
            # 尺寸补全只查 w/h 为 0 的少量行，千万级下避免全表扫描
            self.wcon.execute("CREATE INDEX IF NOT EXISTS idx_need_size ON images(id) WHERE w=0 OR h=0")
            self.wcon.commit()
            # 旧版 FTS 没有游标元数据；升级时只清空并重置游标，由后台重建，不阻塞启动
            if self._meta_get("fts_schema_v4", "") != "1":
                self._rebuild_fts()
                self._meta_set("fts_schema_v4", "1")
                self.wcon.commit()
                self.fts_indexed = 0
            else:
                # 旧实现把 rowid 当行数上报，会出现「status 显示 70/70、实际 FTS 只有 20 行」的假象。
                # 这里统一以 FTS 表真实行数为准。
                try:
                    self.fts_indexed = (
                        self.wcon.execute("SELECT COUNT(*) FROM fts").fetchone()[0]
                        if self.fts_available else 0
                    )
                except sqlite3.Error:
                    self.fts_indexed = 0
            # rev 必须跨进程重启单调递增：页面手里的 lastRev 若和新进程的 rev 撞上，
            # 前端就会以为「什么都没变」，侧栏从此再也不自动刷新。把版本号落到 meta 里续上。
            try:
                self.rev = int(self._meta_get("rev", "0") or 0)
            except ValueError:
                self.rev = 0

    def _create_schema(self):
        self.wcon.executescript("""
            CREATE TABLE IF NOT EXISTS images (
                id TEXT PRIMARY KEY,
                rel TEXT UNIQUE NOT NULL,
                cat TEXT NOT NULL,
                sub TEXT NOT NULL,
                name TEXT NOT NULL,
                w INTEGER NOT NULL DEFAULT 0,
                h INTEGER NOT NULL DEFAULT 0,
                size INTEGER NOT NULL,
                mtime INTEGER NOT NULL,
                favorite INTEGER NOT NULL DEFAULT 0,
                prompt TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_cat_sub ON images(cat, sub, mtime DESC);
            CREATE INDEX IF NOT EXISTS idx_cat_sub_fav ON images(cat, sub, favorite);
            CREATE INDEX IF NOT EXISTS idx_mtime ON images(mtime DESC);
            CREATE TABLE IF NOT EXISTS dir_state (
                rel TEXT PRIMARY KEY,
                mtime INTEGER NOT NULL,
                count INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS cat_stats (
                cat TEXT NOT NULL, sub TEXT NOT NULL, n INTEGER NOT NULL, fav INTEGER NOT NULL,
                PRIMARY KEY(cat, sub)
            );
            CREATE INDEX IF NOT EXISTS idx_stats_cat ON cat_stats(cat);
        """)
        # FTS5 trigram 国内中文子串搜索；单独维护 id 映射，避免 content 表同步复杂度
        self.fts_available = True
        try:
            self.wcon.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text, tokenize='trigram')")
            self.wcon.execute("CREATE TABLE IF NOT EXISTS fts_id (rowid_map INTEGER PRIMARY KEY, id TEXT UNIQUE)")
        except Exception:
            self.fts_available = False  # 老 SQLite 无 trigram 时降级为 LIKE

    def _meta_get(self, key, default=""):
        try:
            r = self.wcon.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return r[0] if r else default
        except Exception:
            return default

    def _meta_set(self, key, value):
        self.wcon.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def _refresh_stats(self):
        """完整重建分类统计缓存；仅用于修复/兼容，正常扫描走增量更新。"""
        with self.lock:
            try:
                self.wcon.execute("DELETE FROM cat_stats")
                self.wcon.execute("""
                    INSERT INTO cat_stats(cat, sub, n, fav)
                    SELECT cat, sub, COUNT(*), COALESCE(SUM(favorite), 0)
                    FROM images GROUP BY cat, sub
                """)
                self.wcon.commit()
            except Exception as e:
                print(f"[索引] 统计缓存刷新失败: {e}", flush=True)

    def _upsert_stats(self, cat, sub, n, fav):
        """调用方需持有 self.lock。"""
        self.wcon.execute("""
            INSERT INTO cat_stats(cat, sub, n, fav) VALUES(?,?,?,?)
            ON CONFLICT(cat, sub) DO UPDATE SET n=excluded.n, fav=excluded.fav
        """, (cat, sub, int(n), int(fav)))

    def _refresh_fav_stats(self, pairs):
        """只更新受影响 (cat, sub) 的收藏计数，不碰 n，也不读全表。"""
        for cat, sub in pairs:
            fav = self.wcon.execute(
                "SELECT COALESCE(SUM(favorite),0) FROM images WHERE cat=? AND sub=?",
                (cat, sub),
            ).fetchone()[0]
            n = self.wcon.execute(
                "SELECT COUNT(*) FROM images WHERE cat=? AND sub=?",
                (cat, sub),
            ).fetchone()[0]
            self._upsert_stats(cat, sub, n, fav)

    def set_favorites(self, favs):
        """同步收藏标记；不再全表 UPDATE / 全表 FTS 重建。"""
        with self.lock:
            favs = set(favs or ())
            self.favorites = favs
            affected = set()
            for r in self.wcon.execute("SELECT DISTINCT cat,sub FROM images WHERE favorite=1"):
                affected.add((r[0], r[1]))
            # 收藏文件里可能有还没入库的 rel：按图片行反查 (cat, sub)，
            # 不要再靠 split('/') 猜 —— sub 现在可以是 '' 或 'A/B/C' 多层路径。
            rels = [r for r in favs]
            for i in range(0, len(rels), 400):
                chunk = rels[i:i + 400]
                ph = ",".join("?" * len(chunk))
                for r in self.wcon.execute(
                    f"SELECT DISTINCT cat,sub FROM images WHERE rel IN ({ph})", chunk
                ):
                    affected.add((r[0], r[1]))

            self.wcon.execute("DROP TABLE IF EXISTS temp.fav_tmp")
            self.wcon.execute("CREATE TEMP TABLE fav_tmp(rel TEXT PRIMARY KEY)")
            if favs:
                self.wcon.executemany(
                    "INSERT OR IGNORE INTO temp.fav_tmp(rel) VALUES(?)",
                    [(x,) for x in favs],
                )
            # 只改状态真正不同的行；idx_fav 让「当前已收藏」集合很小
            self.wcon.execute(
                "UPDATE images SET favorite=0 "
                "WHERE favorite=1 AND rel NOT IN (SELECT rel FROM temp.fav_tmp)"
            )
            self.wcon.execute(
                "UPDATE images SET favorite=1 "
                "WHERE favorite=0 AND rel IN (SELECT rel FROM temp.fav_tmp)"
            )
            self._refresh_fav_stats(affected)
            self.wcon.commit()

    def toggle_favorite(self, rel):
        with self.lock:
            row = self.wcon.execute(
                "SELECT favorite,cat,sub FROM images WHERE rel=?", (rel,)
            ).fetchone()
            if not row:
                return None
            new = 0 if row["favorite"] else 1
            self.wcon.execute("UPDATE images SET favorite=? WHERE rel=?", (new, rel))
            if new:
                self.favorites.add(rel)
            else:
                self.favorites.discard(rel)
            self._refresh_fav_stats({(row["cat"], row["sub"])})
            self.wcon.commit()
            return bool(new)

    def delete_category(self, cat, sub=None):
        """删除一级或二级分类的索引数据，返回被删除图片的相对路径集合。

        同时清理 dir_state / cat_stats / FTS / 内存收藏集合；物理文件由调用方先删。
        """
        with self.lock:
            if sub:
                # sub 可以是多级路径（A/B/C）：删父目录要连后代目录一起删
                where = "(cat=? AND (sub=? OR sub LIKE ? ESCAPE '\\'))"
                args = (cat, sub, self._like_esc(sub) + "/%")
            else:
                where, args = "cat=?", (cat,)
            rels = {
                r[0] for r in self.wcon.execute(
                    f"SELECT rel FROM images WHERE {where}", args
                )
            }
            if self.fts_available:
                try:
                    self.wcon.execute(
                        "CREATE TEMP TABLE IF NOT EXISTS del_rowids(rowid INTEGER PRIMARY KEY)"
                    )
                    self.wcon.execute("DELETE FROM temp.del_rowids")
                    self.wcon.execute(
                        f"INSERT INTO temp.del_rowids(rowid) "
                        f"SELECT rowid FROM images WHERE {where}", args
                    )
                    n_del = self.wcon.execute(
                        "SELECT COUNT(*) FROM fts WHERE rowid IN (SELECT rowid FROM temp.del_rowids)"
                    ).fetchone()[0]
                    self.wcon.execute(
                        "DELETE FROM fts WHERE rowid IN (SELECT rowid FROM temp.del_rowids)"
                    )
                    # fts_indexed 是真实行数口径，删除后必须同步递减，否则状态永远虚高
                    self.fts_indexed = max(0, self.fts_indexed - n_del)
                    self.fts_repair_done = False  # 让下一轮做一次缺口校验
                except sqlite3.Error:
                    pass
            self.wcon.execute(f"DELETE FROM images WHERE {where}", args)
            if sub:
                self.wcon.execute(
                    "DELETE FROM dir_state WHERE rel=? OR rel LIKE ? ESCAPE '\\'",
                    (f"{cat}/{sub}", f"{cat}/{self._like_esc(sub)}/%"),
                )
                self.wcon.execute(f"DELETE FROM cat_stats WHERE {where}", args)
            else:
                prefix = cat + "/"
                self.wcon.execute(
                    "DELETE FROM dir_state WHERE rel=? OR substr(rel,1,?)=?",
                    (cat, len(prefix), prefix),
                )
                self.wcon.execute("DELETE FROM cat_stats WHERE cat=?", (cat,))
            self.favorites -= rels
            self.wcon.commit()
            return rels

    def delete_images(self, rels):
        """删除单张/多张图片的索引数据，返回真正删掉的 rel 列表。

        物理文件由调用方先删（删不掉就不该进这里）。同步 images / FTS / cat_stats / 内存收藏。
        dir_state 故意不动：文件删掉后目录 mtime 必然变化，下一轮扫描会自己重算这一格，
        在这儿改反而容易和扫描线程打架。
        """
        targets = [r for r in dict.fromkeys(rels) if r]
        if not targets:
            return []
        with self.lock:
            rows = []
            for rel in targets:
                r = self.wcon.execute(
                    "SELECT cat,sub FROM images WHERE rel=?", (rel,)
                ).fetchone()
                if r:
                    rows.append((rel, r["cat"], r["sub"]))
            if not rows:
                return []
            rels_found = [x[0] for x in rows]

            # FTS 靠 rowid 对齐，必须在删 images 之前把 rowid 捞出来
            if self.fts_available:
                try:
                    self.wcon.execute(
                        "CREATE TEMP TABLE IF NOT EXISTS del_rowids(rowid INTEGER PRIMARY KEY)"
                    )
                    self.wcon.execute("DELETE FROM temp.del_rowids")
                    self.wcon.executemany(
                        "INSERT OR IGNORE INTO temp.del_rowids(rowid) "
                        "SELECT rowid FROM images WHERE rel=?",
                        [(x,) for x in rels_found],
                    )
                    n_del = self.wcon.execute(
                        "SELECT COUNT(*) FROM fts WHERE rowid IN (SELECT rowid FROM temp.del_rowids)"
                    ).fetchone()[0]
                    self.wcon.execute(
                        "DELETE FROM fts WHERE rowid IN (SELECT rowid FROM temp.del_rowids)"
                    )
                    self.fts_indexed = max(0, self.fts_indexed - n_del)
                    self.fts_repair_done = False   # 让下一轮做一次缺口校验
                except sqlite3.Error:
                    pass

            self.wcon.executemany(
                "DELETE FROM images WHERE rel=?", [(x,) for x in rels_found]
            )
            # cat_stats 按剩余行重算，比做减法稳（并发删除、重复请求都不会算歪）
            self._refresh_fav_stats({(c, s) for _, c, s in rows})
            self.favorites -= set(rels_found)
            self.wcon.commit()
            return rels_found

    def rename_category(self, cat, new_cat=None, sub=None, new_sub=None):
        """分类改名：同步 images(rel/id/cat/sub) / dir_state / cat_stats / FTS / 内存收藏。

        必须在物理目录改名成功之后调用；返回 [(旧 rel, 新 rel, mtime)]，
        供调用方迁移缩略图缓存和 favorites.json。
        失败时回滚本次事务并抛出，调用方据此把目录名改回去。
        """
        with self.lock:
            if new_cat is not None:
                rows = self.wcon.execute(
                    "SELECT rel, mtime, sub FROM images WHERE cat=?", (cat,)
                ).fetchall()
            else:
                # sub 可以是多级路径（A/B/C）：改父目录名要连后代目录一起改
                rows = self.wcon.execute(
                    "SELECT rel, mtime, sub FROM images "
                    "WHERE cat=? AND (sub=? OR sub LIKE ? ESCAPE '\\')",
                    (cat, sub, self._like_esc(sub) + "/%"),
                ).fetchall()

            pairs = []
            updates = []
            for r in rows:
                old_rel = r["rel"]
                old_sub = r["sub"]
                if new_cat is not None:
                    # 一级改名：整条 rel 换前缀，sub 原样保留
                    new_rel = new_cat + old_rel[len(cat):]
                    row_cat, row_sub = new_cat, old_sub
                else:
                    # 二级改名：只换目录前缀，后代的路径尾巴（'/A/B'）保持不变
                    name = old_rel.rsplit("/", 1)[-1]
                    tail = old_sub[len(sub):] if sub else ""
                    row_sub = new_sub + tail
                    row_cat = cat
                    new_rel = f"{cat}/{row_sub}/{name}"
                pairs.append((old_rel, new_rel, r["mtime"]))
                updates.append((new_rel, encode_id(new_rel), row_cat, row_sub, old_rel))
            rel_map = {o: n for o, n, _ in pairs}

            try:
                if updates:
                    # id 是 rel 的 base64 编码，必须一起改，否则前端拿到的 id 指向旧路径。
                    # rel 有 UNIQUE 约束：批量改名时新旧集合在 BINARY 比较下无交集，不会冲突。
                    # 注意 sub 不能再用 new_rel.split('/')[1] 推 —— 多级路径会被截断成第一段。
                    self.wcon.executemany(
                        "UPDATE images SET rel=?, id=?, cat=?, sub=? WHERE rel=?", updates
                    )

                if new_cat is not None:
                    for r in self.wcon.execute("SELECT rel FROM dir_state").fetchall():
                        d = r["rel"]
                        if d == cat or d.startswith(cat + "/"):
                            self.wcon.execute(
                                "UPDATE dir_state SET rel=? WHERE rel=?",
                                (new_cat + d[len(cat):], d),
                            )
                    self.wcon.execute(
                        "UPDATE cat_stats SET cat=? WHERE cat=?", (new_cat, cat)
                    )
                else:
                    # dir_state / cat_stats 都要带上后代目录（多级路径）
                    old_prefix, new_prefix = f"{cat}/{sub}", f"{cat}/{new_sub}"
                    for r in self.wcon.execute(
                        "SELECT rel FROM dir_state WHERE rel=? OR rel LIKE ? ESCAPE '\\'",
                        (old_prefix, f"{cat}/{self._like_esc(sub)}/%"),
                    ).fetchall():
                        d = r["rel"]
                        self.wcon.execute(
                            "UPDATE dir_state SET rel=? WHERE rel=?",
                            (new_prefix + d[len(old_prefix):], d),
                        )
                    for r in self.wcon.execute(
                        "SELECT sub FROM cat_stats WHERE cat=? AND (sub=? OR sub LIKE ? ESCAPE '\\')",
                        (cat, sub, self._like_esc(sub) + "/%"),
                    ).fetchall():
                        ns = new_sub + r["sub"][len(sub):]
                        # (cat,sub) 是主键：目标位置若有残留统计行（目录已不在），先清掉再改名
                        self.wcon.execute(
                            "DELETE FROM cat_stats WHERE cat=? AND sub=?", (cat, ns)
                        )
                        self.wcon.execute(
                            "UPDATE cat_stats SET sub=? WHERE cat=? AND sub=?",
                            (ns, cat, r["sub"]),
                        )

                # FTS 的 text 里含 cat/sub，rowid 不变但要重写文本，否则改名后搜旧名还有结果
                if self.fts_available:
                    if new_cat is not None:
                        frows = self.wcon.execute(
                            "SELECT rowid,name,cat,sub,prompt FROM images WHERE cat=?",
                            (new_cat,),
                        ).fetchall()
                    else:
                        frows = self.wcon.execute(
                            "SELECT rowid,name,cat,sub,prompt FROM images "
                            "WHERE cat=? AND (sub=? OR sub LIKE ? ESCAPE '\\')",
                            (cat, new_sub, self._like_esc(new_sub) + "/%"),
                        ).fetchall()
                    if frows:
                        self.wcon.executemany(
                            "INSERT OR REPLACE INTO fts(rowid,text) VALUES(?,?)",
                            [
                                (r["rowid"],
                                 f"{r['name']} {r['cat']} {r['sub']} {r['prompt'] or ''}")
                                for r in frows
                            ],
                        )

                if rel_map:
                    self.favorites = {rel_map.get(x, x) for x in self.favorites}
                self.wcon.commit()
            except Exception:
                try:
                    self.wcon.rollback()
                except Exception:
                    pass
                raise
            return pairs

    def _rebuild_fts(self):
        """只重置 FTS 游标，由后台线程分片补索引，避免启动阻塞。"""
        with self.lock:
            try:
                self.wcon.execute("DELETE FROM fts")
                self.wcon.execute("DELETE FROM fts_id")
                self._meta_set("fts_last_rowid", "0")
                self.wcon.commit()
                self.fts_indexed = 0
                self.fts_repair_done = False
            except Exception:
                pass

    def _fts_step(self, limit=5000):
        """增量写 FTS。优先补「有图无索引」的缺口，其次按 rowid 游标推进。

        缺口来源：游标已前移但插入失败（旧实现 try/except 只做 pass）、
        或因删除/重建造成 rowid 不连续。只靠单调游标会永久漏索引。
        """
        if not self.fts_available:
            return False
        with self.lock:
            if not self.wcon:
                return False
            try:
                rows = []
                # 1) 缺口修复：images 中存在但 fts 中缺失的行（走 fts rowid 等值 join，代价可控）
                if not self.fts_repair_done or self._fts_err:
                    rows = self.wcon.execute(
                        "SELECT i.rowid AS rowid, i.name AS name, i.cat AS cat, "
                        "       i.sub AS sub, i.prompt AS prompt "
                        "FROM images i LEFT JOIN fts f ON f.rowid = i.rowid "
                        "WHERE f.rowid IS NULL ORDER BY i.rowid LIMIT ?",
                        (limit,),
                    ).fetchall()
                # 2) 正常路径：按游标推进，覆盖新扫描进来的行
                if not rows:
                    last = int(self._meta_get("fts_last_rowid", "0") or 0)
                    rows = self.wcon.execute(
                        "SELECT rowid,name,cat,sub,prompt FROM images "
                        "WHERE rowid>? ORDER BY rowid LIMIT ?",
                        (last, limit),
                    ).fetchall()
                if not rows:
                    # 注意：这里每 0.5s 会被轮询一次，绝不能做 COUNT(*) 全表扫描；
                    # MAX(rowid) 在 rowid B-tree 上是 O(1)。
                    max_rowid = self.wcon.execute(
                        "SELECT COALESCE(MAX(rowid),0) FROM images"
                    ).fetchone()[0]
                    self._meta_set("fts_last_rowid", str(max_rowid))
                    self.fts_repair_done = True
                    self._fts_err = 0
                    self.wcon.commit()
                    return False
                self.wcon.executemany(
                    "INSERT OR REPLACE INTO fts(rowid,text) VALUES(?,?)",
                    [
                        (r["rowid"], f"{r['name']} {r['cat']} {r['sub']} {r['prompt'] or ''}")
                        for r in rows
                    ],
                )
                new_last = rows[-1]["rowid"]
                if new_last > int(self._meta_get("fts_last_rowid", "0") or 0):
                    self._meta_set("fts_last_rowid", str(new_last))
                # 两条取行路径都保证 rows 是「此前没有 FTS 行」的新行，增量计数即可，
                # 避免千万级下每轮都 COUNT(*)。启动时用真实 count 校正一次。
                self.fts_indexed += len(rows)
                self._fts_err = 0
                self.wcon.commit()
                return True
            except sqlite3.Error as e:
                # 不永久关闭：偶发锁冲突/单行异常不应让整个搜索能力消失
                try:
                    self.wcon.rollback()
                except Exception:
                    pass
                self._fts_err = getattr(self, "_fts_err", 0) + 1
                if self._fts_err in (1, 10, 100):
                    print(f"[索引] FTS 写入失败（第 {self._fts_err} 次）：{e}", flush=True)
                if self._fts_err >= 100:
                    self.fts_available = False
                    print("[索引] FTS 连续失败 100 次，已降级为 LIKE 搜索", flush=True)
                return False

    def _size_step(self, limit=400):
        """后台补宽高。

        游标只向前走，但「走过」不等于「成功」：
          1) 文件当时读不出来（正在拷贝 / 路径异常）时这一批整批落空，游标却照样前进；
          2) SQLite 会复用被删掉的最大 rowid，游标越过最大 rowid 之后，
             新插入的行 rowid 反而比游标小，`rowid>?` 永远查不到它们。
        两者叠加就是「一次失败 = 永久缺宽高」。实测 test 分类 1057 张全是 w=0，
        前端拿不到比例只能按 3:4 兜底，看起来就是所有卡片一样高。
        所以：走到尽头但仍有缺尺寸的行，回卷重扫；连续 MAX_SWEEPS 轮扫不干净才认栽。
        """
        with self.lock:
            if not self.wcon or not self.root:
                return False
            last = int(self._meta_get("size_last_rowid", "0") or 0)
            rows = self.wcon.execute(
                "SELECT rowid,id,rel FROM images "
                "WHERE rowid>? AND (w=0 OR h=0) ORDER BY rowid LIMIT ?",
                (last, limit),
            ).fetchall()
            if not rows:
                missing = self.wcon.execute(
                    "SELECT COUNT(*) FROM images WHERE w=0 OR h=0"
                ).fetchone()[0]
                if not missing:
                    # 全部补齐，收工；把轮次清零，下次有新图时还能再回卷
                    self._meta_set("size_sweeps", "0")
                    return False
                sweeps = int(self._meta_get("size_sweeps", "0") or 0)
                if sweeps >= self.SIZE_MAX_SWEEPS:
                    return False
                self._meta_set("size_sweeps", str(sweeps + 1))
                self._meta_set("size_last_rowid", "0")
                print(f"[索引] 仍有 {missing} 张缺宽高，回卷第 {sweeps + 1} 轮", flush=True)
                return True
            updates = []
            for r in rows:
                w, h = image_size(self.root / r["rel"])
                if w and h:
                    updates.append((w, h, r["id"]))
            if updates:
                self.wcon.executemany(
                    "UPDATE images SET w=?,h=? WHERE id=?", updates
                )
            self._meta_set("size_last_rowid", str(rows[-1]["rowid"]))
            self.wcon.commit()
            return True

    def _fts_loop(self):
        while self.fts_running:
            try:
                if not self._fts_step(5000):
                    time.sleep(0.5)
            except Exception as e:
                print(f"[索引] FTS 后台异常: {e}", flush=True)
                time.sleep(1.0)

    def _size_loop(self):
        while self.size_running:
            try:
                if self.scanning:
                    time.sleep(0.2)
                    continue
                if not self._size_step(400):
                    time.sleep(1.0)
            except Exception as e:
                print(f"[索引] 尺寸补全异常: {e}", flush=True)
                time.sleep(1.0)

    MAX_DEPTH = 8       # 兜底：防止诡异的符号链接环或超深目录把扫描拖死

    def _scan_once(self, order):
        """增量扫描：任意层级目录，空目录也登记。

        规则（用户视角）：一级目录 = 一级分类，它下面的每一层子目录 = 下一级分类，
        每一层都可以直接放图片。所以：
        - images.sub 存「一级目录之后」的相对路径，'' 表示图片就放在一级目录里
        - cat_stats 每个目录一行，哪怕 0 张图 —— 空分类要能在侧栏看见
        - dir_state 的 rel 就是「cat」或「cat/sub/sub2...」，删除判定按 rel 前缀精确比对

        优化点保持不变：os.scandir + DirEntry.stat、扫描阶段不读图片头（宽高交给 _size_loop）。
        """
        root = self.root
        if not root or not root.is_dir():
            return
        with self.lock:
            dir_state = {
                r["rel"]: (r["mtime"], r["count"])
                for r in self.wcon.execute("SELECT rel,mtime,count FROM dir_state")
            }

        seen = set()
        changed = 0
        scanned = 0
        pending_rows = 0
        dirty = set()          # 这一轮真正有变化的分类，用来打版本号

        def collect(dir_path):
            """列出目录直接包含的图片和子目录（都跳过隐藏项）。"""
            files, subs = [], []
            try:
                with os.scandir(dir_path) as it:
                    for e in it:
                        name = e.name
                        if name.startswith("."):
                            continue
                        try:
                            if e.is_dir(follow_symlinks=False):
                                subs.append(e)
                            elif os.path.splitext(name)[1].lower() in IMAGE_EXTS:
                                st = e.stat(follow_symlinks=False)
                                files.append((name, st.st_size, int(st.st_mtime)))
                        except OSError:
                            continue
            except OSError:
                return None, None
            subs.sort(key=lambda x: x.name)
            return files, subs

        def apply_dir(rel_dir, cat, sub, files, dir_mtime):
            nonlocal changed, scanned, pending_rows
            seen.add(rel_dir)
            old_state = dir_state.get(rel_dir)
            if old_state and old_state[0] == dir_mtime and old_state[1] == len(files):
                return
            changed += 1
            scanned += len(files)
            dirty.add(cat)

            with self.lock:
                old_favs = {
                    r["rel"]: r["favorite"]
                    for r in self.wcon.execute(
                        "SELECT rel,favorite FROM images WHERE cat=? AND sub=?", (cat, sub)
                    )
                }
                rows = []
                new_rels = set()
                fav_count = 0
                for name, size, mtime in files:
                    rel = f"{cat}/{sub}/{name}" if sub else f"{cat}/{name}"
                    new_rels.add(rel)
                    fav = old_favs.get(rel)
                    if fav is None:
                        fav = 1 if rel in self.favorites else 0
                    fav_count += fav
                    rows.append((
                        encode_id(rel), rel, cat, sub, name,
                        0, 0, size, mtime, fav,
                    ))

                gone = set(old_favs) - new_rels
                if rows:
                    self.wcon.executemany("""
                        INSERT INTO images(id,rel,cat,sub,name,w,h,size,mtime,favorite)
                        VALUES(?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(rel) DO UPDATE SET
                            size=excluded.size, mtime=excluded.mtime,
                            favorite=excluded.favorite
                    """, rows)
                if gone:
                    self.wcon.executemany(
                        "DELETE FROM images WHERE rel=?", [(x,) for x in gone]
                    )
                # 关键：即使 0 张也写一行，空分类才会出现在侧栏
                self._upsert_stats(cat, sub, len(rows), fav_count)
                self.wcon.execute(
                    "INSERT INTO dir_state(rel,mtime,count) VALUES(?,?,?) "
                    "ON CONFLICT(rel) DO UPDATE SET "
                    "mtime=excluded.mtime,count=excluded.count",
                    (rel_dir, dir_mtime, len(files)),
                )
                pending_rows += len(rows) + len(gone)
                if pending_rows >= self._bulk_rows:
                    self.wcon.commit()
                    pending_rows = 0

        def walk(dir_path, cat, sub, depth):
            files, subs = collect(dir_path)
            if files is None:
                return
            try:
                mtime = int(os.stat(dir_path).st_mtime)
            except OSError:
                mtime = 0
            rel_dir = f"{cat}/{sub}" if sub else cat
            apply_dir(rel_dir, cat, sub, files, mtime)
            if depth >= self.MAX_DEPTH:
                return
            for e in subs:
                walk(e.path, cat, f"{sub}/{e.name}" if sub else e.name, depth + 1)

        try:
            cat_entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError:
            return

        for cat_entry in cat_entries:
            try:
                if not cat_entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            cat = cat_entry.name
            if cat in FIXED_CATS or cat.startswith("."):
                continue  # 上传图片/珍藏馆是虚拟分类
            walk(cat_entry.path, cat, "", 1)

        # 磁盘上已经不存在的目录：把它们名下的图片行和统计行一起清掉
        stale = [d for d in dir_state if d not in seen]
        with self.lock:
            for d in stale:
                parts = d.split("/")
                cat = parts[0]
                sub = "/".join(parts[1:])
                self.wcon.execute("DELETE FROM images WHERE cat=? AND sub=?", (cat, sub))
                self.wcon.execute("DELETE FROM cat_stats WHERE cat=? AND sub=?", (cat, sub))
                self.wcon.execute("DELETE FROM dir_state WHERE rel=?", (d,))
                dirty.add(cat)      # 目录被删掉，也要通知前端
            self.wcon.commit()

        # 只有真有变化才自增版本，避免目录 mtime 抖动（比如 .DS_Store）也算一次刷新
        if dirty:
            with self.lock:
                self.rev += 1
                for c in dirty:
                    self.cat_rev[c] = self.rev
                try:
                    self._meta_set("rev", self.rev)
                    self.wcon.commit()
                except sqlite3.Error:
                    pass

        # 自愈：cat_stats 里不允许存在「磁盘上已经没有的目录」的残留行。
        # 旧版本按 rel.split('/') 猜 sub，曾把文件名写成 sub 生成幽灵分类，这里一并清掉。
        with self.lock:
            ghosts = []
            for r in self.wcon.execute("SELECT cat, sub FROM cat_stats"):
                rel = f"{r['cat']}/{r['sub']}" if r["sub"] else r["cat"]
                if rel not in seen:
                    ghosts.append((r["cat"], r["sub"]))
            if ghosts:
                self.wcon.executemany(
                    "DELETE FROM cat_stats WHERE cat=? AND sub=?", ghosts
                )
                self.wcon.commit()

        self.last_scan = time.time()
        self.progress = {"scanned": scanned, "changed_dirs": changed}

    def start(self, order, root=None):
        if root is not None:
            self.open(root)
        with self.lock:
            if self.running:
                return
            self.running = True
            # 尺寸游标升级：新逻辑每个 rowid 只探测一次，首次启用从头开始
            if self._meta_get("size_schema_v2", "") != "1":
                self._meta_set("size_last_rowid", "0")
                self._meta_set("size_schema_v2", "1")
                self.wcon.commit()
        self._order = list(order)

        def loop():
            # 启动时立即做一次全量/增量扫描
            while self.running:
                try:
                    self.scanning = True
                    self._scan_once(self._order)
                except Exception as e:
                    print(f"[索引] 扫描异常: {e}", flush=True)
                finally:
                    self.scanning = False
                time.sleep(self.poll_interval)

        self.fts_running = True
        self.size_running = True
        self._fts_thread = threading.Thread(target=self._fts_loop, daemon=True, name="gallery-fts")
        self._size_thread = threading.Thread(target=self._size_loop, daemon=True, name="gallery-size")
        self._fts_thread.start()
        self._size_thread.start()
        self._thread = threading.Thread(target=loop, daemon=True, name="gallery-index")
        self._thread.start()

    def set_order(self, order):
        self._order = list(order)

    def refresh(self):
        """供上传/收藏后主动触发一次增量扫描，避免等待 poll 间隔。

        并发上传会同时打进来，用非阻塞锁做「合并触发」：已有扫描在跑就直接返回，
        那一轮会看到当前磁盘状态，不会漏掉文件。
        """
        if not hasattr(self, "_order"):
            return
        if not self._refresh_lock.acquire(blocking=False):
            return
        try:
            self.scanning = True
            self._scan_once(self._order)
        finally:
            self.scanning = False
            self._refresh_lock.release()

    def status(self):
        with self.lock:
            total = self.con.execute(
                "SELECT COALESCE(SUM(n),0) FROM cat_stats"
            ).fetchone()[0]
            return {
                "indexing": self.scanning,
                "total": total,
                "lastScan": self.last_scan,
                "ftsIndexed": self.fts_indexed,
                "ftsTotal": total,
                "progress": dict(self.progress),
            }

    def dir_list(self):
        """所有「真实存在」的分类目录（rel 形式：cat 或 cat/sub/...）。

        和 category_tree 的区别：树里还混着 catalog.json 里只有名字、磁盘上没有目录的项，
        这里只认扫描器真的扫到过的目录，用来判断「要不要补建文件夹」。
        """
        with self.lock:
            return [r[0] for r in self.con.execute("SELECT rel FROM dir_state ORDER BY rel")]

    def cat_list(self):
        """当前索引里存在的一级分类（含用户在 Finder 里新建的）。

        侧栏顺序以 catalog.json 为准，但磁盘上新出现的文件夹必须补进来，
        否则「建个文件夹就当一级分类」这件事在页面上完全看不到。
        """
        with self.lock:
            return [
                r[0] for r in self.con.execute(
                    "SELECT DISTINCT cat FROM cat_stats ORDER BY cat"
                )
            ]

    def changes_since(self, since=0):
        """磁盘变更的轻量快照：版本号 + since 之后变过的分类 + 总数。

        前端每两秒问一次，返回体只有几十字节；rev 没变就什么都不用做。
        since 传 0 表示「只要基线」，changed 留空，避免首次连接就把整个库重载一遍。
        """
        with self.lock:
            rev = self.rev
            changed = []
            if since and 0 < since < rev:
                changed = sorted(c for c, r in self.cat_rev.items() if r > since)
            total = self.con.execute(
                "SELECT COALESCE(SUM(n),0) FROM cat_stats"
            ).fetchone()[0]
            return {
                "rev": rev,
                "changed": changed,
                "total": total,
                "scanning": bool(self.scanning),
            }

    def stop(self):
        self.running = False
        self.fts_running = False
        self.size_running = False
        for t in (self._thread, self._fts_thread, self._size_thread):
            try:
                if t:
                    t.join(timeout=2)
            except Exception:
                pass
        with self.lock:
            for c in (self.con, self.wcon):
                try:
                    if c:
                        c.close()
                except Exception:
                    pass

    # ---------- 查询 API ----------
    @staticmethod
    def _like_esc(s):
        """LIKE 前缀匹配的转义：目录名里的 % _ \\ 都要当字面量。"""
        return str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _subtree(cat, sub):
        """分类前缀条件：点父分类时要把所有后代目录里的图一起看到。

        sub='' 表示一级目录本身，此时不加 sub 条件（整棵子树）。
        LIKE 里的 % _ \\ 都要转义，否则目录名带下划线会误匹配。
        """
        conds, args = ["cat=?"], [cat]
        if sub:
            conds.append("(sub=? OR sub LIKE ? ESCAPE '\\')")
            args += [sub, GalleryIndex._like_esc(sub) + "/%"]
        return " AND ".join(conds), args

    def count(self, cat="", sub="", favorite_only=False, q=""):
        with self.lock:
            if q:
                return self._search_count(cat, sub, favorite_only, q)
            col = "SUM(fav)" if favorite_only else "SUM(n)"
            # 走统计缓存：无筛选=全部，分类筛选=该分类整棵子树
            if cat == FAV_CAT:
                r = self.con.execute("SELECT SUM(fav) FROM cat_stats").fetchone()[0]
                return r or 0
            if cat:
                where, args = self._subtree(cat, sub)
                r = self.con.execute(f"SELECT {col} FROM cat_stats WHERE {where}", args).fetchone()[0]
                return r or 0
            r = self.con.execute(f"SELECT {col} FROM cat_stats").fetchone()[0]
            return r or 0

    def _build_where(self, cat, sub, favorite_only):
        conds, args = ["1=1"], []
        if cat:
            if cat == FAV_CAT:
                conds.append("favorite=1")
                if sub:
                    conds.append("cat=?"); args.append(sub)
            else:
                w, a = self._subtree(cat, sub)
                conds.append(w)
                args += a
        if favorite_only:
            conds.append("favorite=1")
        return " AND ".join(conds), args
    def _build_where(self, cat, sub, favorite_only):
        conds, args = ["1=1"], []
        if cat:
            if cat == FAV_CAT:
                conds.append("favorite=1")
            else:
                conds.append("cat=?"); args.append(cat)
        if sub:
            if cat == FAV_CAT:
                conds.append("sub=?"); args.append(sub)  # 珍藏馆 sub=原一级分类
            else:
                conds.append("sub=?"); args.append(sub)
        if favorite_only:
            conds.append("favorite=1")
        return " AND ".join(conds), args

    def _search_count(self, cat, sub, favorite_only, q):
        ids = self._search_ids(q)
        if ids is None:
            where, args = self._build_where(cat, sub, favorite_only)
            like = "%" + q + "%"
            return self.con.execute(
                f"SELECT COUNT(*) FROM images WHERE {where} AND (name LIKE ? OR cat LIKE ? OR sub LIKE ?)",
                args + [like, like, like],
            ).fetchone()[0]
        if not ids:
            return 0
        ph = ",".join("?" * len(ids))
        where, args = self._build_where(cat, sub, favorite_only)
        return self.con.execute(
            f"SELECT COUNT(*) FROM images WHERE {where} AND id IN ({ph})", args + ids
        ).fetchone()[0]

    def _search_ids(self, q):
        # trigram 分词要求至少 3 个字符：2 字中文（「婉儿」「上官」）和 2 字母缩写
        # 在 FTS 里必然 0 命中，这里直接退回 LIKE，避免「搜不到」的体感 bug。
        if len(q) < 3:
            return None
        try:
            # 包成 phrase 并转义内部双引号：把 - " * ( ) 等 FTS5 语法字符全部当字面量，
            # 既防注入又保证子串语义（trigram 的本意就是子串匹配）。
            safe = '"' + q.replace('"', '""') + '"'
            rows = self.con.execute(
                "SELECT i.id FROM fts JOIN images i ON i.rowid=fts.rowid WHERE fts MATCH ? LIMIT 50000",
                (safe,),
            ).fetchall()
            return [r[0] for r in rows]
        except Exception:
            return None

    def query(self, cat="", sub="", favorite_only=False, q="", sort="mtime", offset=0, limit=100):
        with self.lock:
            where, args = self._build_where(cat, sub, favorite_only)
            if q:
                ids = self._search_ids(q)
                if ids is not None:
                    if not ids:
                        return []
                    ph = ",".join("?" * len(ids))
                    where += f" AND id IN ({ph})"
                    args += ids
                else:
                    like = "%" + q + "%"
                    where += " AND (name LIKE ? OR cat LIKE ? OR sub LIKE ? OR prompt LIKE ?)"
                    args += [like, like, like, like]
            order = {
                "mtime": "mtime DESC", "name": "name ASC", "size": "size DESC",
            }.get(sort, "mtime DESC")
            sql = f"SELECT * FROM images WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?"
            rows = self.con.execute(sql, args + [limit, offset]).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _build_nodes(entries):
        """entries: [(sub路径, n, fav)] → {路径: 节点}，'' 是一级目录本身。

        目录 A/B/C 即使 A、B 自己没有图片，也会因为 C 存在而被自动补出节点，
        所以「只在深层放图」也能在侧栏看到完整的层级链路。
        """
        nodes = {"": {"name": "", "path": "", "own": 0, "fav": 0, "kids": []}}
        for sub, n, fav in entries:
            parts = sub.split("/") if sub else []
            cur = ""
            for i, seg in enumerate(parts):
                p = "/".join(parts[:i + 1])
                if p not in nodes:
                    nodes[p] = {"name": seg, "path": p, "own": 0, "fav": 0, "kids": []}
                    nodes[cur]["kids"].append(p)
                cur = p
            nodes[cur]["own"] += n
            nodes[cur]["fav"] += fav
        return nodes

    def category_tree(self, order, catalog):
        """从统计缓存表读分类计数，O(分类数) 而非 O(图片数)。

        节点结构：{name, path, own, count, subs}；path 是「一级目录之后」的相对路径，
        count 含全部后代（点父分类看到的就是这个数），own 才是这一层直接放的图片数。
        """
        with self.lock:
            rows = [dict(r) for r in self.con.execute("SELECT cat, sub, n, fav FROM cat_stats")]

        per_cat, fav_by_cat = {}, {}
        for r in rows:
            per_cat.setdefault(r["cat"], []).append((r["sub"], r["n"], r["fav"]))
            if r["fav"]:
                # 珍藏馆的「图片数」是收藏数，所以把 fav 当 n 传给 _build_nodes
                fav_by_cat.setdefault(r["cat"], []).append((r["sub"], r["fav"], 0))

        def finalize(nodes, path, order_hint=None, depth=0):
            node = nodes[path]
            kids = list(node["kids"])
            # 「未分类」永远排第一：角色没匹配上的图都堆在这，放最前方便处理
            idx = {q: i for i, q in enumerate(order_hint)} if order_hint else None
            def sort_key(p):
                name = nodes[p]["name"]
                head = 0 if name == "未分类" else 1
                if idx is not None:
                    return (head, idx.get(p, len(idx)), name)
                return (head, name)
            kids.sort(key=sort_key)
            subs = [finalize(nodes, p, order_hint, depth + 1) for p in kids]
            # depth==0 的根层，直接子节点就是「二级分类」（path 是一级之后的相对路径）：
            # 按图片总数降序，图多的排前面
            if depth == 0:
                subs.sort(key=lambda s: -s["count"])
            # depth==1 是二级节点层，它的 subs 是三级角色：
            # 未分类排第一，其余按图片数量降序
            elif depth == 1:
                subs.sort(key=lambda s: (0 if s["name"] == "未分类" else 1, -s["count"]))
            return {
                "name": node["name"], "path": path, "own": node["own"],
                "count": node["own"] + sum(s["count"] for s in subs), "subs": subs,
            }

        cats = []
        for name in order:
            if name == "上传图片":
                cats.append({"name": name, "path": "", "own": 0, "count": 0,
                             "subs": [], "kind": "upload"})
                continue
            if name == FAV_CAT:
                subs, total = [], 0
                for c in sorted(fav_by_cat):
                    root = finalize(self._build_nodes(fav_by_cat[c]), "")
                    subs.append({"name": c, "path": "", "own": root["own"],
                                 "count": root["count"], "subs": root["subs"]})
                    total += root["count"]
                cats.append({"name": name, "path": "", "own": 0, "count": total,
                             "subs": subs, "kind": "favorite"})
                continue
            root = finalize(self._build_nodes(per_cat.get(name, [])), "",
                            catalog.get(name, []))
            cats.append({"name": name, "path": "", "own": root["own"],
                         "count": root["count"], "subs": root["subs"], "kind": "normal"})
        return cats

    def total(self):
        with self.lock:
            r = self.con.execute("SELECT SUM(n) FROM cat_stats").fetchone()[0]
            return r or 0


index = GalleryIndex()
