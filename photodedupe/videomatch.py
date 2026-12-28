"""Find videos that share footage: full copies, re-encodes, trims and edits.

1. Probe: up to MAX_PROBES pictures from the shorter video are looked up in
   every longer one, in all orientations. Hits that agree on the same time
   offset are votes for "this clip starts N seconds into that video".
2. Verify: for each voted offset, compare *every* sample of the shorter video.
   Several offsets may contribute, so clips with parts cut out still match.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from .video import SAMPLE_FPS, unpack_fingerprint

ALGO_VERSION = 1
MAX_PROBES = 120
HIT_DIST = 12       # max pHash distance for two pictures to count as the same
MIN_SHARED = 2.0    # seconds of shared footage needed (or most of a shorter clip)
MIN_COVERAGE = 0.15


@dataclass
class VideoLink:
    """How video A relates to video B. Times are seconds in each video."""
    offset: float       # A's time t corresponds to B's time t + offset
    start: float        # shared footage in A
    end: float
    cover_a: float      # share of A / B that appears in the other one
    cover_b: float
    dist: float         # mean picture distance over the shared part
    cuts: int           # number of separate offsets (>1: parts were cut out)
    orient: int

    @property
    def score(self) -> float:
        """0-100: is the shorter video the same footage as (part of) the longer?"""
        c = min(1.0, max(self.cover_a, self.cover_b) / 0.97)
        return 100.0 * c ** 0.5 * max(0.0, 1.0 - max(0.0, self.dist - 1.0) / 22.0)

    @property
    def relation(self) -> str:
        a, b = self.cover_a >= 0.85, self.cover_b >= 0.85
        return "full" if a and b else "a_in_b" if a else "b_in_a" if b else "partial"

    def reversed(self, inverse_orient) -> "VideoLink":
        return VideoLink(-self.offset, max(0.0, self.start + self.offset), max(0.0, self.end + self.offset),
                         self.cover_b, self.cover_a, self.dist, self.cuts, inverse_orient[self.orient])


def _popcount(x):
    if hasattr(np, "bitwise_count"):
        return np.bitwise_count(x)
    from .matcher import popcount
    return popcount(x)


def _verify(a, aflat, b, bflat, orient: int, offsets: List[int]) -> Optional[VideoLink]:
    """a, b: (n, 8) and (m, 8) hashes; offsets in samples (b index - a index)."""
    n, m = len(a), len(b)
    q, base = a[:, orient], b[:, 0]
    t = np.arange(n)
    useful = ~aflat
    if not useful.any():
        return None
    per = []
    for off in offsets:
        best = np.full(n, 64, dtype=np.int64)
        fit = 0
        for delta in (-1, 0, 1):  # sampling grids are up to half a step apart
            j = t + off + delta
            ok = (j >= 0) & (j < m)
            d = _popcount(q[ok] ^ base[j[ok]]).astype(np.int64)
            best[ok] = np.minimum(best[ok], d)
            if delta == 0:
                fit = int(np.maximum(0, HIT_DIST + 1 - d).sum())  # exact alignment
        # demand sustained agreement: isolated lucky pictures don't count
        good = (best <= HIT_DIST) & useful
        win = np.ones(SAMPLE_FPS + 1)
        run = np.convolve(good, win, "same") >= np.convolve(useful, win, "same") * 0.6
        per.append((good & run, best, fit if (good & run).any() else -1))
    main = max(range(len(per)), key=lambda k: per[k][2])
    order = [main] + sorted((k for k in range(len(per)) if k != main), key=lambda k: -per[k][0].sum())
    covered = np.zeros(n, dtype=bool)
    dist = np.full(n, 64, dtype=np.int64)
    in_b = np.zeros(m, dtype=bool)
    cuts = 0
    for k in order:
        good, best, _ = per[k]
        new = good & ~covered
        if k != main and new.sum() < SAMPLE_FPS:  # each extra piece must add a second
            continue
        cuts += 1
        covered |= new
        dist[new] = best[new]
        j = np.flatnonzero(new) + offsets[k]
        in_b[j[(j >= 0) & (j < m)]] = True
    shared = int(covered.sum())
    if not shared:
        return None
    cover_a = shared / int(useful.sum())
    cover_b = min(1.0, int((in_b & ~bflat).sum()) / max(1, int((~bflat).sum())))
    if max(cover_a, cover_b) < MIN_COVERAGE:
        return None
    if shared < MIN_SHARED * SAMPLE_FPS and max(cover_a, cover_b) < 0.7:
        return None
    where = np.flatnonzero(per[main][0])
    return VideoLink(offsets[main] / SAMPLE_FPS, where[0] / SAMPLE_FPS, (where[-1] + 1) / SAMPLE_FPS,
                     cover_a, cover_b, float(dist[covered].mean()), cuts, orient)


class _Lookup:
    """Finds library pictures that resemble a query without scanning them all.

    Hashes are bucketed by each of their four 16-bit quarters. A picture is a
    candidate if any quarter is identical, which is certain up to 3 changed bits
    and likely well beyond; a clip only needs a few of its probes to hit.
    """

    def __init__(self, cols: np.ndarray):
        self.cols = cols
        self.tables = []
        for q in range(4):
            key = ((cols >> np.uint64(16 * q)) & np.uint64(0xFFFF)).astype(np.int64)
            self.tables.append((np.argsort(key, kind="stable"),
                                np.concatenate([[0], np.cumsum(np.bincount(key, minlength=65536))])))

    def query(self, q: np.ndarray, allowed: np.ndarray) -> tuple:
        """(query index, column index) pairs within HIT_DIST, each once."""
        found = []
        for k, (order, ptr) in enumerate(self.tables):
            key = ((q >> np.uint64(16 * k)) & np.uint64(0xFFFF)).astype(np.int64)
            lo, n = ptr[key], ptr[key + 1] - ptr[key]
            qi = np.repeat(np.arange(len(q)), n)
            ci = order[np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n) + np.repeat(lo, n)]
            ok = allowed[ci]
            qi, ci = qi[ok], ci[ok]
            ok = _popcount(q[qi] ^ self.cols[ci]) <= HIT_DIST
            found.append(qi[ok] * len(self.cols) + ci[ok])
        return np.divmod(np.unique(np.concatenate(found)), len(self.cols))


def _probe(a, aflat, lookup, allowed, col_vid, col_t) -> Dict[int, Tuple[int, List[int]]]:
    """Candidate videos for one query: {video: (orientation, offsets)}."""
    good = np.flatnonzero(~aflat)
    if not len(good):
        return {}
    count = min(len(good), max(24, min(MAX_PROBES, len(good) // SAMPLE_FPS)))  # about one a second
    pick = good[np.unique(np.linspace(0, len(good) - 1, count).astype(int))]
    need = max(2, min(4, round(len(pick) * 0.15)))
    if len(pick) < 3:
        need = 1
    q = a[pick].ravel()  # probe * 8 + orientation
    qi, ci = lookup.query(q, allowed)
    if not len(qi):
        return {}
    probe, orient = qi // 8, qi % 8
    off = (col_t[ci] - pick[probe]) // 3  # tolerance bins of 3 samples
    base = int(off.min())
    span = int(off.max()) - base + 2
    # count distinct probes per (video, orientation, offset); each hit also
    # votes for the next bin so that a bin edge can't split the evidence
    vk = (col_vid[ci].astype(np.int64) * 8 + orient) * span
    keys = np.concatenate([vk + off - base, vk + off - base + 1])
    uniq = np.unique(keys * len(pick) + np.concatenate([probe, probe]))
    keys, votes = np.unique(uniq // len(pick), return_counts=True)
    keep = votes >= need
    best: Dict[tuple, list] = {}
    for key, n in zip(keys[keep].tolist(), votes[keep].tolist()):
        vo, o = divmod(key, span)
        best.setdefault(divmod(vo, 8), []).append((n, o + base))
    out: Dict[int, tuple] = {}
    for (vid, o), lst in best.items():
        lst.sort(reverse=True)
        total = lst[0][0]
        if vid in out and out[vid][0] >= total:
            continue
        offsets: List[int] = []
        for _, b in lst[:24]:
            offsets += [x for x in range(b * 3 - 3, b * 3 + 4) if x not in offsets]
        out[vid] = (total, o, offsets)
    return {v: (o, offs) for v, (_, o, offs) in out.items()}


def fingerprint_key(blob: bytes) -> str:
    return hashlib.blake2b(blob, digest_size=12).hexdigest()


def find_links(blobs: Dict[str, bytes], db=None,
               progress: Optional[Callable[[int, int], None]] = None,
               cancelled: Callable[[], bool] = lambda: False) -> Dict[Tuple[str, str], VideoLink]:
    """Links between fingerprints (keyed by fingerprint_key), shorter one first.

    Finished comparisons are remembered in `db`, so later runs only compare
    new videos against the rest.
    """
    fps = {k: unpack_fingerprint(b) for k, b in blobs.items()}
    keys = sorted(fps, key=lambda k: (len(fps[k][0]), k))
    links: Dict[Tuple[str, str], VideoLink] = {}
    seen = set()
    if db is not None:
        seen, cached = db.load_video_links(ALGO_VERSION)
        for a, b, payload in cached:
            if a in fps and b in fps:
                links[(a, b)] = VideoLink(**json.loads(payload))
    fresh = [k not in seen for k in keys]
    todo = len(keys) if any(fresh) else 0
    if todo:
        # the library side is searched at half rate; verification uses every sample
        parts = [np.arange(0, len(fps[k][0]), 2) for k in keys]
        parts = [p[~fps[k][1][p]] for p, k in zip(parts, keys)]
        cols = np.concatenate([fps[k][0][p, 0] for p, k in zip(parts, keys)])
        col_t = np.concatenate(parts)
        col_vid = np.repeat(np.arange(len(keys)), [len(p) for p in parts])
        new_col = np.array(fresh)[col_vid]
        lookup = _Lookup(cols)
        found = []
        for i, k in enumerate(keys):
            if cancelled():
                return links  # incomplete, so don't record as finished
            if progress:
                progress(i + 1, todo)
            a, aflat = fps[k]
            allowed = col_vid > i  # only longer videos, and nothing compared before
            if not fresh[i]:
                allowed &= new_col
            for j, (orient, offsets) in _probe(a, aflat, lookup, allowed, col_vid, col_t).items():
                b, bflat = fps[keys[j]]
                link = _verify(a, aflat, b, bflat, orient, offsets)
                if link:
                    links[(k, keys[j])] = link
                    found.append((k, keys[j], json.dumps(link.__dict__)))
        if db is not None:
            db.save_video_links(ALGO_VERSION, [k for k, f in zip(keys, fresh) if f], found)
    return links
