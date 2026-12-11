"""Batch human approval for checkpoint gates (T15b).

One human decision can release up to five checkpoints of the same stage. The
decision itself is recorded on every checkpoint it releases as an
``approval_ref`` (T15a), so an auditor can reconstruct which batch released
which gate and who approved it.

Invariants
----------
* **All-or-nothing.** Every item is pre-checked read-only before a single byte
  is written, and a write failure restores the pre-write bytes of every file
  this batch already touched. A half-approved batch is not a state this module
  may leave behind.
* **Human-only.** A factory/daemon context (``OM_FACTORY_CONTEXT``) may never
  approve on a human's behalf -- the guard is in the library, not only in the
  CLI, so a script cannot route around it.
* **Idempotent.** Re-submitting the same batch (same id, same items, same
  approver) is a no-op; the same batch id with different content is rejected.
* **Audited.** A successful batch appends one ``batch_approval`` decision to
  the first project's decision log.

The batch manifest lives in repository state (``.state/approvals/<batch_id>.json``),
never under ``projects/``: the Backlot board watches the projects directory and
would list a manifest as a production project.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.checkpoint import (
    CheckpointValidationError,
    validate_checkpoint,
    write_checkpoint,
)
from lib.paths import APPROVALS_STATE_DIR
from lib.state_file import atomic_write_bytes, atomic_write_json, state_lock

#: A batch approves at most this many checkpoints (T15a/T15b).
MAX_BATCH_ITEMS = 5

#: Batch item format: ``<project_id>:<stage>``.
ITEM_PATTERN = re.compile(r"^[^:]+:[^:]+$")

#: Set by a factory/daemon run. Its presence means "no human is watching".
FACTORY_CONTEXT_ENV = "OM_FACTORY_CONTEXT"

#: Decision-log category recorded for a successful batch.
DECISION_CATEGORY = "batch_approval"

MANIFEST_VERSION = "1.0"


class BatchApprovalError(Exception):
    """Raised when a batch approval is invalid, refused, or cannot be applied."""


class RollbackIncompleteError(BatchApprovalError):
    """Raised when a failed batch could not be fully rolled back.

    The batch left at least one checkpoint holding the batch write while the
    original content could not be restored. The message names every file that
    is still in the batch state, so an operator can repair it by hand -- this
    is never swallowed.
    """


class FactoryCallerError(BatchApprovalError):
    """Raised when a factory/daemon context tries to approve for a human."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def approvals_dir(state_dir: Optional[Path] = None) -> Path:
    """Directory holding the batch manifests."""
    return Path(state_dir) if state_dir is not None else APPROVALS_STATE_DIR


def batch_manifest_path(batch_id: str, *, state_dir: Optional[Path] = None) -> Path:
    """Path of the manifest of ``batch_id``."""
    return approvals_dir(state_dir) / f"{batch_id}.json"


def assert_human_caller(caller: Optional[str] = None) -> None:
    """Refuse a factory/daemon caller (T15b human guard).

    Two signals count as "not a human": an explicit ``caller="factory"`` and
    the ``OM_FACTORY_CONTEXT`` environment variable. Both are refused -- a
    daemon must not record a human decision it never received.
    """
    if (caller or "").strip().lower() == "factory":
        raise FactoryCallerError(
            "batch approval is a human decision and cannot be made by a "
            "factory/daemon caller"
        )
    if os.environ.get(FACTORY_CONTEXT_ENV, "").strip():
        raise FactoryCallerError(
            f"batch approval is a human decision and is refused while "
            f"{FACTORY_CONTEXT_ENV} is set"
        )


def _parse_item(item: Any) -> tuple[str, str]:
    """Split ``<project_id>:<stage>`` into its two parts."""
    if not isinstance(item, str) or not ITEM_PATTERN.match(item):
        raise BatchApprovalError(
            f"batch item {item!r} must match '<project_id>:<stage>'"
        )
    project_id, stage = item.split(":", 1)
    return project_id, stage


def _validated_items(stage: str, items: Any) -> list[str]:
    """Validate the batch items against the batch stage."""
    if not isinstance(items, (list, tuple)):
        raise BatchApprovalError("batch items must be a list")
    item_list = [item for item in items]
    if not 1 <= len(item_list) <= MAX_BATCH_ITEMS:
        raise BatchApprovalError(
            f"a batch holds 1..{MAX_BATCH_ITEMS} items, got {len(item_list)}"
        )
    seen: set[str] = set()
    for item in item_list:
        _project_id, item_stage = _parse_item(item)
        if item_stage != stage:
            raise BatchApprovalError(
                f"batch item {item!r} is stage {item_stage!r}, but the batch "
                f"stage is {stage!r}; one batch approves one stage only"
            )
        if item in seen:
            raise BatchApprovalError(f"batch item {item!r} is duplicated")
        seen.add(item)
    return list(item_list)


def _same_manifest(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """True when two manifests describe the same decision (order-insensitive)."""
    if existing.get("stage") != candidate.get("stage"):
        return False
    if existing.get("approver") != candidate.get("approver"):
        return False
    left = sorted(str(item) for item in existing.get("items") or [])
    right = sorted(str(item) for item in candidate.get("items") or [])
    return left == right


def create_batch(
    stage: str,
    items: Any,
    approver: str,
    *,
    batch_id: Optional[str] = None,
    state_dir: Optional[Path] = None,
    created_at: Optional[str] = None,
    caller: Optional[str] = None,
) -> dict[str, Any]:
    """Create (or re-read) a batch approval manifest.

    The manifest is the human's declared intent -- ``{batch_id, stage, items,
    approver, created_at}``. Creating the same batch twice is a no-op; the
    same batch id with different content is rejected.
    """
    assert_human_caller(caller)

    stage = (stage or "").strip()
    if not stage:
        raise BatchApprovalError("batch stage must be a non-empty string")
    approver = (approver or "").strip()
    if not approver:
        raise BatchApprovalError("batch approver must be a non-empty string")
    item_list = _validated_items(stage, items)

    batch_id = (batch_id or "").strip() or f"batch-{uuid.uuid4().hex[:12]}"
    manifest = {
        "version": MANIFEST_VERSION,
        "batch_id": batch_id,
        "stage": stage,
        "items": item_list,
        "approver": approver,
        "created_at": created_at or _now(),
    }

    path = batch_manifest_path(batch_id, state_dir=state_dir)
    with state_lock(path):
        if path.exists():
            existing = _read_manifest(path)
            if _same_manifest(existing, manifest):
                return existing  # idempotent re-submission
            raise BatchApprovalError(
                f"batch {batch_id!r} already exists with different content "
                f"(stage/items/approver); use a new batch id"
            )
        atomic_write_json(path, manifest)
    return manifest


def _read_manifest(path: Path) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            manifest = json.load(handle)
    except FileNotFoundError as exc:
        raise BatchApprovalError(f"no approval batch at {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchApprovalError(
            f"approval batch manifest {path} is unreadable: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise BatchApprovalError(
            f"approval batch manifest {path} is not a JSON object"
        )
    return manifest


def read_batch(batch_id: str, *, state_dir: Optional[Path] = None) -> dict[str, Any]:
    """Read the manifest of ``batch_id``."""
    return _read_manifest(batch_manifest_path(batch_id, state_dir=state_dir))


@dataclass
class _Plan:
    """One item of the batch, resolved against the projects directory."""

    item: str
    project_id: str
    stage: str
    path: Path
    checkpoint: dict[str, Any]


def _checkpoint_path(projects_dir: Path, project_id: str, stage: str) -> Path:
    return projects_dir / project_id / f"checkpoint_{stage}.json"


def _plan_items(
    manifest: dict[str, Any], projects_dir: Path
) -> list[_Plan]:
    """Read-only pre-check of every item of the batch.

    Nothing is written here: an unreadable, mismatched or invalid checkpoint
    aborts the whole batch before the first write.
    """
    stage = manifest.get("stage")
    items = manifest.get("items")
    if not isinstance(items, list) or not items:
        raise BatchApprovalError("batch manifest carries no items")

    plans: list[_Plan] = []
    for item in items:
        project_id, item_stage = _parse_item(item)
        if item_stage != stage:
            raise BatchApprovalError(
                f"batch item {item!r} is stage {item_stage!r}, but the batch "
                f"stage is {stage!r}"
            )
        path = _checkpoint_path(projects_dir, project_id, item_stage)
        if not path.is_file():
            raise BatchApprovalError(
                f"no checkpoint for stage {item_stage!r} in project {project_id!r}"
            )
        try:
            with open(path, encoding="utf-8") as handle:
                checkpoint = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise BatchApprovalError(
                f"checkpoint {path} is unreadable: {exc}"
            ) from exc
        if not isinstance(checkpoint, dict):
            raise BatchApprovalError(f"checkpoint {path} is not a JSON object")
        try:
            validate_checkpoint(checkpoint)
        except CheckpointValidationError as exc:
            raise BatchApprovalError(
                f"checkpoint {path} is not schema-valid: {exc}"
            ) from exc
        if checkpoint.get("stage") != item_stage:
            raise BatchApprovalError(
                f"checkpoint {path} records stage {checkpoint.get('stage')!r}, "
                f"expected {item_stage!r}"
            )
        if checkpoint.get("project_id") != project_id:
            raise BatchApprovalError(
                f"checkpoint {path} records project "
                f"{checkpoint.get('project_id')!r}, expected {project_id!r}"
            )
        plans.append(_Plan(item, project_id, item_stage, path, checkpoint))
    return plans


def _already_approved(plan: _Plan, batch_id: str) -> bool:
    checkpoint = plan.checkpoint
    if checkpoint.get("status") != "completed" or not checkpoint.get("human_approved"):
        return False
    ref = checkpoint.get("approval_ref")
    return isinstance(ref, dict) and ref.get("batch_id") == batch_id


def _restore(path: Path, original: Optional[bytes]) -> Optional[str]:
    """Put a checkpoint back the way it was before the batch touched it.

    Returns ``None`` when the file is back to its pre-batch state, or a
    message naming the file and the reason when it could not be restored.
    A failed restore is never swallowed: the caller turns it into a
    :class:`RollbackIncompleteError` that names the file, because a silently
    unrestored checkpoint is a partial batch approval on disk.
    """
    try:
        if original is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, original)
    except Exception as exc:
        # Any failure to restore is reported, never swallowed: the file may
        # still hold the batch write.
        return f"{path} ({type(exc).__name__}: {exc})"
    return None


def _fresh_decision_id(known: set[str], *, attempts: int = 10) -> str:
    """Allocate a decision id that is not used yet.

    A collision is not silently skipped: the id is regenerated a bounded
    number of times, and an exhausted loop is an error rather than a lost
    decision.
    """
    for _ in range(attempts):
        candidate = f"d-{uuid.uuid4().hex[:12]}"
        if candidate not in known:
            return candidate
    raise BatchApprovalError(
        f"could not allocate a unique decision_id after {attempts} attempts"
    )


def _append_decision(
    projects_dir: Path,
    project_id: str,
    manifest: dict[str, Any],
    approved_at: str,
) -> Path:
    """Append one ``batch_approval`` decision to the project's decision log."""
    path = projects_dir / project_id / "decision_log.json"
    entry = {
        "stage": manifest.get("stage"),
        "category": DECISION_CATEGORY,
        "subject": f"Batch approval {manifest.get('batch_id')}",
        "options_considered": [
            {
                "option_id": "batch_approve",
                "label": (
                    f"Approve {len(manifest.get('items') or [])} "
                    f"{manifest.get('stage')} checkpoint(s) as one batch"
                ),
                "score": 1.0,
                "reason": f"human approval by {manifest.get('approver')}",
            }
        ],
        "selected": "batch_approve",
        "reason": (
            f"batch {manifest.get('batch_id')} approved by "
            f"{manifest.get('approver')}"
        ),
        "user_visible": True,
        "user_approved": True,
        "batch_id": manifest.get("batch_id"),
        "items": list(manifest.get("items") or []),
        "approver": manifest.get("approver"),
        "approved_at": approved_at,
    }
    with state_lock(path):
        if path.exists():
            with open(path, encoding="utf-8") as handle:
                existing = json.load(handle)
        else:
            existing = {"version": "1.0", "project_id": project_id, "decisions": []}
        decisions = existing.setdefault("decisions", [])
        known = {d.get("decision_id") for d in decisions if isinstance(d, dict)}
        # The id is allocated inside the lock and never silently reused: a
        # collision regenerates the id (bounded) instead of dropping the
        # decision.
        entry["decision_id"] = _fresh_decision_id(known)
        decisions.append(entry)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, existing)
    return path


def approve_batch(
    batch_id: str,
    projects_dir: Path,
    *,
    approver: Optional[str] = None,
    caller: Optional[str] = None,
    state_dir: Optional[Path] = None,
    now: Optional[str] = None,
    note: Optional[str] = None,
) -> dict[str, Any]:
    """Approve every checkpoint of a batch, or none of them.

    Returns a summary dict. A repeated submission of an already applied batch
    reports ``status="already-approved"`` and changes nothing.
    """
    assert_human_caller(caller)

    batch_id = (batch_id or "").strip()
    if not batch_id:
        raise BatchApprovalError("batch id must be a non-empty string")

    manifest = read_batch(batch_id, state_dir=state_dir)
    manifest_approver = manifest.get("approver")
    if not isinstance(manifest_approver, str) or not manifest_approver.strip():
        raise BatchApprovalError(
            f"batch {batch_id!r} carries no approver and cannot be applied"
        )
    if approver is not None and approver.strip() != manifest_approver:
        raise BatchApprovalError(
            f"approver {approver!r} does not match the batch approver "
            f"{manifest_approver!r}"
        )

    projects_dir = Path(projects_dir)
    plans = _plan_items(manifest, projects_dir)

    applied = [plan for plan in plans if _already_approved(plan, batch_id)]
    if len(applied) == len(plans):
        return {
            "status": "already-approved",
            "batch_id": batch_id,
            "items": [plan.item for plan in plans],
            "approver": manifest_approver,
            "approved_at": applied[0].checkpoint.get("approval_ref", {}).get("approved_at"),
            "checkpoints": [str(plan.path) for plan in plans],
        }
    if applied:
        raise BatchApprovalError(
            f"batch {batch_id!r} is partially applied "
            f"({len(applied)}/{len(plans)} checkpoints already carry it); "
            f"roll the batch back before re-applying it"
        )

    approved_at = now or _now()
    approval_ref = {
        "batch_id": batch_id,
        "items": list(manifest.get("items") or []),
        "approver": manifest_approver,
        "approved_at": approved_at,
    }

    manifest_path = batch_manifest_path(batch_id, state_dir=state_dir)
    snapshots: dict[Path, Optional[bytes]] = {}
    written: list[Path] = []
    with state_lock(manifest_path):
        for plan in plans:
            snapshots[plan.path] = (
                plan.path.read_bytes() if plan.path.is_file() else None
            )
        try:
            for plan in plans:
                checkpoint = plan.checkpoint
                metadata = dict(checkpoint.get("metadata") or {})
                metadata["batch_id"] = batch_id
                metadata["batch_approver"] = manifest_approver
                if note is not None:
                    metadata["approved_note"] = note
                write_checkpoint(
                    projects_dir,
                    plan.project_id,
                    plan.stage,
                    "completed",
                    checkpoint.get("artifacts") or {},
                    pipeline_type=checkpoint.get("pipeline_type"),
                    style_playbook=checkpoint.get("style_playbook"),
                    checkpoint_policy=checkpoint.get("checkpoint_policy") or "manual_all",
                    human_approval_required=True,
                    human_approved=True,
                    review=checkpoint.get("review"),
                    cost_snapshot=checkpoint.get("cost_snapshot"),
                    metadata=metadata,
                    approval_ref=approval_ref,
                )
                written.append(plan.path)
            # The audit entry is part of the batch, not a follow-up: if it
            # cannot be written, the batch is rolled back like any other
            # failure rather than leaving approved gates with no trail.
            decision_path = _append_decision(
                projects_dir, plans[0].project_id, manifest, approved_at
            )
        except Exception as exc:
            # Roll back every file this batch already wrote, then report.
            # A restore that fails is collected, never swallowed: a silently
            # unrestored checkpoint is a partial batch approval on disk.
            failures: list[str] = []
            for path in reversed(written):
                failure = _restore(path, snapshots.get(path))
                if failure is not None:
                    failures.append(failure)
            if failures:
                raise RollbackIncompleteError(
                    f"batch {batch_id!r} failed and could NOT be fully rolled "
                    f"back; {len(failures)} file(s) still hold the batch write "
                    f"and need manual repair: " + "; ".join(failures)
                ) from exc
            raise BatchApprovalError(
                f"batch {batch_id!r} failed after writing {len(written)} of "
                f"{len(plans)} checkpoint(s); every checkpoint this batch had "
                f"already written was restored to its pre-batch content"
            ) from exc

    return {
        "status": "completed",
        "batch_id": batch_id,
        "stage": manifest.get("stage"),
        "items": [plan.item for plan in plans],
        "approver": manifest_approver,
        "approved_at": approved_at,
        "checkpoints": [str(plan.path) for plan in plans],
        "decision_log": str(decision_path),
    }
