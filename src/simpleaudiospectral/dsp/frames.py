"""Frame slicing across chunk boundaries, and frame loudness."""

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from . import core


class Frames:
    """Turns consecutive chunks into every frame x[k*hop : k*hop+n], each
    exactly once and in order, whatever the chunk boundaries. Frames are
    float32 views; the window multiplication makes them float64."""

    def __init__(self, n, hop):
        self.n, self.hop = n, hop
        self.buf = np.zeros(0, np.float32)
        self.k = 0  # global index of the next frame

    def push(self, seg):
        """Returns (k0, frames[m, n]) for the frames completed by seg."""
        self.buf = np.concatenate([self.buf, np.asarray(seg, dtype=np.float32)])
        m = core.n_frames(len(self.buf), self.n, self.hop)
        k0 = self.k
        if not m:
            return k0, np.zeros((0, self.n), np.float32)
        # A view, not a copy: self.buf is replaced below, never written, so the
        # frames stay valid for as long as the caller holds them.
        frames = sliding_window_view(self.buf, self.n)[:: self.hop][:m]
        self.buf = self.buf[m * self.hop :].copy()
        self.k += m
        return k0, frames


class FrameRMS(core.Consumer):
    """rms[k] = sqrt(mean(x[k*hop : k*hop+n]**2)) for every frame, n = 2*hop.

    Consecutive frames share half their samples, so the squares are summed
    once per hop and each frame adds two of those sums. numpy sums a row
    pairwise, splitting it in the middle first, so for a power of two this is
    the same sequence of additions as summing the frame: bit-identical."""

    def __init__(self, n, hop):
        if n != 2 * hop:
            raise ValueError("FrameRMS needs n == 2 * hop")
        self.n, self.hop = n, hop
        self.tail = np.zeros(0)
        self.sums = []

    def feed_squares(self, sq):
        """The chunk as float64 squares."""
        if len(self.tail):  # complete the hop left open by the last chunk
            need = self.hop - len(self.tail)
            self.tail = np.concatenate([self.tail, sq[:need]])
            sq = sq[need:]
            if len(self.tail) < self.hop:
                return
            self.sums.append(self.tail.reshape(1, -1).sum(axis=1))
        m = len(sq) // self.hop
        if m:
            self.sums.append(sq[: m * self.hop].reshape(m, self.hop).sum(axis=1))
        self.tail = sq[m * self.hop :].copy()

    def tasks(self, seg, offset=0):
        return [lambda: self.feed_squares(core.f64(seg) ** 2)]

    def finish(self):
        h = np.concatenate(self.sums) if self.sums else np.zeros(0)
        return np.sqrt((h[:-1] + h[1:]) / self.n) if len(h) > 1 else np.zeros(0)


def loud_mask(rms):
    """Frames louder than the 30th percentile (and -80 dBFS): the analysed set.
    With fewer than 4 such frames, all frames are used."""
    if not len(rms):
        return np.zeros(0, bool)
    m = rms > max(1e-4, float(np.percentile(rms, 30)))
    return m if m.sum() >= 4 else np.ones(len(rms), bool)
