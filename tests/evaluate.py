"""Index a test library built by make_testset.py and score the matcher.

    python tests/evaluate.py testdata/library
"""
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from photodedupe import index as idx  # noqa: E402
from photodedupe.matcher import Matcher  # noqa: E402

SUFFIX = re.compile(r"_(copy|q40|half|quarter|rot90|mirror|gray|bright|crop3)$")


def key(p):
    return SUFFIX.sub("", os.path.splitext(os.path.basename(p))[0])


def kind(p):
    m = SUFFIX.search(os.path.splitext(os.path.basename(p))[0])
    return m.group(1) if m else os.path.splitext(p)[1].lstrip(".")


if __name__ == "__main__":
    lib = sys.argv[1]
    db = idx.Database(os.path.join(tempfile.mkdtemp(), "t.sqlite"))
    st = idx.scan(lib, db)
    rows = [dict(r) for r in db.all_rows()]
    errs = [r for r in rows if r["error"]]
    print(f"indexed {len(rows)} in {st['seconds']:.1f}s, errors={len(errs)}")
    for r in errs[:5]:
        print("  ", r["path"], r["error"])
    m = Matcher(rows)
    m.build()
    orig = {key(r["path"]): i for i, r in enumerate(rows) if "/originals/" in r["path"]}
    for t in (90, 75, 60, 50, 35, 0):
        found = Counter()
        total = Counter()
        fp = 0
        fp_examples = []
        for i, r in enumerate(rows):
            if "/originals/" not in r["path"]:
                continue
            ms = {mt.idx for mt in m.matches(i, t)}
            for j, r2 in enumerate(rows):
                if j == i:
                    continue
                same = key(r2["path"]) == key(r["path"])
                if same:
                    total[kind(r2["path"])] += 1
                    found[kind(r2["path"])] += j in ms
                elif j in ms:
                    fp += 1
                    if len(fp_examples) < 4:
                        fp_examples.append((os.path.basename(r["path"]), os.path.basename(r2["path"])))
        recall = " ".join(f"{k}:{found[k]}/{total[k]}" for k in sorted(total))
        print(f"min_conf={t:3d}%  FP={fp:4d}  {recall}")
        if fp_examples:
            print("      e.g.", fp_examples)

    # colour-distance distribution at min confidence 50%: true copies vs. look-alikes
    tp_c, fp_c = defaultdict(list), []
    for i, r in enumerate(rows):
        for mt in m.matches(i, 50):
            if mt.idx < i or mt.exact:
                continue
            r2 = rows[mt.idx]
            if key(r["path"]) == key(r2["path"]):
                tp_c[kind(r2["path"])].append(mt.cdist)
            else:
                fp_c.append(mt.cdist)
    import numpy as np
    def summ(v):
        v = [x for x in v if x is not None]
        return f"n={len(v)} max={max(v):.1f} p95={np.percentile(v,95):.1f}" if v else "n=0"
    allt = [x for v in tp_c.values() for x in v]
    print("true copies cdist:", summ(allt), "| differs-flag:", sum(1 for x in allt if x and x > 16))
    print("look-alikes cdist:", summ(fp_c), "| differs-flag:", sum(1 for x in fp_c if x and x > 16),
          "| unflagged:", sum(1 for x in fp_c if not x or x <= 16))
    fams = Counter()
    for i, r in enumerate(rows):
        for mt in m.matches(i, 50):
            if mt.idx > i and not mt.color_differs and key(r["path"]) != key(rows[mt.idx]["path"]):
                fams[tuple(sorted((key(r["path"]), key(rows[mt.idx]["path"]))))] += 1
    print("unflagged look-alike source pairs at min confidence 50%:", len(fams), list(fams)[:12])
