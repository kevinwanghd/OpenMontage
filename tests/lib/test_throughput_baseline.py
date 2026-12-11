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


# --- CARD-T13a: the S4 calibers ------------------------------------------

def test_report_carries_the_s4_calibers(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:30:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 1800},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())

    a_cal = report["a_caliber"]
    assert a_cal["population_size"] == 1
    assert a_cal["sum_hours_per_accepted"] == 0.5
    assert a_cal["union_hours_per_accepted"] == 0.5
    assert a_cal["delta_hours_per_accepted"] == 0.0
    assert a_cal["definition"]

    calls_title = report["calls_per_title"]
    assert calls_title["calls_per_accepted"] == 1.0
    # the total-call target is reference-only and lives inside the
    # reference block; it is never a top-level field
    assert "target_calls_per_accepted" not in calls_title
    assert calls_title["calls_target_reference"]["target_calls_per_accepted"] == 12
    assert calls_title["meets_target_caliber"] == "orchestration_waste"

    transitions = report["checkpoint_transitions"]
    assert transitions["counts"]["total"] == 0
    assert transitions["rewrite_rate"] is None
    assert transitions["protocol_transitions"] == [
        "awaiting_human->completed",
        "in_progress->completed",
    ]


def test_calls_per_title_counts_only_accepted_titles(tmp_path: Path) -> None:
    accepted = _project(tmp_path, "accepted-title")
    rejected = _project(tmp_path, "rejected-title")
    _write(
        rejected / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": False},
    )
    _event(
        accepted / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600},
        ],
    )
    _event(
        rejected / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:20:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 1200},
            {"ts": "2026-12-01T00:30:00+00:00", "event": "start", "tool": "u"},
            {"ts": "2026-12-01T00:40:00+00:00", "event": "finish", "tool": "u",
             "success": True, "duration_s": 600},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())

    calls_title = report["calls_per_title"]
    assert calls_title["calls"] == 1
    assert calls_title["calls_per_accepted"] == 1.0
    # the rejected title burned two calls: that is the waste caliber
    # (all calls / accepted titles), PRD 51.8 = 725 / 14
    assert calls_title["waste"]["calls"] == 3
    assert calls_title["waste"]["calls_per_output_all"] == 3.0


def test_asset_calls_and_orchestration_waste_are_reported(tmp_path: Path) -> None:
    """CARD-T14: the verdict is the waste caliber, not the total call count."""
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            # first write of the path: an asset
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600, "output_path": "a.mp4"},
            # same path again: waste
            {"ts": "2026-12-01T00:20:00+00:00", "event": "finish", "tool": "u",
             "success": True, "duration_s": 60, "output_path": "a.mp4"},
            # failed call: waste
            {"ts": "2026-12-01T00:30:00+00:00", "event": "finish", "tool": "v",
             "success": False, "duration_s": 60},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())

    row = report["projects"][0]
    assert row["calls_finished"] == 3
    assert row["asset_calls"] == 1

    calls_title = report["calls_per_title"]
    waste = calls_title["waste_calls"]
    assert waste["asset_calls"] == 1
    assert waste["waste"] == 2
    assert waste["waste_per_accepted"] == 2.0
    assert waste["meets_target"] is True
    assert calls_title["meets_target"] is True
    # PRD v1.16: the acceptance population is production
    assert calls_title["acceptance_population"] == "production"
    assert waste["meets_target_population"] == "production"
    # population composition travels with the headline number
    assert waste["titles_total"] == 1
    assert waste["probe_titles"] == 0
    assert waste["production_titles"] == 1
    assert waste["production_meets_target"] is True
    # the headline number is report only
    assert waste["headline_scope"] == "includes_probes_report_only"
    assert waste["headline_meets_target"] is True

    markdown = baseline.render_markdown(report, False)
    assert "orchestration waste calls per accepted" in markdown
    # the total-call row is marked reference-only and never reads as a verdict
    reference_line = next(
        line for line in markdown.splitlines() if "calls per accepted title" in line
    )
    assert "reference only" in reference_line
    # the production row carries the acceptance population
    production_line = next(
        line for line in markdown.splitlines()
        if "orchestration waste calls per accepted, production" in line
    )
    assert "acceptance = production" in production_line
    assert "meets target: yes" in production_line
    # the headline row is marked report-only (probes included)
    headline_line = next(
        line for line in markdown.splitlines()
        if "orchestration waste calls per accepted (target" in line
    )
    assert "report only" in headline_line
    assert "includes probes" in headline_line
    # the population composition is in the report next to the headline
    assert "accepted population (total / probe / production)" in markdown


def test_markdown_marks_a_failing_production_caliber(tmp_path: Path) -> None:
    """A probe-heavy population must not hide a failing production bucket."""
    production = _project(tmp_path, "real-title")
    probe = _project(tmp_path, "holopix-demo")
    # the production title burns 20 calls and produces 1 asset
    _event(
        production / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600, "output_path": "a.mp4"},
        ]
        + [
            {"ts": "2026-12-01T00:20:00+00:00", "event": "finish", "tool": "u",
             "success": False, "duration_s": 60}
            for _ in range(19)
        ],
    )
    _event(
        probe / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600, "output_path": "p.mp4"},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ("molica-*",))

    waste = report["calls_per_title"]["waste_calls"]
    assert waste["titles_total"] == 2
    assert waste["probe_titles"] == 1
    assert waste["production_titles"] == 1
    assert waste["production"]["waste_per_accepted"] == 19.0
    assert waste["production_meets_target"] is False
    # PRD v1.16: a probe-diluted headline never rescues a failing
    # production bucket - the acceptance verdict is production
    assert waste["headline_meets_target"] is True
    assert waste["headline_scope"] == "includes_probes_report_only"
    assert report["calls_per_title"]["meets_target"] is False
    assert report["calls_per_title"]["acceptance_population"] == "production"

    markdown = baseline.render_markdown(report, False)
    production_line = next(
        line for line in markdown.splitlines()
        if "orchestration waste calls per accepted, production" in line
    )
    assert "acceptance = production" in production_line
    assert "meets target: no" in production_line
    assert "19.0" in production_line
    # the headline row states how many probe titles it contains and that it
    # is report only
    headline_line = next(
        line for line in markdown.splitlines()
        if "orchestration waste calls per accepted (target" in line
    )
    assert "headline includes 1 probe title(s)" in headline_line
    assert "report only" in headline_line


def test_a_caliber_uses_the_ledger_window(tmp_path: Path) -> None:
    """The A window must be the accepted ledger window when a ledger exists.

    CARD-T13a froze "口径与 accepted 账本窗口一致": a title whose events run
    outside the ledger's accepted_at span is clipped, and the report says
    which window it used.
    """
    from lib.acceptance_ledger import (
        AcceptanceEntry,
        AcceptanceLedger,
        idempotency_key,
    )

    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            # one 30-minute session on 2026-12-01, far from the ledger window
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:30:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 1800},
        ],
    )
    ledger = AcceptanceLedger(tmp_path)
    entry = AcceptanceEntry(
        project_id="demo",
        render_sha256="a" * 64,
        accepted_at="2026-12-10T00:00:00+00:00",
        idempotency_key=idempotency_key("demo", "a" * 64, "accepted-v1"),
    )
    ledger.append(entry)

    report = baseline.build_report(tmp_path, 30, ())
    a_cal = report["a_caliber"]
    assert a_cal["window_basis"] == "ledger"
    assert a_cal["window_start"] == "2026-12-10T00:00:00+00:00"
    assert a_cal["window_end"] == "2026-12-10T00:00:00+00:00"
    # the session lies outside the ledger window: the unclipped sum still
    # reports it, the within-window view shows it clipped away
    assert a_cal["sum_hours_per_accepted"] == 0.5
    assert (a_cal["within_window"] or {}).get("sum_hours_per_accepted") == 0.0
    assert report["acceptance_ledger"]["present"] is True


def test_rewrite_rate_excludes_protocol_transitions(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write(
        project / "history" / "checkpoint_scene_plan_20261201T000000.json",
        {"stage": "scene_plan", "status": "awaiting_human", "timestamp": "2026-12-01T00:00:00+00:00"},
    )
    _write(
        project / "checkpoint_scene_plan.json",
        {"stage": "scene_plan", "status": "completed", "timestamp": "2026-12-01T00:10:00+00:00"},
    )
    _event(project / "events.jsonl", [{"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"}])
    report = baseline.build_report(tmp_path, 30, ())
    transitions = report["checkpoint_transitions"]
    assert transitions["counts"]["protocol"] == 1
    assert transitions["counts"]["rewrite"] == 0
    assert transitions["rewrite_rate"] == 0.0
    assert transitions["meets_target"] is True


def test_default_target_per_day_is_the_prd_target(tmp_path: Path) -> None:
    """PRD §6.1: 14 accepted titles/day, not the old 82 default."""
    assert baseline.DEFAULT_TARGET_PER_DAY == 14.0
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    assert report["storage"]["target_per_day"] == 14.0
    assert report["storage"]["target_per_day_source"] == "default"


def test_target_per_day_source_is_reported(tmp_path: Path, capsys) -> None:
    """The report states which target rate it used and where it came from."""
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600},
        ],
    )
    assert baseline.main(["--projects-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "target rate used" in out
    assert "14.0/day (source: default)" in out

    assert baseline.main(["--projects-dir", str(tmp_path), "--target-per-day", "20"]) == 0
    out = capsys.readouterr().out
    assert "20.0/day (source: cli)" in out


def test_report_never_recommends_backfill(tmp_path: Path, capsys) -> None:
    """PRD §1.2: no historical backfill - the report must not suggest it."""
    project = _project(tmp_path)
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
             "success": True, "duration_s": 600},
        ],
    )
    report = baseline.build_report(tmp_path, 30, ())
    assert "accept --backfill" not in json.dumps(report, ensure_ascii=False)
    assert "PRD §1.2" in report["acceptance_ledger"]["note"]

    assert baseline.main(["--projects-dir", str(tmp_path)]) == 0
    captured = capsys.readouterr()
    assert "accept --backfill" not in captured.out
    assert "accept --backfill" not in captured.err
    assert "PRD §1.2" in captured.err
