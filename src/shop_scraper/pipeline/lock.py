"""Cross-thread and cross-process non-blocking file lock using fcntl.flock."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import threading
from pathlib import Path
from types import TracebackType


class RunLockBusy(RuntimeError):
    """Raised when another thread or process already holds the run lock."""


class RunLock:
    """Non-blocking exclusive flock on ``<data_dir>/run.lock``.

    Each acquisition opens its own file descriptor so ``flock`` enforces mutual
    exclusion both across threads in the same process and across separate OS
    processes. The lock file is intentionally left in place on release to avoid
    unlink-vs-open races.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._guard = threading.Lock()
        self._fd: int | None = None

    def __repr__(self) -> str:
        return f"RunLock(locked={self.locked})"

    __str__ = __repr__

    @property
    def locked(self) -> bool:
        with self._guard:
            return self._fd is not None

    def acquire(self) -> None:
        """Acquire the lock non-blockingly or raise ``RunLockBusy``."""
        with self._guard:
            if self._fd is not None:
                raise RunLockBusy("run lock is already held")
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise RunLockBusy("another run is already in progress") from None
            except OSError as exc:
                os.close(fd)
                if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}:
                    raise RunLockBusy("another run is already in progress") from None
                raise
            self._fd = fd

    def release(self) -> None:
        """Release the lock if currently held."""
        with self._guard:
            fd = self._fd
            self._fd = None
        if fd is None:
            return
        try:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc, tb)
        self.release()
