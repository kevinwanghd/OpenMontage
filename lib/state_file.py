"""Atomic, cross-process-safe primitives for state files (CARD-T07).

Why this module exists
----------------------

Every ledger in this repository (``generation_jobs.json``, ``ledger.jsonl``,
``reviews.jsonl``, ``decision_log.jsonl``, ``episode_log``'s ``events.jsonl``,
``invalidation.jsonl``, ``events.jsonl``) is a *state file*: a JSON document or
a JSONL stream that a run reads, mutates and rewrites. Until now each writer
guarded itself with a ``threading.Lock``, which serializes threads inside one
process and does nothing at all between two processes. Two agent sessions
writing the same project therefore raced:

- a JSON state file written with ``write_text`` could be observed half-written
  (a truncated JSON document is a corrupt ledger, not a stale one);
- a read-modify-write (append a record, then rewrite the whole document) lost
  whichever record was not in the snapshot the writer started from.

This module provides the three primitives every one of those writers needs, so
the fix is one mechanism applied consistently instead of a per-file invention:

1. **A cross-process lock** (``state_lock``). One lock file per state file
   (``<target>.lock``). It uses ``filelock`` when the package is importable
   (the convention already used by ``lib/asset_cache.py``) and otherwise falls
   back to an OS advisory lock (``fcntl.flock`` on POSIX, ``msvcrt.locking`` on
   Windows). Both are released by the operating system when the owning process
   dies, so a ``kill -9`` cannot leave a lock behind and wedge the next run —
   which matters because the ledger must survive a killed session and be
   replayed without paying twice.
2. **An atomic replace** (``atomic_write_json`` / ``atomic_write_text``). The
   new content is written to a sibling temp file, flushed, ``fsync``-ed and
   then ``os.replace``-d over the target. A reader always sees either the old
   document or the new one, never a partial one, and the temp name is unique
   per writer so two concurrent writers cannot scribble on each other's
   scratch file.
3. **A locked append** (``append_jsonl``). One line, one ``write(2)`` call,
   under the state lock. Record counts survive concurrent writers; a torn tail
   (only possible if the writer is killed mid-write) is skipped by
   ``read_jsonl`` instead of poisoning the whole read.

Conventions
-----------

- **Lock first, then read-modify-write.** A writer that must *derive* state
  from the file (append a sequence number, refuse a duplicate submission)
  holds the lock across the read *and* the write. A writer that only appends
  still takes the lock, so appends from different sessions cannot interleave.
- **The lock is not the single-writer switch.** It makes concurrent access
  *safe*; it does not make concurrent *semantics* correct. State that encodes
  a pipeline's meaning (a checkpoint, an asset manifest) still has one writer
  at a time, taken through :class:`ExclusiveLock` as a writer lease — see
  ``docs/provider-concurrency-runbook.md``.
- **Readers do not need the lock.** Atomic replace means a reader either sees
  the previous document or the next one; it never needs to wait.
"""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Union

try:  # pragma: no cover - import shape depends on the environment
    import filelock  # type: ignore

    _HAVE_FILELOCK = True
except ImportError:  # pragma: no cover
    _HAVE_FILELOCK = False

#: How long a writer waits for a busy state file before giving up.
DEFAULT_LOCK_TIMEOUT = 60.0

#: Short timeout for hot paths that must never stall a run (event emission).
QUICK_LOCK_TIMEOUT = 5.0

PathLike = Union[str, "os.PathLike[str]"]


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


class _OsLock:
    """A cross-process advisory lock backed by OS primitives.

    ``filelock`` is preferred because it is already the convention in this
    repository, but it is an optional dependency: the core install
    (``requirements.txt``) does not pull it in, so the fallback has to be
    correct on its own. Both backends are released by the OS when the owning
    process exits, which is the property that lets a killed session be
    replayed.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._filelock: Any = None
        self._fd: int | None = None

    # -- acquire / release ------------------------------------------------

    def acquire(self, timeout: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if _HAVE_FILELOCK:
            self._filelock = filelock.FileLock(str(self.path), timeout=timeout)
            self._filelock.acquire()
            return
        if os.name == "nt":
            self._acquire_windows(timeout)
        else:
            self._acquire_posix(timeout)

    def release(self) -> None:
        if self._filelock is not None:
            self._filelock.release()
            self._filelock = None
            return
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)

    # -- backends ---------------------------------------------------------

    def _acquire_posix(self, timeout: float) -> None:
        import fcntl

        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o666)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise TimeoutError(
                        f"could not acquire lock {self.path} after {timeout}s"
                    ) from exc
                time.sleep(0.02)
            else:
                self._fd = fd
                return

    def _acquire_windows(self, timeout: float) -> None:
        import msvcrt

        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o666)
        if os.fstat(fd).st_size == 0:
            # msvcrt.locking locks a byte range; the file needs one byte.
            os.write(fd, b"\0")
        deadline = time.monotonic() + timeout
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise TimeoutError(
                        f"could not acquire lock {self.path} after {timeout}s"
                    ) from exc
                time.sleep(0.02)
            else:
                self._fd = fd
                return


class ExclusiveLock:
    """A cross-process lock that is *not* shared with any other holder.

    :func:`state_lock` caches one reentrant lock per path so nested ledger
    writes inside a process cooperate. A writer lease needs the opposite
    property: two competing holders in the same process must exclude each
    other exactly like two processes do, and re-acquiring a lease that this
    object already holds must not silently succeed. Each instance therefore
    owns its own OS lock handle, and :meth:`acquire` refuses to take it twice.

    The lock file behind an ``ExclusiveLock`` must never be replaced: an OS
    lock belongs to the inode it was taken on, so swapping the file (as an
    atomic write does) would let the next holder lock a different inode and
    both would believe they own it. Keep the record in a sibling file.
    """

    def __init__(self, lock_path: PathLike) -> None:
        self.path = Path(lock_path)
        self._handle = _OsLock(self.path)
        self._guard = threading.Lock()
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def acquire(self, timeout: float = DEFAULT_LOCK_TIMEOUT) -> None:
        if self._held:
            raise RuntimeError(f"lock {self.path} is already held by this lease")
        if not self._guard.acquire(timeout=max(timeout, 0.0)):
            raise TimeoutError(f"could not acquire lock {self.path} after {timeout}s")
        try:
            self._handle.acquire(timeout)
        except BaseException:
            self._guard.release()
            raise
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._handle.release()
        finally:
            self._guard.release()

    def close(self) -> None:
        """Release the lock if held and free the handle."""
        self.release()

    def __enter__(self) -> "ExclusiveLock":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


@contextmanager
def exclusive_lock(
    lock_path: PathLike, *, timeout: float = DEFAULT_LOCK_TIMEOUT
) -> Iterator[None]:
    """Hold a non-shared, non-reentrant cross-process lock."""
    handle = ExclusiveLock(lock_path)
    handle.acquire(timeout)
    try:
        yield
    finally:
        handle.release()


class _StateLock:
    """One lock per path, reentrant inside a process.

    Reentrancy matters: a writer may hold the lock of one state file and call
    into a helper that locks another, or lock the same file twice. A plain
    ``O_EXCL`` lock would deadlock in that case; the depth counter keeps the
    cross-process lock held exactly once per process.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._guard = threading.RLock()
        self._local = threading.local()
        self._handle = _OsLock(path)

    def acquire(self, timeout: float) -> None:
        if not self._guard.acquire(timeout=max(timeout, 0.0)):
            raise TimeoutError(f"could not acquire lock {self.path} after {timeout}s")
        try:
            depth = getattr(self._local, "depth", 0)
            if depth == 0:
                self._handle.acquire(timeout)
            self._local.depth = depth + 1
        except BaseException:
            self._guard.release()
            raise

    def release(self) -> None:
        try:
            depth = getattr(self._local, "depth", 0) - 1
            self._local.depth = max(depth, 0)
            if depth <= 0:
                self._handle.release()
        finally:
            self._guard.release()


_LOCKS: dict[str, _StateLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> _StateLock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _StateLock(path)
            _LOCKS[key] = lock
        return lock


def lock_path_for(target: PathLike) -> Path:
    """The lock file that guards ``target``."""
    path = Path(target)
    return path.with_name(path.name + ".lock")


def lock_backend() -> str:
    """Which lock implementation is active: ``filelock`` or ``os_lock``."""
    return "filelock" if _HAVE_FILELOCK else "os_lock"


class LockHandle:
    """A cross-process lock that can be held across several calls.

    ``file_lock`` is the scoped form of the same cached, process-reentrant
    lock. For an exclusive lease -- where two holders in one process must also
    exclude each other -- use :class:`ExclusiveLock`.
    """

    def __init__(self, lock_path: PathLike) -> None:
        self.path = Path(lock_path)
        self._lock = _lock_for(self.path)
        self._held = False

    def acquire(self, timeout: float = DEFAULT_LOCK_TIMEOUT) -> None:
        self._lock.acquire(timeout)
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        self._lock.release()

    def __enter__(self) -> "LockHandle":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


@contextmanager
def file_lock(lock_path: PathLike, *, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Hold an exclusive cross-process lock on ``lock_path``."""
    handle = LockHandle(lock_path)
    handle.acquire(timeout)
    try:
        yield
    finally:
        handle.release()


@contextmanager
def state_lock(target: PathLike, *, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Hold the cross-process lock that guards the state file ``target``.

    Use this around a *read-modify-write*: derive the new content from the
    current content and write it back before releasing the lock. Two sessions
    that both append, or both rewrite, then serialize instead of overwriting
    each other.
    """
    with file_lock(lock_path_for(target), timeout=timeout):
        yield


# ---------------------------------------------------------------------------
# Atomic writes
# ---------------------------------------------------------------------------


def _replace(src: str, dst: Path) -> None:
    """``os.replace`` with a retry for Windows' open-file errors.

    Windows denies a rename over a file another process still holds open (the
    Backlot watcher reads checkpoints continuously, and Python opens files
    without ``FILE_SHARE_DELETE``), and the denial is transient -- retrying
    turns a spurious failure into a successful swap. On POSIX the first
    attempt always succeeds.
    """
    delay = 0.01
    for attempt in range(12):
        try:
            os.replace(src, str(dst))
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def atomic_write_bytes(target: PathLike, data: bytes) -> None:
    """Write ``data`` to ``target`` atomically (temp file + ``os.replace``)."""
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(
    target: PathLike,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: str | None = None,
) -> None:
    """Write ``text`` to ``target`` atomically."""
    if newline is not None:
        text = text.replace("\n", newline)
    atomic_write_bytes(target, text.encode(encoding))


def atomic_write_json(
    target: PathLike,
    payload: Any,
    *,
    indent: int | None = 2,
    ensure_ascii: bool = False,
    sort_keys: bool = False,
) -> None:
    """Serialize ``payload`` as JSON and write it atomically."""
    text = json.dumps(
        payload,
        ensure_ascii=ensure_ascii,
        indent=indent,
        sort_keys=sort_keys,
    )
    atomic_write_text(target, text + "\n")


# ---------------------------------------------------------------------------
# JSONL streams
# ---------------------------------------------------------------------------


def append_jsonl(
    target: PathLike,
    record: Mapping[str, Any],
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    default: Any = None,
) -> None:
    """Append one JSON record as a line, under the state lock.

    The lock is what makes the *count* of records exact: two sessions
    appending at the same time are serialized, so neither line is lost and the
    file never ends up with a half-written record.

    ``default`` is forwarded to ``json.dumps`` for payloads that are not
    natively serialisable (the event stream stores timestamps as strings).
    """
    path = Path(target)
    line = json.dumps(record, ensure_ascii=False, default=default) + "\n"
    data = line.encode("utf-8")
    with state_lock(path, timeout=timeout):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(
                    f"short write to {path}: {written} of {len(data)} bytes"
                )
        finally:
            os.close(fd)


def append_jsonl_many(
    target: PathLike,
    records: Iterable[Mapping[str, Any]],
    *,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
    default: Any = None,
) -> None:
    """Append several records in one locked write.

    Used where rows are logically one unit (a rejection plus its cost row):
    serialise everything first, so a bad record cannot leave half a pair on
    disk, then write the block under the state lock.
    """
    payload = "".join(
        json.dumps(record, ensure_ascii=False, default=default) + "\n"
        for record in records
    )
    if not payload:
        return
    data = payload.encode("utf-8")
    path = Path(target)
    with state_lock(path, timeout=timeout):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
        try:
            written = os.write(fd, data)
            if written != len(data):
                raise OSError(f"short write to {path}: {written} of {len(data)} bytes")
        finally:
            os.close(fd)


def read_jsonl(target: PathLike) -> list[dict[str, Any]]:
    """Read a JSONL stream, skipping malformed lines.

    A line can only be malformed if the writer was killed mid-append; such a
    tail must not make the whole ledger unreadable, so it is skipped instead of
    raising.
    """
    path = Path(target)
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    except OSError:
        return records
    return records
