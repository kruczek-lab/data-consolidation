"""Pictures: JPEG, HEIC, PNG, TIFF and other bitmaps, and camera RAW files.

These functions run in worker processes and take the file's bytes, already in memory
from the hashing read, so a photo is read from the drive exactly once.
"""

from __future__ import annotations

import io
from datetime import datetime

import numpy as np

from archivist.integrity import jpeg as J
from archivist.integrity.grades import CORRUPT, DECODED, HEALTHY, SUSPECT, UNCHECKED, Result

THUMB_PX = 256
PREVIEW_PX = 1600
BAND_MIN = 0.03          # flat rows at the bottom, as a fraction of the height

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except Exception:  # noqa: BLE001 - HEIC support is optional
    pillow_heif = None

_TRANSPOSE = {2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM", 5: "TRANSPOSE",
              6: "ROTATE_270", 7: "TRANSVERSE", 8: "ROTATE_90"}


def check_image(data: bytes, ext: str, family: str, want_previews: bool = True) -> Result:
    try:
        if family == "jpeg":
            return _check_jpeg(data, want_previews)
        if family == "raw":
            return _check_raw(data, want_previews)
        return _check_bitmap(data, ext, want_previews)
    except MemoryError:
        r = Result(family)
        return r.add("TOO_BIG", "Too large to decode on this computer; not checked.", UNCHECKED)


# ── metadata ───────────────────────────────────────────────────────────────────
def _exif_date(value) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        t = datetime.strptime(value.strip()[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    # Cameras whose clock was never set report 1970, 1980 or 2000-01-01.
    if t.year < 1995 or (t.month == 1 and t.day == 1 and t.hour == 0 and t.minute == 0 and t.year in (2000, 2001)):
        return None
    return t.isoformat()


def _gps(gps: dict) -> tuple[float | None, float | None]:
    def deg(v, ref):
        try:
            d, m, s = (float(x) for x in v)
            val = d + m / 60 + s / 3600
            return -val if ref in ("S", "W") else val
        except Exception:  # noqa: BLE001
            return None
    if not gps:
        return None, None
    return deg(gps.get(2), gps.get(1)), deg(gps.get(4), gps.get(3))


def read_meta(im, raw_exif: bytes | None = None) -> tuple[dict, bytes | None]:
    """Picture metadata from Pillow, plus the camera's embedded thumbnail (JPEG bytes)."""
    from PIL import ExifTags
    meta = {"width": im.size[0], "height": im.size[1], "orientation": 1, "has_exif": False}
    thumb = None
    try:
        exif = im.getexif()
    except Exception:  # noqa: BLE001
        exif = None
    if exif:
        meta["has_exif"] = True
        sub = exif.get_ifd(ExifTags.IFD.Exif) or {}
        meta.update(
            orientation=int(exif.get(274) or 1) if str(exif.get(274) or 1).isdigit() else 1,
            make=str(exif.get(271) or "").strip("\x00 ") or None,
            model=str(exif.get(272) or "").strip("\x00 ") or None,
            software=str(exif.get(305) or "").strip("\x00 ") or None,
            taken_at=_exif_date(sub.get(36867)) or _exif_date(exif.get(306)),
            taken_at_source="exif" if (sub.get(36867) or exif.get(306)) else None,
            subsec=str(sub.get(37521) or "").strip() or None,
            tz_offset=str(sub.get(36881) or "").strip() or None,
            body_serial=str(sub.get(42033) or "").strip() or None,
            lens=str(sub.get(42036) or "").strip() or None,
        )
        if meta["taken_at"] is None:
            meta["taken_at_source"] = None
        lat, lon = _gps(exif.get_ifd(ExifTags.IFD.GPSInfo) or {})
        meta.update(gps_lat=lat, gps_lon=lon)
        ifd1 = exif.get_ifd(ExifTags.IFD.IFD1) or {}
        off, length = ifd1.get(513), ifd1.get(514)
        raw = raw_exif or (im.info.get("exif") if hasattr(im, "info") else None)
        if off and length and raw:
            base = 6 if raw.startswith(b"Exif\x00\x00") else 0
            thumb = raw[base + off: base + off + length] or None
    return meta, thumb


# ── previews ───────────────────────────────────────────────────────────────────
def orient(img, orientation: int):
    from PIL import Image
    name = _TRANSPOSE.get(int(orientation or 1))
    return img.transpose(getattr(Image.Transpose, name)) if name else img


def make_previews(img) -> tuple[bytes, bytes]:
    from PIL import Image
    big = img.convert("RGB")
    if max(big.size) > PREVIEW_PX:
        big = big.copy()
        big.thumbnail((PREVIEW_PX, PREVIEW_PX), Image.Resampling.BILINEAR, reducing_gap=2.0)
    small = big.copy()
    small.thumbnail((THUMB_PX, THUMB_PX), Image.Resampling.BILINEAR, reducing_gap=2.0)
    out = []
    for im, q, prog in ((small, 75, False), (big, 80, True)):
        b = io.BytesIO()
        im.save(b, "JPEG", quality=q, progressive=prog)
        out.append(b.getvalue())
    return out[0], out[1]


def _pct(frac: float) -> int:
    return max(1, int(round(frac * 100)))


# ── JPEG ───────────────────────────────────────────────────────────────────────
def _check_jpeg(data: bytes, want_previews: bool) -> Result:
    from PIL import Image, UnidentifiedImageError
    r = Result("jpeg", level=DECODED)
    st = J.structure(data)
    meta, exif_thumb, quant = {}, None, None
    try:
        im = Image.open(io.BytesIO(data))
        meta, exif_thumb = read_meta(im)
        quant = getattr(im, "quantization", None)
        meta["jpeg_quality"] = J.quality_estimate(quant)
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        im = None
    r.meta = meta
    w, h = meta.get("width") or 0, meta.get("height") or 0
    pix, warnings, fatal = J.run_djpeg(data, J.pick_scale(w, h, PREVIEW_PX))
    pil_truncated = False
    if pix is None:
        # No djpeg, or djpeg can't handle it (CMYK, unusual colour spaces): Pillow decides.
        pix, pil_truncated, err = J.pillow_decode(data, PREVIEW_PX)
        if pix is None:
            why = warnings[-1] if warnings else (err or "unknown format")
            if im is None:
                return r.add("CANT_OPEN", "Can't be opened: the start of the file is damaged or it isn't really a JPEG.", CORRUPT)
            if J.blank_stretch(data, st) is not None:
                return r.add("BLANK_STRETCH", "Can't be decoded: part of the file is blank (all zeros or all 0xFF), as a "
                             "bad sector or a failed copy leaves it.", CORRUPT)
            return r.add("CANT_DECODE", f"Can't be decoded ({_plain(why)}).", CORRUPT)
        fatal = False
    premature_eof = any("Premature end of JPEG file" in m for m in warnings) or pil_truncated
    benign = [m for m in warnings if J.is_benign_warning(m)]
    data_warnings = [m for m in warnings if ("Corrupt JPEG data" in m or "Huffman" in m or "Bogus" in m)
                     and m not in benign and "Premature end of JPEG file" not in m]
    band, color = J.bottom_band(pix)
    blank = J.blank_stretch(data, st)
    mismatch = J.compare_thumb(pix, exif_thumb)

    if premature_eof or (not st["eoi"] and data_warnings):
        if band >= 0.01:
            r.add("TRUNCATED", f"The file ends early: the bottom {_pct(band)}% of the picture is missing "
                  f"(shown as {_colour(color)}).", CORRUPT)
        else:
            r.add("TRUNCATED", "The file ends early: the end of the picture data is missing.", CORRUPT)
    elif blank is not None:
        r.add("BLANK_STRETCH", f"Part of the file is blank (all zeros or all 0xFF), as a bad sector or a failed "
              f"copy leaves it: the picture is damaged from about {_pct(blank)}% of the way down.", CORRUPT)
    elif data_warnings and band >= BAND_MIN:
        r.add("DATA_MISSING", f"Incomplete: the picture stops {100 - _pct(band)}% of the way down and the rest is "
              f"{_colour(color)}.", CORRUPT)
    elif mismatch and (data_warnings or benign or mismatch[1] >= 0.97):
        r.add("THUMB_MISMATCH", f"Damaged: from about {_pct(mismatch[0])}% of the way down the picture no longer "
              "matches the small preview the camera made of it.", CORRUPT)
    elif data_warnings:
        tear = J.tear_start(pix)
        if tear is not None and tear < 0.98:
            r.add("GARBLED", f"Damaged data: the picture is shifted or discoloured from about {int(tear * 100)}% of "
                  "the way down.", CORRUPT)
        else:
            r.add("DECODER_WARNING", "The decoder reported damaged data, but no visible damage was found. "
                  "Worth a look.", SUSPECT)
    elif mismatch:
        r.add("THUMB_MISMATCH", f"Part of the picture ({_pct(mismatch[0])}% to {_pct(mismatch[1])}% of the way down) "
              "doesn't match the small preview the camera made: damage, or a later edit.", SUSPECT)
    elif band >= BAND_MIN and color in ("gray", "green"):
        if J.thumb_disagrees(exif_thumb, band):
            r.add("FLAT_BAND_CONFIRMED", f"The bottom {_pct(band)}% is flat {color}, but the camera's own small preview "
                  "shows picture there: the photo was damaged and then saved again.", CORRUPT)
        else:
            r.add("FLAT_BAND", f"The bottom {_pct(band)}% is perfectly flat {color}, which usually means damage, "
                  "although the file itself is intact.", SUSPECT)
    elif not st["eoi"]:
        r.add("ODD_STRUCTURE", "It decodes, but the file doesn't end the way a JPEG should.", SUSPECT)
    if benign and r.grade == HEALTHY:
        r.note("EXTRA_BYTES", "A few stray bytes before the end marker: common with some cameras and harmless.")
    if st["eoi"] and st["trailing"] > 16:
        r.note("TRAILER", "Extra data after the picture (a second image or camera data): normal.")
    if not r.reasons:
        r.note("OK", "Every byte decoded; no damage found.")
    if want_previews:
        r.thumb, r.preview = make_previews(orient(Image.fromarray(pix), meta.get("orientation", 1)))
    return r


def _colour(name: str) -> str:
    return name if name and name != "flat" else "one flat colour"


def _plain(msg: str) -> str:
    msg = msg.strip().rstrip(".")
    return msg[:120] if msg else "unknown error"


# ── other bitmaps (HEIC, PNG, TIFF, GIF, BMP, WebP, PSD, ...) ──────────────────
def _check_bitmap(data: bytes, ext: str, want_previews: bool) -> Result:
    from PIL import Image, ImageFile, UnidentifiedImageError
    r = Result("image", level=DECODED)
    if ext in ("heic", "heif", "hif") and pillow_heif is None:
        return r.add("NO_DECODER", "HEIC support isn't installed, so this photo couldn't be checked.", UNCHECKED)
    try:
        im = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as e:
        return r.add("CANT_OPEN", f"Can't be opened: the file is damaged or not really a {ext.upper()} ({_plain(str(e))}).", CORRUPT)
    r.meta, _ = read_meta(im)
    if im.format == "PNG":
        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "truncat" in msg.lower() or "end of" in msg.lower():
                return r.add("TRUNCATED", "The file ends early: part of the picture is missing.", CORRUPT)
            return r.add("CHECKSUM", f"Damaged: a checksum inside the file doesn't match ({_plain(msg)}).", CORRUPT)
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    first = None
    try:
        frames = getattr(im, "n_frames", 1) or 1
        for i in range(min(frames, 50)):
            if i:
                im.seek(i)
            im.load()
            if first is None:
                first = im.copy()
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "truncated" in msg or "Unexpected end of file" in msg or "end of file" in msg.lower():
            return r.add("TRUNCATED", "The file ends early: part of the picture is missing.", CORRUPT)
        return r.add("CANT_DECODE", f"Can't be decoded ({_plain(msg)}).", CORRUPT)
    if ext in ("heic", "heif", "hif") and first is not None:
        pix = np.asarray(first.convert("RGB").resize((max(1, first.width // 4), max(1, first.height // 4))))
        band, color = J.bottom_band(pix)
        if band >= BAND_MIN and color in ("gray", "green"):
            r.add("FLAT_BAND", f"The bottom {_pct(band)}% is perfectly flat {color}, which usually means damage.", SUSPECT)
    if not r.reasons:
        r.note("OK", "Every byte decoded; no damage found.")
    if want_previews and first is not None:
        r.thumb, r.preview = make_previews(orient(first, r.meta.get("orientation", 1)))
    return r


# ── camera RAW ─────────────────────────────────────────────────────────────────
def _check_raw(data: bytes, want_previews: bool) -> Result:
    from PIL import Image
    r = Result("raw", level=DECODED)
    try:
        import rawpy
    except ImportError:
        return r.add("NO_DECODER", "RAW support isn't installed, so this file couldn't be checked.", UNCHECKED)
    try:
        im = Image.open(io.BytesIO(data))      # most RAW formats are TIFF inside: camera details
        r.meta, _ = read_meta(im)
    except Exception:  # noqa: BLE001
        r.meta = {}
    try:
        raw = rawpy.imread(io.BytesIO(data))
    except rawpy.LibRawFileUnsupportedError:
        return r.add("UNSUPPORTED", "This camera's RAW format isn't supported by the checker; not checked.", UNCHECKED)
    except (rawpy.LibRawError, OSError) as e:
        return r.add("CANT_OPEN", f"Can't be opened ({_plain(str(e))}).", CORRUPT)
    with raw:
        try:
            arr = raw.raw_image_visible
        except rawpy.LibRawIOError:
            return r.add("TRUNCATED", "The file ends early: the sensor data is incomplete.", CORRUPT)
        except (rawpy.LibRawError, OSError) as e:
            return r.add("CANT_DECODE", f"The sensor data is damaged ({_plain(str(e))}).", CORRUPT)
        r.meta.update(width=int(raw.sizes.width), height=int(raw.sizes.height))
        rows = arr.reshape(arr.shape[0], -1).max(axis=1)
        empty = int(np.argmax(rows[::-1] != 0)) if rows.any() else len(rows)
        if empty / max(1, len(rows)) >= 0.02:
            r.add("TRUNCATED", f"The file ends early: the bottom {_pct(empty / len(rows))}% of the sensor data is empty.", CORRUPT)
        elif not r.reasons:
            r.note("OK", "The sensor data decoded completely; no damage found.")
        if want_previews:
            img = None
            try:
                t = raw.extract_thumb()
                if t.format == rawpy.ThumbFormat.JPEG:
                    img = Image.open(io.BytesIO(t.data))
                    img.load()
                else:
                    img = Image.fromarray(t.data)
            except Exception:  # noqa: BLE001 - no embedded preview: render one
                try:
                    img = Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8))
                except Exception:  # noqa: BLE001
                    img = None
            if img is not None:
                r.thumb, r.preview = make_previews(orient(img, r.meta.get("orientation", 1)))
    if r.grade == HEALTHY and not r.reasons:
        r.note("OK", "No damage found.")
    return r
