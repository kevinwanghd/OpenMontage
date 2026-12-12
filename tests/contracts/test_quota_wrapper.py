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

    #: How many times the provider was actually called (CARD-T19: a refused
    #: call must not reach the provider).
    submissions = 0

    def estimate_cost(self, inputs):
        raise RuntimeError("this provider cannot price the call")

    def execute(self, inputs):
        type(self).submissions += 1
        return ToolResult(success=True, data={"ok": True}, cost_usd=None)


class _LocalTool(BaseTool):
    name = "test_quota_local_tool"
    provider = "local"
    runtime = ToolRuntime.LOCAL
    billing_model = "local"

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True}, cost_usd=0.0)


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
    """An active gate (state file present) with a tiny daily cap.

    The pricing requirement is off here on purpose: these tests are about
    reserves, points and balances. CARD-T19's pricing behaviour has its own
    tests below.
    """
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))
    gate = QuotaGate(state)
    gate.configure(daily_limit_usd=1.0, require_pricing=False)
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


# ---------------------------------------------------------------------------
# CARD-T19 — the pricing requirement at the wrapper
# ---------------------------------------------------------------------------


def _write_budget_config(path, *, mode="cap", exemptions=(), require_pricing=True):
    lines = [
        "budget:",
        f"  mode: {mode}",
        "  total_usd: 20.0",
        f"  require_pricing: {'true' if require_pricing else 'false'}",
    ]
    if exemptions:
        lines.append("  pricing_exemptions:")
        for entry in exemptions:
            lines.append(f"    - tool: {entry['tool']}")
            lines.append(f'      reason: "{entry["reason"]}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture()
def pricing_gate(tmp_path, monkeypatch):
    """A gate that requires a price, configured from config.yaml."""
    _write_budget_config(tmp_path / "config.yaml")
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))
    QuotaGate(state).configure(daily_limit_usd=100.0)
    return state


def test_an_unpriceable_paid_call_is_refused_before_the_provider(tmp_path, pricing_gate):
    """CARD-T19: a call nobody could price never reaches the provider."""
    _UnpricedTool.submissions = 0
    out = _project(tmp_path)

    result = _UnpricedTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is False
    assert result.data["failure_kind"] == "quota_paused"
    assert result.data["quota"]["reason"] == "cost_unknown"
    # No provider call, no ledger entry, no reservation.
    assert _UnpricedTool.submissions == 0
    assert _jobs(tmp_path) == []
    document = json.loads(pricing_gate.read_text(encoding="utf-8"))
    assert document["entries"] == []


def test_an_exempted_unpriceable_call_is_allowed(tmp_path, monkeypatch):
    """CARD-T19: the exemption list is the way through, and it is explicit."""
    _write_budget_config(
        tmp_path / "config.yaml",
        exemptions=[
            {
                "tool": "test_quota_unpriced_tool",
                "reason": "the provider quotes the price in the response",
            }
        ],
    )
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    state = tmp_path / "quota_state.json"
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(state))
    QuotaGate(state).configure(daily_limit_usd=100.0)
    _UnpricedTool.submissions = 0
    out = _project(tmp_path)

    result = _UnpricedTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is True
    assert _UnpricedTool.submissions == 1
    status = QuotaGate(state).provider_status("pixverse")
    assert status["unpriced_submissions_today"] == 1


def test_a_local_tool_is_unaffected(tmp_path, pricing_gate):
    """CARD-T19 negative control: a free tool is never a pricing problem."""
    out = _project(tmp_path)

    result = _LocalTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is True


@pytest.mark.parametrize("mode", ["warn", "observe"])
def test_warn_and_observe_do_not_enforce_the_pricing_requirement(tmp_path, monkeypatch, mode):
    """CARD-T19 negative control: warn/observe behaviour is unchanged."""
    _write_budget_config(tmp_path / "config.yaml", mode=mode)
    monkeypatch.setenv("OPENMONTAGE_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("OPENMONTAGE_QUOTA_STATE", str(tmp_path / "quota_state.json"))
    reset_quota_warning_state()
    _UnpricedTool.submissions = 0
    out = _project(tmp_path)

    result = _UnpricedTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is True
    assert _UnpricedTool.submissions == 1
    assert not (tmp_path / "quota_state.json").exists()


class _ComputedZeroTool(BaseTool):
    """A paid tool that computes its own price — and the price is zero."""

    name = "test_quota_computed_zero_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"
    cost_reporting = "provider"

    def estimate_cost(self, inputs):
        # A promotion: the tool knows the call is free.
        return 0.0

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True}, cost_usd=0.0)


class _UnobservableZeroTool(BaseTool):
    """A paid tool that declares its cost as not observable and returns zero."""

    name = "test_quota_unobservable_zero_tool"
    provider = "pixverse"
    runtime = ToolRuntime.API
    billing_model = "metered"
    cost_reporting = "unavailable"

    def estimate_cost(self, inputs):
        return 0.0

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True}, cost_usd=0.0)


def test_a_computed_zero_is_a_price_not_a_hole(tmp_path, pricing_gate):
    """CARD-T19: a zero the tool computed is a price, not a missing one."""
    out = _project(tmp_path)

    result = _ComputedZeroTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is True
    status = QuotaGate(pricing_gate).provider_status("pixverse")
    assert status["unpriced_submissions_today"] == 0


def test_a_zero_from_a_tool_without_a_price_path_is_refused(tmp_path, pricing_gate):
    """CARD-T19: a tool that declares no price path cannot price the call."""
    out = _project(tmp_path)

    result = _UnobservableZeroTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is False
    assert result.data["failure_kind"] == "quota_paused"
    assert result.data["quota"]["reason"] == "cost_unknown"
