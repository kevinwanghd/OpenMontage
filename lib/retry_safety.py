"""The single source of truth for "may this failure be retried automatically?".

CARD-T11 / PRD S3: ``retry_safe = f(failure_kind, submission_state)``.

The rule is deliberately narrow. Only a **provably unsubmitted** rate limit may
be retried automatically. Everything else -- a paid submission that may or may
not have reached the provider, a provider outage, a dead key, a bad prompt --
is surfaced to the operator instead of being silently re-paid.

Why narrow: the expensive failure is not the failed call, it is the second
call. A request that may already have been billed must be reconciled with the
provider first, never re-submitted. The PRD encodes exactly one automatic
retry: ``not_submitted + rate_limited``.

Tools and schedulers CALL this module; they never re-implement the matrix.
The rule is stated once, in :func:`is_retry_safe`, and the action table in
:data:`_ACTION_TABLE` is derived from the same two dimensions.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from lib.failure_classification import FailureKind, classify_failure, resolve_failure_kind


class SubmissionState(str, Enum):
    """How far the paid request got.

    ``NOT_SUBMITTED`` is a positive claim: the request provably never reached
    the provider. ``SUBMITTED`` means the provider has it. ``UNKNOWN`` is the
    default for a missing or unscoped state -- and it is the safe default,
    because it can never authorise an automatic retry.
    """

    NOT_SUBMITTED = "not_submitted"
    SUBMITTED = "submitted"
    UNKNOWN = "unknown"


class RetryAction(str, Enum):
    """What the caller should do with the failure."""

    #: Re-submit the same request. The only automatic path.
    RETRY = "retry"
    #: Retry the *same* HTTP call with backoff. Never a new submission.
    BACKOFF_IN_PLACE = "backoff_in_place"
    #: Ask the provider what happened before doing anything else.
    RECONCILE = "reconcile"
    #: A human/operator has to act (key, quota, disk, local setup).
    ESCALATE = "escalate"
    #: The request itself is bad; a new attempt fails the same way.
    REJECT = "reject"


#: The one combination that may be retried automatically.
AUTO_RETRY_COMBINATIONS: frozenset[tuple[FailureKind, SubmissionState]] = frozenset(
    {(FailureKind.RATE_LIMITED, SubmissionState.NOT_SUBMITTED)}
)

#: Job ledger states that mean "the provider has this request".
_JOB_STATE_SUBMISSION: dict[str, SubmissionState] = {
    "planned": SubmissionState.NOT_SUBMITTED,
    "repair": SubmissionState.NOT_SUBMITTED,
    "submitted": SubmissionState.SUBMITTED,
    "processing": SubmissionState.SUBMITTED,
    "recovered": SubmissionState.SUBMITTED,
    "completed": SubmissionState.SUBMITTED,
    "reviewed": SubmissionState.SUBMITTED,
    "accepted": SubmissionState.SUBMITTED,
    "cancel_requested": SubmissionState.SUBMITTED,
    "cancelled": SubmissionState.SUBMITTED,
    "unknown": SubmissionState.UNKNOWN,
}

#: States whose meaning depends on whether the provider ever got the request.
_JOB_STATE_NEEDS_TASK_ID: frozenset[str] = frozenset({"failed", "rejected"})


def _build_action_table() -> dict[tuple[FailureKind, SubmissionState], RetryAction]:
    """The action for every (failure_kind, submission_state) pair.

    Built explicitly rather than derived, because the mapping encodes intent:
    a rate limit before submission is retried, the same rate limit after
    submission is a poll that must back off in place, and a rate limit of
    unknown provenance must be reconciled.
    """
    not_submitted: dict[FailureKind, RetryAction] = {
        FailureKind.RATE_LIMITED: RetryAction.RETRY,
        FailureKind.QUOTA_EXHAUSTED: RetryAction.ESCALATE,
        FailureKind.PROVIDER_UNAVAILABLE: RetryAction.ESCALATE,
        FailureKind.PROVIDER_TIMEOUT: RetryAction.ESCALATE,
        FailureKind.NETWORK_ERROR: RetryAction.ESCALATE,
        FailureKind.AUTH_ERROR: RetryAction.ESCALATE,
        FailureKind.INVALID_REQUEST: RetryAction.REJECT,
        FailureKind.CONTENT_REJECTED: RetryAction.REJECT,
        FailureKind.LOCAL_CONFIG_ERROR: RetryAction.ESCALATE,
        FailureKind.RESOURCE_ERROR: RetryAction.ESCALATE,
        FailureKind.UNKNOWN_ERROR: RetryAction.ESCALATE,
    }
    submitted: dict[FailureKind, RetryAction] = {
        FailureKind.RATE_LIMITED: RetryAction.BACKOFF_IN_PLACE,
        FailureKind.PROVIDER_UNAVAILABLE: RetryAction.BACKOFF_IN_PLACE,
        FailureKind.PROVIDER_TIMEOUT: RetryAction.BACKOFF_IN_PLACE,
        FailureKind.NETWORK_ERROR: RetryAction.RECONCILE,
        FailureKind.AUTH_ERROR: RetryAction.ESCALATE,
        FailureKind.INVALID_REQUEST: RetryAction.REJECT,
        FailureKind.CONTENT_REJECTED: RetryAction.REJECT,
        FailureKind.QUOTA_EXHAUSTED: RetryAction.ESCALATE,
        FailureKind.LOCAL_CONFIG_ERROR: RetryAction.ESCALATE,
        FailureKind.RESOURCE_ERROR: RetryAction.ESCALATE,
        FailureKind.UNKNOWN_ERROR: RetryAction.RECONCILE,
    }
    unknown: dict[FailureKind, RetryAction] = {
        FailureKind.RATE_LIMITED: RetryAction.RECONCILE,
        FailureKind.PROVIDER_UNAVAILABLE: RetryAction.RECONCILE,
        FailureKind.PROVIDER_TIMEOUT: RetryAction.RECONCILE,
        FailureKind.NETWORK_ERROR: RetryAction.RECONCILE,
        FailureKind.AUTH_ERROR: RetryAction.ESCALATE,
        FailureKind.INVALID_REQUEST: RetryAction.REJECT,
        FailureKind.CONTENT_REJECTED: RetryAction.REJECT,
        FailureKind.QUOTA_EXHAUSTED: RetryAction.ESCALATE,
        FailureKind.LOCAL_CONFIG_ERROR: RetryAction.ESCALATE,
        FailureKind.RESOURCE_ERROR: RetryAction.ESCALATE,
        FailureKind.UNKNOWN_ERROR: RetryAction.RECONCILE,
    }
    table: dict[tuple[FailureKind, SubmissionState], RetryAction] = {}
    for state, mapping in (
        (SubmissionState.NOT_SUBMITTED, not_submitted),
        (SubmissionState.SUBMITTED, submitted),
        (SubmissionState.UNKNOWN, unknown),
    ):
        for kind, action in mapping.items():
            table[(kind, state)] = action
    return table


_ACTION_TABLE: dict[tuple[FailureKind, SubmissionState], RetryAction] = _build_action_table()

_REASONS: dict[tuple[FailureKind, SubmissionState], str] = {
    (FailureKind.RATE_LIMITED, SubmissionState.NOT_SUBMITTED):
        "the request provably never reached the provider, so an automatic "
        "resubmit cannot double-pay",
    (FailureKind.RATE_LIMITED, SubmissionState.SUBMITTED):
        "the provider already has this request; back off the same HTTP call "
        "and never resubmit",
    (FailureKind.RATE_LIMITED, SubmissionState.UNKNOWN):
        "the request may already have been submitted; reconcile with the "
        "provider before any new submission",
}


def resolve_submission_state(value: Any) -> SubmissionState:
    """Normalize any input to a :class:`SubmissionState`.

    Missing, malformed, or unscoped values become ``UNKNOWN`` -- and an
    unknown state can never authorise an automatic retry.
    """
    if isinstance(value, SubmissionState):
        return value
    if isinstance(value, str):
        try:
            return SubmissionState(value.strip().lower())
        except ValueError:
            return SubmissionState.UNKNOWN
    return SubmissionState.UNKNOWN


def is_retry_safe(failure_kind: Any, submission_state: Any) -> bool:
    """THE rule. The only place that decides whether a failure may be retried.

    True for exactly one combination: a rate limit on a request that was
    never submitted. Everything else -- including every ``submitted`` and
    ``unknown`` state -- is not retry-safe.
    """
    kind = resolve_failure_kind(failure_kind)
    state = resolve_submission_state(submission_state)
    return (kind, state) in AUTO_RETRY_COMBINATIONS


@dataclass(frozen=True)
class RetryDecision:
    """The rule's answer for one failure."""

    failure_kind: str
    submission_state: str
    retry_safe: bool
    action: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_kind": self.failure_kind,
            "submission_state": self.submission_state,
            "retry_safe": self.retry_safe,
            "action": self.action,
            "reason": self.reason,
        }


def decide(failure_kind: Any, submission_state: Any) -> RetryDecision:
    """The rule plus the action the caller should take."""
    kind = resolve_failure_kind(failure_kind)
    state = resolve_submission_state(submission_state)
    action = _ACTION_TABLE[(kind, state)]
    reason = _REASONS.get(
        (kind, state),
        f"{state.value} + {kind.value}: {action.value}",
    )
    return RetryDecision(
        failure_kind=kind.value,
        submission_state=state.value,
        retry_safe=(kind, state) in AUTO_RETRY_COMBINATIONS,
        action=action.value,
        reason=reason,
    )


def decide_for_error(
    error: Any = None,
    *,
    status_code: Any = None,
    kind: Any = None,
    submission_state: Any = None,
) -> RetryDecision:
    """Classify a failure and decide what to do with it."""
    classified = classify_failure(error, status_code=status_code, kind=kind)
    return decide(classified, submission_state)


def submission_state_for_transport(
    *,
    status_code: Any = None,
    exception: BaseException | None = None,
    task_accepted: bool = False,
) -> SubmissionState:
    """How far one failed HTTP call got, from what the transport proved.

    Tools keep guessing this per provider. The guesses differ, so the state is
    derived here once:

    * a task or resource id came back -> the provider holds the request;
    * a 4xx response -> the provider refused it before accepting the work, so
      nothing was billed;
    * a 5xx response, or a failure with no response at all (timeout, dropped
      connection) -> the answer was lost, not the submission: ``unknown``;
    * a failure that never left the machine (missing key, bad path, local
      config) -> ``not_submitted``.
    """
    if task_accepted:
        return SubmissionState.SUBMITTED
    if isinstance(status_code, int):
        if 400 <= status_code < 500:
            return SubmissionState.NOT_SUBMITTED
        return SubmissionState.UNKNOWN
    if exception is not None:
        kind = classify_failure(exception)
        ambiguous = {
            FailureKind.PROVIDER_TIMEOUT,
            FailureKind.NETWORK_ERROR,
            FailureKind.PROVIDER_UNAVAILABLE,
            FailureKind.UNKNOWN_ERROR,
        }
        return SubmissionState.UNKNOWN if kind in ambiguous else SubmissionState.NOT_SUBMITTED
    return SubmissionState.UNKNOWN


def decide_transport_failure(
    *,
    exception: BaseException | None = None,
    status_code: Any = None,
    kind: Any = None,
    task_accepted: bool = False,
    submission_state: Any = None,
) -> RetryDecision:
    """The rule applied to one failed HTTP call.

    ``submission_state`` may be passed explicitly when the tool knows more than
    the transport does (it already recorded a task id, or the call was never
    scoped). Otherwise the state is derived by
    :func:`submission_state_for_transport`.
    """
    resolved_kind = classify_failure(exception, status_code=status_code, kind=kind)
    state = (
        resolve_submission_state(submission_state)
        if submission_state is not None
        else submission_state_for_transport(
            status_code=status_code, exception=exception, task_accepted=task_accepted
        )
    )
    return decide(resolved_kind, state)


#: Actions that never create a second paid submission: repeating the SAME call
#: (poll a task, fetch a url) either re-asks for state we already own or backs
#: off a request the provider already holds. `escalate` and `reject` stop.
_IN_PLACE_ACTIONS: frozenset[RetryAction] = frozenset({
    RetryAction.RETRY,
    RetryAction.BACKOFF_IN_PLACE,
    RetryAction.RECONCILE,
})


def may_resubmit(
    *,
    exception: BaseException | None = None,
    status_code: Any = None,
    kind: Any = None,
    task_accepted: bool = False,
    submission_state: Any = None,
    attempts_used: int = 0,
    max_attempts: int = 1,
) -> bool:
    """May a retry loop issue ANOTHER paid submission?

    The only "yes" the PRD allows: a rate limit on a request that provably
    never became a submission, with attempts still in budget. A tool loop that
    asks this question never keeps its own list of retryable status codes.
    """
    if attempts_used >= max_attempts:
        return False
    decision = decide_transport_failure(
        exception=exception,
        status_code=status_code,
        kind=kind,
        task_accepted=task_accepted,
        submission_state=submission_state,
    )
    return decision.retry_safe


def may_retry_in_place(
    *,
    exception: BaseException | None = None,
    status_code: Any = None,
    kind: Any = None,
    task_accepted: bool = False,
    submission_state: Any = None,
    attempts_used: int = 0,
    max_attempts: int = 1,
) -> bool:
    """May a loop repeat THIS call (poll, download) with backoff?

    Broader than :func:`may_resubmit` because it cannot double-pay: the request
    already exists upstream. `submitted + rate_limited` is exactly the case the
    PRD says must back off in place rather than resubmit.
    """
    if attempts_used >= max_attempts:
        return False
    decision = decide_transport_failure(
        exception=exception,
        status_code=status_code,
        kind=kind,
        task_accepted=task_accepted,
        submission_state=submission_state,
    )
    return RetryAction(decision.action) in _IN_PLACE_ACTIONS


def submission_state_from_job(job: Any) -> SubmissionState:
    """Derive the submission state from a job ledger record.

    A job that failed *after* the provider took it (``failed`` with a
    provider task id) is ``submitted`` -- it was billed. A job that failed
    before any provider task existed is ``not_submitted``.
    """
    if job is None:
        return SubmissionState.UNKNOWN
    if isinstance(job, dict):
        state = str(job.get("state") or "")
        task_id = job.get("provider_task_id")
    else:
        state = str(getattr(job, "state", "") or "")
        task_id = getattr(job, "provider_task_id", None)
    if state in _JOB_STATE_NEEDS_TASK_ID:
        return SubmissionState.SUBMITTED if task_id else SubmissionState.NOT_SUBMITTED
    return _JOB_STATE_SUBMISSION.get(state, SubmissionState.UNKNOWN)


def scope_submission_state(state: Any, *, scoped: bool) -> SubmissionState:
    """Apply the scoping rule to a state a tool observed.

    An unscoped call (no ``output_path``, no ledger) has no record to prove
    what reached the provider, so its state is ``unknown`` -- the PRD's
    explicit default. A scoped call keeps the state the tool observed.
    """
    if not scoped:
        return SubmissionState.UNKNOWN
    return resolve_submission_state(state)


def submission_state_from_result(result: Any) -> SubmissionState:
    """Read the submission state a tool attached to its result.

    A result that carries no state (or an unscoped call with no ledger) is
    ``unknown``.
    """
    if result is None:
        return SubmissionState.UNKNOWN
    value = result.get("submission_state") if isinstance(result, dict) else getattr(result, "submission_state", None)
    return resolve_submission_state(value)


def failure_kind_from_result(result: Any) -> FailureKind:
    """Read (or derive) the failure kind of a tool result."""
    if result is None:
        return FailureKind.UNKNOWN_ERROR
    if isinstance(result, dict):
        declared = result.get("failure_kind")
        error = result.get("error")
        status_code = result.get("status_code")
    else:
        declared = getattr(result, "failure_kind", None)
        error = getattr(result, "error", None)
        status_code = getattr(result, "status_code", None)
    if declared is not None:
        return resolve_failure_kind(declared)
    return classify_failure(error, status_code=status_code)


def retry_safe_for_result(result: Any) -> bool:
    """The rule applied to a tool result.

    This is what callers use; they never re-derive the matrix.
    """
    return is_retry_safe(failure_kind_from_result(result), submission_state_from_result(result))


def decision_for_result(result: Any) -> RetryDecision:
    """The full decision for a tool result."""
    return decide(failure_kind_from_result(result), submission_state_from_result(result))


class SubmissionFailure(RuntimeError):
    """A failure that carries its own retry decision.

    Raised by tools (or by the scheduler) when a paid call fails. The
    decision travels with the exception, so the handler and the event layer
    read the same state instead of re-deriving it.
    """

    def __init__(
        self,
        message: str,
        *,
        failure_kind: Any = None,
        submission_state: Any = None,
        status_code: Any = None,
    ) -> None:
        super().__init__(message)
        kind = classify_failure(message, status_code=status_code, kind=failure_kind)
        state = resolve_submission_state(submission_state)
        decision = decide(kind, state)
        self.failure_kind = decision.failure_kind
        self.submission_state = decision.submission_state
        self.retry_safe = decision.retry_safe
        self.action = decision.action
        self.reason = decision.reason


def attach_failure_context(
    exc: BaseException,
    *,
    failure_kind: Any = None,
    submission_state: Any = None,
    status_code: Any = None,
) -> BaseException:
    """Attach the failure context to an arbitrary exception.

    The PRD asks for the state to travel through the exception context; this
    is that channel. The attributes are set on the exception, so the handler
    and the event layer read the same values the tool declared.
    """
    kind = classify_failure(exc, status_code=status_code, kind=failure_kind)
    state = resolve_submission_state(submission_state)
    decision = decide(kind, state)
    exc.failure_kind = decision.failure_kind  # type: ignore[attr-defined]
    exc.submission_state = decision.submission_state  # type: ignore[attr-defined]
    exc.retry_safe = decision.retry_safe  # type: ignore[attr-defined]
    exc.retry_action = decision.action  # type: ignore[attr-defined]
    return exc


def exception_context(exc: BaseException) -> Optional[RetryDecision]:
    """Read the decision an exception carries, if any."""
    kind = getattr(exc, "failure_kind", None)
    state = getattr(exc, "submission_state", None)
    if kind is None and state is None:
        return None
    return decide(kind, state)
