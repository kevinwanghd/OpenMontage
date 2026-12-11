"""Fixture tests for the S4 throughput calibers (CARD-T13a).

The A caliber, the calls-per-title metric and the protocol/non-protocol
transition split are what S4 is judged against, so each one gets a fixed
fixture instead of a live ``projects/`` directory. No network, no paid calls.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from lib import throughput_metrics as metrics  # noqa: E402


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _event(path: Path, rows: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _title(
    project_id: str,
    spans: list[tuple[str, str]],
    calls_finished: int = 0,
    *,
    asset_calls: int = 0,
    series_root: str | None = None,
    series_size: int = 1,
    is_probe: bool = False,
) -> metrics.TitleWindow:
    return metrics.TitleWindow(
        project_id=project_id,
        spans=tuple((_ts(start), _ts(end)) for start, end in spans),
        calls_finished=calls_finished,
        asset_calls=asset_calls,
        series_root=series_root,
        series_size=series_size,
        is_probe=is_probe,
    )


def _finish(output_path: str | None = None, *, success: bool = True, depth: int | None = 0) -> dict:
    """One depth-0 finish event, as the scanner sees it."""
    event = {"event": "finish", "depth": depth, "success": success}
    if output_path is not None:
        event["output_path"] = output_path
    return event


# --- A caliber ------------------------------------------------------------

def test_a_sum_caliber_charges_overlapping_titles_separately() -> None:
    """sum caliber counts the overlap twice, union caliber once."""
    titles = [
        _title("a", [("2026-12-01T00:00:00+00:00", "2026-12-01T01:00:00+00:00")], calls_finished=20),
        _title("b", [("2026-12-01T00:30:00+00:00", "2026-12-01T01:30:00+00:00")], calls_finished=27),
    ]
    report = metrics.a_caliber(titles, gap_minutes=30)

    assert report["sum_hours_per_accepted"] == 1.0      # (1.0 + 1.0) / 2
    assert report["union_hours_total"] == 1.5           # 00:00 -> 01:30 merged
    assert report["union_hours_per_accepted"] == 0.75
    assert report["delta_hours_per_accepted"] == 0.25
    assert report["delta_explanation"]
    assert report["sum_hours_total"] == 2.0


def test_a_caliber_window_clips_sessions() -> None:
    titles = [
        _title("a", [("2026-11-01T00:00:00+00:00", "2026-11-01T01:00:00+00:00")]),
    ]
    window = (_ts("2026-12-01T00:00:00+00:00"), _ts("2026-12-02T00:00:00+00:00"))
    report = metrics.a_caliber(titles, gap_minutes=30, window=window, window_basis="ledger")

    # the session is entirely before the window: the unclipped caliber keeps
    # it, the in-window caliber does not
    assert report["sum_hours_per_accepted"] == 1.0
    assert report["within_window"]["sum_hours_per_accepted"] == 0.0
    assert report["within_window"]["titles_clipped"] == 1
    assert report["window_basis"] == "ledger"
    assert report["window_start"] == "2026-12-01T00:00:00+00:00"


def test_a_caliber_target_is_reported() -> None:
    titles = [_title("a", [("2026-12-01T00:00:00+00:00", "2026-12-01T00:30:00+00:00")])]
    report = metrics.a_caliber(titles, gap_minutes=30)
    assert report["target_hours_per_accepted"] == 1.40
    assert report["meets_target"] is True


# --- calls per title ------------------------------------------------------

def test_calls_per_title_uses_accepted_titles_only() -> None:
    titles = [
        _title("a", [], calls_finished=23, asset_calls=12),
        _title("b", [], calls_finished=24, asset_calls=13),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2, all_projects_calls=104)

    assert report["calls_per_accepted"] == 23.5
    # the total-call target is NOT a top-level field: pairing the headline
    # total with a target would read as a verdict
    assert "target_calls_per_accepted" not in report
    # CARD-T14: the verdict is the waste caliber, not the total call count
    assert report["waste_calls"]["waste"] == 22
    assert report["waste_calls"]["waste_per_accepted"] == 11.0
    assert report["meets_target"] is True
    assert report["meets_target_caliber"] == "orchestration_waste"
    # the total call count keeps a reference status, never the verdict
    assert report["calls_target_reference"]["target_calls_per_accepted"] == 12
    assert report["calls_target_reference"]["calls_per_accepted"] == 23.5
    assert report["calls_target_reference"]["meets_target"] is False
    assert "reference" in report["calls_target_reference"]["note"]
    # failure waste is a separate number
    assert report["waste"]["calls_per_output_all"] == 52.0


def test_total_call_target_is_not_a_top_level_field() -> None:
    """A reader must not be able to pair the headline total with a target."""
    titles = [_title("a", [], calls_finished=24, asset_calls=20)]
    report = metrics.calls_per_title(titles, accepted_count=1)

    assert "target_calls_per_accepted" not in report
    assert report["meets_target_caliber"] == "orchestration_waste"
    # the total call count is over its reference target...
    assert report["calls_per_accepted"] == 24.0
    assert report["calls_target_reference"]["meets_target"] is False
    # ...while the acceptance caliber (waste) is under target
    assert report["waste_calls"]["waste_per_accepted"] == 4.0
    assert report["meets_target"] is True


def test_probe_dilution_is_visible_in_the_population_fields() -> None:
    """The headline average carries the population that produced it."""
    titles = [
        _title("real", [], calls_finished=30, asset_calls=10),
        _title("probe", [], calls_finished=5, asset_calls=5, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    waste_calls = report["waste_calls"]
    assert waste_calls["titles_total"] == 2
    assert waste_calls["probe_titles"] == 1
    assert waste_calls["production_titles"] == 1
    # headline: 20 waste over 2 accepted titles -> under target
    assert waste_calls["waste_per_accepted"] == 10.0
    # production: 20 waste over 1 production title -> over target
    assert waste_calls["production"]["waste_per_accepted"] == 20.0
    assert waste_calls["production_meets_target"] is False


def test_acceptance_population_is_production() -> None:
    """PRD v1.16: the verdict is decided on the production population."""
    titles = [
        _title("real", [], calls_finished=30, asset_calls=10),
        _title("probe", [], calls_finished=5, asset_calls=5, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    assert report["acceptance_population"] == "production"
    assert report["waste_calls"]["meets_target_population"] == "production"


def test_headline_pass_does_not_rescue_a_failing_production_bucket() -> None:
    """A probe-diluted headline is report only — the verdict is production."""
    titles = [
        # production title: 20 waste per title -> over the 12 target
        _title("real", [], calls_finished=30, asset_calls=10),
        # cheap probes dilute the headline below the target
        _title("probe-1", [], calls_finished=5, asset_calls=5, is_probe=True),
        _title("probe-2", [], calls_finished=5, asset_calls=5, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=3)

    waste_calls = report["waste_calls"]
    # headline: 20 waste over 3 accepted titles -> under target
    assert waste_calls["waste_per_accepted"] == 6.67
    assert waste_calls["headline_meets_target"] is True
    assert waste_calls["headline_scope"] == "includes_probes_report_only"
    # production: 20 waste over 1 production title -> over target
    assert waste_calls["production"]["waste_per_accepted"] == 20.0
    assert waste_calls["production_meets_target"] is False
    # the acceptance verdict follows production, not the diluted headline
    assert report["meets_target"] is False


def test_production_meets_target_is_true_when_production_is_under_target() -> None:
    titles = [
        _title("real", [], calls_finished=10, asset_calls=8),
        _title("probe", [], calls_finished=40, asset_calls=20, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    waste_calls = report["waste_calls"]
    assert waste_calls["production_titles"] == 1
    assert waste_calls["production"]["waste_per_accepted"] == 2.0
    assert waste_calls["production_meets_target"] is True
    # the verdict follows the production bucket
    assert report["meets_target"] is True


def test_production_bucket_without_titles_is_not_a_pass() -> None:
    """No production title means the production caliber was never measured."""
    titles = [_title("probe", [], calls_finished=5, asset_calls=5, is_probe=True)]
    report = metrics.calls_per_title(titles, accepted_count=1)

    waste_calls = report["waste_calls"]
    assert waste_calls["production_titles"] == 0
    assert waste_calls["production_meets_target"] is False
    # an empty production bucket is never a pass at the top level either
    assert report["meets_target"] is False
    assert report["acceptance_population"] == "production"


def test_production_under_target_passes_the_top_level_verdict() -> None:
    titles = [
        _title("real-1", [], calls_finished=10, asset_calls=8),
        _title("real-2", [], calls_finished=12, asset_calls=9),
        _title("probe", [], calls_finished=40, asset_calls=20, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=3)

    waste_calls = report["waste_calls"]
    # production: (2 + 3) waste over 2 production titles -> 2.5
    assert waste_calls["production"]["waste_per_accepted"] == 2.5
    assert waste_calls["production_meets_target"] is True
    assert report["meets_target"] is True


# --- CARD-T14: orchestration waste calls ---------------------------------

def test_failed_call_is_waste_not_an_asset() -> None:
    """A failed call produced nothing: it is waste."""
    events = [
        _finish("a.mp4", success=False),
        _finish("b.mp4"),
    ]
    assert metrics.count_asset_calls(events) == 1

    title = _title("a", [], calls_finished=2, asset_calls=1)
    report = metrics.calls_per_title([title], accepted_count=1)
    assert report["waste_calls"]["asset_calls"] == 1
    assert report["waste_calls"]["waste"] == 1


def test_duplicate_output_path_is_waste() -> None:
    """The same path written twice: only the first write is an asset."""
    events = [
        _finish("a.mp4"),
        _finish("a.mp4"),
    ]
    assert metrics.count_asset_calls(events) == 1

    title = _title("a", [], calls_finished=2, asset_calls=1)
    report = metrics.calls_per_title([title], accepted_count=1)
    assert report["waste_calls"]["waste"] == 1


def test_success_without_output_path_is_waste() -> None:
    """A successful call that wrote nothing is waste."""
    events = [
        _finish(None),
        _finish(""),
    ]
    assert metrics.count_asset_calls(events) == 0

    title = _title("a", [], calls_finished=2, asset_calls=0)
    report = metrics.calls_per_title([title], accepted_count=1)
    assert report["waste_calls"]["waste"] == 2
    assert report["waste_calls"]["waste_per_accepted"] == 2.0


def test_distinct_output_paths_are_assets() -> None:
    """Two different paths are two assets."""
    events = [
        _finish("a.mp4"),
        _finish("b.mp4"),
    ]
    assert metrics.count_asset_calls(events) == 2

    title = _title("a", [], calls_finished=2, asset_calls=2)
    report = metrics.calls_per_title([title], accepted_count=1)
    assert report["waste_calls"]["waste"] == 0
    assert report["waste_calls"]["meets_target"] is True


def test_nested_calls_are_not_assets() -> None:
    """A selector's nested provider call is not a depth-0 asset."""
    events = [
        _finish("a.mp4", depth=1),
        _finish("b.mp4", depth=0),
    ]
    assert metrics.count_asset_calls(events) == 1


def test_waste_per_accepted_aggregates_and_splits_production() -> None:
    titles = [
        _title("real", [], calls_finished=10, asset_calls=2),
        _title("probe", [], calls_finished=20, asset_calls=15, is_probe=True),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    waste_calls = report["waste_calls"]
    assert waste_calls["asset_calls"] == 17
    assert waste_calls["waste"] == 13
    assert waste_calls["waste_per_accepted"] == 6.5
    assert waste_calls["target_waste_per_accepted"] == 12.0
    # production excludes probes: 8 waste over 1 production title
    assert waste_calls["production"]["titles"] == 1
    assert waste_calls["production"]["waste"] == 8
    assert waste_calls["production"]["waste_per_accepted"] == 8.0
    assert waste_calls["standalone"]["waste_per_accepted"] == 6.5
    assert waste_calls["series"]["titles"] == 0


def test_top_level_meets_target_follows_waste_not_total_calls() -> None:
    """The total call count is over target; the waste is not."""
    titles = [
        _title("a", [], calls_finished=23, asset_calls=22),
        _title("b", [], calls_finished=24, asset_calls=23),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    assert report["calls_per_accepted"] == 23.5
    assert report["waste_calls"]["waste_per_accepted"] == 1.0
    assert report["meets_target"] is True
    assert report["calls_target_reference"]["meets_target"] is False


def test_top_level_meets_target_fails_when_waste_exceeds_target() -> None:
    titles = [
        _title("a", [], calls_finished=23, asset_calls=0),
        _title("b", [], calls_finished=24, asset_calls=0),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2)

    assert report["waste_calls"]["waste_per_accepted"] == 23.5
    assert report["meets_target"] is False


def test_calls_per_title_splits_series_from_standalone() -> None:
    titles = [
        _title("ep-01", [], calls_finished=10, series_root="series", series_size=3),
        _title("ep-02", [], calls_finished=11, series_root="series", series_size=3),
        _title("solo", [], calls_finished=30),
    ]
    report = metrics.calls_per_title(titles, accepted_count=3, all_projects_calls=51)

    assert report["series"]["titles"] == 2
    assert report["series"]["calls_per_title"] == 10.5
    assert report["standalone"]["titles"] == 1
    assert report["standalone"]["calls_per_title"] == 30.0
    # the headline number stays over every accepted title
    assert report["calls_per_accepted"] == 17.0


def test_calls_per_title_separates_probes_from_production() -> None:
    titles = [
        _title("probe", [], calls_finished=2, is_probe=True),
        _title("real", [], calls_finished=20),
    ]
    report = metrics.calls_per_title(titles, accepted_count=2, all_projects_calls=22)
    assert report["calls_per_accepted"] == 11.0
    assert report["production"]["titles"] == 1
    assert report["production"]["calls_per_title"] == 20.0


# --- transitions ----------------------------------------------------------

def test_transition_classification() -> None:
    assert metrics.classify_transition("in_progress", "completed") == "protocol"
    assert metrics.classify_transition("awaiting_human", "completed") == "protocol"
    assert metrics.classify_transition("in_progress", "failed") == "failure"
    assert metrics.classify_transition("completed", "failed") == "failure"
    assert metrics.classify_transition("completed", "completed") == "rewrite"
    assert metrics.classify_transition("failed", "completed") == "rewrite"


def test_checkpoint_transitions_read_history(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    project.mkdir()
    _write(project / "project.json", {"project_id": "demo", "pipeline_type": "animated-explainer"})

    # scene_plan was written twice: the first version was completed, then
    # re-run (rewrite). proposal_packet went the protocol way.
    _write(
        project / "history" / "checkpoint_scene_plan_20261201T000000.json",
        {"stage": "scene_plan", "status": "completed", "timestamp": "2026-12-01T00:00:00+00:00"},
    )
    _write(
        project / "checkpoint_scene_plan.json",
        {"stage": "scene_plan", "status": "completed", "timestamp": "2026-12-01T01:00:00+00:00"},
    )
    _write(
        project / "history" / "checkpoint_proposal_packet_20261201T000000.json",
        {"stage": "proposal_packet", "status": "awaiting_human", "timestamp": "2026-12-01T00:00:00+00:00"},
    )
    _write(
        project / "checkpoint_proposal_packet.json",
        {"stage": "proposal_packet", "status": "completed", "timestamp": "2026-12-01T00:30:00+00:00"},
    )

    report = metrics.checkpoint_transitions([("demo", project)])

    assert report["counts"]["protocol"] == 1
    assert report["counts"]["failure"] == 0
    assert report["counts"]["rewrite"] == 1
    assert report["counts"]["total"] == 2
    assert report["rewrite_rate"] == 0.5
    assert report["meets_target"] is False
    assert report["by_transition"] == {
        "awaiting_human->completed": 1,
        "completed->completed": 1,
    }


def test_failed_stage_is_a_failure_not_a_rewrite(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    project.mkdir()
    # the stage failed and was redone: the redo is a rewrite, the failure
    # itself only becomes a transition when it is the *target* of one
    _write(
        project / "history" / "checkpoint_assets_20261201T000000.json",
        {"stage": "assets", "status": "completed", "timestamp": "2026-12-01T00:00:00+00:00"},
    )
    _write(
        project / "history" / "checkpoint_assets_20261201T000500.json",
        {"stage": "assets", "status": "failed", "timestamp": "2026-12-01T00:05:00+00:00"},
    )
    _write(
        project / "checkpoint_assets.json",
        {"stage": "assets", "status": "completed", "timestamp": "2026-12-01T00:10:00+00:00"},
    )
    report = metrics.checkpoint_transitions([("demo", project)])
    assert report["counts"]["failure"] == 1   # completed -> failed
    assert report["counts"]["rewrite"] == 1   # failed -> completed (the redo)
    assert report["counts"]["protocol"] == 0
    assert report["counts"]["total"] == 2


# --- project helpers ------------------------------------------------------

def test_project_session_spans_uses_the_quiet_gap(tmp_path: Path) -> None:
    project = tmp_path / "demo"
    project.mkdir()
    _event(
        project / "events.jsonl",
        [
            {"ts": "2026-12-01T00:00:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T00:10:00+00:00", "event": "finish", "tool": "t"},
            # 40 minutes later: a new session
            {"ts": "2026-12-01T00:50:00+00:00", "event": "start", "tool": "t"},
            {"ts": "2026-12-01T01:00:00+00:00", "event": "finish", "tool": "t"},
        ],
    )
    spans = metrics.project_session_spans(project, 30 * 60)
    assert len(spans) == 2
    assert metrics.span_seconds(spans) == 1200.0
