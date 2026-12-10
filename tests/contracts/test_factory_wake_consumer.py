"""CARD-T09 contract: something consumes the wake events, exactly once.

Guards:
- the idempotency key is ``sha256(project_id + ":" + stage + ":" +
  checkpoint_ts)`` and a repeated delivery never advances a stage twice;
- the consumer offset ``.state/factory/consumer_offset.json`` stores
  ``last_event_id`` plus the 1000 most recent keys, and the consumer
  replays from ``last_event_id`` after a restart;
- a wake that was never delivered (emitted while the consumer was down) is
  recovered from ``events.jsonl``;
- the consumer never writes a checkpoint — advancing a stage stays in the
  agent layer;
- two consumers running at the same time never both claim the same wake.

M0 local-only guarantee: no network, no provider call.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

import lib.checkpoint as checkpoint_module
from lib.factory_consumer import (
    PROCESSED_KEY_LIMIT,
    ConsumerOffset,
    consume_events,
    idempotency_key,
    load_offset,
    offset_path,
)
from lib.factory_events import append_event
from shortdrama import cli

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def state_dir(tmp_path):
    directory = tmp_path / "factory"
    directory.mkdir()
    return directory


def _collector() -> tuple[list[tuple[str, str]], object]:
    """A handler that records every delivery it receives."""
    seen: list[tuple[str, str]] = []

    def handler(event, key):
        seen.append((event.id, key))

    return seen, handler


# --- idempotency ------------------------------------------------------------


def test_idempotency_key_matches_the_prd_formula():
    expected = hashlib.sha256(
        b"demo:script:2026-12-10T00:00:00+00:00"
    ).hexdigest()
    assert (
        idempotency_key("demo", "script", "2026-12-10T00:00:00+00:00") == expected
    )


def test_same_wake_delivered_twice_advances_once(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    seen, handler = _collector()
    first = consume_events(state_dir=state_dir, handler=handler)
    assert first["delivered_count"] == 1
    assert len(seen) == 1

    second = consume_events(state_dir=state_dir, handler=handler)
    assert second["delivered_count"] == 0
    assert len(seen) == 1, "a repeated delivery must not advance the stage twice"
    assert second["skipped"] == 1


def test_re_emitted_checkpoint_state_is_a_duplicate_not_a_second_advance(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    seen, handler = _collector()
    result = consume_events(state_dir=state_dir, handler=handler)
    assert result["delivered_count"] == 1
    assert result["duplicates"] == 1
    assert len(seen) == 1


# --- offset / replay --------------------------------------------------------


def test_offset_records_last_event_id_and_recent_keys(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)
    append_event("demo", "script", "ts-2", "interval", state_dir=state_dir)

    consume_events(state_dir=state_dir)

    offset = load_offset(state_dir)
    assert offset.last_event_id == "evt_000000002"
    assert len(offset.processed_keys) == 2

    payload = json.loads(offset_path(state_dir).read_text(encoding="utf-8"))
    assert set(payload) == {"last_event_id", "processed_keys", "updated_at"}
    assert payload["last_event_id"] == "evt_000000002"


def test_consumer_replays_from_last_event_id_after_a_restart(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    seen, handler = _collector()
    consume_events(state_dir=state_dir, handler=handler)
    assert len(seen) == 1

    # Restart: a fresh consumer reads the offset from disk.
    append_event("demo", "script", "ts-2", "interval", state_dir=state_dir)
    result = consume_events(state_dir=state_dir, handler=handler)
    assert result["delivered_count"] == 1
    assert result["delivered"][0]["checkpoint_ts"] == "ts-2"
    assert len(seen) == 2, "only the new wake may be delivered"


def test_missed_wake_is_backfilled_from_the_event_log(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    seen, handler = _collector()
    consume_events(state_dir=state_dir, handler=handler)

    # The clock ticks while the consumer is down: the wake is in the log but
    # was never consumed.
    append_event("demo", "script", "ts-2", "interval", state_dir=state_dir)

    result = consume_events(state_dir=state_dir, handler=handler)
    assert result["delivered_count"] == 1
    assert result["delivered"][0]["checkpoint_ts"] == "ts-2"
    assert len(seen) == 2


def test_a_consumer_that_started_late_catches_up_on_the_whole_log(state_dir):
    for index in range(3):
        append_event("demo", "script", f"ts-{index}", "interval", state_dir=state_dir)

    seen, handler = _collector()
    result = consume_events(state_dir=state_dir, handler=handler)
    assert result["delivered_count"] == 3
    assert len(seen) == 3


def test_processed_key_window_is_capped_at_one_thousand():
    offset = ConsumerOffset()
    for index in range(PROCESSED_KEY_LIMIT + 200):
        offset.record(f"evt_{index:09d}", f"key-{index}")
    assert len(offset.processed_keys) == PROCESSED_KEY_LIMIT
    assert offset.processed_keys[0] == f"key-{PROCESSED_KEY_LIMIT + 199}"
    assert offset.has_key(f"key-{PROCESSED_KEY_LIMIT + 199}")
    assert not offset.has_key("key-0")


def test_torn_line_does_not_hide_the_events_around_it(state_dir):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)
    with open(state_dir / "events.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"id": "evt_0000000\n')
    append_event("demo", "script", "ts-2", "interval", state_dir=state_dir)

    seen, handler = _collector()
    result = consume_events(state_dir=state_dir, handler=handler)
    assert result["delivered_count"] == 2


# --- negative: the consumer never advances a stage -------------------------


def test_consumer_never_calls_the_checkpoint_writer(state_dir, monkeypatch):
    calls: list[tuple] = []

    def trap(*args, **kwargs):
        calls.append(args)
        raise AssertionError("the wake consumer must never write a checkpoint")

    monkeypatch.setattr(checkpoint_module, "write_checkpoint", trap)
    monkeypatch.setattr(cli, "write_checkpoint", trap, raising=False)

    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)
    assert cli.main(
        ["agent-run", "--watch", "--once", "--state-dir", str(state_dir), "--json"]
    ) == 0
    assert calls == []


# --- CLI surface ------------------------------------------------------------


def test_agent_run_watch_consumes_the_log_once(state_dir, capsys):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    exit_code = cli.main(
        ["agent-run", "--watch", "--once", "--state-dir", str(state_dir), "--json"]
    )
    assert exit_code == 0

    documents = [
        json.loads(line)
        for line in capsys.readouterr().out.splitlines()
        if line.strip()
    ]
    assert documents[0]["idempotency_key"] == idempotency_key(
        "demo", "script", "ts-1"
    )
    summary = documents[-1]
    assert summary["delivered"] == 1
    assert summary["duplicates"] == 0
    assert summary["last_event_id"] == "evt_000000001"


def test_agent_run_watch_is_idempotent_across_runs(state_dir, capsys):
    append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)

    cli.main(["agent-run", "--watch", "--once", "--state-dir", str(state_dir), "--json"])
    capsys.readouterr()
    cli.main(["agent-run", "--watch", "--once", "--state-dir", str(state_dir), "--json"])

    summary = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert summary["delivered"] == 0
    assert summary["skipped"] == 1


def test_agent_run_without_watch_is_a_usage_error(state_dir, capsys):
    exit_code = cli.main(["agent-run", "--state-dir", str(state_dir), "--json"])
    assert exit_code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == "VALIDATION_ERROR"


# --- concurrency ------------------------------------------------------------


def test_two_consumers_never_both_claim_the_same_wake(state_dir):
    for index in range(20):
        append_event("demo", "script", f"ts-{index}", "interval", state_dir=state_dir)

    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from lib.factory_consumer import consume_events\n"
        f"state_dir = {str(state_dir)!r}\n"
        "result = consume_events(state_dir=state_dir)\n"
        "sys.stdout.write(json.dumps(result['delivered_count']))\n"
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    delivered = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=120)
        assert process.returncode == 0, stderr.decode("utf-8", "replace")
        delivered.append(int(stdout.decode("utf-8").strip()))

    assert sum(delivered) == 20, "every wake is delivered exactly once"
    assert load_offset(state_dir).last_event_id == "evt_000000020"


def test_a_key_evicted_from_the_window_is_still_a_duplicate(state_dir):
    """The 1000-key window is not the dedupe boundary; the event log is."""
    append_event("demo", "script", "ts-old", "interval", state_dir=state_dir)
    consume_events(state_dir=state_dir)
    for index in range(PROCESSED_KEY_LIMIT + 1):
        append_event("demo", "script", f"ts-{index}", "interval", state_dir=state_dir)
    consume_events(state_dir=state_dir)
    assert idempotency_key("demo", "script", "ts-old") not in load_offset(state_dir).processed_keys

    append_event("demo", "script", "ts-old", "interval", state_dir=state_dir)
    seen, handler = _collector()
    result = consume_events(state_dir=state_dir, handler=handler)

    assert result["delivered_count"] == 0
    assert result["duplicates"] == 1
    assert seen == []
