"""Cost-coverage audit of the paid tool fleet (CARD-T05, segment 2).

The KPI of the card: of the paid calls -- ``runtime in {api, hybrid}`` and
``billing_model != "local"`` -- at least 99% must carry a cost source other
than ``unreported``. Exceptions are allowed, but they must be enumerable and
carry a reason.

The denominator is the **registry**, never a hand-written list: a tool nobody
registers is not part of the fleet, and a registered tool cannot opt out of
the audit. The numerator counts the paid tools whose calls always resolve to
a real cost source.

Each paid tool resolves to exactly one outcome:

``provider_response``
    the cost comes out of the provider's response body (usage / characters /
    credits), priced with a published rate.
``published_price``
    the cost is the provider's published price for the call.
``membership``
    a subscription gateway with a fixed charge (never 0).
``declared_unavailable``
    the tool declared -- with a reason -- that its cost cannot be observed.
    This is the enumerated exception, not a hole.
``zero_cost``
    the provider charges nothing for this call (a promotion): a known zero.
``unreported``
    no cost path at all. This is the gap the audit exists to find.
"""

from __future__ import annotations

import ast
import inspect
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from tools.cost_reporting import (
    COST_REPORTING_REASONS,
    MEMBERSHIP_FIXED_COSTS,
    cost_reporting_for,
)
from tools.provider_cost_extraction import (
    PROVIDER_COST_EXTRACTION,
    extract_provider_cost,
    zero_cost_branches,
)

#: The coverage the card demands.
COVERAGE_THRESHOLD = 0.99

#: Where the provider-response fixtures live (relative to the repo root).
DEFAULT_FIXTURE_DIR = "tests/fixtures/cost"

#: The runtimes that reach a provider.
PAID_RUNTIMES = ("api", "hybrid")


@dataclass(frozen=True)
class ToolCostOutcome:
    """How one paid tool's cost resolves."""

    tool: str
    runtime: str
    billing_model: str
    cost_reporting: str
    cost_source: str
    evidence: str
    covered: bool
    exception: bool
    reason: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "runtime": self.runtime,
            "billing_model": self.billing_model,
            "cost_reporting": self.cost_reporting,
            "cost_source": self.cost_source,
            "evidence": self.evidence,
            "covered": self.covered,
            "exception": self.exception,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CoverageReport:
    """The audit result: numerator, denominator and the exception list."""

    denominator: int
    numerator: int
    threshold: float
    outcomes: list[ToolCostOutcome] = field(default_factory=list)

    @property
    def ratio(self) -> float:
        if not self.denominator:
            return 0.0
        return self.numerator / self.denominator

    @property
    def exceptions(self) -> list[ToolCostOutcome]:
        """Paid tools whose cost is not observable (declared, with a reason)."""
        return [o for o in self.outcomes if o.exception]

    @property
    def uncovered(self) -> list[ToolCostOutcome]:
        """Paid tools with no cost path -- the coverage gap."""
        return [o for o in self.outcomes if not o.covered]

    @property
    def passed(self) -> bool:
        return self.ratio >= self.threshold

    def to_dict(self) -> dict[str, Any]:
        return {
            "denominator": self.denominator,
            "numerator": self.numerator,
            "ratio": round(self.ratio, 6),
            "threshold": self.threshold,
            "passed": self.passed,
            "exceptions": [o.to_dict() for o in self.exceptions],
            "uncovered": [o.to_dict() for o in self.uncovered],
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


# --- the denominator --------------------------------------------------------
def paid_tools(registry: Any) -> list[Any]:
    """Every registered tool that reaches a provider and is not free.

    The registry is the source of truth: the denominator is computed, never
    written down.
    """
    paid = []
    for name, tool in getattr(registry, "_tools", {}).items():
        runtime = getattr(tool, "runtime", None)
        runtime_value = getattr(runtime, "value", runtime)
        billing_model = getattr(tool, "billing_model", None)
        if runtime_value not in PAID_RUNTIMES:
            continue
        if billing_model in (None, "local"):
            continue
        paid.append(tool)
    return sorted(paid, key=lambda tool: getattr(tool, "name", ""))


# --- the published-price path ----------------------------------------------
#: Hints the probe adds to a candidate input: several providers price per
#: second or per audio hour, and the length is not always an input of the
#: call (the tool measures it while the call runs).
PROBE_HINTS: tuple[dict[str, Any], ...] = (
    {"duration_seconds": 60},
    {"duration": 5},
)


def reference_inputs(tool: Any) -> list[dict[str, Any]]:
    """Candidate inputs for a representative call, derived from the schema.

    No hand-written per-tool input table: the schema's defaults, its enum
    values, a minimal required-only input and a duration hint are the
    candidates. Optional properties without a default stay unset -- filling
    them would take a branch the caller never asked for.
    """
    schema = getattr(tool, "input_schema", None) or {}
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    base: dict[str, Any] = {}
    filled: dict[str, Any] = {}
    for name, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        if "default" in spec:
            base[name] = spec["default"]
            filled[name] = spec["default"]
        elif spec.get("enum"):
            base[name] = spec["enum"][0]
            filled[name] = spec["enum"][0]
        else:
            kind = spec.get("type")
            if kind == "string":
                placeholder: Any = "probe"
            elif kind == "integer":
                placeholder = int(spec.get("minimum", 1) or 1)
            elif kind == "number":
                placeholder = float(spec.get("minimum", 1) or 1)
            elif kind == "boolean":
                placeholder = False
            elif kind == "array":
                placeholder = []
            elif kind == "object":
                placeholder = {}
            else:
                continue
            if name in required:
                base[name] = placeholder
            filled[name] = placeholder
    candidates: list[dict[str, Any]] = [base, filled]
    for name, spec in properties.items():
        if not isinstance(spec, dict):
            continue
        for value in spec.get("enum") or []:
            candidate = dict(base)
            candidate[name] = value
            candidates.append(candidate)
    minimal = {key: base[key] for key in required if key in base}
    if minimal:
        candidates.append(minimal)
    for hint in PROBE_HINTS:
        for origin in (base, filled):
            candidate = dict(origin)
            candidate.update(hint)
            candidates.append(candidate)
    return candidates


def published_price(tool: Any) -> Optional[float]:
    """The published price of a representative call, or None.

    ``None`` means the tool has no price for any representative call (it
    demands a quote, or the price is zero). A zero price is not a price.
    """
    estimate = getattr(tool, "estimate_cost", None)
    if not callable(estimate):
        return None
    for candidate in reference_inputs(tool):
        try:
            value = estimate(candidate)
        except Exception:
            # A quote requirement or a validation error: this candidate has
            # no price, the next one may have.
            continue
        try:
            amount = float(value)
        except (TypeError, ValueError):
            continue
        if amount > 0:
            return amount
    return None


def assigns_cost_usd(tool: Any) -> bool:
    """Whether the tool's own code path puts a cost on its result.

    The scan walks the tool's class hierarchy (not ``BaseTool`` itself): a
    tool that never assigns ``cost_usd`` cannot report a cost, whatever its
    estimate says.
    """
    for klass in type(tool).__mro__:
        if klass.__name__ == "BaseTool":
            continue
        module = sys.modules.get(klass.__module__)
        if module is None:
            continue
        try:
            tree = ast.parse(inspect.getsource(module))
        except (OSError, SyntaxError, TypeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "cost_usd":
                return True
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "cost_usd"
                and isinstance(node.ctx, ast.Store)
            ):
                return True
    return False


# --- the provider-response path --------------------------------------------
def load_fixture(tool_name: str, fixture_dir: Path) -> Optional[dict[str, Any]]:
    """The recorded provider response of a tool, if one is on disk."""
    path = fixture_dir / f"{tool_name}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def extracted_cost(
    tool: Any,
    fixture_dir: Optional[Path],
) -> Optional[float]:
    """The cost the provider response of this tool yields, if it is recorded."""
    spec = PROVIDER_COST_EXTRACTION.get(getattr(tool, "name", "") or "")
    if spec is None or spec.kind != "response_usage":
        return None
    if fixture_dir is None:
        return None
    fixture = load_fixture(spec.tool, fixture_dir)
    if fixture is None:
        return None
    payload = fixture.get("response")
    inputs = fixture.get("inputs")
    if not isinstance(payload, dict):
        return None
    extracted = extract_provider_cost(
        spec.tool, payload, inputs=inputs if isinstance(inputs, dict) else {}, tool=tool
    )
    if extracted is None or extracted.amount <= 0:
        return None
    return extracted.amount


# --- the audit --------------------------------------------------------------
def audit(
    registry: Any = None,
    *,
    fixture_dir: Optional[Path] = None,
    threshold: float = COVERAGE_THRESHOLD,
) -> CoverageReport:
    """Audit the cost coverage of the paid tool fleet."""
    if registry is None:
        from tools.tool_registry import registry as default_registry

        default_registry.discover()
        registry = default_registry

    outcomes: list[ToolCostOutcome] = []
    for tool in paid_tools(registry):
        outcomes.append(_outcome_for(tool, fixture_dir))

    numerator = sum(1 for outcome in outcomes if outcome.covered)
    return CoverageReport(
        denominator=len(outcomes),
        numerator=numerator,
        threshold=threshold,
        outcomes=outcomes,
    )


def _outcome_for(tool: Any, fixture_dir: Optional[Path]) -> ToolCostOutcome:
    """Resolve how one paid tool's cost is observed."""
    name = getattr(tool, "name", "") or ""
    runtime = getattr(tool, "runtime", None)
    runtime_value = getattr(runtime, "value", runtime)
    billing_model = getattr(tool, "billing_model", "") or ""
    mode = cost_reporting_for(name, getattr(tool, "cost_reporting", None)) or ""
    spec = PROVIDER_COST_EXTRACTION.get(name)

    if mode == "fixed":
        entry = MEMBERSHIP_FIXED_COSTS.get(name)
        covered = entry is not None and entry.amount > 0
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode,
            cost_source="membership",
            evidence="membership_fixed_cost",
            covered=covered,
            exception=False,
            detail=(
                f"fixed charge {entry.amount} {entry.unit}"
                if entry is not None
                else "no fixed-cost entry"
            ),
        )

    if mode == "unavailable":
        reason = COST_REPORTING_REASONS.get(name, "")
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode,
            cost_source="declared_unavailable",
            evidence="declared_unavailable",
            covered=bool(reason),
            exception=True,
            reason=reason,
            detail="cost not observable; declared with a reason",
        )

    if mode != "provider":
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode or "unknown",
            cost_source="unreported",
            evidence="none",
            covered=False,
            exception=False,
            detail="no cost-reporting declaration",
        )

    if spec is not None and spec.kind == "known_zero":
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode,
            cost_source="zero_cost",
            evidence="known_zero",
            covered=True,
            exception=False,
            detail=spec.basis,
        )

    # A declared free branch (a promotion) is a known zero, not a missing
    # number. Every branch of the tool must be declared free for the tool to
    # resolve here; a partially-free tool keeps its priced path below.
    branches = zero_cost_branches(name)
    if branches:
        covers_all = all(not branch.match for branch in branches) or (
            len(branches) == 1 and not branches[0].match
        )
        if covers_all:
            return ToolCostOutcome(
                tool=name,
                runtime=runtime_value,
                billing_model=billing_model,
                cost_reporting=mode,
                cost_source="zero_cost",
                evidence="known_zero",
                covered=True,
                exception=False,
                detail=branches[0].basis,
            )

    price = published_price(tool)
    reported = extracted_cost(tool, fixture_dir)
    if reported is not None:
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode,
            cost_source="provider_reported",
            evidence="provider_response",
            covered=True,
            exception=False,
            detail=f"provider response yields ${reported}",
        )
    if price is not None and assigns_cost_usd(tool):
        return ToolCostOutcome(
            tool=name,
            runtime=runtime_value,
            billing_model=billing_model,
            cost_reporting=mode,
            cost_source="provider_reported",
            evidence="published_price",
            covered=True,
            exception=False,
            detail=f"published price ${price}",
        )

    detail = "no published price for any representative call"
    if price is None and not assigns_cost_usd(tool):
        detail = "no published price and the tool never assigns a cost"
    return ToolCostOutcome(
        tool=name,
        runtime=runtime_value,
        billing_model=billing_model,
        cost_reporting=mode,
        cost_source="unreported",
        evidence="none",
        covered=False,
        exception=False,
        detail=detail,
    )


# --- the report -------------------------------------------------------------
def format_report(report: CoverageReport) -> str:
    """A human-readable summary of the audit."""
    lines = [
        "cost coverage audit (CARD-T05 segment 2)",
        f"  denominator (paid tools in the registry): {report.denominator}",
        f"  numerator   (cost_source != unreported): {report.numerator}",
        f"  coverage: {report.ratio * 100:.2f}% (threshold {report.threshold * 100:.0f}%)",
        f"  result: {'PASS' if report.passed else 'FAIL'}",
        "",
        f"  exceptions ({len(report.exceptions)}): cost not observable, each with a reason",
    ]
    for outcome in report.exceptions:
        lines.append(f"    - {outcome.tool}: {outcome.reason}")
    uncovered = report.uncovered
    lines.append("")
    lines.append(f"  uncovered ({len(uncovered)}): paid tools with no cost path")
    for outcome in uncovered:
        lines.append(f"    - {outcome.tool}: {outcome.detail}")
    by_evidence: dict[str, int] = {}
    for outcome in report.outcomes:
        by_evidence[outcome.evidence] = by_evidence.get(outcome.evidence, 0) + 1
    lines.append("")
    lines.append("  evidence mix: " + ", ".join(f"{k}={v}" for k, v in sorted(by_evidence.items())))
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    """Audit the paid fleet. Exit code 1 when the coverage is below target."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fixtures",
        default=None,
        help="directory with the recorded provider responses (default: tests/fixtures/cost)",
    )
    parser.add_argument("--json-out", default=None, help="write the report as JSON")
    parser.add_argument(
        "--threshold",
        type=float,
        default=COVERAGE_THRESHOLD,
        help="coverage the fleet must reach (default: 0.99)",
    )
    args = parser.parse_args(argv)

    fixture_dir: Optional[Path]
    if args.fixtures:
        fixture_dir = Path(args.fixtures)
    else:
        repo_root = Path(__file__).resolve().parent.parent
        fixture_dir = repo_root / DEFAULT_FIXTURE_DIR

    report = audit(fixture_dir=fixture_dir, threshold=args.threshold)
    print(format_report(report))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return 0 if report.passed else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
