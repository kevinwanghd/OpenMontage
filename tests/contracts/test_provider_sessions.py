"""CARD-T10 — provider-side concurrency keeps one local writer.

The card's acceptance criteria, expressed as tests:

- deterministic / seed-pinned requests produce the same artifact hash with
  N=4 sessions and with N=1;
- stochastic requests produce the same *set* of input fingerprints and asset
  keys with N=4 and with N=1 (the bytes may differ -- that is the point);
- the local writer stays single: two sessions never hold the writer lease at
  the same time;
- a session that dies mid-flight leaves an ``unknown`` job, and the next run
  refuses to pay for the same request again.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import pytest

from lib.generation_jobs import JobLedger
from lib.provider_sessions import (
    DEFAULT_LEASE_TIMEOUT,
    STATUS_COMPLETED,
    STATUS_REFUSED,
    STATUS_UNKNOWN,
    ProviderOutcome,
    ProviderRequest,
    ProviderSessionPool,
    WriterBusy,
    WriterLease,
    artifact_digests,
    asset_keys,
    input_fingerprints,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class RecordingAdapter:
    """A fake provider: no network, deterministic when the request is pinned."""

    def __init__(self, *, stochastic: bool = False, fail_submit: bool = False,
                 pending_polls: int = 0) -> None:
        self.stochastic = stochastic
        self.fail_submit = fail_submit
        self.pending_polls = pending_polls
        self.submitted: list[str] = []
        self._lock = threading.Lock()
        self._counter = 0

    def submit(self, request: ProviderRequest) -> str:
        with self._lock:
            self._counter += 1
            index = self._counter
        if self.fail_submit:
            raise TimeoutError("provider timed out")
        with self._lock:
            self.submitted.append(request.key)
        return f"task-{request.key}-{index}"

    def poll(self, task_id: str) -> tuple[str, bytes]:
        if self.pending_polls > 0:
            self.pending_polls -= 1
            return "pending", b""
        payload = task_id.encode("utf-8")
        if self.stochastic:
            payload = f"{task_id}-{hashlib.sha256(payload).hexdigest()}".encode("utf-8")
        return STATUS_COMPLETED, payload


class SeededAdapter(RecordingAdapter):
    """A provider whose bytes depend only on the pinned seed.

    The task id still carries the submission index (jobs are distinct), but the
    payload is derived from the seed the request pinned -- that is what makes
    the provider deterministic, and it is the property the card tests: the pool
    may change *who* asks and *when*, never what a pinned request returns.
    """

    def __init__(self) -> None:
        super().__init__()
        self._seeds: dict[str, Optional[int]] = {}

    def submit(self, request: ProviderRequest) -> str:
        task_id = super().submit(request)
        with self._lock:
            self._seeds[task_id] = request.seed
        return task_id

    def poll(self, task_id: str) -> tuple[str, bytes]:
        if self.pending_polls > 0:
            self.pending_polls -= 1
            return "pending", b""
        with self._lock:
            seed = self._seeds[task_id]
        return STATUS_COMPLETED, f"seeded-{seed}".encode("utf-8")


def _requests(count: int, *, output_dir: Path | None = None, seed: bool = True) -> list[ProviderRequest]:
    requests = []
    for index in range(count):
        requests.append(ProviderRequest(
            key=f"asset-{index:02d}",
            provider="fake-provider",
            model="v1",
            prompt=f"scene {index}",
            params={"duration": 5},
            seed=index if seed else None,
            deterministic=seed,
            output_path=(output_dir / f"asset-{index:02d}.bin") if output_dir else None,
        ))
    return requests


def _pool(tmp_path: Path, sessions: int, name: str = "run") -> tuple[ProviderSessionPool, WriterLease]:
    ledger = JobLedger(tmp_path / name / "artifacts" / "generation_jobs.json")
    lease = WriterLease(tmp_path / name)
    return ProviderSessionPool(ledger, lease=lease, sessions=sessions), lease


class TestWriterLease:
    def test_a_second_holder_is_refused(self, tmp_path):
        lease = WriterLease(tmp_path)
        lease.acquire(session_id="a")
        try:
            other = WriterLease(tmp_path)
            with pytest.raises(WriterBusy):
                other.acquire(session_id="b", timeout=0)
        finally:
            lease.release()

    def test_the_lease_can_be_taken_again_after_release(self, tmp_path):
        lease = WriterLease(tmp_path)
        lease.acquire(session_id="a")
        lease.release()
        other = WriterLease(tmp_path)
        other.acquire(session_id="b")
        other.release()

    def test_the_holder_is_recorded_for_operators(self, tmp_path):
        lease = WriterLease(tmp_path)
        lease.acquire(session_id="session-7")
        try:
            holder = lease.holder()
            assert holder is not None
            assert holder["session_id"] == "session-7"
        finally:
            lease.release()

    def test_the_record_is_not_the_lock(self, tmp_path):
        """Replacing the holder record must not move the lock out from under us.

        An OS lock belongs to the file it was taken on. If the holder record and
        the lock were the same path, the atomic write of the record would swap
        the inode and a second process would lock a different file -- both
        writers would believe they held the lease.
        """
        lease = WriterLease(tmp_path)
        assert lease.lock_path != lease.path
        lease.acquire(session_id="a")
        try:
            record_before = lease.path.stat().st_mtime_ns
            other = WriterLease(tmp_path)
            with pytest.raises(WriterBusy):
                other.acquire(session_id="b", timeout=0)
            assert lease.path.stat().st_mtime_ns == record_before
        finally:
            lease.release()

    def test_a_second_process_cannot_take_a_held_lease(self, tmp_path):
        """Cross-process exclusion -- two agent sessions, one local writer."""
        lease = WriterLease(tmp_path)
        lease.acquire(session_id="local")
        try:
            proc = _run_holding_lease(tmp_path, timeout=0.3)
            try:
                assert proc.stdout.readline().strip() == b"busy"
                second = WriterLease(tmp_path)
                with pytest.raises(WriterBusy):
                    second.acquire(session_id="other", timeout=0.5)
            finally:
                proc.kill()
                proc.communicate(timeout=30)
        finally:
            lease.release()

    def test_a_killed_holder_leaves_the_lease_takeable(self, tmp_path):
        """kill -9 must not wedge the next session (the replay criterion)."""
        proc = _run_holding_lease(tmp_path)
        try:
            assert proc.stdout.readline().strip() == b"held"
            proc.kill()
            proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.kill()
                proc.communicate(timeout=30)
        lease = WriterLease(tmp_path)
        lease.acquire(session_id="after-crash", timeout=5.0)
        lease.release()


class ParallelSubmitAdapter(RecordingAdapter):
    """A provider whose submit takes measurable time, so overlap is visible."""

    def __init__(self, *, min_seconds: float = 0.10) -> None:
        super().__init__()
        self.min_seconds = min_seconds
        self.in_flight = 0
        self.max_in_flight = 0

    def submit(self, request: ProviderRequest) -> str:
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            time.sleep(self.min_seconds)
            return super().submit(request)
        finally:
            with self._lock:
                self.in_flight -= 1


class CountingLease(WriterLease):
    """A lease that records whether two sessions were ever inside it together.

    The counters are class level because a pool holds one lease object per
    session; what matters is the union across those siblings.
    """

    active = 0
    overlaps: list[str] = []
    _guard = threading.Lock()

    @classmethod
    def reset(cls) -> None:
        with cls._guard:
            cls.active = 0
            cls.overlaps = []

    @contextmanager
    def hold(self, *, session_id: str = "", timeout: float = DEFAULT_LEASE_TIMEOUT):
        with super().hold(session_id=session_id, timeout=timeout):
            with CountingLease._guard:
                CountingLease.active += 1
                if CountingLease.active > 1:
                    CountingLease.overlaps.append(session_id)
            try:
                yield
            finally:
                with CountingLease._guard:
                    CountingLease.active -= 1


def _run_holding_lease(root: Path, timeout: float = 5.0) -> subprocess.Popen:
    code = (
        "import sys, time\n"
        "from lib.provider_sessions import WriterLease, WriterBusy\n"
        "lease = WriterLease(sys.argv[1])\n"
        "try:\n"
        "    lease.acquire(session_id='subprocess', timeout=float(sys.argv[2]))\n"
        "except WriterBusy:\n"
        "    print('busy', flush=True)\n"
        "    raise SystemExit(0)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, str(root), str(timeout)],
        cwd=str(REPO_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class TestSingleLocalWriter:
    def test_provider_calls_run_in_parallel_while_local_writes_do_not(self, tmp_path):
        """The card's whole point: concurrency on the provider, one local writer.

        Submitted provider calls must overlap (that is where the throughput
        comes from); the sections that mutate local state must never.
        """
        pool = ProviderSessionPool(
            JobLedger(tmp_path / "probe" / "artifacts" / "generation_jobs.json"),
            lease=CountingLease(tmp_path / "probe"),
            sessions=4,
        )
        CountingLease.reset()
        adapter = ParallelSubmitAdapter()
        pool.run(_requests(8, output_dir=tmp_path / "probe"), adapter)

        assert adapter.max_in_flight > 1, "provider calls stayed serial"
        assert CountingLease.overlaps == []
        assert len(adapter.submitted) == 8

    def test_sessions_never_hold_the_lease_together(self, tmp_path):
        """C concurrent sessions, still one writer inside the critical section."""
        lease = WriterLease(tmp_path)
        active = 0
        guard = threading.Lock()
        overlaps: list[str] = []

        def session(index: int) -> None:
            nonlocal active
            mine = lease.sibling()
            for _ in range(20):
                with mine.hold(session_id=f"s{index}"):
                    with guard:
                        active += 1
                        if active > 1:
                            overlaps.append(f"s{index}")
                    with guard:
                        active -= 1

        threads = [threading.Thread(target=session, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert overlaps == []

    def test_only_one_session_writes_local_state_at_a_time(self, tmp_path):
        """The lease must never be held by two sessions at once."""
        pool, lease = _pool(tmp_path, sessions=4, name="multi")
        overlaps: list[str] = []
        active = 0
        guard = threading.Lock()

        class OverlapCheckingAdapter(RecordingAdapter):
            def submit(self, request: ProviderRequest) -> str:
                with guard:
                    nonlocal active
                    active += 1
                    if active > 1:
                        overlaps.append(request.key)
                try:
                    return super().submit(request)
                finally:
                    with guard:
                        active -= 1

        pool.run(_requests(8), OverlapCheckingAdapter())
        assert overlaps == []

    def test_sessions_do_not_pay_twice_for_the_same_request(self, tmp_path):
        pool, _ = _pool(tmp_path, sessions=4, name="dupes")
        adapter = RecordingAdapter()
        requests = _requests(4)
        # The same request twice: the second one must be refused, not paid for.
        outcomes = pool.run(list(requests) + list(requests), adapter)
        assert len([o for o in outcomes if o.status == STATUS_COMPLETED]) == 4
        assert len([o for o in outcomes if o.status == STATUS_REFUSED]) == 4
        assert len(adapter.submitted) == 4


class TestDeterminismAcrossConcurrency:
    def test_seed_pinned_requests_hash_the_same_at_n4_and_n1(self, tmp_path):
        single_dir = tmp_path / "single"
        multi_dir = tmp_path / "multi"

        pool1, _ = _pool(single_dir, sessions=1, name="run")
        adapter1 = SeededAdapter()
        requests1 = _requests(4, output_dir=single_dir, seed=True)
        outcomes1 = pool1.run(requests1, adapter1)

        pool4, _ = _pool(multi_dir, sessions=4, name="run")
        adapter4 = SeededAdapter()
        requests4 = _requests(4, output_dir=multi_dir, seed=True)
        outcomes4 = pool4.run(requests4, adapter4)

        assert artifact_digests(outcomes1) == artifact_digests(outcomes4)
        assert len(artifact_digests(outcomes1)) == 4
        # The bytes on disk are identical too, not just the recorded hashes.
        for request in requests1:
            left = (single_dir / f"{request.key}.bin").read_bytes()
            right = (multi_dir / f"{request.key}.bin").read_bytes()
            assert left == right

    def test_stochastic_requests_keep_the_same_fingerprints_and_keys(self, tmp_path):
        single_dir = tmp_path / "single"
        multi_dir = tmp_path / "multi"

        pool1, _ = _pool(single_dir, sessions=1, name="run")
        outcomes1 = pool1.run(_requests(6, output_dir=single_dir, seed=False), RecordingAdapter(stochastic=True))

        pool4, _ = _pool(multi_dir, sessions=4, name="run")
        outcomes4 = pool4.run(_requests(6, output_dir=multi_dir, seed=False), RecordingAdapter(stochastic=True))

        assert input_fingerprints(outcomes1) == input_fingerprints(outcomes4)
        assert asset_keys(outcomes1) == asset_keys(outcomes4)
        assert len(input_fingerprints(outcomes1)) == 6


class TestFailureRecovery:
    def test_a_failed_submit_leaves_an_unknown_job_and_blocks_a_resubmit(
        self, tmp_path
    ):
        pool, _ = _pool(tmp_path, sessions=1, name="crash")
        request = _requests(1, output_dir=tmp_path / "crash")[0]

        broken = RecordingAdapter(fail_submit=True)
        outcomes = pool.run([request], broken)
        assert outcomes[0].status == STATUS_UNKNOWN

        ledger = JobLedger(tmp_path / "crash" / "artifacts" / "generation_jobs.json")
        states = [r.state for r in ledger.records()]
        assert states == ["unknown"]

        # The next session must not pay again: it has to reconcile first.
        healthy = RecordingAdapter()
        outcomes2 = pool.run([request], healthy)
        assert outcomes2[0].status == STATUS_UNKNOWN
        assert healthy.submitted == []

    def test_the_ledger_records_the_asset_key_of_every_job(self, tmp_path):
        pool, _ = _pool(tmp_path, sessions=2, name="keys")
        pool.run(_requests(3, output_dir=tmp_path / "keys"), RecordingAdapter())
        ledger = JobLedger(tmp_path / "keys" / "artifacts" / "generation_jobs.json")
        keys = {r.metadata.get("asset_key") for r in ledger.records()}
        assert keys == {"asset-00", "asset-01", "asset-02"}


class TestOutcomeShape:
    def test_outcomes_are_returned_in_request_order(self, tmp_path):
        pool, _ = _pool(tmp_path, sessions=3, name="order")
        outcomes = pool.run(_requests(7, output_dir=tmp_path / "order"), RecordingAdapter())
        assert [o.asset_key for o in outcomes] == [f"asset-{i:02d}" for i in range(7)]
        assert all(isinstance(o, ProviderOutcome) for o in outcomes)

    def test_every_request_is_accounted_for(self, tmp_path):
        pool, _ = _pool(tmp_path, sessions=2, name="accounted")
        outcomes = pool.run(_requests(5, output_dir=tmp_path / "accounted"), RecordingAdapter())
        assert len(outcomes) == 5
        assert {o.status for o in outcomes} == {STATUS_COMPLETED}
