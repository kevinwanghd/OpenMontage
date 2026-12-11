"""抽样审核器 contracts (CARD-T16).

The sampler is the only place the audit caliber lives, so the numbers are
tested as numbers:

* the daily sample size follows ``min(U, max(4, ceil(5% × U)))``;
* the same seed reproduces the same draw;
* a full round (n = 60) with zero P0/P1 gives a 5% defect-rate upper bound
  and **no** miss-rate number at all — zero defects and zero misses are
  different claims;
* P2 findings never enter the defect rate or the miss rate;
* three consecutive defect batches put the stage into full inspection, three
  consecutive clean batches release it;
* the record log is append-only.
"""

from __future__ import annotations

import json

from lib import sampling


def _read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _record(state_dir, unit, severities, reviewer="rv", verdict="passed", day="2026-01-01"):
    return sampling.record(
        unit,
        severities,
        reviewer,
        verdict,
        stage="shot_gen",
        day=day,
        state_dir=state_dir,
    )


# ---------------------------------------------------------------------------
# The sample-size formula
# ---------------------------------------------------------------------------


def test_sample_size_formula():
    assert sampling.sample_size(2) == 2
    assert sampling.sample_size(70) == 4
    assert sampling.sample_size(126) == 7
    assert sampling.sample_size(0) == 0


def test_plan_draw_size_follows_the_formula(tmp_path):
    units = [f"proj{i}:shot_gen" for i in range(126)]
    plan = sampling.plan_day("shot_gen", units, seed=7, state_dir=tmp_path)
    assert plan["units_total"] == 126
    assert plan["sample_size"] == 7
    assert len(plan["units"]) == 7
    assert set(plan["units"]) <= set(units)


def test_same_seed_reproduces_the_same_draw(tmp_path):
    units = [f"proj{i}:shot_gen" for i in range(20)]
    first = sampling.plan_day("shot_gen", units, seed=42, state_dir=tmp_path)
    second = sampling.plan_day("shot_gen", units, seed=42, state_dir=tmp_path)
    assert first["units"] == second["units"]
    assert first["seed"] == second["seed"] == 42


def test_different_seeds_can_draw_differently(tmp_path):
    units = [f"proj{i}:shot_gen" for i in range(20)]
    draws = {
        tuple(sampling.plan_day("shot_gen", units, seed=seed, state_dir=tmp_path)["units"])
        for seed in range(1, 6)
    }
    assert len(draws) > 1


def test_plan_is_persisted_with_its_seed(tmp_path):
    units = ["proj1:shot_gen", "proj2:shot_gen"]
    plan = sampling.plan_day("shot_gen", units, seed=99, state_dir=tmp_path)
    plans = _read_lines(sampling.plans_path(tmp_path))
    assert len(plans) == 1
    assert plans[0]["seed"] == 99
    assert plans[0]["units"] == plan["units"]


# ---------------------------------------------------------------------------
# The caliber
# ---------------------------------------------------------------------------


def test_full_round_without_defects_bounds_the_defect_rate_and_leaves_the_miss_rate_unknown(tmp_path):
    for index in range(60):
        _record(tmp_path, f"proj{index}:shot_gen", [], day="2026-01-01")

    report = sampling.status("shot_gen", state_dir=tmp_path)

    assert report["n_sampled"] == 60
    assert report["certification_round"]["target"] == 60
    assert report["certification_round"]["sample_full"] is True
    assert report["defect_instances"] == 0
    assert report["defect_rate_upper_bound"] == 0.05
    assert "0.05" in report["defect_rate_upper_bound_note"]

    # Zero defects is NOT "zero misses": the miss rate is not estimable.
    assert report["miss_rate"] is None
    assert report["miss_rate_estimable"] is False
    assert "不可估计" in report["miss_rate_note"]
    assert "0%" not in report["miss_rate_note"]


def test_miss_rate_counts_only_p0_p1_instances(tmp_path):
    # A P0 inside a batch that still passed: a miss.
    _record(tmp_path, "proj1:shot_gen", ["P0"], verdict="passed", day="2026-01-01")
    # A P1 in a rejected batch: a detected defect, not a miss.
    _record(tmp_path, "proj2:shot_gen", ["P1"], verdict="rejected", day="2026-01-01")
    # P2 is recorded but is not a defect.
    _record(tmp_path, "proj3:shot_gen", ["P2"], verdict="passed", day="2026-01-01")

    report = sampling.status("shot_gen", state_dir=tmp_path)

    assert report["defect_instances"] == 2
    assert report["missed_instances"] == 1
    assert report["miss_rate"] == 0.5
    assert report["p2_instances"] == 1
    assert report["defect_rate"] == round(2 / 3, 6)


def test_p2_only_findings_leave_the_miss_rate_unknown(tmp_path):
    _record(tmp_path, "proj1:shot_gen", ["P2"], verdict="passed", day="2026-01-01")
    report = sampling.status("shot_gen", state_dir=tmp_path)
    assert report["defect_instances"] == 0
    assert report["miss_rate"] is None
    assert report["defect_rate_upper_bound"] == 3.0  # rule of three, n = 1
    assert "样本未满" in report["defect_rate_upper_bound_note"]


def test_a_missed_defect_is_marked_on_the_record(tmp_path):
    missed = _record(tmp_path, "proj1:shot_gen", ["P0"], verdict="passed", day="2026-01-01")
    detected = _record(tmp_path, "proj2:shot_gen", ["P1"], verdict="rejected", day="2026-01-01")
    assert missed["missed"] is True
    assert detected["missed"] is False


# ---------------------------------------------------------------------------
# Full inspection
# ---------------------------------------------------------------------------


def test_three_consecutive_defect_batches_trigger_full_inspection(tmp_path):
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        _record(tmp_path, f"proj-{day}:shot_gen", ["P0"], verdict="rejected", day=day)

    report = sampling.status("shot_gen", state_dir=tmp_path)
    assert report["full_inspection"] is True
    assert report["consecutive_reject_batches"] == 3


def test_three_consecutive_clean_batches_release_full_inspection(tmp_path):
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        _record(tmp_path, f"proj-{day}:shot_gen", ["P0"], verdict="rejected", day=day)
    for day in ("2026-01-04", "2026-01-05", "2026-01-06"):
        _record(tmp_path, f"proj-{day}:shot_gen", [], verdict="passed", day=day)

    report = sampling.status("shot_gen", state_dir=tmp_path)
    assert report["full_inspection"] is False
    assert report["consecutive_reject_batches"] == 0


def test_one_clean_batch_does_not_release_full_inspection(tmp_path):
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        _record(tmp_path, f"proj-{day}:shot_gen", ["P0"], verdict="rejected", day=day)
    _record(tmp_path, "proj-2026-01-04:shot_gen", [], verdict="passed", day="2026-01-04")

    report = sampling.status("shot_gen", state_dir=tmp_path)
    assert report["full_inspection"] is True


def test_the_round_restarts_at_the_release_day(tmp_path):
    """Leaving full inspection opens a new regime — the new round starts there."""
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        _record(tmp_path, f"proj-{day}:shot_gen", ["P0"], verdict="rejected", day=day)
    for day in ("2026-01-04", "2026-01-05", "2026-01-06"):
        _record(tmp_path, f"proj-{day}:shot_gen", [], verdict="passed", day=day)

    report = sampling.status("shot_gen", state_dir=tmp_path)

    assert report["full_inspection"] is False
    # The release happened on 2026-01-06; only that day's record belongs to
    # the new round — not the two batches before the trigger, nor the three
    # batches of the full-inspection regime itself.
    assert report["certification_round"]["started_at_day"] == "2026-01-06"
    assert report["n_sampled"] == 1
    assert report["defect_instances"] == 0


def test_the_round_restarts_at_the_activation_day(tmp_path):
    """Entering full inspection opens a new regime too."""
    for day in ("2026-01-01", "2026-01-02", "2026-01-03"):
        _record(tmp_path, f"proj-{day}:shot_gen", ["P0"], verdict="rejected", day=day)

    report = sampling.status("shot_gen", state_dir=tmp_path)

    assert report["full_inspection"] is True
    assert report["certification_round"]["started_at_day"] == "2026-01-03"
    assert report["n_sampled"] == 1


# ---------------------------------------------------------------------------
# Append-only storage
# ---------------------------------------------------------------------------


def test_records_are_append_only(tmp_path):
    first = _record(tmp_path, "proj1:shot_gen", ["P0"], day="2026-01-01")
    second = _record(tmp_path, "proj2:shot_gen", [], day="2026-01-01")

    lines = _read_lines(sampling.records_path(tmp_path))
    assert len(lines) == 2
    assert lines[0] == first
    assert lines[1] == second


def test_the_record_carries_the_full_contract(tmp_path):
    payload = _record(tmp_path, "proj1:shot_gen", ["P1"], day="2026-01-01")
    for field in (
        "day",
        "stage",
        "unit",
        "seed",
        "sampled_at",
        "reviewer",
        "batch_id",
        "severities",
        "batch_verdict",
        "missed",
    ):
        assert field in payload


def test_a_record_inherits_the_seed_of_the_plan_that_drew_it(tmp_path):
    units = ["proj1:shot_gen", "proj2:shot_gen"]
    plan = sampling.plan_day("shot_gen", units, seed=1234, state_dir=tmp_path)
    payload = sampling.record(
        plan["units"][0], [], "rv", "passed", stage="shot_gen", day="2026-01-01",
        state_dir=tmp_path,
    )
    assert payload["seed"] == 1234


def test_the_stage_is_derived_from_the_unit_id(tmp_path):
    payload = sampling.record("proj1:shot_gen", [], "rv", "passed", state_dir=tmp_path)
    assert payload["stage"] == "shot_gen"


def test_status_without_a_stage_reports_every_stage(tmp_path):
    _record(tmp_path, "proj1:shot_gen", [], day="2026-01-01")
    sampling.record("proj1:assembly", [], "rv", "passed", state_dir=tmp_path)

    report = sampling.status(state_dir=tmp_path)
    assert set(report["stages"]) == {"shot_gen", "assembly"}
    assert report["stages"]["shot_gen"]["n_sampled"] == 1


def test_a_bad_severity_is_rejected(tmp_path):
    import pytest

    with pytest.raises(sampling.SamplingError):
        sampling.record("proj1:shot_gen", ["P9"], "rv", "passed", state_dir=tmp_path)


def test_a_bad_verdict_is_rejected(tmp_path):
    import pytest

    with pytest.raises(sampling.SamplingError):
        sampling.record("proj1:shot_gen", [], "rv", "maybe", state_dir=tmp_path)
