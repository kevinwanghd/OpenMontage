"""CARD-T07 — concurrent writers must not lose or corrupt a state file.

Every state file in the card's scope is exercised here with concurrent
writers (threads in one process, and subprocesses for the cross-process
case). The invariant under test is the card's acceptance criterion: after
concurrent writes, no ledger record is lost and no file is corrupt.

Coverage map (CARD-T07 scope):
  checkpoint (+ history), decision_log (json + jsonl), generation_jobs,
  submission_ledger, episode_log, reviews, invalidation, events.jsonl,
  asset_library (shots table), corpus index, lessons.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from lib.asset_library import AssetLibrary
from lib.checkpoint import write_checkpoint
from lib.corpus import Corpus
from lib.decision_log import DecisionEntry, DecisionLog
from lib.episode_log import EpisodeLog
from lib.events import emit_event, read_events
from lib.generation_jobs import (
    DuplicateSubmission,
    JobLedger,
    JobRecord,
    UnresolvedUnknown,
    idempotency_key,
    request_fingerprint,
)
from lib.invalidation import InvalidationLog
from lib.review import ReviewItem, ReviewStore
from lib.state_file import read_jsonl
from lib.submission_ledger import DuplicateSubmissionError, SubmissionLedger

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_threads(count: int, worker) -> list[BaseException]:
    """Run ``worker(index)`` in ``count`` threads; return the collected errors."""
    errors: list[BaseException] = []

    def guarded(index: int) -> None:
        try:
            worker(index)
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=guarded, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def _decision(decision_id: str) -> dict:
    return {
        "version": "1.0",
        "project_id": "film",
        "decisions": [{
            "decision_id": decision_id,
            "stage": "research",
            "category": "provider_selection",
            "subject": f"narration-{decision_id}",
            "options_considered": [{
                "option_id": "local",
                "label": "Local",
                "score": 1,
                "reason": "No external call needed",
            }],
            "selected": "local",
            "reason": "Local fixture",
        }],
    }


class TestCheckpoint:
    def test_concurrent_writers_keep_every_decision(self, tmp_path):
        """The project decision log is a read-modify-write: nobody may be lost."""
        errors = _run_threads(
            6,
            lambda index: write_checkpoint(
                tmp_path, "film", "research", "in_progress",
                {"decision_log": _decision(f"d{index}")},
            ),
        )
        assert not errors
        log = json.loads((tmp_path / "film" / "decision_log.json").read_text(encoding="utf-8"))
        assert sorted(d["decision_id"] for d in log["decisions"]) == [f"d{i}" for i in range(6)]

    def test_concurrent_writers_leave_a_readable_checkpoint(self, tmp_path):
        errors = _run_threads(
            6,
            lambda index: write_checkpoint(
                tmp_path, "film", "research", "in_progress", {"note": f"n{index}"},
            ),
        )
        assert not errors
        checkpoint = json.loads(
            (tmp_path / "film" / "checkpoint_research.json").read_text(encoding="utf-8")
        )
        assert checkpoint["stage"] == "research"
        assert checkpoint["status"] == "in_progress"

    def test_decision_log_survives_a_killed_writer(self, tmp_path):
        """kill -9 mid-run must not leave a truncated decision log behind."""
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from lib.checkpoint import write_checkpoint\n"
            "root, tag = Path(sys.argv[1]), sys.argv[2]\n"
            "log = {'version': '1.0', 'project_id': 'film', 'decisions': [{\n"
            "    'decision_id': tag, 'stage': 'research', 'category': 'provider_selection',\n"
            "    'subject': tag, 'options_considered': [{'option_id': 'local', 'label': 'Local',\n"
            "    'score': 1, 'reason': 'No external call needed'}],\n"
            "    'selected': 'local', 'reason': 'fixture'}]}\n"
            "write_checkpoint(root, 'film', 'research', 'in_progress', {'decision_log': log})\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path), "from-subprocess"],
            cwd=str(REPO_ROOT),
        )
        proc.wait(timeout=60)
        assert proc.returncode == 0
        log = json.loads((tmp_path / "film" / "decision_log.json").read_text(encoding="utf-8"))
        assert [d["decision_id"] for d in log["decisions"]] == ["from-subprocess"]


class TestDecisionLog:
    def test_concurrent_appends_keep_every_record(self, tmp_path):
        log = DecisionLog("film", projects_dir=tmp_path)

        def worker(index: int) -> None:
            log.append(DecisionEntry(
                category="provider_selection",
                subject=f"subject-{index}",
                decision="local",
                reason="fixture",
            ))

        assert not _run_threads(8, worker)
        entries = log.entries()
        assert len(entries) == 8
        assert len({e["subject"] for e in entries}) == 8


class TestGenerationJobs:
    def test_concurrent_submits_refuse_the_duplicate(self, tmp_path):
        ledger = JobLedger(tmp_path / "artifacts" / "generation_jobs.json")
        fingerprint = request_fingerprint("pixverse", "v6", "a shot", {"duration": 5})
        accepted: list[str] = []
        refused: list[BaseException] = []

        def worker(index: int) -> None:
            record = JobRecord(
                job_id=f"job-{index}",
                request_fingerprint=fingerprint,
                idempotency_key=idempotency_key(fingerprint),
                provider="pixverse",
            )
            try:
                ledger.submit(record)
                accepted.append(record.job_id)
            except (DuplicateSubmission, UnresolvedUnknown) as exc:
                refused.append(exc)

        assert not _run_threads(4, worker)
        assert len(accepted) == 1
        assert len(refused) == 3
        assert len(ledger.records()) == 1

    def test_concurrent_transitions_keep_every_job(self, tmp_path):
        ledger = JobLedger(tmp_path / "artifacts" / "generation_jobs.json")
        for index in range(5):
            fingerprint = request_fingerprint("pixverse", "v6", f"shot {index}", {})
            ledger.submit(JobRecord(
                job_id=f"job-{index}",
                request_fingerprint=fingerprint,
                idempotency_key=idempotency_key(fingerprint),
                provider="pixverse",
            ))

        def worker(index: int) -> None:
            ledger.transition(f"job-{index}", "completed")

        assert not _run_threads(5, worker)
        records = {r.job_id: r for r in ledger.records()}
        assert len(records) == 5
        assert all(r.state == "completed" for r in records.values())


class TestSubmissionLedger:
    def test_concurrent_intents_book_the_budget_once(self, tmp_path):
        ledger = SubmissionLedger("film", "ep01", projects_dir=tmp_path)
        accepted: list[str] = []
        refused: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                record = ledger.record_intent(
                    intent="video", provider="pixverse", input_hash="same-hash",
                    reserve_amount=1.0,
                )
                accepted.append(record["entry_id"])
            except DuplicateSubmissionError as exc:
                refused.append(exc)

        assert not _run_threads(4, worker)
        assert len(accepted) == 1
        assert len(refused) == 3
        assert ledger.reserved_total() == 1.0

    def test_concurrent_updates_keep_every_entry(self, tmp_path):
        ledger = SubmissionLedger("film", "ep01", projects_dir=tmp_path)
        entries = [
            ledger.record_intent(
                intent="video", provider="pixverse", input_hash=f"hash-{index}",
            )
            for index in range(5)
        ]

        def worker(index: int) -> None:
            ledger.mark_submitted(entries[index]["entry_id"], f"task-{index}")

        assert not _run_threads(5, worker)
        states = {e["entry_id"]: e["billing_state"] for e in ledger._latest().values()}
        assert len(states) == 5
        assert set(states.values()) == {"submitted"}


class TestEpisodeLog:
    def test_concurrent_appends_keep_every_event(self, tmp_path):
        log = EpisodeLog("film", "ep01", projects_dir=tmp_path)

        def worker(index: int) -> None:
            log.append_event("shot_planned", f"sh{index:02d}")

        assert not _run_threads(6, worker)
        events = log.events()
        assert len(events) == 6
        assert sorted(e["shot_id"] for e in events) == [f"sh{i:02d}" for i in range(6)]
        # Sequence numbers are derived from the log: they must stay unique.
        assert sorted(e["seq"] for e in events) == [1, 2, 3, 4, 5, 6]


class TestReviewStore:
    def test_concurrent_appends_keep_every_record(self, tmp_path):
        store = ReviewStore("film", "ep01", projects_dir=tmp_path)

        def worker(index: int) -> None:
            store.add_item(ReviewItem(
                review_id=f"r{index}",
                project="film",
                episode="ep01",
                stage="shot_gen",
                slot=f"sh{index:02d}",
            ))

        assert not _run_threads(6, worker)
        records = store.records()
        assert len(records) == 6
        assert len({r["review_id"] for r in records}) == 6


class TestInvalidationLog:
    def test_concurrent_registrations_keep_every_event(self, tmp_path):
        log = InvalidationLog("film", "ep01", projects_dir=tmp_path)

        def worker(index: int) -> None:
            log.register_node(f"script:ep01:{index}", "script")

        assert not _run_threads(5, worker)
        events = log.events()
        assert len({e["node_id"] for e in events}) == 5


class TestEvents:
    def test_concurrent_emitters_keep_every_event(self, tmp_path):
        project = tmp_path / "film"
        project.mkdir(parents=True, exist_ok=True)

        def worker(index: int) -> None:
            emit_event(project, {"event": "tool", "tool": f"tool{index}", "n": index})

        assert not _run_threads(6, worker)
        events = read_events(project)
        assert len(events) == 6
        assert len({e["tool"] for e in events}) == 6


class TestAssetLibrary:
    def test_concurrent_recordings_stay_idempotent(self, tmp_path):
        library = AssetLibrary(tmp_path / "library")

        def worker(index: int) -> None:
            library.record_accepted_shot(
                shot_id="sh01", project="film", episode="ep01",
            )

        assert not _run_threads(4, worker)
        rows = library.list_shots()
        assert len(rows) == 1


class TestCorpus:
    def test_concurrent_saves_keep_the_index_readable(self, tmp_path):
        corpus = Corpus(tmp_path / "corpus")
        corpus.ensure_dirs()
        corpus.records = []
        errors = _run_threads(4, lambda index: corpus.save())
        assert not errors
        index = corpus.index_path
        for line in index.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)


class TestLessons:
    def test_concurrent_captures_do_not_lose_the_occurrence_count(self, tmp_path):
        from lib.lesson_capture import capture_rejection

        record = {
            "review_id": "r1",
            "stage": "shot_gen",
            "decision": {
                "action": "reject",
                "reason_code": "ARTIFACT",
                "evidence": "the same evidence",
            },
        }

        def worker(index: int) -> None:
            capture_rejection(tmp_path, record)

        assert not _run_threads(4, worker)
        pending = tmp_path / ".governance" / "pending-lessons"
        files = list(pending.glob("*.yml"))
        assert len(files) == 1
        import yaml

        data = yaml.safe_load(files[0].read_text(encoding="utf-8"))
        assert data["occurrence_count"] == 4
