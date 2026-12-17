"""Checkpoint writer/reader for pipeline state persistence.

Each stage writes a checkpoint after completion. The orchestrator uses
checkpoints to resume pipelines and to present state at human checkpoints.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import jsonschema

from lib.state_file import atomic_write_json, state_lock
from schemas.artifacts import ARTIFACT_NAMES, validate_artifact

#: Reviewer severities that block a `completed` checkpoint (v2.8 GATE-D2).
#: `critical` is the generic reviewer skill's word for the same finding that the
#: short-drama QA calls `P0`.
BLOCKING_SEVERITIES = frozenset({"P0", "CRITICAL"})

# All known stages across all pipelines (used only for artifact name lookup).
ALL_KNOWN_STAGES = frozenset([
    "research", "proposal", "idea", "script", "scene_plan",
    "assets", "edit", "compose", "publish",
])

# Backward-compatible alias — existing code / tests that import STAGES still work.
# New code should use get_pipeline_stages(pipeline_type) instead.
STAGES = ["research", "proposal", "idea", "script", "scene_plan",
          "assets", "edit", "compose", "publish"]

CANONICAL_STAGE_ARTIFACTS = {
    "research": "research_brief",
    "proposal": "proposal_packet",
    "idea": "brief",
    "script": "script",
    "scene_plan": "scene_plan",
    "assets": "asset_manifest",
    "edit": "edit_decisions",
    "compose": "render_report",
    "publish": "publish_log",
}

# Additional artifacts that may be produced alongside canonical ones.
# These are not stage-defining but are required by governance contracts.
# Membership here is declarative: these artifacts are schema-validated when
# present, but their absence is never enforced by checkpoint validation, so
# adding one cannot invalidate checkpoints written by earlier versions.
SUPPLEMENTARY_ARTIFACTS = {
    "source_media_review",  # Required before first planning stage when user media exists
    "final_review",         # Required by compose stage before presenting to user
    "video_analysis_brief", # Reference-video grounding artifact carried alongside stages
    "director_brief",       # v2.5 DIR-01: produced at the brief stage, injected downstream
    "reference_breakdown",  # v2.9 OPEN-01: benchmark breakdown produced at the idea stage
    "performance_review",   # v2.9 OPEN-04: post-publish review, never a stage artifact
}


def get_pipeline_stages(pipeline_type: str | None) -> list[str]:
    """Return the ordered stage list for a specific pipeline.

    Falls back to STAGES (deterministic canonical order) when pipeline_type
    is not provided or the manifest cannot be loaded.

    Previous versions used a set intersection here, which produced
    nondeterministic ordering. The fallback now uses a stable list.
    """
    if pipeline_type is None:
        # Deterministic canonical fallback — sorted to ensure stable ordering
        import logging
        logging.getLogger(__name__).warning(
            "get_pipeline_stages called without pipeline_type — "
            "using canonical fallback order. Pass pipeline_type for correctness."
        )
        return list(STAGES)

    try:
        from lib.pipeline_loader import load_pipeline_readonly, get_stage_order
        manifest = load_pipeline_readonly(pipeline_type)
        return get_stage_order(manifest)
    except (FileNotFoundError, Exception):
        # Graceful fallback: return all known stages in canonical order
        return list(STAGES)

CHECKPOINT_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent
    / "schemas"
    / "checkpoints"
    / "checkpoint.schema.json"
)

# Canonical project root. Checkpoints, artifacts, and the project marker all
# live under PROJECTS_DIR/<project_id>/ — this is the location the Backlot
# board watches. Callers may still pass a different pipeline_dir (tests do),
# but production runs should use the default.
from lib.paths import PROJECTS_DIR  # noqa: E402  (single source of truth)

PROJECT_MARKER_FILENAME = "project.json"
HISTORY_DIRNAME = "history"


class CheckpointValidationError(ValueError):
    """Raised when a checkpoint or its canonical artifacts are invalid."""


#: Batch approval item format: ``<project_id>:<stage>`` (T15a).
APPROVAL_ITEM_PATTERN = re.compile(r"^[^:]+:[^:]+$")

#: A batch approval covers at most this many checkpoints (T15a/T15b).
MAX_APPROVAL_ITEMS = 5


def _validate_approval_ref(ref: Any) -> None:
    """Validate the optional ``approval_ref`` block of a checkpoint (T15a).

    The JSON schema already enforces the shape; this adds the rules a schema
    cannot express (a parseable date-time, a non-blank identifier) and gives
    every rejection the same ``CheckpointValidationError`` surface the rest of
    the checkpoint contract uses. Checkpoints written before batch approval
    carry no ``approval_ref`` and are unaffected.
    """
    if not isinstance(ref, dict):
        raise CheckpointValidationError("approval_ref must be a JSON object")

    for key in ("batch_id", "approver"):
        value = ref.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CheckpointValidationError(
                f"approval_ref.{key} must be a non-empty string"
            )

    items = ref.get("items")
    if not isinstance(items, list):
        raise CheckpointValidationError("approval_ref.items must be an array")
    if not 1 <= len(items) <= MAX_APPROVAL_ITEMS:
        raise CheckpointValidationError(
            f"approval_ref.items must hold 1..{MAX_APPROVAL_ITEMS} items, got {len(items)}"
        )
    for item in items:
        if not isinstance(item, str) or not APPROVAL_ITEM_PATTERN.match(item):
            raise CheckpointValidationError(
                f"approval_ref.items entry {item!r} must match '<project_id>:<stage>'"
            )
    if len(set(items)) != len(items):
        raise CheckpointValidationError("approval_ref.items must not contain duplicates")

    approved_at = ref.get("approved_at")
    if not isinstance(approved_at, str) or not approved_at.strip():
        raise CheckpointValidationError(
            "approval_ref.approved_at must be a non-empty date-time string"
        )
    try:
        datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CheckpointValidationError(
            f"approval_ref.approved_at is not a date-time: {approved_at!r}"
        ) from exc


def _validate_style_playbook(style_playbook: str | None) -> None:
    """Fail closed when a checkpoint names a visual identity that cannot load."""

    if style_playbook is None:
        return
    try:
        from styles.playbook_loader import list_playbooks, load_playbook

        load_playbook(style_playbook)
    except Exception as exc:
        try:
            available = list_playbooks()
        except Exception:
            available = []
        raise CheckpointValidationError(
            f"Unknown or invalid style_playbook {style_playbook!r}. "
            f"Available playbooks: {available}. Underlying error: {exc}"
        ) from exc


@lru_cache(maxsize=1)
def _load_checkpoint_schema() -> dict[str, Any]:
    with open(CHECKPOINT_SCHEMA_PATH, encoding="utf-8") as f:
        return json.load(f)


def _validate_artifacts_for_stage(
    stage: str,
    status: str,
    artifacts: dict[str, Any],
) -> None:
    # Valid stages come from the pipeline manifest (get_pipeline_stages), which
    # can declare stages beyond the 9 canonical ones (e.g. character-animation's
    # `character_design`/`rig_plan`, screen-demo's `real_capture`). Those have no
    # canonical artifact, so look it up defensively — a missing entry means the
    # stage simply has no required artifact, not a crash.
    required_artifact = CANONICAL_STAGE_ARTIFACTS.get(stage)
    if (
        required_artifact is not None
        and status in {"completed", "awaiting_human"}
        and required_artifact not in artifacts
    ):
        raise CheckpointValidationError(
            f"Stage {stage!r} with status {status!r} must include "
            f"canonical artifact {required_artifact!r}"
        )

    for artifact_name, artifact_data in artifacts.items():
        if artifact_name not in ARTIFACT_NAMES:
            continue
        if not isinstance(artifact_data, dict):
            raise CheckpointValidationError(
                f"Artifact {artifact_name!r} must be a JSON object matching its schema"
            )
        try:
            validate_artifact(artifact_name, artifact_data)
        except Exception as exc:
            raise CheckpointValidationError(
                f"Artifact {artifact_name!r} failed schema validation: {exc}"
            ) from exc


def validate_checkpoint(checkpoint: dict[str, Any]) -> None:
    """Validate checkpoint structure and canonical artifact payloads.

    Uses pipeline_type (if present) to resolve the valid stage list.
    Falls back to ALL_KNOWN_STAGES when pipeline_type is absent.
    """
    stage = checkpoint.get("stage")
    status = checkpoint.get("status")
    artifacts = checkpoint.get("artifacts")
    pipeline_type = checkpoint.get("pipeline_type")

    valid_stages = (
        set(get_pipeline_stages(pipeline_type)) if pipeline_type
        else ALL_KNOWN_STAGES
    )

    if not isinstance(stage, str) or stage not in valid_stages:
        raise CheckpointValidationError(
            f"Invalid stage: {stage!r} for pipeline {pipeline_type!r}. "
            f"Valid stages: {sorted(valid_stages)}"
        )
    if not isinstance(status, str):
        raise CheckpointValidationError(f"Invalid status: {status!r}")
    if not isinstance(artifacts, dict):
        raise CheckpointValidationError("Checkpoint artifacts must be a dictionary")

    _validate_artifacts_for_stage(stage, status, artifacts)

    approval_ref = checkpoint.get("approval_ref")
    if approval_ref is not None:
        _validate_approval_ref(approval_ref)

    try:
        jsonschema.validate(instance=checkpoint, schema=_load_checkpoint_schema())
    except jsonschema.ValidationError as exc:
        raise CheckpointValidationError(f"Checkpoint failed schema validation: {exc.message}") from exc


def _checkpoint_path(pipeline_dir: Path, project_id: str, stage: str) -> Path:
    return pipeline_dir / project_id / f"checkpoint_{stage}.json"


def init_project(
    project_id: str,
    *,
    title: str,
    pipeline_type: str,
    pipeline_dir: Optional[Path] = None,
    style_playbook: Optional[str] = None,
) -> Path:
    """Initialize a project workspace with the canonical layout + marker file.

    Creates projects/<project_id>/ with the standard subdirectories and writes
    project.json — the marker the Backlot board uses to render a project's
    identity and stage rail before the first checkpoint exists.

    Idempotent: re-running preserves the original created_at and merges fields.
    Returns the project directory.
    """
    _validate_style_playbook(style_playbook)
    base = pipeline_dir or PROJECTS_DIR
    project_dir = base / project_id
    for sub in (
        "artifacts",
        "assets/images",
        "assets/video",
        "assets/audio",
        "assets/music",
        "renders",
    ):
        (project_dir / sub).mkdir(parents=True, exist_ok=True)

    marker_path = project_dir / PROJECT_MARKER_FILENAME
    marker: dict[str, Any] = {}
    if marker_path.exists():
        try:
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f)
        except (json.JSONDecodeError, OSError):
            marker = {}

    marker.setdefault("version", "1.0")
    marker.setdefault("created_at", datetime.now(timezone.utc).isoformat())
    marker["project_id"] = project_id
    marker["title"] = title
    marker["pipeline_type"] = pipeline_type
    if style_playbook is not None:
        marker["style_playbook"] = style_playbook

    # Atomic replace: a concurrent session must never observe a half-written
    # marker (the board reads it to render the project identity).
    with state_lock(marker_path):
        atomic_write_json(marker_path, marker)

    return project_dir


def _manifest_policy(pipeline_type: Optional[str], key: str, default: Any,
                     *, label: str) -> Any:
    """Read a gate declaration from the pipeline manifest (v2.8 GATE-D1).

    An unknown *name* is a typo and fails closed, like
    :func:`_stage_requires_approval`; a present-yet-corrupt manifest degrades to
    the default and makes the degradation visible, so one bad file cannot strand
    every checkpoint write.
    """
    if not pipeline_type or pipeline_type == "unknown":
        return default
    from lib.pipeline_loader import load_pipeline_readonly
    try:
        manifest = load_pipeline_readonly(pipeline_type)
    except FileNotFoundError:
        raise CheckpointValidationError(
            f"Unknown pipeline_type {pipeline_type!r} — cannot resolve whether "
            f"{label} applies. Fix the pipeline name."
        )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Review policy unavailable for pipeline %r (%s) — treating the "
            "%s as advisory because the manifest failed to load.",
            pipeline_type, exc, label,
        )
        return default
    return manifest.get(key, default)


def _review_blocking(pipeline_type: Optional[str]) -> bool:
    """True when the pipeline manifest declares blocking reviewer semantics."""
    return _manifest_policy(
        pipeline_type, "review_blocking", False, label="reviewer") is True


def _reference_breakdown_gate(pipeline_type: Optional[str]) -> bool:
    """True when the manifest declares the reference-breakdown gate (v2.9 OPEN-02).

    Read through :func:`_manifest_policy`, so the failure convention is the one
    the other declarative gates already use: an unknown pipeline name fails
    closed, a corrupt manifest degrades to "not triggered" with a warning, and a
    manifest that simply does not declare the field never triggers the gate.
    """
    return _manifest_policy(
        pipeline_type, "reference_breakdown_gate", False,
        label="reference breakdown gate") is True


def _artifact_gate_stages(pipeline_type: Optional[str]) -> frozenset[str]:
    """Stages whose completed checkpoint runs the artifact provenance gate."""
    value = _manifest_policy(
        pipeline_type, "artifact_gate_stages", [], label="artifact gate")
    if not isinstance(value, (list, tuple)):
        return frozenset()
    return frozenset(str(stage) for stage in value if isinstance(stage, str))


def _qa_gate_stages(pipeline_type: Optional[str]) -> dict[str, str]:
    """Stages that require a QA report artifact, mapped to the artifact name.

    Read from the pipeline manifest (``qa_gate_stages``). The gate is
    declarative on purpose: a pipeline opts in, and the checkpoint writer
    enforces it. It reads the report's verdict and blocker list only - the
    repository never judges content quality itself.
    """
    value = _manifest_policy(
        pipeline_type, "qa_gate_stages", {}, label="qa gate")
    if not isinstance(value, dict):
        return {}
    return {str(stage): str(name) for stage, name in value.items()
            if isinstance(stage, str) and isinstance(name, str)}


def _generation_block_gate(pipeline_type: Optional[str]) -> bool:
    """True when the pipeline declares the generation-block validator."""
    return _manifest_policy(
        pipeline_type, "generation_block_gate", False,
        label="generation-block gate") is True


def _review_required(pipeline_type: Optional[str], stage: str) -> bool:
    """True when the stage itself declares a reviewer PASS requirement.

    ``review_blocking`` says the pipeline *has* blocking semantics; it does not
    mean every stage (planning, casting, delivery) carries a reviewer payload.
    Only stages that declare ``review_required: true`` need one on completed,
    which keeps human approvals of non-review stages working.
    """
    if not pipeline_type or pipeline_type == "unknown":
        return False
    from lib.pipeline_loader import load_pipeline_readonly
    try:
        manifest = load_pipeline_readonly(pipeline_type)
    except FileNotFoundError:
        raise CheckpointValidationError(
            f"Unknown pipeline_type {pipeline_type!r} — cannot resolve whether "
            f"stage {stage!r} requires a review. Fix the pipeline name."
        )
    except Exception as exc:
        # Fail closed: a manifest that cannot be read might declare
        # review_required, so silently returning False would disable the gate
        # exactly when its source of truth is broken.
        raise CheckpointValidationError(
            f"Pipeline manifest for {pipeline_type!r} could not be loaded "
            f"({exc}); cannot resolve whether stage {stage!r} requires a review."
        ) from exc
    if manifest.get("review_blocking") is not True:
        return False
    for item in manifest.get("stages") or []:
        if isinstance(item, dict) and item.get("name") == stage:
            return item.get("review_required") is True
    return False


def _p0_review_findings(review: Optional[dict]) -> list[dict]:
    """P0 findings carried by a review payload (v2.7 GATE-01).

    Accepts either a flat ``findings`` list or the ``blocking``/``warnings``
    split that ``shortdrama.qa`` emits, so both shapes go through one gate.
    A finding blocks when its severity is ``P0`` or ``critical``. The generic
    reviewer skill uses ``critical``/``suggestion``/``nitpick`` while the
    short-drama QA emits ``P0``/``P1``; both vocabularies describe the same
    thing, so the gate maps them instead of forcing every producer to rename
    its output (v2.8 GATE-D2). Entries with no severity are treated as
    non-blocking — the gate must not invent blockers out of legacy data.
    """
    if not isinstance(review, dict):
        return []
    candidates: list = []
    for key in ("findings", "blocking", "warnings", "issues"):
        value = review.get(key)
        if isinstance(value, list):
            candidates.extend(value)
    p0: list[dict] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "").strip().upper()
        if severity in BLOCKING_SEVERITIES:
            p0.append(item)
    return p0


def _stage_requires_approval(pipeline_type: Optional[str], stage: str) -> Optional[bool]:
    """Read human_approval_default for a stage from its pipeline manifest.

    Returns None when the stage isn't declared in the manifest or no
    pipeline_type was given — the caller then falls back to the value the
    agent passed in.

    A *provided but unknown* pipeline_type raises: a typo must not silently
    disable gate enforcement (fail-closed, not fail-open). Other manifest
    load failures are logged and fall back — a corrupt manifest shouldn't
    strand an otherwise-valid run, but the degradation must be visible.
    """
    if not pipeline_type or pipeline_type == "unknown":
        return None
    from lib.pipeline_loader import get_stage_human_approval_default, load_pipeline_readonly
    try:
        manifest = load_pipeline_readonly(pipeline_type)
    except FileNotFoundError:
        raise CheckpointValidationError(
            f"Unknown pipeline_type {pipeline_type!r} — cannot resolve gate "
            f"policy for stage {stage!r}. Check the spelling against "
            f"pipeline_defs/*.yaml."
        )
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning(
            "Gate policy unavailable for pipeline %r (%s) — falling back to "
            "the caller's human_approval_required flag.", pipeline_type, exc,
        )
        return None
    return get_stage_human_approval_default(manifest, stage)


def _enforce_stage_prerequisites(
    pipeline_dir: Path,
    project_id: str,
    pipeline_type: str | None,
    stage: str,
    status: str,
) -> None:
    """Require completed, approved predecessors before advancing a stage.

    ``in_progress`` and failure heartbeats remain writable so an operator can
    inspect or resume a broken run. Only lifecycle advancement
    (``awaiting_human``/``completed``) is gated.
    """

    if status not in {"awaiting_human", "completed"}:
        return
    if not pipeline_type or pipeline_type == "unknown":
        return

    stages = get_pipeline_stages(pipeline_type)
    if stage not in stages:
        return

    incomplete: list[str] = []
    unapproved: list[str] = []
    for predecessor in stages[: stages.index(stage)]:
        path = _checkpoint_path(pipeline_dir, project_id, predecessor)
        if not path.exists():
            incomplete.append(predecessor)
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                checkpoint = json.load(handle)
            validate_checkpoint(checkpoint)
        except (OSError, json.JSONDecodeError, CheckpointValidationError):
            incomplete.append(predecessor)
            continue
        if (
            checkpoint.get("project_id") != project_id
            or checkpoint.get("pipeline_type") != pipeline_type
            or checkpoint.get("stage") != predecessor
        ):
            incomplete.append(predecessor)
            continue
        if checkpoint.get("status") != "completed":
            incomplete.append(predecessor)
            continue
        if _stage_requires_approval(pipeline_type, predecessor) and not checkpoint.get(
            "human_approved"
        ):
            unapproved.append(predecessor)

    if incomplete or unapproved:
        details = []
        if incomplete:
            details.append(f"incomplete or missing: {incomplete}")
        if unapproved:
            details.append(f"completed without required approval: {unapproved}")
        raise CheckpointValidationError(
            f"PREREQUISITE VIOLATION: stage {stage!r} cannot advance; "
            + "; ".join(details)
            + f". Pipeline order: {stages}."
        )


def _archive_superseded_checkpoint(path: Path, stage: str) -> None:
    """Copy an existing checkpoint into history/ before it is overwritten.

    Preserves the full run record: stage re-runs (script v1 → v2) and gate
    transitions (awaiting_human → completed) remain reconstructable. Repeated
    in_progress refreshes are NOT archived — they are partial-progress
    heartbeats, not versions.

    Archiving is best-effort and must never crash a checkpoint write: the
    Backlot watcher may hold the file open (Windows denies renames of open
    files), so we copy rather than move, and swallow archival I/O failures.
    """
    if not path.exists():
        return
    try:
        with open(path, encoding="utf-8") as f:
            existing = json.load(f)
    except (json.JSONDecodeError, OSError):
        existing = {}
    if existing.get("status") == "in_progress":
        return

    try:
        import shutil
        stamp = str(existing.get("timestamp", ""))
        safe_stamp = "".join(c for c in stamp if c.isalnum()) or f"{path.stat().st_mtime_ns}"
        history_dir = path.parent / HISTORY_DIRNAME
        history_dir.mkdir(parents=True, exist_ok=True)
        target = history_dir / f"checkpoint_{stage}_{safe_stamp}.json"
        if target.exists():
            target = history_dir / f"checkpoint_{stage}_{safe_stamp}_{path.stat().st_mtime_ns}.json"
        shutil.copyfile(path, target)
    except OSError:
        import logging
        logging.getLogger(__name__).warning(
            "Could not archive superseded checkpoint %s to history/", path
        )


def _decision_log_path(pipeline_dir: Path, project_id: str) -> Path:
    return pipeline_dir / project_id / "decision_log.json"


def _merge_decision_log(
    pipeline_dir: Path, project_id: str, new_log: dict[str, Any]
) -> None:
    """Append new decisions to the project-level decision log.

    Each stage may produce decisions. This function merges them into a
    single cumulative file so reviewers and the bench can inspect the
    full audit trail.
    """
    path = _decision_log_path(pipeline_dir, project_id)
    # Read-modify-write under the state lock: two sessions appending
    # decisions concurrently must not lose each other's entries.
    with state_lock(path):
        if path.exists():
            with open(path, encoding="utf-8") as f:
                existing = json.load(f)
        else:
            existing = {
                "version": "1.0",
                "project_id": project_id,
                "decisions": [],
            }

        existing_ids = {d["decision_id"] for d in existing.get("decisions", [])}
        for decision in new_log.get("decisions", []):
            if decision.get("decision_id") not in existing_ids:
                existing["decisions"].append(decision)

        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, existing)


def write_checkpoint(
    pipeline_dir: Path,
    project_id: str,
    stage: str,
    status: str,
    artifacts: dict[str, Any],
    *,
    pipeline_type: Optional[str] = None,
    style_playbook: Optional[str] = None,
    checkpoint_policy: str = "guided",
    human_approval_required: bool = False,
    human_approved: bool = False,
    review: Optional[dict] = None,
    cost_snapshot: Optional[dict] = None,
    error: Optional[str] = None,
    metadata: Optional[dict] = None,
    approval_ref: Optional[dict] = None,
) -> Path:
    """Write a checkpoint file for a pipeline stage.

    ``approval_ref`` (T15a) records the batch approval that released this
    gate. It is optional: a checkpoint written without one stays valid, and an
    invalid one is rejected before anything reaches disk.
    """
    # Backfill identity fields from the project marker so omitted kwargs
    # cannot bypass either gate enforcement or style validation.
    marker = None
    marker_path = pipeline_dir / project_id / PROJECT_MARKER_FILENAME
    if marker_path.exists() and (not pipeline_type or not style_playbook):
        try:
            with open(marker_path, encoding="utf-8") as f:
                marker = json.load(f)
        except (json.JSONDecodeError, OSError):
            marker = None
    if isinstance(marker, dict):
        if not pipeline_type and marker.get("pipeline_type"):
            pipeline_type = marker["pipeline_type"]
        if not style_playbook and marker.get("style_playbook"):
            style_playbook = marker["style_playbook"]
    _validate_style_playbook(style_playbook)

    valid_stages = (
        set(get_pipeline_stages(pipeline_type)) if pipeline_type
        else ALL_KNOWN_STAGES
    )
    if stage not in valid_stages:
        raise ValueError(
            f"Invalid stage: {stage!r} for pipeline {pipeline_type!r}. "
            f"Valid stages: {sorted(valid_stages)}"
        )

    # --- Gate enforcement (GI-4) ---
    # The pipeline manifest is the binding source of truth for whether a stage
    # gates on human approval; a caller may gate MORE strictly (e.g. a
    # manual_all checkpoint policy) but never less. A gated stage can only be
    # written "completed" with explicit evidence of approval
    # (human_approved=True). Skipping a gate is a hard error.
    #
    # Enforcement happens at write time only: pre-existing checkpoints written
    # before gating (or by hand) still read as completed — deliberate
    # back-compat so in-flight and legacy projects keep resuming.
    manifest_gate = _stage_requires_approval(pipeline_type, stage)
    gated = bool(manifest_gate) or human_approval_required
    if gated:
        human_approval_required = True
        if status == "completed" and not human_approved:
            gate_source = (
                f"human_approval_default: true in the {pipeline_type!r} manifest"
                if manifest_gate
                else "human_approval_required=True was passed by the caller"
            )
            raise CheckpointValidationError(
                f"GATE VIOLATION: stage {stage!r} requires human approval "
                f"({gate_source}) but status='completed' was written without "
                f"human_approved=True. Correct protocol: write "
                f"status='awaiting_human', present the artifact summary to the "
                f"user, END YOUR TURN, and only after the user approves "
                f"re-write with status='completed', human_approved=True."
            )

    # --- P0 review enforcement (short-drama v2.7 GATE-01) ---
    # The manifest already promised "a REJECT verdict is regenerated, never
    # accepted"; until now nothing enforced it, so a clip with no lipsync or a
    # female character voiced by a male track could still reach `completed`.
    # A P0 finding is not a judgement call to be weighed against a deadline:
    # the stage cannot enter its formal state while one exists.
    # Blocking is a property of the pipeline, not of finding severity alone:
    # AGENT_GUIDE keeps the reviewer advisory everywhere except where a manifest
    # declares blocking semantics. Applying it globally would freeze every other
    # pipeline the first time a reviewer writes a P0.
    p0 = _p0_review_findings(review) if _review_blocking(pipeline_type) else []
    if p0 and status == "completed":
        raise CheckpointValidationError(
            f"REVIEW VIOLATION: stage {stage!r} has {len(p0)} P0 finding(s) and "
            f"cannot be written as status='completed'. First P0: "
            f"{p0[0].get('issue') or p0[0].get('title') or p0[0]}. Fix or "
            f"regenerate, then re-review; P1 findings alone do not block."
        )

    # --- Artifact boundary gate (short-drama v2.7 GATE-02) ---
    # Checked here, not in the driver, because the driver only validates what it
    # executed itself: generating an asset by calling a tool directly used to
    # skip every check silently.
    if (
        status == "completed"
        and stage in _artifact_gate_stages(pipeline_type)
    ):
        from lib.artifact_gate import validate as _validate_artifacts

        report = _validate_artifacts(Path(pipeline_dir) / project_id, require_manifest=True)
        if report["blocking"]:
            first = report["blocking"][0]
            raise CheckpointValidationError(
                f"ARTIFACT VIOLATION: stage {stage!r} has "
                f"{len(report['blocking'])} unusable artifact(s). First: "
                f"{first.get('asset') or first.get('path') or '?'} — "
                f"{first.get('issue')} ({first.get('evidence') or 'no evidence'})"
            )

    # --- Reference breakdown gate (short-drama v2.9 OPEN-02) ---
    # An episode adapted from a benchmark must carry the breakdown card that
    # says what was borrowed, what was kept and which single variable changed.
    # It is conditional on purpose: an original episode with no
    # brief.reference_material is not asked for one. Write-time only — old
    # checkpoints are never re-judged, so reading them stays compatible.
    if (
        stage == "idea"
        and status in {"completed", "awaiting_human"}
        and isinstance(artifacts, dict)
        and _reference_breakdown_gate(pipeline_type)
    ):
        brief = artifacts.get("brief")
        reference_material = (
            brief.get("reference_material") if isinstance(brief, dict) else None
        )
        if isinstance(reference_material, list) and reference_material:
            if "reference_breakdown" not in artifacts:
                raise CheckpointValidationError(
                    "REFERENCE BREAKDOWN GATE: stage 'idea' declares "
                    f"reference_material ({len(reference_material)} entr"
                    f"{'y' if len(reference_material) == 1 else 'ies'}) but the "
                    "checkpoint carries no 'reference_breakdown' artifact. "
                    "Produce projects/<project-id>/artifacts/"
                    "reference_breakdown.json (schemas/artifacts/"
                    "reference_breakdown.schema.json) and attach it to the idea "
                    "checkpoint, or clear brief.reference_material for an "
                    "original episode."
                )

    # --- QA gate (CARD-QA-03) ---
    # A stage the manifest declares in qa_gate_stages cannot reach
    # "completed" without a QA report whose verdict is "pass". The gate
    # checks presence, verdict, and blocker consistency only; the judgement
    # itself belongs to the independent reviewer.
    qa_stages = _qa_gate_stages(pipeline_type)
    if status == "completed" and stage in qa_stages:
        required = qa_stages[stage]
        report = artifacts.get(required)
        if not isinstance(report, dict):
            raise CheckpointValidationError(
                f"QA GATE VIOLATION: stage {stage!r} requires a QA report "
                f"({required}) before it can be completed. Run the QA round "
                f"described in skills/meta/qa-gate.md and attach the report "
                f"as the {required!r} artifact."
            )
        verdict = report.get("verdict")
        blockers = report.get("blockers") or []
        if verdict != "pass" or blockers:
            first = blockers[0] if blockers else {}
            detail = (first.get("issue") if isinstance(first, dict) else str(first))
            raise CheckpointValidationError(
                f"QA GATE VIOLATION: stage {stage!r} QA verdict is "
                f"{verdict!r} with {len(blockers)} blocker(s). First: {detail}. "
                f"Fix the blockers and re-run the QA round (a fresh, "
                f"independent report is required - the author cannot certify "
                f"their own work)."
            )

    # --- Generation block gate (short-drama v2.7 GATE-05) ---
    # A scene plan that declares a generation block must have a block the
    # binding can render and beats that exactly consume it. Plans that declare
    # neither are legacy and stay valid; the skills require the fields for new
    # plans, so this gate cannot break a plan that predates the rule.
    if (
        status == "completed"
        and stage == "scene_plan"
        and _generation_block_gate(pipeline_type)
    ):
        from lib.generation_blocks import validate_scene_plan

        plan_path = Path(pipeline_dir) / project_id / "artifacts" / "scene_plan.json"
        if plan_path.is_file():
            try:
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CheckpointValidationError(
                    f"GENERATION BLOCK VIOLATION: scene_plan is unreadable ({exc})"
                ) from exc
            findings = validate_scene_plan(plan) if isinstance(plan, dict) else []
            if findings:
                first = findings[0]
                raise CheckpointValidationError(
                    f"GENERATION BLOCK VIOLATION: {len(findings)} problem(s). "
                    f"First: scene {first.get('scene')} — {first.get('issue')}"
                )

    # --- Review presence gate (CARD-T03) ---
    # Before this, a stage that requires a reviewer PASS could write
    # `completed` with review=None: the P0 gate below only inspected a payload
    # that was already present, so "no review at all" silently passed. The
    # manifest promises a PASS for stages declaring review_required; completed
    # without any review is the same violation as a P0 finding, not a legacy
    # shape to tolerate.
    if _review_required(pipeline_type, stage) and status == "completed":
        if review is None or (isinstance(review, dict) and not review):
            raise CheckpointValidationError(
                f"REVIEW VIOLATION: stage {stage!r} declares review_required and "
                f"cannot be written as status='completed' without a review "
                f"payload. Run the reviewer, fix any P0 findings, then pass the "
                f"review result to write_checkpoint()."
            )
        if not isinstance(review, dict):
            raise CheckpointValidationError(
                f"REVIEW VIOLATION: stage {stage!r} review must be a dict, got "
                f"{type(review).__name__}."
            )

    _enforce_stage_prerequisites(
        pipeline_dir,
        project_id,
        pipeline_type,
        stage,
        status,
    )

    # --- Scene invalidation (CARD-T22) ---
    # Persistence only: the scene_plan write records the graph state so the
    # assets stage knows which scenes it has to redo, and the assets write
    # records the stale findings as metadata. The decision to regenerate them
    # stays with the orchestrating agent (skills/pipelines/explainer).
    if pipeline_type:
        from lib.scene_invalidation import (
            pipeline_declares_invalidation,
            record_asset_manifest,
            stale_asset_findings,
            sync_pipeline_state,
        )

        if pipeline_declares_invalidation(pipeline_type):
            project_dir = Path(pipeline_dir) / project_id
            if stage == "scene_plan" and status in {"completed", "awaiting_human"}:
                plan = sync_pipeline_state(
                    project_id,
                    project_dir=project_dir,
                    scene_plan=artifacts.get("scene_plan"),
                    reason="scene_plan checkpoint written",
                )
                metadata = {**(metadata or {}), "scene_invalidation": plan}
            elif stage == "assets" and status in {"completed", "awaiting_human"}:
                manifest = artifacts.get("asset_manifest")
                # CARD-T22 persistence only: record the graph state and carry
                # the stale-scene findings as metadata. Whether to regenerate
                # them is an orchestration decision, made by the agent from
                # `python -m lib.scene_invalidation plan` — not here.
                findings = stale_asset_findings(project_dir, manifest)
                plan = record_asset_manifest(project_dir, manifest)
                plan = {**plan, "stale_findings": findings}
                metadata = {**(metadata or {}), "scene_invalidation": plan}
            elif stage in {"edit", "compose"} and status in {
                "completed", "awaiting_human"
            }:
                # The downstream stages that were re-run: recording them is
                # what lets the recompute set converge to empty once the work
                # is really done.
                plan = sync_pipeline_state(
                    project_id,
                    project_dir=project_dir,
                    edit_decisions=artifacts.get("edit_decisions"),
                    render_report=artifacts.get("render_report"),
                    reason=f"{stage} checkpoint written",
                )
                metadata = {**(metadata or {}), "scene_invalidation": plan}

    checkpoint = {
        "version": "1.0",
        "project_id": project_id,
        "pipeline_type": pipeline_type or "unknown",
        "stage": stage,
        "status": status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checkpoint_policy": checkpoint_policy,
        "human_approval_required": human_approval_required,
        "human_approved": human_approved,
        "artifacts": artifacts,
    }
    if style_playbook is not None:
        checkpoint["style_playbook"] = style_playbook
    if review is not None:
        checkpoint["review"] = review
    if cost_snapshot is not None:
        checkpoint["cost_snapshot"] = cost_snapshot
    if error is not None:
        checkpoint["error"] = error
    if metadata is not None:
        checkpoint["metadata"] = metadata
    if approval_ref is not None:
        checkpoint["approval_ref"] = approval_ref

    # Merge decision_log: if this checkpoint carries new decisions,
    # append them to the project-level decision log file, then write the
    # reference back into relevant artifacts so downstream consumers can find it.
    if "decision_log" in artifacts and isinstance(artifacts["decision_log"], dict):
        log_ref = str(_decision_log_path(pipeline_dir, project_id))

        # Write decision_log_ref into proposal_packet and render_report
        # artifacts if they are present in this checkpoint.
        for artifact_key in ("proposal_packet", "render_report"):
            if artifact_key in artifacts and isinstance(artifacts[artifact_key], dict):
                plan_or_top = artifacts[artifact_key]
                # proposal_packet stores it under production_plan
                if artifact_key == "proposal_packet":
                    plan = plan_or_top.get("production_plan")
                    if isinstance(plan, dict):
                        plan["decision_log_ref"] = log_ref
                else:
                    plan_or_top["decision_log_ref"] = log_ref

    validate_checkpoint(checkpoint)

    # Reject invalid stage/artifact payloads before persisting their decisions.
    if "decision_log" in artifacts and isinstance(artifacts["decision_log"], dict):
        _merge_decision_log(pipeline_dir, project_id, artifacts["decision_log"])

    path = _checkpoint_path(pipeline_dir, project_id, stage)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Serialize to a temp file first so a mid-write failure (disk full,
    # unserializable metadata) can never leave the stage with a truncated
    # current checkpoint; then archive the superseded file and swap in the
    # new one atomically. The temp name is unique per writer and the swap
    # happens under the state lock, so two sessions writing the same stage
    # cannot corrupt each other's scratch file or lose a history entry.
    with state_lock(path):
        # Preserve run history: a superseded completed/awaiting_human checkpoint
        # is copied to history/ (stage versioning, gate audit trail, replay).
        _archive_superseded_checkpoint(path, stage)
        atomic_write_json(path, checkpoint)

    return path


def read_checkpoint(
    pipeline_dir: Path, project_id: str, stage: str
) -> Optional[dict[str, Any]]:
    """Read a checkpoint file. Returns None if not found."""
    path = _checkpoint_path(pipeline_dir, project_id, stage)
    if not path.exists():
        return None
    with open(path, encoding="utf-8") as f:
        checkpoint = json.load(f)
    validate_checkpoint(checkpoint)
    return checkpoint


def get_latest_checkpoint(
    pipeline_dir: Path, project_id: str
) -> Optional[dict[str, Any]]:
    """Find the most recent checkpoint for a project (by file mtime)."""
    project_dir = pipeline_dir / project_id
    if not project_dir.exists():
        return None

    checkpoints = sorted(
        project_dir.glob("checkpoint_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not checkpoints:
        return None

    with open(checkpoints[0], encoding="utf-8") as f:
        checkpoint = json.load(f)
    validate_checkpoint(checkpoint)
    return checkpoint


def get_completed_stages(
    pipeline_dir: Path, project_id: str, pipeline_type: str | None = None
) -> list[str]:
    """Return list of stages that have a completed checkpoint.

    When pipeline_type is provided, only checks stages defined in that
    pipeline's manifest and requires their recorded pipeline_type to match —
    preventing false positives from a previous pipeline's shared stages.
    """
    stages_to_check = get_pipeline_stages(pipeline_type)
    completed = []
    for stage in stages_to_check:
        cp = read_checkpoint(pipeline_dir, project_id, stage)
        if (
            cp
            and cp.get("status") == "completed"
            and (pipeline_type is None or cp.get("pipeline_type") == pipeline_type)
        ):
            completed.append(stage)
    return completed


def get_next_stage(
    pipeline_dir: Path, project_id: str, pipeline_type: str | None = None
) -> Optional[str]:
    """Determine the next stage to run based on completed checkpoints.

    Uses pipeline-specific stage order so that pipelines with different
    stage sequences (e.g. cinematic vs explainer) progress correctly.
    """
    stages = get_pipeline_stages(pipeline_type) if pipeline_type else STAGES
    completed = set(get_completed_stages(pipeline_dir, project_id, pipeline_type))
    for stage in stages:
        if stage not in completed:
            return stage
    return None
