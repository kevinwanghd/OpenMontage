"""Provider-side concurrency with a single local writer (CARD-T10).

What this module is
-------------------

The throughput model in the PRD puts the concurrency **on the provider side**:
a run may have several pipelines in flight at once, but the machine that
holds the state has exactly one writer. "In flight" means *a provider task is
running or being polled* — not *a thread is running*.

Two mechanisms make that true:

- **The writer lease** (:class:`WriterLease`) is the semantic single-writer
  switch. A session may only mutate local state (checkpoint, manifest,
  artifact placement) while it holds the lease. The lease is cross-process,
  so a human session and a factory session exclude each other, and it is
  released by the operating system if the holder dies.
- **The job ledger** (:mod:`lib.generation_jobs`) is the shared record of
  what was already paid for. Every session writes its intent there *before*
  the paid call, so a duplicate submission is refused and a session that dies
  mid-flight leaves an ``unknown`` job that must be reconciled, never
  resubmitted.

What this module is not
-----------------------

It does not talk to any provider. The caller injects a
:class:`ProviderAdapter` (submit + poll), so provider call semantics --
endpoints, payloads, retries, pricing -- stay exactly where they are. The
pool only decides *who* calls, *when* the local state may change, and *how*
the outcome is recorded.

Determinism contract (CARD-T10 acceptance)
-------------------------------------------

Running the same request list with N sessions and with 1 session must produce
the same *set* of work:

- a deterministic (seed-pinned) request produces the same artifact bytes and
  therefore the same ``sha256`` either way;
- a stochastic request may produce different bytes, but the set of input
  fingerprints and the set of asset keys must be identical -- the sessions
  decide *who asks*, never *what is asked*.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Protocol, Sequence

from lib.generation_jobs import (
    DuplicateSubmission,
    JobLedger,
    UnresolvedUnknown,
    begin_submission,
    request_fingerprint,
)
from lib.state_file import ExclusiveLock, atomic_write_bytes, atomic_write_text, lock_path_for

#: Lease record file name inside the state root. The OS lock lives next to it
#: at ``<name>.lock`` — a lock file must never be atomically replaced, because
#: the lock belongs to the inode it was taken on.
LEASE_FILENAME = ".writer.lease"

#: How long a session waits for the writer lease before giving up.
DEFAULT_LEASE_TIMEOUT = 60.0

#: Provider job states this module produces.
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"
STATUS_REFUSED = "refused"


class ProviderSessionError(RuntimeError):
    """Base error for the session layer."""


class WriterBusy(ProviderSessionError):
    """Another session holds the local writer lease."""


# ---------------------------------------------------------------------------
# The writer lease
# ---------------------------------------------------------------------------


class WriterLease:
    """Exclusive, cross-process lease over the local state root.

    Holding the lease is the permission to mutate local state. It is not a
    safety mechanism for the files themselves -- CARD-T07 already made those
    safe to write concurrently -- it is the mechanism that keeps the *meaning*
    of a state file single-writer: one session decides what the next
    checkpoint says, which manifest row is current, where an artifact lands.

    The lease is advisory and recoverable: it is an OS lock (released when the
    holder dies) plus a small JSON record naming the current holder, so an
    operator can see who is writing. Two holders exclude each other even
    inside one process, and re-acquiring a lease this object already holds is
    an error rather than a silent no-op.
    """

    def __init__(self, root: Path | str, *, name: str = LEASE_FILENAME) -> None:
        self.root = Path(root)
        self.name = name
        self.path = self.root / name
        self.lock_path = lock_path_for(self.path)
        self._handle = ExclusiveLock(self.lock_path)
        self._held = False

    def sibling(self) -> "WriterLease":
        """An independent handle for the same lease, for another session.

        One lease belongs to one writer. A pool with C sessions therefore
        holds C handles over the same state root, so each session queues on the
        others instead of sharing (and double-counting) one object.
        """
        return type(self)(self.root, name=self.name)

    # -- state -----------------------------------------------------------

    @property
    def held(self) -> bool:
        return self._held

    def holder(self) -> Optional[dict[str, Any]]:
        """The recorded holder of the lease, or None when nobody holds it."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) and data else None

    # -- acquire / release -----------------------------------------------

    def acquire(self, *, session_id: str = "", timeout: float = DEFAULT_LEASE_TIMEOUT) -> None:
        """Take the lease. Raises :class:`WriterBusy` when it is held elsewhere.

        ``timeout=0`` fails fast (the caller does not want to wait); the
        default waits for the current holder to finish its critical section.
        """
        if self._held:
            raise ProviderSessionError("this lease is already held")
        try:
            self._handle.acquire(timeout=max(timeout, 0.0))
        except TimeoutError as exc:
            raise WriterBusy(
                f"the local writer lease is held by another session: {self.lock_path}"
            ) from exc
        self._held = True
        self._record(session_id)

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._clear()
        finally:
            self._handle.release()

    def _record(self, session_id: str) -> None:
        payload = {
            "session_id": session_id,
            "pid": os.getpid(),
            "acquired_at": time.time(),
        }
        try:
            atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False))
        except OSError:
            # The lease itself is the OS lock; the holder file is a hint only.
            pass

    def close(self) -> None:
        """Release the lease if this session still holds it."""
        self.release()

    def _clear(self) -> None:
        try:
            atomic_write_text(self.path, "{}")
        except OSError:
            pass

    @contextmanager
    def hold(self, *, session_id: str = "",
             timeout: float = DEFAULT_LEASE_TIMEOUT) -> Iterator[None]:
        """Hold the lease for the duration of the block."""
        self.acquire(session_id=session_id, timeout=timeout)
        try:
            yield
        finally:
            self.release()


# ---------------------------------------------------------------------------
# Requests, outcomes and the provider adapter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProviderRequest:
    """One unit of provider work.

    ``key`` is the *asset key*: what the produced artifact is called. It is
    the stable identity of the work across sessions, and it never depends on
    which session happened to run it.
    """

    key: str
    provider: str
    model: str
    prompt: str
    params: dict[str, Any] = field(default_factory=dict)
    seed: Optional[int] = None
    deterministic: bool = False
    output_path: Optional[Path] = None

    def fingerprint(self) -> str:
        """The input fingerprint used for idempotency."""
        return request_fingerprint(self.provider, self.model, self.prompt, self.params)


@dataclass
class ProviderOutcome:
    """What one request produced (or why it did not)."""

    asset_key: str
    fingerprint: str
    status: str
    job_id: str = ""
    task_id: Optional[str] = None
    artifact_path: Optional[Path] = None
    artifact_sha256: Optional[str] = None
    error: str = ""


class ProviderAdapter(Protocol):
    """What a session needs from a provider.

    ``submit`` performs the paid call and returns the provider's task id.
    ``poll`` reports the task's state; ``("completed", payload)`` means the
    payload bytes are the artifact.
    """

    def submit(self, request: ProviderRequest) -> str:
        ...

    def poll(self, task_id: str) -> tuple[str, bytes]:
        ...


# ---------------------------------------------------------------------------
# The session pool
# ---------------------------------------------------------------------------


class ProviderSessionPool:
    """Run several provider sessions over one request list.

    ``sessions`` is the concurrency limit C. The local writer stays single:
    every local mutation happens while the session holds the lease.
    """

    def __init__(
        self,
        ledger: JobLedger,
        *,
        lease: WriterLease,
        sessions: int = 1,
        poll_interval: float = 0.0,
        max_polls: int = 120,
    ) -> None:
        if sessions < 1:
            raise ValueError("sessions must be >= 1")
        self.ledger = ledger
        self.lease = lease
        self.sessions = sessions
        self.poll_interval = poll_interval
        self.max_polls = max_polls

    # -- public API ------------------------------------------------------

    def run(
        self,
        requests: Sequence[ProviderRequest],
        adapter: ProviderAdapter,
        *,
        session_prefix: str = "session",
    ) -> list[ProviderOutcome]:
        """Run every request; returns one outcome per request, in input order."""
        buckets: list[list[tuple[int, ProviderRequest]]] = [[] for _ in range(self.sessions)]
        for index, request in enumerate(requests):
            buckets[index % self.sessions].append((index, request))

        results: list[Optional[ProviderOutcome]] = [None] * len(requests)
        errors: list[BaseException] = []
        threads: list[threading.Thread] = []

        def worker(session_index: int, bucket: list[tuple[int, ProviderRequest]]) -> None:
            session_id = f"{session_prefix}-{session_index}"
            # Each session drives its own handle on the shared lease: the writer
            # stays single because the handles exclude each other, not because
            # they share one object.
            lease = self.lease.sibling()
            try:
                for index, request in bucket:
                    results[index] = self._run_one(request, adapter, session_id, lease)
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)
            finally:
                lease.close()

        for index, bucket in enumerate(buckets):
            if not bucket:
                continue
            thread = threading.Thread(
                target=worker, args=(index, bucket), name=f"{session_prefix}-{index}"
            )
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]
        return [outcome for outcome in results if outcome is not None]

    # -- one request ------------------------------------------------------

    def _run_one(
        self,
        request: ProviderRequest,
        adapter: ProviderAdapter,
        session_id: str,
        lease: WriterLease,
    ) -> ProviderOutcome:
        fingerprint = request.fingerprint()

        # 1. Record the intent BEFORE the paid call, under the writer lease.
        #    A duplicate or an unresolved ``unknown`` stops here: no provider
        #    call happens, so a replay never pays twice.
        try:
            with lease.hold(session_id=session_id):
                record = begin_submission(
                    self.ledger,
                    provider=request.provider,
                    model=request.model,
                    prompt=request.prompt,
                    params=request.params,
                )
        except UnresolvedUnknown as exc:
            return ProviderOutcome(
                asset_key=request.key,
                fingerprint=fingerprint,
                status=STATUS_UNKNOWN,
                error=str(exc),
            )
        except DuplicateSubmission as exc:
            return ProviderOutcome(
                asset_key=request.key,
                fingerprint=fingerprint,
                status=STATUS_REFUSED,
                error=str(exc),
            )

        job_id = record.job_id

        # 2. The paid call. It touches no local state, so it runs outside the
        #    lease -- that is the whole point of provider-side concurrency.
        try:
            task_id = adapter.submit(request)
        except BaseException as exc:
            # We do not know whether the provider started working: the call
            # may have been paid for before it failed. ``unknown`` is the
            # only honest state, and it blocks a blind resubmission.
            self._mark_unknown(lease, job_id, f"submit failed: {exc}")
            return ProviderOutcome(
                asset_key=request.key,
                fingerprint=fingerprint,
                status=STATUS_UNKNOWN,
                job_id=job_id,
                error=str(exc),
            )

        with lease.hold(session_id=session_id):
            self.ledger.transition(job_id, "submitted", provider_task_id=task_id)

        # 3. Poll the provider. Still no local state is touched.
        payload = b""
        for _ in range(max(1, self.max_polls)):
            try:
                status, payload = adapter.poll(task_id)
            except BaseException as exc:
                self._mark_unknown(lease, job_id, f"poll failed: {exc}")
                return ProviderOutcome(
                    asset_key=request.key,
                    fingerprint=fingerprint,
                    status=STATUS_UNKNOWN,
                    job_id=job_id,
                    task_id=task_id,
                    error=str(exc),
                )
            if status == STATUS_COMPLETED:
                break
            if status == STATUS_FAILED:
                with lease.hold(session_id=session_id):
                    self.ledger.transition(job_id, "failed")
                return ProviderOutcome(
                    asset_key=request.key,
                    fingerprint=fingerprint,
                    status=STATUS_FAILED,
                    job_id=job_id,
                    task_id=task_id,
                    error="provider reported failure",
                )
            if self.poll_interval:
                time.sleep(self.poll_interval)
        else:
            self._mark_unknown(lease, job_id, "provider task did not finish in time")
            return ProviderOutcome(
                asset_key=request.key,
                fingerprint=fingerprint,
                status=STATUS_UNKNOWN,
                job_id=job_id,
                task_id=task_id,
                error="provider task did not finish in time",
            )

        # 4. Land the artifact and close the job -- local mutation, so it
        #    happens under the lease.
        artifact_path: Optional[Path] = None
        digest: Optional[str] = None
        if request.output_path is not None:
            artifact_path = Path(request.output_path)
            digest = hashlib.sha256(payload).hexdigest()
            with lease.hold(session_id=session_id):
                atomic_write_bytes(artifact_path, payload)
                self.ledger.transition(
                    job_id,
                    STATUS_COMPLETED,
                    metadata={"artifact_sha256": digest, "asset_key": request.key},
                )
        else:
            with lease.hold(session_id=session_id):
                self.ledger.transition(
                    job_id,
                    STATUS_COMPLETED,
                    metadata={"asset_key": request.key},
                )

        return ProviderOutcome(
            asset_key=request.key,
            fingerprint=fingerprint,
            status=STATUS_COMPLETED,
            job_id=job_id,
            task_id=task_id,
            artifact_path=artifact_path,
            artifact_sha256=digest,
        )

    def _mark_unknown(self, lease: WriterLease, job_id: str, reason: str) -> None:
        try:
            with lease.hold():
                self.ledger.mark_unknown(job_id, reason)
        except Exception:
            # The job stays in its previous state; the next run still refuses
            # a blind resubmission because the job is not in a settled state.
            pass


def artifact_digests(outcomes: Sequence[ProviderOutcome]) -> dict[str, str]:
    """``asset_key -> sha256`` for the completed outcomes."""
    return {
        outcome.asset_key: outcome.artifact_sha256
        for outcome in outcomes
        if outcome.status == STATUS_COMPLETED and outcome.artifact_sha256
    }


def input_fingerprints(outcomes: Sequence[ProviderOutcome]) -> set[str]:
    """The set of input fingerprints the run asked for."""
    return {outcome.fingerprint for outcome in outcomes}


def asset_keys(outcomes: Sequence[ProviderOutcome]) -> set[str]:
    """The set of asset keys the run produced."""
    return {outcome.asset_key for outcome in outcomes}
