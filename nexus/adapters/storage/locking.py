"""Exclusive per-workflow locks shared by the storage backends.

The engine loads a workflow, changes it and saves it back. Two of those cycles
must not overlap, whether they run in one event loop, in several threads or in
several processes. Every lock here is polled without blocking the event loop.
"""

from __future__ import annotations

import asyncio
import errno
import os
import threading
import time
from collections.abc import Callable, Hashable
from contextvars import ContextVar
from pathlib import Path

LOCK_TIMEOUT_SECONDS = 30.0


class WorkflowBusyError(TimeoutError):
    """Another worker kept the workflow locked for too long."""


class _Hold:
    __slots__ = ("active", "key")

    def __init__(self, key: Hashable):
        self.key = key
        self.active = True


_holds: ContextVar[tuple[_Hold, ...]] = ContextVar("nexus_workflow_locks", default=())


class ExclusiveLock:
    """Async context manager around a non-blocking ``acquire`` callable.

    ``acquire`` returns a release callable, or None while someone else holds the
    lock. Entering again from code that already runs under the same lock, such as
    an event handler that calls back into the engine, passes straight through.
    """

    def __init__(
        self,
        key: Hashable,
        acquire: Callable[[], Callable[[], None] | None],
        *,
        timeout: float = LOCK_TIMEOUT_SECONDS,
        in_thread: bool = False,
    ):
        self._key = key
        self._acquire = acquire
        self._timeout = timeout
        self._in_thread = in_thread
        self._release: Callable[[], None] | None = None
        self._hold: _Hold | None = None

    async def __aenter__(self) -> ExclusiveLock:
        if any(hold.active and hold.key == self._key for hold in _holds.get()):
            return self
        deadline = time.monotonic() + self._timeout
        delay = 0.005
        while True:
            if self._in_thread:
                # Shielded so that a cancelled waiter still releases what it got.
                attempt = asyncio.ensure_future(asyncio.to_thread(self._acquire))
                try:
                    self._release = await asyncio.shield(attempt)
                except asyncio.CancelledError:
                    attempt.add_done_callback(_release_result)
                    raise
            else:
                self._release = self._acquire()
            if self._release is not None:
                break
            if time.monotonic() >= deadline:
                raise WorkflowBusyError("The workflow is being updated by another worker")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.1)
        self._hold = _Hold(self._key)
        _holds.set((*(hold for hold in _holds.get() if hold.active), self._hold))
        return self

    async def __aexit__(self, *_exc) -> None:
        if self._hold is None:
            return
        # Tasks started under the lock copied this context; they must not keep it.
        self._hold.active = False
        release, self._release, self._hold = self._release, None, None
        release()


def _release_result(attempt: asyncio.Future) -> None:
    if not attempt.cancelled() and attempt.exception() is None and attempt.result() is not None:
        attempt.result()()


_process_locks: dict[Hashable, list] = {}
_process_guard = threading.Lock()


def process_lock(key: Hashable) -> ExclusiveLock:
    """A lock for every thread and event loop of this process."""

    def acquire():
        # Entries exist only while held, so finished workflows leave nothing behind.
        with _process_guard:
            if key in _process_locks:
                return None
            _process_locks[key] = []
        return release

    def release():
        with _process_guard:
            _process_locks.pop(key, None)

    return ExclusiveLock(("process", key), acquire)


_BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}


def _lock_descriptor(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_descriptor(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    os.close(fd)


def file_lock(path: Path) -> ExclusiveLock:
    """A lock for every process that shares *path*. The kernel drops it on a crash.

    The file stays in place: removing it would let a waiter lock an orphan.
    """

    def acquire():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_descriptor(fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno in _BUSY:
                return None
            raise
        return lambda: _unlock_descriptor(fd)

    return ExclusiveLock(("file", str(path)), acquire)
