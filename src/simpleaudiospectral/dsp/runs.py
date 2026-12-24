"""Runs of consecutive samples at a level (clipping, flat tops)."""

import numpy as np

from . import core


class RunCounter:
    """Runs of >= 3 consecutive True samples, exact across chunk boundaries.
    Whole-array definition: diff of the boolean mask, runs with length >= 3."""

    def __init__(self, sr):
        self.sr = sr
        self.carry = 0  # length of the run still open at the last chunk end
        self.start = 0
        self.count = 0
        self.times = []

    def feed_mask(self, hot, offset):
        at = np.flatnonzero(hot)  # almost always empty or tiny
        if not len(at):
            self._close_open_run()
            return
        cut = np.flatnonzero(np.diff(at) > 1)
        st, en = at[np.r_[0, cut + 1]], at[np.r_[cut, len(at) - 1]] + 1
        if self.carry and st[0] == 0:
            if en[0] == len(hot):  # the open run covers the whole chunk
                self.carry += len(hot)
                return
            self.carry += int(en[0])
            st, en = st[1:], en[1:]
        self._close_open_run()
        if len(en) and en[-1] == len(hot):
            self.carry, self.start = int(en[-1] - st[-1]), offset + int(st[-1])
            st, en = st[:-1], en[:-1]
        long = en - st >= 3
        self.count += int(long.sum())
        self.times.extend(((offset + st[long]) / self.sr).tolist())

    def _close_open_run(self):
        if self.carry >= 3:
            self.count += 1
            self.times.append(self.start / self.sr)
        self.carry = 0

    def finish(self):
        self._close_open_run()
        return self.count, self.times


class LevelRuns(core.Consumer):
    """Runs of >= 3 consecutive samples with |x| >= level, or == level."""

    def __init__(self, sr, level, exact_equal=False):
        self.rc = RunCounter(sr)
        self.level = np.float32(level)
        self.eq = exact_equal

    def tasks(self, seg, offset=0):
        def work():
            a = np.abs(np.asarray(seg, dtype=np.float32))
            self.rc.feed_mask(a == self.level if self.eq else a >= self.level, offset)

        return [work]

    def finish(self):
        return self.rc.finish()
