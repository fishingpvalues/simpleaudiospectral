"""Exact per-block statistics of a whole track."""

import math

import numpy as np

from . import core
from .runs import RunCounter

CLIP_LEVEL = np.float32(0.99997)


def abs_peak(v):
    return max(float(v.max(initial=0)), -float(v.min(initial=0)))


class Summary:
    """Exact per-block statistics of a whole track.

    For each block size B used by the analysis (3 s for DR, 1 s for the
    correlation series, 0.5 s for the loudest window, 0.4 s for the quiet
    floor), block i is exactly x[i*B : (i+1)*B], full blocks only, as in the
    whole-array definition x[:nb*B].reshape(nb, B). Fed in chunks that are a
    multiple of every block size (Summary.chunk), so no block is ever split.
    Also: exact whole-file totals, peak, identical-channel flag, clip runs,
    and the mid/side extreme the goniometer scale needs.

    Every signal is squared once per chunk. taps (signal -> functions of
    (float32 samples, float64 squares)) let other measurements use the same
    squares; they run in one worker thread per signal, in chunk order.
    """

    SIGNALS = ("left", "right", "mix", "side")

    def __init__(self, sr, n, stereo, taps=None):
        self.sr, self.n, self.stereo = sr, n, stereo
        self.taps = taps or {}
        self.sizes = {"b3": 3 * sr, "b1": sr, "b05": int(0.5 * sr), "b04": int(0.4 * sr)}
        self.chunk = core.chunk_len(math.lcm(*self.sizes.values()))
        nb = {k: n // b for k, b in self.sizes.items()}
        self.ss = {k: {s: np.zeros(nb[k]) for s in self.SIGNALS} for k in self.sizes}
        self.pk = {k: {s: np.zeros(nb[k]) for s in self.SIGNALS} for k in self.sizes}
        self.lr = {k: np.zeros(nb[k]) for k in self.sizes}
        self._tot = {s: [] for s in (*self.SIGNALS, "lr")}
        self.identical = True
        self.peak = 0.0
        self.ms_lim = 1e-6
        self.runs = [RunCounter(sr), RunCounter(sr)]

    @staticmethod
    def signals(L32, R32, stereo):
        """The analysed signals of a chunk, float32, as the viewer derives them.
        A mono file is its own mix, left and right; its side is silent."""
        if not stereo:
            return {"left": L32}
        half = np.float32(0.5)
        return {"left": L32, "right": R32, "mix": (L32 + R32) * half, "side": (L32 - R32) * half}

    def _signal(self, s, v, a):
        """Block sums, block peaks and totals of one signal: (total, peak)."""
        x = core.f64(v)
        sq = np.square(x, out=x if x is not v else None)
        for k, B in self.sizes.items():
            i0, m = a // B, len(v) // B
            if m:
                self.ss[k][s][i0 : i0 + m] = sq[: m * B].reshape(m, B).sum(axis=1)
                blk = v[: m * B].reshape(m, B)
                self.pk[k][s][i0 : i0 + m] = np.maximum(blk.max(axis=1), -blk.min(axis=1))
        for f in self.taps.get(s, ()):
            f(v, sq)
        if s in ("left", "right"):
            hot = v >= CLIP_LEVEL
            hot |= v <= -CLIP_LEVEL
            self.runs[s == "right"].feed_mask(hot, a)
        return float(sq.sum()), abs_peak(v)

    def _products(self, L32, R32, a):
        lr = np.multiply(L32, R32, dtype=np.float64)
        for k, B in self.sizes.items():
            i0, m = a // B, len(L32) // B
            if m:
                self.lr[k][i0 : i0 + m] = lr[: m * B].reshape(m, B).sum(axis=1)
        return float(lr.sum()), bool(np.array_equal(L32, R32)) if self.stereo else True

    @staticmethod
    def _exact_extreme(v32, peak, L32, R32, sign):
        """max |(L + sign*R)/2| in float64. v32 is that value rounded to
        float32, and rounding keeps order, so the largest is among the samples
        whose rounded value is the largest."""
        at = np.flatnonzero(np.abs(v32) == np.float32(peak))
        return float(np.abs((core.f64(L32[at]) + sign * core.f64(R32[at])) / 2).max(initial=0))

    def feed_pair(self, L32, R32, a):
        sig = self.signals(L32, R32, self.stereo)
        names = list(sig)
        *res, (lr, same) = core.run_all(
            [lambda s=s: self._signal(s, sig[s], a) for s in names] + [lambda: self._products(L32, R32, a)]
        )
        for s, (tot, _) in zip(names, res, strict=True):
            self._tot[s].append(tot)
        self._tot["lr"].append(lr)
        peaks = {s: p for s, (_, p) in zip(names, res, strict=True)}
        self.peak = max(self.peak, *(peaks[s] for s in names if s in ("left", "right")))
        self.identical = self.identical and same
        if self.stereo:
            for s, sign in (("mix", 1), ("side", -1)):
                self.ms_lim = max(self.ms_lim, self._exact_extreme(sig[s], peaks[s], L32, R32, sign))
        else:
            self.ms_lim = max(self.ms_lim, self.peak)

    def finish(self):
        if not self.stereo:
            for s in ("right", "mix"):
                self._tot[s] = self._tot["left"]
                for k in self.sizes:
                    self.ss[k][s], self.pk[k][s] = self.ss[k]["left"], self.pk[k]["left"]
        self.total_ss = {s: math.fsum(v) for s, v in self._tot.items() if s != "lr"}
        self.total_lr = math.fsum(self._tot["lr"])
        c0, t0 = self.runs[0].finish()
        c1, t1 = self.runs[1].finish()
        self.clip_runs = c0 + c1
        self.clip_times = sorted(t0 + t1)
        return self

    def correlation(self):
        """Whole-file sum(L*R) / sqrt(sum(L^2) * sum(R^2))."""
        den = math.sqrt(self.total_ss["left"] * self.total_ss["right"])
        return self.total_lr / den if den > 0 else 1.0


def summarize(left, right, sr):
    """Summary of whole arrays (or anything sliceable)."""
    stereo = right is not left
    sm = Summary(sr, len(left), stereo)
    for a in range(0, len(left), sm.chunk):
        L = np.asarray(left[a : a + sm.chunk], dtype=np.float32)
        R = np.asarray(right[a : a + sm.chunk], dtype=np.float32) if stereo else L
        sm.feed_pair(L, R, a)
    return sm.finish()
