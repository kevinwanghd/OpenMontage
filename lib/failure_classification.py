"""One vocabulary for "what went wrong" (CARD-T11).

This module owns the failure taxonomy and the classifier that maps a provider
response (HTTP status, exception type, message text) onto it. It owns nothing
else: the retry decision lives in :mod:`lib.retry_safety`, and the health
routing in :mod:`lib.provider_health`. Keeping the taxonomy separate is what
lets three consumers agree on what "rate_limited" means without any of them
re-deriving it.

The taxonomy is deliberately coarse. It answers one question per failure --
"could a machine retry this, and would that cost money?" -- not "what exactly
went wrong". The fine-grained reason belongs in the error text, which the
ledger keeps.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Optional


class FailureKind(str, Enum):
    """Canonical failure classes.

    ``UNKNOWN_ERROR`` is the honest default: an unclassified failure is not a
    licence to retry, it is a licence to escalate.
    """

    RATE_LIMITED = "rate_limited"
    QUOTA_EXHAUSTED = "quota_exhausted"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    NETWORK_ERROR = "network_error"
    AUTH_ERROR = "auth_error"
    INVALID_REQUEST = "invalid_request"
    CONTENT_REJECTED = "content_rejected"
    LOCAL_CONFIG_ERROR = "local_config_error"
    RESOURCE_ERROR = "resource_error"
    UNKNOWN_ERROR = "unknown_error"


#: HTTP status -> failure kind. Numeric codes are matched first because they
#: are the only signal every provider agrees on.
_STATUS_KINDS: dict[int, FailureKind] = {
    400: FailureKind.INVALID_REQUEST,
    401: FailureKind.AUTH_ERROR,
    402: FailureKind.QUOTA_EXHAUSTED,
    403: FailureKind.AUTH_ERROR,
    404: FailureKind.INVALID_REQUEST,
    405: FailureKind.INVALID_REQUEST,
    408: FailureKind.PROVIDER_TIMEOUT,
    409: FailureKind.INVALID_REQUEST,
    415: FailureKind.INVALID_REQUEST,
    422: FailureKind.INVALID_REQUEST,
    429: FailureKind.RATE_LIMITED,
    500: FailureKind.PROVIDER_UNAVAILABLE,
    502: FailureKind.PROVIDER_UNAVAILABLE,
    503: FailureKind.PROVIDER_UNAVAILABLE,
    504: FailureKind.PROVIDER_UNAVAILABLE,
    507: FailureKind.RESOURCE_ERROR,
}

#: Exception class names -> failure kind. Matched on the MRO so
#: ``requests.exceptions.ReadTimeout`` is recognised without importing
#: requests (not every provider uses it).
_EXCEPTION_KINDS: dict[str, FailureKind] = {
    "TimeoutError": FailureKind.PROVIDER_TIMEOUT,
    "socket.timeout": FailureKind.PROVIDER_TIMEOUT,
    "ReadTimeout": FailureKind.PROVIDER_TIMEOUT,
    "ConnectTimeout": FailureKind.PROVIDER_TIMEOUT,
    "Timeout": FailureKind.PROVIDER_TIMEOUT,
    "ConnectionError": FailureKind.NETWORK_ERROR,
    "ConnectionResetError": FailureKind.NETWORK_ERROR,
    "ConnectionRefusedError": FailureKind.NETWORK_ERROR,
    "ConnectionAbortedError": FailureKind.NETWORK_ERROR,
    "ConnectError": FailureKind.NETWORK_ERROR,
    "ReadError": FailureKind.NETWORK_ERROR,
    "ChunkedEncodingError": FailureKind.NETWORK_ERROR,
    "SSLError": FailureKind.NETWORK_ERROR,
    "ProxyError": FailureKind.NETWORK_ERROR,
    "NewConnectionError": FailureKind.NETWORK_ERROR,
    "URLError": FailureKind.NETWORK_ERROR,
    "FileNotFoundError": FailureKind.LOCAL_CONFIG_ERROR,
    "NotADirectoryError": FailureKind.LOCAL_CONFIG_ERROR,
    "IsADirectoryError": FailureKind.LOCAL_CONFIG_ERROR,
    "PermissionError": FailureKind.LOCAL_CONFIG_ERROR,
    "ImportError": FailureKind.LOCAL_CONFIG_ERROR,
    "ModuleNotFoundError": FailureKind.LOCAL_CONFIG_ERROR,
    "MemoryError": FailureKind.RESOURCE_ERROR,
    "DiskFull": FailureKind.RESOURCE_ERROR,
}

#: Message patterns -> failure kind. First match wins, so the order below is
#: the precedence: transient-throttling signals win over generic wording.
_MESSAGE_PATTERNS: tuple[tuple[FailureKind, tuple[str, ...]], ...] = (
    (FailureKind.RATE_LIMITED, (
        r"\b429\b",
        r"rate[\s_-]?limit",
        r"too many requests",
        r"throttl",
        r"slow down",
        # A concurrency quota is a throttle, not a spent balance.
        r"quota exceeded for types:\s*concurrency",
    )),
    (FailureKind.QUOTA_EXHAUSTED, (
        r"quota",
        r"insufficient points",
        r"out of credits",
        r"no credits",
        r"insufficient balance",
        r"payment required",
    )),
    (FailureKind.AUTH_ERROR, (
        r"\b401\b",
        r"\b403\b",
        r"unauthorized",
        r"unauthenticated",
        r"invalid api[\s_-]?key",
        r"authentication",
        r"forbidden",
    )),
    (FailureKind.LOCAL_CONFIG_ERROR, (
        r"no such file",
        r"file not found",
        r"no module named",
        r"is not installed",
        r"missing dependency",
        r"cannot find",
        r"invalid path",
        r"missing api[\s_-]?key",
        r"no api[\s_-]?key",
        r"permission denied",
    )),
    (FailureKind.CONTENT_REJECTED, (
        r"content policy",
        r"content filter",
        r"moderation",
        r"\bnsfw\b",
        r"safety check",
        r"policy violation",
        r"prohibited content",
    )),
    (FailureKind.INVALID_REQUEST, (
        r"\b400\b",
        r"invalid request",
        r"invalid parameter",
        r"invalid argument",
        r"bad request",
        r"validation",
        r"missing required",
        r"not supported",
        r"unsupported",
    )),
    (FailureKind.PROVIDER_UNAVAILABLE, (
        r"\b500\b",
        r"\b502\b",
        r"\b503\b",
        r"\b504\b",
        r"internal server error",
        r"bad gateway",
        r"service unavailable",
        r"upstream error",
        r"server overloaded",
    )),
    (FailureKind.PROVIDER_TIMEOUT, (
        r"timeout",
        r"timed out",
        r"deadline exceeded",
    )),
    (FailureKind.NETWORK_ERROR, (
        r"connection reset",
        r"connection aborted",
        r"connection refused",
        r"connection error",
        r"network error",
        r"name resolution",
        r"\b dns\b",
        r"\bssl\b",
        r"proxy error",
    )),
    (FailureKind.RESOURCE_ERROR, (
        r"no space left",
        r"disk full",
        r"out of memory",
        r"cannot allocate memory",
    )),
)

_COMPILED_PATTERNS: tuple[tuple[FailureKind, tuple[re.Pattern[str], ...]], ...] = tuple(
    (kind, tuple(re.compile(p) for p in patterns))
    for kind, patterns in _MESSAGE_PATTERNS
)


def resolve_failure_kind(value: Any) -> FailureKind:
    """Normalize any input to a :class:`FailureKind`.

    Missing, malformed, or unknown values become ``UNKNOWN_ERROR`` -- an
    unclassified failure must never be mistaken for a benign one.
    """
    if isinstance(value, FailureKind):
        return value
    if isinstance(value, str):
        try:
            return FailureKind(value.strip().lower())
        except ValueError:
            return FailureKind.UNKNOWN_ERROR
    return FailureKind.UNKNOWN_ERROR


def classify_status_code(status_code: Any) -> FailureKind:
    """Map an HTTP status code onto a failure kind."""
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return FailureKind.UNKNOWN_ERROR
    if code in _STATUS_KINDS:
        return _STATUS_KINDS[code]
    if 500 <= code < 600:
        return FailureKind.PROVIDER_UNAVAILABLE
    if 400 <= code < 500:
        return FailureKind.INVALID_REQUEST
    return FailureKind.UNKNOWN_ERROR


def classify_exception_type(exc: BaseException) -> Optional[FailureKind]:
    """Map an exception's class (and its bases) onto a failure kind."""
    for klass in type(exc).__mro__:
        kind = _EXCEPTION_KINDS.get(klass.__name__)
        if kind is not None:
            return kind
    return None


def classify_message(text: str) -> Optional[FailureKind]:
    """Map free-form error text onto a failure kind."""
    if not text:
        return None
    lowered = text.lower()
    for kind, patterns in _COMPILED_PATTERNS:
        for pattern in patterns:
            if pattern.search(lowered):
                return kind
    return None


def classify_failure(
    error: Any = None,
    *,
    status_code: Any = None,
    kind: Any = None,
) -> FailureKind:
    """Classify a failure into a :class:`FailureKind`.

    Precedence: an explicitly declared ``kind`` wins, then the HTTP status,
    then the exception type, then the message text, then ``UNKNOWN_ERROR``.
    The explicit ``kind`` comes first because a tool that knows what went
    wrong (a quota the provider named in its own words) must not be
    second-guessed by a status code it reused for another purpose.
    """
    if kind is not None:
        declared = resolve_failure_kind(kind)
        if declared is not FailureKind.UNKNOWN_ERROR:
            return declared

    if status_code is not None:
        by_status = classify_status_code(status_code)
        if by_status is not FailureKind.UNKNOWN_ERROR:
            return by_status

    if isinstance(error, BaseException):
        by_type = classify_exception_type(error)
        if by_type is not None:
            return by_type

    text = str(error) if error is not None else ""
    by_message = classify_message(text)
    if by_message is not None:
        return by_message

    return FailureKind.UNKNOWN_ERROR
