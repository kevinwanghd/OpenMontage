"""抽样审核器 contracts (CARD-T16, extended by CARD-T21).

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

CARD-T21 adds three more contracts on top:

* the four auditability fields (``approver`` / ``approval_batch_id`` /
  ``blind_note`` / ``review_seconds``) are written and read back, and a record
  written before they existed still parses;
* the **blind gate**: a record without a blind-audit declaration enters
  neither the defect-rate upper bound nor the miss-rate denominator, and the
  excluded count is reported, never silently dropped;
* the §9.5 review clause: the median reading time over two consecutive weeks
  above 1.5 min asks for §9.5 to be reopened; too little data reports
  "insufficient" and judges nothing.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from lib import sampling

#: The blind-audit declaration a single-operator setup records.
BLIND_NOTE = "单人固定清单盲检"

#: A fixed "now" so the §9.5 window is deterministic.
NOW = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)


def _read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _record(state_dir, unit, severities, reviewer="rv", verdict="passed", day="2026-01-01",
            blind_note=BLIND_NOTE, **extra):
    return sampling.record(
        unit,
        severities,
        reviewer,
        verdict,
        stage="shot_gen",
        day=day,
        state_dir=state_dir,
        blind_note=blind_note,
        **extra,
    )


def _window_day(offset: int) -> str:
    """The UTC calendar day ``offset`` days after the first day of the window."""
    first = datetime(2026, 1, 7, tzinfo=timezone.utc)
    return (first + timedelta(days=offset)).date().isoformat()


def _timed_record(state_dir, unit, seconds, day, stage="shot_gen"):
    return sampling.record(
        unit,
        [],
        "rv",
        "passed",
        stage=stage,
        day=day,
        state_dir=state_dir,
        blind_note=BLIND_NOTE,
        review_seconds=seconds,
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


# ---------------------------------------------------------------------------
# CARD-T21: the four additive fields
# ---------------------------------------------------------------------------


def test_the_four_new_fields_are_written_and_read_back(tmp_path):
    payload = sampling.record(
        "proj1:shot_gen",
        [],
        "rv",
        "passed",
        stage="shot_gen",
        day="2026-01-01",
        state_dir=tmp_path,
        approver="kevin",
        approval_batch_id="batch_20261211_001",
        blind_note=BLIND_NOTE,
        review_seconds=95.5,
    )

    assert payload["approver"] == "kevin"
    assert payload["approval_batch_id"] == "batch_20261211_001"
    assert payload["blind_note"] == BLIND_NOTE
    assert payload["review_seconds"] == 95.5

    stored = _read_lines(sampling.records_path(tmp_path))[0]
    assert stored["approver"] == "kevin"
    assert stored["approval_batch_id"] == "batch_20261211_001"
    assert stored["blind_note"] == BLIND_NOTE
    assert stored["review_seconds"] == 95.5


def test_the_new_fields_are_optional(tmp_path):
    payload = _record(tmp_path, "proj1:shot_gen", [], blind_note=None)
    assert payload["approver"] is None
    assert payload["approval_batch_id"] is None
    assert payload["blind_note"] is None
    assert payload["review_seconds"] is None


def test_an_old_record_without_the_new_fields_still_parses(tmp_path):
    """A record written before CARD-T21 has no auditability fields at all."""
    legacy = {
        "day": "2026-01-01",
        "stage": "shot_gen",
        "unit": "proj1:shot_gen",
        "seed": 7,
        "sampled_at": "2026-01-01T00:00:00+00:00",
        "reviewer": "rv",
        "batch_id": "shot_gen:2026-01-01",
        "severities": ["P1"],
        "batch_verdict": "rejected",
        "missed": False,
    }
    sampling.records_path(tmp_path).write_text(
        json.dumps(legacy) + "\n", encoding="utf-8"
    )

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)

    # It parses, it is counted as a record, and it is excluded from the
    # statistics because it carries no blind-audit declaration.
    assert report["n_sampled"] == 1
    assert report["blind_verified_n"] == 0
    assert report["excluded_no_blind_note"] == 1
    assert report["defect_rate_upper_bound"] is None
    assert report["review_time"]["verdict"] == "insufficient_data"


def test_a_negative_review_seconds_is_rejected(tmp_path):
    import pytest

    with pytest.raises(sampling.SamplingError):
        sampling.record(
            "proj1:shot_gen", [], "rv", "passed", stage="shot_gen",
            state_dir=tmp_path, review_seconds=-1,
        )


# ---------------------------------------------------------------------------
# CARD-T21: the blind gate
# ---------------------------------------------------------------------------


def test_records_without_a_blind_note_do_not_enter_the_bound_or_the_denominator(tmp_path):
    _record(tmp_path, "blind:shot_gen", ["P0"], verdict="passed", day="2026-01-01")
    _record(
        tmp_path, "no-blind:shot_gen", ["P0"], verdict="passed", day="2026-01-01",
        blind_note=None,
    )

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)

    assert report["n_sampled"] == 2
    assert report["blind_verified_n"] == 1
    assert report["excluded_no_blind_note"] == 1
    # Only the blind-verified record counts as a found defect instance.
    assert report["defect_instances"] == 1
    assert report["missed_instances"] == 1
    assert report["miss_rate"] == 1.0
    assert report["defect_rate_upper_bound"] == 3.0  # rule of three, n = 1


def test_the_excluded_records_are_reported_not_silently_dropped(tmp_path):
    _record(tmp_path, "blind:shot_gen", [], day="2026-01-01")
    _record(tmp_path, "no-blind:shot_gen", [], day="2026-01-01", blind_note=None)

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)

    assert report["excluded_no_blind_note"] == 1
    assert "本次统计排除 1 条无盲检声明的记录" in report["excluded_note"]
    assert "排除 1 条" in report["defect_rate_upper_bound_note"]


def test_the_upper_bound_uses_the_post_exclusion_n(tmp_path):
    for index in range(50):
        _record(tmp_path, f"proj{index}:shot_gen", [], day="2026-01-01")
    for index in range(10):
        _record(
            tmp_path, f"legacy{index}:shot_gen", [], day="2026-01-01", blind_note=None,
        )

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)

    assert report["n_sampled"] == 60
    assert report["blind_verified_n"] == 50
    assert report["excluded_no_blind_note"] == 10
    # 3/50 = 0.06 — the bound is computed on the post-exclusion n, which
    # makes it larger (tighter), not smaller.
    assert report["defect_rate_upper_bound"] == 0.06
    assert "3/50" in report["defect_rate_upper_bound_note"]
    assert "排除 10 条" in report["defect_rate_upper_bound_note"]


def test_a_round_without_any_blind_record_has_no_bound_at_all(tmp_path):
    _record(tmp_path, "no-blind:shot_gen", [], day="2026-01-01", blind_note=None)

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)

    assert report["n_sampled"] == 1
    assert report["blind_verified_n"] == 0
    assert report["defect_rate"] is None
    assert report["defect_rate_upper_bound"] is None
    assert "不可估计" in report["defect_rate_upper_bound_note"]
    assert "排除 1 条" in report["defect_rate_upper_bound_note"]


# ---------------------------------------------------------------------------
# CARD-T21: the §9.5 review-time clause
# ---------------------------------------------------------------------------


def test_the_review_median_averages_the_two_middle_values(tmp_path):
    for offset, seconds in enumerate([10, 20, 30, 40]):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", seconds, _window_day(offset))

    review = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)["review_time"]

    assert review["sample_count"] == 4
    assert review["median_seconds"] == 25.0
    assert review["median_minutes"] == 0.4167


def test_the_review_median_of_an_odd_sample_is_the_middle_value(tmp_path):
    for offset, seconds in enumerate([10, 20, 30]):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", seconds, _window_day(offset))

    review = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)["review_time"]

    assert review["median_seconds"] == 20.0


def test_unreadable_review_seconds_are_counted_not_silently_dropped(tmp_path):
    _timed_record(tmp_path, "proj1:shot_gen", 100.0, _window_day(0))
    path = sampling.records_path(tmp_path)
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    records[-1]["review_seconds"] = "not-a-number"
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    _timed_record(tmp_path, "proj2:shot_gen", 110.0, _window_day(1))

    review = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)["review_time"]

    assert review["sample_count"] == 1
    assert review["invalid_review_seconds"] == 1
    assert "1 条 review_seconds 无法解析" in review["note"]


def test_two_weeks_above_the_threshold_asks_to_reopen_9_5(tmp_path):
    for offset in range(14):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", 120.0, _window_day(offset))

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)
    review = report["review_time"]

    assert review["sample_count"] == 14
    assert review["window_span_days"] == 14
    assert review["median_seconds"] == 120.0
    assert review["sufficient"] is True
    assert review["verdict"] == "reopen_9_5"
    assert review["reopen_required"] is True
    assert "需要重开 §9.5" in review["note"]
    assert "2.80" in review["note"]
    assert "5.07" in review["note"]
    assert review["capacity_if_r2min"]["gates_5_hours_per_day"] == 2.80
    assert review["capacity_if_r2min"]["gates_9_hours_per_day"] == 5.07


def test_too_few_samples_report_insufficient_data_and_judge_nothing(tmp_path):
    for offset in range(3):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", 120.0, _window_day(offset))

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)
    review = report["review_time"]

    assert review["sample_count"] == 3
    assert review["sufficient"] is False
    assert review["verdict"] == "insufficient_data"
    assert review["reopen_required"] is False
    assert "数据不足" in review["note"]
    assert "需要重开" not in json.dumps(report, ensure_ascii=False)


def test_a_window_shorter_than_two_weeks_reports_insufficient_data(tmp_path):
    # Six samples (enough) but they only cover six days of the window.
    for offset in range(8, 14):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", 120.0, _window_day(offset))

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)
    review = report["review_time"]

    assert review["sample_count"] == 6
    assert review["window_span_days"] == 6
    assert review["verdict"] == "insufficient_data"
    assert "需要重开" not in json.dumps(report, ensure_ascii=False)


def test_a_measured_pace_under_the_threshold_is_reported_as_ok(tmp_path):
    for offset in range(14):
        _timed_record(tmp_path, f"proj{offset}:shot_gen", 60.0, _window_day(offset))

    report = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)
    review = report["review_time"]

    assert review["median_seconds"] == 60.0
    assert review["verdict"] == "ok"
    assert review["reopen_required"] is False
    assert "需要重开" not in json.dumps(report, ensure_ascii=False)


def test_readings_outside_the_window_are_not_counted(tmp_path):
    for offset in range(14):
        _timed_record(tmp_path, f"old{offset}:shot_gen", 120.0, _window_day(offset))
    for offset in range(14):
        _timed_record(tmp_path, f"new{offset}:shot_gen", 600.0, "2026-01-21")

    review = sampling.status("shot_gen", state_dir=tmp_path, now=NOW)["review_time"]

    assert review["window_start_day"] == "2026-01-07"
    assert review["window_end_day"] == "2026-01-20"
    assert review["sample_count"] == 14
    assert review["median_seconds"] == 120.0
