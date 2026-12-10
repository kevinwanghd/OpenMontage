"""CARD-T07 — the state-file primitives every ledger now shares.

These tests cover the guarantees the rest of the repository relies on:

- a JSON state file is never observed half-written;
- concurrent appends lose no record;
- the lock is exclusive across processes and is released when its owner dies
  (the ``kill -9`` replay criterion);
- a torn tail does not poison a read.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lib.state_file import (
    append_jsonl,
    atomic_write_json,
    atomic_write_text,
    lock_backend,
    read_jsonl,
    state_lock,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_python(code: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )


class TestAtomicWrite:
    def test_replaces_the_previous_document(self, tmp_path):
        target = tmp_path / "state.json"
        atomic_write_json(target, {"n": 1})
        atomic_write_json(target, {"n": 2})
        assert json.loads(target.read_text(encoding="utf-8")) == {"n": 2}

    def test_leaves_no_scratch_file_behind(self, tmp_path):
        target = tmp_path / "state.json"
        atomic_write_json(target, {"n": 1})
        assert [p.name for p in tmp_path.iterdir()] == ["state.json"]

    def test_creates_missing_parents(self, tmp_path):
        target = tmp_path / "deep" / "nested" / "state.json"
        atomic_write_json(target, {"n": 1})
        assert target.exists()

    def test_concurrent_writers_never_expose_a_partial_document(self, tmp_path):
        """A reader must always see a complete JSON document."""
        target = tmp_path / "state.json"
        payload = {"blob": "x" * 200_000}
        stop = threading.Event()
        failures: list[str] = []

        def writer(index: int) -> None:
            for _ in range(20):
                atomic_write_json(target, {"writer": index, **payload})

        def reader() -> None:
            while not stop.is_set():
                try:
                    json.loads(target.read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError):
                    # Windows denies a read while the file is being replaced;
                    # the swap is atomic, so retrying is enough.
                    continue
                except json.JSONDecodeError as exc:  # pragma: no cover - failure path
                    failures.append(f"partial document observed: {exc}")
                    return
                time.sleep(0.001)

        readers = [threading.Thread(target=reader) for _ in range(2)]
        writers = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for thread in readers:
            thread.start()
        for thread in writers:
            thread.start()
        for thread in writers:
            thread.join()
        stop.set()
        for thread in readers:
            thread.join()

        assert not failures
        assert json.loads(target.read_text(encoding="utf-8"))["blob"] == payload["blob"]


class TestAppendJsonl:
    def test_keeps_every_record_under_thread_concurrency(self, tmp_path):
        target = tmp_path / "ledger.jsonl"
        errors: list[BaseException] = []

        def worker(worker_id: int) -> None:
            try:
                for index in range(50):
                    append_jsonl(target, {"worker": worker_id, "index": index})
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors
        records = read_jsonl(target)
        assert len(records) == 200
        assert len({(r["worker"], r["index"]) for r in records}) == 200

    def test_keeps_every_record_across_processes(self, tmp_path):
        target = tmp_path / "ledger.jsonl"
        code = (
            "import sys\n"
            "from lib.state_file import append_jsonl\n"
            "target, worker, count = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
            "for index in range(count):\n"
            "    append_jsonl(target, {'worker': worker, 'index': index})\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", code, str(target), str(worker), "25"],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for worker in range(4)
        ]
        for proc in procs:
            _out, err = proc.communicate(timeout=120)
            assert proc.returncode == 0, err.decode("utf-8", "replace")

        records = read_jsonl(target)
        assert len(records) == 100
        assert len({(r["worker"], r["index"]) for r in records}) == 100

    def test_read_skips_a_torn_tail(self, tmp_path):
        target = tmp_path / "ledger.jsonl"
        atomic_write_text(target, '{"a": 1}\n{"b": 2}\n{"c":')
        assert read_jsonl(target) == [{"a": 1}, {"b": 2}]

    def test_read_of_a_missing_file_is_empty(self, tmp_path):
        assert read_jsonl(tmp_path / "nope.jsonl") == []


class TestLocking:
    def test_backend_is_a_known_one(self):
        assert lock_backend() in ("filelock", "os_lock")

    def test_is_reentrant_inside_one_process(self, tmp_path):
        target = tmp_path / "state.json"
        with state_lock(target):
            with state_lock(target):
                atomic_write_json(target, {"n": 1})
        assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}

    def test_a_second_process_cannot_take_a_held_lock(self, tmp_path):
        target = tmp_path / "state.json"
        code = (
            "import sys, time\n"
            "from lib.state_file import state_lock\n"
            "with state_lock(sys.argv[1]):\n"
            "    print('held', flush=True)\n"
            "    time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(target)],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdout.readline().strip() == b"held"
            with pytest.raises(TimeoutError):
                with state_lock(target, timeout=0.5):
                    pass
        finally:
            proc.kill()
            proc.communicate(timeout=30)

    def test_a_killed_holder_releases_the_lock(self, tmp_path):
        """kill -9 must not wedge the next run (the replay criterion)."""
        target = tmp_path / "state.json"
        code = (
            "import sys, time\n"
            "from lib.state_file import state_lock\n"
            "with state_lock(sys.argv[1]):\n"
            "    print('held', flush=True)\n"
            "    time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(target)],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdout.readline().strip() == b"held"
            proc.kill()
            proc.communicate(timeout=30)
            deadline = time.monotonic() + 10
            while True:
                try:
                    with state_lock(target, timeout=1.0):
                        atomic_write_json(target, {"n": 1})
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise AssertionError("lock was not released after the holder died")
                    time.sleep(0.2)
        finally:
            if proc.poll() is None:  # pragma: no cover - defensive
                proc.kill()
                proc.communicate(timeout=30)
        assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
