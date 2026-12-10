"""Backlot event stream — append-only tool-event log per project.

Written by the BaseTool instrumentation layer (tools/base_tool.py) whenever a
tool executes against a project directory; consumed by the Backlot board's
watcher to power live activity and per-scene generating states.

Design rules:
- Observability must never break production: every public function swallows
  its own errors. A failed event write is silently dropped.
- Zero agent burden: project attribution is inferred from the tool's inputs
  (explicit ``project_dir`` or any path argument under ``projects/``).
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.paths import PROJECTS_DIR, REPO_ROOT  # single source of truth
from lib.state_file import QUICK_LOCK_TIMEOUT, append_jsonl

EVENTS_FILENAME = "events.jsonl"

#: Why a call failed. Deliberately coarse: the point is to separate
#: "retry is safe" from "retry may pay twice" from "the request was wrong".
#:
#: ``timeout`` and ``connection`` mean *no response was observed*. For a paid
#: generation call that is an **unknown** submission state, not a failure:
#: reconcile with the provider before resubmitting (see lib/generation_jobs).
FAILURE_KINDS = (
    "quota_exhausted",
    "auth",
    "rate_limited",
    "unknown_submission",
    "timeout",
    "connection",
    "local_error",
    "rejected",
    "not_found",
    "invalid_input",
    "no_provider",
    "provider_error",
    "unknown",
)

#: Failures where retrying the same request is safe without reconciling first.
#: Deliberately minimal: a ``provider_error`` or ``local_error`` may happen
#: *after* a paid submission (e.g. the provider succeeded and the download
#: failed), and retrying then pays twice. Only a rate limit is provably
#: pre-submission.
RETRY_SAFE_FAILURE_KINDS = frozenset({"rate_limited"})

_QUOTA_RE = re.compile(
    r"quota|insufficient[ _-]?(balance|credit|funds)|payment required|"
    r"\b402\b|余额不足|欠费|配额",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    r"unauthori[sz]ed|forbidden|invalid[ _-]?api[ _-]?key|incorrect api key|"
    r"authentication|\b401\b|\b403\b|鉴权失败|密钥无效",
    re.IGNORECASE,
)
_RATE_RE = re.compile(
    r"rate[ _-]?limit|too many requests|\b429\b|\brpm\b|\btpm\b|throttl|限流|频率限制",
    re.IGNORECASE,
)
_LOCAL_RE = re.compile(
    r"\[errno (13|28|30)\]|os error|permission denied|no space left|"
    r"read-only file system|disk full|no such file or directory|"
    r"只读文件系统|磁盘空间不足",
    re.IGNORECASE,
)
#: Text that makes "permission denied" or "not found" a *remote* condition,
#: not a local filesystem one.
_HTTP_CONTEXT_RE = re.compile(
    r"https?://|https?/\d|s3://|\bremote\b", re.IGNORECASE
)
_INVALID_RE = re.compile(
    r"\b400\b|\b422\b|validation error|invalid[ _-]?(parameter|argument|request|input)|"
    r"bad request|unprocessable|参数.*(错误|非法)",
    re.IGNORECASE,
)
# A missing required input is rejected *before* the provider is reached, so
# it is an invalid input, not an unknown submission: the call could not have
# cost anything. The pattern is anchored at the start of the message: tools
# report "prompt is required", while a provider sentence that merely mentions
# one ("download is required") must not be mistaken for a local rejection.
#: What follows "is required" separates a local validation failure from a
#: provider sentence: tools end the clause ("prompt is required",
#: "duration_seconds is required for cost estimation"), while provider prose
#: continues with a verb ("model is required to respond within 300s") and must
#: stay unknown — its billing state is not provable from the text.
_MISSING_CLAUSE_END_RE = r"(?=\s*(?:[.,;:)]|$|for\b|when\b|in\b|by\b))"
_MISSING_REQUIRED_RE = re.compile(
    r"^\s*[A-Za-z_][\w.]*(?:\s+or\s+[A-Za-z_][\w.]*)?\s+is\s+required\b"
    + _MISSING_CLAUSE_END_RE
    + r"|(?:^|\s)(?!error\b|status\b|code\b|warning\b)[A-Za-z_][\w.]*:\s*"
    r"[A-Za-z_][\w.]*(?:\s+or\s+[A-Za-z_][\w.]*)?\s+is\s+required\b"
    + _MISSING_CLAUSE_END_RE
    + r"|^\s*missing (?:required\s+)?(?:argument|parameter|field|input|value|prompt|model)\b",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"timeout|timed out|deadline exceeded|超时", re.IGNORECASE)
_CONNECTION_RE = re.compile(
    r"connection (reset|aborted|refused|closed)|econn(reset|refused)|"
    r"remote end closed|remoteprotocolerror|name resolution|dns|"
    r"连接.*(拒绝|重置|中断)",
    re.IGNORECASE,
)
_REJECTED_RE = re.compile(
    r"content[ _-]?policy|safety (filter|system)|moderation|blocked by|violat(e|ion)|"
    r"内容违规|敏感内容|拒绝生成",
    re.IGNORECASE,
)
_UNKNOWN_SUB_RE = re.compile(
    r"no task[ _-]?id|failed to return a task[ _-]?id|did not respond|"
    r"no response|without a response|submission status unknown|"
    r"未返回.{0,6}(任务|响应)|提交状态未知",
    re.IGNORECASE,
)
_GATEWAY_RE = re.compile(
    r"\b(?:http|status)\s*50[234]\b|\b50[234]\s+(?:gateway|service|bad ?gateway)\b|"
    r"gateway (timeout|error)|bad gateway|service unavailable",
    re.IGNORECASE,
)
_NOT_FOUND_RE = re.compile(r"\b404\b|not found", re.IGNORECASE)
_NO_PROVIDER_RE = re.compile(
    r"no [\w ]{0,24}provider|provider.{0,12}(not )?available|provider\s+not\s+found|"
    r"unknown provider|"
    r"无可用.{0,6}provider|没有可用.{0,6}provider",
    re.IGNORECASE,
)
_PROVIDER_RE = re.compile(
    r"server error|internal error|upstream error|上游服务",
    re.IGNORECASE,
)
#: A bare 5xx in the text is an HTTP status only when it is not a balance or
#: a count: "the account holds 500 credits" is not a 500 response.
_STATUS_TEXT_RE = re.compile(r"\b5\d\d\b")
_BALANCE_TEXT_RE = re.compile(
    r"\b\d{2,4}\s*(?:credits?|points?|balances?|tokens?)\b"
    r"|\b(?:credits?|points?|balances?|tokens?)\s*(?:is|are|:|=|of)?\s*\b\d{2,4}\b",
    re.IGNORECASE,
)


def _status_code(exc: Optional[BaseException]) -> Optional[int]:
    """HTTP status if the exception exposes one, else None.

    Only trusts ``status_code`` / ``response.status_code``; ``.code`` is
    accepted only for urllib's HTTPError, because many SDKs put a business
    code or errno there and a false 403 would flip an unknown submission into
    an "auth" failure.
    """
    if exc is None:
        return None
    try:
        value = getattr(exc, "status_code", None)
        if isinstance(value, int):
            return value
        response = getattr(exc, "response", None)
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            return value
        if isinstance(exc, urllib.error.HTTPError):
            value = getattr(exc, "code", None)
            if isinstance(value, int):
                return value
    # risk:swallowed-exception reason:"status extraction is best effort and a broken property must not mask the original error" owner:@kevinwanghd reviewed:2026-12-08
    except Exception:
        return None
    return None


def classify_failure(
    *,
    exc: Optional[BaseException] = None,
    message: Any = None,
) -> str:
    """Map an exception or error text to one of :data:`FAILURE_KINDS`.

    Contract: this function never raises and never touches the caller's
    exception. A status code wins over text, except that 502/503/504 mean the
    request may already have been accepted — gateway failures are an
    **unknown submission state**, not a retryable provider error.
    """
    try:
        status = _status_code(exc)
        if message is None:
            raw = str(exc) if exc is not None else ""
        else:
            raw = message if isinstance(message, str) else str(message)
        text = raw or ""

        if status is not None:
            if status == 402:
                return "quota_exhausted"
            if status in (401, 403):
                return "auth"
            if status == 429:
                # 429 is shared by rate limiting and exhausted quota. Quota
                # wins: backing off does not fix an empty balance.
                return "quota_exhausted" if _QUOTA_RE.search(text) else "rate_limited"
            if status == 404:
                return "not_found"
            if status in (400, 422):
                return "invalid_input"
            if 500 <= status <= 599:
                # 502/503/504 — and any 5xx whose text says gateway/timeout or
                # "no task id" — may mean the upstream already accepted the
                # request. Keep status and text paths on the same verdict.
                if (
                    status in (502, 503, 504)
                    or _GATEWAY_RE.search(text)
                    or _UNKNOWN_SUB_RE.search(text)
                ):
                    return "unknown_submission"
                return "provider_error"

        # Order matters. local file errors are not auth failures; a malformed
        # parameter that mentions "timeout" is not a timeout; a Chinese
        # "connection refused" is not content rejection; and a task id that
        # never came back is an unknown submission, not a provider error.
        # A local filesystem error must not be inferred from text that is
        # actually an HTTP/remote failure ("403 Permission denied").
        local_ok = not _HTTP_CONTEXT_RE.search(text)
        for kind, pattern in (
            ("quota_exhausted", _QUOTA_RE),
            ("auth", _AUTH_RE),
            ("rate_limited", _RATE_RE),
            ("local_error", _LOCAL_RE),
            ("invalid_input", _MISSING_REQUIRED_RE),
            ("invalid_input", _INVALID_RE),
            ("unknown_submission", _GATEWAY_RE),
            ("timeout", _TIMEOUT_RE),
            ("connection", _CONNECTION_RE),
            ("rejected", _REJECTED_RE),
            ("unknown_submission", _UNKNOWN_SUB_RE),
            ("no_provider", _NO_PROVIDER_RE),
            ("not_found", _NOT_FOUND_RE),
            ("provider_error", _PROVIDER_RE),
        ):
            if kind == "local_error" and not local_ok:
                continue
            if pattern.search(text):
                return kind
        if _STATUS_TEXT_RE.search(text) and not _BALANCE_TEXT_RE.search(text):
            return "provider_error"
        return "unknown"
    # risk:swallowed-exception reason:"classifier is observability-only; an unclassifiable error must degrade to unknown rather than break a paid call" owner:@kevinwanghd reviewed:2026-12-08
    except Exception:
        return "unknown"

# Thread-level serialization only. Cross-PROCESS appends are unsynchronized
# by design: single-line O_APPEND writes rarely tear, and read_events skips
# malformed lines, so a torn line degrades to one missing activity entry.
_write_lock = threading.Lock()

# Input keys checked (in order) when inferring the project a tool call
# belongs to. Explicit project keys win over path inference.
_EXPLICIT_PROJECT_KEYS = ("project_dir", "project_path")
_PATH_HINT_KEYS = (
    "output_path",
    "output_dir",
    "output_file",
    "input_path",
    "video_path",
    "audio_path",
    "image_path",
    "file_path",
)


def infer_project_dir(inputs: Any) -> Optional[Path]:
    """Best-effort: which project directory does this tool call belong to?

    Returns None when the call can't be attributed — the event is then
    simply not emitted (principle: never guess loudly, never fail).
    """
    if not isinstance(inputs, dict):
        return None
    try:
        # Only paths under the canonical projects root are attributable —
        # an explicit project_dir pointing elsewhere (HyperFrames workspace,
        # arbitrary user dir) must not receive an events.jsonl. Explicit
        # values are normalized to the project ROOT the same way hints are,
        # so project_dir="projects/x/renders/build" attributes to projects/x.
        projects_root = PROJECTS_DIR.resolve()
        for key in _EXPLICIT_PROJECT_KEYS + _PATH_HINT_KEYS:
            value = inputs.get(key)
            if not isinstance(value, (str, Path)) or not str(value):
                continue
            try:
                resolved = Path(value).resolve()
                rel = resolved.relative_to(projects_root)
            except (ValueError, OSError):
                continue
            if rel.parts:
                return PROJECTS_DIR / rel.parts[0]
    except Exception:
        return None
    return None


def emit_event(project_dir: Path | str, payload: dict[str, Any]) -> None:
    """Append one event to the project's events.jsonl. Never raises.

    Writes only into an EXISTING project directory — a typo'd path must not
    spawn a ghost project on the board.
    """
    try:
        project_dir = Path(project_dir)
        if not project_dir.is_dir():
            return
        entry = {"ts": datetime.now(timezone.utc).isoformat()}
        entry.update({k: v for k, v in payload.items() if v is not None})
        path = project_dir / EVENTS_FILENAME
        # CARD-T07: appends are serialized across processes by the state lock,
        # so two sessions can neither lose a line nor interleave two records.
        append_jsonl(path, entry, timeout=QUICK_LOCK_TIMEOUT, default=str)
    except Exception:
        pass


TASK_STATUSES = ("pending", "running", "blocked", "done", "failed")


def emit_task(
    project_dir: Path | str,
    task_id: str,
    title: str,
    stage: str,
    status: str,
    detail: Optional[str] = None,
) -> None:
    """Append one task-lifecycle event to the project's events.jsonl.

    A task is a unit of work the agent reports on (``generate sc3``,
    ``mix narration``). The board folds these events into a task list, so a
    run shows what it is doing rather than only which stage it is in.
    Never raises.
    """
    if status not in TASK_STATUSES:
        status = "pending"
    emit_event(
        project_dir,
        {
            "event": "task",
            "task_id": task_id,
            "title": title,
            "stage": stage,
            "status": status,
            "detail": detail,
        },
    )


def read_events(project_dir: Path | str, limit: Optional[int] = None) -> list[dict[str, Any]]:
    """Read events for a project (oldest first). Tolerates malformed lines."""
    path = Path(project_dir) / EVENTS_FILENAME
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    if limit is not None:
        return events[-limit:]
    return events
