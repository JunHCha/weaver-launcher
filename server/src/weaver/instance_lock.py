"""Single-instance file lock for commands that must not run twice per state.

The lock is a non-blocking ``flock`` on a file the kernel releases when the
process dies, so a crash never leaves a stale lock behind.

``server_stopped`` is what offline commands (``sources retry/reprocess
--apply``, ``reextract --apply``, ``wiki-rebind``, ``wiki-migrate --apply``,
``db import-sqlite``) hold
while they change data the server works on: ``weaver.lock`` (an older
release's ``weaver run`` holds it) and the database's worker lock (a running
``weaver worker`` holds it, see ``weaver.jobs.worker.WorkerLock``). Holding
both also keeps a worker from starting meanwhile.

``refuse_legacy_run`` is what ``weaver worker`` checks once at start: while an
older ``weaver run`` is still alive (it holds ``weaver.lock``) both would
process the same Sources, each behind a lock the other cannot see. The worker
only tries the lock and lets it go; it never holds it.
"""

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

#: Exit status of a command refused because another instance holds its lock.
EXIT_ALREADY_RUNNING = 3
#: The file lock of the old resident ``weaver run`` (still detected).
LEGACY_LOCK_NAME = "weaver.lock"


class AlreadyRunning(Exception):
    """Another process holds this state_root's instance lock."""


class WorkerRunning(AlreadyRunning):
    """A ``weaver worker`` holds this database's worker lock."""


@contextmanager
def server_stopped(state_root: Path, database_url: str | None) -> Iterator[None]:
    """Hold ``weaver.lock`` and the worker lock, or raise ``AlreadyRunning``."""
    from weaver.jobs.worker import WorkerAlreadyRunning, WorkerLock

    with InstanceLock(state_root / LEGACY_LOCK_NAME):
        if database_url is None:
            yield
            return
        lock = WorkerLock(database_url)
        try:
            lock.acquire()
        except WorkerAlreadyRunning:
            raise WorkerRunning() from None
        try:
            yield
        finally:
            lock.release()


class LegacyRunActive(AlreadyRunning):
    """``weaver.lock`` is held: an older ``weaver run`` (or an offline command)."""


def refuse_legacy_run(state_root: Path) -> None:
    """Raise ``LegacyRunActive`` while another process holds ``weaver.lock``."""
    try:
        with InstanceLock(state_root / LEGACY_LOCK_NAME):
            pass
    except AlreadyRunning:
        raise LegacyRunActive() from None


class InstanceLock:
    """Non-blocking advisory flock; released by the kernel if the process dies."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> "InstanceLock":
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise AlreadyRunning() from None
        except BaseException:
            os.close(fd)
            raise
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return self

    def __exit__(self, *_: object) -> None:
        if self._fd is not None:
            os.close(self._fd)  # releases the flock
            self._fd = None
