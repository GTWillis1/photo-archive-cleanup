"""Video decoding, metadata and fingerprints (no Qt dependency).

A video's fingerprint is a pHash (in all 8 orientations) of the picture shown
at every 1/SAMPLE_FPS second. Because samples are tied to *time*, a trimmed
clip is simply a run of the longer video's samples shifted by an offset.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image

from .imaging import _DCT, _POW2

try:
    import av

    av.logging.set_level(av.logging.PANIC)
    HAVE_VIDEO = True
except Exception:
    HAVE_VIDEO = False

VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".qt", ".avi", ".divx", ".wmv", ".asf", ".mpg",
    ".mpeg", ".mpe", ".m1v", ".m2v", ".vob", ".mts", ".m2ts", ".ts", ".mod",
    ".tod", ".mkv", ".webm", ".flv", ".f4v", ".3gp", ".3g2", ".ogv", ".ogm",
    ".dv", ".rm", ".rmvb", ".mxf", ".wtv", ".dvr-ms",
}
SAMPLE_FPS = 8
FLAT_STD = 6.0      # frames with less contrast (black, fades) carry no evidence
_SMALL = 64
_MAX_GAP = 10.0     # seconds; longer timestamp jumps are treated as glitches


def is_video(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in VIDEO_EXTS


def _open(path: str):
    path = Path(path)  # a plain string could be read as a URL or a "%d" pattern
    try:  # old cameras write tags that aren't valid UTF-8
        return av.open(path, metadata_errors="replace")
    except TypeError:  # option not available in every PyAV version
        return av.open(path)


def _video_stream(container):
    streams = list(container.streams.video)
    if not streams:
        raise ValueError("no video track")
    # cover art is also exposed as a (one-frame) video track: prefer real footage
    return max(streams, key=lambda s: ((s.average_rate or 0) > 0, (s.width or 0) * (s.height or 0)))


def _rotation(frame) -> int:
    """Quarter turns counter-clockwise needed to display the frame upright."""
    return int(round((getattr(frame, "rotation", 0) or 0) / 90)) % 4


def _decode(container, stream):
    """Yield frames, skipping over damaged packets (common in old files)."""
    bad = 0
    for packet in container.demux(stream):
        try:
            frames = packet.decode()
        except av.error.FFmpegError:
            bad += 1
            if bad > 2000:
                return
            continue
        yield from frames


def _hash_frames(small: np.ndarray, box) -> tuple:
    """(n, 64, 64) uint8 frames -> (n, 8) pHashes and an (n,) flat-frame mask."""
    n = len(small)
    x = np.empty((n, 32, 32), dtype=np.float32)
    for i in range(n):
        x[i] = Image.fromarray(small[i]).resize((32, 32), Image.Resampling.BOX, box=box)
    flat = x.reshape(n, -1).std(axis=1) < FLAT_STD
    c = _DCT[:8].astype(np.float32)
    out = np.zeros((n, 8), dtype=np.uint64)
    for f in range(2):  # same order as imaging._variants
        y = x[:, :, ::-1] if f else x
        for k in range(4):
            low = (c @ np.rot90(y, k, axes=(1, 2)) @ c.T).reshape(n, 64)
            bits = low > np.median(low[:, 1:], axis=1, keepdims=True)
            out[:, f * 4 + k] = (bits * _POW2).sum(axis=1, dtype=np.uint64)
    return out, flat


def _content_box(brightest: np.ndarray):
    """Picture area without black bars, from the brightest value seen per pixel."""
    size = brightest.shape[0]
    full = (0.0, 0.0, float(_SMALL), float(_SMALL))
    lit = brightest > 40
    rows, cols = np.flatnonzero(lit.mean(axis=1) > 0.05), np.flatnonzero(lit.mean(axis=0) > 0.05)
    if not len(rows) or not len(cols):
        return full
    x0, x1, y0, y1 = cols[0], cols[-1] + 1, rows[0], rows[-1] + 1
    if x1 - x0 < size * 0.3 or y1 - y0 < size * 0.3:
        return full  # mostly dark footage rather than bars
    s = _SMALL / size
    return (x0 * s, y0 * s, x1 * s, y1 * s)


class _Fingerprinter:
    """Collects one picture per 1/SAMPLE_FPS s, hashing in chunks to save memory."""
    CHUNK = 1000

    def __init__(self):
        self.count = 0
        self._small, self._out = [], []
        self._brightest = np.zeros((256, 256), dtype=np.uint8)
        self._box = None
        self._last = (None, None)

    @property
    def next_time(self) -> float:
        return self.count / SAMPLE_FPS

    def add(self, frame, turns: int) -> None:
        if self._last[0] is not frame:
            g = frame.reformat(width=256, height=256, format="gray", interpolation="AREA").to_ndarray()
            if turns:
                g = np.ascontiguousarray(np.rot90(g, turns))
            if self._box is None:
                np.maximum(self._brightest, g, out=self._brightest)
            self._last = (frame, np.asarray(Image.fromarray(g).reduce(4)))
        self._small.append(self._last[1])
        self.count += 1
        if len(self._small) >= self.CHUNK:
            self._flush()

    def _flush(self) -> None:
        if self._small:
            box = self._box or _content_box(self._brightest)
            if self._brightest.max() > 100:
                self._box = box  # settled once we've seen a properly lit picture
            self._out.append(_hash_frames(np.stack(self._small), box))
            self._small = []

    def finish(self) -> tuple:
        self._flush()
        return tuple(np.concatenate(x) for x in zip(*self._out))


def pack_fingerprint(ph: np.ndarray, flat: np.ndarray) -> bytes:
    return ph.astype("<u8").tobytes() + flat.astype(np.uint8).tobytes()


def unpack_fingerprint(blob: bytes) -> tuple:
    n = len(blob) // 65
    ph = np.frombuffer(blob, dtype="<u8", count=n * 8).reshape(n, 8).astype(np.uint64)
    return ph, np.frombuffer(blob, dtype=np.uint8, offset=n * 64).astype(bool)


def analyze_video(path: str) -> dict:
    """Metadata plus time-based fingerprint of a video. Never raises."""
    rec = {"path": path, "kind": "video", "error": None}
    try:
        st = os.stat(path)
        rec.update(size=st.st_size, mtime_ns=st.st_mtime_ns)
    except OSError as e:
        rec["error"] = f"read error: {e}"
        return rec
    try:
        with _open(path) as c:
            v = _video_stream(c)
            v.thread_type = "AUTO"
            v.codec_context.thread_count = 2
            fps = float(v.average_rate or v.guessed_rate or 0)
            if fps >= 48:  # plenty of frames left without the disposable ones
                v.codec_context.skip_frame = "NONREF"
            tags = {k.lower(): val for k, val in {**c.metadata, **v.metadata}.items()}
            audio = c.streams.audio[0] if c.streams.audio else None
            duration = c.duration / av.time_base if c.duration else 0.0
            fp = _Fingerprinter()
            turns, first, last, shift, count, prev = 0, None, 0.0, 0.0, 0, None
            for frame in _decode(c, v):
                t = frame.time
                if t is None:
                    t = count / (fps or 25.0)
                count += 1
                if first is None:
                    first, turns = t, _rotation(frame)
                    prev = (0.0, frame)
                t = t - first - shift
                if t < last - 1 or t > last + _MAX_GAP:
                    shift += t - last  # timestamps restarted or jumped
                    t = last
                last = max(last, t)
                # each sample uses the frame nearest to its time
                while fp.next_time <= t:
                    near = prev if fp.next_time - prev[0] < t - fp.next_time else (t, frame)
                    fp.add(near[1], turns)
                prev = (t, frame)
            if not count:
                raise ValueError("no decodable frames")
            w, h = v.width, v.height
            sar = float(v.sample_aspect_ratio or 1) or 1.0
            w = int(round(w * sar))
            if turns % 2:
                w, h = h, w
            ph, flat = fp.finish()
            decoded = last + (1 / fps if fps else 0)
            # container durations are sometimes missing or nonsense in old files
            if not duration or duration > decoded * 1.5 + 5:
                duration = decoded
            rec.update(
                width=w, height=h, format=os.path.splitext(path)[1].lstrip(".").upper(),
                duration=duration, fps=fps or None, vcodec=v.codec_context.name,
                acodec=audio.codec_context.name if audio else None,
                bitrate=int(st.st_size * 8 / duration) if duration else None,
                date_taken=tags.get("com.apple.quicktime.creationdate") or tags.get("creation_time") or tags.get("date"),
                camera=" ".join(x for x in (
                    tags.get("com.apple.quicktime.make") or tags.get("make"),
                    tags.get("com.apple.quicktime.model") or tags.get("model")) if x) or None,
                has_gps=int(any("location" in k for k in tags)),
                vfp=pack_fingerprint(ph, flat),
            )
    except Exception as e:
        rec["error"] = f"decode error: {type(e).__name__}: {e}"
    return rec


def grab_frame(path: str, at: Optional[float] = None, max_side: int = 1800) -> Image.Image:
    """The upright picture shown `at` seconds in (default: a little way in)."""
    with _open(path) as c:
        v = _video_stream(c)
        v.thread_type = "AUTO"
        if at is None:
            at = min(3.0, (c.duration or 0) / av.time_base * 0.1)
        start = float(v.start_time * v.time_base) if v.start_time is not None else 0.0
        if at > 1:
            try:
                c.seek(int((at + start) * av.time_base), backward=True)
            except av.error.FFmpegError:
                pass
        frame = None
        for frame in _decode(c, v):
            if frame.time is None or frame.time - start >= at - 0.02:
                break
        if frame is None:
            c.seek(0)
            frame = next(_decode(c, v), None)
        if frame is None:
            raise ValueError("no decodable frames")
        w, h = frame.width * (float(v.sample_aspect_ratio or 1) or 1.0), frame.height
        k = min(1.0, max_side / max(w, h))
        im = Image.fromarray(frame.reformat(
            width=max(2, round(w * k)), height=max(2, round(h * k)), format="rgb24").to_ndarray())
        turns = _rotation(frame)
        return im.rotate(90 * turns, expand=True) if turns else im
