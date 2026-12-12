"""CARD-T06a — the quota hard gate.

Four properties are contractual:

* over the daily cap the gate returns ``paused_quota`` and refuses to
  produce a new submission;
* a provider point balance below its threshold pauses that provider;
* nothing resumes on its own — recovery is an explicit action;
* an unknown submission keeps its reserve counted against the cap.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib.quota_gate import (
    ENTRY_COMPLETED,
    ENTRY_FAILED,
    ENTRY_PENDING,
    ENTRY_UNKNOWN,
    REASON_COST_UNKNOWN,
    REASON_DAILY_LIMIT,
    REASON_POINTS_THRESHOLD,
    REASON_WARN_80PCT,
    STATUS_OK,
    STATUS_PAUSED,
    WARN_USAGE_PCT,
    QuotaGate,
    QuotaGateError,
    QuotaPaused,
)


class _Clock:
    """A movable clock so day rollover and windows stay deterministic."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


@pytest.fixture()
def gate(tmp_path):
    clock = _Clock()
    return QuotaGate(tmp_path / "quota_state.json", clock=clock), clock


class TestDailyLimit:
    def test_over_limit_is_refused_and_pauses(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)
        quota.record("pixverse", cost_usd=9.0)

        decision = quota.check("pixverse", cost_usd=2.0)

        assert decision.status == STATUS_PAUSED
        assert decision.reason == REASON_DAILY_LIMIT
        assert decision.allowed is False

    def test_over_limit_produces_no_new_submission(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=1.0)
        quota.record("pixverse", cost_usd=1.0)

        with pytest.raises(QuotaPaused):
            quota.reserve("pixverse", cost_usd=0.5)

        state = json.loads(quota.state_path.read_text(encoding="utf-8"))
        pending = [e for e in state["entries"] if e["state"] == ENTRY_PENDING]
        assert pending == []

    def test_within_limit_is_allowed_and_reserved(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        decision = quota.check("pixverse", cost_usd=1.0)
        assert decision.status == STATUS_OK

        entry = quota.reserve("pixverse", cost_usd=1.0)
        assert entry["state"] == ENTRY_PENDING
        assert quota.status()["spent_usd"] == pytest.approx(1.0)

    def test_daily_cap_resets_with_the_day(self, gate):
        quota, clock = gate
        quota.configure(daily_limit_usd=1.0)
        quota.record("pixverse", cost_usd=1.0)
        assert quota.check("pixverse", cost_usd=0.5).paused

        clock.advance(days=1)
        # The spend window resets at UTC midnight: yesterday's spend is not
        # counted against today's cap...
        assert quota.status()["spent_usd"] == pytest.approx(0.0)
        # ...but the pause signal is not a clock: it survives the day
        # rollover and only an explicit resume() lifts it.
        assert quota.check("pixverse", cost_usd=0.5).paused

        quota.resume()
        assert quota.check("pixverse", cost_usd=0.5).status == STATUS_OK


class TestPointsThreshold:
    def test_balance_below_threshold_pauses_the_provider(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=100.0, threshold=500.0, unit="points")

        decision = quota.check("pixverse")

        assert decision.status == STATUS_PAUSED
        assert decision.reason == REASON_POINTS_THRESHOLD

    def test_other_providers_are_not_blocked(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=100.0, threshold=500.0)

        decision = quota.check("minimax")

        assert decision.status == STATUS_OK

    def test_balance_above_threshold_is_allowed(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=900.0, threshold=500.0)

        assert quota.check("pixverse").status == STATUS_OK
        assert quota.provider_status("pixverse")["below_threshold"] is False

    def test_balance_and_consumption_are_queryable_per_provider(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=900.0, threshold=500.0, unit="points")
        entry = quota.reserve("pixverse", cost_usd=1.0, points=120.0)
        quota.settle(entry["id"], state=ENTRY_COMPLETED, actual_usd=1.0)

        pixverse = quota.provider_status("pixverse")
        minimax = quota.provider_status("minimax")

        assert pixverse["balance"] == pytest.approx(900.0)
        assert pixverse["threshold"] == pytest.approx(500.0)
        assert pixverse["consumed_points_today"] == pytest.approx(120.0)
        assert pixverse["spent_usd_today"] == pytest.approx(1.0)
        assert minimax["consumed_points_today"] == pytest.approx(0.0)
        assert minimax["balance"] is None


class TestExplicitResume:
    def test_pause_does_not_lift_itself(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=1.0)
        quota.record("pixverse", cost_usd=1.0)
        assert quota.check("pixverse", cost_usd=0.1).paused

        # A later check is still paused — the pause signal needs an explicit
        # resume(), it never lifts itself (not even at UTC midnight).
        assert quota.check("pixverse", cost_usd=0.1).paused
        assert quota.status()["paused"] is not None

    def test_resume_lifts_the_pause(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=1.0)
        quota.record("pixverse", cost_usd=1.0)
        quota.check("pixverse", cost_usd=0.1)

        result = quota.resume()

        assert result["resumed"] is True
        assert quota.status()["paused"] is None

    def test_resume_still_needs_the_limit_to_be_fixed(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=1.0)
        quota.record("pixverse", cost_usd=1.0)
        quota.check("pixverse", cost_usd=0.1)
        quota.resume()

        # The cap is still exceeded, so the gate pauses again on the next check.
        assert quota.check("pixverse", cost_usd=0.1).paused

        quota.configure(daily_limit_usd=100.0)
        quota.resume()
        assert quota.check("pixverse", cost_usd=0.1).status == STATUS_OK

    def test_resume_of_a_provider_pause_needs_the_provider(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=1.0, threshold=500.0)
        quota.check("pixverse")

        assert quota.resume("minimax")["resumed"] is False
        assert quota.check("pixverse").paused

        assert quota.resume("pixverse")["resumed"] is True
        # The balance is still low, so the gate pauses again — honestly.
        assert quota.check("pixverse").paused


class TestUnknownReserve:
    def test_unknown_submission_keeps_its_reserve_counted(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        entry = quota.reserve("pixverse", cost_usd=6.0)
        quota.settle(entry["id"], state=ENTRY_UNKNOWN, failure_kind="timeout")

        assert quota.status()["spent_usd"] == pytest.approx(6.0)
        assert quota.check("pixverse", cost_usd=5.0).paused

    def test_failed_submission_releases_its_reserve(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        entry = quota.reserve("pixverse", cost_usd=6.0)
        quota.settle(entry["id"], state=ENTRY_FAILED, failure_kind="auth")

        assert quota.status()["spent_usd"] == pytest.approx(0.0)
        assert quota.check("pixverse", cost_usd=5.0).status == STATUS_OK

    def test_pending_reserve_counts_until_it_is_settled(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=6.0)

        assert quota.status()["spent_usd"] == pytest.approx(6.0)

    def test_completed_submission_counts_its_actual_cost(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        entry = quota.reserve("pixverse", cost_usd=6.0)
        quota.settle(entry["id"], state=ENTRY_COMPLETED, actual_usd=2.0)

        assert quota.status()["spent_usd"] == pytest.approx(2.0)


class TestUsageWarning:
    """CARD-T06b — 80% of the daily cap warns once; 100% still pauses."""

    def _warnings(self, quota):
        document = json.loads(quota.state_path.read_text(encoding="utf-8"))
        return [e for e in document["events"] if e.get("type") == "quota_warning"]

    def test_reserve_above_80pct_warns_once(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=8.0)

        warnings = self._warnings(quota)
        assert len(warnings) == 1
        assert warnings[0]["reason"] == REASON_WARN_80PCT
        assert warnings[0]["spent_usd"] == pytest.approx(8.0)
        assert warnings[0]["daily_limit_usd"] == pytest.approx(10.0)
        assert warnings[0]["at"]

    def test_below_80pct_does_not_warn(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=7.9)

        assert self._warnings(quota) == []

    def test_the_warning_is_not_repeated_on_the_same_day(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=8.0)
        quota.reserve("pixverse", cost_usd=1.0)

        assert len(self._warnings(quota)) == 1

    def test_the_warning_resets_with_the_day(self, gate):
        quota, clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=8.0)
        assert len(self._warnings(quota)) == 1

        clock.advance(days=1)
        quota.reserve("pixverse", cost_usd=8.0)

        warnings = self._warnings(quota)
        assert len(warnings) == 2
        assert warnings[0]["at"][:10] != warnings[1]["at"][:10]

    def test_the_warning_does_not_allow_or_block_anything(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=8.0)

        # The warning is an observation: the gate still answers normally.
        assert quota.check("pixverse", cost_usd=1.0).status == STATUS_OK
        assert quota.status()["paused"] is None

    def test_the_100pct_pause_still_happens_after_the_warning(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0)

        quota.reserve("pixverse", cost_usd=8.0)
        assert len(self._warnings(quota)) == 1

        quota.reserve("pixverse", cost_usd=2.0)

        # At 100% the gate pauses — the 80% warning changed nothing about it.
        assert quota.check("pixverse", cost_usd=0.1).paused
        assert quota.status()["paused"]["reason"] == REASON_DAILY_LIMIT

    def test_no_warning_without_a_cap(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=None)

        quota.reserve("pixverse", cost_usd=100.0)

        assert self._warnings(quota) == []
        assert quota.status()["usage_pct"] is None

    def test_status_reports_the_usage_percentage(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=20.0)

        quota.reserve("pixverse", cost_usd=5.0)

        status = quota.status()
        assert status["usage_pct"] == pytest.approx(25.0)
        assert status["warning_threshold_pct"] == 80

    def test_gate_report_exposes_the_usage_percentage(self, tmp_path):
        # gate_report reads the state with its own clock, so the entry has to
        # be recorded by a gate that reads the same day.
        quota = QuotaGate(tmp_path / "quota_state.json")
        quota.configure(daily_limit_usd=20.0)
        quota.reserve("pixverse", cost_usd=10.0)

        from lib.quota_gate import gate_report

        report = gate_report(quota.state_path)
        assert report["usage_pct"] == pytest.approx(50.0)

    def test_the_threshold_is_eighty_percent(self):
        assert WARN_USAGE_PCT == 0.80


class TestStateHandling:
    def test_corrupt_state_fails_closed(self, tmp_path):
        path = tmp_path / "quota_state.json"
        path.write_text("{not json", encoding="utf-8")
        quota = QuotaGate(path)

        with pytest.raises(QuotaGateError):
            quota.check("pixverse")

    def test_malformed_entries_raise_a_gate_error(self, tmp_path):
        path = tmp_path / "quota_state.json"
        path.write_text(json.dumps({"entries": [1]}), encoding="utf-8")
        quota = QuotaGate(path)

        with pytest.raises(QuotaGateError):
            quota.check("pixverse")

    def test_negative_stored_limit_raises_a_gate_error(self, tmp_path):
        path = tmp_path / "quota_state.json"
        path.write_text(json.dumps({"daily_limit_usd": -5}), encoding="utf-8")
        quota = QuotaGate(path)

        with pytest.raises(QuotaGateError):
            quota.check("pixverse")

    def test_non_finite_amounts_are_refused(self, gate):
        quota, _clock = gate
        for bad in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(QuotaGateError):
                quota.record("pixverse", cost_usd=bad)
            with pytest.raises(QuotaGateError):
                quota.configure(daily_limit_usd=bad)

    def test_a_stale_lock_is_reclaimed(self, gate, tmp_path):
        quota, _clock = gate
        lock = quota.state_path.with_name(quota.state_path.name + ".lock")
        lock.write_text(
            json.dumps({"token": "old", "pid": 1, "at": 0.0}), encoding="utf-8"
        )
        # Debris from a crashed writer: the file is old.
        old = time.time() - 600
        os.utime(lock, (old, old))

        decision = quota.check("pixverse")

        assert decision.status == STATUS_OK
        assert not lock.exists()

    def test_require_pricing_refuses_an_unpriced_call(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=100.0, require_pricing=True)

        with pytest.raises(QuotaPaused) as excinfo:
            quota.reserve("pixverse", cost_usd=0.0, cost_unknown=True)

        assert excinfo.value.decision.reason == REASON_COST_UNKNOWN

    def test_configuring_the_cap_keeps_the_pricing_switch(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=10.0, require_pricing=True)

        quota.configure(daily_limit_usd=20.0)

        assert quota.status()["require_pricing"] is True

    def test_a_missing_state_directory_is_created(self, tmp_path):
        quota = QuotaGate(tmp_path / "missing" / "nested" / "quota_state.json")

        quota.configure(daily_limit_usd=5.0)

        assert quota.state_path.is_file()
        assert quota.check("pixverse").status == STATUS_OK

    def test_a_fresh_empty_lock_is_not_stale(self, gate):
        quota, _clock = gate
        lock = quota.state_path.with_name(quota.state_path.name + ".lock")
        lock.write_text("", encoding="utf-8")

        # An empty lock may be a writer that has not written its token yet:
        # it must not be stolen.
        assert quota._lock_is_stale(lock) is False

    def test_unpriced_calls_are_counted_without_a_cap(self, gate):
        quota, _clock = gate
        # CARD-T19: the pricing requirement is on by default, so this test
        # opts out explicitly -- the counting behaviour only exists when the
        # operator allows unpriced calls.
        quota.configure(require_pricing=False)
        entry = quota.reserve("pixverse", cost_usd=0.0, cost_unknown=True)
        quota.settle(entry["id"], state=ENTRY_COMPLETED, actual_usd=0.0)

        status = quota.provider_status("pixverse")
        assert status["unpriced_submissions_today"] == 1
        assert status["spent_usd_today"] == pytest.approx(0.0)

    def test_unknown_entry_id_is_an_error(self, gate):
        quota, _clock = gate
        with pytest.raises(QuotaGateError):
            quota.settle("nope", state=ENTRY_COMPLETED)

    def test_manual_pause_needs_an_explicit_resume(self, gate):
        quota, _clock = gate
        quota.pause("operator")

        assert quota.check("pixverse").paused
        quota.resume()
        assert quota.check("pixverse").status == STATUS_OK

    def test_negative_amounts_are_refused(self, gate):
        quota, _clock = gate
        with pytest.raises(QuotaGateError):
            quota.record("pixverse", cost_usd=-1.0)
        with pytest.raises(QuotaGateError):
            quota.reserve("pixverse", points=-5.0)
        with pytest.raises(QuotaGateError):
            quota.configure(daily_limit_usd=-1.0)

    def test_configure_can_clear_the_cap(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=5.0)
        assert quota.status()["daily_limit_usd"] == 5.0

        quota.configure(daily_limit_usd=None)
        assert quota.status()["daily_limit_usd"] is None

    def test_reporting_a_balance_never_creates_a_state_file(self, tmp_path):
        quota = QuotaGate(tmp_path / "absent.json")
        assert quota.report_balance("molica", 2775.0) is False
        assert not quota.state_path.exists()

    def test_reported_balance_refreshes_the_provider(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=100.0)
        quota.set_provider("molica", threshold=100.0)

        assert quota.report_balance("molica", 2775.0) is True

        assert quota.provider_status("molica")["balance"] == pytest.approx(2775.0)
        assert quota.check("molica").status == STATUS_OK


class TestPauseScopes:
    def test_a_provider_pause_does_not_block_another_provider(self, gate):
        quota, _clock = gate
        quota.set_provider("pixverse", balance=1.0, threshold=500.0)
        quota.check("pixverse")

        assert quota.check("minimax").status == STATUS_OK
        assert quota.check("pixverse").paused

    def test_a_provider_pause_survives_another_providers_pause(self, gate):
        quota, _clock = gate
        quota.pause("operator", provider="pixverse")
        quota.set_provider("minimax", balance=1.0, threshold=500.0)
        quota.check("minimax")

        assert quota.check("pixverse").paused

    def test_resuming_one_provider_keeps_the_global_pause(self, gate):
        quota, _clock = gate
        quota.pause("operator")
        quota.pause("operator", provider="pixverse")

        result = quota.resume("pixverse")

        assert result["resumed"] is True
        assert quota.check("pixverse").paused  # the global pause still applies

    def test_resume_without_a_provider_lifts_everything(self, gate):
        quota, _clock = gate
        quota.pause("operator")
        quota.pause("operator", provider="pixverse")

        result = quota.resume()

        assert result["resumed"] is True
        assert quota.check("pixverse").status == STATUS_OK
        assert quota.status()["any_paused"] is False


class TestConcurrentReservations:
    def test_parallel_reservations_do_not_lose_entries(self, gate):
        quota, _clock = gate
        quota.configure(daily_limit_usd=100.0)

        def worker(index):
            quota.reserve("pixverse", cost_usd=1.0, points=10)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        document = json.loads(quota.state_path.read_text(encoding="utf-8"))
        pending = [e for e in document["entries"] if e["state"] == ENTRY_PENDING]
        assert len(pending) == 8
        assert quota.status()["spent_usd"] == pytest.approx(8.0)


def test_unreadable_budget_config_is_reported_not_silently_ignored(tmp_path, monkeypatch):
    """A broken config.yaml must not look like "no cap configured"."""
    from lib.quota_gate import gate_policy

    config = tmp_path / "config.yaml"
    config.write_text("budget: [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))

    policy = gate_policy()

    assert policy.active is False
    assert policy.mode == "config_error"
    assert "NOT enforced" in policy.reason
    assert "could not be read" in policy.reason


# ---------------------------------------------------------------------------
# CARD-T19 — the pricing requirement and its explicit exemptions
# ---------------------------------------------------------------------------


def _write_budget_config(
    path,
    *,
    mode: str = "cap",
    total_usd: float = 20.0,
    require_pricing: bool = True,
    exemptions=(),
) -> Path:
    """A budget config the gate can read (exemptions are ``{tool, reason}``)."""
    lines = [
        "budget:",
        f"  mode: {mode}",
        f"  total_usd: {total_usd}",
        f"  require_pricing: {'true' if require_pricing else 'false'}",
    ]
    if exemptions:
        lines.append("  pricing_exemptions:")
        for entry in exemptions:
            lines.append(f"    - tool: {entry['tool']}")
            lines.append(f'      reason: "{entry["reason"]}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestPricingRequirement:
    """A paid call nobody could price cannot be checked against the cap."""

    def test_an_unpriceable_call_is_refused_by_default(self, gate, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG", str(_write_budget_config(tmp_path / "config.yaml"))
        )
        quota, _clock = gate

        with pytest.raises(QuotaPaused) as excinfo:
            quota.reserve("pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True)

        assert excinfo.value.decision.status == STATUS_PAUSED
        assert excinfo.value.decision.reason == REASON_COST_UNKNOWN

    def test_the_requirement_comes_from_the_config_by_default(self, gate, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG", str(_write_budget_config(tmp_path / "config.yaml"))
        )
        quota, _clock = gate

        status = quota.status()

        assert status["require_pricing"] is True
        assert status["require_pricing_source"] == "config"

    def test_an_exempted_tool_is_allowed(self, gate, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG",
            str(
                _write_budget_config(
                    tmp_path / "config.yaml",
                    exemptions=[
                        {"tool": "pixverse_video", "reason": "account plan price"}
                    ],
                )
            ),
        )
        quota, _clock = gate

        entry = quota.reserve(
            "pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True
        )

        assert entry["tool"] == "pixverse_video"
        assert quota.status()["require_pricing"] is True

    def test_another_tool_is_still_refused_with_the_same_config(
        self, gate, tmp_path, monkeypatch
    ):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG",
            str(
                _write_budget_config(
                    tmp_path / "config.yaml",
                    exemptions=[
                        {"tool": "pixverse_video", "reason": "account plan price"}
                    ],
                )
            ),
        )
        quota, _clock = gate

        with pytest.raises(QuotaPaused) as excinfo:
            quota.reserve("vidu", tool="vidu_video", cost_usd=0.0, cost_unknown=True)

        assert excinfo.value.decision.reason == REASON_COST_UNKNOWN

    def test_the_refusal_leaves_no_entry_and_no_pause(self, gate, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG", str(_write_budget_config(tmp_path / "config.yaml"))
        )
        quota, _clock = gate

        with pytest.raises(QuotaPaused):
            quota.reserve("pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True)

        document = json.loads(quota.state_path.read_text(encoding="utf-8"))
        assert document["entries"] == []
        assert document["provider_pauses"] == {}
        assert quota.status()["any_paused"] is False
        # The refusal is visible: it is counted and recorded as an event.
        assert quota.status()["pricing_refusals_today"] == 1
        assert any(
            event.get("reason") == REASON_COST_UNKNOWN
            for event in document["events"]
        )

    def test_a_priced_call_is_not_refused(self, gate, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG", str(_write_budget_config(tmp_path / "config.yaml"))
        )
        quota, _clock = gate

        entry = quota.reserve("pixverse", tool="pixverse_video", cost_usd=1.15)

        assert entry["reserved_usd"] == pytest.approx(1.15)

    def test_the_state_file_wins_over_the_config(self, gate, tmp_path, monkeypatch):
        config = _write_budget_config(tmp_path / "config.yaml", require_pricing=True)
        monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
        quota, _clock = gate
        # The operator switched the requirement off in the state file.
        quota.configure(require_pricing=False)

        entry = quota.reserve("pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True)

        assert entry["tool"] == "pixverse_video"
        status = quota.status()
        assert status["require_pricing"] is False
        assert status["require_pricing_source"] == "state"

    def test_a_mismatch_between_state_and_config_is_reported(
        self, gate, tmp_path, monkeypatch
    ):
        from lib.quota_gate import require_pricing_policy

        config = _write_budget_config(tmp_path / "config.yaml", require_pricing=True)
        monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
        quota, _clock = gate
        quota.configure(require_pricing=False)

        policy = require_pricing_policy(quota.state_path)

        assert policy["require_pricing"] is False
        assert policy["state_value"] is False
        assert policy["config_value"] is True
        assert policy["mismatch"] is True

    def test_an_exemption_without_a_reason_is_rejected(self, tmp_path, monkeypatch):
        from lib.config_model import OpenMontageConfig
        from lib.quota_gate import budget_config, gate_policy

        config = tmp_path / "config.yaml"
        config.write_text(
            "budget:\n"
            "  mode: cap\n"
            "  total_usd: 20.0\n"
            "  pricing_exemptions:\n"
            "    - tool: pixverse_video\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))

        # The config is refused: an exemption without a reason is a hole.
        with pytest.raises(Exception):
            OpenMontageConfig.load(config)

        # The rejected list does not take effect, but the daily cap keeps
        # working — a typo in the exemptions must not disarm the budget.
        budget = budget_config(config)
        assert budget is not None
        assert budget.total_usd == pytest.approx(20.0)
        assert budget.pricing_exemptions == []

        policy = gate_policy(tmp_path / "quota_state.json", config_path=config)
        assert policy.active is True
        assert policy.mode == "cap"
        assert "could not be read" in policy.reason

    def test_the_requirement_is_on_even_without_a_config(self, gate, tmp_path, monkeypatch):
        from lib.quota_gate import require_pricing_policy

        monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "absent.yaml"))
        quota, _clock = gate

        policy = require_pricing_policy(quota.state_path)

        # No config file: the model defaults apply, and they require a price.
        assert policy["require_pricing"] is True
        assert policy["require_pricing_source"] == "config"


class TestPricingPrecedence:
    """Only the operator's own switch overrides the repository config."""

    def test_a_legacy_state_file_does_not_override_the_config(self, tmp_path, monkeypatch):
        """A state file written before the switch existed is not a choice."""
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG",
            str(_write_budget_config(tmp_path / "config.yaml", require_pricing=True)),
        )
        state = tmp_path / "quota_state.json"
        state.write_text(
            json.dumps({"version": "1.0", "require_pricing": False, "entries": []}),
            encoding="utf-8",
        )
        quota = QuotaGate(state)

        with pytest.raises(QuotaPaused) as excinfo:
            quota.reserve("pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True)

        assert excinfo.value.decision.reason == REASON_COST_UNKNOWN
        assert quota.status()["require_pricing_source"] == "config"

    def test_the_config_decides_after_the_gate_was_armed(self, tmp_path, monkeypatch):
        """Arming the gate does not freeze the config's switch into it."""
        config = _write_budget_config(tmp_path / "config.yaml", require_pricing=True)
        monkeypatch.setenv("OPENMONTAGE_CONFIG", str(config))
        quota = QuotaGate(tmp_path / "quota_state.json")
        quota.configure(daily_limit_usd=20.0)

        assert quota.status()["require_pricing"] is True
        assert quota.status()["require_pricing_source"] == "config"

    def test_the_operator_switch_wins_over_the_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv(
            "OPENMONTAGE_CONFIG",
            str(_write_budget_config(tmp_path / "config.yaml", require_pricing=True)),
        )
        quota = QuotaGate(tmp_path / "quota_state.json")
        quota.configure(require_pricing=False)

        entry = quota.reserve("pixverse", tool="pixverse_video", cost_usd=0.0, cost_unknown=True)

        assert entry["tool"] == "pixverse_video"
        assert quota.status()["require_pricing"] is False
        assert quota.status()["require_pricing_source"] == "state"
