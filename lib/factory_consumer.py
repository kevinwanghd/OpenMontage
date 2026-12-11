"""Factory wake consumer — the clock's input side (CARD-T09).

The consumer turns wake records into deliveries and decides nothing: it does
not pick a stage, does not advance a pipeline and does not call a generation
tool. It only guarantees the delivery contract:

* **At most once per key.** The idempotency key
  ``sha256(project_id + ":" + stage + ":" + checkpoint_ts)`` is written to the
  consumer offset *before* the wake is handed over, so a repeated delivery
  can never authorise a second stage advance — not even across a restart.
* **Resumable.** The offset ``.state/factory/consumer_offset.json`` stores
  ``last_event_id`` plus the 1000 most recent idempotency keys; on startup
  the consumer replays from ``last_event_id``.
* **Recoverable.** The wake log is the transport, not a queue: an event that
  was emitted while the consumer was down is picked up from
  ``events.jsonl`` on the next pass.

Known trade-off: the offset is persisted *before* the handler runs, so a
process killed between those two steps loses that one wake (the key is
already consumed). The opposite order would risk a second stage advance,
which the contract forbids.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from lib.factory_events import (
    FactoryEvent,
    event_sequence,
    factory_state_dir,
    read_events,
)
from lib.state_file_lock import state_file_lock

#: How many idempotency keys the offset remembers.
PROCESSED_KEY_LIMIT = 1000

OFFSET_FILENAME = "consumer_offset.json"
LOCK_FILENAME = "consumer_offset.json.lock"


def idempotency_key(project_id: str, stage: str, checkpoint_ts: str) -> str:
    """``sha256(project_id + ":" + stage + ":" + checkpoint_ts)``.

    The canonical consumption key from the PRD "全局定义": the same project,
    stage and checkpoint timestamp always produce the same key, no matter
    how often the wake is delivered.
    """
    raw = f"{project_id}:{stage}:{checkpoint_ts}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def offset_path(state_dir: Optional[Path] = None) -> Path:
    return factory_state_dir(state_dir) / OFFSET_FILENAME


class ConsumerOffset:
    """The consumer's memory: where it stopped and what it already consumed."""

    def __init__(
        self,
        last_event_id: Optional[str] = None,
        processed_keys: Optional[list[str]] = None,
        updated_at: Optional[str] = None,
    ) -> None:
        self.last_event_id = last_event_id
        # Newest first — the window keeps the most recent PROCESSED_KEY_LIMIT keys.
        self.processed_keys: list[str] = list(processed_keys or [])
        self.updated_at = updated_at
        self._key_set = set(self.processed_keys)

    # -- serialisation -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_event_id": self.last_event_id,
            "processed_keys": list(self.processed_keys),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ConsumerOffset":
        if not isinstance(payload, dict):
            return cls()
        keys = payload.get("processed_keys") or []
        if not isinstance(keys, list):
            keys = []
        last_event_id = payload.get("last_event_id")
        return cls(
            last_event_id=str(last_event_id) if last_event_id else None,
            processed_keys=[str(key) for key in keys][:PROCESSED_KEY_LIMIT],
            updated_at=payload.get("updated_at"),
        )

    # -- queries -----------------------------------------------------------

    def has_key(self, key: str) -> bool:
        """True when this wake was already consumed."""
        return key in self._key_set

    def consumed_up_to(self, event_id: str) -> bool:
        """True when ``event_id`` sits at or before the resume point."""
        if not self.last_event_id:
            return False
        current = event_sequence(self.last_event_id)
        candidate = event_sequence(event_id)
        if not current or not candidate:
            return False
        return candidate <= current

    # -- mutation ----------------------------------------------------------

    def record(self, event_id: str, key: str) -> None:
        """Remember one consumed wake and advance the resume point."""
        if key in self._key_set:
            self.processed_keys.remove(key)
        self.processed_keys.insert(0, key)
        del self.processed_keys[PROCESSED_KEY_LIMIT:]
        self._key_set = set(self.processed_keys)
        if self.last_event_id is None or self._is_newer(event_id, self.last_event_id):
            self.last_event_id = event_id

    @staticmethod
    def _is_newer(candidate: str, current: str) -> bool:
        candidate_seq = event_sequence(candidate)
        current_seq = event_sequence(current)
        if not current_seq:
            return True
        if not candidate_seq:
            return False
        return candidate_seq > current_seq


def load_offset(state_dir: Optional[Path] = None) -> ConsumerOffset:
    """Read the offset; a missing or unreadable file means "nothing consumed"."""
    path = offset_path(state_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ConsumerOffset()
    return ConsumerOffset.from_dict(payload)


def _write_offset(offset: ConsumerOffset, state_dir: Optional[Path]) -> Path:
    """Write the offset atomically. The caller holds the offset lock."""
    path = offset_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    offset.updated_at = datetime.now(timezone.utc).isoformat()
    payload = json.dumps(offset.to_dict(), ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return path


def save_offset(offset: ConsumerOffset, state_dir: Optional[Path] = None) -> Path:
    """Persist the offset atomically (temp file + ``os.replace``) under a lock."""
    with state_file_lock(offset_path(state_dir).with_name(LOCK_FILENAME)):
        return _write_offset(offset, state_dir)


def consume_events(
    *,
    state_dir: Optional[Path] = None,
    handler: Optional[Callable[[FactoryEvent, str], None]] = None,
    max_events: Optional[int] = None,
) -> dict[str, Any]:
    """Deliver every wake that was not consumed yet.

    The critical section (read offset -> decide -> record -> persist) runs
    under the offset lock, so two consumers running at the same time can never
    both claim the same wake. The offset is written *before* the handler runs:
    a wake is delivered at most once even if the process dies mid-delivery.
    Returns a summary with the delivered wakes, the duplicate wakes and the
    number of wakes skipped because they sit before the resume point.
    """
    # A consumer is a daemon, never a human: mark the process so the
    # human-approval guard (T15b, OM_FACTORY_CONTEXT) is live for this run
    # and for every subprocess it starts. The CLI does the same at its own
    # entry; doing it here covers daemons that call the library directly.
    from lib.batch_approval import FACTORY_CONTEXT_ENV

    os.environ[FACTORY_CONTEXT_ENV] = "1"
    state_dir = factory_state_dir(state_dir)
    delivered: list[dict[str, str]] = []
    duplicates = 0
    skipped = 0
    with state_file_lock(offset_path(state_dir).with_name(LOCK_FILENAME)):
        offset = load_offset(state_dir)
        pending: list[tuple[FactoryEvent, str]] = []
        # The offset keeps only the most recent 1000 keys, but the event log
        # itself is the durable record: a key repeated anywhere earlier in the
        # log is a duplicate even after it fell out of that window.
        seen_keys: set[str] = set()
        for event in read_events(state_dir):
            key = idempotency_key(
                event.project_id, event.stage, event.checkpoint_ts
            )
            if key in seen_keys:
                duplicates += 1
                if not offset.consumed_up_to(event.id):
                    offset.record(event.id, key)
                continue
            seen_keys.add(key)
            if offset.consumed_up_to(event.id):
                skipped += 1
                continue
            if offset.has_key(key):
                # The same project/stage/checkpoint state arrived twice: the
                # event is consumed, but it never authorises a second advance.
                duplicates += 1
                offset.record(event.id, key)
                continue
            offset.record(event.id, key)
            pending.append((event, key))
            if max_events is not None and len(pending) >= max_events:
                break
        _write_offset(offset, state_dir)
    for event, key in pending:
        delivered.append({**event.to_dict(), "idempotency_key": key})
        if handler is not None:
            handler(event, key)
    return {
        "delivered": delivered,
        "delivered_count": len(delivered),
        "duplicates": duplicates,
        "skipped": skipped,
        "last_event_id": offset.last_event_id,
        "processed_keys": len(offset.processed_keys),
    }
