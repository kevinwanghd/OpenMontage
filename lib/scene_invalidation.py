"""Scene-level invalidation wired into the production write path (CARD-T22).

:mod:`lib.invalidation` already knows *how* to compute "this scene changed, so
this scene and its downstream must be recomputed" — but nothing in a real run
ever asked it. This module is the production wiring: it turns the canonical
artifacts of a project into that answer, at the moment the pipeline writes
them, so a re-run of the ``assets`` stage knows which scenes it must redo.

The contract it implements (PRD §S4, CARD-T22):

* the ``scene_plan`` write path records the plan into the invalidation graph;
* every scene whose own content changed is marked, and only its own asset unit
  plus the downstream stages (``edit``, ``compose``) go stale;
* sibling scenes keep their assets — they are *not* invalidated and must not
  be regenerated;
* the ``asset_manifest`` write path reports a manifest that reuses the assets
  of a stale scene as a warning and records the findings; the decision to
  regenerate (or a human ``accept``) stays in the agent/skill layer;
* the ``edit`` and ``compose`` stages clear their own units when they run
  again, so the recompute set converges to empty once the work is done.

Where it plugs in (production path, not a side script):

* :func:`lib.artifact_write.write_artifact` — ``scene_plan`` is recorded
  after it is written, ``asset_manifest`` is checked before it is written,
  ``edit_decisions`` / ``render_report`` refresh their units;
* :func:`lib.checkpoint.write_checkpoint` — the ``scene_plan`` checkpoint
  records the plan, the ``assets`` checkpoint checks and records the manifest,
  the ``edit`` / ``compose`` checkpoints refresh their units.

The wiring is opt-in per pipeline: a manifest declares
``scene_invalidation: true`` (``pipeline_defs/animated-explainer.yaml``). A
project whose pipeline does not declare it behaves exactly as before.

Python stays a tool here (AGENT_GUIDE): it computes and persists *what* is
stale; the agent decides *what to do about it* (regenerate the stale scenes,
reuse the rest).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

from lib.invalidation import (
    PIPELINE_SCOPE,
    PipelineInvalidation,
    content_version,
    map_pipeline_nodes,
)
from lib.paths import PROJECTS_DIR
from lib.state_file import atomic_write_json, state_lock

#: Manifest key that turns the invalidation wiring on for a pipeline.
MANIFEST_KEY = "scene_invalidation"

#: State file (inside the pipeline scope of a project) holding the snapshot of
#: the assets that went stale, so the write path can prove whether they were
#: regenerated or reused.
STALE_ASSETS_FILENAME = "stale_assets.json"

LOGGER = logging.getLogger(__name__)

#: Canonical artifacts the invalidation graph is built from.
GRAPH_ARTIFACTS = (
    "script", "scene_plan", "asset_manifest", "edit_decisions", "render_report",
)


# ---------------------------------------------------------------------------
# enabling
# ---------------------------------------------------------------------------

def pipeline_declares_invalidation(pipeline_type: Optional[str]) -> bool:
    """Whether the pipeline manifest opts into the invalidation wiring."""
    if not pipeline_type or pipeline_type == "unknown":
        return False
    try:
        from lib.pipeline_loader import load_pipeline_readonly

        manifest = load_pipeline_readonly(pipeline_type)
    except FileNotFoundError:
        return False
    except Exception as exc:
        # A manifest that cannot be read must not change the behaviour of a
        # running project, but it must not disappear silently either: the
        # operator needs to know the wiring is off.
        LOGGER.warning(
            "scene invalidation stays off for pipeline %r: manifest unreadable (%s)",
            pipeline_type,
            exc,
        )
        return False
    return manifest.get(MANIFEST_KEY) is True


def project_pipeline_type(project_dir: Path | str) -> Optional[str]:
    """The pipeline type recorded in the project's marker file."""
    marker = Path(project_dir) / "project.json"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        LOGGER.warning("cannot read %s; pipeline type unknown: %s", marker, exc)
        return None
    if isinstance(data, dict):
        value = data.get("pipeline_type")
        if isinstance(value, str) and value:
            return value
    return None


def invalidation_enabled(project_dir: Path | str) -> bool:
    """Whether this project runs a pipeline that declares the wiring."""
    return pipeline_declares_invalidation(project_pipeline_type(project_dir))


# ---------------------------------------------------------------------------
# project artifacts
# ---------------------------------------------------------------------------

def _load_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        LOGGER.warning("cannot read %s; treating it as absent: %s", path, exc)
        return None


def _checkpoint_artifact(project_dir: Path, artifact_name: str) -> Optional[Any]:
    """Read one canonical artifact out of the stage checkpoints."""
    from lib.checkpoint import CANONICAL_STAGE_ARTIFACTS

    for stage, name in CANONICAL_STAGE_ARTIFACTS.items():
        if name != artifact_name:
            continue
        data = _load_json(project_dir / f"checkpoint_{stage}.json")
        if not isinstance(data, dict):
            return None
        payload = (data.get("artifacts") or {}).get(artifact_name)
        if isinstance(payload, str):
            candidate = Path(payload)
            if not candidate.is_absolute():
                candidate = project_dir / candidate
            return _load_json(candidate)
        if isinstance(payload, dict):
            return payload
    return None


def load_project_artifacts(project_dir: Path | str) -> dict[str, Any]:
    """Canonical artifacts of a project.

    ``artifacts/<name>.json`` wins (it is what the write path produces); a
    checkpoint payload is the fallback for projects whose artifact files were
    never written to disk.
    """
    project_dir = Path(project_dir)
    out: dict[str, Any] = {}
    for name in GRAPH_ARTIFACTS:
        data = _load_json(project_dir / "artifacts" / f"{name}.json")
        if not isinstance(data, dict):
            data = _checkpoint_artifact(project_dir, name)
        if isinstance(data, dict):
            out[name] = data
    return out


# ---------------------------------------------------------------------------
# stale-asset snapshot (what was there when a scene went stale)
# ---------------------------------------------------------------------------

def _state_path(project_dir: Path | str) -> Path:
    return Path(project_dir) / PIPELINE_SCOPE / STALE_ASSETS_FILENAME


def _read_state(project_dir: Path | str) -> dict[str, Any]:
    data = _load_json(_state_path(project_dir))
    if not isinstance(data, dict):
        return {"version": "1.0", "scenes": {}, "accepted": {}}
    data.setdefault("version", "1.0")
    data.setdefault("scenes", {})
    data.setdefault("accepted", {})
    return data


def _write_state(project_dir: Path | str, state: dict[str, Any]) -> Path:
    path = _state_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, state)
    return path


def _file_sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except FileNotFoundError:
        return None
    except OSError as exc:
        LOGGER.warning("cannot hash %s; treating it as changed: %s", path, exc)
        return None


def _manifest_entries_for_scene(
    manifest: Optional[dict[str, Any]], scene_id: str
) -> list[dict[str, Any]]:
    if not isinstance(manifest, dict):
        return []
    out = []
    for asset in manifest.get("assets") or []:
        if isinstance(asset, dict) and str(asset.get("scene_id") or "") == scene_id:
            out.append(asset)
    return out


def _snapshot_scene(
    project_dir: Path,
    scene_id: str,
    manifest: Optional[dict[str, Any]],
    reason: str,
    cause: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Remember the assets a scene had when it went stale."""
    entries = _manifest_entries_for_scene(manifest, scene_id)
    file_hashes: dict[str, str] = {}
    for entry in entries:
        rel = str(entry.get("path") or "")
        if not rel:
            continue
        digest = _file_sha256(project_dir / rel)
        if digest:
            file_hashes[rel] = digest
    from datetime import datetime, timezone

    return {
        "stale_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "cause": cause or {},
        "assets": entries,
        "file_hashes": file_hashes,
    }


def accept_stale_reuse(
    project_id: str,
    scene_ids: Iterable[str],
    reason: str,
    *,
    project_dir: Path | str | None = None,
    projects_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Record that keeping a stale scene's assets was decided on purpose.

    The write path refuses a manifest that reuses the assets of a stale scene.
    When a human explicitly decided to keep them (the prompt changed, the
    picture did not have to), that decision is recorded here instead of being
    smuggled past the gate.
    """
    if not reason.strip():
        raise ValueError("accept_stale_reuse needs a reason")
    project_dir = Path(project_dir) if project_dir else Path(projects_dir or PROJECTS_DIR) / project_id
    with state_lock(_state_path(project_dir)):
        state = _read_state(project_dir)
        from datetime import datetime, timezone

        for scene_id in scene_ids:
            state["accepted"][str(scene_id)] = {
                "reason": reason,
                "at": datetime.now(timezone.utc).isoformat(),
            }
        _write_state(project_dir, state)
    return {"project": project_id, "accepted": sorted(str(s) for s in scene_ids),
            "reason": reason}


# ---------------------------------------------------------------------------
# the recompute plan
# ---------------------------------------------------------------------------

def _resolve_project(
    project_id: Optional[str],
    project_dir: Optional[Path | str],
    projects_dir: Optional[Path | str],
) -> tuple[str, Path, Path]:
    """Return ``(project_id, project_dir, projects_dir)``."""
    if project_dir is not None:
        project_dir = Path(project_dir)
        pid = project_id or project_dir.name
        base = Path(projects_dir) if projects_dir is not None else project_dir.parent
        return pid, project_dir, base
    base = Path(projects_dir or PROJECTS_DIR)
    pid = project_id or ""
    return pid, base / pid, base


def _asset_file_hashes(
    project_dir: Path, entries: Iterable[dict[str, Any]]
) -> dict[str, str]:
    """Content hash of every file an asset unit points at."""
    hashes: dict[str, str] = {}
    for entry in entries:
        rel = str(entry.get("path") or "")
        if not rel:
            continue
        digest = _file_sha256(project_dir / rel)
        if digest:
            hashes[rel] = digest
    return hashes


def _manifest_entries_by_scene(
    manifest: Optional[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(manifest, dict):
        return grouped
    for asset in manifest.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        grouped.setdefault(str(asset.get("scene_id") or "general"), []).append(asset)
    return grouped


def _was_written_again(node_id: str, written: dict[str, bool]) -> bool:
    """Whether the stage behind this node just wrote a *new* artifact.

    An asset node is deliberately excluded: writing the same manifest again
    proves nothing about the files, and CARD-T22 now lets a stale manifest be
    persisted (the agent decides whether to regenerate). A regenerated scene
    changes the file hashes, which is caught by the content-change branch; a
    byte-identical re-run keeps the stale mark until a human accepts it.
    """
    if node_id.startswith("assets:"):
        return False
    artifact = {
        "edit": "edit_decisions",
        "compose": "render_report",
    }.get(node_id)
    if artifact is None:
        return False
    return written.get(artifact, False)


def _version_id(log: Any, node_id: str, payload: dict[str, Any]) -> str:
    """A version identifier that is unique for this registration.

    The content hash identifies the *content*; the identifier identifies the
    *registration*. They cannot be the same string: staleness is recorded per
    (node, version), so a stage that was invalidated and then re-ran with the
    same content would keep the stale mark of the run before it. Every
    registration therefore gets its own identifier.
    """
    content_hash = content_version(payload)
    used = {nv.version for nv in log.versions().get(node_id, [])}
    if content_hash not in used:
        return content_hash
    suffix = 2
    while f"{content_hash}#{suffix}" in used:
        suffix += 1
    return f"{content_hash}#{suffix}"


def _upstream_first(
    changed: list[tuple[str, str, dict[str, Any], str]],
    edges: list[tuple[str, str]],
) -> list[tuple[str, str, dict[str, Any], str]]:
    """Order the changed nodes so an upstream change is invalidated first.

    Invalidating a node marks its *dependents* stale. When several nodes
    changed in the same sync, the upstream one has to be invalidated first —
    otherwise the downstream refresh (a new version) would be undone by the
    upstream invalidation that marks it stale again.
    """
    upstream_of: dict[str, set[str]] = {}
    for upstream, downstream in edges:
        upstream_of.setdefault(downstream, set()).add(upstream)

    def depth(node_id: str, seen: frozenset[str] = frozenset()) -> int:
        parents = upstream_of.get(node_id) or set()
        if node_id in seen or not parents:
            return 0
        return 1 + max(depth(p, seen | {node_id}) for p in parents)

    return [
        item for _, item in sorted(
            enumerate(changed),
            key=lambda pair: (depth(pair[1][0]), pair[0]),
        )
    ]


def sync_pipeline_state(
    project_id: str,
    *,
    project_dir: Path | str | None = None,
    projects_dir: Path | str | None = None,
    script: Optional[dict[str, Any]] = None,
    scene_plan: Optional[dict[str, Any]] = None,
    asset_manifest: Optional[dict[str, Any]] = None,
    edit_decisions: Optional[dict[str, Any]] = None,
    render_report: Optional[dict[str, Any]] = None,
    reason: str = "scene_plan rewritten",
) -> dict[str, Any]:
    """Mirror the project's canonical artifacts into the invalidation graph.

    A node whose content changed is re-versioned and its dependents go stale.
    The returned plan names the scenes that have to be recomputed, the scenes
    whose assets stay valid, and the scenes that were recomputed in this very
    sync.
    """
    pid, resolved_dir, base = _resolve_project(project_id, project_dir, projects_dir)
    on_disk = load_project_artifacts(resolved_dir)
    # An artifact the caller passes in was just written by that stage; an
    # artifact that is only read from disk was not. The difference decides
    # whether a stale node may be refreshed (see below).
    written = {
        "scene_plan": scene_plan is not None,
        "asset_manifest": asset_manifest is not None,
        "edit_decisions": edit_decisions is not None,
        "render_report": render_report is not None,
    }
    script = script if script is not None else on_disk.get("script")
    scene_plan = scene_plan if scene_plan is not None else on_disk.get("scene_plan")
    asset_manifest = (
        asset_manifest if asset_manifest is not None else on_disk.get("asset_manifest")
    )
    edit_decisions = (
        edit_decisions if edit_decisions is not None else on_disk.get("edit_decisions")
    )
    render_report = (
        render_report if render_report is not None else on_disk.get("render_report")
    )

    nodes, edges = map_pipeline_nodes(
        script, scene_plan, asset_manifest, edit_decisions, render_report,
    )
    # An asset unit is the *files* of a scene, not only the manifest rows that
    # point at them: an asset regenerated in place (same path, new content)
    # must count as a change, or the scene would stay stale forever.
    entries_by_scene = _manifest_entries_by_scene(asset_manifest)
    for node_id, spec in nodes.items():
        if not node_id.startswith("assets:"):
            continue
        scene_id = node_id.split(":", 1)[1]
        spec["payload"] = {
            **spec["payload"],
            "file_hashes": _asset_file_hashes(
                resolved_dir, entries_by_scene.get(scene_id, [])),
        }
    # The whole-piece stages carry no per-scene content, so their node payload
    # would never change: a re-run of the edit or the compose stage could not
    # be told apart from the run before it, and the stage would stay stale
    # forever. Hashing the artifact into the payload gives the re-run a new
    # version — the recompute set then converges to empty.
    for node_id, artifact in (("edit", edit_decisions),
                              ("compose", render_report)):
        if node_id in nodes and artifact is not None:
            spec = nodes[node_id]
            spec["payload"] = {
                **spec["payload"],
                "content_version": content_version(artifact),
            }
    pipe = PipelineInvalidation(pid, projects_dir=base)
    current = pipe.log.current()

    changed: list[tuple[str, str, dict[str, Any], str]] = []
    for node_id, spec in nodes.items():
        existing = current.get(node_id)
        if existing is None:
            version = _version_id(pipe.log, node_id, spec["payload"])
            pipe.log.register_node(node_id, spec["kind"], version=version,
                                   payload=spec["payload"])
        elif content_version(existing.payload) != content_version(spec["payload"]):
            # The content changed: the node gets a new version and its
            # dependents go stale. The *content* decides, not the version
            # string — an unchanged artifact must not churn the graph.
            version = _version_id(pipe.log, node_id, spec["payload"])
            changed.append((node_id, spec["kind"], spec["payload"], version))
        elif existing.stale and _was_written_again(node_id, written):
            # The stage ran again and wrote its artifact, but the artifact
            # came out the same. The node is current again — otherwise the
            # recompute set would never converge to empty.
            version = _version_id(pipe.log, node_id, spec["payload"])
            changed.append((node_id, spec["kind"], spec["payload"], version))

    # Edges before invalidation: the dependents of a changed node are only
    # known once the graph knows the edges.
    for upstream, downstream in edges:
        pipe.log.add_dependency(upstream, downstream)

    changed_scenes: list[str] = []
    changed_asset_scenes: list[str] = []
    for node_id, kind, payload, version in _upstream_first(changed, edges):
        pipe.log.invalidate(node_id, new_version=version, reason=reason,
                            payload=payload)
        if node_id.startswith("scene:"):
            changed_scenes.append(node_id.split(":", 1)[1])
        elif node_id.startswith("assets:"):
            changed_asset_scenes.append(node_id.split(":", 1)[1])

    stale = pipe.log.stale_nodes()
    stale_scenes = sorted({
        node_id.split(":", 1)[1]
        for node_id in stale
        if node_id.startswith(("scene:", "assets:"))
    })
    all_scenes = sorted({
        str(nv.payload.get("scene_id") or node_id.split(":", 1)[1])
        for node_id, nv in pipe.log.current().items()
        if node_id.startswith("scene:")
    })
    recompute_units = sorted(stale.keys())

    # Keep the snapshot in step with reality: a scene that just got fresh
    # assets is no longer waiting for a recompute. Read-modify-write under
    # the state lock, so two sessions cannot lose each other's snapshot.
    state_path = _state_path(resolved_dir)
    with state_lock(state_path):
        state = _read_state(resolved_dir)
        before = json.dumps(state, sort_keys=True)
        for scene_id in changed_asset_scenes:
            state["scenes"].pop(scene_id, None)
        for scene_id in stale_scenes:
            if scene_id in state["scenes"]:
                continue
            state["scenes"][scene_id] = _snapshot_scene(
                resolved_dir, scene_id, asset_manifest, reason,
            )
        if json.dumps(state, sort_keys=True) != before:
            _write_state(resolved_dir, state)

    plan = {
        "project": pid,
        "reason": reason,
        "changed_scenes": sorted(changed_scenes),
        "changed_asset_scenes": sorted(changed_asset_scenes),
        "stale_scenes": stale_scenes,
        "recompute_scenes": stale_scenes,
        "recompute_units": recompute_units,
        "retained_scenes": [s for s in all_scenes if s not in stale_scenes],
        "recomputed_scenes": sorted(changed_asset_scenes),
        "nodes": sorted(nodes),
        "changed_nodes": sorted(node_id for node_id, *_ in changed),
    }
    pipe.log.record_event(
        "recompute_plan",
        reason=reason,
        changed_scenes=plan["changed_scenes"],
        stale_scenes=plan["stale_scenes"],
        recompute_units=plan["recompute_units"],
        retained_scenes=plan["retained_scenes"],
        recomputed_scenes=plan["recomputed_scenes"],
    )
    return plan


def asset_recompute_plan(
    project_id: str,
    *,
    project_dir: Path | str | None = None,
    projects_dir: Path | str | None = None,
) -> dict[str, Any]:
    """The code entry the assets stage calls before it generates anything.

    Returns the scenes whose assets must be regenerated and the scenes whose
    assets stay valid. Safe to call on a project that was never invalidated:
    everything is then "retained" and nothing has to be recomputed.
    """
    return sync_pipeline_state(
        project_id,
        project_dir=project_dir,
        projects_dir=projects_dir,
        reason="assets stage recompute plan",
    )


# ---------------------------------------------------------------------------
# write-time check: no stale asset may be reused silently
# ---------------------------------------------------------------------------

def stale_asset_findings(
    project_dir: Path | str,
    payload: Any,
) -> list[dict[str, Any]]:
    """Findings for an asset manifest that reuses the assets of a stale scene.

    A scene is only reported when the manifest carries *the same* assets as
    when the scene went stale and the files behind them are unchanged — that
    is the proof that nothing was regenerated.
    """
    project_dir = Path(project_dir)
    if not isinstance(payload, dict):
        return []
    state = _read_state(project_dir)
    scenes = state.get("scenes") or {}
    accepted = state.get("accepted") or {}
    findings: list[dict[str, Any]] = []
    for scene_id, snapshot in sorted(scenes.items()):
        if not isinstance(snapshot, dict):
            continue
        if scene_id in accepted:
            continue
        old_entries = snapshot.get("assets") or []
        if not old_entries:
            continue
        new_entries = _manifest_entries_for_scene(payload, scene_id)
        if not new_entries:
            continue
        if json.dumps(new_entries, sort_keys=True) != json.dumps(
            old_entries, sort_keys=True
        ):
            continue  # the manifest carries different assets: regenerated
        file_hashes = snapshot.get("file_hashes") or {}
        regenerated = False
        for rel, digest in file_hashes.items():
            current = _file_sha256(project_dir / rel)
            if current is not None and current != digest:
                regenerated = True
                break
        if regenerated:
            continue  # the file behind the asset changed: regenerated in place
        findings.append({
            "issue": "asset manifest reuses the assets of a stale scene",
            "severity": "P0",
            "scene_id": scene_id,
            "evidence": (
                f"scene '{scene_id}' was invalidated ({snapshot.get('reason')}) "
                f"and its assets are unchanged on disk"
            ),
            "fix": (
                f"regenerate the assets of scene '{scene_id}', or record the "
                f"decision to keep them: python -m lib.scene_invalidation accept "
                f"--project <id> --scene {scene_id} --reason \"<why>\""
            ),
        })
    return findings


def record_asset_manifest(
    project_dir: Path | str,
    payload: Any,
    *,
    project_id: Optional[str] = None,
    projects_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Record the manifest that was just written into the invalidation graph."""
    pid, resolved_dir, base = _resolve_project(project_id, project_dir, projects_dir)
    manifest = payload if isinstance(payload, dict) else None
    return sync_pipeline_state(
        pid,
        project_dir=resolved_dir,
        projects_dir=base,
        asset_manifest=manifest,
        reason="asset manifest written",
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_plan(plan: dict[str, Any]) -> None:
    print(json.dumps(plan, indent=2, ensure_ascii=False))


def main(argv: Optional[list[str]] = None) -> int:
    # The project options work before *and* after the subcommand: agents copy
    # `python -m lib.scene_invalidation plan --project <id>` straight out of
    # the skill, and the flags in front of the subcommand must not be lost.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=argparse.SUPPRESS,
                         help="project id")
    common.add_argument("--project-dir", default=argparse.SUPPRESS,
                         help="project directory")
    common.add_argument("--projects-dir", default=argparse.SUPPRESS,
                         help="projects root")

    parser = argparse.ArgumentParser(
        prog="python -m lib.scene_invalidation",
        parents=[common],
        description="Scene-level invalidation for the production pipeline "
                    "(CARD-T22).",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("plan", parents=[common],
                   help="compute the recompute plan for the assets stage")
    sub.add_parser("status", parents=[common],
                   help="print the recorded invalidation state")
    accept = sub.add_parser("accept", parents=[common],
                             help="record a decision to keep stale assets")
    accept.add_argument("--scene", action="append", default=[],
                        help="scene id (repeatable)")
    accept.add_argument("--reason", default="", help="why the assets are kept")

    args = parser.parse_args(argv)
    project = getattr(args, "project", "")
    project_dir_arg = getattr(args, "project_dir", "")
    projects_dir_arg = getattr(args, "projects_dir", "")
    if not project and not project_dir_arg:
        parser.error("--project or --project-dir is required")

    project_dir = project_dir_arg or None
    projects_dir = projects_dir_arg or None
    pid = project or (Path(project_dir_arg).name if project_dir_arg else "")

    if args.command == "accept":
        if not args.scene:
            parser.error("--scene is required")
        result = accept_stale_reuse(pid, args.scene, args.reason,
                                    project_dir=project_dir,
                                    projects_dir=projects_dir)
        _print_plan(result)
        return 0

    if args.command == "status":
        resolved, resolved_dir, base = _resolve_project(pid, project_dir, projects_dir)
        pipe = PipelineInvalidation(resolved, projects_dir=base)
        summary = pipe.summary()
        summary["stale_assets"] = _read_state(resolved_dir)
        _print_plan(summary)
        return 0

    plan = asset_recompute_plan(pid, project_dir=project_dir, projects_dir=projects_dir)
    _print_plan(plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())
