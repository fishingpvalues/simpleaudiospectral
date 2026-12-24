"""Progress of the views being computed, and noticing that nobody waits.

A view request may take a while: the decoded audio may have been evicted, or
the view spans hours. The browser names such a request (X-View-Id header) and asks
/api/view-progress for the fraction done, counted from the work itself."""

from __future__ import annotations

import re
import select
import socket
import threading
import time
from typing import TYPE_CHECKING

from .. import config

if TYPE_CHECKING:
    from collections.abc import Callable

    from .handler import Handler

RUNNING: dict[str, dict] = {}  # rid -> {"stage", "done"}
LOCK = threading.Lock()
RID = re.compile(r"[\w-]{1,64}")
CHECK = 0.1  # seconds between looks at the connection


class ClientGone(ConnectionError):
    """The client closed the connection before its response was ready."""


def client_gone(h: Handler) -> bool:
    """The client closed its side. Reads nothing: a pipelined request stays."""
    try:
        if not select.select([h.connection], [], [], 0)[0]:
            return False
        return h.connection.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class View:
    """One view request. stage(name) gives a progress callback that also stops
    the work (ClientGone) once the browser has moved on to another view."""

    def __init__(self, h: Handler) -> None:
        self.h = h
        rid = h.headers.get("X-View-Id", "")
        self.rid = rid if RID.fullmatch(rid) else None
        self.checked = 0.0

    def __enter__(self) -> View:
        self._report("Waiting", 0.0)
        while not config.JOBS.acquire(timeout=CHECK):
            try:
                self.check()
            except ClientGone:
                self._forget()
                raise
        return self

    def __exit__(self, *exc) -> None:
        config.JOBS.release()
        self._forget()

    def _forget(self) -> None:
        if self.rid:
            with LOCK:
                RUNNING.pop(self.rid, None)

    def _report(self, stage: str, done: float) -> None:
        if self.rid:
            with LOCK:
                RUNNING[self.rid] = {"stage": stage, "done": round(done, 4)}

    def check(self) -> None:
        now = time.monotonic()
        if now - self.checked >= CHECK:
            self.checked = now
            if client_gone(self.h):
                self.h.close_connection = True
                raise ClientGone

    def stage(self, name: str) -> Callable[[float], None]:
        def progress(done: float) -> None:
            self._report(name, done)
            self.check()

        return progress


def progress(rid: str) -> dict | None:
    with LOCK:
        return RUNNING.get(rid)
