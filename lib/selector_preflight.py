"""Batch preflight for planned tool calls (CARD-T14).

The rework that inflates 每部调用数 is not mostly creative iteration — it is
calls that fail for mechanical reasons (tool unavailable, schema-invalid
params, credits exhausted) *inside* a per-scene loop, after some scenes were
already paid for, and are then retried scene by scene. A preflight turns that
into one up-front check over the whole planned batch:

* resolve the tool through the registry (selectors included);
* check availability once, not once per scene;
* validate every planned call against the tool's declared input schema;
* collect the per-call cost estimate so the plan can refuse on budget
  before spending.

Nothing here executes a paid generation. `dry_run` is only exercised when the
tool itself declares the parameter, mirroring the cache-admission rule in
:mod:`tools.base_tool`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import jsonschema


@dataclass
class CallVerdict:
    index: int
    ok: bool
    issues: list[str] = field(default_factory=list)
    cost_usd: Optional[float] = None


@dataclass
class PreflightReport:
    tool: str
    available: bool
    calls: list[CallVerdict]
    notes: list[str] = field(default_factory=list)

    @property
    def runnable(self) -> bool:
        return self.available and all(c.ok for c in self.calls)

    @property
    def blocked(self) -> list[CallVerdict]:
        return [c for c in self.calls if not c.ok]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "available": self.available,
            "runnable": self.runnable,
            "calls_total": len(self.calls),
            "calls_blocked": len(self.blocked),
            "blocked": [
                {"index": c.index, "issues": c.issues} for c in self.blocked
            ],
            "estimated_cost_usd": (
                round(sum(c.cost_usd or 0.0 for c in self.calls), 4)
                if any(c.cost_usd is not None for c in self.calls) else None
            ),
            "notes": self.notes,
        }


def _resolve_tool(tool_name: str) -> Optional[Any]:
    """Look a tool up through the registry (discover once, cached after)."""
    from tools.tool_registry import registry

    if not registry._tools:
        registry.discover()
    return registry._tools.get(tool_name)


def preflight_calls(
    tool_name: str,
    planned_calls: list[dict[str, Any]],
    *,
    tool: Optional[Any] = None,
    estimate_cost: bool = True,
) -> PreflightReport:
    """Validate a whole planned batch against one tool contract.

    ``planned_calls`` are the exact input dicts the batch would pass to
    ``execute`` (per scene). Schema-invalid entries are reported with their
    index so the caller fixes the plan once instead of failing N times.
    """
    notes: list[str] = []
    if tool is None:
        try:
            tool = _resolve_tool(tool_name)
        except Exception as exc:  # registry unavailable in a bare environment
            notes.append(f"registry lookup failed: {exc}")

    if tool is None:
        return PreflightReport(
            tool=tool_name, available=False,
            calls=[CallVerdict(i, False, [f"tool '{tool_name}' is not registered"])
                   for i in range(len(planned_calls))],
            notes=notes,
        )

    try:
        status = tool.get_status()
        available = bool(getattr(status, "value", status)) == "available" or \
            str(getattr(status, "value", status)) == "available"
    except Exception as exc:
        available = False
        notes.append(f"get_status failed: {exc}")

    schema = getattr(tool, "input_schema", None)
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            schema = None
            notes.append("tool input_schema is not valid JSON; schema checks skipped")

    verdicts: list[CallVerdict] = []
    for index, inputs in enumerate(planned_calls):
        issues: list[str] = []
        if not isinstance(inputs, dict):
            issues.append("planned call inputs must be a dict")
        elif isinstance(schema, dict):
            try:
                jsonschema.validate(inputs, schema)
            except jsonschema.ValidationError as exc:
                issues.append(f"schema: {exc.message}")
        cost: Optional[float] = None
        if estimate_cost and isinstance(inputs, dict):
            try:
                raw = tool.estimate_cost(inputs)
                cost = float(raw) if raw is not None else None
            except Exception:
                cost = None
        verdicts.append(CallVerdict(index, not issues, issues, cost))

    if not available:
        notes.append(
            f"{tool_name} status is not 'available' — the batch must not start"
        )

    return PreflightReport(tool=tool_name, available=available,
                           calls=verdicts, notes=notes)


class PreflightError(RuntimeError):
    """Raised when a planned batch must not be executed."""


def assert_runnable(report: PreflightReport) -> None:
    """Raise with every blocking issue listed, before any call is paid for."""
    if report.runnable:
        return
    lines = [f"preflight failed for {report.tool!r}"]
    if not report.available:
        lines.append(f"  tool unavailable: {report.tool}")
    for verdict in report.blocked:
        lines.append(f"  call #{verdict.index}: " + "; ".join(verdict.issues))
    for note in report.notes:
        lines.append(f"  note: {note}")
    raise PreflightError("\n".join(lines))


__all__ = [
    "CallVerdict",
    "PreflightError",
    "PreflightReport",
    "assert_runnable",
    "preflight_calls",
]
