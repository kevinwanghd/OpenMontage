"""Base tool class implementing the expanded ToolContract.

Every tool in OpenMontage inherits from BaseTool. This enforces a uniform
interface for discovery, execution, cost estimation, and health reporting.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import os
import platform
import re
import subprocess
import shutil
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from tools.provider_cost_extraction import apply_provider_cost


def _load_dotenv() -> None:
    """Load .env into os.environ once at import time.

    This ensures API keys are available before any tool is instantiated,
    even when tools are imported directly without going through the registry.
    Only sets variables that are not already in the environment.
    """
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    import re

    with open(env_path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            # Quoted value: take the content inside the quotes verbatim.
            if value[:1] in ("'", '"'):
                quote = value[0]
                end = value.find(quote, 1)
                value = value[1:end] if end != -1 else value[1:]
            else:
                # Strip an inline comment ('#' at line start or after
                # whitespace) so "VAR=   # note" yields "" not "# note".
                match = re.search(r"(^|\s)#", value)
                if match:
                    value = value[: match.start()]
                value = value.strip()
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()


class ToolTier(str, Enum):
    CORE = "core"
    VOICE = "voice"
    ENHANCE = "enhance"
    GENERATE = "generate"
    SOURCE = "source"
    ANALYZE = "analyze"
    PUBLISH = "publish"


class ToolStability(str, Enum):
    EXPERIMENTAL = "experimental"
    BETA = "beta"
    PRODUCTION = "production"


class ToolStatus(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    DEGRADED = "degraded"


class ToolRuntime(str, Enum):
    """Where and how a tool executes."""

    LOCAL = "local"  # Runs entirely on-device, free, no network
    LOCAL_GPU = "local_gpu"  # Runs on-device but needs GPU (VRAM)
    API = "api"  # Calls an external API, requires API key, costs money
    HYBRID = "hybrid"  # Can run locally OR via API (e.g., image_selector)


class ExecutionMode(str, Enum):
    SYNC = "sync"
    ASYNC = "async"


class Determinism(str, Enum):
    DETERMINISTIC = "deterministic"
    SEEDED = "seeded"
    STOCHASTIC = "stochastic"


class ResumeSupport(str, Enum):
    NONE = "none"
    FROM_START = "from_start"
    FROM_CHECKPOINT = "from_checkpoint"


@dataclass
class ResourceProfile:
    """Hardware resource envelope for a tool."""

    cpu_cores: int = 1
    ram_mb: int = 512
    vram_mb: int = 0
    disk_mb: int = 100
    network_required: bool = False


@dataclass
class RetryPolicy:
    """Safe retry behavior for a tool."""

    max_retries: int = 0
    backoff_seconds: float = 1.0
    retryable_errors: list[str] = field(default_factory=list)


@dataclass
class ToolResult:
    """Standard result returned by tool execution."""

    success: bool
    data: dict[str, Any] = field(default_factory=dict)
    artifacts: list[str] = field(default_factory=list)
    error: Optional[str] = None
    cost_usd: Optional[float] = 0.0
    duration_seconds: float = 0.0
    seed: Optional[int] = None
    model: Optional[str] = None
    from_cache: bool = False
    #: How the failure failed (CARD-T11 taxonomy). Facts only -- the retry
    #: decision is derived, never declared by the tool.
    failure_kind: Optional[str] = None
    #: Whether the paid request reached the provider. A tool that knows sets
    #: it; a missing value means "unknown", which is never retry-safe.
    submission_state: Optional[str] = None

    @property
    def retry_safe(self) -> bool:
        """Whether this failure may be retried automatically.

        Computed by :mod:`lib.retry_safety` from (failure_kind,
        submission_state). The tool cannot set it: one rule source decides,
        so two tools cannot disagree about the same failure.
        """
        from lib.retry_safety import retry_safe_for_result

        return retry_safe_for_result(self)


import threading as _threading

# Shared nesting counter for instrumented execute() calls (thread-local so
# parallel tool threads don't see each other's depth).
_EXECUTE_DEPTH = _threading.local()

#: Inputs that describe *where* an artifact lands or which project owns the
#: call, not *what* was requested. Excluded from the fallback request
#: fingerprint so the same request to a different path still matches.
_NON_REQUEST_KEYS = frozenset(
    {
        "output_path",
        "output_dir",
        "output_file",
        "project_dir",
        "project_path",
        "task_id",
    }
)

#: Fingerprints above this size are dropped rather than hashed: the event
#: layer runs on the paid path and must stay bounded for huge base64 inputs.
_MAX_FINGERPRINT_BYTES = 65_536


def _event_value(value: Any) -> Any:
    """Canonicalise one input value for a *stable* request fingerprint.

    Sets are made order-independent and bytes are represented by a content
    digest (not just length), so the same request hashes the same way across
    processes and sessions, and equal-length different bytes do not collide.
    """
    if isinstance(value, (set, frozenset)):
        return sorted(repr(item) for item in value)
    if isinstance(value, dict):
        return {str(key): _event_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_event_value(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        # Content digest: length, head, and tail alone collide for a change in
        # the middle. Bytes inputs are rare, so the O(n) hash is acceptable.
        return f"<bytes:{len(value)}:{hashlib.sha256(bytes(value)).hexdigest()}>"
    return value


def _rough_payload_size(payload: dict[str, Any], limit: int) -> int:
    """Cheap size estimate before serialising a potentially huge base64 input.

    Iterative with an early exit so a very large list costs O(reached), not
    O(total), and stops as soon as the limit is exceeded.
    """
    total = 0
    stack: list[Any] = [payload]
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            total += len(value)
        elif isinstance(value, (bytes, bytearray)):
            total += len(value)
        elif isinstance(value, dict):
            # +2 per entry approximates quotes/colon/comma in the JSON form.
            total += sum(len(str(key)) + 2 for key in value)
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            total += 2 * len(value)
            stack.extend(value)
        if total > limit:
            return total
    return total


def _success_flag(value: Any) -> Optional[bool]:
    """Normalise a tool's ``success`` to True/False/None.

    Accepts numpy bools (via ``.item()``) and 0/1 ints, so a truthy-looking
    non-bool never silently flips the failure classification.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    item = getattr(value, "item", None)
    if callable(item):
        # risk:swallowed-exception reason:"numpy-like .item() may fail on exotic scalars; success falls back to None and is reported as unknown" owner:@kevinwanghd reviewed:2026-12-08
        try:
            value = item()
        except Exception:
            return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, float) and value in (0.0, 1.0):
        return bool(int(value))
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


#: Failure kinds that prove the provider never accepted the request, so the
#: call was never billed. Everything else (timeout, connection, provider
#: error, unknown submission) may have been charged and stays unknown.
NEVER_BILLED_FAILURE_KINDS = frozenset({
    "auth",
    "invalid_input",
    "not_found",
    "no_provider",
    "quota_exhausted",
    "rate_limited",
})


def _declared_cost_source(result: Any) -> str:
    """The cost source the tool itself declared on its result (if any)."""
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return ""
    value = str(data.get("cost_source") or "").strip()
    if value in ("zero_cost", "not_billed"):
        return value
    return ""


def _cost_source(
    tool: "BaseTool",
    result: Any,
    cost: Optional[float],
    failure_kind: Optional[str] = None,
) -> str:
    """Where the reported cost came from, without guessing a number.

    Values:
      ``cache_hit``        restored from the asset cache; no provider call
      ``membership``       subscription-backed gateway: the charge is the
                           fixed entry in ``tools.cost_reporting``
      ``provider_reported`` a positive cost the tool measured
      ``declared_unavailable``
                           the tool declared (with a reason) that its cost
                           cannot be observed — an enumerated exception, not
                           missing instrumentation
      ``zero_cost``        the provider charges nothing for this call (a
                           promotion): a known zero, not a missing number
      ``not_billed``       the provider never accepted the call, so nothing
                           was charged
      ``local``            local CPU/GPU work; no API cost
      ``unreported``       zero or missing cost that cannot be distinguished
                           from missing instrumentation — the honest default
    """
    if getattr(result, "from_cache", False):
        return "cache_hit"
    from tools.cost_reporting import cost_reporting_for

    mode = cost_reporting_for(
        getattr(tool, "name", "") or "", getattr(tool, "cost_reporting", None)
    )
    if mode == "fixed":
        # A membership call is never "provider_reported": its charge comes
        # from the fixed table, not from a per-call invoice.
        return "membership"
    declared = _declared_cost_source(result)
    if declared:
        return declared
    if cost is not None:
        try:
            value = float(cost)
        except (TypeError, ValueError):
            value = None
        if value is not None and value > 0:
            return "provider_reported"
    if mode == "unavailable":
        return "declared_unavailable"
    # Zero or missing cost: fall back to the declared billing model/runtime.
    # A local tool that throws still ran locally; it is not "unreported".
    if getattr(tool, "billing_model", "unknown") == "membership":
        return "membership"
    if getattr(tool, "runtime", None) in (ToolRuntime.LOCAL, ToolRuntime.LOCAL_GPU):
        return "local"
    if failure_kind in NEVER_BILLED_FAILURE_KINDS:
        # The provider refused the request: it never accepted it, so nothing
        # was charged. Saying "unreported" here would turn a call that
        # provably cost nothing into an unknown.
        return "not_billed"
    return "unreported"


#: Failure kinds that mean the request may already have been accepted. Every
#: other kind leaves the submission state unknown to the text alone, so a
#: charge is only recorded with evidence from the tool.
_POST_SUBMISSION_FAILURE_KINDS = frozenset({
    "unknown_submission",
})

#: Data keys that prove the provider already accepted a call. A membership
#: tool that fails *after* the submission must carry one of them (or set
#: ``resumable`` / ``charged``) so the charge is not lost.
_SUBMISSION_EVIDENCE_KEYS = (
    "video_id",
    "task_id",
    "client_id",
    "artwork_id",
    "job_id",
    "request_id",
)


#: Data keys that carry the charge of one call in the gateway's own account
#: unit (credits, compute points). ``0`` means the call was free.
_CHARGE_UNIT_KEYS = ("credits_required", "charged_units", "cost_units")
#: Messages that say nothing was submitted: such a call cannot have been
#: billed, whatever the failure classifier made of the text.
_NOT_SUBMITTED_RE = re.compile(
    r"no task was created|nothing was (?:submitted|created|queued)|"
    r"no (?:task|request) was (?:queued|sent|made)",
    re.IGNORECASE,
)


def _charge_units(result: Any) -> Optional[float]:
    """The charge of this call in the gateway's account unit, if reported."""
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return None
    for key in _CHARGE_UNIT_KEYS:
        if key not in data:
            continue
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        return float(value)
    return None


def _submission_accepted(result: Any) -> bool:
    """Whether the provider already accepted this call (a charge is possible)."""
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return False
    if data.get("resumable") is True or data.get("charged") is True:
        return True
    return any(str(data.get(key) or "").strip() for key in _SUBMISSION_EVIDENCE_KEYS)


def _fixed_cost_applies(
    tool: "BaseTool",
    result: Any,
    cost: Any,
    failure_kind: Optional[str] = None,
    error_text: str = "",
) -> bool:
    """Whether this call actually incurred the membership's fixed charge.

    Evidence first, text second:

    * the tool priced the call in its own unit (``credits_required``) — that
      number decides (``0`` = the standard queue of a membership is free);
    * a refund cancels the charge;
    * a message that says nothing was submitted means it was never billed;
    * a successful call that reports no price was charged (the fixed table
      fills the gap), while a successful call that reports ``0`` was not;
    * a failed call is charged only when the provider had already accepted it
      — a task id, ``resumable``/``charged``, or a failure that happened
      after the request went out (timeout, dropped connection, provider
      error).
    """
    from tools.cost_reporting import cost_reporting_for

    mode = cost_reporting_for(
        getattr(tool, "name", "") or "", getattr(tool, "cost_reporting", None)
    )
    if mode != "fixed":
        return False
    if getattr(result, "from_cache", False):
        return False
    data = getattr(result, "data", None)
    if isinstance(data, dict) and data.get("refunded") is True:
        return False
    if isinstance(data, dict) and data.get("charged") is False:
        # The tool says this call spent nothing (collecting an already-paid
        # task, a free queue).
        return False
    success = _success_flag(getattr(result, "success", None))
    units = _charge_units(result)
    if success is True:
        if units is not None:
            # The tool priced the call in its own unit: that number decides
            # (0 = the membership's free queue).
            return units > 0
        # cost is None -> a real charge with an unknown price.
        return cost is None
    if units is not None and units <= 0:
        # The task that was created cost nothing (a membership's free queue).
        return False
    if _NOT_SUBMITTED_RE.search(error_text or ""):
        return False
    # A failed call is charged only with evidence that the provider accepted
    # it. The unit price alone is not evidence: a refusal quotes the price
    # of a run that never happened.
    if _submission_accepted(result):
        return True
    return failure_kind in _POST_SUBMISSION_FAILURE_KINDS


def _fixed_cost_fields(tool: "BaseTool", applies: bool, result: Any = None) -> dict[str, Any]:
    """The membership fixed charge of one call, as event fields.

    ``amount``/``unit`` are present for an applicable ``fixed`` call and
    always positive — a membership call is never recorded as 0. The amount is
    the tool's own measured charge when it reported one (a membership prices
    per model, not one flat rate); the table is the floor and the fallback.
    ``usd`` appears only when the operator priced the account.
    """
    if not applies:
        return {}
    from tools.cost_reporting import fixed_cost_for

    entry = fixed_cost_for(getattr(tool, "name", "") or "")
    if entry is None:
        return {}
    units = _charge_units(result)
    amount = units if (units is not None and units > 0) else entry.amount
    fields: dict[str, Any] = {
        "fixed_cost_amount": amount,
        "fixed_cost_unit": entry.unit,
    }
    usd = entry.usd_for(amount)
    if usd is not None:
        fields["fixed_cost_usd"] = usd
    return fields


_PRE_SUBMIT_FAILURE_KINDS = frozenset({
    "auth",
    "not_found",
    "invalid_input",
    "no_provider",
    "local_error",
})

#: Exceptions raised *before* the provider was contacted (a refused duplicate
#: never spent anything, so its reservation must be released).
try:
    from lib.generation_jobs import DuplicateSubmission, UnresolvedUnknown

    _PRE_SUBMIT_EXCEPTIONS: tuple[type[BaseException], ...] = (
        DuplicateSubmission,
        UnresolvedUnknown,
    )
except Exception:  # pragma: no cover - the ledger module is always present
    _PRE_SUBMIT_EXCEPTIONS = ()

#: Failure kinds that prove the provider never took the call. Deliberately
#: narrower than the retry ledger's set: ``local_error`` happens *after* a
#: provider call too (the provider answered, the download failed), and the
#: quota gate counts an ambiguous outcome as spend — it may have been billed.
_QUOTA_PRE_SUBMIT_KINDS = frozenset({
    "auth",
    "not_found",
    "invalid_input",
    "no_provider",
})


#: Process-wide dedupe for the "quota gate is inactive" warning.
_quota_inactive_warned = False


def reset_quota_warning_state() -> None:
    """Allow the inactive-gate warning to fire again (tests)."""
    global _quota_inactive_warned
    _quota_inactive_warned = False


def _quota_gate():
    """The quota gate for this call, or ``None`` when nothing is enforced.

    The repository config decides what "nothing is enforced" means:
    ``budget.mode: cap`` activates the gate from the configured daily cap,
    ``warn``/``observe`` leave it inactive and the paid-call path says so
    once per process. A broken gate must fail the call, not silently disable
    the hard stop.
    """
    from lib.quota_gate import QuotaGate, activate_from_config, gate_policy

    policy = gate_policy()
    if not policy.active:
        _warn_quota_inactive(policy)
        return None
    if policy.mode == "cap":
        # First use in cap mode: the configured cap becomes a real gate.
        activate_from_config()
    return QuotaGate()


def _warn_quota_inactive(policy: Any) -> None:
    """Say once per process that the daily cap is not being enforced."""
    global _quota_inactive_warned
    if _quota_inactive_warned:
        return
    _quota_inactive_warned = True
    import logging

    logging.getLogger(__name__).warning(
        "quota gate inactive: %s (state file: %s)", policy.reason, policy.state_path
    )


def _tool_declares_computed_price(tool: "BaseTool", inputs: Any) -> bool:
    """Whether the tool computes this call's price itself.

    Two cases make a zero estimate a **price** rather than a hole:

    * a declared free branch (a promotion, the collection of a task the
      account already paid for) -- the tool says the call costs nothing;
    * a tool that declares it reports its cost and implements its own
      estimator -- the zero is a number it computed, not a missing one.

    A tool that declares its cost as *not observable* and hands back a zero
    has no price for this call: the cap cannot be checked against it.
    """
    from tools.cost_reporting import cost_reporting_for
    from tools.provider_cost_extraction import matching_zero_branch

    name = str(getattr(tool, "name", "") or "")
    if matching_zero_branch(
        name, inputs if isinstance(inputs, dict) else {}, tool
    ) is not None:
        return True
    if type(tool).estimate_cost is BaseTool.estimate_cost:
        # The inherited estimator knows nothing: its zero is a missing price.
        return False
    mode = cost_reporting_for(name, getattr(tool, "cost_reporting", None))
    return mode in ("provider", "fixed")


def estimate_call_price(tool: Any, inputs: Any) -> tuple[float, bool]:
    """The price of one call and whether the call can be priced at all.

    ``(estimate, unpriceable)``: a quote-required estimator raises, so the
    call has no price; a zero is a price only when the tool computed it.
    """
    try:
        estimate = float(tool.estimate_cost(inputs) or 0.0)
    except Exception:
        return 0.0, True
    if estimate > 0:
        return estimate, False
    return estimate, not _tool_declares_computed_price(tool, inputs)


def _quota_reserve(tool: "BaseTool", inputs: Any):
    """Reserve quota for a paid call before the provider is contacted.

    Raises ``lib.quota_gate.QuotaPaused`` when the gate says no — the paid
    call must not happen, so no request and no ledger entry is produced.
    """
    if getattr(tool, "billing_model", None) not in ("metered", "membership"):
        return None
    gate = _quota_gate()
    if gate is None:
        return None
    estimate, cost_unknown = estimate_call_price(tool, inputs)
    points = 0.0
    estimator = getattr(tool, "estimate_points", None)
    if callable(estimator):
        try:
            points = float(estimator(inputs) or 0.0)
        except Exception:
            points = 0.0
    entry = gate.reserve(
        str(getattr(tool, "provider", "") or ""),
        tool=str(getattr(tool, "name", "") or ""),
        cost_usd=estimate,
        points=points,
        cost_unknown=cost_unknown,
    )
    entry["state_path"] = str(gate.state_path)
    return entry


def _quota_settle(entry, *, success: bool, actual_usd: Optional[float],
                  failure_kind: Optional[str], pre_submit: bool = False) -> None:
    """Close a quota reservation.

    The verdict follows the retry ledger's, except that the quota gate is
    deliberately more conservative: an outcome it cannot prove to be
    pre-submission keeps its reserve counted, because the provider may have
    billed the call.
    """
    if not entry:
        return
    try:
        from lib.quota_gate import ENTRY_COMPLETED, ENTRY_FAILED, ENTRY_UNKNOWN

        if success:
            state = ENTRY_COMPLETED
        elif pre_submit or failure_kind in _QUOTA_PRE_SUBMIT_KINDS:
            state = ENTRY_FAILED
        else:
            # The provider may have taken the call: the reserve stays counted.
            state = ENTRY_UNKNOWN
        from lib.quota_gate import QuotaGate

        QuotaGate(entry["state_path"]).settle(
            entry["id"],
            state=state,
            actual_usd=actual_usd,
            failure_kind=failure_kind,
        )
    except Exception:
        # The quota ledger is a safety net; it must never turn a successful
        # generation into a failed call.
        import logging
        logging.getLogger(__name__).warning(
            "quota settlement failed for entry %s", entry.get("id"), exc_info=True
        )


def _quota_report_balance(tool: "BaseTool", result: Any) -> None:
    """Let a provider refresh the gate's point balance.

    A membership tool that knows its own balance (Molica reports its credit
    balance) keeps the gate's balance honest without a second query. The
    convention is ``result.data["credits_balance"]``.
    """
    if getattr(tool, "billing_model", None) != "membership":
        return
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return
    balance = data.get("credits_balance")
    if not isinstance(balance, (int, float)) or isinstance(balance, bool):
        return
    try:
        from lib.quota_gate import QuotaGate

        QuotaGate().report_balance(
            str(getattr(tool, "provider", "") or ""), float(balance)
        )
    except Exception:
        # A balance refresh is observability: it must never fail a call.
        import logging
        logging.getLogger(__name__).warning(
            "quota balance refresh failed for %s", getattr(tool, "provider", ""),
            exc_info=True,
        )


def _ledger_begin(tool: "BaseTool", inputs: Any):
    """Open a paid-submission ledger entry before a metered call.

    Returns ``(ledger, job_id)`` or ``None`` when the tool is local, already
    manages its own ledger, or has no attributable output path (unscoped).
    """
    if getattr(tool, "billing_model", None) not in ("metered", "membership"):
        return None
    if getattr(tool, "ledger_managed", "wrapper") != "wrapper":
        return None
    if not isinstance(inputs, dict):
        return None
    output_path = inputs.get("output_path")
    if not output_path:
        return None
    from lib.generation_jobs import begin_submission, ledger_for_artifact

    ledger = ledger_for_artifact(output_path)
    if ledger is None:
        return None
    params = {k: v for k, v in inputs.items() if k not in ("output_path", "scene_id")}
    job = begin_submission(
        ledger,
        provider=str(getattr(tool, "provider", "") or ""),
        model=str(inputs.get("model") or getattr(tool, "model", "") or tool.name),
        prompt=str(inputs.get("prompt") or inputs.get("text") or ""),
        params=params,
    )
    return ledger, job.job_id


def _ledger_finish(handle, *, success: bool, failure_kind: Optional[str]) -> None:
    """Settle a wrapper-managed job without ever masking the tool result."""
    if not handle:
        return
    ledger, job_id = handle
    try:
        if success:
            ledger.transition(job_id, "completed")
        elif failure_kind in _PRE_SUBMIT_FAILURE_KINDS:
            ledger.transition(job_id, "failed")
        else:
            ledger.mark_unknown(job_id, reason=str(failure_kind or "unclassified"))
    except Exception:
        # The ledger is a safety net, not a second failure path. The event log
        # still carries the tool outcome; a ledger write failure must not turn
        # a successful generation into a failed call.
        import logging
        logging.getLogger(__name__).warning(
            "submission ledger update failed for job %s", job_id, exc_info=True
        )


def _failure_kind(*, exc: Optional[BaseException] = None, message: Any = None) -> str:
    """Classify a failure for the books (ledger + quota).

    The event layer is optional, so a missing module degrades to
    ``"unknown"`` — the conservative kind for the quota gate.
    """
    try:
        from lib.events import classify_failure

        return classify_failure(exc=exc, message=message)
    except Exception:
        return "unknown"


def _quota_blocked_result(exc: Exception) -> Optional["ToolResult"]:
    """Turn a quota refusal or gate failure into a normal tool failure.

    ``execute()`` keeps its contract (it returns a ``ToolResult`` and never
    leaks a new exception type); the agent still decides what to do with the
    failure. A paused gate and an unusable gate both fail closed: no provider
    call happens, and the failure is visible instead of stalling the caller.
    """
    from lib.quota_gate import QuotaGateError, QuotaPaused

    if not isinstance(exc, QuotaGateError):
        return None
    paused = isinstance(exc, QuotaPaused)
    data: dict[str, Any] = {
        "failure_kind": "quota_paused" if paused else "quota_unavailable"
    }
    if paused:
        data["quota"] = exc.decision.to_dict()
    return ToolResult(
        success=False,
        error=f"quota refused the call: {exc}",
        data=data,
    )


_disk_gate_warned = False


def _disk_gate():
    """The disk gate for this call, or ``None`` when nothing is enforced.

    The disk gate is the retention policy's early-warning system: at the
    pause threshold no *new* paid submission may start, because the next
    render is the one that fills the disk. Only paid submissions are gated —
    a quote or a cache hit writes nothing.
    """
    try:
        from lib.disk_gate import MODE_ENFORCE, DiskGate
    except Exception:  # pragma: no cover - the module is always present
        return None
    try:
        gate = DiskGate()
    except Exception:
        # A gate that cannot even be built must not stop production, but a
        # silent skip would look like "disk is healthy": say so once, and the
        # operator also sees it in `om retention status`.
        global _disk_gate_warned
        if not _disk_gate_warned:
            _disk_gate_warned = True
            import logging

            logging.getLogger(__name__).warning(
                "disk gate could not be initialised; paid submissions are not "
                "being checked against disk pressure",
                exc_info=True,
            )
        return None
    if gate.mode != MODE_ENFORCE:
        return None
    return gate


def _disk_gate_check(tool: "BaseTool", inputs: Any) -> None:
    """Refuse a new paid submission while the disk gate is paused.

    Raises ``lib.disk_gate.DiskPaused`` — the paid call must not happen, so
    no provider request and no ledger entry is produced.
    """
    if getattr(tool, "billing_model", None) not in ("metered", "membership"):
        return None
    gate = _disk_gate()
    if gate is None:
        return None
    decision = gate.check_submission()
    if decision.allowed:
        return None
    from lib.disk_gate import DiskPaused

    raise DiskPaused(decision)


def _disk_blocked_result(exc: Exception) -> Optional["ToolResult"]:
    """Turn a disk-gate refusal into a normal tool failure."""
    from lib.disk_gate import DiskGateError, DiskPaused

    if not isinstance(exc, DiskGateError):
        return None
    paused = isinstance(exc, DiskPaused)
    data: dict[str, Any] = {
        "failure_kind": "disk_paused" if paused else "disk_unavailable"
    }
    if paused:
        data["disk"] = exc.decision.to_dict()
    return ToolResult(
        success=False,
        error=f"disk gate refused the call: {exc}",
        data=data,
    )


def _paid_call_execute(fn: Callable) -> Callable:
    """Wrap a tool's execute() with the quota gate and the paid-call ledger.

    The wrapper sits *inside* the asset cache: a cache hit costs nothing and
    submits nothing, so it must not be reserved, counted or refused. A quote
    (``dry_run``) is likewise not a submission.

    The order inside the wrapper is the contract: the quota gate is asked
    first (a paused gate must produce no provider request and no ledger
    entry), the ledger records the intent second, and the call happens last.
    Both books are settled from the same verdict, except that the quota gate
    is deliberately more conservative about an outcome it cannot prove to be
    pre-submission.
    """
    if getattr(fn, "_paid_call_gated", False):
        return fn

    @functools.wraps(fn)
    def wrapper(self, inputs: Any, *args: Any, **kwargs):
        if isinstance(inputs, dict) and inputs.get("dry_run"):
            return fn(self, inputs, *args, **kwargs)
        try:
            _disk_gate_check(self, inputs)
        except Exception as exc:
            blocked = _disk_blocked_result(exc)
            if blocked is None:
                raise
            return blocked
        try:
            entry = _quota_reserve(self, inputs)
        except Exception as exc:
            blocked = _quota_blocked_result(exc)
            if blocked is None:
                raise
            return blocked
        ledger_handle = None
        try:
            ledger_handle = _ledger_begin(self, inputs)
            result = fn(self, inputs, *args, **kwargs)
        except Exception as exc:
            kind = _failure_kind(exc=exc)
            _ledger_finish(ledger_handle, success=False, failure_kind=kind)
            _quota_settle(
                entry,
                success=False,
                actual_usd=None,
                failure_kind=kind,
                pre_submit=isinstance(exc, _PRE_SUBMIT_EXCEPTIONS),
            )
            raise
        cost = getattr(result, "cost_usd", None)
        success = _success_flag(getattr(result, "success", None))
        failure_kind = None
        if success is False:
            failure_kind = _failure_kind(message=getattr(result, "error", None))
        _ledger_finish(ledger_handle, success=success is True, failure_kind=failure_kind)
        _quota_settle(
            entry,
            success=success is True,
            actual_usd=cost if isinstance(cost, (int, float)) else None,
            failure_kind=failure_kind,
        )
        if success is True:
            _quota_report_balance(self, result)
        return result

    wrapper._paid_call_gated = True  # type: ignore[attr-defined]
    return wrapper


def _instrument_execute(fn: Callable) -> Callable:
    """Wrap a tool's execute() with Backlot event emission.

    Appends start/finish/error entries to the owning project's events.jsonl
    when the call can be attributed to a project (explicit project_dir input
    or any path input under projects/). Powers the board's live activity
    ticker and per-scene generating states with zero agent involvement.

    Instrumentation is strictly non-fatal: any failure inside the event layer
    is swallowed and the tool call proceeds untouched.
    """
    if getattr(fn, "_backlot_instrumented", False):
        return fn

    depth_state = _EXECUTE_DEPTH  # shared across all tools (selector → provider)

    def _failure_context(source: Any) -> dict[str, Any]:
        """Failure facts (kind + submission state) read from one place.

        The event layer and the retry policy must read the same state, so
        both go through :mod:`lib.retry_safety` instead of each guessing.
        """
        try:
            from lib.retry_safety import decide_for_error, exception_context
        except Exception:
            return {}
        try:
            if isinstance(source, BaseException):
                carried = exception_context(source)
                if carried is not None:
                    return carried.to_dict()
                decision = decide_for_error(
                    source,
                    status_code=getattr(source, "status_code", None),
                    submission_state=getattr(source, "submission_state", None),
                )
            else:
                decision = decide_for_error(
                    getattr(source, "error", None),
                    status_code=getattr(source, "status_code", None),
                    kind=getattr(source, "failure_kind", None),
                    submission_state=getattr(source, "submission_state", None),
                )
            return {
                "failure_kind": decision.failure_kind,
                "submission_state": decision.submission_state,
                "retry_safe": decision.retry_safe,
                "action": decision.action,
            }
        except Exception:
            return {}

    @functools.wraps(fn)
    def wrapper(self, inputs: Any, *args: Any, **kwargs: Any):
        # Event layer is fully optional: if it can't import, run untouched.
        try:
            from lib.events import (
                RETRY_SAFE_FAILURE_KINDS,
                classify_failure,
                emit_event,
                infer_project_dir,
            )
        except Exception:
            return fn(self, inputs, *args, **kwargs)

        tool_name = getattr(self, "name", "") or self.__class__.__name__
        scene_id = inputs.get("scene_id") if isinstance(inputs, dict) else None
        output_path = inputs.get("output_path") if isinstance(inputs, dict) else None
        # Nesting depth: selector tools delegate to provider tools' execute().
        # Both emit (the ticker wants the provider name too), but depth lets
        # consumers dedupe — e.g. sum cost_usd only at depth 0.
        depth = getattr(depth_state, "value", 0)
        depth_state.value = depth + 1
        project_dir = infer_project_dir(inputs)

        # Snapshot the request before execute(): selector tools rewrite their
        # inputs and pass an adapted dict to the nested provider, so a late
        # fingerprint computed from post-execution inputs would describe a
        # different request. A shallow copy is O(keys) and always safe; the
        # deep copy is paid only when an event will actually be written.
        inputs_snapshot = dict(inputs) if isinstance(inputs, dict) else None
        fingerprint_attempted = False

        # Only compute the fingerprint when an event will actually be written:
        # unattributed calls must not pay for serialising their inputs.
        fingerprint: Optional[str] = None
        if project_dir is not None and inputs_snapshot is not None:
            # risk:swallowed-exception reason:"snapshot is best effort; an uncopyable input keeps the shallow copy and only degrades the optional fingerprint" owner:@kevinwanghd reviewed:2026-12-08
            try:
                inputs_snapshot = copy.deepcopy(inputs)
            except Exception:
                pass
            fingerprint_attempted = True
            # risk:swallowed-exception reason:"a fingerprint is optional observability; hashing failure must not block the tool call" owner:@kevinwanghd reviewed:2026-12-08
            try:
                fingerprint = self.event_fingerprint(inputs_snapshot)
            except Exception:
                fingerprint = None

        base = {
            "tool": tool_name,
            "scene_id": scene_id,
            "depth": depth if depth else None,
            "request_fingerprint": fingerprint,
        }
        if project_dir is not None:
            emit_event(
                project_dir,
                {
                    **base,
                    "event": "start",
                    "output_path": str(output_path) if output_path else None,
                },
            )

        started = time.monotonic()
        try:
            result = fn(self, inputs, *args, **kwargs)
            # A provider-reported cost replaces the tool's estimate: the
            # provider's own usage is closer to the invoice than a price
            # table (CARD-T05 segment 2).
            # risk:swallowed-exception reason:"cost extraction is observability; a provider response the extractor cannot read leaves the tool's own estimate in place rather than failing the call" owner:@kevinwanghd reviewed:2026-12-10
            try:
                apply_provider_cost(self, result, inputs=inputs)
            except Exception:
                pass
        except Exception as exc:
            kind = classify_failure(exc=exc)
            if project_dir is not None:
# A membership call that failed *after* the submission was
                # still paid for: the charge is recorded, so a failed run
                # does not hide the subscription spend.
                error_applies = _fixed_cost_applies(
                    self, None, None, kind, str(exc)[:300]
                )
                error_fixed = _fixed_cost_fields(self, error_applies)
                error_cost = error_fixed.get("fixed_cost_usd")
                context = _failure_context(exc)
                emit_event(
                    project_dir,
                    {
                        **base,
                        **context,
                        "event": "error",
                        "error": str(exc)[:300],
                        "success_state": "failed",
                        "failure_kind": kind,
                        "retry_safe": context.get("retry_safe", False),
                        "cost_source": _cost_source(self, None, None, kind),
                        "cost_usd": error_cost,
                        **error_fixed,
                        "duration_s": round(time.monotonic() - started, 2),
                    },
                )
            raise
        finally:
            depth_state.value = depth

        cost = getattr(result, "cost_usd", None)
        success = _success_flag(getattr(result, "success", None))
        error_text = getattr(result, "error", None)
        if success is True:
            failure_kind = None
            success_state = "ok"
        elif success is False:
            failure_kind = classify_failure(message=error_text)
            success_state = "failed"
        else:
            # No verdict from the tool: leave failure_kind absent so the
            # consumer's unknown bucket is reachable.
            failure_kind = None
            success_state = "unknown"
        # The membership charge is only recorded when this call actually
        # incurred it: a resumed collect, a cache hit or a pre-submission
        # failure cost nothing, and saying otherwise would double-count a
        # video.
        failure_context = (
            _failure_context(result) if failure_kind is not None else {}
        )
        fixed_applies = _fixed_cost_applies(self, result, cost, failure_kind, str(error_text or ""))
        fixed_fields = _fixed_cost_fields(self, fixed_applies, result)
        if fixed_fields:
            # A membership call costs the fixed charge, never 0: prefer the
            # priced cash value over the unknown the tool reported.
            fixed_usd = fixed_fields.get("fixed_cost_usd")
            if fixed_usd is not None:
                cost = fixed_usd
            elif cost is None or cost == 0.0:
                # The account is unpriced and the charge is real: "unknown",
                # never a fake zero next to a positive fixed charge.
                cost = None

        # The paid-call ledger and the quota reservation are settled by the
        # inner wrapper, which owns both books around the provider call.

        if project_dir is None:
            # The tool may have created its own project dir during execute
            # (first call of a run) — attribute the finish if possible.
            project_dir = infer_project_dir(inputs)
        if project_dir is not None:
            if not fingerprint_attempted and inputs_snapshot is not None:
                # risk:swallowed-exception reason:"late attribution only improves an optional field; failure leaves it absent rather than failing the call" owner:@kevinwanghd reviewed:2026-12-08
                try:
                    fingerprint = self.event_fingerprint(inputs_snapshot)
                    base["request_fingerprint"] = fingerprint
                except Exception:
                    pass
            emit_event(
                project_dir,
                {
                    **base,
                    "event": "finish",
                    "provider": str(getattr(self, "provider", "") or "") or None,
                    "output_path": str(output_path) if output_path else None,
                    "success": success,
                    "success_state": success_state,
                    # Keep the raw message so a regex verdict can be audited
                    # and recomputed later; the kind is derived, not truth.
                    "error": str(error_text)[:300] if error_text else None,
                    # NOTE: 0.0 is meaningful (ran for free) — only None is dropped.
                    "cost_usd": cost if isinstance(cost, (int, float)) else None,
                    "cost_source": _cost_source(self, result, cost, failure_kind),
                    "cost_reporting": self.resolved_cost_reporting(),
                    "cost_reporting_reason": (
                        self.resolved_cost_reporting_reason() or None
                        if self.resolved_cost_reporting() == "unavailable"
                        else None
                    ),
                    **fixed_fields,
                    "failure_kind": failure_kind,
                    "submission_state": failure_context.get("submission_state"),
                    "retry_safe": (
                        failure_context.get("retry_safe", False)
                        if failure_kind is not None else None
                    ),
                    "duration_s": round(time.monotonic() - started, 2),
                },
            )
        return result

    wrapper._backlot_instrumented = True  # type: ignore[attr-defined]
    return wrapper


_FILE_HASH_CHUNK = 1024 * 1024


def _hash_file(path: Path) -> Optional[str]:
    """SHA-256 of a file's bytes, read in chunks. None if it can't be read."""
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(_FILE_HASH_CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _fingerprint_value(value: Any) -> Any:
    """Make one cache-key value content-addressed.

    A value that points at an existing file is replaced by a hash of the file's
    bytes, so rewriting the file at the same path changes the key. A path string
    on its own would not, which would let a rerun restore output derived from
    stale input bytes. Lists and dicts are walked so nested asset paths are
    covered too; everything else passes through unchanged.
    """
    if isinstance(value, (str, os.PathLike)):
        try:
            path = Path(value)
            if path.is_file():
                digest = _hash_file(path)
                if digest is not None:
                    return {"__file_sha256__": digest}
        except (OSError, ValueError):
            pass
        return value
    if isinstance(value, (list, tuple)):
        return [_fingerprint_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _fingerprint_value(v) for k, v in value.items()}
    return value


def _is_cacheable(tool: "BaseTool", inputs: dict[str, Any]) -> bool:
    """Whether a call may be served from / written to the asset cache.

    Cache only reproducible, single-output calls whose sole side effect is the
    file they write: a declared idempotency contract, a concrete output_path to
    materialize into, not a publisher, and a determinism class that guarantees
    the same bytes: deterministic always, seeded only when a seed is pinned
    (an unpinned seed is effectively stochastic), stochastic never.
    """
    # A documented preflight must reach the tool's dry-run branch without
    # materializing an artifact or touching the cache's access metadata.
    if inputs.get("dry_run") and "dry_run" in tool.input_schema.get("properties", {}):
        return False
    if not tool.idempotency_key_fields:
        return False
    if not inputs.get("output_path"):
        return False
    if tool.tier == ToolTier.PUBLISH:
        return False
    det = tool.determinism
    if det == Determinism.STOCHASTIC:
        return False
    if det == Determinism.SEEDED and inputs.get("seed") is None:
        return False
    return True


def _result_from_cache(restored: dict[str, Any], dest: Any) -> "ToolResult":
    """Build a ToolResult for a cache hit that was materialized to ``dest``."""
    data = dict(restored.get("data") or {})
    # Repoint only the declared local-output references. Cache admission is
    # single-artifact; remote URLs, input paths, and other provenance stay put.
    original_outputs = {
        data[name] for name in ("output", "output_path")
        if isinstance(data.get(name), str)
    }
    for name in ("outputs", "video_paths", "image_paths", "audio_paths"):
        values = data.get(name)
        if (isinstance(values, list) and len(values) == 1
                and isinstance(values[0], str) and values[0] in original_outputs):
            data[name] = [str(dest)]
    for name in ("output", "output_path"):
        if name in data:
            data[name] = str(dest)
    data["cached"] = True
    return ToolResult(
        success=True,
        data=data,
        artifacts=[str(dest)],
        cost_usd=0.0,
        duration_seconds=0.0,
        seed=restored.get("seed"),
        model=restored.get("model"),
        from_cache=True,
    )


def _cache_execute(fn: Callable) -> Callable:
    """Wrap a tool's execute() with content-addressed output caching.

    When the asset cache is enabled and the call is reproducible, a repeat of a
    prior call links the cached artifact back into the requested output path and
    returns a free ToolResult without invoking fn or paying a provider. On a
    miss, fn runs and a single-file success is ingested for next time.

    The cache layer is strictly optional and non-fatal: any failure importing or
    using it falls through to the live call untouched. It is also off unless
    OPENMONTAGE_ASSET_CACHE is set, so an existing run behaves exactly as before.
    """
    if getattr(fn, "_asset_cached", False):
        return fn

    @functools.wraps(fn)
    def wrapper(self, inputs: Any, *args: Any, **kwargs: Any):
        try:
            from lib.asset_cache import asset_cache_enabled, get_default_asset_cache
        except Exception:
            return fn(self, inputs, *args, **kwargs)

        if not asset_cache_enabled() or not isinstance(inputs, dict):
            return fn(self, inputs, *args, **kwargs)
        if not _is_cacheable(self, inputs):
            return fn(self, inputs, *args, **kwargs)

        try:
            key = self.cache_key(inputs)
            cache = get_default_asset_cache()
        except Exception:
            return fn(self, inputs, *args, **kwargs)

        dest = inputs["output_path"]
        try:
            restored = cache.try_restore(key, Path(dest))
        except Exception:
            restored = None
        if restored is not None:
            return _result_from_cache(restored, dest)

        result = fn(self, inputs, *args, **kwargs)

        try:
            artifacts = getattr(result, "artifacts", None) or []
            if getattr(result, "success", False) and len(artifacts) == 1:
                art = Path(artifacts[0])
                if art.exists():
                    cache.store(
                        key,
                        art,
                        tool_name=self.name,
                        tool_version=self.version,
                        model=getattr(result, "model", None) or "",
                        seed=getattr(result, "seed", None),
                        cost_usd=float(getattr(result, "cost_usd", 0.0) or 0.0),
                        data=getattr(result, "data", None),
                    )
        except Exception:
            pass
        return result

    wrapper._asset_cached = True  # type: ignore[attr-defined]
    return wrapper


class BaseTool(ABC):
    """Abstract base class for all OpenMontage tools."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Auto-instrument every concrete execute() with Backlot events."""
        super().__init_subclass__(**kwargs)
        impl = cls.__dict__.get("execute")
        if impl is not None and not getattr(impl, "__isabstractmethod__", False):
            # Instrumentation is outermost so a cache *hit* still produces an
            # event: it is the only way cost_source="cache_hit" can be observed
            # and the only way tool time saved by the cache is measurable.
            # The quota gate sits inside the cache: a cache hit submits
            # nothing, so it neither spends nor gets refused.
            cls.execute = _instrument_execute(_cache_execute(_paid_call_execute(impl)))

    # --- Identity (override in subclasses) ---
    name: str = ""
    version: str = "0.1.0"
    tier: ToolTier = ToolTier.CORE
    stability: ToolStability = ToolStability.EXPERIMENTAL
    execution_mode: ExecutionMode = ExecutionMode.SYNC
    determinism: Determinism = Determinism.DETERMINISTIC
    runtime: ToolRuntime = ToolRuntime.LOCAL

    #: How the tool is billed: ``metered`` (per-call), ``local`` (no API cost),
    #: ``membership`` (subscription-backed, no per-call cost).
    #: ``None`` means "not declared here"; the registry resolves it from
    #: ``tools.billing_models.BILLING_MODELS`` and fails registration when the
    #: tool has no explicit entry. Used only to label ``cost_source`` — never
    #: to compute cost.
    billing_model: Optional[str] = None

    #: How this tool's cost is observed: ``provider`` (the tool reports the
    #: provider's per-call cost), ``fixed`` (subscription/membership gateway
    #: with a fixed charge per call) or ``unavailable`` (the cost cannot be
    #: observed; ``cost_reporting_reason`` must then say why).
    #: ``None`` means "not declared here"; the registry resolves it from
    #: ``tools.cost_reporting.COST_REPORTING`` and fails registration when a
    #: paid tool has no explicit entry.
    cost_reporting: Optional[str] = None

    #: Why the cost cannot be observed. Required for ``cost_reporting ==
    #: "unavailable"``; ignored otherwise.
    cost_reporting_reason: str = ""

    #: ``wrapper`` (default) lets the execute wrapper open/close the paid
    #: submission ledger around the call. ``explicit`` is for tools that wire
    #: the ledger themselves (they only know their provider task id mid-call).
    ledger_managed: str = "wrapper"

    #: True when submission state is observable to the ledger/retry layer.
    #: Wrapper-managed paid tools get this automatically at registration;
    #: explicit tools must declare it.
    submission_state_supported: bool = False

    # --- Dependencies ---
    # For API tools, add "env:ENVVAR_NAME" to signal required API keys
    dependencies: list[str] = []
    install_instructions: str = ""

    # --- Capabilities ---
    capability: str = "generic"
    provider: str = "openmontage"
    capabilities: list[str] = []
    input_schema: dict = {}
    output_schema: dict = {}
    artifact_schema: dict = {}
    progress_schema: Optional[dict] = None
    supports: dict[str, Any] = {}
    best_for: list[str] = []
    not_good_for: list[str] = []
    provider_matrix: dict[str, Any] = {}

    # --- Resource & retry ---
    resource_profile: ResourceProfile = ResourceProfile()
    retry_policy: RetryPolicy = RetryPolicy()

    # --- Resume & idempotency ---
    resume_support: ResumeSupport = ResumeSupport.NONE
    idempotency_key_fields: list[str] = []

    # --- Side effects & fallback ---
    side_effects: list[str] = []
    fallback: Optional[str] = None
    fallback_tools: list[str] = []

    # --- Agent skills (Layer 3 references) ---
    # Names of installed agent skills in .agents/skills/ that teach the
    # underlying technology. The orchestrator uses these to load relevant
    # API knowledge when planning tool usage.
    agent_skills: list[str] = []

    # --- Verification ---
    user_visible_verification: list[str] = []

    # --- Optional telemetry / quality hints for the scoring engine ---
    # If set (0.0-1.0), lib/scoring.py uses these directly instead of falling
    # back to stability-based heuristics. Leave unset unless the tool has a
    # real measured or well-calibrated value.
    quality_score: Optional[float] = None
    historical_success_rate: Optional[float] = None
    latency_p50_seconds: Optional[float] = None

    # ---- Status reporting ----

    def get_status(self) -> ToolStatus:
        """Check if this tool's dependencies are satisfied."""
        try:
            self.check_dependencies()
            return ToolStatus.AVAILABLE
        except DependencyError:
            return ToolStatus.UNAVAILABLE

    def check_dependencies(self) -> None:
        """Verify all dependencies are installed. Raises DependencyError if not."""
        for dep in self.dependencies:
            if dep.startswith(("cmd:", "binary:")):
                prefix = "cmd:" if dep.startswith("cmd:") else "binary:"
                cmd_name = dep[len(prefix) :]
                if shutil.which(cmd_name) is None:
                    raise DependencyError(
                        f"Command {cmd_name!r} not found. {self.install_instructions}"
                    )
            elif dep.startswith("env:"):
                env_name = dep[4:]
                if not os.environ.get(env_name):
                    raise DependencyError(
                        f"Environment variable {env_name!r} not set. {self.install_instructions}"
                    )
            elif dep.startswith("python:"):
                module_name = dep[7:]
                try:
                    __import__(module_name)
                except ImportError:
                    raise DependencyError(
                        f"Python module {module_name!r} not installed. {self.install_instructions}"
                    )

    def get_info(self) -> dict[str, Any]:
        """Return full tool contract info for registry/discovery."""
        usage_location = inspect.getfile(self.__class__)
        return {
            "name": self.name,
            "version": self.version,
            "tier": self.tier.value,
            "capability": self.capability,
            "provider": self.provider,
            "stability": self.stability.value,
            "status": self.get_status().value,
            "execution_mode": self.execution_mode.value,
            "determinism": self.determinism.value,
            "runtime": self.runtime.value,
            "module_path": self.__class__.__module__,
            "usage_location": usage_location,
            "dependencies": self.dependencies,
            "install_instructions": self.install_instructions,
            "capabilities": self.capabilities,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "artifact_schema": self.artifact_schema,
            "supports": self.supports,
            "best_for": self.best_for,
            "not_good_for": self.not_good_for,
            "provider_matrix": self.provider_matrix,
            "resource_profile": {
                "cpu_cores": self.resource_profile.cpu_cores,
                "ram_mb": self.resource_profile.ram_mb,
                "vram_mb": self.resource_profile.vram_mb,
                "disk_mb": self.resource_profile.disk_mb,
                "network_required": self.resource_profile.network_required,
            },
            "resume_support": self.resume_support.value,
            "side_effects": self.side_effects,
            "fallback": self.fallback,
            "fallback_tools": self.fallback_tools
            or ([self.fallback] if self.fallback else []),
            "agent_skills": self.agent_skills,
            "related_skills": self.agent_skills,
            "user_visible_verification": self.user_visible_verification,
            "cost_reporting": self.resolved_cost_reporting(),
            "cost_reporting_reason": self.resolved_cost_reporting_reason() or None,
            # The tool's declared fixed charge (a static property of the
            # contract), not a per-call claim.
            **_fixed_cost_fields(self, True),
            "quality_score": self.quality_score,
            "historical_success_rate": self.historical_success_rate,
            "latency_p50_seconds": self.latency_p50_seconds,
        }

    # ---- Cost estimation ----

    def resolved_cost_reporting(self) -> Optional[str]:
        """This tool's cost-reporting mode.

        The class declaration wins; otherwise the central table answers, so a
        tool used without the registry does not silently lose its contract.
        """
        from tools.cost_reporting import cost_reporting_for

        return cost_reporting_for(self.name, getattr(self, "cost_reporting", None))

    def resolved_cost_reporting_reason(self) -> str:
        """Why this tool's cost cannot be observed (empty when it can)."""
        from tools.cost_reporting import cost_reporting_reason_for

        return cost_reporting_reason_for(
            self.name, getattr(self, "cost_reporting_reason", "") or ""
        )

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        """Estimate cost in USD for the given inputs. Override for paid tools."""
        return 0.0

    def estimate_points(self, inputs: dict[str, Any]) -> float:
        """Estimate membership points consumed by one call.

        Override for membership-backed tools so the quota gate can track
        point consumption per provider.
        """
        return 0.0

    def estimate_runtime(self, inputs: dict[str, Any]) -> float:
        """Estimate runtime in seconds. Override for long-running tools."""
        return 0.0

    # ---- Idempotency ----

    def idempotency_key(self, inputs: dict[str, Any]) -> str:
        """Compute a cache key from idempotency fields."""
        key_data = {k: inputs.get(k) for k in self.idempotency_key_fields}
        raw = json.dumps(key_data, sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def cache_key(self, inputs: dict[str, Any]) -> str:
        """Content-addressed key for this call, used by the asset cache.

        Combines tool identity and version with the declared
        ``idempotency_key_fields`` so identical inputs to the same tool version
        resolve to the same key, while a version bump or a different tool never
        collides. Returns the full SHA-256 hex; the cache stores blobs under it.

        File-valued fields are fingerprinted by content, not by path string, so
        rewriting an input file at the same path changes the key rather than
        serving output derived from the old bytes. For tools that exclude output
        paths from this set, placement alone does not change the key. The normalized
        destination suffix is included because local encoders select their
        output container from it; moving between formats must render again.
        """
        key_data = {
            "tool": self.name,
            "version": self.version,
            "output_suffix": Path(inputs.get("output_path") or "").suffix.lower(),
            "fields": {
                k: _fingerprint_value(inputs.get(k))
                for k in self.idempotency_key_fields
            },
        }
        raw = json.dumps(key_data, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def event_fingerprint(self, inputs: dict[str, Any]) -> Optional[str]:
        """Stable identity for one *request*, used to detect resubmissions.

        Structural, not content-addressed: file inputs are represented by
        their path string, never by hashing the file. The event layer runs on
        every call, so it must not add IO to a paid generation path — the
        asset cache owns content hashing. Uses ``idempotency_key_fields`` when
        declared, otherwise every input except placement keys.

        Returns ``None`` (not a constant) when the inputs cannot be
        canonicalised or exceed the size cap: a shared fallback hash would make
        every call look like a resubmission of every other call.
        """
        name = self.name or self.__class__.__name__
        if self.idempotency_key_fields:
            payload = {
                key: (inputs or {}).get(key)
                for key in self.idempotency_key_fields
            }
        else:
            payload = {
                key: value
                for key, value in (inputs or {}).items()
                if key not in _NON_REQUEST_KEYS
            }
        # Scene scope belongs to the request on *both* paths. Two scenes with
        # the same prompt are two legitimate requests, not a resubmission.
        scene = (inputs or {}).get("scene_id")
        if scene is not None:
            payload["__scene_id__"] = scene
        # Estimate *before* rebuilding the structure: a huge flat string must
        # be rejected without walking/normalising the payload.
        if _rough_payload_size(payload, _MAX_FINGERPRINT_BYTES) > _MAX_FINGERPRINT_BYTES:
            return None
        payload = {key: _event_value(value) for key, value in payload.items()}
        try:
            raw = json.dumps(
                {"tool": name, "version": self.version, "inputs": payload},
                sort_keys=True,
                default=str,
            )
        # risk:swallowed-exception reason:"fallback canonicalisation keeps the fingerprint usable when json cannot sort mixed keys; failure degrades to None" owner:@kevinwanghd reviewed:2026-12-08
        except Exception:
            try:
                items = sorted(
                    (str(key), repr(value)) for key, value in payload.items()
                )
                raw = repr((name, self.version, items))
            # risk:swallowed-exception reason:"a fingerprint is optional observability; a doubly unhashable payload degrades to None" owner:@kevinwanghd reviewed:2026-12-08
            except Exception:
                return None
        if len(raw.encode("utf-8")) > _MAX_FINGERPRINT_BYTES:
            return None
        return hashlib.sha256(raw.encode()).hexdigest()

    # ---- Execution ----

    @abstractmethod
    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        """Run the tool. Subclasses must implement this."""
        ...

    def dry_run(self, inputs: dict[str, Any]) -> dict[str, Any]:
        """Preflight check without side effects. Override for paid/publishing tools."""
        from tools.provider_pricing import PriceQuoteRequired

        quote_error = None
        try:
            estimated_cost = self.estimate_cost(inputs)
        except PriceQuoteRequired as exc:
            estimated_cost = None
            quote_error = str(exc)
        return {
            "tool": self.name,
            "estimated_cost_usd": estimated_cost,
            "cost_status": "quote_required" if quote_error else "estimated",
            "quote_reason": quote_error,
            "estimated_runtime_seconds": self.estimate_runtime(inputs),
            "status": self.get_status().value,
            "would_execute": True,
        }

    # ---- CLI helper ----

    def run_command(
        self,
        cmd: list[str],
        *,
        timeout: Optional[int] = None,
        cwd: Optional[Path] = None,
    ) -> subprocess.CompletedProcess:
        """Run a subprocess command with standard error handling.

        On Windows, resolves .cmd/.bat wrappers (e.g. npx, npm) via
        shutil.which() so subprocess.run() can find them without shell=True.
        """
        resolved_cmd = list(cmd)
        if platform.system() == "Windows" and resolved_cmd:
            exe = shutil.which(resolved_cmd[0])
            if exe:
                resolved_cmd[0] = exe
        try:
            return subprocess.run(
                resolved_cmd,
                capture_output=True,
                text=True,
                # Force UTF-8 decoding. The default uses the OS locale (cp1252 on
                # Windows), which raises UnicodeDecodeError on a subprocess that
                # emits Unicode/emoji (e.g. Remotion's progress output), killing the
                # reader thread and potentially swallowing the real error text.
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=cwd,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            detail = stderr or stdout or str(exc)
            raise ToolCommandError(
                exc.returncode,
                exc.cmd,
                output=exc.output,
                stderr=exc.stderr,
                detail=detail,
            ) from exc


class ToolCommandError(subprocess.CalledProcessError):
    """CalledProcessError with stderr/stdout surfaced in str(error)."""

    def __init__(
        self,
        returncode: int,
        cmd: list[str],
        *,
        output: Optional[str] = None,
        stderr: Optional[str] = None,
        detail: str = "",
    ) -> None:
        super().__init__(returncode, cmd, output=output, stderr=stderr)
        self.detail = detail

    def __str__(self) -> str:
        base = super().__str__()
        if self.detail:
            return f"{base}\n{self.detail}"
        return base


class DependencyError(Exception):
    """Raised when a tool's dependency is not satisfied."""

    pass
