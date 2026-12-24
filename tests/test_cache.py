"""The cache directories: limits, eviction order, pins, leftovers, and which
analysis runs when several are asked for."""

import os
import threading
import time

import numpy as np
import pytest

from conftest import ffmpeg
from simpleaudiospectral import config, janitor, pcm
from simpleaudiospectral.analysis import jobs
from simpleaudiospectral.analysis.slots import OPENED, SCANNED, Slots

SIZE = 10 * 48000 * 2 * 4  # bytes of a decoded 10 s track


@pytest.fixture
def tracks(library, monkeypatch):
    monkeypatch.setattr(pcm, "PCM", pcm.PcmCache())
    out = []
    for i in range(4):
        f = str(library / f"t{i}.flac")
        if not os.path.exists(f):
            ffmpeg(
                "-f", "lavfi", "-i", f"anoisesrc=d=10:c=pink:a=0.3:seed={i}", "-ac", "2", "-ar", "48000", f
            )
        out.append(f)
    yield out
    for e in os.scandir(config.PCM_DIR):
        os.unlink(e.path)


def decoded() -> list[str]:
    return sorted(e.path for e in os.scandir(config.PCM_DIR) if e.name.endswith(".f32"))


def file_of(path: str) -> str:
    return pcm.filename(pcm.PCM.open(path)[0])


def test_budget_holds_while_decoding_and_evicts_the_least_recently_used(tracks, monkeypatch):
    monkeypatch.setattr(config, "PCM_DISK_BUDGET", int(2.5 * SIZE))
    a, b = file_of(tracks[0]), file_of(tracks[1])
    os.utime(a, (0, time.time() - 100))
    os.utime(b, (0, time.time() - 50))
    pcm.PCM.open(tracks[0])  # a cached map is a use too
    c = file_of(tracks[2])
    assert decoded() == sorted([a, c])


def test_evicted_decode_is_not_served_from_its_map(tracks):
    """The passes read the file by name: a map whose file is gone is no use."""
    fn = file_of(tracks[0])
    os.unlink(fn)
    mm, _ = pcm.PCM.open(tracks[0])
    assert os.path.exists(fn) and len(pcm.read_rows(mm, 0, 10)) == 10


def test_pinned_decode_survives_eviction(tracks, monkeypatch):
    monkeypatch.setattr(config, "PCM_DISK_BUDGET", 1)
    with pcm.PCM.pinned(tracks[0]) as (mm, _):
        file_of(tracks[1])
        assert pcm.filename(mm) in decoded()
    file_of(tracks[2])
    assert pcm.filename(mm) not in decoded()


def test_eviction_releases_the_disk_space(tracks):
    """An open map would keep the blocks of a deleted file allocated."""
    file_of(tracks[0])
    pcm.PCM.make_room(max_age=-1)
    assert not decoded() and not pcm.PCM.maps


def test_failed_decode_leaves_nothing(tracks, library):
    bad = library / "bad.flac"
    bad.write_bytes(b"nope")
    with pytest.raises(RuntimeError, match="decode failed"):
        pcm.PCM.open(str(bad))
    assert not list(os.scandir(config.PCM_DIR))


def test_full_disk_is_named_before_decoding(tracks, monkeypatch):
    monkeypatch.setattr(pcm, "DISK_RESERVE", 0)
    real = os.statvfs
    monkeypatch.setattr(pcm.os, "statvfs", lambda p: _Full(real(p)))
    with pytest.raises(RuntimeError, match="not enough disk space"):
        pcm.PCM.open(tracks[0])


class _Full:
    def __init__(self, v):
        self.f_frsize, self.f_bavail = v.f_frsize, 0


def test_sweep(tracks, monkeypatch):
    old = file_of(tracks[0])
    new = file_of(tracks[1])
    os.utime(old, (0, time.time() - config.PCM_MAX_AGE - 5))
    d, h = config.PCM_DIR, "0" * 32
    names = {
        "spec-dead.f64": 7200,
        "x.f32.1.tmp": 7200,
        "spec-live.f64": 0,
        f"{h}.44100.2.analysis-v0.0.9.json": 0,
        f"{h}.44100.2.analysis-v0.0.10.json": 0,
        f"{h}.44100.2.analysis-v0.0.10.npz": 0,
        f"{'1' * 32}.r0.json": 0,
        ".totp": 9**9,
    }
    for n, age in names.items():
        with open(os.path.join(d, n), "w") as f:
            f.write("{}")
        os.utime(os.path.join(d, n), (0, time.time() - age))
    janitor.sweep()
    left = {e.name for e in os.scandir(d)}
    assert left == {os.path.basename(new), "spec-live.f64", f"{h}.r1.json", f"{h}.r1.npz", ".totp"}


def test_trim_keeps_the_recently_used(tmp_path):
    for i in range(5):
        (tmp_path / f"{i}.png").write_bytes(b"x" * 10)
        os.utime(tmp_path / f"{i}.png", (0, i))
    (tmp_path / "other").write_bytes(b"x" * 100)
    janitor.trim(str(tmp_path), 25, lambda n: n.endswith(".png"))
    assert sorted(os.listdir(tmp_path)) == ["3.png", "4.png", "other"]


def test_stored_result_needs_no_probe_and_survives_a_release(tracks, monkeypatch):
    first = jobs.run(tracks[0])
    jobs.ANALYSES.clear()
    monkeypatch.setattr(config, "VERSION", "v9.9.9")
    monkeypatch.setattr(jobs.tools, "ffprobe", lambda p: pytest.fail("probed"))
    monkeypatch.setattr(jobs, "measure", lambda *a: pytest.fail("measured again"))
    again = jobs.run(tracks[0])
    assert again["analysis"] == first["analysis"] and again["stats"] == first["stats"]
    np.testing.assert_array_equal(again["gonio"][0], first["gonio"][0])
    for s, (mn, mx) in first["index"].items():
        np.testing.assert_array_equal(again["index"][s][0], mn)
        np.testing.assert_array_equal(again["index"][s][1], mx)


def test_scanned_decode_goes_before_an_opened_one(tracks, monkeypatch):
    opened = file_of(tracks[0])
    jobs.scan_row(tracks[1])
    monkeypatch.setattr(config, "PCM_DISK_BUDGET", int(2.5 * SIZE))
    third = file_of(tracks[2])
    assert decoded() == sorted([opened, third])


def test_slots_limit_and_order(monkeypatch):
    monkeypatch.setattr(config, "MAX_ANALYSES", 1)
    slots, ran, waited = Slots(), [], []
    slots.acquire(OPENED, lambda: waited.append("first"))

    def job(name, priority):
        slots.acquire(priority, lambda: waited.append(name))
        ran.append(name)
        slots.release()

    threads = []
    for name, priority in (("scan", SCANNED), ("older", OPENED), ("newer", OPENED)):
        t = threading.Thread(target=job, args=(name, priority))
        t.start()
        while len(waited) < len(threads) + 1:
            time.sleep(0.005)
        threads.append(t)
    slots.release()
    for t in threads:
        t.join(5)
    assert ran == ["newer", "older", "scan"] and waited == ["scan", "older", "newer"]


def test_unwritable_store_still_gives_the_result(tracks, monkeypatch):
    def full(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jobs, "_save", full)
    assert jobs.run(tracks[3])["analysis"]
    jobs.ANALYSES.clear()


def test_decode_error_is_readable():
    from simpleaudiospectral import tools

    err = (
        b"[flac @ 0x7ba] invalid sync\n[in#0 @ 0x1] [x @ 0x2] Error opening input\n"
        b"out_time_us=0\nprogress=end\n[flac @ 0x7bb] invalid sync\nthird"
    )
    assert tools.ffmpeg_error(err) == "invalid sync; Error opening input"
    assert tools.ffmpeg_error(b"progress=end\n") == "no audio in the file"
