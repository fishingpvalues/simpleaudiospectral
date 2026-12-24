"""Exact percentiles of many rows of values, without holding every value."""

import os
import tempfile

import numpy as np

from . import core


class RamBudget:
    """RAM that the per-bin values of one analysis may take together."""

    def __init__(self, limit=None):
        self.left = core.SPILL_RAM_BYTES if limit is None else limit

    def take(self, size):
        if size > self.left:
            return False
        self.left -= size
        return True


def order_statistics(count, q):
    """(i, j, t): the q-th percentile of `count` sorted values v is the point
    t of the way from v[i] to v[j], as numpy's default (linear) method."""
    pos = (count - 1) * (q / 100)
    i = int(np.floor(pos))
    return i, min(i + 1, count - 1), pos - i


def lerp(a, b, t):
    """numpy's interpolation, including which end it starts from."""
    d = b - a
    return b - d * (1 - t) if t >= 0.5 else a + d * t


class RowPercentiles:
    """np.percentile(values, qs, axis=1) for a (rows, total) matrix that
    arrives a few columns at a time, in any order.

    A percentile depends only on the values from its rank upwards. The 90th
    percentile of N values needs the largest N/10: whenever the buffer is full,
    a partition per row drops everything below that rank. The result is exact,
    and the memory is a fraction of the matrix.

    When even that exceeds the RAM budget, all values go to disk as a sequence
    of blocks, each written with one sequential write, and are read back as
    one contiguous slice per block and row range."""

    BLOCK_BYTES = 16 * 1024 * 1024  # one spill block
    SORT_BYTES = 16 * 1024 * 1024  # rows sorted at once by one worker
    MIN_SPARE = 256  # columns between two partitions, at least

    def __init__(self, rows, total, qs, budget=None):
        self.rows, self.total, self.qs = rows, total, qs
        budget = budget or RamBudget()
        self.need = total - order_statistics(total, min(qs))[0] if total else 0
        cap = max(1, min(total, self.need + max(self.MIN_SPARE, self.need // 4)))
        self.fill = 0
        self.dropped = 0  # values per row known to be below every rank asked for
        self.fd = None
        self.blocks: list[tuple[int, int]] = []  # (file offset, columns)
        self.end = 0  # bytes spilled
        if not budget.take(rows * cap * 8):
            self.fd, self.spill = tempfile.mkstemp(prefix="spec-", suffix=".f64", dir=core.SPILL_DIR)
            cap = max(1, min(total, self.BLOCK_BYTES // (rows * 8)))
        self.buf = np.empty((rows, cap))

    @property
    def room(self):
        """Columns that one reserve() can always place."""
        cap = self.buf.shape[1]
        return cap if self.fd is not None or cap >= self.total else cap - self.need

    def reserve(self, count):
        """The first of `count` (at most room) free columns. The caller fills
        buf[:, start : start + count], from any thread, before the next call."""
        if self.fill + count > self.buf.shape[1]:
            if self.fd is not None:
                self._flush()
            else:
                self._drop()
        start = self.fill
        self.fill += count
        return start

    def _row_slices(self, cols):
        step = max(1, self.SORT_BYTES // (max(1, cols) * 8))
        return [slice(r, min(self.rows, r + step)) for r in range(0, self.rows, step)]

    def _drop(self):
        """Keep the `need` largest values of every row."""
        cut = self.fill - self.need

        def work(rows):
            b = self.buf[rows, : self.fill]
            b.partition(cut, axis=1)
            b[:, : self.need] = b[:, cut:].copy()

        core.run_all([lambda r=r: work(r) for r in self._row_slices(self.fill)])
        self.fill = self.need
        self.dropped += cut

    def _flush(self):
        if not self.fill or self.fd is None:
            return
        # A full buffer is written as is; only the last, partial one is copied.
        full = self.fill == self.buf.shape[1]
        view = memoryview(self.buf if full else np.ascontiguousarray(self.buf[:, : self.fill])).cast("B")
        pos = 0
        while pos < len(view):
            pos += os.pwrite(self.fd, view[pos:], self.end + pos)
        self.blocks.append((self.end, self.fill))
        self.end += len(view)
        self.fill = 0

    def _read(self, rows):
        """Those rows of every spilled block, side by side."""
        k = rows.stop - rows.start
        out = np.empty((k, self.total))
        if self.fd is None:
            raise RuntimeError("nothing was spilled")
        col = 0
        for off, w in self.blocks:
            raw = os.pread(self.fd, k * w * 8, off + rows.start * w * 8)
            out[:, col : col + w] = np.frombuffer(raw, dtype=np.float64).reshape(k, w)
            col += w
        return out

    def finish(self, progress=None):
        """(len(qs), rows) percentiles; progress(f) follows the rows done."""
        out = np.full((len(self.qs), self.rows), np.nan)
        try:
            if not self.total:
                return out
            if self.fd is not None:
                self._flush()
                self.buf = np.empty((0, 0))
            ranks = [order_statistics(self.total, q) for q in self.qs]
            kth = sorted({r - self.dropped for i, j, _ in ranks for r in (i, j)})

            def work(rows):
                v = self._read(rows) if self.fd is not None else self.buf[rows, : self.fill]
                v.partition(kth, axis=1)
                for n, (i, j, t) in enumerate(ranks):
                    out[n, rows] = lerp(v[:, i - self.dropped], v[:, j - self.dropped], t)
                return rows.stop

            todo = self._row_slices(self.total if self.fd is not None else self.fill)
            for stop in core.POOL.map(work, todo):
                if progress:
                    progress(stop / self.rows)
            return out
        finally:
            self.close()

    def close(self):
        self.buf = np.empty((0, 0))
        if self.fd is not None:
            os.close(self.fd)
            os.unlink(self.spill)
            self.fd = None
