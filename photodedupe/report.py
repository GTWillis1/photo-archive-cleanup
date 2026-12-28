"""Headless mode: index a folder and write duplicate pairs to CSV."""
from __future__ import annotations

import csv
import sys

from . import index as idx
from .actions import default_holding_dir
from .matcher import Matcher


def write_report(folder, out_csv, db_path=None, holding=None, workers=None, rescan=False, min_confidence=50, max_dist=16, kinds=idx.ALL_KINDS) -> int:
    db = idx.Database(db_path or idx.default_db_path(folder))
    holding = holding or default_holding_dir(folder)

    def prog(a, b, msg):
        sys.stderr.write("\r" + msg[:100].ljust(100))
        sys.stderr.flush()

    stats = idx.scan(folder, db, workers=workers, exclude=[holding], progress=prog, rescan=rescan,
                     kinds=kinds)
    rows = [dict(r) for r in db.all_rows(kinds)]
    m = Matcher(rows, max_dist=max_dist)
    m.build(db=db)
    sys.stderr.write("\n")
    n = 0
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file_a", "file_b", "confidence_label", "confidence_pct", "phash_dist", "dhash_dist",
                    "orientation", "size_a", "size_b", "dims_a", "dims_b",
                    "duration_a", "duration_b", "shared_from_a", "shared_to_a", "video_offset"])
        for i in range(len(rows)):
            for mt in m.matches(i, min_confidence):
                if mt.idx <= i:
                    continue
                a, b = rows[i], rows[mt.idx]
                w.writerow([a["path"], b["path"], mt.confidence, f"{mt.score:.0f}", mt.pdist, mt.ddist,
                            mt.orient_name, a["size"], b["size"],
                            f"{a.get('width')}x{a.get('height')}", f"{b.get('width')}x{b.get('height')}",
                            *(round(x["duration"], 1) if x.get("duration") else "" for x in (a, b)),
                            *((mt.video.start, mt.video.end, mt.video.offset) if mt.video else ("", "", ""))])
                n += 1
    errs = [r for r in rows if r.get("error")]
    print(f"{len(rows)} files indexed ({stats['analysed']} analysed in {stats['seconds']:.1f}s), "
          f"{n} duplicate pairs at min confidence {min_confidence}%, {len(errs)} unreadable. Wrote {out_csv}")
    for r in errs[:20]:
        print(f"  unreadable: {r['path']}: {r['error']}")
    return 0
