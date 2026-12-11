"""CARD-T06a — the quota gate is callable from the command line.

``om quota check`` answers the question the agent asks before a paid call,
and its exit code is machine-readable: 5 means the gate is paused.

The state file is addressed the only way the CLI *and* the paid tool wrapper
agree on: ``$OPENMONTAGE_QUOTA_STATE``. A command-local path would configure
a file the tools never read.
"""

from __future__ import annotations

import json

import pytest

from shortdrama.cli import main


def _run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured


@pytest.fixture()
def state(tmp_path, monkeypatch):
    """Point the gate at a temporary state file."""
    path = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(path))
    return path


def test_limit_record_check_and_resume(capsys, state):
    code, _ = _run(capsys, "quota", "limit", "--daily-usd", "10", "--json")
    assert code == 0

    code, _ = _run(capsys, "quota", "record", "--provider", "pixverse",
                   "--cost-usd", "10", "--json")
    assert code == 0

    code, out = _run(capsys, "quota", "check", "--provider", "pixverse",
                     "--cost-usd", "1", "--json")
    assert code == 5
    decision = json.loads(out.out)
    assert decision["status"] == "paused_quota"

    # Recovery is explicit.
    code, _ = _run(capsys, "quota", "check", "--provider", "pixverse",
                   "--cost-usd", "1", "--json")
    assert code == 5

    code, out = _run(capsys, "quota", "resume", "--json")
    assert code == 0
    assert json.loads(out.out)["resumed"] is True

    # The cap is still exceeded, so the gate pauses again — the operator has
    # to fix the condition, not just the pause.
    code, _ = _run(capsys, "quota", "check", "--provider", "pixverse",
                   "--cost-usd", "1", "--json")
    assert code == 5

    _run(capsys, "quota", "limit", "--daily-usd", "100", "--json")
    _run(capsys, "quota", "resume", "--json")

    code, out = _run(capsys, "quota", "check", "--provider", "pixverse",
                     "--cost-usd", "1", "--json")
    assert code == 0
    assert json.loads(out.out)["status"] == "ok"


def test_limit_can_be_cleared(capsys, state):
    _run(capsys, "quota", "limit", "--daily-usd", "10", "--json")
    code, out = _run(capsys, "quota", "limit", "--clear", "--json")
    assert code == 0
    assert json.loads(out.out)["daily_limit_usd"] is None


def test_the_pricing_switch_survives_a_cap_change(capsys, state):
    _run(capsys, "quota", "limit", "--daily-usd", "10", "--require-pricing", "--json")
    code, out = _run(capsys, "quota", "limit", "--daily-usd", "20", "--json")
    assert code == 0
    assert json.loads(out.out)["require_pricing"] is True

    code, out = _run(capsys, "quota", "limit", "--allow-unpriced", "--json")
    assert code == 0
    assert json.loads(out.out)["require_pricing"] is False


def test_the_state_directory_is_created_on_first_use(capsys, tmp_path, monkeypatch):
    path = tmp_path / "missing" / "nested" / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(path))

    code, _ = _run(capsys, "quota", "limit", "--daily-usd", "10", "--json")

    assert code == 0
    assert path.is_file()


def test_status_reports_balance_and_consumption_per_provider(capsys, state):
    _run(capsys, "quota", "balance", "--provider", "pixverse",
         "--set-balance", "2775", "--threshold", "500", "--unit", "points", "--json")
    _run(capsys, "quota", "record", "--provider", "pixverse",
         "--cost-usd", "1.5", "--points", "260", "--json")

    code, out = _run(capsys, "quota", "status", "--provider", "pixverse", "--json")
    assert code == 0
    status = json.loads(out.out)
    pixverse = status["providers"]["pixverse"]
    assert pixverse["balance"] == 2775
    assert pixverse["threshold"] == 500
    assert pixverse["consumed_points_today"] == 260
    assert pixverse["spent_usd_today"] == 1.5


def test_points_below_threshold_pauses(capsys, state):
    _run(capsys, "quota", "balance", "--provider", "pixverse",
         "--set-balance", "100", "--threshold", "500", "--json")

    code, out = _run(capsys, "quota", "check", "--provider", "pixverse", "--json")
    assert code == 5
    assert json.loads(out.out)["reason"] == "points_below_threshold"

    # A check without a provider must not hide a live pause.
    code, out = _run(capsys, "quota", "check", "--json")
    assert code == 5
    assert json.loads(out.out)["status"] == "paused_quota"


def test_unknown_entry_counts_against_the_cap(capsys, state):
    _run(capsys, "quota", "limit", "--daily-usd", "5", "--json")
    _run(capsys, "quota", "record", "--provider", "pixverse",
         "--cost-usd", "5", "--entry-state", "unknown", "--json")

    code, out = _run(capsys, "quota", "status", "--json")
    assert code == 0
    assert json.loads(out.out)["spent_usd"] == 5


def test_negative_amounts_are_usage_errors(capsys, state):
    # argparse rejects a negative amount before the gate ever sees it, and
    # exits with the documented usage code.
    with pytest.raises(SystemExit) as excinfo:
        _run(capsys, "quota", "record", "--provider", "pixverse",
             "--cost-usd", "-5", "--json")
    assert excinfo.value.code == 2

    with pytest.raises(SystemExit) as excinfo:
        _run(capsys, "quota", "limit", "--daily-usd", "-1", "--json")
    assert excinfo.value.code == 2

    # The ledger itself refuses a negative amount too.
    from lib.quota_gate import QuotaGate, QuotaGateError

    gate = QuotaGate(state)
    with pytest.raises(QuotaGateError):
        gate.record("pixverse", cost_usd=-5.0)


def test_provider_pause_does_not_block_other_providers(capsys, state):
    _run(capsys, "quota", "balance", "--provider", "pixverse",
         "--set-balance", "100", "--threshold", "500", "--json")

    code, _ = _run(capsys, "quota", "check", "--provider", "minimax", "--json")
    assert code == 0

    code, _ = _run(capsys, "quota", "check", "--provider", "pixverse", "--json")
    assert code == 5


def test_status_reports_an_inactive_gate(capsys, tmp_path, monkeypatch):
    """No state file + warn mode: the gate is inactive and says why."""
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  mode: warn\n  total_usd: 10.0\n", encoding="utf-8")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))

    code, out = _run(capsys, "quota", "status", "--json")

    assert code == 0
    status = json.loads(out.out)
    assert status["active"] is False
    assert "NOT enforced" in status["policy"]["reason"]
    assert status["policy"]["mode"] == "warn"


def test_status_reports_cap_mode_without_creating_state(capsys, tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  mode: cap\n  total_usd: 16.0\n", encoding="utf-8")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))

    code, out = _run(capsys, "quota", "status", "--json")

    assert code == 0
    status = json.loads(out.out)
    assert status["active"] is True
    assert status["daily_limit_usd"] == 16.0
    # CARD-T06b: the usage share and the warning threshold are reported.
    assert status["usage_pct"] == 0.0
    assert status["warning_threshold_pct"] == 80
    # Read-only: a status read must not create the file that arms the gate.
    assert not state.exists()


def test_status_reports_the_usage_percentage_after_spend(capsys, state):
    _run(capsys, "quota", "limit", "--daily-usd", "20", "--json")
    _run(capsys, "quota", "record", "--provider", "pixverse",
         "--cost-usd", "5", "--json")

    code, out = _run(capsys, "quota", "status", "--json")

    assert code == 0
    status = json.loads(out.out)
    assert status["usage_pct"] == 25.0
    assert status["warning_threshold_pct"] == 80


def test_doctor_reports_the_quota_gate(capsys, tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  mode: warn\n  total_usd: 10.0\n", encoding="utf-8")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))

    code, out = _run(capsys, "doctor", "--json")

    # The exit code belongs to the profile health check, not to the quota
    # section; the gate state must be reported either way.
    assert code in (0, 4)
    report = json.loads(out.out)
    assert report["quota"]["active"] is False
    assert "NOT enforced" in report["quota"]["reason"]
