"""Goniometer density and stereo correlation."""

import math

import numpy as np

from . import core


class Goniometer(core.Consumer):
    """Mid/side density over EVERY sample: np.histogram2d of (-m/lim, s/lim)
    with lim = max(|m|, |s|) over the range (known before this pass), plus the
    exact correlation sum(L*R)/sqrt(sum(L^2)*sum(R^2)), unless the caller has
    those sums already (correlation=False)."""

    PART = 1 << 16

    def __init__(self, size, lim, correlation=True):
        self.size, self.lim, self.correlation = size, lim, correlation
        self.h = np.zeros(size * size, dtype=np.int64)
        self.sums = []
        # np.histogram2d's edges and rule: bin = searchsorted(edges, v, 'right') - 1,
        # the last edge belongs to the last bin, values outside the range are dropped.
        self.edges = np.linspace(-1, 1, size + 1)

    def _bins(self, v):
        """The bin by arithmetic; only values within rounding of an edge are
        looked up in the edges, so the counts are histogram2d's exactly."""
        t = (v + 1) * (self.size / 2)
        i = np.floor(t).astype(np.int64)
        t -= i
        near = np.flatnonzero((t < 1e-9) | (t > 1 - 1e-9))
        if len(near):
            e = v[near]
            j = np.searchsorted(self.edges, e, side="right") - 1
            j[e == self.edges[-1]] = self.size - 1
            i[near] = j
        return i

    def _part(self, L32, R32):
        L, R = core.f64(L32), core.f64(R32)
        ix, iy = self._bins(-((L + R) / 2) / self.lim), self._bins((L - R) / 2 / self.lim)
        ok = (ix >= 0) & (ix < self.size) & (iy >= 0) & (iy < self.size)
        ix *= self.size
        ix += iy
        h = np.bincount(ix if ok.all() else ix[ok], minlength=self.size * self.size)
        if not self.correlation:
            return h, None
        return h, (float((L * L).sum()), float((R * R).sum()), float((L * R).sum()))

    def pair_tasks(self, L32, R32):
        return [
            lambda i=i: self._part(L32[i : i + self.PART], R32[i : i + self.PART])
            for i in range(0, len(L32), self.PART)
        ]

    def commit(self, results):
        for h, s in results:
            self.h += h
            if s:
                self.sums.append(s)

    def feed_pair(self, L32, R32):
        self.commit(core.run_all(self.pair_tasks(L32, R32)))

    def density(self):
        return self.h.reshape(self.size, self.size)

    def finish(self):
        ll, rr, lr = (math.fsum(v) for v in zip(*self.sums, strict=True)) if self.sums else (0.0, 0.0, 0.0)
        den = math.sqrt(ll * rr)
        return self.density(), (lr / den if den > 0 else 1.0)


def goniometer(left, right, a, b, size):
    """Goniometer over [a, b) (two reads: the extreme, then the counts)."""
    lim = 1e-6
    for c in range(a, b, core.CHUNK):
        L = core.f64(left[c : min(b, c + core.CHUNK)])
        R = core.f64(right[c : min(b, c + core.CHUNK)])
        lim = max(lim, float(np.abs((L + R) / 2).max(initial=0)), float(np.abs((L - R) / 2).max(initial=0)))
    g = Goniometer(size, lim)
    for c in range(a, b, core.CHUNK):
        g.feed_pair(
            np.asarray(left[c : min(b, c + core.CHUNK)]), np.asarray(right[c : min(b, c + core.CHUNK)])
        )
    return g.finish()
