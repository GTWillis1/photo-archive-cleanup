"""Checks for scanning: crashing decoders, upgrades of old caches, cancelling.

    python tests/test_index.py
"""
import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from photodedupe import index as idx  # noqa: E402


def fake_analyse(path):
    if "crash" in path:
        os._exit(11)  # like a segfault inside a decoder
    if "slow" in path:
        time.sleep(60)
    return {"path": path, "kind": "video", "size": 1, "mtime_ns": 1, "error": None}


def new_db():
    return idx.Database(os.path.join(tempfile.mkdtemp(), "t.sqlite"))


def main():
    d = tempfile.mkdtemp()
    files = [os.path.join(d, f"{'crash' if i in (3, 17) else 'ok'}{i}.mp4") for i in range(30)]
    for f in files:
        open(f, "w").write("x")
    db, stats = new_db(), {"analysed": 0, "errors": 0}
    idx._analyse(fake_analyse, files, 4, "videos", db, stats, None, lambda: False)
    rows = {os.path.basename(r["path"]): r["error"] for r in db.all_rows()}
    assert len(rows) == 30 and {k for k, e in rows.items() if e} == {"crash3.mp4", "crash17.mp4"}, rows
    print("crashing files are isolated: ok")

    t = time.time()
    idx._analyse(fake_analyse, ["slow1.mp4", "slow2.mp4"], 2, "videos", new_db(), stats, None,
                 lambda: time.time() - t > 2)
    assert time.time() - t < 10
    print("cancel doesn't wait for long files: ok")

    p = os.path.join(d, "old.sqlite")
    old = sqlite3.connect(p)  # the schema of the first, photo-only release
    old.executescript("""CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, size INTEGER,
        mtime_ns INTEGER, sha TEXT, width INTEGER, height INTEGER, format TEXT, date_taken TEXT, camera TEXT,
        has_gps INTEGER, has_exif INTEGER, phash BLOB, dhash BLOB, detail REAL, color BLOB, error TEXT,
        done INTEGER NOT NULL DEFAULT 0); INSERT INTO files(path, size, done) VALUES('a.jpg', 5, 1);""")
    old.commit()
    old.close()
    db = idx.Database(p)
    assert [(r["path"], r["done"]) for r in db.all_rows(("image",))] == [("a.jpg", 1)]
    # scanning only videos must not forget the photos (and their "done" marks)
    idx.scan(d, db, kinds=("video",), cancelled=lambda: True)
    assert len(db.all_rows(("image",))) == 1
    print("photo-only cache is upgraded and kept: ok")


if __name__ == "__main__":
    main()
