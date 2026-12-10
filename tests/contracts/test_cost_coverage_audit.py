"""CARD-T05 segment 2 — the reproducible cost-coverage audit.

The KPI: of every registered paid tool (``runtime in {api, hybrid}`` and
``billing_model != "local"``), at least 99% must carry a cost source other
than ``unreported``, and every exception must be enumerable with a reason.
The denominator comes from the registry, never from a hand-written list.
Negative controls prove the filter itself: a local tool is not in the fleet,
an ``unavailable`` without a reason is not covered, and a zero price is not
a price.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.cost_coverage_audit import (  # noqa: E402
    COVERAGE_THRESHOLD,
    _outcome_for,
    audit,
    extracted_cost,
    paid_tools,
    published_price,
)
from tools.base_tool import BaseTool, ToolResult  # noqa: E402
from tools.cost_reporting import (  # noqa: E402
    COST_REPORTING,
    COST_REPORTING_REASONS,
    MEMBERSHIP_FIXED_COSTS,
)
from tools.provider_cost_extraction import PROVIDER_COST_EXTRACTION  # noqa: E402
from tools.tool_registry import registry  # noqa: E402

FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "cost"


@pytest.fixture(scope="module")
def report():
    registry.discover()
    return audit(registry=registry, fixture_dir=FIXTURE_DIR)


def _stub(name: str, *, runtime="api", billing="metered", mode=None, **extra):
    return SimpleNamespace(
        name=name,
        runtime=runtime,
        billing_model=billing,
        cost_reporting=mode,
        input_schema={},
        **extra,
    )


class TestTheFleet:
    def test_denominator_is_computed_from_the_registry(self, report):
        registry.discover()
        expected = {tool.name for tool in paid_tools(registry)}
        assert {outcome.tool for outcome in report.outcomes} == expected
        assert report.denominator == len(expected)
        assert report.denominator > 50  # the paid fleet is real, not a stub

    def test_local_tools_are_not_in_the_denominator(self, report):
        registry.discover()
        local = [
            name
            for name, tool in registry._tools.items()
            if tool.billing_model == "local" or str(getattr(tool.runtime, "value", tool.runtime)) in ("local", "local_gpu")
        ]
        assert local
        audited = {outcome.tool for outcome in report.outcomes}
        assert not (set(local) & audited)

    def test_paid_tools_filter_is_runtime_and_billing_scoped(self):
        fleet = {"api_metered", "hybrid_membership"}

        class _Reg:
            _tools = {
                "api_metered": _stub("api_metered", billing="metered"),
                "hybrid_membership": _stub("hybrid_membership", runtime="hybrid", billing="membership"),
                "api_none": _stub("api_none", billing=None),
                "api_local": _stub("api_local", billing="local"),
                "local_metered": _stub("local_metered", runtime="local"),
                "localgpu_metered": _stub("localgpu_metered", runtime="local_gpu"),
            }

        assert [tool.name for tool in paid_tools(_Reg())] == sorted(fleet)


class TestCoverage:
    def test_coverage_reaches_the_card_threshold(self, report):
        assert report.threshold == COVERAGE_THRESHOLD == 0.99
        assert report.ratio >= COVERAGE_THRESHOLD, [
            outcome.tool for outcome in report.uncovered
        ]
        assert report.passed

    def test_no_paid_tool_is_left_unreported(self, report):
        assert report.uncovered == []

    def test_exceptions_are_enumerable_and_each_carries_a_reason(self, report):
        for outcome in report.exceptions:
            assert outcome.cost_reporting == "unavailable", outcome.tool
            assert outcome.reason.strip(), outcome.tool
            assert outcome.covered, outcome.tool
            # The reason is the central table's, not invented by the audit.
            assert COST_REPORTING_REASONS.get(outcome.tool) == outcome.reason

    def test_every_unavailable_declaration_in_the_table_shows_as_an_exception(self, report):
        audited = {outcome.tool for outcome in report.exceptions}
        in_fleet = {
            outcome.tool for outcome in report.outcomes
        }
        declared = {
            name for name, mode in COST_REPORTING.items() if mode == "unavailable"
        }
        assert (declared & in_fleet) <= audited

    def test_each_covered_tool_traces_to_a_real_cost_source(self, report):
        registry.discover()
        for outcome in report.outcomes:
            if not outcome.covered or outcome.exception:
                continue  # declared exceptions are audited separately
            assert outcome.evidence in {
                "provider_response",
                "published_price",
                "membership_fixed_cost",
                "known_zero",
            }, outcome.tool
            tool = registry._tools[outcome.tool]
            if outcome.evidence == "published_price":
                assert published_price(tool) is not None, outcome.tool
            if outcome.evidence == "membership_fixed_cost":
                assert MEMBERSHIP_FIXED_COSTS[outcome.tool].amount > 0, outcome.tool

    def test_provider_response_tools_extract_from_recorded_fixtures(self, report):
        registry.discover()
        for outcome in report.outcomes:
            if outcome.evidence != "provider_response":
                continue
            tool = registry._tools[outcome.tool]
            assert extracted_cost(tool, FIXTURE_DIR) is not None, outcome.tool
            spec = PROVIDER_COST_EXTRACTION.get(outcome.tool)
            assert spec is not None and spec.kind == "response_usage", outcome.tool


class TestNegativeControls:
    def test_unavailable_without_a_reason_is_not_covered(self):
        outcome = _outcome_for(_stub("totally_made_up_tool", mode="unavailable"), None)
        assert outcome.cost_source == "declared_unavailable"
        assert outcome.exception
        assert not outcome.covered  # an exception must be *named*, not blank

    def test_declared_unavailable_with_a_reason_is_covered(self):
        outcome = _outcome_for(_stub("vidu_video"), None)
        assert outcome.cost_source == "declared_unavailable"
        assert outcome.covered and outcome.exception

    def test_fixed_mode_without_a_membership_entry_is_not_covered(self):
        outcome = _outcome_for(_stub("unpriced_membership", mode="fixed"), None)
        assert outcome.cost_source == "membership"
        assert not outcome.covered

    def test_the_real_membership_tool_is_covered(self):
        outcome = _outcome_for(_stub("molica_video"), None)
        assert outcome.cost_source == "membership"
        assert outcome.covered
        assert "credits" in outcome.detail

    def test_a_zero_price_is_not_a_cost_path(self):
        outcome = _outcome_for(
            _stub(
                "free_looking_tool",
                mode="provider",
                estimate_cost=lambda inputs: 0.0,
            ),
            None,
        )
        assert outcome.cost_source == "unreported"
        assert not outcome.covered

    def test_missing_estimate_is_not_a_cost_path(self):
        outcome = _outcome_for(_stub("no_estimator_tool", mode="provider"), None)
        assert outcome.cost_source == "unreported"
        assert not outcome.covered

    def test_no_declaration_means_unreported(self):
        outcome = _outcome_for(_stub("undeclared_tool"), None)
        assert outcome.cost_reporting == "unknown"
        assert outcome.cost_source == "unreported"
        assert not outcome.exception

    def test_a_provider_tool_without_a_fixture_keeps_its_published_price(self):
        # The extraction table entry exists, but no fixture is on disk: the
        # audit must fall back to the published price, not claim a
        # provider-response source it cannot show.
        class _WritesCost(BaseTool):
            name = "gemini_omni_video"
            runtime = SimpleNamespace(value="api")
            billing_model = "metered"
            cost_reporting = "provider"

            def estimate_cost(self, inputs):
                return 1.10

            def execute(self, inputs):
                result = ToolResult(success=True)
                result.cost_usd = 1.10
                return result

        outcome = _outcome_for(_WritesCost(), Path(__file__))  # not a fixture dir
        assert outcome.covered
        assert outcome.evidence == "published_price"


class TestPublishedPriceProbe:
    def test_schema_derived_candidates_need_no_hand_written_inputs(self):
        tool = SimpleNamespace(
            name="duration_priced_tool",
            input_schema={
                "properties": {
                    "prompt": {"type": "string"},
                    "duration_seconds": {"type": "integer"},
                    "style": {"type": "string", "enum": ["a", "b"]},
                },
                "required": ["prompt"],
            },
            estimate_cost=lambda inputs: (
                0.5 * inputs["duration"] if "duration" in inputs else 0
            ),
        )
        # The schema never mentions "duration": only the probe's duration
        # hint reaches a price, and a 0 answer is not a cost path.
        assert published_price(tool) == pytest.approx(2.5)

    def test_a_tool_that_always_raises_has_no_price(self):
        def boom(inputs):
            raise ValueError("quote required")

        tool = SimpleNamespace(
            name="quote_only_tool",
            input_schema={"properties": {"prompt": {"type": "string"}}, "required": ["prompt"]},
            estimate_cost=boom,
        )
        assert published_price(tool) is None
