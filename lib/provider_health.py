"""Provider health and health-aware routing (CARD-T12).

The failure budget is measured from the events every tool already writes: a
provider whose recent calls fail too often is demoted (or opened as a circuit)
so the next selection lands on a provider that works. The decision to switch is
recorded in the project's ``decision_log`` — an unexplained provider change is
not auditable, and this card requires an entry whenever the choice changes.

Window definition (CARD-T12): the last **7 days**, capped at the last **50**
finished calls per provider. A provider is *open* when either

* its success rate in that window is below ``min_success_rate`` (default 0.8)
  with at least ``min_samples`` calls, or
* it failed ``open_after_consecutive_failures`` (default 3) calls in a row.

Open is a routing signal, not a hard stop: when every candidate is open the
router keeps the best-scored one (the pipeline must not halt because the books
look bad) and records that fact.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from lib.paths import PROJECTS_DIR

WINDOW_DAYS = 7
WINDOW_CALLS = 50
MIN_SAMPLES = 5
MIN_SUCCESS_RATE = 0.80
OPEN_AFTER_CONSECUTIVE_FAILURES = 3

STATE_CLOSED = "closed"
STATE_OPEN = "open"

EVENTS_FILENAME = "events.jsonl"


@dataclass(frozen=True)
class HealthSample:
    provider: str
    tool: str
    success: bool
    ts: str


@dataclass
class ProviderHealth:
    provider: str
    calls: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    state: str = STATE_CLOSED
    reason: str = ""

    @property
    def success_rate(self) -> float:
        if not self.calls:
            return 1.0
        return (self.calls - self.failures) / self.calls

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "calls": self.calls,
            "failures": self.failures,
            "success_rate": round(self.success_rate, 4),
            "consecutive_failures": self.consecutive_failures,
            "state": self.state,
            "reason": self.reason or None,
        }


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _provider_of_tool(tool_name: str, tool: Any = None) -> str:
    provider = getattr(tool, "provider", None)
    if provider:
        return str(provider)
    return tool_name


def load_samples(
    projects_dir: Optional[Path | str] = None,
    *,
    now: Optional[datetime] = None,
    window_days: int = WINDOW_DAYS,
) -> list[HealthSample]:
    """Finished-call samples from every project's ``events.jsonl``.

    Only ``event=finish`` lines count: a start/error line is not a finished
    call, and counting it would double the failure rate. Unparseable lines are
    skipped — one torn line must not hide the rest of the history.
    """
    root = Path(projects_dir) if projects_dir is not None else PROJECTS_DIR
    if not root.is_dir():
        return []
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=window_days)
    samples: list[HealthSample] = []
    for path in sorted(root.glob(f"*/{EVENTS_FILENAME}")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or payload.get("event") != "finish":
                continue
            stamp = _parse_ts(payload.get("ts"))
            if stamp is None or stamp < cutoff:
                continue
            state = payload.get("success_state")
            if state not in ("ok", "failed", "unknown"):
                continue
            tool_name = str(payload.get("tool") or "")
            if not tool_name:
                continue
            samples.append(
                HealthSample(
                    provider=str(payload.get("provider") or tool_name),
                    tool=tool_name,
                    success=state == "ok",
                    ts=stamp.isoformat(),
                )
            )
    samples.sort(key=lambda sample: sample.ts)
    return samples


def summarize(
    samples: Iterable[HealthSample],
    *,
    min_samples: int = MIN_SAMPLES,
    min_success_rate: float = MIN_SUCCESS_RATE,
    open_after: int = OPEN_AFTER_CONSECUTIVE_FAILURES,
) -> dict[str, ProviderHealth]:
    """Per-provider health over the supplied samples (oldest first)."""
    grouped: dict[str, list[HealthSample]] = {}
    for sample in samples:
        grouped.setdefault(sample.provider, []).append(sample)
    health: dict[str, ProviderHealth] = {}
    for provider, items in grouped.items():
        window = items[-WINDOW_CALLS:]
        record = ProviderHealth(provider=provider, calls=len(window))
        record.failures = sum(1 for item in window if not item.success)
        for item in reversed(window):
            if item.success:
                break
            record.consecutive_failures += 1
        if record.consecutive_failures >= open_after:
            record.state = STATE_OPEN
            record.reason = f"{record.consecutive_failures} consecutive failures"
        elif record.calls >= min_samples and record.success_rate < min_success_rate:
            record.state = STATE_OPEN
            record.reason = (
                f"success rate {record.success_rate:.2%} below "
                f"{min_success_rate:.0%} over {record.calls} calls"
            )
        health[provider] = record
    return health


def health_report(
    projects_dir: Optional[Path | str] = None,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    samples = load_samples(projects_dir, now=now)
    health = summarize(samples)
    return {
        "window_days": WINDOW_DAYS,
        "window_calls": WINDOW_CALLS,
        "providers": {name: record.to_dict() for name, record in sorted(health.items())},
        "samples": len(samples),
    }


@dataclass
class RoutingDecision:
    """The health-adjusted choice plus why it differs from the raw ranking."""

    tool_name: str
    provider: str
    demoted: list[dict[str, Any]] = field(default_factory=list)
    all_open: bool = False
    switched: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "provider": self.provider,
            "demoted": list(self.demoted),
            "all_open": self.all_open,
            "switched": self.switched,
        }


def rank_with_health(
    rankings: list[Any],
    tools_by_name: dict[str, Any],
    *,
    projects_dir: Optional[Path | str] = None,
    now: Optional[datetime] = None,
    tool_for: Optional[Any] = None,
) -> tuple[list[Any], RoutingDecision]:
    """Order rankings so open providers sink below healthy ones.

    Returns ``(ordered_rankings, decision)``. The first ranked tool is the one
    the selector should use; ``decision.switched`` says the health data changed
    the raw top choice. When every candidate is open the raw order is kept and
    ``decision.all_open`` is set.
    """
    health = summarize(load_samples(projects_dir, now=now))
    healthy: list[Any] = []
    open_items: list[Any] = []
    demoted: list[dict[str, Any]] = []
    for score in rankings:
        name = getattr(score, "tool_name", None)
        tool = tools_by_name.get(name)
        provider = _provider_of_tool(str(name or ""), tool)
        record = health.get(provider)
        if record is not None and record.state == STATE_OPEN:
            open_items.append(score)
            demoted.append({
                "tool_name": name,
                "provider": provider,
                "reason": record.reason,
                "success_rate": round(record.success_rate, 4),
            })
        else:
            healthy.append(score)
    ordered = healthy + open_items
    all_open = not healthy and bool(open_items)
    top = ordered[0] if ordered else None
    decision = RoutingDecision(
        tool_name=str(getattr(top, "tool_name", "") or ""),
        provider=_provider_of_tool(
            str(getattr(top, "tool_name", "") or ""), tools_by_name.get(getattr(top, "tool_name", None))
        ) if top is not None else "",
        demoted=demoted,
        all_open=all_open,
        switched=bool(demoted) or all_open,
    )
    return ordered, decision


def record_routing_decision(
    project_dir: Optional[Path | str],
    decision: RoutingDecision,
    *,
    capability: str = "",
) -> Optional[dict[str, Any]]:
    """Append the switch to the project's decision log (best effort)."""
    if not project_dir:
        return None
    path = Path(project_dir)
    if not path.is_dir():
        return None
    try:
        from lib.decision_log import DecisionEntry, DecisionLog

        log = DecisionLog(path.name, path.parent)
        entry = DecisionEntry(
            category="provider_selection",
            subject=capability or decision.tool_name,
            decision=decision.tool_name,
            reason=(
                "provider health routing"
                if not decision.all_open
                else "provider health routing (every candidate open; best score kept)"
            ),
            alternatives=[
                {
                    "option_id": str(item.get("tool_name") or ""),
                    "label": str(item.get("provider") or ""),
                    "reason": str(item.get("reason") or "provider health"),
                }
                for item in decision.demoted
            ],
            metadata={
                "source": "provider_health",
                "provider": decision.provider,
                "all_open": decision.all_open,
            },
        )
        return log.append(entry)
    except Exception:
        # Routing must not fail because the audit trail is unavailable; the
        # health report still shows the demotion.
        return None