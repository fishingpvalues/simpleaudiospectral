"""Per-bin spectrum statistics over every loud frame."""

import numpy as np

from . import core
from .frames import Frames
from .quantiles import RamBudget, RowPercentiles


class _Loud:
    """Where the dB spectra of one signal's loud frames go."""

    def __init__(self, nb, keep, qs, budget):
        self.keep = keep
        self.used = int(keep.sum())
        self.store = RowPercentiles(nb, self.used, qs, budget)


class _Spectra(core.Consumer):
    """dB spectra of the loud frames of one or more signals, into percentiles.

    db = 10*log10(|rfft(frame * hann(n))|^2 / (sum(hann)/2)^2 + 1e-30)."""

    def __init__(self, n):
        self.n = n
        self.win = np.hanning(n)
        self.norm = (self.win.sum() / 2) ** 2
        self.sigs: dict[str, _Loud] = {}

    def _powers(self, frames, k):
        """signal -> |rfft|^2 of frames[k], for every signal in sigs."""
        raise NotImplementedError

    def _place(self, k0, count, powers):
        """Tasks that transform frames k0 .. k0+count-1 and store the loud ones."""
        room = min(s.store.room for s in self.sigs.values())
        for lo in range(0, max(0, count - room), room):  # more than fits at once
            core.run_all(self._round(k0, lo, lo + room, powers))
        done = max(0, -(-(count - room) // room)) * room
        return self._round(k0, done, count, powers)

    def _round(self, k0, lo, hi, powers):
        plan = {}  # signal -> (loud?, column of each frame in its buffer)
        for name, s in self.sigs.items():
            keep = s.keep[k0 + lo : k0 + hi]
            start = s.store.reserve(int(keep.sum()))
            plan[name] = keep, start + np.cumsum(keep) - 1
        wanted = np.flatnonzero(np.any([keep for keep, _ in plan.values()], axis=0))

        def work(part):
            rows = wanted[part]
            for name, p in powers(lo + rows).items():
                keep, col = plan[name]
                sel = keep[rows]
                if sel.any():
                    c = col[rows[sel]]  # consecutive: the loud frames in order
                    db = 10 * np.log10(p[sel] / self.norm + 1e-30)
                    self.sigs[name].store.buf[:, c[0] : c[-1] + 1] = db.T

        return [lambda b=b: work(b) for b in core.batches(len(wanted), self.n)]

    def close(self):
        """Drop buffers and spill files (after a failure; finish() does it too)."""
        for s in self.sigs.values():
            s.store.close()


class SpectrumPercentiles(_Spectra):
    """Per-bin percentiles of the dB spectrum over every loud frame.

    Whole-array definition: frames = all x[k*hop : k*hop+n]; keep = loud_mask;
    np.percentile(db[keep], qs, axis=0) with db as in _Spectra."""

    def __init__(self, n, hop, keep, qs=(50, 90)):
        super().__init__(n)
        self.fr = Frames(n, hop)
        self.sigs = {"x": _Loud(n // 2 + 1, keep, qs, RamBudget())}

    def tasks(self, seg, offset=0):
        k0, frames = self.fr.push(seg)
        if not len(frames):
            return []
        return self._place(k0, len(frames), lambda k: {"x": core.spec_power(frames[k], self.win)})

    def finish(self, progress=None):
        """Per-bin percentiles and the number of frames used. progress(f) is
        called with the fraction of bins done."""
        s = self.sigs["x"]
        return s.store.finish(progress), s.used


class StereoPercentiles(_Spectra):
    """SpectrumPercentiles of up to four signals of a stereo file.

    The Fourier transform is linear: with the spectra A of the left and B of
    the right frame, the spectrum of (left + right)/2 is (A + B)/2 and that of
    (left - right)/2 is (A - B)/2, so four signals cost two transforms.

    keeps: signal -> loud mask, for the signals wanted; qs: signal -> percentiles."""

    def __init__(self, n, hop, keeps, qs):
        super().__init__(n)
        self.left, self.right = Frames(n, hop), Frames(n, hop)
        budget = RamBudget()
        # High percentiles need the least memory: place those first.
        for s in sorted(keeps, key=lambda s: -min(qs[s])):
            self.sigs[s] = _Loud(n // 2 + 1, keeps[s], qs[s], budget)

    def pair_tasks(self, L32, R32):
        k0, fl = self.left.push(L32)
        _, fr = self.right.push(R32)
        if not len(fl):
            return []

        def powers(k):
            a = np.fft.rfft(fl[k] * self.win, axis=1)
            b = np.fft.rfft(fr[k] * self.win, axis=1)
            out = {}
            for s in self.sigs:
                z = {"left": a, "right": b}.get(s)
                if z is None:
                    z = (a + b) / 2 if s == "mix" else (a - b) / 2
                out[s] = z.real**2 + z.imag**2
            return out

        return self._place(k0, len(fl), powers)

    def finish(self, progress=None):
        """signal -> (percentiles, frames used)."""
        out = {}
        for i, (name, s) in enumerate(self.sigs.items()):
            step = (lambda f, i=i: progress((i + f) / len(self.sigs))) if progress else None
            out[name] = (s.store.finish(step), s.used)
        return out


class BandRatioStd(core.Consumer):
    """Standard deviation over every loud frame of
    r = 10*log10(sum P[hi_band] / (sum P[lo_band] + 1e-30) + 1e-12),
    P = |rfft(frame * hann(n))|^2. Whole-array: np.std(r[keep])."""

    def __init__(self, sr, n, hop, keep, lo_band, hi_band):
        self.n = n
        self.fr = Frames(n, hop)
        self.keep = keep
        f = np.fft.rfftfreq(n, 1 / sr)
        self.hi = (f > hi_band[0]) & (f < hi_band[1])
        self.lo = (f > lo_band[0]) & (f < lo_band[1])
        self.win = np.hanning(n)
        self.r = []

    def tasks(self, seg, offset=0):
        k0, frames = self.fr.push(seg)
        loud = np.flatnonzero(self.keep[k0 : k0 + len(frames)])

        def ratio(part):
            p = core.spec_power(frames[loud[part]], self.win)
            return 10 * np.log10(p[:, self.hi].sum(1) / (p[:, self.lo].sum(1) + 1e-30) + 1e-12)

        return [lambda b=b: ratio(b) for b in core.batches(len(loud), self.n)]

    def commit(self, results):
        self.r.extend(results)

    def finish(self):
        return float(np.concatenate(self.r).std()) if self.r else None


class WelchMean(core.Consumer):
    """Mean over every frame of |rfft(frame * hann(n))|^2."""

    def __init__(self, n, hop):
        self.n = n
        self.fr = Frames(n, hop)
        self.win = np.hanning(n)
        self.acc = np.zeros(n // 2 + 1)
        self.count = 0

    def tasks(self, seg, offset=0):
        _, frames = self.fr.push(seg)
        self.count += len(frames)
        return [
            lambda b=b: core.spec_power(frames[b], self.win).sum(axis=0)
            for b in core.batches(len(frames), self.n)
        ]

    def commit(self, results):
        for p in results:
            self.acc += p

    def finish(self):
        return self.acc / self.count if self.count else None
