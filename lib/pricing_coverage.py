"""Pricing coverage of the paid tool fleet (CARD-T19).

The quota gate refuses a paid call it cannot price (PRD §9.1-8). That only
works if the operator can see **which** tools are affected, so this module
answers one question with three numbers:

``priceable``
    paid tools that can give a price for a representative call;
``unpriceable``
    paid tools that cannot — a bid-price model, a membership account, a
    regional tariff: they need a quote the repository does not have;
``exempted``
    unpriceable tools the operator allowed through anyway, by name and with
    a reason.

The denominator is the **registry**, never a hand-written list: the same
fleet the cost-coverage audit uses (``runtime in {api, hybrid}`` and not
``billing_model == "local"``). A local tool is not in the fleet — it costs
nothing, so the pricing requirement does not apply to it.

The numbers and the refusal list come from the **same rule the gate uses**
(:func:`tools.base_tool.estimate_call_price`), so the list is what the run
will actually hit:

* an estimator that raises (a quote is required) has no price;
* a zero estimate is a price only when the tool computed it — a declared
  free branch, or a tool that declares it reports its cost;
* anything else is unpriceable, and unpriceable is refused unless the tool
  is exempted.

This is a different question from the cost-coverage audit's: the audit
measures whether a cost can be **observed** (post-submission), this one
measures whether a call can be **priced before** it is submitted.
"""

from __future__ import annotations

from typing import Any, Optional


def _fleet(registry: Any = None) -> list[Any]:
    """The paid tools of the registry (the denominator)."""
    from tools.cost_coverage_audit import paid_tools
    from tools.tool_registry import registry as default_registry

    if registry is None:
        default_registry.discover()
        registry = default_registry
    return paid_tools(registry)


def _reason(tool: Any) -> str:
    """Why this tool cannot be priced (a declared reason, never a blank)."""
    from tools.cost_reporting import COST_REPORTING_REASONS, cost_reporting_for
    from tools.provider_cost_extraction import zero_cost_branches

    name = getattr(tool, "name", "") or ""
    reason = (COST_REPORTING_REASONS.get(name) or "").strip()
    if reason:
        return reason
    branches = zero_cost_branches(name)
    if branches:
        return branches[0].basis
    mode = cost_reporting_for(name, getattr(tool, "cost_reporting", None)) or "unknown"
    if mode == "fixed":
        return (
            "membership charge with no USD price: the account quote is needed "
            "before the call can be checked against the daily cap"
        )
    return "no published price for a representative call"


def _is_entirely_free(tool: Any) -> bool:
    """Whether every call of this tool is free (a declared free branch)."""
    from tools.provider_cost_extraction import zero_cost_branches

    name = getattr(tool, "name", "") or ""
    branches = zero_cost_branches(name)
    return bool(branches) and all(not branch.match for branch in branches)


def _classification(tool: Any) -> tuple[bool, bool]:
    """(has a price, would be refused) for one paid tool.

    A tool that cannot price any of its calls is unpriceable. It is refused
    unless *every* call of it is free (a declared free branch): a free call
    has a price — zero — so the cap can be checked against it.
    """
    from tools.cost_coverage_audit import published_price

    has_price = published_price(tool) is not None
    return has_price, (not has_price and not _is_entirely_free(tool))


def pricing_coverage(
    *,
    config_path: Optional[Any] = None,
    state_path: Optional[Any] = None,
    registry: Any = None,
) -> dict[str, Any]:
    """The pricing coverage of the paid fleet under the current config."""
    from lib.quota_gate import pricing_exemptions, require_pricing_policy

    policy = require_pricing_policy(state_path, config_path=config_path)
    exemptions = pricing_exemptions(config_path)
    exempt_tools = {entry["tool"]: entry["reason"] for entry in exemptions}

    priceable: list[dict[str, Any]] = []
    unpriceable: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    fleet_error = ""
    try:
        fleet = _fleet(registry)
    except Exception as exc:  # pragma: no cover - the registry always loads
        fleet = []
        fleet_error = f"{type(exc).__name__}: {exc}"
    for tool in fleet:
        name = getattr(tool, "name", "") or ""
        row = {
            "tool": name,
            "provider": getattr(tool, "provider", "") or "",
            "capability": getattr(tool, "capability", "") or "",
            "billing_model": getattr(tool, "billing_model", "") or "",
        }
        has_price, would_be_refused = True, False
        try:
            has_price, would_be_refused = _classification(tool)
        except Exception as exc:  # pragma: no cover - a broken tool schema
            fleet_error = f"{name}: {type(exc).__name__}: {exc}"
        if has_price:
            priceable.append(row)
        else:
            unpriceable.append({**row, "reason": _reason(tool)})
            if would_be_refused:
                refused.append({**row, "reason": _reason(tool)})

    exempt_rows: list[dict[str, Any]] = []
    for entry in exemptions:
        exempt_rows.append(
            {
                **entry,
                "applies": entry["tool"] in {row["tool"] for row in refused},
            }
        )
    refused_tools = {row["tool"] for row in refused}
    exempted_tools = {
        row["tool"] for row in unpriceable if row["tool"] in exempt_tools
    }
    rejected = [row for row in refused if row["tool"] not in exempted_tools]

    total = len(priceable) + len(unpriceable)
    return {
        "require_pricing": policy["require_pricing"],
        "require_pricing_source": policy["require_pricing_source"],
        "config_require_pricing": policy["config_value"],
        "state_require_pricing": policy["state_value"],
        "require_pricing_mismatch": policy["mismatch"],
        "total_paid_tools": total,
        "priceable": len(priceable),
        "unpriceable": len(unpriceable),
        "exempted": len(exempted_tools),
        "rejected": len(rejected),
        "coverage_pct": round(len(priceable) / total * 100, 2) if total else 0.0,
        "exemptions": exempt_rows,
        "rejected_tools": rejected,
        "unpriceable_tool_names": [row["tool"] for row in unpriceable],
        "fleet_error": fleet_error,
    }


def format_coverage(coverage: dict[str, Any]) -> str:
    """A compact human rendering of the coverage (for the text output)."""
    lines = [
        "pricing coverage: "
        f"{coverage['priceable']} priceable / "
        f"{coverage['unpriceable']} unpriceable / "
        f"{coverage['exempted']} exempted "
        f"({coverage['total_paid_tools']} paid tools, "
        f"{coverage['coverage_pct']}% priceable)",
        f"pricing requirement: "
        f"{'on' if coverage['require_pricing'] else 'off'} "
        f"(from {coverage['require_pricing_source']})",
    ]
    if coverage.get("fleet_error"):
        lines.append(f"fleet could not be read: {coverage['fleet_error']}")
    exemptions = coverage.get("exemptions") or []
    if exemptions:
        lines.append(f"exemptions ({len(exemptions)}):")
        for entry in exemptions:
            mark = "" if entry.get("applies") else " (not needed: the tool is priceable)"
            lines.append(f"  - {entry['tool']}: {entry['reason']}{mark}")
    else:
        lines.append("exemptions: (none)")
    rejected = coverage.get("rejected_tools") or []
    if coverage.get("require_pricing") and rejected:
        lines.append(f"would be refused ({len(rejected)}):")
        for row in rejected:
            lines.append(f"  - {row['tool']}: {row['reason']}")
    elif rejected:
        lines.append(
            f"unpriceable but not refused ({len(rejected)}): the pricing requirement is off"
        )
    return "\n".join(lines)


__all__ = ["format_coverage", "pricing_coverage"]
