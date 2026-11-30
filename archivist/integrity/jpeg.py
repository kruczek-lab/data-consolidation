"""JPEG: the format most of the damage is in.

Three independent signals, measured on real damage (see tests/test_integrity.py):

1. **Structure.** Walk the markers from the start, through the compressed data, to the
   end-of-image marker. A file cut off before that marker is truncated. Data *after* it
   is fine: phones and cameras append a second picture (MPF) or vendor trailers there.
2. **The decoder's own warnings** (libjpeg-turbo's ``djpeg``). Pillow decodes many
   damaged files without a word; djpeg says "Corrupt JPEG data" or "Premature end".
3. **What the picture looks like.** A truncated JPEG that still has an end marker decodes
   with its missing part filled perfectly flat gray (128,128,128); other damage shifts and
   discolours everything below a point. Both are found by looking at the rows.

The camera's own small thumbnail (in the EXIF data) was made from the intact picture, so
if it shows detail where the main image is flat gray, the damage is confirmed.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess

import numpy as np

_MARKER_IN_SCAN = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_DJPEG = shutil.which("djpeg")

# Standard IJG luminance quantization table (natural order) for quality estimates.
_STD_LUMA = np.array([
    16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99], dtype=np.float64)

# A handful of stray bytes before the end marker is a common, harmless encoder quirk.
# Hundreds of them mean the decoder lost its place in damaged data, so those count.
_EXTRANEOUS = re.compile(r"(\d+) extraneous bytes before marker 0xd9", re.I)
BENIGN_EXTRANEOUS = 16


def is_benign_warning(msg: str) -> bool:
    m = _EXTRANEOUS.search(msg)
    return bool(m) and int(m.group(1)) <= BENIGN_EXTRANEOUS


def structure(data: bytes) -> dict:
    """Walk the markers.

    Returns {"ok", "eoi", "trailing", "error", "progressive", "scans": [(start, end)],
    "zero_code_is_empty"}. The last is True when every Huffman table gives its all-zero
    code to "nothing here" (optimised tables on a flat picture), so a run of zero bytes
    could be genuine; with the standard tables it can't be.
    """
    out = {"ok": False, "eoi": False, "trailing": 0, "error": "", "progressive": False, "scans": [],
           "zero_code_is_empty": True}
    if not data.startswith(b"\xff\xd8"):
        out["error"] = "doesn't start with a JPEG marker"
        return out
    pos, n = 2, len(data)
    while pos < n:
        if data[pos] != 0xFF:
            out["error"] = f"unexpected data at byte {pos}"
            return out
        while pos < n and data[pos] == 0xFF:
            pos += 1                         # fill bytes
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:                   # EOI
            out.update(ok=True, eoi=True, trailing=n - pos)
            return out
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue                         # markers without a length
        if pos + 2 > n:
            break
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2:
            out["error"] = "bad segment length"
            return out
        if marker in (0xC2, 0xC6, 0xCA, 0xCE):
            out["progressive"] = True
        elif marker == 0xC4:
            _huffman_first_symbols(data[pos + 2:pos + length], out)
        pos += length
        if marker == 0xDA:                   # start of scan: skip the compressed data
            m = _MARKER_IN_SCAN.search(data, pos)
            out["scans"].append((pos, m.start() if m else n))
            if not m:
                pos = n
                break
            pos = m.start()
    out["error"] = "the file ends before the end-of-image marker"
    return out


def _huffman_first_symbols(seg: bytes, out: dict) -> None:
    p = 0
    while p + 17 <= len(seg):
        counts = seg[p + 1:p + 17]
        total = sum(counts)
        if total and p + 17 < len(seg) and seg[p + 17] != 0:
            out["zero_code_is_empty"] = False
        p += 17 + total


def blank_stretch(data: bytes, st: dict, min_len: int = 512) -> float | None:
    """Where (as a fraction through the picture data) a sector-sized run of 0x00 or 0xFF
    bytes sits inside the compressed data, or None.

    Such runs are what a bad sector, an erased flash block or a failed copy leaves behind.
    A real encoder never writes 0xFF runs, and only writes 0x00 runs with optimised
    tables on perfectly flat areas (checked by ``zero_code_is_empty``).
    """
    if st["progressive"] or not st["scans"]:
        return None
    runs = [b"\xff" * min_len] + ([] if st["zero_code_is_empty"] else [b"\x00" * min_len])
    total = sum(e - s for s, e in st["scans"]) or 1
    done = 0
    for s, e in st["scans"]:
        hits = [i for i in (data.find(run, s, e) for run in runs) if i >= 0]
        if hits:
            return (done + min(hits) - s) / total
        done += e - s
    return None


def run_djpeg(data: bytes, scale_eighths: int) -> tuple[np.ndarray | None, list[str], bool]:
    """Decode with djpeg. Returns (pixels HxWx3, warnings, fatal)."""
    if not _DJPEG:
        return None, [], False
    try:
        r = subprocess.run([_DJPEG, "-scale", f"{scale_eighths}/8", "-pnm"], input=data, capture_output=True,
                           timeout=180)
    except subprocess.TimeoutExpired:
        return None, ["decoding took more than 3 minutes"], True
    msgs = [ln.strip() for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    if r.returncode == 1 or not r.stdout:
        return None, msgs, True
    return _parse_pnm(r.stdout), msgs, False


def _parse_pnm(buf: bytes) -> np.ndarray | None:
    m = re.match(rb"P([56])\s+(\d+)\s+(\d+)\s+(\d+)\s", buf)
    if not m:
        return None
    kind, w, h, maxval = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    ch = 3 if kind == 6 else 1
    if maxval > 255:
        return None
    arr = np.frombuffer(buf, dtype=np.uint8, count=w * h * ch, offset=m.end())
    arr = arr.reshape(h, w, ch)
    return np.repeat(arr, 3, axis=2) if ch == 1 else arr


def pillow_decode(data: bytes, target: int) -> tuple[np.ndarray | None, bool, str]:
    """Fallback without djpeg: (pixels, truncated, error)."""
    from PIL import Image, ImageFile
    try:
        im = Image.open(io.BytesIO(data))
        im.draft("RGB", (target, target))
        try:
            ImageFile.LOAD_TRUNCATED_IMAGES = False
            im.load()
            return np.asarray(im.convert("RGB")), False, ""
        except OSError as e:
            if "truncated" not in str(e):
                return None, False, str(e)
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        im = Image.open(io.BytesIO(data))
        im.draft("RGB", (target, target))
        im.load()
        return np.asarray(im.convert("RGB")), True, "truncated"
    except Exception as e:  # noqa: BLE001 - any decoder failure is a finding
        return None, False, str(e)
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False


def bottom_band(pix: np.ndarray) -> tuple[float, str]:
    """Fraction of rows at the bottom that are perfectly flat, and their colour name."""
    h = pix.shape[0]
    if h < 8:
        return 0.0, ""
    rows = pix.reshape(h, -1)
    # From the bottom up, a block of rows at a time, stopping at the first row with detail.
    flat, step = 0, 16
    while flat < h:
        lo = max(0, h - flat - step)
        std = rows[lo:h - flat].astype(np.float32).std(axis=1)[::-1]
        busy = np.nonzero(std >= 1.0)[0]
        if len(busy):
            flat += int(busy[0])
            break
        flat += len(std)
        step = min(step * 2, 512)
    if flat == 0:
        return 0.0, ""
    color = pix[h - flat:].reshape(-1, 3).mean(axis=0)
    r, g, b = color
    if all(118 <= c <= 138 for c in color) and max(abs(r - g), abs(g - b)) < 6:
        name = "gray"
    elif g > r + 60 and g > b + 60:
        name = "green"
    elif max(color) < 8:
        name = "black"
    else:
        name = "flat"
    return flat / h, name


def tear_start(pix: np.ndarray) -> float | None:
    """Where the picture abruptly shifts or changes colour across its width (fraction from top).

    Only used when the decoder has already reported damaged data: on its own, a sharp
    horizon would look the same.
    """
    h = pix.shape[0]
    if h < 32:
        return None
    a = pix.astype(np.int16)
    d = np.abs(a[1:] - a[:-1]).mean(axis=(1, 2))
    for k in np.argsort(d)[::-1][:8]:
        lo, hi = max(0, k - 12), min(len(d), k + 13)
        local = np.median(np.concatenate([d[lo:k], d[k + 1:hi]])) + 1.0
        if d[k] > 12.0 and d[k] > 3.5 * local:
            return float(k + 1) / h
    return None


def _crop_bars(t: np.ndarray) -> np.ndarray:
    """Cameras letterbox thumbnails with black bars when the shapes differ."""
    lum = t.mean(axis=2)
    dark_r = (lum.mean(axis=1) < 20) & (lum.std(axis=1) < 6)
    dark_c = (lum.mean(axis=0) < 20) & (lum.std(axis=0) < 6)
    top = int(np.argmax(~dark_r)) if (~dark_r).any() else 0
    bottom = len(dark_r) - int(np.argmax(~dark_r[::-1])) if (~dark_r).any() else len(dark_r)
    left = int(np.argmax(~dark_c)) if (~dark_c).any() else 0
    right = len(dark_c) - int(np.argmax(~dark_c[::-1])) if (~dark_c).any() else len(dark_c)
    return t[top:bottom, left:right]


def compare_thumb(pix: np.ndarray, exif_thumb: bytes | None) -> tuple[float, float] | None:
    """Compare the picture with the camera's own thumbnail, made from the intact picture.

    Returns (start, end) of the rows (fractions from the top) where most of the width
    no longer matches, or None when it matches or can't be compared (no thumbnail, a
    different shape, or a thumbnail that doesn't match anywhere, as after editing).
    """
    if not exif_thumb or pix.shape[0] < 16:
        return None
    from PIL import Image
    try:
        th = np.asarray(Image.open(io.BytesIO(exif_thumb)).convert("RGB"))
    except Exception:  # noqa: BLE001
        return None
    th = _crop_bars(th)
    th_h, th_w = th.shape[:2]
    if th_h < 24 or th_w < 24:
        return None
    if abs((th_w / th_h) / (pix.shape[1] / pix.shape[0]) - 1) > 0.03:
        return None
    small = np.asarray(Image.fromarray(pix).resize((th_w, th_h), Image.Resampling.BOX)).astype(np.int16)
    diff = np.abs(small - th.astype(np.int16)).max(axis=2)
    bad = (diff > 40).mean(axis=1)                    # fraction of each row that differs
    good_rows = bad < 0.15
    if good_rows[: max(3, th_h // 4)].mean() < 0.8:
        return None                                   # doesn't match at the top: edited, or another picture
    wrong = bad > 0.6
    if wrong.sum() < max(2, 0.03 * th_h):
        return None
    start = int(np.argmax(wrong))
    end = start
    while end < th_h and (wrong[end] or bad[end] > 0.3):
        end += 1
    if (end - start) < max(2, 0.03 * th_h):
        return None
    return start / th_h, end / th_h


def thumb_disagrees(exif_thumb: bytes | None, band_frac: float) -> bool:
    """True when the camera's own thumbnail shows detail where the main image is flat.

    Both are stored un-rotated, so "the bottom" means the same rows in each.
    """
    if not exif_thumb or band_frac <= 0:
        return False
    from PIL import Image
    try:
        th = np.asarray(Image.open(io.BytesIO(exif_thumb)).convert("RGB")).astype(np.float32)
    except Exception:  # noqa: BLE001
        return False
    th_h = th.shape[0]
    rows = max(1, int(th_h * band_frac * 0.8))
    region = th[th_h - rows:]
    return float(region.reshape(rows, -1).std(axis=1).mean()) > 4.0


def quality_estimate(quantization: dict | None) -> int | None:
    """Approximate JPEG quality (1-100) from the luminance quantization table."""
    if not quantization or 0 not in quantization:
        return None
    q = np.array(list(quantization[0])[:64], dtype=np.float64)
    if q.size != 64:
        return None
    scale = float(np.mean(q * 100.0 / _STD_LUMA))
    quality = (200.0 - scale) / 2.0 if scale <= 100 else 5000.0 / scale
    return int(max(1, min(100, round(quality))))


def pick_scale(width: int, height: int, target: int = 1600) -> int:
    """Largest DCT down-scaling (in eighths) that keeps the long edge at least ``target``."""
    long_edge = max(width, height) or target
    for eighths in (1, 2, 4):
        if long_edge * eighths / 8 >= target:
            return eighths
    return 8
