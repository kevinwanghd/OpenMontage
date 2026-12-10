"""Cross-process advisory lock for the repository's local state files.

Several state files in this repository are written by more than one process at
a time (the factory clock, the wake consumer, the agent CLI). Those writers
need a lock that is visible across processes *and* that the operating system
releases when a writer dies — a crashed writer must never leave the state
wedged behind a stale lock file.

This module is standard library only:

* POSIX — ``fcntl.flock`` (``LOCK_EX | LOCK_NB``) on a sidecar lock file;
* Windows — ``msvcrt.locking`` (``LK_NBLCK``) on a sidecar lock file.

Both flavours live on the open file descriptor, so closing the descriptor (or
the process exiting, including ``kill -9``) releases the lock automatically.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_TIMEOUT = 30.0
DEFAULT_POLL_INTERVAL = 0.02


def _try_lock(fd: int) -> None:
    """Take an exclusive lock on ``fd``; raise OSError when it is held."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def state_file_lock(
    lock_path: Path,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> Iterator[None]:
    """Hold an exclusive cross-process lock on ``lock_path`` for the block.

    The lock file is created if missing. Waiting is bounded by ``timeout``;
    a timeout raises :class:`TimeoutError` rather than blocking forever.
    """
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        # Windows' byte-range lock needs a byte to lock; keep the file non-empty.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
            os.fsync(fd)
        deadline = time.monotonic() + timeout
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"could not acquire lock at {lock_path} after {timeout}s"
                    )
                time.sleep(poll_interval)
        try:
            yield
        finally:
            try:
                _release(fd)
            except OSError:
                pass
    finally:
        os.close(fd)
