"""Which analysis runs next."""

import heapq
import itertools
import threading
from collections.abc import Callable

from .. import config

OPENED, SCANNED = 0, 1  # priorities: a track someone opened goes before an album scan


class Slots:
    """At most config.MAX_ANALYSES at once. Each analysis needs a few hundred
    MB and all cores, so clicking through ten files must not start ten. Of the
    waiting ones, the track opened last goes first: that is the one on screen."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.running = 0
        self.waiting: list[tuple[int, int]] = []
        self.order = itertools.count()

    def acquire(self, priority: int, on_wait: Callable[[], None]) -> None:
        with self.cond:
            me = (priority, -next(self.order))
            heapq.heappush(self.waiting, me)
            if not self._mine(me):
                on_wait()
            self.cond.wait_for(lambda: self._mine(me))
            heapq.heappop(self.waiting)
            self.running += 1
            self.cond.notify_all()

    def _mine(self, me: tuple[int, int]) -> bool:
        return self.running < config.MAX_ANALYSES and self.waiting[0] == me

    def release(self) -> None:
        with self.cond:
            self.running -= 1
            self.cond.notify_all()


SLOTS = Slots()
