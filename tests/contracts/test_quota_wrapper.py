"""CARD-T06a — the quota gate blocks the paid call, not just the report.

The wrapper is the enforcement point: a metered tool must not reach its
provider while the gate is paused, and the refusal must leave no ledger entry
behind (nothing was submitted, so nothing may look submitted).

The gate also has to stay out of the way of calls that submit nothing: a
quote, a cache hit and a provider-reported balance are not new spend.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from lib.asset_cache import reset_default_asset_cache
from lib.quota_gate import QuotaGate, QuotaPaused
from tools.base_tool import BaseTool, Determinism, ToolResult, ToolRuntime
from tools.base_tool import reset_quota_warning_state


class _PaidTool(BaseTool):
    name = "test_quota_paid_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def estimate_cost(self, inputs):
        return 0.5

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True}, cost_usd=0.4)


class _TimeoutTool(BaseTool):
    name = "test_quota_timeout_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def estimate_cost(self, inputs):
        return 0.5

    def execute(self, inputs):
        raise TimeoutError("provider timed out")


class _UnpricedTool(BaseTool):
    name = "test_quota_unpriced_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def estimate_cost(self, inputs):
        raise RuntimeError("this provider cannot price the call")

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True}, cost_usd=None)


class _QuoteTool(BaseTool):
    name = "test_quota_quote_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"
    input_schema = {"properties": {"dry_run": {"type": "boolean"}}}

    def estimate_cost(self, inputs):
        return 0.5

    def execute(self, inputs):
        if inputs.get("dry_run"):
            return ToolResult(success=True, data={"quote": True})
        return ToolResult(success=True, data={"ok": True}, cost_usd=0.5)


class _MembershipTool(BaseTool):
    name = "test_quota_membership_tool"
    provider = "molica"
    runtime = ToolRuntime.API
    billing_model = "membership"

    def estimate_points(self, inputs):
        return 105.0

    def execute(self, inputs):
        return ToolResult(
            success=True,
            data={"ok": True, "credits_balance": 2775},
            cost_usd=0.0,
        )


class _CacheableTool(BaseTool):
    name = "test_quota_cacheable_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"
    determinism = Determinism.DETERMINISTIC
    idempotency_key_fields = ["prompt"]

    def estimate_cost(self, inputs):
        return 0.5

    def execute(self, inputs):
        out = Path(inputs["output_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"cached-bytes")
        return ToolResult(
            success=True,
            data={"ok": True},
            artifacts=[str(out)],
            cost_usd=0.5,
        )


def _project(tmp_path):
    (tmp_path / "proj" / "artifacts").mkdir(parents=True)
    return tmp_path / "proj" / "artifacts" / "out.png"


def _jobs(tmp_path):
    path = tmp_path / "proj" / "artifacts" / "generation_jobs.json"
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture()
def quota_state(tmp_path, monkeypatch):
    """An active gate (state file present) with a tiny daily cap."""
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))
    gate = QuotaGate(state)
    gate.configure(daily_limit_usd=1.0)
    return gate


@pytest.fixture(autouse=True)
def clean_owned_cache():
    reset_default_asset_cache()
    yield
    reset_default_asset_cache()


def _write_config(tmp_path, mode: str, total_usd: float = 10.0) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text(
        f"budget:\n  mode: {mode}\n  total_usd: {total_usd}\n", encoding="utf-8"
    )
    return config


def test_cap_mode_activates_the_gate_without_a_state_file(tmp_path, monkeypatch):
    """budget.mode=cap turns the configured number into a real hard cap."""
    _write_config(tmp_path, "cap", total_usd=0.40)
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))
    reset_quota_warning_state()

    out = _project(tmp_path)
    # The call's estimate (0.5) is over the configured cap (0.40). The refusal
    # is a normal tool failure, not a new exception escaping execute().
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is False
    assert result.data["failure_kind"] == "quota_paused"

    assert state.is_file()
    gate = QuotaGate(state)
    assert gate.status()["daily_limit_usd"] == pytest.approx(0.40)
    assert gate.check("pixverse", cost_usd=0.1).paused


def test_warn_mode_warns_once_and_does_not_block(tmp_path, monkeypatch, caplog):
    """Without a cap the gate stays inactive, but it says so — once."""
    _write_config(tmp_path, "warn")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))
    reset_quota_warning_state()

    out = _project(tmp_path)
    with caplog.at_level(logging.WARNING, logger="tools.base_tool"):
        first = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
        second = _PaidTool().execute({"output_path": str(out), "prompt": "a dog"})

    assert first.success is True
    assert second.success is True
    warnings = [r for r in caplog.records if "quota gate inactive" in r.getMessage()]
    assert len(warnings) == 1
    assert "NOT enforced" in warnings[0].getMessage()
    # No state file was created: warn mode does not invent a cap.
    assert not (tmp_path / "quota_state.json").exists()


def test_observe_mode_also_stays_inactive(tmp_path, monkeypatch, caplog):
    _write_config(tmp_path, "observe")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))
    reset_quota_warning_state()

    out = _project(tmp_path)
    with caplog.at_level(logging.WARNING, logger="tools.base_tool"):
        result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is True
    warnings = [r for r in caplog.records if "quota gate inactive" in r.getMessage()]
    assert len(warnings) == 1
    assert not (tmp_path / "quota_state.json").exists()


def test_unconfigured_gate_does_not_change_behaviour(tmp_path, monkeypatch):
    # No state file -> the gate is inactive and paid calls behave as before.
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "absent_state.json"))
    out = _project(tmp_path)
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is True


def test_paused_gate_refuses_the_paid_call(tmp_path, quota_state):
    quota_state.record("pixverse", cost_usd=5.0)

    out = _project(tmp_path)
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is False
    assert result.data["failure_kind"] == "quota_paused"

    # Nothing was submitted, so nothing may look submitted.
    assert _jobs(tmp_path) == []


def test_unknown_outcome_keeps_the_reserve_counted(tmp_path, quota_state):
    out = _project(tmp_path)
    with pytest.raises(TimeoutError):
        _TimeoutTool().execute({"output_path": str(out), "prompt": "a cat"})

    status = quota_state.provider_status("pixverse")
    # The reserve of an unknown submission stays counted: the provider may
    # already have billed it.
    assert status["spent_usd_today"] == pytest.approx(0.5)
    assert quota_state.check("pixverse", cost_usd=0.6).paused


def test_successful_call_settles_the_reserve(tmp_path, quota_state):
    out = _project(tmp_path)
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is True

    status = quota_state.provider_status("pixverse")
    assert status["submissions_today"] == 1
    assert status["spent_usd_today"] == pytest.approx(0.4)
    assert status["reserved_points_today"] == pytest.approx(0.0)


def test_a_quote_is_not_a_submission(tmp_path, quota_state):
    out = _project(tmp_path)
    result = _QuoteTool().execute(
        {"output_path": str(out), "prompt": "a cat", "dry_run": True}
    )
    assert result.success is True

    status = quota_state.provider_status("pixverse")
    assert status["reservations_today"] == 0
    assert status["spent_usd_today"] == pytest.approx(0.0)


def test_a_cache_hit_is_not_a_submission(tmp_path, quota_state, monkeypatch):
    monkeypatch.setenv("OPENMONTAGE_ASSET_CACHE", "1")
    monkeypatch.setenv("OPENMONTAGE_ASSET_CACHE_DIR", str(tmp_path / "cache"))

    first = _project(tmp_path)
    _CacheableTool().execute({"output_path": str(first), "prompt": "a cat"})

    second = tmp_path / "proj" / "artifacts" / "second.png"
    _CacheableTool().execute({"output_path": str(second), "prompt": "a cat"})

    status = quota_state.provider_status("pixverse")
    # Only the first call really generated something.
    assert status["reservations_today"] == 1
    assert status["spent_usd_today"] == pytest.approx(0.5)


def test_membership_points_and_balance_are_recorded(tmp_path, quota_state):
    out = _project(tmp_path)
    result = _MembershipTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is True

    status = quota_state.provider_status("molica")
    assert status["consumed_points_today"] == pytest.approx(105.0)
    # The provider reported its own balance; the gate keeps it fresh.
    assert status["balance"] == pytest.approx(2775.0)


def test_unpriced_calls_are_marked_not_hidden(tmp_path, quota_state):
    out = _project(tmp_path)
    result = _UnpricedTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is True

    status = quota_state.provider_status("pixverse")
    assert status["unpriced_submissions_today"] == 1
    assert status["spent_usd_today"] == pytest.approx(0.0)


def test_unusable_gate_fails_closed_with_a_tool_result(tmp_path, monkeypatch):
    """A corrupt quota state must not crash the caller or reach the provider."""
    import tools.base_tool as base_tool
    from lib.quota_gate import QuotaGateError

    def broken_reserve(tool, inputs):
        raise QuotaGateError("quota state is unreadable")

    monkeypatch.setattr(base_tool, "_quota_reserve", broken_reserve)
    out = _project(tmp_path)
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is False
    assert result.data["failure_kind"] == "quota_unavailable"
    assert _jobs(tmp_path) == []
