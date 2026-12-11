"""`om sampling` CLI contracts (CARD-T16).

The CLI is the channel an operator uses to draw the day's sample, to record
what a reviewer found and to read the caliber back. It must never turn a
zero-defect round into a "0% miss rate, therefore fine" claim.
"""

from __future__ import annotations

import json

from shortdrama import cli


def _run(argv, capsys):
    code = cli.main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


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
         "--batch-verdict", "passed", "--state-dir", str(tmp_path), "--json"],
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
