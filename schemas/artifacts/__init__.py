"""Artifact schema loading and validation utilities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema

SCHEMA_DIR = Path(__file__).parent

ARTIFACT_NAMES = [
    "research_brief",
    "proposal_packet",
    "brief",
    "director_brief",
    "script",
    "character_design",
    "rig_plan",
    "pose_library",
    "scene_plan",
    "action_timeline",
    "asset_manifest",
    "edit_decisions",
    "render_report",
    "publish_log",
    "review",
    "cost_log",
    "decision_log",
    "source_media_review",
    "final_review",
    "character_qa_report",
    "video_analysis_brief",
    "reference_breakdown",
    "performance_review",
]


def _validate_reference_breakdown_semantics(data: dict[str, Any]) -> None:
    """Cross-field rules JSON Schema cannot express (v2.9 OPEN-01).

    * ``nodes[].id`` must be unique — a duplicated id makes a change's target
      ambiguous;
    * every ``changes[].node`` must reference an id that exists in ``nodes[]``
      — a change aimed at a node nobody declared is an untraceable edit.

    Raises :class:`jsonschema.ValidationError` so every caller that already
    treats schema failures as blocking (``lib.artifact_write.check_schema``,
    ``lib.checkpoint._validate_artifacts_for_stage``) keeps working unchanged.
    """
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        return

    ids = [
        node["id"]
        for node in nodes
        if isinstance(node, dict) and isinstance(node.get("id"), str)
    ]
    duplicates = sorted({node_id for node_id in ids if ids.count(node_id) > 1})
    if duplicates:
        raise jsonschema.ValidationError(
            "reference_breakdown.nodes ids must be unique; duplicated: "
            f"{duplicates}"
        )

    known = set(ids)
    changes = data.get("changes")
    if not isinstance(changes, list):
        return
    for index, change in enumerate(changes):
        if not isinstance(change, dict):
            continue
        node_id = change.get("node")
        if isinstance(node_id, str) and node_id not in known:
            raise jsonschema.ValidationError(
                f"reference_breakdown.changes[{index}].node {node_id!r} does not "
                f"reference any nodes[].id (known ids: {sorted(known)})"
            )


#: Artifacts whose schema passes but whose cross-field semantics still need a
#: controlled check. Keyed by artifact name so the branch can never fire for an
#: artifact that did not opt in.
SEMANTIC_VALIDATORS = {
    "reference_breakdown": _validate_reference_breakdown_semantics,
}


def load_schema(name: str) -> dict:
    """Load a JSON schema by artifact name."""
    path = SCHEMA_DIR / f"{name}.schema.json"
    if not path.exists():
        raise FileNotFoundError(f"Schema not found: {path}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def validate_artifact(name: str, data: dict[str, Any]) -> None:
    """Validate artifact data against its schema. Raises on failure.

    A registered semantic validator runs after the schema passes, so an
    artifact is only accepted when both the shape and the cross-field rules
    hold.
    """
    schema = load_schema(name)
    jsonschema.validate(instance=data, schema=schema)
    semantic_validator = SEMANTIC_VALIDATORS.get(name)
    if semantic_validator is not None:
        semantic_validator(data)


def list_schemas() -> list[str]:
    """List all available artifact schema names."""
    return [p.stem.replace(".schema", "") for p in SCHEMA_DIR.glob("*.schema.json")]
