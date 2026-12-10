"""CARD-T15c: source, priority, dedupe and the queue state machine."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib.brief_queue import (
    BriefQueue,
    BriefQueueError,
    IllegalTransitionError,
    NoRunnableBriefError,
)

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


@pytest.fixture()
def queue(tmp_path: Path) -> BriefQueue:
    return BriefQueue(tmp_path / "brief", p0_daily_limit=2, clock=lambda: NOW)


def test_an_added_brief_carries_source_priority_and_dedup_result(queue):
    result = queue.add(
        "The voicemail that should not exist",
        priority="P1",
        topic="mystery",
        source={"kind": "topic_library", "ref": "sheet-42"},
    )
    brief = result["brief"]
    assert brief["priority"] == "P1"
    assert brief["source"]["kind"] == "topic_library"
    assert brief["dedup"]["checked"] is True
    assert brief["dedup"]["duplicate"] is False


def test_a_duplicate_title_is_refused_and_recorded(queue):
    queue.add("Same title", topic="t")
    with pytest.raises(BriefQueueError):
        queue.add("Same title", topic="other")
    status = queue.status()
    assert status["rejections"]["total"] == 1
    assert status["rejections"]["by_reason"]["duplicate_brief"] == 1


def test_a_topic_published_within_thirty_days_is_refused(tmp_path):
    ledger = tmp_path / "published.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "title": "Old but recent",
                "topic": "mystery",
                "published_at": (NOW - timedelta(days=10)).isoformat(),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    queue = BriefQueue(tmp_path / "brief", published_ledger=ledger, clock=lambda: NOW)
    with pytest.raises(BriefQueueError):
        queue.add("A new title", topic="mystery")
    assert queue.status()["rejections"]["by_reason"]["recently_published"] == 1


def test_the_p0_daily_cap_defers_instead_of_dropping(queue):
    queue.add("P0 first", priority="P0")
    queue.add("P0 second", priority="P0")
    queue.next(now=NOW, enforce_p0_cap=True)
    queue.next(now=NOW, enforce_p0_cap=True)
    third = queue.add("P0 third", priority="P0")
    assert third["brief"]["state"] == "queued"

    with pytest.raises(NoRunnableBriefError):
        queue.next(now=NOW, enforce_p0_cap=True)

    status = queue.status(now=NOW)
    assert status["queue"]["backlog"] >= 1
    assert status["p0_today"]["used"] == 2


def test_state_machine_allows_queued_running_done(queue):
    brief = queue.add("A brief")["brief"]
    claimed = queue.next(now=NOW)["brief"]
    assert claimed["brief_id"] == brief["brief_id"]
    assert claimed["state"] == "running"
    done = queue.set_state(brief["brief_id"], "done", now=NOW)
    assert done["state"] == "done"


def test_an_illegal_transition_is_refused(queue):
    brief = queue.add("A brief")["brief"]
    with pytest.raises(IllegalTransitionError):
        queue.set_state(brief["brief_id"], "done", now=NOW)


def test_dropping_requires_a_reason(queue):
    brief = queue.add("A brief")["brief"]
    with pytest.raises(BriefQueueError):
        queue.set_state(brief["brief_id"], "dropped", now=NOW)
    dropped = queue.set_state(brief["brief_id"], "dropped", reason="stale", now=NOW)
    assert dropped["state"] == "dropped"


def test_an_empty_queue_is_visible(queue):
    status = queue.status(now=NOW)
    assert status["queue"]["empty"] is True
    assert status["queue"]["backlog"] == 0
    with pytest.raises(NoRunnableBriefError):
        queue.next(now=NOW)