"""Real media for the synthetic drives: photos, music and video, healthy and damaged.

Photos are small (640x480) but real JPEGs that look like photos (smooth shapes, light
gradients and sensor noise), with camera EXIF data and the camera's own thumbnail, so
the integrity checks see what they'd see on a real drive. Music and video are made by
ffmpeg with bit-exact settings. Everything is deterministic for a key and seed, and
memoised, because the same file appears on several drives.

The damage functions reproduce what's actually found on old drives: copies cut off,
sectors of zeros (bad sectors, failed copies), clusters of another file's data (FAT
cross-links), and damaged photos that were opened and saved again.
"""

from __future__ import annotations

import hashlib
import io
import random
import shutil
import subprocess
import tempfile
import wave
import zipfile
from functools import lru_cache
from pathlib import Path

import numpy as np

try:
    import piexif
except ImportError:  # dev extra; without it photos have no EXIF
    piexif = None

FFMPEG = shutil.which("ffmpeg")

CAMERAS = {
    "xmas": ("Canon", "Canon PowerShot A520", "2009:12:25 {h:02d}:{m:02d}:{s:02d}"),
    "xmas-extra": ("Canon", "Canon PowerShot A520", "2009:12:26 {h:02d}:{m:02d}:{s:02d}"),
    "lake": ("NIKON", "COOLPIX P5000", "2011:08:14 {h:02d}:{m:02d}:{s:02d}"),
    "dcim": ("SONY", "DSC-W55", "2008:06:{d:02d} {h:02d}:{m:02d}:{s:02d}"),
    "print": ("NIKON", "COOLPIX P5000", "2011:08:15 10:00:00"),
    "hol": ("Canon", "Canon PowerShot A520", "2010:07:{d:02d} {h:02d}:{m:02d}:{s:02d}"),
    "raw": ("Canon", "Canon EOS 450D", "2013:04:{d:02d} {h:02d}:{m:02d}:{s:02d}"),
    "live": ("Apple", "iPhone 6", "2015:06:{d:02d} {h:02d}:{m:02d}:{s:02d}"),
    "burst": ("Canon", "Canon PowerShot A520", "2012:05:12 14:03:10"),
}


def _rng(seed: int, key: str) -> np.random.Generator:
    return np.random.default_rng(list(f"{seed}:{key}".encode()))


def scene(seed: int, key: str, w: int = 640, h: int = 480) -> np.ndarray:
    """Something photo-like: a sky gradient, soft blobs, a horizon and sensor noise."""
    rng = _rng(seed, key)
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    top, bottom = rng.uniform(60, 220, 3), rng.uniform(20, 160, 3)
    img = top[None, None, :] * (1 - y / h)[..., None] + bottom[None, None, :] * (y / h)[..., None]
    horizon = rng.uniform(0.35, 0.7) * h + 12 * np.sin(x / rng.uniform(30, 90))
    ground = rng.uniform(30, 140, 3)
    img = np.where((y > horizon)[..., None], img * 0.4 + ground * 0.6, img)
    for _ in range(int(rng.integers(4, 9))):
        cx, cy, r = rng.uniform(0, w), rng.uniform(0, h), rng.uniform(20, 120)
        colour = rng.uniform(0, 255, 3)
        mask = np.exp(-(((x - cx) ** 2 + (y - cy) ** 2) / (2 * r * r)))[..., None]
        img = img * (1 - mask * 0.8) + colour * mask * 0.8
    img += rng.normal(0, 4, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def _exif(seed: int, key: str, thumb: bytes | None, taken: str | None = None) -> bytes:
    if piexif is None:
        return b""
    album = key.split(":", 1)[0]
    make, model, when = CAMERAS.get(album, ("Canon", "Canon PowerShot A520", "2010:05:01 12:00:00"))
    r = random.Random(f"{seed}:exif:{key}")
    taken = taken or when.format(d=r.randint(1, 28), h=r.randint(9, 20), m=r.randint(0, 59), s=r.randint(0, 59))
    data = {"0th": {piexif.ImageIFD.Make: make.encode(), piexif.ImageIFD.Model: model.encode(),
                    piexif.ImageIFD.Orientation: 1, piexif.ImageIFD.DateTime: taken.encode()},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: taken.encode(), piexif.ExifIFD.DateTimeDigitized: taken.encode()},
            "1st": {}, "thumbnail": thumb or None}
    return piexif.dump(data)


def encode(pixels: np.ndarray, *, quality: int = 85, exif: bytes = b"", progressive: bool = False,
           optimize: bool = False, mode: str | None = None) -> bytes:
    from PIL import Image
    im = Image.fromarray(pixels)
    if mode:
        im = im.convert(mode)
    b = io.BytesIO()
    kw = {"quality": quality, "progressive": progressive, "optimize": optimize}
    if exif:
        kw["exif"] = exif
    im.save(b, "JPEG", **kw)
    return b.getvalue()


def thumbnail(pixels: np.ndarray) -> bytes:
    from PIL import Image
    t = Image.fromarray(pixels)
    t.thumbnail((160, 120))
    b = io.BytesIO()
    t.save(b, "JPEG", quality=70)
    return b.getvalue()


@lru_cache(maxsize=4096)
def photo(seed: int, key: str, camera: bool = True) -> bytes:
    pix = scene(seed, key)
    return encode(pix, exif=_exif(seed, key, thumbnail(pix)) if camera else b"")


@lru_cache(maxsize=256)
def emailed(seed: int, key: str) -> bytes:
    """A photo shrunk for email by some old program: smaller, no EXIF."""
    from PIL import Image
    im = Image.fromarray(scene(seed, key)).resize((480, 360), Image.Resampling.BILINEAR)
    return encode(np.asarray(im), quality=70)


# ── damage ─────────────────────────────────────────────────────────────────────
def truncated(data: bytes, keep: float = 0.6, add_eoi: bool = False) -> bytes:
    cut = data[: int(len(data) * keep)]
    return cut + b"\xff\xd9" if add_eoi else cut


def zeroed(data: bytes, at: float = 0.5, length: int = 4096) -> bytes:
    pos = int(len(data) * at) // 512 * 512
    return data[:pos] + bytes(length) + data[pos + length:]


def crosslinked(data: bytes, other: bytes, at: float = 0.55, length: int = 4096) -> bytes:
    """A cluster replaced by part of another file, as a damaged FAT leaves it."""
    pos = int(len(data) * at) // 512 * 512
    return data[:pos] + other[4096:4096 + length] + data[pos + length:]


def resaved_damaged(seed: int, key: str, keep: float = 0.6, camera: bool = True) -> bytes:
    """A truncated photo opened in an editor and saved again: the gray band is baked in,
    and the editor kept the camera's original EXIF thumbnail."""
    from PIL import Image, ImageFile
    pix = scene(seed, key)
    broken = truncated(encode(pix), keep, add_eoi=True)
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        im = Image.open(io.BytesIO(broken))
        im.load()
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False
    return encode(np.asarray(im.convert("RGB")), quality=90, exif=_exif(seed, key, thumbnail(pix)) if camera else b"")


def with_trailer(data: bytes, extra: bytes) -> bytes:
    return data + extra


def stray_bytes_before_eoi(data: bytes, n: int = 12) -> bytes:
    """A few junk bytes before the end marker: a harmless quirk of some encoders.
    (The decoder reads a few bytes ahead, so it reports about ``n - 3``.)"""
    assert data.endswith(b"\xff\xd9")
    return data[:-2] + b"\x5a" * n + b"\xff\xd9"


def flat_bottom(seed: int, key: str, value: int, rows: float = 0.25) -> bytes:
    """A genuine picture whose bottom is one flat colour (a scan's margin, a night sky)."""
    pix = scene(seed, key).copy()
    pix[int(pix.shape[0] * (1 - rows)):] = value
    return encode(pix)


def flat_dark_optimised(seed: int, key: str) -> bytes:
    """Mostly pure black, saved with optimised tables: long runs of zero bytes, legitimately."""
    pix = np.zeros((480, 640, 3), np.uint8)
    pix[40:120, 40:300] = scene(seed, key)[40:120, 40:300]
    return encode(pix, optimize=True)


def png(seed: int, key: str) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    Image.fromarray(scene(seed, key, 320, 240)).save(b, "PNG")
    return b.getvalue()


# ── documents ──────────────────────────────────────────────────────────────────
def pdf(body: bytes, complete: bool = True) -> bytes:
    out = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n" + body
    return out + b"\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n" if complete else out


def office_zip(body: bytes, name: str = "word/document.xml") -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_STORED) as z:
        for n, data in (("[Content_Types].xml", b"<Types/>"), ("_rels/.rels", b"<Relationships/>"), (name, body)):
            info = zipfile.ZipInfo(n, date_time=(2010, 1, 1, 0, 0, 0))
            z.writestr(info, data)
    return b.getvalue()


def ole(body: bytes) -> bytes:
    """An old Word/Excel file: the OLE2 signature and arbitrary content."""
    return b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + body


# ── music and video ────────────────────────────────────────────────────────────
def _ffmpeg(args: list[str], ext: str) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / f"out.{ext}"
        subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-y", *args, "-fflags", "+bitexact", "-flags", "+bitexact",
                        "-flags:a", "+bitexact", str(out)], check=True, capture_output=True)
        return out.read_bytes()


@lru_cache(maxsize=256)
def track(seed: int, key: str, ext: str = "m4a", artist: str = "", album: str = "", title: str = "",
          number: int = 0, seconds: float = 6.0) -> bytes:
    r = random.Random(f"{seed}:track:{key}")
    freq = r.randint(200, 800)
    codec = {"m4a": ["-c:a", "aac", "-b:a", "96k", "-f", "ipod"], "mp3": ["-c:a", "libmp3lame", "-b:a", "128k"],
             "flac": ["-c:a", "flac"], "wav": ["-c:a", "pcm_s16le"]}[ext]
    tags = []
    for k, v in (("artist", artist), ("album", album), ("title", title), ("track", str(number) if number else "")):
        if v:
            tags += ["-metadata", f"{k}={v}"]
    return _ffmpeg(["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}:sample_rate=44100", "-ac", "2",
                    "-map_metadata", "-1", *tags, *codec], ext)


ENCODINGS = {
    "mp3": ["-c:a", "libmp3lame", "-b:a", "128k"], "mp3_320": ["-c:a", "libmp3lame", "-b:a", "320k"],
    "m4a": ["-c:a", "aac", "-b:a", "192k", "-f", "ipod"], "alac": ["-c:a", "alac", "-f", "ipod"],
    "flac": ["-c:a", "flac"], "wav": ["-c:a", "pcm_s16le"],
}
_EXT = {"mp3_320": "mp3", "alac": "m4a"}


def _song_pcm(seed: int, key: str, seconds: float, gain_db: float = 0.0) -> bytes:
    """Something music-like: a melody of decaying notes with harmonics, and hi-hat noise
    reaching up to 20 kHz, so fingerprints and lossy encoders behave as they do on music."""
    r = np.random.default_rng(int.from_bytes(hashlib.blake2s(f"{seed}:song:{key}".encode(), digest_size=8).digest(),
                                             "little"))
    sr = 44100
    n = int(seconds * sr)
    t = np.arange(n) / sr
    out = np.zeros(n)
    scale = 220 * 2 ** (np.array([0, 2, 4, 5, 7, 9, 11, 12]) / 12)
    beat = 60 / int(r.integers(90, 140))
    i = 0
    while i * beat < seconds:
        f = float(r.choice(scale)) * float(r.choice([1, 2]))
        s, e = int(i * beat * sr), min(n, int((i + 1) * beat * sr))
        tt = t[s:e] - t[s]
        env = np.exp(-3 * tt)
        for h in range(1, 6):
            out[s:e] += env * np.sin(2 * np.pi * f * h * tt) / h
        hat = r.standard_normal(e - s) * np.exp(-40 * tt) * 0.15
        out[s:e] += np.diff(np.concatenate([[0.0], hat]))
        i += 1
    out = out / (np.max(np.abs(out)) * 1.1) * 10 ** (gain_db / 20)
    st = np.clip(np.stack([out, np.roll(out, 50)], 1), -1, 1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((st * 32767).astype("<i2").tobytes())
    return buf.getvalue()


@lru_cache(maxsize=64)
def song(seed: int, key: str, enc: str = "mp3", seconds: float = 20.0, tags: tuple = (), gain_db: float = 0.0,
         via: str | None = None) -> bytes:
    """A synthetic song encoded as ``enc`` (see ENCODINGS). ``via`` encodes it that way first:
    ``song(..., "flac", via="mp3")`` is a FLAC made from a 128 kbit/s MP3. ``tags`` are
    (name, value) pairs."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src.wav"
        src.write_bytes(_song_pcm(seed, key, seconds, gain_db))
        if via:
            mid = Path(tmp) / f"mid.{_EXT.get(via, via)}"
            mid.write_bytes(_ffmpeg(["-i", str(src), *ENCODINGS[via]], _EXT.get(via, via)))
            src = mid
        meta = [x for k, v in tags for x in ("-metadata", f"{k}={v}")]
        return _ffmpeg(["-i", str(src), "-map", "0:a", "-map_metadata", "-1", *meta, *ENCODINGS[enc]],
                       _EXT.get(enc, enc))


@lru_cache(maxsize=32)
def video(seed: int, key: str, seconds: float = 8.0, size: str = "320x240") -> bytes:
    r = random.Random(f"{seed}:video:{key}")
    pattern = r.choice(["testsrc2", "smptebars", "mandelbrot"])
    src = f"{pattern}=size=320x240:rate=25" + ("" if pattern == "mandelbrot" else f":duration={seconds}")
    if size != "320x240":
        src += f",scale={size.replace('x', ':')}"
    return _ffmpeg(["-f", "lavfi", "-i", src, "-f", "lavfi", "-i", f"sine=frequency={r.randint(200, 600)}:duration={seconds}",
                    "-t", str(seconds), "-c:v", "libx264", "-preset", "veryfast", "-x264-params", "threads=1",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-map_metadata", "-1",
                    "-metadata", "creation_time=2011-08-14T15:20:00Z", "-f", "mov"], "mov")


# ── versions of the same photo (Phase 3) ───────────────────────────────────────
def resaved(seed: int, key: str, quality: int = 60) -> bytes:
    """Saved again at lower quality, without the camera's details (as many programs do)."""
    return encode(scene(seed, key), quality=quality)


def scaled(seed: int, key: str, width: int, quality: int = 80) -> bytes:
    from PIL import Image
    im = Image.fromarray(scene(seed, key))
    im = im.resize((width, round(width * im.height / im.width)), Image.Resampling.BICUBIC)
    return encode(np.asarray(im), quality=quality)


def toned(seed: int, key: str, how: str) -> bytes:
    """An edit: warmer colours, or brighter."""
    pix = scene(seed, key).astype(np.float32)
    if how == "warm":
        pix *= np.array([1.15, 1.0, 0.82], dtype=np.float32)
    else:
        pix = pix * 1.25 + 12
    return encode(np.clip(pix, 0, 255).astype(np.uint8), quality=88)


def cropped_square(seed: int, key: str) -> bytes:
    pix = scene(seed, key)
    h, w = pix.shape[:2]
    return encode(pix[:, (w - h) // 2:(w - h) // 2 + h], quality=88)


def rotated(seed: int, key: str) -> bytes:
    return encode(np.ascontiguousarray(np.rot90(scene(seed, key))), quality=88)


def burst_shot(seed: int, key: str, i: int, start: str = "2012:05:12 14:03:10") -> bytes:
    """Shot ``i`` of a burst: the camera pans a little, half a second later each time."""
    from datetime import datetime, timedelta
    wide = scene(seed, key, 640 + 60, 480)
    pix = np.ascontiguousarray(wide[:, i * 15:i * 15 + 640])
    t = datetime.strptime(start, "%Y:%m:%d %H:%M:%S") + timedelta(seconds=i)
    return encode(pix, exif=_exif(seed, "burst:" + key, thumbnail(pix), taken=t.strftime("%Y:%m:%d %H:%M:%S")))


def dng(seed: int, key: str) -> bytes:
    """A small but real camera RAW file (DNG)."""
    import tifffile
    rng = np.random.default_rng(list(f"{seed}:dng:{key}".encode()))
    y, x = np.mgrid[0:200, 0:300]
    raw = ((np.sin(x / 20) + np.cos(y / 15) + 2) * 900 + rng.integers(0, 200, (200, 300))).astype(np.uint16)
    b = io.BytesIO()
    tifffile.imwrite(b, raw, photometric="cfa", compression=None, subfiletype=0,
                     extratags=[(33421, "H", 2, (2, 2)), (33422, "B", 4, (0, 1, 1, 2)), (50706, "B", 4, (1, 4, 0, 0)),
                                (50708, "s", 0, "Canon EOS 450D"), (50721, "f", 9, (1, 0, 0, 0, 1, 0, 0, 0, 1)),
                                (50717, "H", 1, 4095)])
    return b.getvalue()


def xmp(stem: str) -> bytes:
    return (f'<?xpacket begin=""?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description '
            f'xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="4" xmp:Label="{stem}"/></rdf:RDF></x:xmpmeta>'
            '<?xpacket end="w"?>').encode()


def available() -> bool:
    return FFMPEG is not None and piexif is not None
