"""CARD-T08 contract: the factory clock emits wake events and nothing else.

Guards:
- the wake log lands in ``.state/factory/events.jsonl`` — repository state,
  never under ``projects/`` (the Backlot board would list the clock as a
  production project);
- every event carries exactly ``{id, ts, project_id, stage, checkpoint_ts,
  reason}`` and the count is checkable;
- the clock never writes a checkpoint and never reaches for a generation tool
  (negative test: the checkpoint writer is booby-trapped and the module's
  imports are checked);
- the interval mode ticks on a fixed interval, the checkpoint mode wakes once
  per checkpoint change;
- concurrent writers — threads and processes — never lose an event.

M0 local-only guarantee: no network, no provider call.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import lib.checkpoint as checkpoint_module
from lib import factory_events
from lib.factory_events import (
    EVENT_FIELDS,
    FactoryPolicyError,
    append_event,
    emit_checkpoint_wakes,
    read_events,
)
from shortdrama import cli

REPO_ROOT = Path(__file__).resolve().parents[2]


# --- fixtures / helpers ----------------------------------------------------


@pytest.fixture()
def state_dir(tmp_path):
    directory = tmp_path / "factory"
    directory.mkdir()
    return directory


@pytest.fixture()
def projects_dir(tmp_path):
    directory = tmp_path / "projects"
    directory.mkdir()
    return directory


def write_checkpoint_file(
    projects_dir: Path, project: str, stage: str, timestamp: str
) -> Path:
    project_dir = projects_dir / project
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / f"checkpoint_{stage}.json"
    path.write_text(
        json.dumps(
            {
                "version": "1.0",
                "project_id": project,
                "pipeline_type": "demo",
                "stage": stage,
                "status": "completed",
                "timestamp": timestamp,
                "artifacts": {},
            }
        ),
        encoding="utf-8",
    )
    return path


# --- landing place and payload ---------------------------------------------


def test_wake_log_lands_in_state_factory_not_under_projects(state_dir):
    event = append_event(
        "demo", "script", "2026-12-10T00:00:00+00:00", "interval", state_dir=state_dir
    )

    log = state_dir / "events.jsonl"
    assert log.is_file()
    assert "projects" not in log.parts

    payload = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert set(payload) == set(EVENT_FIELDS)
    assert payload["id"] == event.id
    assert payload["project_id"] == "demo"
    assert payload["stage"] == "script"
    assert payload["checkpoint_ts"] == "2026-12-10T00:00:00+00:00"
    assert payload["reason"] == "interval"
    assert payload["ts"]


def test_default_landing_place_is_repo_state_factory():
    from lib.paths import FACTORY_STATE_DIR

    assert FACTORY_STATE_DIR == REPO_ROOT / ".state" / "factory"
    assert factory_events.events_path() == FACTORY_STATE_DIR / "events.jsonl"


def test_event_ids_are_unique_and_ordered(state_dir):
    events = [
        append_event("demo", "script", f"ts-{index}", "interval", state_dir=state_dir)
        for index in range(5)
    ]
    assert len({event.id for event in events}) == 5
    assert [event.sequence for event in events] == [1, 2, 3, 4, 5]
    assert [event.id for event in read_events(state_dir)] == [
        event.id for event in events
    ]


# --- negative: the clock never advances a stage ----------------------------


def test_factory_write_checkpoint_tripwire_raises():
    with pytest.raises(FactoryPolicyError):
        factory_events.write_checkpoint("/tmp", "demo", "script", "completed", {})


def test_factory_never_calls_the_checkpoint_writer(
    state_dir, projects_dir, monkeypatch
):
    calls: list[tuple] = []

    def trap(*args, **kwargs):
        calls.append(args)
        raise AssertionError("the factory clock must never write a checkpoint")

    monkeypatch.setattr(checkpoint_module, "write_checkpoint", trap)
    monkeypatch.setattr(cli, "write_checkpoint", trap, raising=False)

    write_checkpoint_file(projects_dir, "demo", "script", "2026-12-10T00:00:00+00:00")

    assert (
        cli.main(
            [
                "--projects-dir",
                str(projects_dir),
                "factory",
                "--once",
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--projects-dir",
                str(projects_dir),
                "factory",
                "--watch-checkpoints",
                "--state-dir",
                str(state_dir),
                "--json",
            ]
        )
        == 0
    )
    assert calls == []


def test_factory_module_imports_no_checkpoint_writer_and_no_tools():
    tree = ast.parse((REPO_ROOT / "lib" / "factory_events.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(name.startswith("lib.checkpoint") for name in imported)
    assert not any(name == "tools" or name.startswith("tools.") for name in imported)


# --- emission modes ---------------------------------------------------------


def test_interval_mode_emits_one_wake_per_tick(state_dir, projects_dir):
    exit_code = cli.main(
        [
            "--projects-dir",
            str(projects_dir),
            "factory",
            "--interval",
            "0.01",
            "--count",
            "3",
            "--state-dir",
            str(state_dir),
            "--json",
        ]
    )
    assert exit_code == 0

    events = read_events(state_dir)
    assert len(events) == 3
    assert [event.ts for event in events] == sorted(event.ts for event in events)
    # Every tick carries its own clock position, so every tick is a new key.
    assert len({event.checkpoint_ts for event in events}) == 3
    assert all(event.reason == "interval" for event in events)


def test_interval_mode_reports_the_emitted_wakes(state_dir, projects_dir, capsys):
    exit_code = cli.main(
        [
            "--projects-dir",
            str(projects_dir),
            "factory",
            "--once",
            "--project",
            "demo",
            "--stage",
            "script",
            "--reason",
            "manual",
            "--state-dir",
            str(state_dir),
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["emitted_count"] == 1
    assert payload["events"][0]["project_id"] == "demo"
    assert payload["events"][0]["stage"] == "script"
    assert payload["events"][0]["reason"] == "manual"


def test_checkpoint_mode_wakes_once_per_change(state_dir, projects_dir):
    write_checkpoint_file(projects_dir, "demo", "script", "2026-12-10T00:00:00+00:00")

    first = emit_checkpoint_wakes(projects_dir=projects_dir, state_dir=state_dir)
    assert len(first) == 1
    assert first[0].project_id == "demo"
    assert first[0].stage == "script"
    assert first[0].checkpoint_ts == "2026-12-10T00:00:00+00:00"
    assert first[0].reason == "checkpoint_changed"

    # Nothing changed -> no second wake.
    assert emit_checkpoint_wakes(projects_dir=projects_dir, state_dir=state_dir) == []

    write_checkpoint_file(projects_dir, "demo", "script", "2026-12-11T00:00:00+00:00")
    second = emit_checkpoint_wakes(projects_dir=projects_dir, state_dir=state_dir)
    assert len(second) == 1
    assert second[0].checkpoint_ts == "2026-12-11T00:00:00+00:00"


def test_factory_without_a_mode_is_a_usage_error(state_dir, capsys):
    exit_code = cli.main(["factory", "--state-dir", str(state_dir), "--json"])
    assert exit_code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == "VALIDATION_ERROR"


# --- concurrency ------------------------------------------------------------


def test_concurrent_threads_lose_no_event(state_dir):
    workers, per_worker = 4, 25

    def writer(index: int) -> None:
        for item in range(per_worker):
            append_event(
                f"p{index}", "script", f"ts-{index}-{item}", "interval", state_dir=state_dir
            )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for future in [pool.submit(writer, index) for index in range(workers)]:
            future.result(timeout=60)

    events = read_events(state_dir)
    assert len(events) == workers * per_worker
    assert len({event.id for event in events}) == workers * per_worker
    assert len({event.checkpoint_ts for event in events}) == workers * per_worker


def test_concurrent_processes_lose_no_event(state_dir):
    workers, per_worker = 4, 10
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from lib.factory_events import append_event\n"
        f"state_dir = {str(state_dir)!r}\n"
        f"for index in range({per_worker}):\n"
        "    append_event('p', 'script', 'ts-%d' % index, 'interval', state_dir=state_dir)\n"
    )

    processes = [
        subprocess.Popen([sys.executable, "-c", script], cwd=str(REPO_ROOT))
        for _ in range(workers)
    ]
    for process in processes:
        assert process.wait(timeout=120) == 0

    events = read_events(state_dir)
    assert len(events) == workers * per_worker
    assert len({event.id for event in events}) == workers * per_worker


def test_an_unparseable_log_is_refused_instead_of_resetting_event_ids(state_dir):
    """Restarting at evt_000000001 would let the offset swallow every new wake."""
    from lib.factory_events import FactoryLogCorruptError, events_path

    path = events_path(state_dir)
    path.write_text("{not json}\nstill not json\n", encoding="utf-8")

    with pytest.raises(FactoryLogCorruptError):
        append_event("demo", "script", "ts-1", "interval", state_dir=state_dir)
    # Nothing was appended: the corrupt log is left for the operator to repair.
    assert path.read_text(encoding="utf-8").startswith("{not json}")
