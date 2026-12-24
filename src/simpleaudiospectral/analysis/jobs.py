"""Running analyses: one per file at a time, a few files at once (slots.py), in
the background, cached in memory and persisted next to the decoded PCM, so a
file is analysed once.
"""

import collections
import contextlib
import ctypes
import json
import os
import sys
import threading
import time

import numpy as np

from .. import config, janitor, tools
from .. import pcm as pcm_cache
from .passes import measure
from .progress import Tracker
from .slots import OPENED, SCANNED, SLOTS

ANALYSES: collections.OrderedDict = collections.OrderedDict()  # (path, mtime) -> result
LOCK = threading.Lock()
RUNNING: dict = {}  # (path, mtime) -> Event, set when that analysis ends
PROGRESS: dict = {}  # (path, mtime) -> progress.Tracker of a running analysis
ERRORS: dict = {}  # (path, mtime) -> (message, when), see error_of()
SCAN_ROWS: dict = {}  # (path, mtime) -> album-scan row
MAX_CACHED = 16
ERROR_TTL = 5.0  # seconds a failure is reported before a request tries again


def key_of(path: str) -> tuple[str, float]:
    return path, os.path.getmtime(path)


def cached(path: str) -> dict | None:
    return ANALYSES.get(key_of(path))


def error_of(path: str) -> str | None:
    """Why the last analysis of `path` failed, for ERROR_TTL seconds: everyone
    following it hears about it, and nobody starts it again meanwhile."""
    key = key_of(path)
    err = ERRORS.get(key)
    if err is None:
        return None
    if time.monotonic() - err[1] > ERROR_TTL:
        ERRORS.pop(key, None)
        return None
    return err[0]


def start(path: str) -> dict | None:
    """The result when it is ready; otherwise start the analysis in the
    background (if it is not running) and return None. progress() says how
    far it is, error_of() whether it failed."""
    key = key_of(path)
    if error_of(path) is not None:
        return None
    with LOCK:
        if key in ANALYSES:
            ANALYSES.move_to_end(key)
            return ANALYSES[key]
        if key in RUNNING or key in PROGRESS:
            return None  # running, or started and about to run
    saved = _load(*janitor.result_paths(path))  # one stat, no probe, no decode
    with LOCK:
        if saved is not None:
            _remember(key, saved)
            return saved
        if key in RUNNING or key in PROGRESS:
            return None
        PROGRESS[key] = Tracker()  # visible before the thread runs: no "queued" gap
    threading.Thread(target=lambda: _run_reporting_errors(path), daemon=True, name="analysis").start()
    return None


def _remember(key: tuple, res: dict) -> None:
    """Keep a result in memory (LOCK held)."""
    ANALYSES[key] = res
    ERRORS.pop(key, None)
    while len(ANALYSES) > MAX_CACHED:
        ANALYSES.popitem(last=False)


def progress(path: str) -> dict | None:
    """The progress document of the analysis of `path`: None when no analysis
    of it is running or ready, {"done": 1, ...} when it is ready."""
    key = key_of(path)
    if key in ANALYSES:
        return {"stage": "Done", "stageKey": "done", "done": 1.0, "eta": 0.0, "pending": False}
    t = PROGRESS.get(key)
    return None if t is None else dict(t.snapshot(), pending=True)


def _run_reporting_errors(path: str) -> None:
    """run() in a background thread; a failure is left in ERRORS."""
    with contextlib.suppress(Exception):  # recorded in ERRORS by run()
        run(path)


def stored(path: str) -> bool:
    """Whether the analysis of `path` is available without running it."""
    return key_of(path) in ANALYSES or os.path.exists(janitor.result_paths(path)[0])


def run(path: str, priority: int = OPENED) -> dict:
    """The analysis of `path`, computing it if needed; concurrent callers for
    the same file wait for one run."""
    key = key_of(path)
    with LOCK:
        if key in ANALYSES:
            ANALYSES.move_to_end(key)
            return ANALYSES[key]
        ev = RUNNING.get(key)
        owner = ev is None
        if owner:
            ev = RUNNING[key] = threading.Event()
    if not owner:
        ev.wait(config.TIMEOUT * 20)
        with LOCK:
            if key in ANALYSES:
                return ANALYSES[key]
        raise RuntimeError(error_of(path) or "analysis failed")
    ok = False
    try:
        res = _load(*janitor.result_paths(path))
        fresh = res is None
        if res is None:
            res = _measure(path, key, priority)
        with LOCK:
            _remember(key, res)  # shown now, written after
        ok = True
        if fresh:
            try:
                _save(res, *janitor.result_paths(path))
            except OSError as e:  # a full disk costs the stored copy, not the result
                sys.stderr.write(f"cannot store the analysis: {e}\n")
        return res
    except Exception as e:
        # Recorded before RUNNING is cleared, so a poller never sees the
        # analysis as neither running, done nor failed.
        ERRORS[key] = (str(e)[-300:], time.monotonic())
        raise
    finally:
        with LOCK:
            RUNNING.pop(key, None)
            t = PROGRESS.pop(key, None)
            if t is not None:
                t.finish(learn=ok)
        ev.set()


def _measure(path: str, key: tuple, priority: int) -> dict:
    with LOCK:
        tracker = PROGRESS.get(key)
        if tracker is None:
            tracker = PROGRESS[key] = Tracker()
    SLOTS.acquire(priority, tracker.waiting)
    try:
        tracker.running()
        meta = tools.ffprobe(path)  # cached: the decode and measure() probe the same file
        tracker.mrows = meta["duration"] * meta["sampleRate"] / 1e6
        with pcm_cache.PCM.pinned(path, lambda f: tracker.update("decode", f)) as (mm, sr):
            tracker.complete("decode")
            return measure(path, mm, sr, tracker.update)
    finally:
        SLOTS.release()
        _release_heap()


def _release_heap() -> None:
    """Hand the freed buffers of an analysis back to the system. glibc keeps
    them for reuse otherwise, a few hundred MB for as long as the app idles."""
    with contextlib.suppress(OSError, AttributeError):  # not glibc: nothing to do
        ctypes.CDLL(None).malloc_trim(0)


def _load(fn: str, npz: str) -> dict | None:
    if not (os.path.exists(fn) and os.path.exists(npz)):
        return None
    try:
        with open(fn) as f:
            res = json.load(f)
        with np.load(npz) as z:
            res["index"] = {k[3:]: (z[k], z["mx_" + k[3:]]) for k in z.files if k.startswith("mn_")}
            res["gonio"] = (z["gonio"], res["goniometerCorrelation"]) if "gonio" in z.files else None
        for f in (fn, npz):
            os.utime(f)  # last use, for the janitor
        return res
    except (OSError, ValueError, KeyError):
        return None


def _save(res: dict, fn: str, npz: str) -> None:
    """JSON for the document, npz for the arrays; each written to a temporary
    name and renamed, so a crash never leaves a half-written result."""
    body = {k: v for k, v in res.items() if k not in ("index", "gonio")}
    body["goniometerCorrelation"] = res["gonio"][1] if res["gonio"] else None
    tmp = fn + ".tmp"
    with open(tmp, "w") as f:
        json.dump(body, f)
    arrays = {f"mn_{k}": v[0] for k, v in res["index"].items()}
    arrays.update({f"mx_{k}": v[1] for k, v in res["index"].items()})
    if res["gonio"]:
        arrays["gonio"] = res["gonio"][0]  # integer counts
    np.savez_compressed(npz[:-4] + ".tmp.npz", **arrays)
    os.replace(npz[:-4] + ".tmp.npz", npz)
    os.replace(tmp, fn)


def scan_row(path: str) -> dict:
    """One album-scan row, from the (cached) analysis."""
    key = key_of(path)
    row = SCAN_ROWS.get(key)
    if row is not None:
        return row
    fresh = not stored(path)
    res = run(path, SCANNED)
    if fresh:
        pcm_cache.PCM.demote(path)
    meta, a, st = res["meta"], res["analysis"] or {}, res["stats"]
    dyn, loud = st["dynamics"] or {}, st["loudness"] or {}
    row = {
        "name": os.path.basename(path),
        "codec": meta["codecName"],
        "sampleRate": meta["sampleRate"],
        "bits": meta["bits"],
        "duration": round(meta["duration"], 2),
        "bitrate": meta["bitrate"],
        "cutoffHz": a.get("cutoffHz"),
        "level": a.get("level"),
        "family": a.get("family"),
        "shelf16k": a.get("shelf16k"),
        "hfSd": a.get("hfSd"),
        "verdict": a.get("verdict"),
        "dr": dyn.get("dr"),
        "clipEvents": dyn.get("clipEvents"),
        "lufs": loud.get("lufs"),
        "truePeakDb": loud.get("truePeakDb"),
    }
    SCAN_ROWS[key] = row
    while len(SCAN_ROWS) > 2000:
        SCAN_ROWS.pop(next(iter(SCAN_ROWS)))
    return row
