"""`om sampling` CLI contracts (CARD-T16, extended by CARD-T21).

The CLI is the channel an operator uses to draw the day's sample, to record
what a reviewer found and to read the caliber back. It must never turn a
zero-defect round into a "0% miss rate, therefore fine" claim.

CARD-T21 adds the auditability flags (``--approver`` /
``--approval-batch-id`` / ``--blind-note`` / ``--review-seconds``) and the
§9.5 review-time verdict in both the text and the ``--json`` output.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from shortdrama import cli

BLIND_NOTE = "单人固定清单盲检"


def _run(argv, capsys):
    code = cli.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def _record_cli(tmp_path, capsys, **flags):
    argv = [
        "sampling", "record",
        "--unit", flags.pop("unit", "proj1:shot_gen"),
        "--reviewer", flags.pop("reviewer", "rv"),
        "--batch-verdict", flags.pop("verdict", "passed"),
        "--stage", flags.pop("stage", "shot_gen"),
        "--day", flags.pop("day", "2026-01-01"),
        "--state-dir", str(tmp_path),
        "--json",
    ]
    for key, value in flags.items():
        argv.extend([f"--{key.replace('_', '-')}", str(value)])
    code = cli.main(argv)
    capsys.readouterr()
    return code


def test_plan_writes_a_plan_and_echoes_it(tmp_path, capsys):
    code, payload = _run(
        ["sampling", "plan", "--stage", "shot_gen",
         "--units", "proj1:shot_gen,proj2:shot_gen,proj3:shot_gen",
         "--seed", "5", "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["stage"] == "shot_gen"
    assert payload["seed"] == 5
    assert payload["sample_size"] == 3
    assert len(payload["units"]) == 3
    assert (tmp_path / "plans.jsonl").is_file()


def test_record_appends_and_status_reports(tmp_path, capsys):
    code, payload = _run(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--severity", "P0",
         "--reviewer", "rv", "--batch-verdict", "passed",
         "--stage", "shot_gen", "--day", "2026-01-01",
         "--blind-note", BLIND_NOTE,
         "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["missed"] is True
    assert payload["severities"] == ["P0"]

    code, payload = _run(
        ["sampling", "status", "--stage", "shot_gen", "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["n_sampled"] == 1
    assert payload["defect_instances"] == 1
    assert payload["miss_rate"] == 1.0
    assert payload["full_inspection"] is False


def test_status_of_a_clean_round_never_claims_a_zero_miss_rate(tmp_path, capsys):
    code, _ = _run(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--reviewer", "rv",
         "--batch-verdict", "passed", "--stage", "shot_gen", "--day", "2026-01-01",
         "--blind-note", BLIND_NOTE,
         "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0

    code, payload = _run(
        ["sampling", "status", "--stage", "shot_gen", "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["miss_rate"] is None
    assert payload["miss_rate_estimable"] is False
    assert payload["miss_rate_note"]


def test_status_without_a_stage_lists_every_stage(tmp_path, capsys):
    code, _ = _run(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--reviewer", "rv",
         "--batch-verdict", "passed", "--stage", "shot_gen", "--day", "2026-01-01",
         "--blind-note", BLIND_NOTE,
         "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0

    code, payload = _run(
        ["sampling", "status", "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert "shot_gen" in payload["stages"]


def test_an_unknown_severity_is_a_usage_error(tmp_path, capsys):
    code = cli.main(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--severity", "P9",
         "--reviewer", "rv", "--batch-verdict", "passed",
         "--state-dir", str(tmp_path), "--json"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "P9" in err


def test_an_empty_unit_list_is_a_usage_error(tmp_path, capsys):
    code = cli.main(
        ["sampling", "plan", "--stage", "shot_gen", "--units", " , ",
         "--state-dir", str(tmp_path), "--json"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "--units" in err


# ---------------------------------------------------------------------------
# CARD-T21: the auditability flags
# ---------------------------------------------------------------------------


def test_record_accepts_the_auditability_flags(tmp_path, capsys):
    code, payload = _run(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--reviewer", "rv",
         "--batch-verdict", "passed", "--stage", "shot_gen", "--day", "2026-01-01",
         "--approver", "kevin", "--approval-batch-id", "batch_20261211_001",
         "--blind-note", BLIND_NOTE, "--review-seconds", "95",
         "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    assert payload["approver"] == "kevin"
    assert payload["approval_batch_id"] == "batch_20261211_001"
    assert payload["blind_note"] == BLIND_NOTE
    assert payload["review_seconds"] == 95.0


def test_a_negative_review_seconds_is_a_usage_error(tmp_path, capsys):
    code = cli.main(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--reviewer", "rv",
         "--batch-verdict", "passed", "--review-seconds", "-5",
         "--state-dir", str(tmp_path), "--json"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "review_seconds" in err


def test_a_non_numeric_review_seconds_is_a_usage_error(tmp_path, capsys):
    code = cli.main(
        ["sampling", "record", "--unit", "proj1:shot_gen", "--reviewer", "rv",
         "--batch-verdict", "passed", "--review-seconds", "soon",
         "--state-dir", str(tmp_path), "--json"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "review_seconds" in err
    assert "soon" in err


# ---------------------------------------------------------------------------
# CARD-T21: the §9.5 review clause in the CLI output
# ---------------------------------------------------------------------------


def _record_two_weeks(tmp_path, capsys, seconds=120.0, count=14):
    """Record one reading per UTC day of the trailing two weeks."""
    today = datetime.now(timezone.utc).date()
    for offset in range(count - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        _record_cli(
            tmp_path, capsys, unit=f"proj{offset}:shot_gen", day=day,
            blind_note=BLIND_NOTE, review_seconds=seconds,
        )


def test_status_json_asks_to_reopen_9_5_after_two_slow_weeks(tmp_path, capsys):
    _record_two_weeks(tmp_path, capsys, seconds=120.0)

    code, payload = _run(
        ["sampling", "status", "--stage", "shot_gen", "--state-dir", str(tmp_path), "--json"],
        capsys,
    )
    assert code == 0
    review = payload["review_time"]
    assert review["verdict"] == "reopen_9_5"
    assert review["reopen_required"] is True
    assert "需要重开 §9.5" in review["note"]
    assert "2.80" in review["note"]
    assert "5.07" in review["note"]


def test_status_text_carries_the_same_numbers_as_the_json(tmp_path, capsys):
    _record_two_weeks(tmp_path, capsys, seconds=120.0)

    code = cli.main(
        ["sampling", "status", "--stage", "shot_gen", "--state-dir", str(tmp_path)]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "需要重开 §9.5" in out
    assert "2.80" in out
    assert "5.07" in out


def test_status_text_reports_insufficient_data_instead_of_a_reopen(tmp_path, capsys):
    _record_cli(tmp_path, capsys, unit="proj1:shot_gen", blind_note=BLIND_NOTE,
                review_seconds=120.0)

    code = cli.main(
        ["sampling", "status", "--stage", "shot_gen", "--state-dir", str(tmp_path)]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "数据不足" in out
    assert "需要重开" not in out
