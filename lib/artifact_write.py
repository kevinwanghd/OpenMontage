"""Write-time acceptance for project artifacts (CARD-T13).

The deterministic checks used to live at the *stage completion* gate: an
artifact could be written to disk, worked against for two more stages, and
only discovered at the gate — or never, when the stage was not gated at all.
This module moves them to the moment the artifact is written:

* **schema** — the artifact must match its canonical schema
  (``schemas/artifacts/<name>.schema.json``);
* **reference** — the ids the artifact points at must exist (an asset's
  ``scene_id`` must be a scene or shot of the scene plan, a scene's
  ``script_section_id`` must be a section of the script);
* **sha256** — the produced file must match the hash recorded for it;
* **voice_id / character_id** — a dialogue asset must use the voice its
  character card registers.

``write_artifact`` refuses to write an artifact that fails. The completion
gate (:mod:`lib.artifact_gate`) keeps running: it is the second line of
defence, not the only one.

CARD-T22 wires the scene invalidation into this path as persistence only:
writing a ``scene_plan`` records the plan in the invalidation graph (so the
assets stage knows which scenes it has to redo), and a manifest that reuses
the assets of a stale scene is reported as a **warning**. The decision to
regenerate those scenes (or to keep them) stays in the orchestrating agent
layer, which queries the graph through ``python -m lib.scene_invalidation``.

The write-time path is deliberately *additive* to the gate:

* the reference checks live here only, so an old project that references an
  unknown scene is not blocked at completion by a rule it never met;
* the gate's own scope (provenance, hashes, voice identity) is reused through
  :func:`lib.artifact_gate.validate_manifest_payload`, so both paths apply the
  same rules.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import jsonschema

from lib.artifact_gate import validate_manifest_payload
from schemas.artifacts import validate_artifact

ARTIFACTS_DIRNAME = "artifacts"


class ArtifactWriteError(ValueError):
    """Raised when an artifact fails its write-time checks."""

    def __init__(self, artifact: str, findings: list[dict[str, Any]]):
        self.artifact = artifact
        self.findings = findings
        first = findings[0] if findings else {}
        detail = "; ".join(
            str(finding.get("issue") or finding) for finding in findings[:3]
        )
        super().__init__(
            f"ARTIFACT VIOLATION: {artifact!r} failed {len(findings)} write-time "
            f"check(s): {detail}"
        )


def _load_json(path: Path) -> Optional[Any]:
    # risk:swallowed-exception reason:"a corrupt artifact file must not crash the writer; the caller reports it as an unreadable reference instead" owner:@kevinwanghd reviewed:2026-12-10
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _known_unit_ids(project_dir: Path) -> Optional[set[str]]:
    """Scene and shot ids of the project, or ``None`` when unknown.

    ``None`` means "cannot judge": the plan is missing or unreadable, and a
    missing reference is not evidence of a broken one.
    """
    plan = _load_json(project_dir / ARTIFACTS_DIRNAME / "scene_plan.json")
    if not isinstance(plan, dict):
        return None
    ids: set[str] = set()
    for scene in plan.get("scenes") or []:
        if isinstance(scene, dict) and scene.get("id"):
            ids.add(str(scene["id"]))
    for shot in plan.get("shots") or []:
        if isinstance(shot, dict) and shot.get("shot_id"):
            ids.add(str(shot["shot_id"]))
    return ids or None


def _known_section_ids(project_dir: Path) -> Optional[set[str]]:
    """Script section ids, or ``None`` when the script cannot be read."""
    script = _load_json(project_dir / ARTIFACTS_DIRNAME / "script.json")
    if not isinstance(script, dict):
        return None
    ids = {
        str(section["id"])
        for section in script.get("sections") or []
        if isinstance(section, dict) and section.get("id")
    }
    return ids or None


def check_schema(artifact_name: str, payload: Any) -> list[dict[str, Any]]:
    """Schema findings for one artifact payload."""
    try:
        validate_artifact(artifact_name, payload)
    except FileNotFoundError:
        # No canonical schema for this artifact name: nothing to enforce.
        return []
    except jsonschema.ValidationError as exc:
        return [{
            "issue": f"artifact does not match the {artifact_name} schema",
            "severity": "P0",
            "evidence": exc.message,
            "fix": f"fix the payload, then write artifacts/{artifact_name}.json again",
        }]
    except Exception as exc:
        # risk:swallowed-exception reason:"an unreadable schema must not block a write on a guess; the payload is reported as unchecked" owner:@kevinwanghd reviewed:2026-12-10
        return [{
            "issue": f"schema for {artifact_name} could not be loaded",
            "severity": "P1",
            "evidence": str(exc),
            "fix": "repair the schema file, then re-validate the artifact",
        }]
    return []


def check_references(
    project_dir: Path | str,
    artifact_name: str,
    payload: Any,
) -> list[dict[str, Any]]:
    """Reference-integrity findings for one artifact payload."""
    project_dir = Path(project_dir)
    if not isinstance(payload, dict):
        return []
    findings: list[dict[str, Any]] = []

    if artifact_name == "asset_manifest":
        known = _known_unit_ids(project_dir)
        if known is not None:
            for asset in payload.get("assets") or []:
                if not isinstance(asset, dict):
                    continue
                scene_id = str(asset.get("scene_id") or "")
                if scene_id and scene_id not in known:
                    findings.append({
                        "asset": str(asset.get("id") or "?"),
                        "issue": "asset references a scene or shot that does not exist",
                        "evidence": f"scene_id={scene_id}",
                        "severity": "P0",
                        "fix": "point the asset at a scene/shot of the scene plan, "
                               "or fix the scene plan",
                    })
    elif artifact_name == "scene_plan":
        known_sections = _known_section_ids(project_dir)
        if known_sections is not None:
            for scene in payload.get("scenes") or []:
                if not isinstance(scene, dict):
                    continue
                section_id = str(scene.get("script_section_id") or "")
                if section_id and section_id not in known_sections:
                    findings.append({
                        "scene": str(scene.get("id") or "?"),
                        "issue": "scene references a script section that does not exist",
                        "evidence": f"script_section_id={section_id}",
                        "severity": "P0",
                        "fix": "point the scene at a section of the script, or fix the script",
                    })
    return findings


def validate_payload(
    project_dir: Path | str,
    artifact_name: str,
    payload: Any,
) -> dict[str, list[dict[str, Any]]]:
    """Run every write-time check for one artifact payload.

    Returns ``{"blocking": [...], "warnings": [...]}`` in the same shape the
    completion gate uses, so a caller can merge the two reports.
    """
    project_dir = Path(project_dir)
    blocking = check_schema(artifact_name, payload)
    blocking.extend(check_references(project_dir, artifact_name, payload))
    warnings: list[dict[str, Any]] = []

    if artifact_name == "asset_manifest":
        report = validate_manifest_payload(project_dir, payload)
        blocking.extend(report["blocking"])
        warnings.extend(report["warnings"])
        # CARD-T22: stale-scene detection is advisory here. The decision to
        # regenerate or to keep the assets belongs to the orchestrating agent
        # (skills/pipelines/explainer), which reads `python -m
        # lib.scene_invalidation plan`; this layer only reports the graph
        # state and persists what was written.
        warnings.extend(_stale_asset_findings(project_dir, payload))

    return {"blocking": blocking, "warnings": warnings}


def _stale_asset_findings(
    project_dir: Path | str, payload: Any
) -> list[dict[str, Any]]:
    """Stale-asset findings for a manifest (CARD-T22).

    Empty unless the project runs a pipeline that declares the invalidation
    wiring (``scene_invalidation: true`` in the manifest).
    """
    from lib.scene_invalidation import invalidation_enabled, stale_asset_findings

    if not invalidation_enabled(project_dir):
        return []
    return stale_asset_findings(project_dir, payload)


def _record_write(project_dir: Path, artifact_name: str, payload: Any) -> None:
    """Mirror a written artifact into the invalidation graph (CARD-T22).

    * ``scene_plan`` — the plan is the upstream of every asset: recording it
      here is what makes "this scene changed" visible to the assets stage.
    * ``asset_manifest`` — the assets that were really produced replace the
      stale ones in the graph.
    * ``edit_decisions`` / ``render_report`` — the downstream stages that were
      re-run: recording them is what lets the recompute set converge to empty
      once the work is really done.
    """
    from lib.scene_invalidation import (
        invalidation_enabled,
        record_asset_manifest,
        sync_pipeline_state,
    )

    if not invalidation_enabled(project_dir):
        return
    if artifact_name == "scene_plan" and isinstance(payload, dict):
        sync_pipeline_state(
            project_dir.name,
            project_dir=project_dir,
            scene_plan=payload,
            reason="scene_plan written",
        )
    elif artifact_name == "asset_manifest":
        record_asset_manifest(project_dir, payload)
    elif artifact_name in {"edit_decisions", "render_report"}:
        sync_pipeline_state(
            project_dir.name,
            project_dir=project_dir,
            edit_decisions=payload if artifact_name == "edit_decisions" else None,
            render_report=payload if artifact_name == "render_report" else None,
            reason=f"{artifact_name} written",
        )


def artifact_path(project_dir: Path | str, artifact_name: str) -> Path:
    """Where an artifact lives inside its project."""
    return Path(project_dir) / ARTIFACTS_DIRNAME / f"{artifact_name}.json"


def write_artifact(
    project_dir: Path | str,
    artifact_name: str,
    payload: Any,
    *,
    strict: bool = True,
) -> Path:
    """Validate an artifact and write it into the project.

    Raises :class:`ArtifactWriteError` when a blocking finding exists and
    ``strict`` is on. With ``strict`` off the artifact is written anyway and
    the findings are returned, which is only for callers that must not fail
    the run (a repair path, a fixture).
    """
    project_dir = Path(project_dir)
    report = validate_payload(project_dir, artifact_name, payload)
    if report["blocking"] and strict:
        raise ArtifactWriteError(artifact_name, report["blocking"])

    path = artifact_path(project_dir, artifact_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    _record_write(project_dir, artifact_name, payload)
    return path


__all__ = [
    "ARTIFACTS_DIRNAME",
    "ArtifactWriteError",
    "artifact_path",
    "check_references",
    "check_schema",
    "validate_payload",
    "write_artifact",
]
