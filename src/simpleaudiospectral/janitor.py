"""Keeps the cache directories within their limits.

Everything here is a cache: deleting any of it costs time, never data. The
decoded audio is also trimmed right before each decode (pcm.make_room); the
janitor handles what no request would: files nobody opens any more, and what a
killed process left behind.
"""

import contextlib
import os
import re
import sys
import threading
import time

from . import config, pcm

INTERVAL = 900
LEFTOVER_AGE = 3600  # a temporary file untouched for this long has no owner

# Stored analyses are named by the revision of the measurements, not by the
# app version: a release that changes no number must not throw them away.
# Raise it whenever a measurement, a verdict or the stored layout changes.
REVISION = "r1"
RESULT = re.compile(r"\.(r\d+)\.(json|npz)$")
# 0.0.10 and 0.0.11 stored the same measurements under their version.
LEGACY = re.compile(r"^([0-9a-f]{32})\.\d+\.\d\.analysis-v0\.0\.1[01]\.(json|npz)$")
LEFTOVER = re.compile(r"(\.tmp|\.tmp\.npz|\.f64)$")


def result_paths(path: str) -> tuple[str, str]:
    """(json, npz) where the analysis of this version of `path` is stored."""
    base = pcm.PCM.base(path)
    return f"{base}.{REVISION}.json", f"{base}.{REVISION}.npz"


def trim(directory: str, limit: int, wanted) -> None:
    """Delete the least recently used files that `wanted` accepts beyond limit bytes."""
    files = []
    for e in os.scandir(directory):
        if wanted(e.name):
            with contextlib.suppress(FileNotFoundError):
                st = e.stat()
                files.append((st.st_mtime, st.st_size, e.path))
    total = sum(f[1] for f in files)
    for _, size, fn in sorted(files):
        if total <= limit:
            break
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fn)
        total -= size


def sweep() -> None:
    pcm.PCM.make_room(max_age=config.PCM_MAX_AGE or None)  # 0: no age limit
    directory = pcm.PCM.dir
    if directory is None:
        return
    now = time.time()
    for e in list(os.scandir(directory)):
        with contextlib.suppress(FileNotFoundError):
            old = LEGACY.match(e.name)
            if old:
                os.replace(e.path, os.path.join(directory, f"{old[1]}.r1.{old[2]}"))
            elif LEFTOVER.search(e.name):
                if now - e.stat().st_mtime > LEFTOVER_AGE:
                    os.unlink(e.path)
            elif ".analysis-" in e.name or ((m := RESULT.search(e.name)) and m[1] != REVISION):
                os.unlink(e.path)  # an older measurement, never read again
    trim(directory, config.RESULTS_BUDGET, RESULT.search)
    if os.path.isdir(config.CACHE):
        trim(config.CACHE, config.IMAGE_BUDGET, lambda n: n.endswith(".png"))


def _loop() -> None:
    while True:
        try:
            sweep()
        except Exception as e:
            sys.stderr.write(f"janitor: {e}\n")
        time.sleep(INTERVAL)


def start() -> None:
    threading.Thread(target=_loop, daemon=True, name="janitor").start()
