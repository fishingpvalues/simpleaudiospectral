"""Chunking, the worker pool and memory limits shared by every measurement."""

import math
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np

# Target samples per chunk. Small on purpose: one chunk of float64 (4 MB) stays
# in the CPU cache through every measurement of it, a pass holds a few MB
# instead of hundreds, and progress moves every few seconds of audio.
CHUNK = 1 << 19
BATCH = 1 << 17  # samples of FFT input per worker task (1 MB of float64)


def available_cpus() -> int:
    """CPUs this process may really use: the affinity mask, capped by a cgroup
    v2 CPU quota (docker --cpus). os.cpu_count() reports the host's cores, so
    a container limited to 3 CPUs on a 12-core host would start 8 workers and
    spend the quota on throttled context switches."""
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    try:
        with open("/sys/fs/cgroup/cpu.max") as f:
            quota, period = f.read().split()[:2]
        if quota != "max":
            n = min(n, max(1, math.ceil(int(quota) / int(period))))
    except (OSError, ValueError):
        pass
    return max(1, n)


THREADS = max(1, min(8, available_cpus()))
SPILL_DIR = tempfile.gettempdir()  # the app points this at the PCM volume
SPILL_RAM_BYTES = 256 * 1024 * 1024  # per-bin values one analysis may hold in RAM, all signals together
STFT_GROUP_BYTES = 32 * 1024 * 1024  # full-resolution columns held at once in the viewer
POOL = ThreadPoolExecutor(THREADS, thread_name_prefix="dsp")


def f64(a):
    return np.asarray(a, dtype=np.float64)


def chunk_len(multiple, target=None):
    target = target or CHUNK
    return max(multiple, (target // multiple) * multiple)


def n_frames(length, n, hop):
    """Frames x[k*hop : k*hop + n] for k = 0 .. n_frames-1 (full frames only)."""
    return 0 if length < n else 1 + (length - n) // hop


def feed_all(x, *consumers, chunk=None):
    """Feed x to consumers in consecutive chunks, then finish them."""
    step = chunk or CHUNK
    for a in range(0, len(x), step):
        seg = np.asarray(x[a : a + step], dtype=np.float32)
        for c in consumers:
            c.feed(seg, a)
    return [c.finish() for c in consumers]


def spec_power(frames, win):
    s = np.fft.rfft(frames * win, axis=1)
    return s.real**2 + s.imag**2


def batches(count, n):
    """Slices of `count` frames of n samples, about BATCH samples each."""
    per = max(1, BATCH // n)
    return [slice(i, min(count, i + per)) for i in range(0, count, per)]


def run_all(tasks):
    """Every task on the worker pool; results in order. Not from a pool thread."""
    return [f.result() for f in [POOL.submit(t) for t in tasks]]


class Consumer:
    """A measurement fed consecutive chunks. tasks() returns the work of one
    chunk as independent callables and commit() takes their results in order,
    so a pass can put the work of all its measurements on the pool at once."""

    def tasks(self, seg, offset=0):
        raise NotImplementedError

    def commit(self, results):
        pass

    def feed(self, seg, offset=0):
        self.commit(run_all(self.tasks(seg, offset)))
