"""Video and audio, checked with ffprobe, ffmpeg and flac.

Video: the whole file is read and demuxed (catches files cut off while copying, and
missing indexes), and the first and last ten seconds are decoded. A full decode of every
frame is a setting: it's slow on an older CPU.

Audio: every sample is decoded and the decoded length compared with the length the file
claims. FLAC files also carry an MD5 of their audio, which ``flac -t`` checks.
Copy-protected iTunes purchases are recognised and flagged rather than called damaged.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections import deque

from archivist.integrity.grades import CORRUPT, DECODED, STRUCTURE, SUSPECT, UNCHECKED, Result
from archivist.integrity.images import make_previews
from archivist.integrity.sandbox import unprivileged

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
FLAC = shutil.which("flac")

LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "mlp", "truehd", "shorten"}
DRM_TAGS = {"drms", "drmi", "drac", "encv", "enca", "p608"}
CUT_OFF = re.compile(r"moov atom not found|stream ends prematurely|truncat|partial file|unexpected end|"
                     r"Invalid data found|Packet corrupt|error reading header|End of file", re.I)


# What's kept of a tool's output. A damaged file can make ffmpeg print millions of error
# lines, and these checks run inside the worker, so nothing here grows with the file.
OUT_LIMIT = 64 << 20          # output kept whole (ffprobe's report, a preview frame, a 30-second clip)
PROGRESS_KEEP = 64 << 10      # of ffmpeg's progress stream, only the end is needed
ERR_HEAD, ERR_TAIL = 400, 50  # error lines kept, first and last; the rest are only counted
LINE_MAX = 2000               # characters kept of one line


class Ran(subprocess.CompletedProcess):
    """A finished run, with ``err_lines``: how many lines it printed on stderr, kept or not."""
    err_lines = 0


class Errors(list):
    """Error lines kept from a run; ``total`` is how many there were in all."""

    def __init__(self, lines=(), total: int = 0):
        super().__init__(lines)
        self.total = max(total, len(self))

    def append(self, line: str) -> None:
        super().append(line)
        self.total += 1


def _count(errs: list) -> int:
    return getattr(errs, "total", len(errs))


def _drain_out(pipe, keep: bytearray, limit: int, tail: bool) -> None:
    while chunk := pipe.read(1 << 16):
        if tail:
            keep += chunk
            if len(keep) > limit:
                del keep[:len(keep) - limit]
        elif len(keep) < limit:
            keep += chunk[:limit - len(keep)]


def _drain_err(pipe, head: list, tail: deque, count: list) -> None:
    def take(line: bytes) -> None:
        line = line.strip()
        if line:
            count[0] += 1
            text = line[:LINE_MAX].decode("utf-8", "replace")
            if len(head) < ERR_HEAD:
                head.append(text)
            else:
                tail.append(text)

    rest = b""
    while chunk := pipe.read(1 << 16):
        *lines, rest = (rest + chunk.replace(b"\r", b"\n")).split(b"\n")
        for line in lines:
            take(line)
        if len(rest) > LINE_MAX * 4:        # a line that never ends
            take(rest)
            rest = b""
    take(rest)


def _run(cmd: list[str], timeout: float, binary: bool = False, progress: bool = False) -> Ran:
    """Run a tool, keeping its output within limits (``progress``: stdout is ffmpeg's progress
    stream, of which only the end is kept)."""
    p = subprocess.Popen(unprivileged(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, head, tail, count = bytearray(), [], deque(maxlen=ERR_TAIL), [0]
    readers = [threading.Thread(target=_drain_out, args=(p.stdout, out, PROGRESS_KEEP if progress else OUT_LIMIT,
                                                         progress), daemon=True),
               threading.Thread(target=_drain_err, args=(p.stderr, head, tail, count), daemon=True)]
    for t in readers:
        t.start()
    timed_out = False
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        for t in readers:
            t.join()
        p.stdout.close()
        p.stderr.close()
    if timed_out:
        r = Ran(cmd, -9, stdout=b"" if binary else "", stderr="timed out")
        r.err_lines = 1
        return r
    r = Ran(cmd, p.returncode, stdout=bytes(out) if binary else out.decode("utf-8", "replace"),
            stderr="\n".join([*head, *tail]))
    r.err_lines = count[0]
    return r


SHORT_VIDEO_S = 60      # videos up to this long are always decoded in full


def _clean(err: str, path: str) -> str:
    """ffmpeg's last message without the file's path or its internal prefixes."""
    lines = [ln for ln in (err or "").splitlines() if ln.strip()]
    if not lines:
        return "unknown error"
    msg = lines[-1].replace(path + ": ", "").replace(path, "the file")
    msg = re.sub(r"^\[[^\]]*@ 0x[0-9a-f]+\]\s*", "", msg)
    return msg.strip().rstrip(".")[:120]


def probe(path: str) -> tuple[dict | None, str]:
    r = _run([FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path], 120)
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    if r.returncode != 0 or not data.get("streams"):
        return None, (r.stderr or "").strip()
    return data, (r.stderr or "").strip()


def _open_failure(r: Result, err: str, path: str) -> Result:
    if "moov atom not found" in err:
        return r.add("NO_INDEX", "Can't be played: the index at the end of the file is missing, usually because the "
                     "file was cut off while copying or recording.", CORRUPT)
    return r.add("CANT_OPEN", f"Can't be opened ({_clean(err, path)}).", CORRUPT)


def _riff_shortfall(path: str) -> float | None:
    """WAV and AIFF headers state the file's size: the fraction missing, if it's shorter."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            actual = os.fstat(f.fileno()).st_size
    except OSError:
        return None
    if len(head) < 12:
        return None
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        claimed = int.from_bytes(head[4:8], "little") + 8
    elif head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        claimed = int.from_bytes(head[4:8], "big") + 8
    else:
        return None
    if claimed in (8, 0xFFFFFFFF + 8) or claimed <= actual:   # unset (streamed) or complete
        return None
    return (claimed - actual) / claimed


def _rate(v) -> float | None:
    try:
        n, d = str(v).split("/")
        return float(n) / float(d) if float(d) else None
    except (ValueError, ZeroDivisionError):
        return _num(v)


def _num(v) -> float | None:
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _hms(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _errors(r: subprocess.CompletedProcess) -> Errors:
    lines = [ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()]
    return Errors(lines, getattr(r, "err_lines", 0))


def _decode(path: str, before: list[str], after: list[str], timeout: float) -> tuple[Errors, float | None]:
    """Run ffmpeg to the null muxer; returns (error lines, last timestamp reached in seconds)."""
    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", *before, "-i", path, *after,
           "-f", "null", "-", "-progress", "pipe:1", "-nostats"]
    r = _run(cmd, timeout, progress=True)
    reached = None
    for m in re.finditer(r"out_time_us=(\d+)", r.stdout or ""):
        reached = int(m.group(1)) / 1e6
    errs = _errors(r)
    if r.returncode == -9:
        errs.append("timed out")
    return errs, reached


def _drm(info: dict, ext: str) -> bool:
    return ext in ("m4p",) or any(s.get("codec_tag_string", "").lower() in DRM_TAGS for s in info["streams"])


def _tags(info: dict) -> dict:
    tags = {}
    for src in [info.get("format", {}).get("tags") or {}] + [s.get("tags") or {} for s in info["streams"]]:
        for k, v in src.items():
            tags.setdefault(k.lower(), v)
    return tags


# ── video ──────────────────────────────────────────────────────────────────────
def check_video(path: str, ext: str, full_decode: bool = False, want_previews: bool = True) -> Result:
    r = Result("video", level=STRUCTURE)
    if not FFPROBE or not FFMPEG:
        return r.add("NO_TOOL", "ffmpeg isn't installed, so videos can't be checked.", UNCHECKED)
    info, err = probe(path)
    if not info:
        return _open_failure(r, err, path)
    fmt = info.get("format", {})
    video = [s for s in info["streams"] if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    tags = _tags(info)
    duration = _num(fmt.get("duration")) or (_num(video[0].get("duration")) if video else None)
    r.meta = {
        "duration_s": duration, "width": video[0].get("width") if video else None,
        "height": video[0].get("height") if video else None, "codec": video[0].get("codec_name") if video else None,
        "creation_time": tags.get("creation_time") or tags.get("com.apple.quicktime.creationdate"),
        "make": tags.get("com.apple.quicktime.make") or tags.get("make") or tags.get("com.android.manufacturer"),
        "model": tags.get("com.apple.quicktime.model") or tags.get("model") or tags.get("com.android.model"),
        "live_photo_id": tags.get("com.apple.quicktime.content.identifier"),
    }
    if _drm(info, ext):
        r.meta["drm"] = True
        return r.add("DRM", "Copy-protected (an iTunes purchase): it can be archived, but only Apple's apps can play it.",
                     UNCHECKED)
    if not video:
        r.add("NO_VIDEO", "There's no picture track in this video file.", SUSPECT)
    timeout = max(300.0, (duration or 0) * 3)
    errs, reached = _decode(path, [], ["-map", "0", "-c", "copy"], timeout)
    # AVI headers state the number of frames: a file cut off has fewer.
    claimed = None
    if video and video[0].get("nb_frames") and _rate(video[0].get("avg_frame_rate")):
        claimed = int(video[0]["nb_frames"]) / _rate(video[0]["avg_frame_rate"])
    end = max(duration or 0, claimed or 0) or None
    if end and reached is not None and reached < end - max(2.0, 0.05 * end):
        r.add("TRUNCATED", f"The file ends early: it stops after {_hms(reached)} of {_hms(end)}.", CORRUPT)
    elif any(CUT_OFF.search(e) for e in errs):
        r.add("DAMAGED", f"Damaged: {_clean(errs[0], path)}.", CORRUPT)
    elif errs:
        r.add("READ_PROBLEMS", f"{_count(errs):,} problems while reading the file; parts of it may not play.", SUSPECT)
    full = full_decode or (duration or 0) <= SHORT_VIDEO_S
    r.level = DECODED if full else STRUCTURE
    if video and r.grade != CORRUPT:
        if full:
            segments = [("video", [], ["-map", "0:v:0"])]
        else:
            mid = max(0.0, (duration or 0) / 2 - 5)
            segments = [("first seconds", [], ["-t", "10", "-map", "0:v:0"]),
                        ("middle", ["-ss", f"{mid:.1f}"], ["-t", "10", "-map", "0:v:0"]),
                        ("last seconds", ["-sseof", "-10"], ["-map", "0:v:0"])]
        for name, before, after in segments:
            seg_errs, _ = _decode(path, before, after, timeout if full else 300)
            if _count(seg_errs) >= 10 and full:
                r.add("GLITCHES", f"{_count(seg_errs):,} picture errors while playing it: parts will break up.", CORRUPT)
            elif seg_errs:
                r.add("GLITCHES", f"Picture errors in the {name} ({_count(seg_errs):,} reported).", SUSPECT)
    if not any(x.grade != "healthy" for x in r.reasons):
        r.note("OK", "Read the whole file and decoded every frame; no damage found." if full
               else "Read the whole file and decoded its start, middle and end; no damage found.")
    if want_previews and video:
        at = min(1.0, (duration or 0) * 0.1)
        frame = _run([FFMPEG, "-nostdin", "-v", "error", "-ss", f"{at:.2f}", "-i", path, "-frames:v", "1",
                      "-vf", "scale='min(1600,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "pipe:1"],
                     120, binary=True)
        if frame.returncode == 0 and frame.stdout:
            from PIL import Image
            try:
                r.thumb, r.preview = make_previews(Image.open(io.BytesIO(frame.stdout)))
            except Exception:  # noqa: BLE001
                pass
    return r


# ── audio ──────────────────────────────────────────────────────────────────────
MUSIC_VERSION = 1
SAMPLE_BLOCK = 4096         # the frequency profile and level use every 8th block of this many samples
SAMPLE_EVERY = 8
MAX_BLOCKS = 8192           # blocks measured at most: in a longer recording they're spread further apart
CHUNK_BLOCKS = 256          # blocks worked on at a time


_CHROMAPRINT: bool | None = None


def has_chromaprint() -> bool:
    """Whether this ffmpeg can make Chromaprint fingerprints (Ubuntu's can)."""
    global _CHROMAPRINT
    if _CHROMAPRINT is None:
        r = _run([FFMPEG, "-hide_banner", "-muxers"], 30) if FFMPEG else None
        _CHROMAPRINT = bool(r and r.returncode == 0 and re.search(r"^\s*E\s+chromaprint\b", r.stdout or "", re.M))
    return _CHROMAPRINT


def _sample_every(duration: float | None, sample_rate: int | None) -> int:
    """Use every 8th block, or fewer in a long recording, so about MAX_BLOCKS are sampled at most.
    Anything under about an hour and a half at CD quality is measured exactly as before."""
    if not duration or not sample_rate:
        return SAMPLE_EVERY
    blocks = duration * sample_rate / SAMPLE_BLOCK
    return SAMPLE_EVERY * max(1, -(-int(blocks) // (SAMPLE_EVERY * MAX_BLOCKS)))


def _power(smp_out: str):
    """The average power spectrum of the sampled blocks, worked out a few at a time: the
    memory it needs doesn't grow with the length of the recording. (Mean power, block count.)"""
    import numpy as np

    n = os.path.getsize(smp_out) // (4 * SAMPLE_BLOCK)
    if not n:
        return None, 0
    blocks = np.memmap(smp_out, dtype="<f4", mode="r", shape=(n, SAMPLE_BLOCK))
    stride = -(-n // MAX_BLOCKS)          # when the length wasn't known up front
    window = np.hanning(SAMPLE_BLOCK)
    total, used = np.zeros(SAMPLE_BLOCK // 2 + 1), 0
    try:
        for start in range(0, n, stride * CHUNK_BLOCKS):
            part = np.asarray(blocks[start:start + stride * CHUNK_BLOCKS:stride], dtype=np.float64)
            total += (np.abs(np.fft.rfft(part * window, axis=1)) ** 2).sum(axis=0)
            used += len(part)
    finally:
        del blocks
    return total / used, n


def _decode_and_measure(path: str, lossless: bool, sample_rate: int | None, timeout: float,
                        duration: float | None = None) -> tuple[list[str], float | None, dict | None]:
    """The damage check's full decode, also making the fingerprint, a sparse sample of the
    sound (for the frequency profile and level) and, for lossless files, an MD5 of the
    decoded samples. Returns (error lines, seconds decoded, measurements or None)."""
    import numpy as np
    from archivist.music import fingerprint as fpm

    with tempfile.TemporaryDirectory(prefix="archivist-audio-") as tmp:
        fp_out, smp_out, pcm_out = (os.path.join(tmp, n) for n in ("fp", "smp", "pcm"))
        fingerprint = has_chromaprint()
        sample = (f"aformat=sample_fmts=flt:channel_layouts=mono,asetnsamples=n={SAMPLE_BLOCK}:p=0,"
                  f"aselect='not(mod(n\\,{_sample_every(duration, sample_rate)}))'[smp]")
        graph = (f"[0:a:0]asplit=2[c][s];[c]aformat=sample_fmts=s16:channel_layouts=mono[fp];[s]{sample}"
                 if fingerprint else f"[0:a:0]{sample}")
        cmd = [FFMPEG, "-nostdin", "-hide_banner", "-v", "error", "-i", path, "-filter_complex", graph,
               "-map", "0:a:0", "-f", "null", "-"]
        if fingerprint:
            cmd += ["-map", "[fp]", "-f", "chromaprint", "-algorithm", "1", "-fp_format", "raw", fp_out]
        cmd += ["-map", "[smp]", "-f", "f32le", smp_out]
        if lossless:
            cmd += ["-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "md5", pcm_out]
        cmd += ["-progress", "pipe:1", "-nostats"]
        r = _run(cmd, timeout, progress=True)
        reached = None
        for m in re.finditer(r"out_time_us=(\d+)", r.stdout or ""):
            reached = int(m.group(1)) / 1e6
        errs = _errors(r)
        if r.returncode != 0:
            return errs + (["timed out"] if r.returncode == -9 else []), reached, None
        try:
            items = np.fromfile(fp_out, dtype="<u4") if fingerprint else np.zeros(0, dtype="<u4")
            power, n = _power(smp_out) if sample_rate else (None, 0)
            pcm = open(pcm_out).read().strip().removeprefix("MD5=") if lossless else None
        except (OSError, ValueError):
            return errs, reached, None
    music = {"version": MUSIC_VERSION, "decoded_s": reached, "sample_rate": sample_rate, "pcm_md5": pcm or None,
             "audio_md5": None,
             "fp_items": int(len(items)), "fp": fpm.pack(items) if len(items) else None,
             "level_db": None, "cutoff_hz": None, "profile": None}
    if n and sample_rate:
        freqs = np.fft.rfftfreq(SAMPLE_BLOCK, 1.0 / sample_rate)
        # Below 15 kHz only, so a lossy encoder's cut-off doesn't change the level.
        low = float(power[freqs < 15000].sum())
        music["level_db"] = round(10 * np.log10(low / (SAMPLE_BLOCK * SAMPLE_BLOCK) + 1e-20), 2)
        music["profile"] = fpm.profile(power, sample_rate, SAMPLE_BLOCK)
        music["cutoff_hz"] = fpm.cutoff_hz(music["profile"], sample_rate)
    return errs, reached, music


def _packet_md5(path: str, timeout: float) -> str | None:
    """MD5 of the encoded audio as stored: the same for copies whose tags differ."""
    r = _run([FFMPEG, "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"], timeout)
    out = (r.stdout or "").strip()
    return out.removeprefix("MD5=") if r.returncode == 0 and out.startswith("MD5=") else None


def sound_checksum(path: str, lossless: bool, timeout: float = 600.0) -> str | None:
    """The same checksum of the sound the scan keeps (``audio_md5`` for lossy files, the decoded
    samples' ``pcm_md5`` for lossless ones), for a file the copy job wrote. None if it can't be read."""
    if not FFMPEG:
        return None
    if not lossless:
        return _packet_md5(path, timeout)
    r = _run([FFMPEG, "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "md5", "-"],
             timeout)
    out = (r.stdout or "").strip()
    return out.removeprefix("MD5=") if r.returncode == 0 and out.startswith("MD5=") else None


def check_audio(path: str, ext: str, want_clip: bool = True) -> Result:
    r = Result("audio", level=DECODED)
    if not FFPROBE or not FFMPEG:
        return r.add("NO_TOOL", "ffmpeg isn't installed, so audio files can't be checked.", UNCHECKED)
    info, err = probe(path)
    audio = [s for s in (info or {}).get("streams", []) if s.get("codec_type") == "audio"]
    if not info:
        return _open_failure(r, err, path)
    if not audio:
        return r.add("NO_AUDIO", "There's no sound in this file.", CORRUPT)
    fmt = info.get("format", {})
    a = audio[0]
    duration = _num(fmt.get("duration")) or _num(a.get("duration"))
    tags = _tags(info)
    bits = a.get("bits_per_raw_sample") or a.get("bits_per_sample")
    r.meta = {
        "codec": a.get("codec_name"), "lossless": a.get("codec_name") in LOSSLESS or str(a.get("codec_name", "")).startswith("pcm_"),
        "bitrate": int(_num(fmt.get("bit_rate")) or _num(a.get("bit_rate")) or 0) or None,
        "sample_rate": int(_num(a.get("sample_rate")) or 0) or None, "channels": a.get("channels"),
        "bit_depth": int(bits) if str(bits or "").isdigit() and int(bits) else None, "duration_s": duration,
        "has_art": any((s.get("disposition") or {}).get("attached_pic") for s in info["streams"]),
        "tags": {k: tags[k] for k in ("title", "artist", "album", "album_artist", "track", "disc", "date", "genre",
                                      "compilation") if k in tags},
    }
    r.meta["tags_all"] = {k: str(v).replace("\x00", "")[:300] for k, v in list(tags.items())[:120]}
    if _drm(info, ext):
        r.meta["drm"] = True
        return r.add("DRM", "Copy-protected (an iTunes purchase): it can be archived, but only Apple's apps can play it.",
                     UNCHECKED)
    timeout = max(300.0, (duration or 0) * 2)
    errs, reached, music = _decode_and_measure(path, bool(r.meta["lossless"]), r.meta["sample_rate"], timeout,
                                               duration)
    if music is None or errs:
        # Anything unusual: the damage verdict comes from the plain decode, exactly as before.
        errs, reached = _decode(path, [], ["-map", "0:a:0"], timeout)
    if music is not None:
        if not r.meta["lossless"]:
            music["audio_md5"] = _packet_md5(path, timeout)
        r.meta["music"] = music
    missing = _riff_shortfall(path)
    if missing and missing > 0.001:
        r.add("TRUNCATED", f"Ends early: the last {max(1, round(missing * 100))}% of the recording is missing.", CORRUPT)
    elif duration and reached is not None and reached < duration - max(2.0, 0.03 * duration):
        r.add("TRUNCATED", f"Incomplete: it plays only {_hms(reached)} of {_hms(duration)}.", CORRUPT)
    elif _count(errs) >= 10:
        r.add("DECODE_ERRORS", f"{_count(errs):,} decoding errors: it will skip or crackle.", CORRUPT)
    elif errs:
        r.add("GLITCHES", f"{_count(errs)} small glitch{'es' if _count(errs) > 1 else ''} while decoding (may be audible).", SUSPECT)
    if r.meta["codec"] == "flac" and FLAC:
        t = _run([FLAC, "-t", "-s", "-w", path], max(300.0, (duration or 0)))
        msg = ((t.stderr or "") + (t.stdout or "")).lower()
        if t.returncode != 0 and "md5" in msg and "unset" in msg:
            r.note("FLAC_NO_MD5", "This FLAC file has no built-in checksum, so only the decode was checked.")
        elif t.returncode != 0 and "md5" in msg:
            r.add("CHECKSUM", "The FLAC file's built-in audio checksum doesn't match: the sound is damaged.", CORRUPT)
        elif t.returncode != 0:
            r.add("FLAC_ERROR", "The FLAC file's own integrity check failed: the sound data is damaged.", CORRUPT)
        else:
            r.note("FLAC_MD5", "The FLAC file's built-in audio checksum matches.")
    if not any(x.grade != "healthy" for x in r.reasons):
        r.note("OK", "Every sample decoded; no damage found.")
    if want_clip:
        start = max(0.0, min(30.0, (duration or 0) * 0.3))
        clip = _run([FFMPEG, "-nostdin", "-v", "error", "-ss", f"{start:.1f}", "-t", "30", "-i", path, "-vn", "-ac", "2",
                     "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3", "pipe:1"], 120, binary=True)
        if clip.returncode == 0 and clip.stdout:
            r.clip = clip.stdout
    return r
