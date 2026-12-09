"""Fixture tests for scripts/throughput_baseline.py.

The baseline is the authority for throughput claims, so its predicates and
depth handling need a fixed fixture rather than a live projects/ directory.
No network, no paid calls.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _load_baseline():
    path = PROJECT_ROOT / "scripts" / "throughput_baseline.py"
    spec = importlib.util.spec_from_file_location("throughput_baseline", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


baseline = _load_baseline()


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _event(path: Path, rows: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _project(tmp_path: Path, name: str = "demo") -> Path:
    project = tmp_path / name
    project.mkdir()
    _write(project / "project.json", {"project_id": name, "pipeline_type": "animated-explainer"})
    (project / "renders").mkdir()
    (project / "renders" / "final.mp4").write_bytes(b"x" * 100)
    _write(project / "checkpoint_compose.json", {"stage": "compose", "status": "completed"})
    _write(
        project / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": True},
    )
    return project


def test_depth_zero_dedupes_selector_cost_and_time(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "video_selector",
             "depth": None, "request_fingerprint": "fp-a"},
            {"ts": "2026-12-01T00:00:10+00:00", "event": "start", "tool": "provider_video",
             "depth": 1, "request_fingerprint": "fp-b"},
            {"ts": "2026-12-01T00:00:40+00:00", "event": "finish", "tool": "provider_video",
             "depth": 1, "success": True, "cost_usd": 0.10, "duration_s": 30,
             "cost_source": "provider_reported"},
            {"ts": "2026-12-01T00:00:41+00:00", "event": "finish", "tool": "video_selector",
             "depth": None, "success": True, "cost_usd": 0.10, "duration_s": 31,
             "cost_source": "provider_reported"},
        ],
    )

    report = baseline.build_report(tmp_path, 30, ())
    assert report["cost"]["usd_reported"] == 0.1  # not 0.2
    assert report["time"]["tool_hours"] == round(31 / 3600, 2)
    assert report["tools"]["calls_nested"] == 1
    project_row = report["projects"][0]
    assert project_row["accepted"] is True
    assert project_row["production"] is True


def test_error_events_are_terminal_not_unfinished(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t", "depth": None},
            {"ts": "2026-12-01T00:00:01+00:00", "event": "error", "tool": "t", "depth": None,
             "failure_kind": "auth", "cost_source": "unreported", "duration_s": 1},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    row = report["projects"][0]
    assert row["calls_errored"] == 1
    assert row["calls_unfinished"] == 0
    assert report["tools"]["failure_kinds"] == {"auth": 1}


def test_missing_success_is_unknown_not_failure(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t", "depth": None},
            {"ts": "2026-12-01T00:00:01+00:00", "event": "finish", "tool": "t", "depth": None,
             "duration_s": 1},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    row = report["projects"][0]
    assert row["calls_unknown"] == 1
    assert row["calls_failed"] == 0
    assert row["tool_ok_seconds"] == 0
    assert row["tool_unknown_seconds"] == 1
    assert report["tools"]["failures"] == 0


def test_duplicate_job_key_semantics(tmp_path: Path) -> None:
    """Same (fingerprint, idempotency_key) twice = duplicate; distinct = retry."""
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [{"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t", "depth": None}],
    )
    ledger = project / "artifacts" / "generation_jobs.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            [
                {"request_fingerprint": "fp", "idempotency_key": "k1", "state": "completed"},
                {"request_fingerprint": "fp", "idempotency_key": "k1", "state": "completed"},
                {"request_fingerprint": "fp2", "idempotency_key": "a", "state": "completed"},
                {"request_fingerprint": "fp2", "idempotency_key": "b", "state": "completed"},
                {"request_fingerprint": "fp3", "state": "completed"},
                {"request_fingerprint": "fp3", "state": "completed"},
            ]
        ),
        encoding="utf-8",
    )
    report = baseline.build_report(tmp_path, 30, ())
    assert report["projects"][0]["confirmed_duplicate_jobs"] == 1


def test_failure_totals_agree(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "a", "depth": None},
            {"ts": "2026-12-01T00:00:01+00:00", "event": "finish", "tool": "a", "depth": None,
             "success": False, "failure_kind": "rate_limited", "duration_s": 1},
            {"ts": "2026-12-01T00:00:02+00:00", "event": "start", "tool": "b", "depth": None},
            {"ts": "2026-12-01T00:00:03+00:00", "event": "error", "tool": "b", "depth": None,
             "failure_kind": "auth", "duration_s": 1},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    tools = report["tools"]
    assert tools["failures"] == 2
    assert tools["failure_kind_total"] == 2
    assert tools["failure_kinds"] == {"auth": 1, "rate_limited": 1}
    assert tools["partition_consistent"] is True


def test_fingerprint_reuse_is_depth_zero_only(tmp_path: Path) -> None:
    project = _project(tmp_path)
    row = {"event": "start", "tool": "t", "request_fingerprint": "same", "ts": "2026-12-01T00:00:00+00:00"}
    _event(
        project / "events.jsonl",
        [
            {**row, "depth": None},
            {**row, "depth": None},
            {**row, "depth": 1},  # nested duplicate must not count
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    assert report["projects"][0]["fingerprint_reuse_starts"] == 1
    assert report["tools"]["calls_with_fingerprint"] == 2


def test_non_boolean_human_approved_does_not_pass(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write(
        project / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": "false"},
    )
    _event(project / "events.jsonl", [{"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"}])
    report = baseline.build_report(tmp_path, 30, ())
    assert report["projects"][0]["accepted"] is False
    assert report["projects"][0]["accepted_reason"] == "publish not human-approved"