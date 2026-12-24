"""File analysis and album scans. An analysis runs in the background; until it
is ready these routes answer 202 with its progress, or, with `wait=<seconds>`,
hold the request until it is ready.

/api/progress follows one analysis: a JSON snapshot, or with
`Accept: text/event-stream` a stream of them until the result is ready.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import TYPE_CHECKING

from ... import config, library
from ...analysis import jobs
from ..work import client_gone
from .params import num

if TYPE_CHECKING:
    from ..handler import Handler, Query

MAX_WAIT = 600  # seconds a request may hold for a result
TICK = 0.2  # seconds between progress events


def _failed(h: Handler, full: str) -> bool:
    err = jobs.error_of(full)
    if err is not None:
        h.send(500, {"error": "analysis failed: " + err}, headers={"Cache-Control": "no-store"})
    return err is not None


def _result(h: Handler, q: Query) -> dict | None:
    """The analysis of q["path"], or None after answering 202 (still running)
    or 500 (failed). Starts the analysis when needed; waits up to q["wait"]."""
    full = library.resolve_file(q.get("path"))
    res = jobs.start(full)
    deadline = time.monotonic() + num(q, "wait", 0, 0, MAX_WAIT)
    while res is None and time.monotonic() < deadline:
        key = jobs.key_of(full)
        if jobs.error_of(full) is not None or client_gone(h):
            break
        ev = jobs.RUNNING.get(key)
        if ev is not None:
            ev.wait(min(1.0, max(0.0, deadline - time.monotonic())))
        else:
            time.sleep(0.05)
        res = jobs.cached(full) or (None if key in jobs.RUNNING else jobs.start(full))
    if res is not None:
        return res
    if not _failed(h, full):
        snap = jobs.progress(full) or {"stage": "Queued", "stageKey": "queued", "done": 0.0, "pending": True}
        h.send(202, snap, headers={"Retry-After": "1", "Cache-Control": "no-store"})
    return None


def info(h: Handler, q: Query) -> None:
    """Metadata and the lowpass/codec analysis."""
    res = _result(h, q)
    if res is not None:
        h.send(200, dict(res["meta"], analysis=res["analysis"], path=q.get("path", "")), compress=True)


def stats(h: Handler, q: Query) -> None:
    """Loudness, dynamics, bit usage, per-channel cut-offs."""
    res = _result(h, q)
    if res is not None:
        h.send(200, res["stats"], compress=True)


def analysis(h: Handler, q: Query) -> None:
    """Everything about one file in one document: metadata, the verdict and
    the whole-file statistics (what /api/info and /api/stats return)."""
    res = _result(h, q)
    if res is not None:
        h.send(
            200,
            {
                "path": q.get("path", ""),
                "meta": res["meta"],
                "analysis": res["analysis"],
                "stats": res["stats"],
            },
            compress=True,
        )


def progress(h: Handler, q: Query) -> None:
    """How far the analysis of a file is; starts it when it is not running.
    JSON by default; Server-Sent Events (one `progress` event per change,
    then `done` or `failed`) when the client accepts text/event-stream."""
    full = library.resolve_file(q.get("path"))
    jobs.start(full)
    if "text/event-stream" not in (h.headers.get("Accept") or ""):
        if _failed(h, full):
            return None
        return h.send(
            200, jobs.progress(full) or {"done": 0.0, "pending": True}, headers={"Cache-Control": "no-store"}
        )

    h.start_chunked("text/event-stream", {"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def event(name: str, data: dict) -> None:
        h.write_chunk(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        h.wfile.flush()

    last, quiet_since = None, time.monotonic()
    deadline = time.monotonic() + config.TIMEOUT * 20
    while time.monotonic() < deadline:
        err = jobs.error_of(full)
        if err is not None:
            event("failed", {"error": "analysis failed: " + err})
            break
        if client_gone(h):
            break
        snap = jobs.progress(full)
        if snap is None:  # neither running nor ready: evicted from memory meanwhile
            jobs.start(full)
            snap = jobs.progress(full)
        if snap is not None and not snap.get("pending"):
            event("done", snap)
            break
        if snap is not None:
            # elapsed and eta change every tick; send when the work moved, or every 5 s.
            moved = (snap["done"], snap["stageKey"]) != last
            if moved or time.monotonic() - quiet_since >= 5:
                event("progress", snap)
                last, quiet_since = (snap["done"], snap["stageKey"]), time.monotonic()
        time.sleep(TICK)
    h.end_chunked()
    return None


def scan(h: Handler, q: Query) -> None:
    """Album scan: NDJSON, a {"total": n} line, then one row per track as it
    finishes. With progress=1 the first line also names every track, stored
    results come first, and {"progress": ...} lines follow the work."""
    files = library.audio_files(library.resolve_dir(q.get("path", "")))
    detail = q.get("progress") == "1"
    h.start_chunked("application/x-ndjson", {"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def line(obj: dict) -> None:
        h.write_chunk((json.dumps(obj) + "\n").encode())
        h.wfile.flush()

    todo = [f for f in files if not jobs.stored(f)]
    if detail:
        line({"total": len(files), "names": [os.path.basename(f) for f in files]})
        fresh = set(todo)
        files = [f for f in files if f not in fresh] + todo
    else:
        line({"total": len(files)})
    follow = ScanProgress(todo)
    for f in files:
        row = _follow_row(h, f, (lambda snap: line({"progress": snap})) if detail else None, follow)
        if row is None:
            return  # nobody listens; the track being analysed still finishes
        line(row)
    h.end_chunked()


class ScanProgress:
    """Overall fraction of a scan: the tracks still to analyse, weighted by
    file size, the running one by its own measured progress."""

    def __init__(self, todo: list[str]) -> None:
        self.size = {f: max(1, os.path.getsize(f)) for f in todo}
        self.total = sum(self.size.values())
        self.finished = 0
        self.t0 = time.monotonic()

    def snapshot(self, path: str) -> dict:
        snap = jobs.progress(path) or {"stage": "Queued", "done": 0.0}
        part = self.size.get(path, 0) * snap["done"]
        done = min(1.0, (self.finished + part) / self.total) if self.total else 1.0
        elapsed = time.monotonic() - self.t0
        return {
            "name": os.path.basename(path),
            "stage": snap["stage"],
            "track": snap["done"],
            "done": round(done, 4),
            "elapsed": round(elapsed, 1),
            "eta": round(elapsed / done * (1 - done), 1) if done > 0.02 and elapsed >= 1 else None,
        }

    def finish(self, path: str) -> None:
        self.finished += self.size.get(path, 0)


def _follow_row(h: Handler, path: str, report, follow: ScanProgress) -> dict | None:
    """The scan row of one track, reporting while it is analysed; None when
    the client has gone."""
    out: dict = {}

    def work() -> None:
        try:
            out.update(jobs.scan_row(path))
        except Exception as e:
            out.update(name=os.path.basename(path), error=str(e)[-200:])

    if path not in follow.size:
        work()  # stored: a file read
        return out
    t = threading.Thread(target=work, daemon=True, name="scan")
    t.start()
    while t.is_alive():
        t.join(TICK)
        if client_gone(h):
            h.close_connection = True
            return None
        if report and t.is_alive():
            report(follow.snapshot(path))
    follow.finish(path)
    return out
