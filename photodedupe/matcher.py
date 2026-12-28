"""Exhaustive duplicate matching over the cached hashes.

Every image is compared against every other image (no approximate index), in
all 8 orientations, using vectorised XOR + popcount. 10k images take a couple
of seconds; the work is split across threads because numpy releases the GIL.
"""
from __future__ import annotations

import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

import numpy as np

from .imaging import ORIENT_NAMES, _variants
from .video import unpack_fingerprint
from .videomatch import VideoLink, find_links, fingerprint_key

DEFAULT_MAX_DIST = 16   # candidate search depth: max pHash distance considered
MAX_MAX_DIST = 24
DEFAULT_MIN_CONFIDENCE = 50
FLAT_DETAIL = 4.0       # std-dev below which an image is "nearly blank"
FLAT_THRESHOLD = 2      # blank-ish images need near-identical hashes to match
GRAY_CHROMA = 6.0       # max chroma below which an image counts as black & white
COLOR_DIFFERS = 16.0    # mean chroma difference that marks "colours differ"

if hasattr(np, "bitwise_count"):
    def popcount(x: np.ndarray) -> np.ndarray:
        return np.bitwise_count(x)
else:  # numpy < 2.0
    _TABLE = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

    def popcount(x: np.ndarray) -> np.ndarray:
        b = x.view(np.uint8).reshape(x.shape + (8,))
        return _TABLE[b].sum(axis=-1, dtype=np.uint8)

# inverse of each orientation transform (rotations invert, mirrors self-invert)
_INVERSE = [0, 3, 2, 1, 4, 5, 6, 7]


@dataclass
class Match:
    idx: int
    pdist: int      # pHash Hamming distance (0–64)
    ddist: int      # dHash Hamming distance (0–64)
    orient: int     # index into ORIENT_NAMES
    exact: bool     # byte-for-byte identical file
    cdist: Optional[float] = None  # colour difference (None: one is B&W / unknown)
    video: Optional[VideoLink] = None  # set for videos: which footage is shared

    @property
    def color_differs(self) -> bool:
        return self.cdist is not None and self.cdist > COLOR_DIFFERS

    @property
    def distance(self) -> float:
        """Combined difference: structure (pHash) + gradients (dHash) + colour."""
        colour = max(0.0, (self.cdist or 0.0) - 8.0) * 0.6
        return self.pdist + 0.5 * self.ddist + colour

    @property
    def score(self) -> float:
        """Confidence 0–100 that this is a copy of the same photo.

        Calibrated on degraded copies vs. look-alike images: at 50 about 99%
        of real copies pass; at 75 about 92% pass with far fewer look-alikes.
        """
        if self.exact:
            return 100.0
        if self.video:
            return self.video.score
        return max(0.0, 100.0 * (1.0 - self.distance / 32.0))

    @property
    def confidence(self) -> str:
        if self.exact:
            return "Exact copy"
        if self.color_differs:
            return "Similar, colours differ"
        if self.video and self.video.relation != "full":
            return {"a_in_b": "Longer version", "b_in_a": "Trimmed clip",
                    "partial": "Shares footage"}[self.video.relation]
        return confidence_label(self.score)

    @property
    def orient_name(self) -> str:
        return ORIENT_NAMES[self.orient]


def confidence_label(score: float) -> str:
    if score >= 100:
        return "Visually identical"
    if score >= 90:
        return "Near-identical"
    if score >= 75:
        return "Very likely"
    if score >= 55:
        return "Likely"
    if score >= 35:
        return "Possible"
    return "Weak"


class Matcher:
    def __init__(self, rows, max_dist: int = DEFAULT_MAX_DIST):
        self.max_dist = max(0, min(MAX_MAX_DIST, int(max_dist)))
        n = len(rows)
        self.n = n
        self.ph = np.zeros((n, 8), dtype=np.uint64)
        self.dh = np.zeros((n, 8), dtype=np.uint64)
        self.valid = np.zeros(n, dtype=bool)
        self.detail = np.zeros(n, dtype=np.float64)
        self.active = np.ones(n, dtype=bool)
        self.sha = [r["sha"] for r in rows]
        self.vfp = [r.get("vfp") for r in rows]
        self.duration = [r.get("duration") or 0.0 for r in rows]
        for i, r in enumerate(rows):
            if r["phash"] is not None and r["dhash"] is not None:
                self.ph[i] = np.frombuffer(r["phash"], dtype=np.uint64)
                self.dh[i] = np.frombuffer(r["dhash"], dtype=np.uint64)
                self.valid[i] = True
                self.detail[i] = r["detail"] or 0.0
        self.color = [
            np.frombuffer(r["color"], dtype=np.int8).reshape(8, 8, 2).astype(np.float32)
            if r.get("color") else None
            for r in rows
        ]
        self.pairs: Dict[int, List[Match]] = defaultdict(list)

    def color_distance(self, i: int, j: int, orient: int) -> Optional[float]:
        a, b = self.color[i], self.color[j]
        if a is None or b is None:
            return None
        if np.abs(a).max() < GRAY_CHROMA or np.abs(b).max() < GRAY_CHROMA:
            return None  # a black & white copy of a colour photo is still a copy
        bv = _variants(b)[orient]
        return float(np.sqrt(((a - bv) ** 2).sum(axis=-1)).mean())

    def build(self, progress: Optional[Callable[[int, int], None]] = None,
              workers: Optional[int] = None, db=None,
              cancelled: Callable[[], bool] = lambda: False) -> int:
        """Find every candidate pair up to self.max_dist. Returns pair count."""
        n = self.n
        self.pairs = defaultdict(list)
        found = {}

        # 1) byte-identical files
        by_sha = defaultdict(list)
        for i, s in enumerate(self.sha):
            if s:
                by_sha[s].append(i)
        for idxs in by_sha.values():
            for a in range(len(idxs)):
                for b in range(a + 1, len(idxs)):
                    found[(idxs[a], idxs[b])] = Match(idxs[b], 0, 0, 0, True)

        # 2) perceptual matches: row i (orientation 0) vs columns j>i (all 8)
        vidx = np.flatnonzero(self.valid)
        if len(vidx) > 1:
            ph = self.ph[vidx]
            dh = self.dh[vidx]
            det = self.detail[vidx]
            m = len(vidx)
            chunk = max(1, int(3_000_000 // (8 * m)))
            starts = list(range(0, m, chunk))
            max_dist = self.max_dist

            def work(s):
                e = min(m, s + chunk)
                q = ph[s:e, 0]
                cols = ph[s:]
                d = popcount(q[:, None, None] ^ cols[None, :, :])  # (c, m-s, 8)
                best_o = d.argmin(axis=2)
                best = np.take_along_axis(d, best_o[..., None], axis=2)[..., 0]
                rr, cc = np.nonzero(best <= max_dist)
                out = []
                for r, c in zip(rr.tolist(), cc.tolist()):
                    i, j = s + r, s + c
                    if j <= i:
                        continue
                    pd = int(best[r, c])
                    o = int(best_o[r, c])
                    if min(det[i], det[j]) < FLAT_DETAIL and pd > FLAT_THRESHOLD:
                        continue
                    dd = int(popcount(dh[i, 0] ^ dh[j, o]))
                    out.append((int(vidx[i]), int(vidx[j]), pd, dd, o))
                return out

            workers = workers or (os.cpu_count() or 2)
            done = 0
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for res in ex.map(work, starts):
                    done += 1
                    if progress and (done % 5 == 0 or done == len(starts)):
                        progress(done, len(starts))
                    for i, j, pd, dd, o in res:
                        if (i, j) not in found:
                            found[(i, j)] = Match(j, pd, dd, o, False)
                        else:  # exact copy: keep orientation info anyway
                            found[(i, j)].orient = o

        self._add_videos(found, progress, db, cancelled)

        for (i, j), mt in found.items():
            if mt.video:
                self.pairs[i].append(mt)
                self.pairs[j].append(Match(i, mt.pdist, mt.ddist, _INVERSE[mt.orient], mt.exact,
                                           None, mt.video.reversed(_INVERSE)))
                continue
            if not mt.exact:
                mt.cdist = self.color_distance(i, j, mt.orient)
            self.pairs[i].append(mt)
            self.pairs[j].append(Match(i, mt.pdist, mt.ddist, _INVERSE[mt.orient], mt.exact, mt.cdist))
        return len(found)

    def _add_videos(self, found, progress, db, cancelled) -> None:
        by_key = defaultdict(list)
        blobs = {}
        for i, blob in enumerate(self.vfp):
            if blob:
                k = fingerprint_key(blob)
                by_key[k].append(i)
                blobs[k] = blob

        def add(i, j, link):  # link describes i relative to j
            if i > j:
                i, j, link = j, i, link.reversed(_INVERSE)
            exact = (i, j) in found
            found[(i, j)] = Match(j, round(link.dist), 0, _INVERSE[link.orient], exact, None, link)

        for k, idxs in by_key.items():  # identical fingerprints
            if len(idxs) > 1:
                blank = unpack_fingerprint(blobs[k])[1].all()
                for x, i in enumerate(idxs):
                    for j in idxs[x + 1:]:
                        if not blank or (i, j) in found:
                            add(i, j, VideoLink(0.0, 0.0, self.duration[i], 1.0, 1.0, 0.0, 1, 0))
        for (a, b), link in find_links(blobs, db, progress, cancelled).items():
            for i in by_key[a]:
                for j in by_key[b]:
                    add(i, j, link)

    def matches(self, i: int, min_confidence: float) -> List[Match]:
        """Active matches of image i with confidence >= min_confidence, best first."""
        out = [
            m for m in self.pairs.get(i, ())
            if self.active[m.idx] and m.score >= min_confidence
        ]
        out.sort(key=lambda m: (not m.exact, m.color_differs, -m.score))
        return out

    def has_matches(self, i: int, min_confidence: float) -> bool:
        return any(
            self.active[m.idx] and m.score >= min_confidence
            for m in self.pairs.get(i, ())
        )
