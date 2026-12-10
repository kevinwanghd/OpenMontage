"""Brief queue — source, filter, priority for the daily brief intake (CARD-T15c).

PRD S5 demands the 14 briefs/day have a *written* source, filter and priority
rule, not a promise that "the factory will feed itself". This module is that
written rule. It is persistence plus mechanical validation only: it never picks
a stage, never advances a pipeline, never calls a tool and never writes a
checkpoint (PRD §7.6 "全局定义" — the queue is upstream of production, not part
of it). See ``tests/contracts/test_brief_queue.py`` for the import-isolation
check that makes that a code property.

Storage (repository state, deliberately **not** under ``projects/`` so the
Backlot board never lists the queue as a production project)::

    .state/brief/briefs.jsonl           append-only event log — the truth
    .state/brief/briefs.snapshot.json   rebuildable projection
    .state/brief/briefs.jsonl.lock      cross-process writer lock

Every mutation runs under the lock and appends event(s) before rewriting the
snapshot, so a crash between the two steps loses nothing: the next load sees a
snapshot behind the log and rebuilds. ``rebuild_snapshot()`` reproduces the
projection from the log alone.

The three filter rules, all decided from the log rather than from mutable
state, so they survive a restart and hold under concurrent writers:

* **Dedup** — a title/topic whose normalized SHA-256 matches a live
  (``queued``/``running``) brief is refused.
* **30-day published** — a title/topic matching a brief that reached ``done``
  inside the window (or an entry in an operator-supplied published ledger) is
  refused.
* **P0 daily cap** — a P0 brief over today's cap is still *queued*, never
  dropped; it simply is not handed out until the day rolls over.

A refusal is itself an append-only ``brief_rejected`` record: a rejection that
leaves no trace is a rejection nobody can audit later.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from lib.paths import REPO_ROOT
from lib.state_file_lock import state_file_lock

SCHEMA_VERSION = "1.0"

# --- vocabulary -------------------------------------------------------------

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_DROPPED = "dropped"

QUEUE_STATES: tuple[str, ...] = (STATE_QUEUED, STATE_RUNNING, STATE_DONE, STATE_DROPPED)
#: States that still occupy the queue: a live brief blocks a duplicate.
LIVE_STATES: frozenset[str] = frozenset({STATE_QUEUED, STATE_RUNNING})
#: States nothing may move out of.
TERMINAL_STATES: frozenset[str] = frozenset({STATE_DONE, STATE_DROPPED})

#: queued → running (claim) → done (delivered) / dropped; running → queued is
#: the explicit release of an abandoned claim. Terminal states are final — a
#: brief you want back gets re-added, so the drop/reject history stays intact.
TRANSITIONS: dict[str, set[str]] = {
    STATE_QUEUED: {STATE_RUNNING, STATE_DROPPED},
    STATE_RUNNING: {STATE_DONE, STATE_DROPPED, STATE_QUEUED},
    STATE_DONE: set(),
    STATE_DROPPED: set(),
}

PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2")
#: Lower number = handed out first.
PRIORITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}

EVENT_ADDED = "brief_added"
EVENT_STATE = "brief_state_changed"
EVENT_UPDATED = "brief_updated"
EVENT_REJECTED = "brief_rejected"
QUEUE_EVENTS: tuple[str, ...] = (EVENT_ADDED, EVENT_STATE, EVENT_UPDATED, EVENT_REJECTED)

REASON_DUPLICATE = "duplicate_brief"
REASON_RECENTLY_PUBLISHED = "recently_published"
REJECTION_REASONS: tuple[str, ...] = (REASON_DUPLICATE, REASON_RECENTLY_PUBLISHED)

# --- files and knobs --------------------------------------------------------

LOG_FILENAME = "briefs.jsonl"
SNAPSHOT_FILENAME = "briefs.snapshot.json"
LOCK_FILENAME = LOG_FILENAME + ".lock"

#: Env overrides, matching the ``OPENMONTAGE_*`` convention already in use.
STATE_DIR_ENV = "OPENMONTAGE_BRIEF_STATE_DIR"
P0_LIMIT_ENV = "OM_BRIEF_P0_DAILY_LIMIT"
PUBLISHED_LEDGER_ENV = "OM_BRIEF_PUBLISHED_LEDGER"

#: Starting default for how many P0 briefs may start per day. Not a PRD-frozen
#: number — the frozen throughput figure is 14 videos/day, and this cap only
#: limits how many of them may be flagged "run today first". Override with
#: ``OM_BRIEF_P0_DAILY_LIMIT`` (``off``/``none`` removes the ceiling).
DEFAULT_P0_DAILY_LIMIT = 4

#: How far back a published brief keeps blocking a duplicate (CARD-T15c).
PUBLISHED_WINDOW_DAYS = 30

_UNLIMITED = {"", "off", "none", "null", "unlimited"}


class BriefQueueError(ValueError):
    """Base class for every queue rejection."""


class IllegalTransitionError(BriefQueueError):
    """A state move the machine forbids (CARD-T15c: 非法迁移拒绝)."""

    def __init__(self, brief_id: str, current: str, target: str) -> None:
        self.brief_id = brief_id
        self.current = current
        self.target = target
        self.allowed = sorted(TRANSITIONS.get(current, set()))
        super().__init__(
            f"brief {brief_id!r} cannot go {current} → {target}; "
            f"allowed from {current!r}: {', '.join(self.allowed) or '(none — terminal)'}"
        )


class P0DailyCapError(BriefQueueError):
    """Today's P0 budget is spent; the brief stays queued, it is not dropped."""

    def __init__(self, brief_id: str, used: int, limit: int, day: str) -> None:
        self.brief_id = brief_id
        self.used = used
        self.limit = limit
        self.day = day
        super().__init__(
            f"brief {brief_id!r} is P0 and the daily P0 cap is spent "
            f"({used}/{limit} on {day}); it stays queued — raise "
            f"{P0_LIMIT_ENV} or wait for the day to roll over"
        )


class NoRunnableBriefError(BriefQueueError):
    """The queue handed out nothing, with the reason for every blocker."""

    def __init__(self, message: str, blocked: Optional[list[dict[str, Any]]] = None) -> None:
        self.blocked = blocked or []
        super().__init__(message)


class PublishedLedgerError(BriefQueueError):
    """The operator-supplied published history file is unusable."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _day(value: datetime) -> str:
    return value.astimezone(timezone.utc).date().isoformat()


def resolve_p0_daily_limit(raw: Any) -> Optional[int]:
    """Parse a cap setting into ``int`` or ``None`` (unlimited). Never guesses."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise BriefQueueError("P0 daily limit must be a number or 'off', got a boolean")
    if isinstance(raw, int):
        if raw < 0:
            raise BriefQueueError(f"P0 daily limit must be >= 0, got {raw}")
        return raw
    text = str(raw).strip().lower()
    if text in _UNLIMITED:
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise BriefQueueError(
            f"{P0_LIMIT_ENV} must be a whole number or one of {', '.join(sorted(_UNLIMITED - {''}))}, got {raw!r}"
        ) from exc
    if value < 0:
        raise BriefQueueError(f"{P0_LIMIT_ENV} must be >= 0, got {value}")
    return value


# --- hashing ----------------------------------------------------------------


_WHITESPACE = re.compile(r"\s+")


def normalize_text(value: Any) -> str:
    """Casefold, keep letters/digits (CJK included), collapse the rest.

    "Black Holes!" and "black holes" must collide, and so must the full-width
    and half-width forms of the same Chinese title — hence NFKC before the
    character filter.
    """
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    kept = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in text)
    return _WHITESPACE.sub(" ", kept).strip()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def title_hash(title: Any) -> str:
    return _sha(normalize_text(title))


def topic_hash(topic: Any) -> str:
    normalized = normalize_text(topic)
    return _sha(normalized) if normalized else ""


def dedup_key(topic: Any, title: Any) -> str:
    """The primary matching key: the topic when there is one, else the title."""
    return topic_hash(topic) or title_hash(title)


# --- paths and low-level IO --------------------------------------------------


def brief_state_dir(state_dir: Optional[Path | str] = None) -> Path:
    """Repository state directory for the brief queue (never ``projects/``)."""
    if state_dir is not None:
        return Path(state_dir)
    env = os.environ.get(STATE_DIR_ENV)
    if env:
        return Path(env)
    return REPO_ROOT / ".state" / "brief"


def log_path(state_dir: Optional[Path | str] = None) -> Path:
    return brief_state_dir(state_dir) / LOG_FILENAME


def snapshot_path(state_dir: Optional[Path | str] = None) -> Path:
    return brief_state_dir(state_dir) / SNAPSHOT_FILENAME


def _lock_path(directory: Path) -> Path:
    return directory / LOCK_FILENAME


def _read_lines(path: Path) -> list[str]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [line for line in raw.splitlines() if line.strip()]


def _append_lines(path: Path, lines: Iterable[str]) -> None:
    """One O_APPEND write per line, flushed — the lock keeps writers out."""
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _atomic_write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# --- published history -------------------------------------------------------


def _published_entry(raw: Mapping[str, Any]) -> tuple[str, str, Optional[datetime]]:
    title = str(raw.get("title") or "").strip()
    topic = str(raw.get("topic") or "").strip()
    if not title and not topic:
        raise PublishedLedgerError("published entry needs a title or a topic")
    stamp = _parse_iso(raw.get("published_at") or raw.get("date") or raw.get("published"))
    if stamp is None:
        raise PublishedLedgerError(
            f"published entry {title or topic!r} has no parseable published_at/date; "
            "an undated entry cannot be age-filtered"
        )
    return title, topic, stamp


def load_published_ledger(path: Optional[Path | str]) -> list[dict[str, Any]]:
    """Read an operator-supplied history of published briefs (JSONL or JSON list).

    This exists because the queue's own ``done`` events only remember briefs it
    managed; work published before the queue existed has to be importable, or
    the 30-day rule silently misses it.
    """
    if path is None:
        return []
    file = Path(path)
    if not file.is_file():
        raise PublishedLedgerError(f"published ledger not found: {file}")
    entries: list[dict[str, Any]] = []
    for line_no, line in enumerate(_read_lines(file), start=1):
        row = line.strip()
        if row.startswith("#"):
            continue
        try:
            parsed = json.loads(row)
        except json.JSONDecodeError as exc:
            raise PublishedLedgerError(f"{file}:{line_no}: invalid JSON ({exc.msg})") from exc
        if not isinstance(parsed, Mapping):
            raise PublishedLedgerError(f"{file}:{line_no}: expected an object")
        try:
            title, topic, stamp = _published_entry(parsed)
        except PublishedLedgerError as exc:
            raise PublishedLedgerError(f"{file}:{line_no}: {exc}") from exc
        entries.append({"title": title, "topic": topic, "published_at": _iso(stamp)})
    if not entries:
        # A JSON document wrapper is legal too: {"published": [...]}
        text = file.read_text(encoding="utf-8").strip()
        if text.startswith("{"):
            document = json.loads(text)
            values = document.get("published") or document.get("items") or []
            for raw in values:
                if isinstance(raw, Mapping):
                    title, topic, stamp = _published_entry(raw)
                    entries.append({"title": title, "topic": topic, "published_at": _iso(stamp)})
    return entries


# --- the queue ---------------------------------------------------------------


class BriefQueue:
    """The single writer of brief-queue state.

    Every public method takes the cross-process lock, folds the log into the
    current projection, decides, appends, and persists the snapshot. Nothing
    caches state between calls, so two processes can never write from a view of
    the queue that the other one already invalidated.
    """

    def __init__(
        self,
        state_dir: Optional[Path | str] = None,
        *,
        p0_daily_limit: Any = None,
        published_window_days: int = PUBLISHED_WINDOW_DAYS,
        published_ledger: Optional[Path | str] = None,
        clock: Optional[Callable[[], datetime]] = None,
        lock_timeout: float = 30.0,
    ) -> None:
        self.state_dir = brief_state_dir(state_dir)
        self._clock = clock or _utc_now
        self._lock_timeout = float(lock_timeout)
        self.published_window_days = int(published_window_days)
        if self.published_window_days < 0:
            raise BriefQueueError("published_window_days must be >= 0")
        ledger = published_ledger if published_ledger is not None else os.environ.get(PUBLISHED_LEDGER_ENV)
        self.published_ledger_path = Path(ledger) if ledger else None
        self._p0_limit_override = p0_daily_limit
        self._last_log_warning: Optional[str] = None

    # -- knobs resolved per call (an env edit takes effect without a restart) --

    @property
    def p0_daily_limit(self) -> Optional[int]:
        if self._p0_limit_override is not None:
            return resolve_p0_daily_limit(self._p0_limit_override)
        raw = os.environ.get(P0_LIMIT_ENV)
        return DEFAULT_P0_DAILY_LIMIT if raw is None else resolve_p0_daily_limit(raw)

    # -- public API ----------------------------------------------------------

    def add(
        self,
        title: Any = None,
        *,
        priority: str = "P2",
        topic: Any = None,
        summary: Any = None,
        tags: Optional[Iterable[Any]] = None,
        source: Optional[Mapping[str, Any]] = None,
        brief_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Queue one brief, or refuse it with an append-only rejection record.

        Returns ``{"accepted": True, "brief": item, "dedup": {...}, "p0": {...}}``.
        Raises :class:`BriefQueueError` on a duplicate or a recently published
        match — after the rejection has been written to the log.
        """
        moment = now or self._clock()
        fields = self._normalize_input(
            title, priority=priority, topic=topic, summary=summary, tags=tags, source=source
        )
        new_id = str(brief_id or "").strip() or f"b_{uuid.uuid4().hex[:12]}"
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
            key = dedup_key(fields["topic"], fields["title"])
            hits = self._match(key, fields, projection, moment)
            if hits:
                self._record_rejection(events, hits, fields, new_id, moment)
                self._persist_snapshot(events, projection_items=list(projection["items"].values()))
                raise hits[0]["error"]
            usage = self._p0_usage(events, projection, moment)
            item = {
                "brief_id": new_id,
                "title": fields["title"],
                "topic": fields["topic"],
                "summary": fields["summary"],
                "tags": fields["tags"],
                "priority": fields["priority"],                "state": STATE_QUEUED,
                "source": fields["source"],
                "dedup": {
                    "checked": True,
                    "duplicate": False,
                    "published_in_window": False,
                    "checked_against": len(projection["items"]),
                    "dedup_key": key,
                },
                "p0_deferred": bool(fields["priority"] == "P0" and usage["exhausted"]),
                "title_hash": title_hash(fields["title"]),
                "topic_hash": topic_hash(fields["topic"]),
                "dedup_key": key,
                "created_at": _iso(moment),
                "updated_at": _iso(moment),
                "started_at": None,
                "finished_at": None,
                "dropped_reason": None,
                "notes": [],
            }
            self._append(events, EVENT_ADDED, new_id, {"brief": item}, moment)
            self._persist_snapshot(events, projection_items=[item] + list(projection["items"].values()))
            p0 = {**usage, "deferred": bool(fields["priority"] == "P0" and usage["exhausted"])}
        return {
            "accepted": True,
            "brief": item,
            "dedup": item["dedup"],
            "p0": p0,
        }

    def add_candidate(self, candidate: Any, *, now: Optional[datetime] = None) -> dict[str, Any]:
        """Queue one :class:`lib.brief_sources.BriefCandidate`."""
        from lib.brief_sources import BriefCandidate

        if not isinstance(candidate, BriefCandidate):
            raise BriefQueueError("add_candidate needs a BriefCandidate")
        return self.add(
            candidate.title,
            priority=candidate.priority,
            topic=candidate.topic,
            summary=candidate.summary,
            tags=candidate.tags,
            source={"kind": candidate.source_kind, "ref": candidate.source_ref, "tags": list(candidate.tags)},
            now=now,
        )

    def list(
        self,
        *,
        state: Optional[str] = None,
        priority: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Briefs in queue order (priority, then arrival). Read-only.

        Default view is the backlog the operator cares about: ``queued`` plus
        ``running``. Pass a state name for one bucket, or ``"all"`` for the
        whole ledger including shipped and dropped briefs.
        """
        items = self.snapshot()["items"]
        if state is not None:
            if state == "all":
                pass
            else:
                self._require_state(state)
                items = [item for item in items if item["state"] == state]
        else:
            items = [item for item in items if item["state"] in LIVE_STATES]
        if priority is not None:
            self._require_priority(priority)
            items = [item for item in items if item["priority"] == priority]
        items = sorted(items, key=lambda item: (PRIORITY_RANK[item["priority"]], item["created_at"], item["brief_id"]))
        return items if limit is None else items[:limit]

    def get(self, brief_id: str) -> dict[str, Any]:
        items = self.snapshot()["items"]
        for item in items:
            if item["brief_id"] == brief_id:
                return item
        raise BriefQueueError(f"no brief with id {brief_id!r}")

    def next(
        self,
        *,
        peek: bool = False,
        allow_priorities: Optional[Iterable[str]] = None,
        owner: Optional[str] = None,
        now: Optional[datetime] = None,
        enforce_p0_cap: bool = False,
    ) -> dict[str, Any]:
        """Hand out one runnable brief, claiming it (``queued`` → ``running``).

        "Runnable" is the whole point of the seam with T09: the clock may ask
        for work, and this answers with a brief or with the exact reason there
        is none. It does not start a project, does not touch a checkpoint and
        does not call a tool — the consumer decides what to do with the claim.

        A P0 whose daily cap is spent is *skipped, not dropped*: it stays in the
        queue, is reported in ``blocked``, and the next day it is offered again.
        """
        moment = now or self._clock()
        allowed = None if allow_priorities is None else {self._require_priority(p) for p in allow_priorities}
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
            usage = self._p0_usage(events, projection, moment)
            candidates = [
                item for item in projection["items"].values()
                if item["state"] == STATE_QUEUED and (allowed is None or item["priority"] in allowed)
            ]
            candidates.sort(key=lambda item: (PRIORITY_RANK[item["priority"]], item["created_at"], item["brief_id"]))
            blocked: list[dict[str, Any]] = []
            chosen: Optional[dict[str, Any]] = None
            for item in candidates:
                if enforce_p0_cap and item["priority"] == "P0" and usage["exhausted"]:
                    blocked.append({
                        "brief_id": item["brief_id"],
                        "priority": "P0",
                        "reason": "p0_daily_cap",
                        "detail": f"{usage['used']}/{usage['limit']} P0 starts on {usage['day']}",
                    })
                    continue
                if chosen is None:
                    chosen = item
            if chosen is None:
                reason = "empty_queue" if not candidates else "all_blocked"
                raise NoRunnableBriefError(
                    "no runnable brief: " + (
                        "the queue is empty" if reason == "empty_queue"
                        else f"every queued brief is blocked ({len(blocked)} P0 over the daily cap of {usage['limit']})"
                    ),
                    blocked,
                )
            claimed_at = _iso(moment)
            claim = {
                "claimed": not peek,
                "brief_id": chosen["brief_id"],
                "at": claimed_at,
                "owner": owner,
                "from": STATE_QUEUED,
                "to": STATE_RUNNING,
            }
            if not peek:
                updated = {**chosen, "state": STATE_RUNNING, "updated_at": claimed_at, "started_at": claimed_at}
                if owner:
                    updated["owner"] = owner
                self._append(events, EVENT_STATE, chosen["brief_id"], {
                    "from": STATE_QUEUED, "to": STATE_RUNNING, "at": claimed_at, "owner": owner,
                }, moment)
                self._persist_snapshot(events, projection_items=self._with_item(projection, updated))
                chosen = updated
            return {
                "brief": chosen,
                "claim": claim,
                "blocked": blocked,
                "p0": usage,
            }

    def set_state(
        self,
        brief_id: str,
        target: str,
        *,
        reason: Optional[str] = None,
        owner: Optional[str] = None,
        now: Optional[datetime] = None,
        enforce_p0_cap: bool = False,
    ) -> dict[str, Any]:
        """Move one brief along the machine; refuse anything illegal."""
        moment = now or self._clock()
        self._require_state(target)
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
            item = self._require_item(projection, brief_id)
            current = item["state"]
            if target not in TRANSITIONS[current]:
                raise IllegalTransitionError(brief_id, current, target)
            if target == STATE_DROPPED and not (reason or "").strip():
                raise BriefQueueError(
                    f"dropping brief {brief_id!r} needs a reason — a drop without one is untraceable"
                )
            if target == STATE_RUNNING:
                self._p0_gate(events, item, moment, projection=projection, enforce=enforce_p0_cap)
            stamp = _iso(moment)
            updated = {**item, "state": target, "updated_at": stamp}
            if target == STATE_RUNNING:
                updated["started_at"] = stamp
                if owner:
                    updated["owner"] = owner
            elif target in TERMINAL_STATES:
                updated["finished_at"] = stamp
                if target == STATE_DROPPED:
                    updated["dropped_reason"] = reason.strip()
            elif target == STATE_QUEUED:
                # Released claim: the brief is waiting again, not "never started".
                updated["started_at"] = None
                updated["release_reason"] = (reason or "").strip() or "claim released"
                updated["owner"] = None
            payload = {
                "from": current, "to": target, "at": stamp, "reason": (reason or "").strip() or None,
                # Priority is stamped on the event so today's P0 usage stays
                # correct even if the brief is re-ranked later.
                "priority": updated.get("priority") or item.get("priority"),
            }
            if target == STATE_RUNNING and owner:
                payload["owner"] = owner
            self._append(events, EVENT_STATE, brief_id, payload, moment)
            self._persist_snapshot(events, projection_items=self._with_item(projection, updated))
            return updated

    def set_priority(
        self,
        brief_id: str,
        priority: str,
        *,
        reason: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Re-rank a live brief. Terminal briefs keep the priority they shipped with."""
        moment = now or self._clock()
        self._require_priority(priority)
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
            item = self._require_item(projection, brief_id)
            if item["state"] in TERMINAL_STATES:
                raise IllegalTransitionError(brief_id, item["state"], f"priority:{priority}")
            before = item["priority"]
            if before == priority:
                return item
            updated = {**item, "priority": priority, "updated_at": _iso(moment)}
            self._append(events, EVENT_UPDATED, brief_id, {
                "fields": {"priority": priority}, "from_priority": before,
                "reason": (reason or "").strip() or None,
            }, moment)
            self._persist_snapshot(events, projection_items=self._with_item(projection, updated))
            return updated

    def note(self, brief_id: str, text: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
        """Append an operator note to a brief (notes are additive, never edited)."""
        moment = now or self._clock()
        if not str(text or "").strip():
            raise BriefQueueError("a note needs content")
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
            item = self._require_item(projection, brief_id)
            entry = {"at": _iso(moment), "text": str(text).strip()}
            updated = {**item, "notes": list(item.get("notes") or []) + [entry], "updated_at": entry["at"]}
            self._append(events, EVENT_UPDATED, brief_id, {"note": entry}, moment)
            self._persist_snapshot(events, projection_items=self._with_item(projection, updated))
            return updated

    def status(self, *, now: Optional[datetime] = None) -> dict[str, Any]:
        """Queue visibility: backlog, empty queue, today's P0 usage, rejections."""
        moment = now or self._clock()
        today = _day(moment)
        with self._locked():
            events = self._read_events()
            projection = self._project(events)
        items = list(projection["items"].values())
        usage = self._p0_usage(events, projection, moment)
        by_priority = {
            priority: {
                state: sum(1 for item in items if item["priority"] == priority and item["state"] == state)
                for state in QUEUE_STATES
            }
            for priority in PRIORITIES
        }
        queued = [item for item in items if item["state"] == STATE_QUEUED]
        runnable = [item for item in queued if not (item["priority"] == "P0" and usage["exhausted"])]
        rejections = projection["rejections"]
        by_reason: dict[str, int] = {}
        for record in rejections:
            by_reason[record["reason"]] = by_reason.get(record["reason"], 0) + 1
        published_in_window = self._done_within_window(items, moment)
        try:
            ledger_entries = self._ledger_entries()
            ledger_error = None
        except PublishedLedgerError as exc:
            # Status must stay readable when the operator's history file is broken —
            # it reports the breakage instead of hiding it or dying on it.
            ledger_entries, ledger_error = [], str(exc)
        return {
            "generated_at": _iso(moment),
            "day": today,
            "state_dir": str(self.state_dir),
            "queue": {
                "empty": not queued,
                "backlog": len(queued),
                "running": sum(1 for item in items if item["state"] == STATE_RUNNING),
                "runnable_now": len(runnable),
                "oldest_queued_at": min((item["created_at"] for item in queued), default=None),
            },
            "by_priority": by_priority,
            "p0_today": usage,
            "done": {
                "today": sum(1 for item in items if item["state"] == STATE_DONE and _day_of(item["finished_at"]) == today),
                "in_window": len(published_in_window),
                "total": sum(1 for item in items if item["state"] == STATE_DONE),
                "window_days": self.published_window_days,
            },
            "dropped_total": sum(1 for item in items if item["state"] == STATE_DROPPED),
            "rejections": {"total": len(rejections), "by_reason": by_reason,
                           "today": sum(1 for r in rejections if _day_of(r["at"]) == today)},
            "log": {
                "events": len(events),
                "last_seq": events[-1]["seq"] if events else 0,
                "snapshot_seq": projection["source_seq"],
                "snapshot_matches_log": projection["source_seq"] == (events[-1]["seq"] if events else 0),
                "warning": self._last_log_warning,
            },
            "sources": {"configured_kinds": _configured_kinds()},
            "published_ledger": {
                "path": str(self.published_ledger_path) if self.published_ledger_path else None,
                "entries": len(ledger_entries),
                "error": ledger_error,
            },
        }

    def snapshot(self, *, rebuild: bool = False) -> dict[str, Any]:
        """Current projection: ``{"items": [...], "rejections": [...], ...}``.

        With ``rebuild=True`` the log is folded again even when the on-disk
        snapshot looks current — that is the recovery path after a crash
        between the append and the snapshot write.
        """
        with self._locked():
            events = self._read_events()
            if not rebuild:
                stored = self._read_snapshot(events)
                if stored is not None:
                    return stored
            projection = self._project(events)
            self._write_snapshot(projection)
            return self._projection_document(projection)

    def rebuild_snapshot(self, *, now: Optional[datetime] = None) -> dict[str, Any]:
        """Recreate the snapshot from the append-only log alone."""
        document = self.snapshot(rebuild=True)
        return {
            "rebuilt_from_events": document["event_count"],
            "last_seq": document["last_seq"],
            "items": len(document["items"]),
            "rejections": len(document["rejections"]),
            "snapshot_path": str(snapshot_path(self.state_dir)),
            "rebuilt_at": _iso(now or self._clock()),
        }

    def history(self, brief_id: Optional[str] = None) -> list[dict[str, Any]]:
        """The append-only trail, optionally for one brief."""
        with self._locked():
            events = self._read_events()
        return [event for event in events if brief_id is None or event.get("brief_id") == brief_id]

    def events(self) -> list[dict[str, Any]]:
        return self.history()

    # -- internals: locking and projection ----------------------------------

    def _locked(self):
        return state_file_lock(_lock_path(self.state_dir), timeout=self._lock_timeout)

    def _read_events(self) -> list[dict[str, Any]]:
        """Parse the log. A torn final line is tolerated; anything earlier is not."""
        self._last_log_warning = None
        path = log_path(self.state_dir)
        lines = _read_lines(path)
        events: list[dict[str, Any]] = []
        for index, line in enumerate(lines):
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                if index == len(lines) - 1:
                    # Killed mid-write. The record simply never happened, so the
                    # next call re-derives the same seq — safe to ignore, but say so.
                    self._last_log_warning = f"ignored truncated last event line: {exc.msg}"
                    continue
                raise BriefQueueError(f"{path}: line {index + 1} is not valid JSON ({exc.msg})") from exc
            if not isinstance(parsed, dict) or "seq" not in parsed or "event" not in parsed:
                if index == len(lines) - 1:
                    self._last_log_warning = "ignored malformed last event line"
                    continue
                raise BriefQueueError(f"{path}: line {index + 1} is not a queue event")
            events.append(parsed)
        return events

    def _project(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        """Fold the log into items + rejections. Pure; the only reader of state."""
        items: dict[str, dict[str, Any]] = {}
        rejections: list[dict[str, Any]] = []
        for event in events:
            kind = event["event"]
            data = event.get("data") or {}
            brief_id = event.get("brief_id")
            if kind == EVENT_ADDED:
                item = dict(data.get("brief") or {})
                if item:
                    item["seq"] = event["seq"]
                    items[item.get("brief_id", brief_id or "?")] = item
            elif kind == EVENT_STATE and brief_id in items:
                item = items[brief_id]
                target = data.get("to")
                if target in QUEUE_STATES:
                    item["state"] = target
                    item["updated_at"] = data.get("at") or event.get("ts")
                    if target == STATE_RUNNING:
                        item["started_at"] = data.get("at") or event.get("ts")
                        if data.get("owner"):
                            item["owner"] = data["owner"]
                    elif target == STATE_QUEUED:
                        item["started_at"] = None
                        item["owner"] = None
                    elif target in TERMINAL_STATES:
                        item["finished_at"] = data.get("at") or event.get("ts")
                        if target == STATE_DROPPED:
                            item["dropped_reason"] = data.get("reason")
            elif kind == EVENT_UPDATED and brief_id in items:
                item = items[brief_id]
                for key, value in (data.get("fields") or {}).items():
                    if key in ("priority", "summary", "topic", "title", "tags"):
                        item[key] = value
                if data.get("note"):
                    item["notes"] = list(item.get("notes") or []) + [data["note"]]
                item["updated_at"] = event.get("ts")
            elif kind == EVENT_REJECTED:
                rejections.append({**data, "seq": event["seq"], "at": event.get("ts")})
        return {
            "items": items,
            "rejections": rejections,
            "source_seq": events[-1]["seq"] if events else 0,
            "event_count": len(events),
        }

    def _with_item(self, projection: dict[str, Any], item: dict[str, Any]) -> list[dict[str, Any]]:
        items = {key: dict(value) for key, value in projection["items"].items()}
        items[item["brief_id"]] = item
        return list(items.values())

    def _projection_document(self, projection: dict[str, Any]) -> dict[str, Any]:
        items = sorted(
            projection["items"].values(),
            key=lambda item: (PRIORITY_RANK.get(item.get("priority", "P2"), 9), item.get("created_at", "")),
        )
        return {
            "version": SCHEMA_VERSION,
            "last_seq": projection["source_seq"],
            "event_count": projection["event_count"],
            "updated_at": _iso(self._clock()),
            "items": [self._public_item(item) for item in items],
            "rejections": projection["rejections"],
        }

    @staticmethod
    def _public_item(item: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in item.items()}

    def _read_snapshot(self, events: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        path = snapshot_path(self.state_dir)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(document, dict) or document.get("version") != SCHEMA_VERSION:
            return None
        last = events[-1]["seq"] if events else 0
        if document.get("last_seq") != last:
            return None
        if not isinstance(document.get("items"), list):
            return None
        return document

    def _write_snapshot(self, projection: dict[str, Any]) -> None:
        document = self._projection_document(projection)
        _atomic_write(snapshot_path(self.state_dir), json.dumps(document, ensure_ascii=False, indent=2))

    def _persist_snapshot(self, events: list[dict[str, Any]], *, projection_items: list[dict[str, Any]]) -> None:
        """Snapshot the queue right after the log append (caller holds the lock)."""
        items = {item["brief_id"]: item for item in projection_items}
        rejections = [
            {**(event.get("data") or {}), "seq": event["seq"], "at": event.get("ts")}
            for event in events
            if event["event"] == EVENT_REJECTED
        ]
        self._write_snapshot({
            "items": items,
            "rejections": rejections,
            "source_seq": events[-1]["seq"] if events else 0,
            "event_count": len(events),
        })

    def _append(self, events: list[dict[str, Any]], kind: str, brief_id: Optional[str], data: Mapping[str, Any], moment: datetime) -> dict[str, Any]:
        event = {
            "seq": (events[-1]["seq"] if events else 0) + 1,
            "ts": _iso(moment),
            "event": kind,
            "brief_id": brief_id,
            "data": dict(data),
        }
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _append_lines(log_path(self.state_dir), [json.dumps(event, ensure_ascii=False, separators=(",", ":"))])
        events.append(event)
        return event

    # -- internals: filters --------------------------------------------------

    def _normalize_input(
        self,
        title: Any,
        *,
        priority: str,
        topic: Any,
        summary: Any,
        tags: Optional[Iterable[Any]],
        source: Optional[Mapping[str, Any]],
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        if not clean_title:
            raise BriefQueueError("a brief needs a title")
        if not normalize_text(clean_title):
            raise BriefQueueError(f"brief title {clean_title!r} has no letters or digits to dedup on")
        priority = self._require_priority(priority)
        tag_list = list(dict.fromkeys(str(tag).strip() for tag in (tags or ()) if str(tag).strip()))
        source = dict(source or {})
        kind = str(source.get("kind") or "manual").strip() or "manual"
        if kind == "hot_topic":
            # The seam is reserved, not live: accepting an item that claims a
            # hot-topic origin without a registered feed would fake provenance.
            if kind not in _configured_kinds():
                raise BriefQueueError(
                    "no hot-topic source is registered; record the brief as source 'manual' "
                    "(with the trend as its ref) until a HotTopicSource is wired up"
                )
        return {
            "title": clean_title,
            "topic": str(topic or "").strip(),
            "summary": str(summary or "").strip(),
            "tags": tag_list,
            "priority": priority,
            "source": {
                "kind": kind,
                "ref": str(source.get("ref") or "").strip(),
                "recorded_at": str(source.get("recorded_at") or "").strip(),
            },
        }

    def _match(
        self,
        key: str,
        fields: Mapping[str, Any],
        projection: dict[str, Any],
        moment: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Duplicates first, then the published window — both are refusals."""
        now = moment or self._clock()
        title_key = title_hash(fields["title"])
        topic_key = topic_hash(fields["topic"])
        keys = {key, title_key, topic_key} - {""}
        hits: list[dict[str, Any]] = []
        for item in projection["items"].values():
            matched = self._matched_field(item, keys)
            if item["state"] in LIVE_STATES and matched:
                hits.append({
                    "reason": REASON_DUPLICATE,
                    "matched_brief_id": item["brief_id"],
                    "matched_state": item["state"],
                    "matched_title": item["title"],
                    "matched_on": matched,
                    "error": BriefQueueError(
                        f"brief {item['brief_id']} already holds this {matched} "
                        f"({item['state']}, title {item['title']!r}); not queued twice"
                    ),
                })
        for item in self._done_within_window(list(projection["items"].values()), now):
            matched = self._matched_field(item, keys)
            if matched:
                age = self._age_days(item["finished_at"])
                hits.append({
                    "reason": REASON_RECENTLY_PUBLISHED,
                    "matched_brief_id": item["brief_id"],
                    "matched_state": STATE_DONE,
                    "matched_title": item["title"],
                    "matched_on": matched,
                    "published_at": item["finished_at"],
                    "age_days": age,
                    "error": BriefQueueError(
                        f"duplicate of brief {item['brief_id']}, published {age} day(s) ago "
                        f"(window is {self.published_window_days}); refused"
                    ),
                })
        for entry in self._ledger_in_window(now):
            matched = self._matched_field({"title": entry["title"], "topic": entry["topic"],
                                           "title_hash": title_hash(entry["title"]),
                                           "topic_hash": topic_hash(entry["topic"])}, keys)
            if matched:
                hits.append({
                    "reason": REASON_RECENTLY_PUBLISHED,
                    "matched_brief_id": None,
                    "matched_state": "published_ledger",
                    "matched_title": entry["title"],
                    "matched_on": matched,
                    "published_at": entry["published_at"],
                    "age_days": self._age_days(entry["published_at"]),                    "error": BriefQueueError(
                        f"matches a published item from {self.published_ledger_path.name} "
                        f"({entry['title']!r}, {self._age_days(entry['published_at'])} day(s) ago); refused"
                    ),
                })
        return hits

    @staticmethod
    def _matched_field(item: Mapping[str, Any], keys: set[str]) -> Optional[str]:
        if not keys:
            return None
        if item.get("topic_hash") and item["topic_hash"] in keys:
            return "topic"
        if item.get("title_hash") and item["title_hash"] in keys:
            return "title"
        # Legacy/external records may only carry text.
        if normalize_text(item.get("title", "")) and title_hash(item.get("title", "")) in keys:
            return "title"
        if normalize_text(item.get("topic", "")) and topic_hash(item.get("topic", "")) in keys:
            return "topic"
        return None

    def _done_within_window(self, items: list[dict[str, Any]], moment: datetime) -> list[dict[str, Any]]:
        if self.published_window_days == 0:
            return []
        cutoff = moment - timedelta(days=self.published_window_days)
        out = []
        for item in items:
            if item.get("state") != STATE_DONE:
                continue
            stamp = _parse_iso(item.get("finished_at"))
            if stamp and stamp >= cutoff:
                out.append(item)
        return out

    def _age_days(self, iso: Optional[str]) -> Optional[int]:
        stamp = _parse_iso(iso)
        if stamp is None:
            return None
        return max(0, (self._clock() - stamp).days)

    def _ledger_entries(self) -> list[dict[str, Any]]:
        return load_published_ledger(self.published_ledger_path)

    def _ledger_in_window(self, moment: Optional[datetime] = None) -> list[dict[str, Any]]:
        entries = self._ledger_entries()
        if self.published_window_days == 0 or not entries:
            return []
        cutoff = (moment or self._clock()) - timedelta(days=self.published_window_days)
        return [entry for entry in entries if (_parse_iso(entry["published_at"]) or cutoff + timedelta(days=1)) >= cutoff]

    # -- internals: priority and P0 budget ----------------------------------

    def _p0_usage(self, events: Optional[list[dict[str, Any]]], projection: Optional[dict[str, Any]], moment: datetime) -> dict[str, Any]:
        limit = self.p0_daily_limit
        day = _day(moment)
        used = 0
        if events is not None:
            for event in events:
                if event["event"] != EVENT_STATE:
                    continue
                data = event.get("data") or {}
                if data.get("to") != STATE_RUNNING:
                    continue
                if _day_of(event.get("ts")) != day:
                    continue
                brief_id = event.get("brief_id")
                item = projection["items"].get(brief_id) if projection else None
                priority = (item or {}).get("priority") or data.get("priority") or ""
                if priority == "P0":
                    used += 1
        exhausted = limit is not None and used >= limit
        return {
            "day": day,
            "limit": limit,
            "used": used,
            "remaining": None if limit is None else max(0, limit - used),
            "exhausted": exhausted,
        }

    def _p0_gate(self, events: Optional[list[dict[str, Any]]], item: Optional[dict[str, Any]], moment: datetime, *, projection: Optional[dict[str, Any]] = None, enforce: bool = False) -> dict[str, Any]:
        usage = self._p0_usage(events, projection, moment)
        priority = (item or {}).get("priority")
        deferred = bool(priority == "P0" and usage["exhausted"])
        if enforce and deferred:
            raise P0DailyCapError(item["brief_id"], usage["used"], usage["limit"] or 0, usage["day"])
        return {**usage, "deferred": deferred}

    def _require_priority(self, priority: Any) -> str:
        value = str(priority or "").strip().upper()
        if value not in PRIORITY_RANK:
            raise BriefQueueError(f"priority must be one of {', '.join(PRIORITIES)}, got {priority!r}")
        return value

    def _require_state(self, state: Any) -> str:
        value = str(state or "").strip().lower()
        if value not in QUEUE_STATES:
            raise BriefQueueError(f"state must be one of {', '.join(QUEUE_STATES)}, got {state!r}")
        return value

    @staticmethod
    def _require_item(projection: dict[str, Any], brief_id: str) -> dict[str, Any]:
        item = projection["items"].get(brief_id)
        if item is None:
            raise BriefQueueError(f"no brief with id {brief_id!r}")
        return item

    def _record_rejection(self, events: list[dict[str, Any]], hits: list[dict[str, Any]], fields: Mapping[str, Any], brief_id: str, moment: datetime) -> None:
        """Write the refusal before raising — the operator must be able to audit it."""
        first = hits[0]
        data = {
            "reason": first["reason"],
            "title": fields["title"],
            "topic": fields["topic"],
            "priority": fields["priority"],
            "source": fields["source"],
            "candidate_brief_id": brief_id,
            "dedup_key": dedup_key(fields["topic"], fields["title"]),
            "matched": {k: v for k, v in first.items() if k != "error"},
            "matches": [{k: v for k, v in hit.items() if k != "error"} for hit in hits],
        }
        self._append(events, EVENT_REJECTED, None, data, moment)


def _day_of(iso: Any) -> Optional[str]:
    stamp = _parse_iso(iso)
    return _day(stamp) if stamp else None


def _configured_kinds() -> list[str]:
    from lib.brief_sources import configured_kinds

    return configured_kinds()
