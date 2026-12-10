"""One-time selection, then freeze (CARD-T14).

Baseline runs re-decided voice and style per scene and per episode: every
re-decision is a depth-0 call (selector listing, provider probing) and a
consistency risk that costs a regeneration when it flips. The lock file makes
the decision *once* per project — and, for series work, once per series root —
and every later scene/episode resolves against it instead of re-choosing.

Storage: ``projects/<project_id>/selection_lock.json``

    {"version": "1.0", "locks": {"voice_selection": {...},
                                  "style_selection": {...}}}

Series lineage is followed through ``project.json`` ``derived_from`` (the same
relation the acceptance ledger dedupes on), so an episode inherits the series
decision automatically and can override it locally when the episode genuinely
diverges (the override is kept in ``revisions`` for the audit trail).

This module is a mechanism, not a policy: nothing here decides *which* voice —
it guarantees that whichever decision was made first is the one everything
downstream uses, and records how often the chooser actually ran, which is the
number T14's call-count caliber is supposed to move.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from lib.state_file import atomic_write_json, state_lock


LOCK_FILENAME = "selection_lock.json"
LOCK_VERSION = "1.0"

#: selection categories the throughput cards freeze; other categories are
#: allowed but never assumed.
VOICE_SELECTION = "voice_selection"
STYLE_SELECTION = "style_selection"
PROVIDER_SELECTION = "provider_selection"


class SelectionLockError(RuntimeError):
    """Raised when a lock file on disk cannot be read or written."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def lock_path(projects_dir: Path | str, project_id: str) -> Path:
    return Path(projects_dir) / project_id / LOCK_FILENAME


def _read_locks(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SelectionLockError(f"unreadable selection lock {path}: {exc}") from exc
    locks = data.get("locks") if isinstance(data, dict) else None
    return dict(locks) if isinstance(locks, dict) else {}


def _lineage_parents(projects_dir: Path, project_id: str) -> dict[str, str]:
    """One level of ``derived_from`` per sibling project, cheaply."""
    parents: dict[str, str] = {}
    projects_dir = Path(projects_dir)
    for child in projects_dir.glob("*/project.json"):
        try:
            meta = json.loads(child.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw = meta.get("derived_from")
        if isinstance(raw, str) and raw:
            parents[child.parent.name] = raw
        elif isinstance(raw, list) and raw:
            parents[child.parent.name] = str(raw[0])
    return parents


def lineage_chain(projects_dir: Path | str, project_id: str) -> list[str]:
    """``[project, parent, ..., root]`` following ``derived_from``."""
    projects_dir = Path(projects_dir)
    parents = _lineage_parents(projects_dir, project_id)
    chain = [project_id]
    seen = {project_id}
    current = project_id
    while True:
        parent = parents.get(current)
        if not parent or parent in seen:
            break
        chain.append(parent)
        seen.add(parent)
        current = parent
    return chain


def resolve_selection(
    projects_dir: Path | str,
    project_id: str,
    category: str,
) -> Optional[dict[str, Any]]:
    """The frozen selection for ``category``, nearest holder on the chain.

    Returns ``{"selection": ..., "frozen_at": ..., "frozen_by": ...}`` or
    ``None`` when nothing has been frozen yet.
    """
    projects_dir = Path(projects_dir)
    for holder in lineage_chain(projects_dir, project_id):
        locks = _read_locks(lock_path(projects_dir, holder))
        entry = locks.get(category)
        if isinstance(entry, dict) and "selection" in entry:
            return {**entry, "frozen_by": holder}
    return None


def freeze_selection(
    projects_dir: Path | str,
    project_id: str,
    category: str,
    selection: dict[str, Any],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Record ``selection`` for ``category`` on this project.

    First freeze wins; a second identical freeze is a no-op. Changing a frozen
    selection requires ``replace=True`` and moves the old value into
    ``revisions`` (append-only history, matching the decision_log rule).

    The read-modify-write runs under the cross-process state lock (CARD-T07
    convention): two sessions freezing different categories in the same
    project must not lose each other's entry. The lock is taken around the
    *whole* read-modify-write, and a lock that cannot be taken surfaces as a
    :class:`SelectionLockError` — the caller warns and continues, a busy lock
    never fails a generation.
    """
    projects_dir = Path(projects_dir)
    path = lock_path(projects_dir, project_id)
    try:
        with state_lock(path):
            return _freeze_locked(path, project_id, category, selection, replace)
    except TimeoutError as exc:
        raise SelectionLockError(f"could not lock selection lock {path}: {exc}") from exc


def _freeze_locked(
    path: Path,
    project_id: str,
    category: str,
    selection: dict[str, Any],
    replace: bool,
) -> dict[str, Any]:
    """The read-modify-write of one freeze; the caller holds the lock."""
    existing = _read_locks(path)
    entry = existing.get(category)
    if isinstance(entry, dict) and "selection" in entry:
        same = entry["selection"] == selection
        if same or not replace:
            return {**entry, "project": project_id, "already_frozen": True,
                    "identical": same}
        revisions = list(entry.get("revisions") or [])
        revisions.append({**{k: entry[k] for k in ("selection", "frozen_at")
                             if k in entry}, "replaced_at": _now()})
    else:
        revisions = []
    record = {
        "selection": selection,
        "frozen_at": _now(),
        "revisions": revisions,
    }
    existing[category] = record
    # The parent directory is created here, not only inside the atomic write:
    # the guarantee that a freeze always lands in an existing project
    # directory is then visible at the call site, not buried in the writer.
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": LOCK_VERSION, "updated_at": _now(), "locks": existing}
    atomic_write_json(path, payload)
    return {**record, "project": project_id, "already_frozen": False,
            "identical": False}


def select_once(
    projects_dir: Path | str,
    project_id: str,
    category: str,
    chooser: Callable[[], dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Return ``(selection, ran_chooser)`` — the core call-count guarantee.

    The chooser (a provider probe, a voice audition, a style pick) runs only
    when nothing is frozen for ``category`` on the project's lineage chain.

    A lock that cannot be written (a busy cross-process lock) only warns:
    the chooser already ran and the selection is valid, so the chooser
    contract must not fail because the freeze did not land.
    """
    frozen = resolve_selection(projects_dir, project_id, category)
    if frozen is not None:
        return dict(frozen["selection"]), False
    selection = chooser()
    try:
        freeze_selection(projects_dir, project_id, category, dict(selection))
    except SelectionLockError as exc:
        print(f"[selection_lock] selection not frozen ({exc}); "
              "the run continues without a frozen selection",
              file=sys.stderr)
    return dict(selection), True


def lock_summary(projects_dir: Path | str, project_id: str) -> dict[str, Any]:
    """Everything frozen for a project, including inherited locks."""
    projects_dir = Path(projects_dir)
    out: dict[str, Any] = {}
    for holder in lineage_chain(projects_dir, project_id):
        for category, entry in _read_locks(lock_path(projects_dir, holder)).items():
            if category not in out:
                out[category] = {**entry, "frozen_by": holder}
    return out


__all__ = [
    "LOCK_FILENAME",
    "PROVIDER_SELECTION",
    "SelectionLockError",
    "STYLE_SELECTION",
    "VOICE_SELECTION",
    "freeze_selection",
    "lineage_chain",
    "lock_path",
    "lock_summary",
    "resolve_selection",
    "select_once",
]
