"""Single-instance file lock for commands that must not run twice per state.

The lock is a non-blocking ``flock`` on a file the kernel releases when the
process dies, so a crash never leaves a stale lock behind.
"""

import fcntl
import os
from pathlib import Path

#: Exit status of a command refused because another instance holds its lock.
EXIT_ALREADY_RUNNING = 3


class AlreadyRunning(Exception):
    """Another process holds this state_root's instance lock."""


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
