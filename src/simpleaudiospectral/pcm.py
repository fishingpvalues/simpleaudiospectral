"""Decoded audio: one decode per file, streamed to disk and memory-mapped.

A three-hour DJ set is 1.9 GB of float32 per channel. Holding that in the
heap OOM-kills a small container; a memmap's page cache is reclaimable, so
memory stays bounded whatever the length of the file.
"""

import collections
import contextlib
import hashlib
import os
import threading
import time

import numpy as np

from . import config, dsp, tools

DISK_RESERVE = 512 * 1024**2  # bytes a decode leaves free on the disk when it can


class Derived:
    """Mix or side of a stereo memmap, computed per slice so the whole track
    is never materialised. Supports what the DSP uses: len, slicing and take."""

    def __init__(self, mm: np.ndarray, kind: str) -> None:
        self.mm, self.kind = mm, kind
        self.shape = (mm.shape[0],)
        self.dtype = np.dtype(np.float32)

    def __len__(self) -> int:
        return self.mm.shape[0]

    def _f(self, a):
        a = np.asarray(a, dtype=np.float32)
        if a.shape[-1] < 2:
            return a[..., 0] if self.kind == "mix" else np.zeros(a.shape[:-1], np.float32)
        if self.kind == "mix":
            return (a[..., 0] + a[..., 1]) * np.float32(0.5)
        return (a[..., 0] - a[..., 1]) * np.float32(0.5)

    def __getitem__(self, key):
        return self._f(self.mm[key])

    def take(self, idx, mode="clip"):
        return self._f(self.mm[np.clip(idx, 0, len(self) - 1)])


def filename(mm: np.memmap) -> str:
    """The file behind a memmap that PcmCache opened (always file-backed)."""
    if mm.filename is None:
        raise RuntimeError("memmap is not file-backed")
    return mm.filename


def read_rows(mm: np.memmap, a: int, b: int) -> np.ndarray:
    """Rows [a, b) of the decoded PCM with a plain buffered read: sequential
    reads of a file larger than the page cache are several times faster than
    faulting a memmap in 4 KB pages."""
    nch = mm.shape[1]
    return np.fromfile(filename(mm), dtype=np.float32, count=(b - a) * nch, offset=a * nch * 4).reshape(
        -1, nch
    )


def _writable_dir() -> str:
    for d in (config.PCM_DIR, os.path.join(config.CACHE, "pcm")):
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except OSError:
            continue
    raise RuntimeError("no writable PCM_DIR")


class PcmCache:
    """Memory maps of decoded files, keyed by path and mtime. Concurrent
    requests for the same file wait for one decode instead of starting their own.

    On disk: <hash>.<rate>.<channels>.f32, its mtime being its last use. A
    decode that an analysis is reading is pinned and never evicted; a view
    needs no pin, because its memory map keeps the data until it is done."""

    def __init__(self) -> None:
        self.maps: collections.OrderedDict = collections.OrderedDict()
        self.lock = threading.RLock()
        self.decoding: dict = {}
        self.progress: dict = {}  # key -> fraction of a running decode
        self.pins: collections.Counter = collections.Counter()  # file -> readers by name
        self.dir: str | None = None

    def get(self, path: str, ch: str, on_progress: tools.OnProgress | None = None):
        """One channel ("left", "right", "mix" or "side") and the sample rate."""
        mm, sr = self.open(path, on_progress)
        if ch == "left":
            return mm[:, 0], sr
        if ch == "right":
            return (mm[:, 1] if mm.shape[1] > 1 else mm[:, 0]), sr
        return Derived(mm, "side" if ch == "side" else "mix"), sr

    @contextlib.contextmanager
    def pinned(self, path: str, on_progress: tools.OnProgress | None = None):
        """open(), with the file guaranteed to stay on disk inside the block:
        the passes and the external tools read it by name."""
        while True:
            mm, sr = self.open(path, on_progress)
            fn = filename(mm)
            with self.lock:
                if os.path.exists(fn):  # not evicted since open() returned
                    self.pins[fn] += 1
                    break
        try:
            yield mm, sr
        finally:
            with self.lock:
                self.pins[fn] -= 1
                if not self.pins[fn]:
                    del self.pins[fn]

    def _mapped(self, key: tuple) -> tuple[np.memmap, int] | None:
        """A map that is still backed by a file on disk (LOCK held)."""
        val = self.maps.get(key)
        if val is None:
            return None
        try:
            os.utime(filename(val[0]))  # last use, for the eviction order
        except OSError:
            del self.maps[key]
            return None
        self.maps.move_to_end(key)
        return val

    def open(self, path: str, on_progress: tools.OnProgress | None = None) -> tuple[np.memmap, int]:
        """The decoded file and its sample rate, decoding it on first use.
        on_progress(f) follows the decode, also when another request started it."""
        key = (path, os.path.getmtime(path))
        with self.lock:
            val = self._mapped(key)
            if val is not None:
                return val
            ev = self.decoding.get(key)
            owner = ev is None
            if owner:
                ev = self.decoding[key] = threading.Event()
                self.progress[key] = 0.0
        if not owner:
            deadline = time.monotonic() + config.TIMEOUT * 10
            while not ev.wait(0.1) and time.monotonic() < deadline:
                if on_progress:
                    on_progress(self.progress.get(key, 0.0))
            with self.lock:
                if key in self.maps:
                    return self.maps[key]
            raise RuntimeError("decode failed")

        def report(f: float) -> None:
            self.progress[key] = f
            if on_progress:
                # The decode serves everyone waiting for it: a request that
                # went away stops following, not decoding.
                with contextlib.suppress(ConnectionError):
                    on_progress(f)

        try:
            val = self._decode(path, key, report)
            with self.lock:
                self.maps[key] = val
                while len(self.maps) > 32:
                    self.maps.popitem(last=False)
            return val
        finally:
            with self.lock:
                self.decoding.pop(key, None)
                self.progress.pop(key, None)
            ev.set()

    def base(self, path: str) -> str:
        """Common start of the names of everything stored about this version
        of `path`. Needs no probe, so a stored analysis is found with one stat."""
        return self._base((path, os.path.getmtime(path)))

    def _base(self, key: tuple) -> str:
        if self.dir is None:
            self.dir = _writable_dir()
            dsp.core.SPILL_DIR = self.dir  # large per-bin matrices spill next to the PCM
        return os.path.join(self.dir, hashlib.sha256(repr(key).encode()).hexdigest()[:32])

    def _decode(self, path: str, key: tuple, report: tools.OnProgress) -> tuple[np.memmap, int]:
        sr, nch, duration = tools.stream_layout(path)
        fn = f"{self._base(key)}.{sr}.{nch}.f32"
        if not os.path.exists(fn):
            self.make_room(int(duration * sr) * nch * 4)
            tmp = f"{fn}.{threading.get_ident()}.tmp"
            try:
                with open(tmp, "wb") as out:
                    r = tools.decode_f32(path, nch, out, duration, report)
                if r.returncode != 0 or os.path.getsize(tmp) == 0:
                    raise RuntimeError("decode failed: " + tools.ffmpeg_error(r.stderr))
                os.replace(tmp, fn)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
        report(1.0)
        os.utime(fn)
        n = os.path.getsize(fn) // (4 * nch)
        return np.memmap(fn, dtype=np.float32, mode="r", shape=(n, nch)), sr

    def make_room(self, incoming: int = 0, max_age: float | None = None) -> None:
        """Delete decodes, least recently used first, until `incoming` more
        bytes fit in PCM_DISK_GB and on the disk; and those unused for max_age."""
        with self.lock:
            if self.dir is None:
                self._base(("", 0.0))
            now = time.time()
            files = []
            for e in os.scandir(self.dir):
                if e.name.endswith(".f32"):
                    st = e.stat()
                    files.append((st.st_mtime, st.st_size, e.path))
            total = incoming + sum(f[1] for f in files)
            v = os.statvfs(str(self.dir))
            short = incoming + DISK_RESERVE - v.f_bavail * v.f_frsize
            for used, size, fn in sorted(files):
                old = max_age is not None and now - used > max_age
                if not old and total <= config.PCM_DISK_BUDGET and short <= 0:
                    break
                if self.pins[fn]:
                    continue
                self._delete(fn)
                total -= size
                short -= size
        if incoming and short > DISK_RESERVE:  # even the reserve would not do
            raise RuntimeError(f"not enough disk space to decode this file: {incoming / 1e9:.1f} GB needed")

    def _delete(self, fn: str) -> None:
        """Remove a decode and forget its map, which would keep the space
        allocated for as long as it is open (LOCK held)."""
        for key in [k for k, (mm, _) in self.maps.items() if filename(mm) == fn]:
            del self.maps[key]
        with contextlib.suppress(FileNotFoundError):
            os.unlink(fn)

    def demote(self, path: str) -> None:
        """Make this decode the first to go: an album scan has read it once
        and nobody has opened the track."""
        with contextlib.suppress(OSError), self.lock:
            base = self.base(path)
            for key, (mm, _) in list(self.maps.items()):
                fn = filename(mm)
                if fn.startswith(base):
                    if not self.pins[fn]:
                        os.utime(fn, (0, time.time() - (config.PCM_MAX_AGE or 86400) * 0.9))
                    del self.maps[key]


PCM = PcmCache()
