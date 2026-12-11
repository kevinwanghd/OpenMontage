"""Fixture tests for scripts/throughput_baseline.py.

The baseline is the authority for throughput claims, so its predicates and
depth handling need a fixed fixture rather than a live projects/ directory.
No network, no paid calls.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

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


def _project(tmp_path: Path, name: str = "demo", pipeline: str = "animated-explainer") -> Path:
    project = tmp_path / name
    project.mkdir()
    _write(project / "project.json", {"project_id": name, "pipeline_type": pipeline})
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


# --- CARD-T20: the cap formula (PRD §3.5) ---------------------------------

def test_cap_formula_arithmetic_reproduces_the_prd_calibration() -> None:
    """The arithmetic of PRD §3.1's own check.

    C=1, u=2.63%, A=1.611 h -> T = 1 × 0.0263 × 24 / 1.611 = 0.392 accepted/day.
    This is the *formula* check only - the regression hook for the numbers the
    script really feeds in is
    ``test_cap_formula_on_the_production_path_reproduces_the_measured_rate``.
    """
    from lib import throughput_cap as cap

    verdict = cap.cap_verdict(
        concurrency=1,
        u_measured_accepted_population=0.0263,
        a_sum_hours=1.611,
        window="event:calibration",
    )
    # C=1: the fold is the identity, so u is the measured same-population value
    assert verdict["u"] == 0.0263
    assert verdict["u_source"] == "fold_from_accepted_population_uniform_sessions"
    assert round(verdict["T"], 3) == 0.392
    assert verdict["capped"] is True
    assert verdict["target_per_day"] == 14.0


def test_u_fold_turns_the_population_value_into_a_single_session_ratio() -> None:
    """u must not be the population utilization at C > 1 (PRD §3.1)."""
    from lib import throughput_cap as cap

    folded = cap.fold_union_utilization(0.0263, 4)
    assert folded < 0.0263
    assert folded == pytest.approx(1.0 - (1.0 - 0.0263) ** 0.25, abs=1e-12)
    # C=1 is the identity
    assert cap.fold_union_utilization(0.0263, 1) == 0.0263


def _session_rows(start: datetime, seconds: int, step: int = 600) -> list[dict]:
    """One continuous session, sampled every ``step`` seconds.

    The samples stay under the 30-minute session gap, so the session never
    splits; the span is therefore ``seconds`` (+1 s for the last finish event).
    """
    rows: list[dict] = []
    offsets = list(range(0, seconds, step)) + [seconds]
    for offset in offsets:
        stamp = start + timedelta(seconds=offset)
        rows.append({"ts": stamp.isoformat(), "event": "start", "tool": "t"})
        rows.append({
            "ts": (stamp + timedelta(seconds=1)).isoformat(),
            "event": "finish",
            "tool": "t",
            "success": True,
            "duration_s": 1,
        })
    return rows


def _prd_baseline_fixture(tmp_path: Path) -> None:
    """Rebuild the PRD baseline shape: 14 accepted titles over 35.74 days.

    The accepted titles carry the PRD's A (0.7864 h each). One failed title
    burns the extra hours that make the all-activity union a *different*
    population from the accepted one - the 2026-12-11 baseline had 22.56 h of
    union activity against 11.01 h of accepted-title activity, and dividing
    across those two populations overstated T by 2.05x.
    """
    titles = 14
    window_seconds = int(round(35.74 * 86400))
    session_seconds = 2832
    first = datetime(2026, 11, 1, tzinfo=timezone.utc)
    span = window_seconds - session_seconds
    for index in range(titles):
        project = _project(tmp_path, f"title-{index:02d}")
        start = first + timedelta(seconds=index * span / (titles - 1))
        _event(project / "events.jsonl", _session_rows(start, session_seconds))

    failed = _project(tmp_path, "failed-title")
    _write(
        failed / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": False},
    )
    _event(
        failed / "events.jsonl",
        _session_rows(first + timedelta(days=10), 12 * 3600),
    )


def test_cap_formula_on_the_production_path_reproduces_the_measured_rate(
    tmp_path: Path,
) -> None:
    """The regression hook: the numbers the script really feeds in.

    u and A share one population (the accepted titles), so at C=1 the formula
    collapses to the measured accepted/day - 0.392 on the PRD baseline shape.
    A u taken from the whole-activity union would instead report 0.81.
    """
    _prd_baseline_fixture(tmp_path)
    report = baseline.build_report(tmp_path, 30, (), concurrency=1)
    cap_block = report["cap"]

    assert report["throughput"]["accepted_per_day"] == 0.392
    assert cap_block["A"] == pytest.approx(2833 / 3600.0, abs=1e-4)
    assert cap_block["u_source"] == "fold_from_accepted_population_uniform_sessions"

    # u is measured on the accepted population, not on the whole activity
    assert cap_block["u_measured_accepted_population"] == pytest.approx(
        report["a_caliber"]["within_window"]["sum_hours_total"]
        / (cap_block["window"]["days"] * 24.0),
        abs=1e-6,
    )
    assert cap_block["u_measured_union"] > cap_block["u_measured_accepted_population"]

    # C=1: the fold is the identity and T collapses to the measured rate
    assert cap_block["u"] == pytest.approx(
        cap_block["u_measured_accepted_population"], abs=1e-6
    )
    assert round(cap_block["T"], 3) == 0.392
    assert cap_block["T"] == pytest.approx(
        report["throughput"]["accepted_per_day"], abs=1e-3
    )
    assert cap_block["capped"] is True
    # the honest target: min(agent wall clock 0.39, human capacity 17.14)
    assert cap_block["suggested_target"] == 0.39


def test_cap_formula_at_c4_is_self_consistent_with_the_u_fold(tmp_path: Path) -> None:
    """C=4: u is the folded same-population value and T follows from it."""
    _prd_baseline_fixture(tmp_path)
    report = baseline.build_report(tmp_path, 30, (), concurrency=4)
    cap_block = report["cap"]

    population = cap_block["u_measured_accepted_population"]
    assert cap_block["u"] == pytest.approx(1.0 - (1.0 - population) ** 0.25, abs=1e-6)
    # the union of 4 equally active sessions is the measured population value
    assert 1.0 - (1.0 - cap_block["u"]) ** 4 == pytest.approx(population, abs=1e-6)
    assert cap_block["T"] == pytest.approx(
        4 * cap_block["u"] * 24 / cap_block["A"], abs=1e-3
    )
    assert cap_block["suggested_target"] == 0.39
    # the old cross-population feed (all-activity union over accepted-only A)
    # would have reported ~0.83; the same-population feed does not
    assert cap_block["T"] < 0.5


def _two_day_fixture(tmp_path: Path) -> None:
    """Two accepted titles, one 10-minute session each, one day apart.

    The window spans both days, so the union utilization is well below 100%
    (a single title alone would fill its own window and read as 100%).
    """
    for name, day in (("title-a", 1), ("title-b", 2)):
        project = _project(tmp_path, name)
        _event(
            project / "events.jsonl",
            [
                {"ts": f"2026-12-0{day}T00:00:00+00:00", "event": "start", "tool": "t"},
                {"ts": f"2026-12-0{day}T00:10:00+00:00", "event": "finish", "tool": "t",
                 "success": True, "duration_s": 600},
            ],
        )


def test_report_exposes_the_cap_formula(tmp_path: Path) -> None:
    """The four quantities and the verdict are in the report, not only in logs."""
    _two_day_fixture(tmp_path)
    report = baseline.build_report(tmp_path, 30, ())
    cap_block = report["cap"]

    assert cap_block["formula"] == "T = C × u × 24 / A ; capped = (T < 14)"
    assert cap_block["C"] == 4  # PRD §3.4 target configuration
    assert cap_block["C_source"] == "config"
    # A = sum caliber: one 10-minute session per accepted title
    assert cap_block["A"] == pytest.approx(10 / 60.0, abs=1e-4)
    assert cap_block["A_caliber"].startswith("sum")
    # u is measured on the same population as A (the two accepted titles),
    # not on the whole activity
    assert cap_block["u_source"] == "fold_from_accepted_population_uniform_sessions"
    assert cap_block["u_measured_accepted_population"] == pytest.approx(
        report["a_caliber"]["within_window"]["sum_hours_total"]
        / (cap_block["window"]["days"] * 24.0),
        abs=1e-6,
    )
    assert cap_block["u"] == pytest.approx(
        1.0 - (1.0 - cap_block["u_measured_accepted_population"]) ** 0.25, abs=1e-6
    )
    assert cap_block["u"] < cap_block["u_measured_accepted_population"]
    # the all-activity union stays a diagnostic value
    assert cap_block["u_measured_union"] == pytest.approx(1200 / 87000.0, abs=1e-6)
    assert "不进主模型" in cap_block["u_measured_union_note"]
    assert cap_block["T"] == round(cap_block["C"] * cap_block["u"] * 24 / cap_block["A"], 4)
    assert cap_block["capped"] is True
    # C/u/A all come from the same window
    assert cap_block["window"]["basis"] == "event"
    assert cap_block["window"]["id"].startswith("event:")

    markdown = baseline.render_markdown(report, False)
    assert "封顶算式" in markdown
    assert "需重新封顶" in markdown
    assert "capped = (T < 14)" in markdown
    assert "目标变更需用户拍板" in markdown


def test_human_capacity_follows_the_prd_formulas() -> None:
    """PRD §5 / §9.5 / §9.6: 5 gates = 7 min per title, 9 gates = 13 min."""
    from lib import throughput_cap as cap

    five = cap.human_capacity(cap.GATES_FIVE)
    assert five["minutes_per_title"] == 7.0
    assert five["capacity_per_day"] == 17.14  # 120 min / 7 min
    nine = cap.human_capacity(cap.GATES_NINE)
    assert nine["minutes_per_title"] == 13.0  # 9×1 + ceil(9/5)×2
    assert nine["capacity_per_day"] == 9.23  # 120 min / 13 min


def test_capped_run_appends_one_revision_and_is_idempotent(
    tmp_path: Path, capsys
) -> None:
    """CARD-T20: capped=true appends a suggestion; the same run twice does not."""
    projects = tmp_path / "projects"
    projects.mkdir()
    _two_day_fixture(projects)
    revisions = tmp_path / "cap" / "revisions.jsonl"

    argv = [
        "--projects-dir", str(projects),
        "--revisions-out", str(revisions),
    ]
    assert baseline.main(argv) == 0
    capsys.readouterr()

    lines = [line for line in revisions.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    record = json.loads(lines[0])
    for field in (
        "ts", "C", "u", "A", "T", "capped", "window",
        "suggested_target", "suggested_human_capacity", "suggested_quota_note",
    ):
        assert field in record
    assert record["capped"] is True
    assert record["C"] == 4
    assert record["suggested_human_capacity"] == 17.14
    assert "配额" in record["suggested_quota_note"]

    # same inputs again -> no second record (J6 idempotency)
    assert baseline.main(argv) == 0
    capsys.readouterr()
    lines = [line for line in revisions.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1


def test_uncapped_run_appends_no_revision(tmp_path: Path, capsys) -> None:
    """capped=false -> the ledger stays empty (CARD-T20 acceptance 3)."""
    projects = tmp_path / "projects"
    projects.mkdir()
    _two_day_fixture(projects)
    revisions = tmp_path / "cap" / "revisions.jsonl"

    assert baseline.main([
        "--projects-dir", str(projects),
        "--revisions-out", str(revisions),
        "--session-utilization", "0.5",
    ]) == 0
    capsys.readouterr()
    # 4 × 0.5 × 24 / 1.0 = 48 accepted/day -> not capped
    assert not revisions.exists()


def test_revision_ledger_is_append_only_and_outside_projects(tmp_path: Path) -> None:
    """The suggestion ledger lives in .state/, never inside projects/."""
    from lib import throughput_cap as cap

    target = tmp_path / ".state" / "cap" / "revisions.jsonl"
    record = {
        "ts": "2026-12-11T00:00:00+00:00",
        "C": 4, "u": 0.02, "A": 1.0, "T": 1.9, "capped": True, "window": "event:x",
        "suggested_target": 1.9, "suggested_human_capacity": 17.14,
        "suggested_quota_note": "n/a",
        "dedupe_key": "abc123",
    }
    first = cap.record_revision(target, record)
    assert first["appended"] is True
    second = cap.record_revision(target, record)
    assert second["appended"] is False
    assert second["reason"].startswith("duplicate")
    assert len(target.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_default_revisions_path_is_under_state() -> None:
    from lib import throughput_cap as cap

    path = cap.default_revisions_path()
    assert path.name == "revisions.jsonl"
    assert path.parent.name == "cap"
    assert path.parent.parent.name == ".state"


# --- CARD-T18 / S2: report calibers ---------------------------------------

def test_pipeline_split_separates_five_gate_and_short_drama(tmp_path: Path) -> None:
    """PRD §9.6-3: the 5-gate and short-drama rows never merge into 14/day."""
    cinematic = _project(tmp_path, "film", pipeline="cinematic")
    explainer = _project(tmp_path, "explainer", pipeline="animated-explainer")
    drama = _project(tmp_path, "drama", pipeline="short-drama")
    other = _project(tmp_path, "motion", pipeline="animation")
    for project in (cinematic, explainer, drama, other):
        _event(
            project / "events.jsonl",
            [
                {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
                {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
                 "success": True, "duration_s": 600},
            ],
        )

    report = baseline.build_report(tmp_path, 30, ())
    split = report["pipeline_split"]
    buckets = {bucket["label"]: bucket for bucket in split["buckets"]}

    five = buckets["5 门（cinematic + animated-explainer）"]
    assert five["accepted"] == 2
    assert five["gates"] == 5
    drama_bucket = buckets["short-drama（9 门）"]
    assert drama_bucket["accepted"] == 1
    assert drama_bucket["gates"] == 9
    other_bucket = buckets["其他流水线"]
    assert other_bucket["accepted"] == 1

    # the totals are a sum, and they say so
    assert split["totals"]["accepted"] == 4
    assert "勿当作 14/天" in split["totals_note"]

    markdown = baseline.render_markdown(report, False)
    assert "按流水线分列" in markdown
    assert "5 门（cinematic + animated-explainer）" in markdown
    assert "short-drama（9 门）" in markdown
    assert "合计值，勿当作 14/天 目标的达成度" in markdown


def test_tool_hours_calibers_report_full_and_accepted_only(tmp_path: Path) -> None:
    """PRD §6.1: the full caliber is the acceptance caliber, both are shown."""
    accepted = _project(tmp_path, "accepted-title")
    failed = _project(tmp_path, "failed-title")
    _write(
        failed / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": False},
    )
    for project in (accepted, failed):
        _event(
            project / "events.jsonl",
            [
                {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
                {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
                 "success": True, "duration_s": 3600},
            ],
        )

    report = baseline.build_report(tmp_path, 30, ())
    calibers = report["tool_hours_calibers"]

    assert calibers["acceptance_caliber"] == "full"
    assert calibers["accepted_denominator"] == 1
    # full caliber counts the failed title's tool time too
    assert calibers["tool_ok_hours_total_all_projects"] == 2.0
    assert calibers["tool_ok_hours_total_accepted_only"] == 1.0
    assert calibers["tool_ok_hours_per_accepted_full"] == 2.0
    assert calibers["tool_ok_hours_per_accepted_accepted_only"] == 1.0
    assert "验收口径" in calibers["definition_full"]
    assert "仅参考" in calibers["definition_accepted_only"]

    definitions = json.dumps(report["definitions"], ensure_ascii=False)
    assert "tool_ok_hours_per_accepted_full" in definitions
    assert "tool_ok_hours_per_accepted_accepted_only" in definitions

    markdown = baseline.render_markdown(report, False)
    assert "工具工时两口径" in markdown
    assert "tool_ok_hours_per_accepted_full" in markdown
    assert "tool_ok_hours_per_accepted_accepted_only" in markdown


def test_legacy_tool_hours_field_is_removed(tmp_path: Path) -> None:
    """The old name pointed at the reference caliber (0.38 h) - it is gone.

    ``throughput.tool_ok_hours_per_accepted`` was the accepted-only caliber
    under a name that read like the acceptance caliber. Reading it by the old
    name is exactly the "change the caliber and claim the target" trap, so the
    field is removed and the migration is spelled out in ``definitions``.
    """
    accepted = _project(tmp_path, "accepted-title")
    failed = _project(tmp_path, "failed-title")
    _write(
        failed / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": False},
    )
    for project in (accepted, failed):
        _event(
            project / "events.jsonl",
            [
                {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
                {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t",
                 "success": True, "duration_s": 3600},
            ],
        )

    report = baseline.build_report(tmp_path, 30, ())
    assert "tool_ok_hours_per_accepted" not in report["throughput"]

    calibers = report["tool_hours_calibers"]
    assert calibers["acceptance_caliber"] == "full"
    assert calibers["tool_ok_hours_per_accepted_full"] == 2.0
    assert calibers["tool_ok_hours_per_accepted_accepted_only"] == 1.0
    assert "已删除" in report["definitions"]["tool_hours_calibers"]
    assert "tool_hours_calibers" in report["definitions"]["tool_hours_calibers"]

    markdown = baseline.render_markdown(report, False)
    row = next(
        line for line in markdown.splitlines()
        if line.startswith("| successful tool hours per accepted")
    )
    # the row points at the acceptance caliber, never at the reference number
    assert "0.38" not in row
    assert "验收口径" in row
    assert "tool_ok_hours_per_accepted_full" in markdown
