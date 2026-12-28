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
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from typing import Callable, Iterable, List, Optional, Sequence

from .imaging import analyze_file, supported_extensions
from .video import HAVE_VIDEO, VIDEO_EXTS, analyze_video, is_video

IMAGE, VIDEO = "image", "video"
ALL_KINDS = (IMAGE, VIDEO)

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
-- finished video comparisons, keyed by fingerprint so they survive moves/undo
CREATE TABLE IF NOT EXISTS video_seen (key TEXT PRIMARY KEY, version INTEGER);
CREATE TABLE IF NOT EXISTS video_links (
    a TEXT, b TEXT, version INTEGER, link TEXT, PRIMARY KEY (a, b)
);
"""

# columns added after the first release: (name, SQL type)
ADDED_COLUMNS = [
    ("color", "BLOB"), ("kind", "TEXT"), ("duration", "REAL"), ("fps", "REAL"),
    ("vcodec", "TEXT"), ("acodec", "TEXT"), ("bitrate", "INTEGER"), ("vfp", "BLOB"),
]

COLUMNS = [
    "path", "size", "mtime_ns", "sha", "width", "height", "format",
    "date_taken", "camera", "has_gps", "has_exif", "phash", "dhash",
    "detail", "color", "error", "kind", "duration", "fps", "vcodec", "acodec",
    "bitrate", "vfp",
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
        for name, sql_type in ADDED_COLUMNS:  # upgrade older index files
            if name not in have:
                self.conn.execute(f"ALTER TABLE files ADD COLUMN {name} {sql_type}")
        self.conn.execute("UPDATE files SET kind='image' WHERE kind IS NULL")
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

    def all_rows(self, kinds: Sequence[str] = ALL_KINDS) -> List[sqlite3.Row]:
        marks = ",".join("?" for _ in kinds)
        return self.conn.execute(
            f"SELECT * FROM files WHERE kind IN ({marks}) ORDER BY path COLLATE NOCASE", tuple(kinds)
        ).fetchall()

    # finished video comparisons
    def load_video_links(self, version: int):
        seen = {r[0] for r in self.conn.execute("SELECT key FROM video_seen WHERE version=?", (version,))}
        links = self.conn.execute("SELECT a, b, link FROM video_links WHERE version=?", (version,)).fetchall()
        return seen, [tuple(r) for r in links]

    def save_video_links(self, version: int, keys, links) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO video_links VALUES(?, ?, ?, ?)",
                              [(a, b, version, link) for a, b, link in links])
        self.conn.executemany("INSERT OR REPLACE INTO video_seen VALUES(?, ?)", [(k, version) for k in keys])
        self.conn.commit()


SKIP_DIRS = {"$recycle.bin", "system volume information", "@eadir", "#recycle", "__macosx"}


def find_media(root: str, exclude: Iterable[str] = (), kinds: Sequence[str] = ALL_KINDS) -> List[str]:
    exts = set()
    if IMAGE in kinds:
        exts |= supported_extensions()
    if VIDEO in kinds and HAVE_VIDEO:
        exts |= VIDEO_EXTS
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


def _hash_file(path: str) -> Optional[str]:
    h = hashlib.blake2b(digest_size=20)
    try:
        with open(path, "rb") as f:
            while True:
                block = f.read(4 << 20)
                if not block:
                    return h.hexdigest()
                h.update(block)
    except OSError:
        return None


def _hash_same_size_videos(db: Database, progress, cancelled) -> None:
    """Byte-compare videos only when sizes are equal: reading them all is slow."""
    by_size = defaultdict(list)
    for r in db.conn.execute("SELECT path, size, sha FROM files WHERE kind='video' AND size > 0"):
        by_size[r["size"]].append(r)
    todo = [r["path"] for g in by_size.values() if len(g) > 1 for r in g if not r["sha"]]
    with ThreadPoolExecutor(max_workers=2) as ex:
        for n, (p, sha) in enumerate(zip(todo, ex.map(lambda p: None if cancelled() else _hash_file(p), todo)), 1):
            if sha:
                db.conn.execute("UPDATE files SET sha=? WHERE path=?", (sha, p))
            if progress:
                progress(n, len(todo), f"Checking same-size videos for exact copies… {n:,}/{len(todo):,}")
    db.conn.commit()


def _eta(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 90 else f"{seconds / 60:.0f} min"


def _crash_record(path: str) -> dict:
    rec = {"path": path, "kind": VIDEO if is_video(path) else IMAGE,
           "error": "decode error: this file crashes the decoder"}
    try:
        st = os.stat(path)
        rec.update(size=st.st_size, mtime_ns=st.st_mtime_ns)
    except OSError:
        pass
    return rec


def _analyse(fn, todo, workers, label, db, stats, progress, cancelled) -> None:
    """Run `fn` over `todo` in worker processes, saving results as they arrive.

    A damaged file can crash a decoder and take its process down. The files in
    flight at that moment are then retried one at a time to find the culprit.
    """
    total, t0, saved = len(todo), time.time(), time.time()
    batch: List[dict] = []
    queue, suspects = deque(todo), deque()
    pending: dict = {}
    n = 0

    def pool():
        return ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn"))

    ex = pool()
    try:
        while True:
            broken = False
            while (queue or suspects) and len(pending) < (1 if suspects else workers * 4):
                p = (suspects or queue).popleft()
                try:
                    pending[ex.submit(fn, p)] = p
                except BrokenProcessPool:
                    (suspects if suspects else queue).appendleft(p)
                    broken = True
                    break
            if not pending and not broken:
                break
            finished = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)[0] if pending else ()
            if cancelled():
                # one long video can take minutes, so don't wait for it
                for proc in list((getattr(ex, "_processes", None) or {}).values()):
                    proc.terminate()
                break
            for fut in finished:
                try:
                    rec = fut.result()
                except BrokenProcessPool:
                    broken = True
                    continue
                pending.pop(fut)
                n += 1
                stats["analysed"] += 1
                if rec.get("error"):
                    stats["errors"] += 1
                if "size" in rec:  # skip files that vanished
                    batch.append(rec)
            if broken:
                hit = list(pending.values())
                pending.clear()
                ex.shutdown(wait=True, cancel_futures=True)
                ex = pool()
                if len(hit) == 1:
                    batch.append(_crash_record(hit[0]))
                    n += 1
                    stats["errors"] += 1
                else:
                    suspects.extend(hit)
            if batch and (len(batch) >= 200 or time.time() - saved > 3):
                db.upsert_many([r for r in batch if "size" in r])
                batch.clear()
                saved = time.time()
            if progress and finished and n:
                rate = n / max(time.time() - t0, 1e-6)
                speed = f"{rate:.0f}/s, " if rate >= 1 else ""
                progress(n, total, f"Analysing {label}… {n:,}/{total:,}  ({speed}~{_eta((total - n) / rate)} left)")
    finally:
        ex.shutdown(wait=True, cancel_futures=True)
        if batch:
            db.upsert_many([r for r in batch if "size" in r])


def scan(
    root: str,
    db: Database,
    workers: Optional[int] = None,
    exclude: Iterable[str] = (),
    progress: Optional[ProgressFn] = None,
    cancelled: Callable[[], bool] = lambda: False,
    rescan: bool = False,
    kinds: Sequence[str] = ALL_KINDS,
) -> dict:
    """Index the given kinds of file under `root` into `db`. Returns a stats dict."""
    t0 = time.time()
    if progress:
        progress(0, 0, "Finding files…")
    paths = find_media(root, exclude, kinds)
    known = db.known()
    present = set(paths)
    gone = [p for p in known if p not in present and (VIDEO if is_video(p) else IMAGE) in kinds]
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

    stats = {"found": len(paths), "analysed": 0, "removed": len(gone), "errors": 0}
    workers = workers or max(1, (os.cpu_count() or 2))
    images = [p for p in todo if not is_video(p)]
    videos = [p for p in todo if is_video(p)]
    if images:
        _analyse(analyze_file, images, workers, "images", db, stats, progress, cancelled)
    if videos and not cancelled():
        # each video decoder uses two threads
        _analyse(analyze_video, videos, max(1, workers // 2), "videos", db, stats, progress, cancelled)
    if VIDEO in kinds and not cancelled():
        _hash_same_size_videos(db, progress, cancelled)
    stats["seconds"] = time.time() - t0
    return stats
