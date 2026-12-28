"""Score video matching on a library built by make_videoset.py.

    python tests/evaluate_videos.py testdata/videos
"""
import os
import sys
import tempfile
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from photodedupe import index as idx  # noqa: E402
from photodedupe.matcher import Matcher  # noqa: E402

# where each edited copy sits in the original: (start in original, relation expected)
TRIMS = {"trim-mid": 7.37, "trim-start": 0.0, "trim-short": 20.61}


def split(p):
    return os.path.splitext(os.path.basename(p))[0].split("__")


def main():
    db = idx.Database(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
    st = idx.scan(sys.argv[1], db, kinds=("video",))
    rows = [dict(r) for r in db.all_rows(("video",))]
    print(f"indexed {len(rows)} videos ({sum(r['duration'] or 0 for r in rows) / 60:.0f} min) in {st['seconds']:.1f}s")
    for r in [r for r in rows if r["error"]][:5]:
        print("  unreadable:", os.path.basename(r["path"]), "-", r["error"][:80])
    for label in ("first match", "cached match"):
        t = time.time()
        m = Matcher(rows)
        n = m.build(db=db)
        print(f"{label}: {n} links in {time.time() - t:.1f}s")
    where = {tuple(split(r["path"])) + (os.path.splitext(r["path"])[1],): i for i, r in enumerate(rows)}
    for conf in (75, 50, 35):
        hit, tot, fp, ex = Counter(), Counter(), 0, []
        for i, r in enumerate(rows):
            scene, var = split(r["path"])
            got = {x.idx: x for x in m.matches(i, conf)}
            for j, x in got.items():
                if split(rows[j]["path"])[0] != scene and j > i:
                    fp += 1
                    ex.append((os.path.basename(r["path"]), os.path.basename(rows[j]["path"]), round(x.score)))
            if var == "orig" and scene[0] == "s":
                for (s2, v2, e2), j in where.items():
                    if s2 == scene and j != i:
                        tot[v2 + e2] += 1
                        hit[v2 + e2] += j in got
        print(f"min {conf}%: {sum(hit.values())}/{sum(tot.values())} copies of originals found; "
              f"{fp} matches between different scenes {ex[:4]}")
        print("   missed:", {k: f"{hit[k]}/{tot[k]}" for k in tot if hit[k] < tot[k]} or "none")
    worst, rel, scores = 0.0, Counter(), {}
    for (s, v, e), i in where.items():
        o = where.get((s, "orig", ".mp4"))
        link = next((x for x in m.pairs[i] if x.idx == o), None)
        if not link or not link.video or v == "orig":
            continue
        rel[(v, link.video.relation, link.orient_name)] += 1
        scores.setdefault(v + e, []).append(round(link.score))
        if v in TRIMS:
            worst = max(worst, abs(link.video.offset - TRIMS[v]))
    print(f"largest trim-offset error: {worst:.2f}s")
    print("relations:", {k: n for k, n in rel.items() if k[0].startswith(("trim", "rot", "mir", "bars", "trunc"))})
    print("score range:", {k: (min(v), max(v)) for k, v in scores.items()})


if __name__ == "__main__":
    main()
