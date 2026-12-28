"""Image loading, metadata extraction and perceptual hashing.

This module has no Qt dependency so it can run inside worker processes.
"""
from __future__ import annotations

import hashlib
import io
import os
from typing import Optional, Tuple

import numpy as np
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = None  # large panoramas are legitimate photos

# Optional format plugins -----------------------------------------------------
try:  # HEIC / HEIF (iPhone photos)
    import pillow_heif

    pillow_heif.register_heif_opener()
    try:
        pillow_heif.register_avif_opener()
    except Exception:
        pass
    HAVE_HEIF = True
except Exception:
    HAVE_HEIF = False

try:  # camera RAW files
    import rawpy

    HAVE_RAW = True
except Exception:
    HAVE_RAW = False

RAW_EXTS = {
    ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".dng",
    ".orf", ".rw2", ".raf", ".pef", ".srw", ".x3f", ".3fr", ".erf", ".kdc",
    ".mrw", ".raw", ".rwl", ".iiq",
}
STD_EXTS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".dib", ".tif",
    ".tiff", ".webp", ".ico", ".ppm", ".pgm", ".pbm", ".pcx", ".tga", ".jp2",
    ".j2k", ".psd",
}
HEIF_EXTS = {".heic", ".heif", ".hif", ".avif"}


def supported_extensions() -> set:
    exts = set(STD_EXTS)
    if HAVE_HEIF:
        exts |= HEIF_EXTS
    if HAVE_RAW:
        exts |= RAW_EXTS
    return exts


# Orientation variants (so rotated / mirrored copies are found) ---------------
ORIENT_NAMES = [
    "same orientation",
    "rotated 90°",
    "rotated 180°",
    "rotated 270°",
    "mirrored",
    "mirrored + rotated 90°",
    "mirrored + rotated 180°",
    "mirrored + rotated 270°",
]


def _variants(a: np.ndarray):
    out = []
    for flip in (False, True):
        b = np.fliplr(a) if flip else a
        for k in range(4):
            out.append(np.rot90(b, k))
    return out


# Hashing ---------------------------------------------------------------------
_N = 32
_DCT = np.array(
    [[np.cos(np.pi * (2 * n + 1) * k / (2 * _N)) for n in range(_N)] for k in range(_N)],
    dtype=np.float64,
)
_POW2 = (1 << np.arange(63, -1, -1, dtype=np.uint64)).astype(np.uint64)


def _bits_to_u64(bits: np.ndarray) -> np.uint64:
    return np.uint64(np.bitwise_or.reduce(_POW2[bits.ravel().astype(bool)], initial=np.uint64(0)))


def _phash(a32: np.ndarray) -> np.uint64:
    d = _DCT @ a32 @ _DCT.T
    low = d[:8, :8].ravel()
    med = np.median(low[1:])  # ignore DC term
    return _bits_to_u64(low > med)


def _dhash(a9x8: np.ndarray) -> np.uint64:
    # a9x8: shape (8 rows, 9 cols)
    return _bits_to_u64(a9x8[:, 1:] > a9x8[:, :-1])


def color_signature(rgb: Image.Image) -> np.ndarray:
    """8x8 grid of chroma (Cb, Cr) values, int8 centred on 0. Shape (8, 8, 2)."""
    small = rgb.resize((8, 8), Image.Resampling.BOX).convert("YCbCr")
    a = np.asarray(small, dtype=np.int16)[..., 1:] - 128
    return a.astype(np.int8)


def compute_hashes(gray: Image.Image) -> Tuple[np.ndarray, np.ndarray, float]:
    """Return (phash[8], dhash[8], detail) for the 8 orientation variants."""
    base = np.asarray(gray.resize((64, 64), Image.Resampling.LANCZOS), dtype=np.float64)
    ph = np.zeros(8, dtype=np.uint64)
    dh = np.zeros(8, dtype=np.uint64)
    for i, v in enumerate(_variants(base)):
        vim = Image.fromarray(np.ascontiguousarray(v).astype(np.float32), mode="F")
        a32 = np.asarray(vim.resize((32, 32), Image.Resampling.BOX), dtype=np.float64)
        a98 = np.asarray(vim.resize((9, 8), Image.Resampling.BOX), dtype=np.float64)
        ph[i] = _phash(a32)
        dh[i] = _dhash(a98)
    detail = float(base.std())
    return ph, dh, detail


# Opening images --------------------------------------------------------------
def _open_raw(data: bytes, want: int) -> Image.Image:
    with rawpy.imread(io.BytesIO(data)) as raw:
        try:
            thumb = raw.extract_thumb()
            if thumb.format == rawpy.ThumbFormat.JPEG:
                im = Image.open(io.BytesIO(thumb.data))
                im.load()
                return im
            if thumb.format == rawpy.ThumbFormat.BITMAP:
                return Image.fromarray(thumb.data)
        except Exception:
            pass
        rgb = raw.postprocess(half_size=True, use_camera_wb=True)
        return Image.fromarray(rgb)


def open_image(path: str, data: Optional[bytes] = None, max_side: Optional[int] = None) -> Image.Image:
    """Open any supported image, apply EXIF rotation, optionally downscale.

    For JPEGs we use Pillow's draft mode so a 24 MP photo decodes at 1/2–1/8
    scale, which is dramatically faster.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in RAW_EXTS and HAVE_RAW:
        if data is None:
            with open(path, "rb") as f:
                data = f.read()
        im = _open_raw(data, max_side or 0)
    else:
        im = Image.open(io.BytesIO(data) if data is not None else path)
        if max_side and im.format == "JPEG":
            im.draft("RGB", (max_side, max_side))
    try:
        im.seek(0)  # first frame of GIF / multi-page TIFF
    except Exception:
        pass
    im = ImageOps.exif_transpose(im)
    if max_side and max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    return im


def to_rgb(im: Image.Image) -> Image.Image:
    if im.mode == "RGB":
        return im
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    if im.mode in ("I;16", "I;16B", "I;16L", "I"):
        a = np.asarray(im, dtype=np.float64)
        a = (a / max(a.max(), 1) * 255).astype(np.uint8)
        return Image.fromarray(a).convert("RGB")
    return im.convert("RGB")


# Metadata --------------------------------------------------------------------
def _exif_info(im: Image.Image) -> dict:
    info = {"date_taken": None, "camera": None, "has_gps": 0, "has_exif": 0}
    try:
        exif = im.getexif()
    except Exception:
        return info
    if not exif:
        return info
    info["has_exif"] = 1
    make = str(exif.get(271, "") or "").strip().strip("\x00")
    model = str(exif.get(272, "") or "").strip().strip("\x00")
    if model and make and model.lower().startswith(make.lower().split()[0]):
        make = ""
    cam = " ".join(x for x in (make, model) if x)
    info["camera"] = cam or None
    try:
        sub = exif.get_ifd(0x8769)
        dt = sub.get(36867) or sub.get(36868) or exif.get(306)
    except Exception:
        dt = exif.get(306)
    if dt:
        info["date_taken"] = str(dt).strip().strip("\x00")
    try:
        gps = exif.get_ifd(0x8825)
        info["has_gps"] = 1 if gps else 0
    except Exception:
        pass
    return info


# Worker entry point ----------------------------------------------------------
def analyze_file(path: str) -> dict:
    """Read a file once, hash its bytes and compute perceptual hashes."""
    rec = {"path": path, "kind": "image", "error": None}
    try:
        st = os.stat(path)
        rec["size"] = st.st_size
        rec["mtime_ns"] = st.st_mtime_ns
        with open(path, "rb") as f:
            data = f.read()
        rec["sha"] = hashlib.blake2b(data, digest_size=20).hexdigest()
    except Exception as e:  # unreadable file
        rec["error"] = f"read error: {e}"
        return rec
    try:
        ext = os.path.splitext(path)[1].lower()
        if ext in RAW_EXTS and HAVE_RAW:
            full = None
            im = _open_raw(data, 0)
            fmt = "RAW"
            try:
                with rawpy.imread(io.BytesIO(data)) as raw:
                    s = raw.sizes
                    full = (s.width, s.height)
                    if s.flip in (5, 6):
                        full = (s.height, s.width)
            except Exception:
                pass
            meta = _exif_info(im)
            im = ImageOps.exif_transpose(im)
            w, h = full or im.size
        else:
            im = Image.open(io.BytesIO(data))
            fmt = im.format or ext.lstrip(".").upper()
            meta = _exif_info(im)
            w, h = im.size
            orient = 1
            try:
                orient = im.getexif().get(274, 1)
            except Exception:
                pass
            if orient in (5, 6, 7, 8):
                w, h = h, w
            if im.format == "JPEG":
                im.draft("RGB", (128, 128))
            try:
                im.seek(0)
            except Exception:
                pass
            im = ImageOps.exif_transpose(im)
        rgb = to_rgb(im)
        ph, dh, detail = compute_hashes(rgb.convert("L"))
        rec.update(
            width=int(w), height=int(h), format=fmt,
            phash=ph.tobytes(), dhash=dh.tobytes(), detail=detail,
            color=color_signature(rgb).tobytes(), **meta,
        )
    except Exception as e:
        rec["error"] = f"decode error: {type(e).__name__}: {e}"
    return rec
