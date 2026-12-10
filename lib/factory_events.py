"""Factory wake events — the clock's output side (CARD-T08).

The factory is a *wake source* and nothing else: it turns "time passed" or
"a checkpoint changed" into one durable wake record. It never writes a
checkpoint, never calls a generation tool and never decides whether a stage
may advance — that judgement stays in the agent layer (PRD S1).

Storage contract (PRD §7.6 "全局定义"):

* file ``.state/factory/events.jsonl`` — repository state, deliberately NOT
  under ``projects/`` so the Backlot board never lists the clock as a
  production project;
* one JSON object per line carrying exactly the fields
  ``{id, ts, project_id, stage, checkpoint_ts, reason}``;
* append-only and concurrency safe — every writer takes a cross-process lock
  and appends with ``O_APPEND``, so two clocks ticking at the same time can
  neither lose a line nor interleave two lines into one.

The module imports nothing from ``lib.checkpoint`` and nothing from ``tools``:
that isolation is what makes "the clock never advances a stage" a code-level
property rather than a promise (see ``tests/contracts/test_factory_wake_events.py``).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.paths import FACTORY_STATE_DIR, PROJECTS_DIR
from lib.state_file_lock import state_file_lock

#: The only fields a wake event carries.
EVENT_FIELDS: tuple[str, ...] = (
    "id",
    "ts",
    "project_id",
    "stage",
    "checkpoint_ts",
    "reason",
)

EVENTS_FILENAME = "events.jsonl"
LOCK_FILENAME = "events.jsonl.lock"

#: Placeholder for "this wake is not bound to one project / stage" — a plain
#: clock tick rather than a checkpoint observation.
WILDCARD = "*"

REASON_INTERVAL = "interval"
REASON_CHECKPOINT_CHANGED = "checkpoint_changed"
REASON_MANUAL = "manual"

_EVENT_ID_RE = re.compile(r"^evt_(\d+)$")
_TAIL_BYTES = 64 * 1024


class FactoryPolicyError(RuntimeError):
    """Raised when the clock attempts an action the factory may never take."""


class FactoryLogCorruptError(RuntimeError):
    """The wake log exists but holds no parseable event.

    Silently restarting the event sequence at ``evt_000000001`` would make
    every new wake look older than the consumer offset, so the consumer would
    skip it and the pipeline would stall with no error. Refuse to write until
    the operator repairs or rotates the log.
    """


def write_checkpoint(*_args: Any, **_kwargs: Any) -> None:
    """Tripwire: the factory may never write a checkpoint.

    Waking the agent is the clock's whole job; advancing a stage belongs to
    the agent layer. This function exists so that any attempt to advance a
    stage from the clock fails loudly instead of quietly writing state.
    """
    raise FactoryPolicyError(
        "the factory clock may not write checkpoints; stage advancement "
        "belongs to the agent layer"
    )


@dataclass(frozen=True)
class FactoryEvent:
    """One wake record — the factory's only output."""

    id: str
    ts: str
    project_id: str
    stage: str
    checkpoint_ts: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {field: getattr(self, field) for field in EVENT_FIELDS}

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "FactoryEvent":
        missing = [field for field in EVENT_FIELDS if field not in payload]
        if missing:
            raise ValueError(
                f"wake event is missing field(s): {', '.join(missing)}"
            )
        return cls(**{field: str(payload[field]) for field in EVENT_FIELDS})

    @property
    def target(self) -> tuple[str, str]:
        """The (project_id, stage) pair this wake points at."""
        return (self.project_id, self.stage)

    @property
    def sequence(self) -> int:
        """Append-order sequence number encoded in the event id."""
        return event_sequence(self.id)


def event_sequence(event_id: str) -> int:
    """Numeric sequence of an event id (0 when the id is not ours)."""
    match = _EVENT_ID_RE.match(str(event_id))
    return int(match.group(1)) if match else 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def factory_state_dir(state_dir: Optional[Path] = None) -> Path:
    """Directory holding the wake log and the consumer offset."""
    return Path(state_dir) if state_dir is not None else FACTORY_STATE_DIR


def events_path(state_dir: Optional[Path] = None) -> Path:
    return factory_state_dir(state_dir) / EVENTS_FILENAME


def _read_lines(path: Path) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().splitlines()
    except OSError:
        return []


def _tail_lines(path: Path, limit: int = _TAIL_BYTES) -> list[str]:
    """Last lines of the log. The first line may be cut in half — ignore it."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            blob = handle.read()
    except OSError:
        return []
    lines = blob.decode("utf-8", errors="replace").splitlines()
    if size > limit and lines:
        lines = lines[1:]
    return lines


def _sequence_from_line(line: str) -> Optional[int]:
    line = line.strip()
    if not line:
        return None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    seq = event_sequence(payload.get("id", ""))
    return seq or None


def _last_sequence(path: Path) -> int:
    """Highest sequence number already present in the log (0 when empty)."""
    if not path.exists():
        return 0
    best = 0
    for line in _tail_lines(path):
        seq = _sequence_from_line(line)
        if seq is not None:
            best = max(best, seq)
    if best:
        return best
    raw_lines = [line for line in _read_lines(path) if line.strip()]
    for line in raw_lines:
        seq = _sequence_from_line(line)
        if seq is not None:
            best = max(best, seq)
    if raw_lines and not best:
        raise FactoryLogCorruptError(
            f"{path} has content but no parseable wake event; refusing to "
            f"reset the event sequence (repair or rotate the log first)"
        )
    return best


def _next_event_id(path: Path) -> str:
    return f"evt_{_last_sequence(path) + 1:09d}"


def append_event(
    project_id: str,
    stage: str,
    checkpoint_ts: str,
    reason: str,
    *,
    ts: Optional[str] = None,
    state_dir: Optional[Path] = None,
) -> FactoryEvent:
    """Append one wake event and return it.

    The append is serialized by a cross-process lock and flushed with
    ``fsync``: concurrent clocks never lose an event and never interleave two
    events into one line.
    """
    path = events_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with state_file_lock(path.with_name(LOCK_FILENAME)):
        event = FactoryEvent(
            id=_next_event_id(path),
            ts=ts or _now_iso(),
            project_id=project_id or WILDCARD,
            stage=stage or WILDCARD,
            checkpoint_ts=checkpoint_ts or "",
            reason=reason or REASON_MANUAL,
        )
        line = json.dumps(event.to_dict(), ensure_ascii=False) + "\n"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    return event


def read_events(state_dir: Optional[Path] = None) -> list[FactoryEvent]:
    """Every wake event in the log, oldest first.

    A malformed or half-written line is skipped: one torn line must not hide
    the events around it.
    """
    path = events_path(state_dir)
    if not path.exists():
        return []
    events: list[FactoryEvent] = []
    for line in _read_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            events.append(FactoryEvent.from_dict(json.loads(line)))
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
    return events


def latest_event_by_target(
    state_dir: Optional[Path] = None,
) -> dict[tuple[str, str], FactoryEvent]:
    """Map (project_id, stage) -> the most recent wake event for it."""
    latest: dict[tuple[str, str], FactoryEvent] = {}
    for event in read_events(state_dir):
        latest[event.target] = event
    return latest


def latest_checkpoint_ts_by_target(
    state_dir: Optional[Path] = None,
) -> dict[tuple[str, str], str]:
    """Map (project_id, stage) -> the checkpoint timestamp last woken about.

    The wake log doubles as the emitter's memory: comparing the checkpoint on
    disk against the last woken timestamp is what makes "checkpoint changed"
    detectable without a second state file.
    """
    return {
        target: event.checkpoint_ts
        for target, event in latest_event_by_target(state_dir).items()
    }


def scan_checkpoint_timestamps(
    projects_dir: Optional[Path] = None,
) -> dict[tuple[str, str], str]:
    """Map (project_id, stage) -> checkpoint timestamp for every checkpoint.

    Read-only: the clock observes checkpoints, it never writes them. The
    checkpoint's own ``timestamp`` field is authoritative; the file mtime is
    the fallback for a checkpoint that predates the field.
    """
    root = Path(projects_dir) if projects_dir is not None else PROJECTS_DIR
    found: dict[tuple[str, str], str] = {}
    if not root.is_dir():
        return found
    for project_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for path in sorted(project_dir.glob("checkpoint_*.json")):
            stage = path.stem[len("checkpoint_"):]
            timestamp = ""
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict):
                    timestamp = str(payload.get("timestamp") or "")
            except (OSError, json.JSONDecodeError):
                timestamp = ""
            if not timestamp:
                try:
                    timestamp = datetime.fromtimestamp(
                        path.stat().st_mtime, tz=timezone.utc
                    ).isoformat()
                except OSError:
                    continue
            found[(project_dir.name, stage)] = timestamp
    return found


def emit_wake(
    *,
    project_id: str = WILDCARD,
    stage: str = WILDCARD,
    checkpoint_ts: Optional[str] = None,
    reason: str = REASON_MANUAL,
    state_dir: Optional[Path] = None,
) -> FactoryEvent:
    """Emit one clock tick."""
    stamp = checkpoint_ts or _now_iso()
    return append_event(
        project_id or WILDCARD,
        stage or WILDCARD,
        stamp,
        reason,
        ts=stamp,
        state_dir=state_dir,
    )


def emit_checkpoint_wakes(
    *,
    projects_dir: Optional[Path] = None,
    state_dir: Optional[Path] = None,
) -> list[FactoryEvent]:
    """Emit one wake per checkpoint whose timestamp changed since the last wake."""
    observed = scan_checkpoint_timestamps(projects_dir)
    already_woken = latest_checkpoint_ts_by_target(state_dir)
    emitted: list[FactoryEvent] = []
    for (project_id, stage), checkpoint_ts in sorted(observed.items()):
        if already_woken.get((project_id, stage)) == checkpoint_ts:
            continue
        emitted.append(
            append_event(
                project_id,
                stage,
                checkpoint_ts,
                REASON_CHECKPOINT_CHANGED,
                state_dir=state_dir,
            )
        )
    return emitted
