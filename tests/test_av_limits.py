"""The video and audio checks run inside the worker, so their memory mustn't grow with the
file: a damaged file can make ffmpeg print millions of lines, and an audiobook is many hours
of sound. (Out-of-memory kills on a real drive, December 2026.)"""

import shutil
import subprocess
import sys

import numpy as np
import pytest

from archivist.integrity import av


def test_error_output_is_counted_but_only_partly_kept():
    script = ("import sys\n"
              "for i in range(300000): print(f'error {i}', file=sys.stderr)\n"
              "for i in range(200000): print(f'out_time_us={i}')\n")
    r = av._run([sys.executable, "-c", script], 60, progress=True)
    assert r.returncode == 0
    errs = av._errors(r)
    assert errs.total == 300000
    assert len(errs) == av.ERR_HEAD + av.ERR_TAIL
    assert errs[0] == "error 0" and errs[-1] == "error 299999"
    assert len(r.stdout) <= av.PROGRESS_KEEP and r.stdout.rstrip().endswith("out_time_us=199999")
    errs.append("timed out")
    assert errs.total == 300001 and av._count(errs) == 300001


def test_whole_output_is_kept_when_small_and_a_line_that_never_ends_is_cut():
    r = av._run([sys.executable, "-c", "import sys; sys.stdout.write('{\"a\": 1}'); "
                                       "sys.stderr.write('x' * 100000)"], 60)
    assert r.stdout == '{"a": 1}'
    assert av._errors(r).total >= 1 and max(len(x) for x in av._errors(r)) <= av.LINE_MAX
    binary = av._run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(range(256)) * 4)"], 60,
                     binary=True)
    assert binary.stdout == bytes(range(256)) * 4


def test_a_run_that_takes_too_long_is_stopped():
    r = av._run([sys.executable, "-c", "import time; time.sleep(30)"], 0.5)
    assert r.returncode == -9 and r.stderr == "timed out" and av._errors(r) == ["timed out"]


def test_power_is_worked_out_in_pieces_with_the_same_result(tmp_path, monkeypatch):
    rng = np.random.default_rng(7)
    samples = rng.standard_normal(1000 * av.SAMPLE_BLOCK + 123).astype("<f4")
    path = tmp_path / "smp"
    samples.tofile(path)
    n = len(samples) // av.SAMPLE_BLOCK
    blocks = samples[:n * av.SAMPLE_BLOCK].reshape(n, av.SAMPLE_BLOCK).astype(np.float64)
    before = np.mean(np.abs(np.fft.rfft(blocks * np.hanning(av.SAMPLE_BLOCK), axis=1)) ** 2, axis=0)
    power, count = av._power(str(path))
    assert count == n and np.allclose(power, before, rtol=1e-9)
    # More blocks than the limit (a length that wasn't known up front): every few are used.
    monkeypatch.setattr(av, "MAX_BLOCKS", 100)
    power, count = av._power(str(path))
    strided = np.mean(np.abs(np.fft.rfft(blocks[::10] * np.hanning(av.SAMPLE_BLOCK), axis=1)) ** 2, axis=0)
    assert count == n and np.allclose(power, strided, rtol=1e-9)
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    assert av._power(str(empty)) == (None, 0)


def test_long_recordings_are_sampled_more_sparsely():
    assert av._sample_every(240, 44100) == av.SAMPLE_EVERY            # a song: as before
    assert av._sample_every(3600, 44100) == av.SAMPLE_EVERY           # an hour: as before
    assert av._sample_every(None, 44100) == av.SAMPLE_EVERY
    for hours, rate in ((20, 44100), (30, 48000), (3, 192000)):
        every = av._sample_every(hours * 3600, rate)
        assert every % av.SAMPLE_EVERY == 0
        sampled = hours * 3600 * rate / av.SAMPLE_BLOCK / every
        assert av.MAX_BLOCKS / 2 <= sampled <= av.MAX_BLOCKS, (hours, rate, sampled)


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_a_sparser_sample_measures_the_same_sound(tmp_path, monkeypatch):
    path = tmp_path / "tone.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=40:sample_rate=44100",
                    "-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:a=0.05:r=44100", "-filter_complex", "amix=inputs=2",
                    "-c:a", "flac", str(path)], check=True)
    full = av.check_audio(str(path), "flac", want_clip=False).meta["music"]
    monkeypatch.setattr(av, "MAX_BLOCKS", 4)
    assert av._sample_every(40, 44100) > av.SAMPLE_EVERY
    sparse = av.check_audio(str(path), "flac", want_clip=False).meta["music"]
    assert sparse["fp_items"] == full["fp_items"] and sparse["pcm_md5"] == full["pcm_md5"]
    assert abs(sparse["level_db"] - full["level_db"]) < 1.5
