"""CARD-T05 — every paid tool declares how its cost is observed.

The registry is the choke point: a metered / membership tool without a
``cost_reporting`` declaration must fail registration, ``unavailable`` needs a
reason, and a membership tool must carry a *positive* fixed cost so a
subscription call is never recorded as 0.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import lib.events as events  # noqa: E402
from tools.base_tool import BaseTool, ToolResult, ToolRuntime, _cost_source  # noqa: E402
from tools.billing_models import BILLING_MODELS  # noqa: E402
from tools.cost_reporting import (  # noqa: E402
    COST_REPORTING,
    COST_REPORTING_MODES,
    COST_REPORTING_REASONS,
    MEMBERSHIP_FIXED_COSTS,
    FixedCost,
)
from tools.tool_registry import ToolRegistry  # noqa: E402

PAID_MODELS = ("metered", "membership")


class _PaidTool(BaseTool):
    name = "test_paid_tool"
    billing_model = "metered"
    cost_reporting = "provider"
    runtime = ToolRuntime.API

    def execute(self, params):
        return ToolResult(success=True, data={})


class _MeteredFixedTool(BaseTool):
    name = "test_metered_fixed"
    billing_model = "metered"
    cost_reporting = "fixed"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _UndeclaredCostTool(BaseTool):
    name = "test_undeclared_cost"
    billing_model = "metered"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _InvalidCostTool(BaseTool):
    name = "test_invalid_cost"
    billing_model = "metered"
    cost_reporting = "guesswork"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _UnavailableWithoutReasonTool(BaseTool):
    name = "test_unavailable_no_reason"
    billing_model = "metered"
    cost_reporting = "unavailable"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _MismatchedCostTool(BaseTool):
    name = "molica_video"
    billing_model = "membership"
    cost_reporting = "provider"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _MembershipTool(BaseTool):
    name = "test_membership_tool"
    billing_model = "membership"
    cost_reporting = "fixed"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _MembershipUnavailableTool(BaseTool):
    name = "test_membership_unavailable"
    billing_model = "membership"
    cost_reporting = "unavailable"
    cost_reporting_reason = "the account exposes no per-call charge"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _LocalTool(BaseTool):
    name = "test_local_tool"
    billing_model = "local"

    def execute(self, params):
        return ToolResult(success=True, data={})


def _finish_event(project: Path) -> dict:
    """The finish event of the last call in a project workspace."""
    return _last_event(project, "finish")


def _error_event(project: Path) -> dict:
    """The error event of the last call in a project workspace."""
    return _last_event(project, "error")


def _last_event(project: Path, name: str) -> dict:
    events_file = project / "events.jsonl"
    matches = [
        json.loads(line)
        for line in events_file.read_text(encoding="utf-8").splitlines()
        if line and json.loads(line).get("event") == name
    ]
    assert matches, f"no {name} event was emitted"
    return matches[-1]


class TestCostReportingTable:
    def test_every_mode_is_valid(self):
        assert set(COST_REPORTING.values()) <= COST_REPORTING_MODES

    def test_every_paid_tool_has_an_explicit_declaration(self):
        paid = {name for name, model in BILLING_MODELS.items() if model in PAID_MODELS}
        assert paid
        missing = sorted(paid - set(COST_REPORTING))
        assert missing == [], f"paid tools without a cost_reporting entry: {missing}"

    def test_no_entry_for_a_free_tool(self):
        local = {name for name, model in BILLING_MODELS.items() if model == "local"}
        assert local & set(COST_REPORTING) == set()

    def test_every_unavailable_tool_has_a_reason(self):
        unavailable = [name for name, mode in COST_REPORTING.items() if mode == "unavailable"]
        assert unavailable
        for name in unavailable:
            assert COST_REPORTING_REASONS.get(name, "").strip(), name

    def test_no_reason_without_an_unavailable_declaration(self):
        for name in COST_REPORTING_REASONS:
            assert COST_REPORTING.get(name) == "unavailable", name

    def test_membership_tools_are_fixed(self):
        for name, model in BILLING_MODELS.items():
            if model == "membership":
                assert COST_REPORTING[name] == "fixed", name


class TestMembershipFixedCost:
    def test_fixed_cost_is_never_zero(self):
        assert MEMBERSHIP_FIXED_COSTS
        for name, entry in MEMBERSHIP_FIXED_COSTS.items():
            assert entry.amount > 0, name
            assert entry.unit, name
            assert entry.basis, name

    def test_membership_tool_has_a_positive_fixed_cost(self):
        entry = MEMBERSHIP_FIXED_COSTS["molica_video"]
        assert entry.amount > 0
        assert entry.unit == "credits"

    def test_usd_is_unknown_until_the_account_is_priced(self, monkeypatch):
        entry = FixedCost(amount=105.0, unit="credits", basis="x",
                          usd_flat_env="TEST_FLAT", usd_rate_env="TEST_RATE")
        monkeypatch.delenv("TEST_FLAT", raising=False)
        monkeypatch.delenv("TEST_RATE", raising=False)
        assert entry.usd() is None
        monkeypatch.setenv("TEST_RATE", "0.002")
        assert entry.usd() == pytest.approx(0.21)

    def test_a_membership_call_is_never_recorded_as_zero(self, tmp_path, monkeypatch):
        """The recorded membership charge is positive, and cost_source says so."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                # An unpriced but real charge: the tool knows it was billed
                # but not how much in cash.
                return ToolResult(success=True, cost_usd=None)

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert finish["fixed_cost_amount"] == 42.0
        assert finish["fixed_cost_amount"] > 0
        assert finish["fixed_cost_unit"] == "credits"
        assert finish["cost_source"] == "membership"
        # Unpriced is "unknown", never a fake zero.
        assert finish.get("cost_usd") is None

    def test_a_priced_account_records_the_fixed_cost_as_usd(self, tmp_path, monkeypatch):
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(
                amount=42.0,
                unit="credits",
                basis="test",
                usd_flat_env="TEST_MEMBERSHIP_USD",
            ),
        )
        monkeypatch.setenv("TEST_MEMBERSHIP_USD", "0.25")
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(success=True, cost_usd=None)

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert finish["cost_usd"] == pytest.approx(0.25)
        assert finish["cost_usd"] > 0
        assert finish["fixed_cost_usd"] == pytest.approx(0.25)

    def test_a_call_that_incurred_no_charge_records_no_fixed_cost(self, tmp_path, monkeypatch):
        """Collecting an already-paid task costs nothing: do not double-count."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(success=True, cost_usd=0.0)

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish
        assert finish["cost_usd"] == 0.0

    def test_a_failed_call_records_no_fixed_cost(self, tmp_path, monkeypatch):
        """A call rejected before the provider was reached cost nothing."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(success=False, error="prompt is required")

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish

    def test_a_post_submission_failure_still_records_the_charge(self, tmp_path, monkeypatch):
        """A submission that timed out was paid for: the charge must show."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                # The provider took the credits, then the poll timed out.
                return ToolResult(
                    success=False,
                    error="request timed out after 600s",
                    data={"resumable": True},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert finish["fixed_cost_amount"] == 42.0
        assert finish["cost_source"] == "membership"

    def test_a_local_rejection_records_no_charge(self, tmp_path, monkeypatch):
        """"Credits are too low / no task was created" never charged anything."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(
                    success=False,
                    error=(
                        "No Molica model could serve this run. needs 105 "
                        "credits, balance is 500. No task was created."
                    ),
                    data={"credits_balance": 500},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish
        assert finish.get("cost_usd") in (None, 0.0)

    def test_a_free_membership_call_records_no_charge(self, tmp_path, monkeypatch):
        """A membership's free standard queue spends 0 credits: no charge."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                # The tool priced the call in its own unit: 0 credits.
                return ToolResult(
                    success=True,
                    cost_usd=None,
                    data={"credits_required": 0, "credits_source": "static"},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish

    def test_a_free_queue_failure_records_no_charge(self, tmp_path, monkeypatch):
        """A failed run whose task was free (0 credits) is not a charge.

        The provider accepted the call (it has a resumable task id), but the
        standard queue spends nothing — the reported unit price must win over
        the "accepted means charged" fallback.
        """
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(
                    success=False,
                    error="The task is still running; collect it later.",
                    data={
                        "credits_required": 0,
                        "resumable": True,
                        "video_id": "task-1",
                    },
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish

    def test_a_charged_membership_call_records_the_charge(self, tmp_path, monkeypatch):
        """The tool's measured units win over the table's floor."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(
                    success=True,
                    cost_usd=None,
                    data={"credits_required": 105, "credits_source": "static"},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert finish["fixed_cost_amount"] == 105.0
        assert finish["fixed_cost_unit"] == "credits"
        assert finish["cost_source"] == "membership"

    def test_an_unpriced_charge_is_unknown_not_a_fake_zero(self, tmp_path, monkeypatch):
        """cost_usd must not be 0.0 next to a positive fixed charge."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                # The default cost_usd of a failed ToolResult is 0.0.
                return ToolResult(
                    success=False,
                    error="request timed out after 600s",
                    data={"video_id": "task-9", "resumable": True},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert finish["fixed_cost_amount"] == 42.0
        assert finish.get("cost_usd") is None

    def test_an_exception_after_the_submission_records_no_charge(self, tmp_path, monkeypatch):
        """Without evidence, a raised failure is not billed.

        A membership tool that fails after the provider accepted the request
        must report the submission evidence (a task id, ``resumable``) in its
        result; an exception carries no such evidence.
        """
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                raise TimeoutError("request timed out after 600s")

        with pytest.raises(TimeoutError):
            _Tool().execute({"output_path": str(project / "out.mp4")})
        error = _error_event(project)
        assert "fixed_cost_amount" not in error

    def test_a_local_exception_records_no_charge(self, tmp_path, monkeypatch):
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                raise ValueError("prompt is required")

        with pytest.raises(ValueError):
            _Tool().execute({"output_path": str(project / "out.mp4")})
        error = _error_event(project)
        assert "fixed_cost_amount" not in error

    def test_a_refunded_call_records_no_fixed_cost(self, tmp_path, monkeypatch):
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_tool",
            FixedCost(amount=42.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        class _Tool(BaseTool):
            name = "test_membership_tool"
            billing_model = "membership"
            cost_reporting = "fixed"
            runtime = ToolRuntime.API

            def execute(self, params):
                return ToolResult(
                    success=False,
                    error="provider error",
                    data={"refunded": True},
                )

        _Tool().execute({"output_path": str(project / "out.mp4")})
        finish = _finish_event(project)
        assert "fixed_cost_amount" not in finish

    def test_the_declaration_survives_registration_bypass(self, tmp_path, monkeypatch):
        """A tool used without the registry keeps its declaration."""
        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "molica_video",
            FixedCost(amount=7.0, unit="credits", basis="test"),
        )
        project = tmp_path / "demo"
        project.mkdir()

        from tools.video.molica_video import MolicaVideo

        tool = MolicaVideo()
        assert tool.cost_reporting is None  # never registered
        assert tool.resolved_cost_reporting() == "fixed"
        assert tool.get_info()["cost_reporting"] == "fixed"


class TestRegistryEnforcement:
    def test_paid_tool_without_declaration_fails_registration(self):
        with pytest.raises(ValueError, match="no cost_reporting declaration"):
            ToolRegistry().register(_UndeclaredCostTool())

    def test_invalid_mode_fails_registration(self):
        with pytest.raises(ValueError, match="invalid cost_reporting"):
            ToolRegistry().register(_InvalidCostTool())

    def test_unavailable_without_reason_fails_registration(self):
        with pytest.raises(ValueError, match="without a cost_reporting_reason"):
            ToolRegistry().register(_UnavailableWithoutReasonTool())

    def test_class_declaration_must_match_the_central_map(self):
        with pytest.raises(ValueError, match="keep one source of truth"):
            ToolRegistry().register(_MismatchedCostTool())

    def test_fixed_requires_a_positive_fixed_cost_entry(self, monkeypatch):
        monkeypatch.setitem(MEMBERSHIP_FIXED_COSTS, "test_membership_tool", None)
        with pytest.raises(ValueError, match="no positive fixed cost"):
            ToolRegistry().register(_MembershipTool())

    def test_membership_tool_must_be_fixed(self, monkeypatch):
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_membership_unavailable",
            FixedCost(amount=1.0, unit="credits", basis="x"),
        )
        with pytest.raises(ValueError, match="must declare cost_reporting='fixed'"):
            ToolRegistry().register(_MembershipUnavailableTool())
    def test_fixed_is_reserved_for_membership_tools(self, monkeypatch):
        monkeypatch.setitem(
            MEMBERSHIP_FIXED_COSTS,
            "test_metered_fixed",
            FixedCost(amount=1.0, unit="credits", basis="x"),
        )
        with pytest.raises(ValueError, match="not a membership/subscription tool"):
            ToolRegistry().register(_MeteredFixedTool())

    def test_free_tool_needs_no_declaration(self):
        registry = ToolRegistry()
        registry.register(_LocalTool())
        assert registry.get("test_local_tool").cost_reporting is None

    def test_declaration_is_resolved_onto_the_tool(self):
        registry = ToolRegistry()
        registry.register(_PaidTool())
        tool = registry.get("test_paid_tool")
        assert tool.cost_reporting == "provider"

    def test_discovered_tools_all_register(self):
        registry = ToolRegistry()
        registry.discover()
        for name, tool in registry._tools.items():
            if tool.billing_model in PAID_MODELS:
                assert tool.cost_reporting in COST_REPORTING_MODES, name
                if tool.cost_reporting == "unavailable":
                    assert tool.cost_reporting_reason, name


class TestCostSource:
    def test_fixed_membership_is_not_provider_reported(self):
        class _Tool(_PaidTool):
            name = "test_fixed_source"
            cost_reporting = "fixed"

        assert _cost_source(_Tool(), ToolResult(success=True), 0.0) == "membership"

    def test_unavailable_is_an_enumerated_exception(self):
        class _Tool(_PaidTool):
            name = "test_unavailable_source"
            cost_reporting = "unavailable"

        assert _cost_source(_Tool(), ToolResult(success=True), 0.0) == "declared_unavailable"

    def test_an_unregistered_tool_keeps_its_declaration(self):
        """The central table answers even when the registry never ran."""
        from tools.text.bailian_chat import BailianChat

        tool = BailianChat()
        assert tool.cost_reporting is None
        assert tool.resolved_cost_reporting() == "unavailable"
        assert _cost_source(tool, ToolResult(success=True), 0.0) == "declared_unavailable"

    def test_cache_hit_wins_over_every_declaration(self):
        class _Tool(_PaidTool):
            name = "test_cache_source"
            cost_reporting = "fixed"

        assert (
            _cost_source(_Tool(), ToolResult(success=True, from_cache=True), 0.0)
            == "cache_hit"
        )
