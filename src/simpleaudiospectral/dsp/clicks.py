"""Isolated clicks (vinyl and other analogue-chain hints)."""

import numpy as np

from . import core


class IsolatedClicks(core.Consumer):
    """Isolated spikes in the 2nd difference, over the WHOLE file.

    Definition, per consecutive window of window_s seconds (the last one
    shorter): d2 = |diff(w, 2)|; a candidate is d2 > 40 * median(d2); it is
    isolated when it exceeds 4x the max of d2 within +-1.5 ms, excluding
    +-4 samples; candidates closer than 5 ms count once. Returns clicks per
    minute over the whole duration.
    """

    STEP = 1 << 16

    def __init__(self, sr, window_s=60):
        self.sr = sr
        self.win = max(sr, int(window_s * sr))
        self.parts: list[np.ndarray] = []
        self.held = 0
        self.events = 0
        self.total = 0
        self.half, self.excl = max(8, int(sr * 0.0015)), 4
        self.offs = np.r_[np.arange(-self.half, -self.excl), np.arange(self.excl + 1, self.half + 1)]

    def _d2(self, w, out):
        for a in range(0, len(out), self.STEP):
            b = min(len(out), a + self.STEP)
            np.abs(np.diff(core.f64(w[a : b + 2]), 2), out=out[a:b])
        return out

    def _window(self, w):
        if len(w) < 3:
            return 0
        d2 = self._d2(w, np.empty(len(w) - 2))
        mad = np.median(d2, overwrite_input=True) + 1e-12
        self._d2(w, d2)  # the median reordered it; cheaper than holding a copy
        cand = np.flatnonzero(d2 > 40 * mad)
        if not len(cand):
            return 0
        iso = []
        for c0 in range(0, len(cand), 8192):
            c = cand[c0 : c0 + 8192]
            nb = c[:, None] + self.offs[None, :]
            ok = (nb >= 0) & (nb < len(d2))
            around = np.where(ok, d2[np.clip(nb, 0, len(d2) - 1)], 0).max(axis=1)
            iso.append(c[d2[c] > 4 * around])
        iso = np.concatenate(iso)
        return int((np.r_[True, np.diff(iso) > self.sr // 200]).sum()) if len(iso) else 0

    def tasks(self, seg, offset=0):
        seg = np.asarray(seg, dtype=np.float32)
        self.total += len(seg)
        self.parts.append(seg)
        self.held += len(seg)
        if self.held < self.win:
            return []
        buf = np.concatenate(self.parts)
        full = len(buf) // self.win
        rest = buf[full * self.win :].copy()
        self.parts, self.held = [rest], len(rest)
        # One task: a window takes tens of MB, so they run one after another.
        return [lambda: sum(self._window(buf[i * self.win : (i + 1) * self.win]) for i in range(full))]

    def commit(self, results):
        self.events += sum(results)

    def finish(self):
        self.events += self._window(np.concatenate(self.parts)) if self.parts else 0
        self.parts = []
        minutes = self.total / self.sr / 60
        return round(self.events / minutes, 1) if minutes else 0.0
