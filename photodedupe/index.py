"""Scanning a photo library and caching results in SQLite.

Re-runs are incremental: a file is only re-analysed when its size or
modification time changed.
"""
from __future__ import annotations

import hashlib
import multiprocessing as mp
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Callable, Iterable, List, Optional

from .imaging import analyze_file, supported_extensions

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT UNIQUE NOT NULL,
    size INTEGER, mtime_ns INTEGER, sha TEXT,
    width INTEGER, height INTEGER, format TEXT,
    date_taken TEXT, camera TEXT, has_gps INTEGER, has_exif INTEGER,
    phash BLOB, dhash BLOB, detail REAL, color BLOB, error TEXT,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_sha ON files(sha);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

COLUMNS = [
    "path", "size", "mtime_ns", "sha", "width", "height", "format",
    "date_taken", "camera", "has_gps", "has_exif", "phash", "dhash",
    "detail", "color", "error",
]


def default_db_path(root: str) -> str:
    root = os.path.realpath(root)
    slug = "".join(c if c.isalnum() else "_" for c in os.path.basename(root) or "root")[:40]
    digest = hashlib.sha1(root.encode()).hexdigest()[:10]
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        d = os.path.join(os.environ["LOCALAPPDATA"], "photo-dedupe")
    else:
        d = os.path.join(os.path.expanduser("~"), ".photo-dedupe")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{slug}-{digest}.sqlite")


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(files)")}
        if "color" not in have:  # upgrade older index files
            self.conn.execute("ALTER TABLE files ADD COLUMN color BLOB")
        self.conn.commit()

    # meta key/value store
    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_meta(self, key: str, value) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.conn.commit()

    def known(self) -> dict:
        return {
            r["path"]: (r["size"], r["mtime_ns"])
            for r in self.conn.execute("SELECT path, size, mtime_ns FROM files")
        }

    def upsert_many(self, recs: Iterable[dict]) -> None:
        cols = ",".join(COLUMNS)
        qs = ",".join("?" for _ in COLUMNS)
        upd = ",".join(f"{c}=excluded.{c}" for c in COLUMNS if c != "path")
        self.conn.executemany(
            f"INSERT INTO files({cols}) VALUES({qs}) ON CONFLICT(path) DO UPDATE SET {upd}",
            [tuple(r.get(c) for c in COLUMNS) for r in recs],
        )
        self.conn.commit()

    def delete_paths(self, paths: Iterable[str]) -> None:
        self.conn.executemany("DELETE FROM files WHERE path=?", [(p,) for p in paths])
        self.conn.commit()

    def rename_path(self, old: str, new: str) -> None:
        self.conn.execute("UPDATE files SET path=? WHERE path=?", (new, old))
        self.conn.commit()

    def set_done(self, paths: Iterable[str], done: bool) -> None:
        self.conn.executemany(
            "UPDATE files SET done=? WHERE path=?", [(1 if done else 0, p) for p in paths]
        )
        self.conn.commit()

    def all_rows(self) -> List[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM files ORDER BY path COLLATE NOCASE").fetchall()


SKIP_DIRS = {"$recycle.bin", "system volume information", "@eadir", "#recycle", "__macosx"}


def find_images(root: str, exclude: Iterable[str] = ()) -> List[str]:
    exts = supported_extensions()
    exclude = [os.path.realpath(e) for e in exclude if e]
    out = []
    root = os.path.normpath(os.path.abspath(root))
    for dirpath, dirnames, filenames in os.walk(root):
        real = os.path.realpath(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if not d.startswith(".")
            and not d.endswith(".photoslibrary")
            and d.lower() not in SKIP_DIRS
            and os.path.realpath(os.path.join(dirpath, d)) not in exclude
        ]
        if any(real == e for e in exclude):
            continue
        for fn in filenames:
            if fn.startswith("._") or fn.startswith("."):
                continue  # macOS resource forks / hidden files
            if os.path.splitext(fn)[1].lower() in exts:
                out.append(os.path.join(dirpath, fn))
    return out


ProgressFn = Callable[[int, int, str], None]


def scan(
    root: str,
    db: Database,
    workers: Optional[int] = None,
    exclude: Iterable[str] = (),
    progress: Optional[ProgressFn] = None,
    cancelled: Callable[[], bool] = lambda: False,
    rescan: bool = False,
) -> dict:
    """Index `root` into `db`. Returns a small stats dict."""
    t0 = time.time()
    if progress:
        progress(0, 0, "Finding image files…")
    paths = find_images(root, exclude)
    known = db.known()
    present = set(paths)
    gone = [p for p in known if p not in present]
    if gone:
        db.delete_paths(gone)

    todo = []
    for p in paths:
        if rescan or p not in known:
            todo.append(p)
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue
        if known[p] != (st.st_size, st.st_mtime_ns):
            todo.append(p)

    total = len(todo)
    stats = {"found": len(paths), "analysed": 0, "removed": len(gone), "errors": 0}
    if total:
        workers = workers or max(1, (os.cpu_count() or 2))
        batch: List[dict] = []
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
            futs = [ex.submit(analyze_file, p) for p in todo]
            for n, fut in enumerate(as_completed(futs), 1):
                if cancelled():
                    ex.shutdown(wait=False, cancel_futures=True)
                    break
                rec = fut.result()
                if rec.get("error"):
                    stats["errors"] += 1
                if "size" in rec:  # skip files that vanished
                    batch.append(rec)
                if len(batch) >= 200:
                    db.upsert_many(batch)
                    batch.clear()
                if progress and (n % 10 == 0 or n == total):
                    el = time.time() - t0
                    rate = n / el if el else 0
                    eta = (total - n) / rate if rate else 0
                    progress(n, total, f"Analysing images… {n:,}/{total:,}  ({rate:.0f}/s, ~{eta:.0f}s left)")
                stats["analysed"] = n
        if batch:
            db.upsert_many(batch)
    stats["seconds"] = time.time() - t0
    return stats
