"""Audio fingerprints and the frequency profile of a recording.

Fingerprints are Chromaprint's (the same algorithm AcoustID uses), made by ffmpeg while
the file is decoded for its damage check. They're stored XOR-delta coded and zlib
compressed: consecutive items differ in a few bits, so that roughly halves them.

Two recordings are compared by the fraction of differing bits at their best alignment:
encodings of the same recording differ in a few percent of bits, different recordings
in 35-50%.
"""

from __future__ import annotations

import zlib

import numpy as np

ITEMS_PER_SECOND = 11025 / (4096 / 3)        # Chromaprint's frame step at 11,025 Hz (about 8.07 a second)
BAND_HZ = 250                                # width of one step of the frequency profile


# ── fingerprints ───────────────────────────────────────────────────────────────
def pack(items: np.ndarray) -> bytes:
    a = np.asarray(items, dtype="<u4")
    x = a.copy()
    x[1:] ^= a[:-1]
    return zlib.compress(x.tobytes(), 9)


def unpack(blob: bytes | None) -> np.ndarray:
    if not blob:
        return np.zeros(0, dtype=np.uint32)
    x = np.frombuffer(zlib.decompress(blob), dtype="<u4").astype(np.uint32)
    return np.bitwise_xor.accumulate(x) if len(x) else x


_POP8 = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


def _bit_errors(x: np.ndarray, y: np.ndarray) -> int:
    return int(_POP8[np.bitwise_xor(x, y).view(np.uint8)].sum())


def distance(a: np.ndarray, b: np.ndarray, max_shift_s: float = 12.0, min_overlap_s: float = 10.0
             ) -> tuple[float, float, float]:
    """(fraction of differing bits, shift of b against a in seconds, overlap in seconds) at the
    best alignment. 1.0 when they don't overlap by ``min_overlap_s``."""
    if len(a) == 0 or len(b) == 0:
        return 1.0, 0.0, 0.0
    max_shift = int(round(max_shift_s * ITEMS_PER_SECOND))
    min_overlap = max(8, int(round(min_overlap_s * ITEMS_PER_SECOND)))
    best = (1.0, 0, 0)
    for shift in range(-max_shift, max_shift + 1):
        x = a[max(0, shift):]
        y = b[max(0, -shift):]
        n = min(len(x), len(y))
        if n < min_overlap:
            continue
        ber = _bit_errors(x[:n], y[:n]) / (32.0 * n)
        if ber < best[0]:
            best = (ber, shift, n)
    return best[0], best[1] / ITEMS_PER_SECOND, best[2] / ITEMS_PER_SECOND



def windowed(a: np.ndarray, b: np.ndarray, shift: int, window_s: float = 5.0, search_s: float = 2.0) -> np.ndarray:
    """The bit error rate of each ``window_s`` stretch of ``a`` against ``b``, each at its own
    best alignment within ``search_s`` of ``shift`` (items; a[i] lines up with b[i - shift]).

    A damaged file, or a rip with a skip, loses or repeats a moment and everything after it
    moves: one alignment can't fit the whole song, but each stretch still finds its match."""
    w = max(8, int(round(window_s * ITEMS_PER_SECOND)))
    search = int(round(search_s * ITEMS_PER_SECOND))
    out = []
    for start in range(0, len(a) - w + 1, w):
        x = a[start:start + w]
        best = 1.0
        for d in range(-search, search + 1):
            j = start - shift + d
            if j < 0 or j + w > len(b):
                continue
            ber = _bit_errors(x, b[j:j + w]) / (32.0 * w)
            if ber < best:
                best = ber
        out.append(best)
    return np.array(out)

# ── frequency profile ──────────────────────────────────────────────────────────
def profile(power: np.ndarray, sample_rate: int, block: int) -> bytes:
    """Average power in steps of BAND_HZ, in dB, one signed byte each."""
    freqs = np.fft.rfftfreq(block, 1.0 / sample_rate)
    out = []
    for lo in range(0, int(sample_rate // 2), BAND_HZ):
        m = (freqs >= lo) & (freqs < lo + BAND_HZ)
        v = float(power[m].mean()) if m.any() else 0.0
        out.append(int(np.clip(round(10 * np.log10(v + 1e-20)), -128, 127)))
    return np.array(out, dtype=np.int8).tobytes()


def cutoff_hz(prof: bytes | None, sample_rate: int | None) -> int | None:
    """Where the sound stops abruptly: lossy encoders cut everything above a fixed frequency
    (MP3 at 128 kbit/s near 16 kHz, 320 kbit/s near 20 kHz). None when there's no such cliff
    below the top 5% of the range, which is what a recording that was never lossy looks like."""
    if not prof or not sample_rate:
        return None
    lv = np.frombuffer(prof, dtype=np.int8).astype(float)
    steps = int(round(1000 / BAND_HZ))               # a cliff is a drop of 25 dB within 1 kHz
    mid = lv[int(2000 / BAND_HZ):int(8000 / BAND_HZ)]
    if len(mid) == 0 or len(lv) < steps + 2:
        return None
    floor = float(np.median(mid)) - 60
    top = int(0.95 * len(lv))
    for i in range(min(top, len(lv) - steps - 1), int(8000 / BAND_HZ), -1):
        if lv[i] >= floor and lv[i] - lv[i + 1:i + steps + 1].max() >= 25:
            return (i + 1) * BAND_HZ
    return None
