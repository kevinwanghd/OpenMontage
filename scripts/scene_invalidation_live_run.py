#!/usr/bin/env python3
"""CARD-T22 evidence tool: measure what a real run recomputed.

The run itself is driven by the Agent (``skills/pipelines/explainer/``); this
script only *reads* an existing project and reports facts:

* the recompute plan the pipeline returns for the project right now;
* which asset files changed between two points in time (mtime + sha256);
* the invalidation events the production write path already recorded;
* the scene the Agent rewrote, read from the revised ``scene_plan`` artifact.

It does not author content, does not choose the stage order, does not call a
generation or render tool and does not write a checkpoint. Those decisions
stay in the Agent/skill layer, as ``ops/review-points.md`` requires.

Two subcommands::

    # 1. before the assets stage: record the asset fingerprints
    python scripts/scene_invalidation_live_run.py snapshot \
        --project t22-scene-invalidation --output before.json

    # 2. after the revised scene was recomputed: collect the evidence
    python scripts/scene_invalidation_live_run.py verify \
        --project t22-scene-invalidation \
        --before-fingerprints before.json \
        --revised-scene-plan artifacts/scene_plan.json

``verify`` writes ``<project>/_pipeline/live_run_evidence.json``. The evidence
is a record, not a verdict: whether the sibling files were really untouched is
for the Agent/human to judge from the report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.paths import PROJECTS_DIR  # noqa: E402

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-12
from lib.scene_invalidation import asset_recompute_plan  # noqa: E402

EVIDENCE_FILENAME = "live_run_evidence.json"


# ---------------------------------------------------------------------------
# fingerprints (pure helpers — unit tested)
# ---------------------------------------------------------------------------

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fingerprint_file(project_dir: Path, path: Path) -> dict[str, Any]:
    """Identify one file by its relative path, mtime, size and content hash."""
    stat = path.stat()
    rel = path.relative_to(project_dir).as_posix()
    return {
        "path": rel,
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "sha256": sha256_file(path),
    }


def fingerprint_tree(project_dir: Path) -> dict[str, dict[str, Any]]:
    """Fingerprint every regular file under ``<project>/assets``.

    Returns a mapping keyed by the project-relative POSIX path, so a snapshot
    taken before a run can be compared with one taken after it.
    """
    assets_dir = project_dir / "assets"
    files: dict[str, dict[str, Any]] = {}
    if not assets_dir.is_dir():
        return files
    for path in sorted(assets_dir.rglob("*")):
        if path.is_file():
            entry = fingerprint_file(project_dir, path)
            files[entry["path"]] = entry
    return files


def diff_fingerprints(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Classify every file by what happened to it between the two snapshots.

    ``untouched`` requires the same mtime *and* the same sha256 — that is the
    proof a sibling scene's asset was neither rewritten nor regenerated in
    place. Files only in ``after`` are ``new``; files only in ``before`` are
    ``missing``.
    """
    untouched: list[str] = []
    changed: list[str] = []
    for name in sorted(set(before) & set(after)):
        old, new = before[name], after[name]
        if old.get("sha256") == new.get("sha256") and \
                old.get("mtime_ns") == new.get("mtime_ns"):
            untouched.append(name)
        else:
            changed.append(name)
    return {
        "untouched": untouched,
        "changed": changed,
        "new": sorted(set(after) - set(before)),
        "missing": sorted(set(before) - set(after)),
    }


# ---------------------------------------------------------------------------
# the production record (read-only)
# ---------------------------------------------------------------------------

def read_invalidation_log(project_dir: Path) -> list[dict[str, Any]]:
    """Read ``_pipeline/invalidation.jsonl``; an absent log is simply empty."""
    log_path = project_dir / "_pipeline" / "invalidation.jsonl"
    if not log_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def summarize_invalidation_events(
    events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the two event types that name what changed and what recomputed."""
    summary: list[dict[str, Any]] = []
    for event in events:
        event_type = event.get("event_type")
        if event_type == "recompute_plan":
            summary.append({
                "event": "recompute_plan",
                "ts": event.get("ts"),
                "reason": event.get("reason"),
                "changed": event.get("changed_scenes"),
                "stale": event.get("stale_scenes"),
                "retained": event.get("retained_scenes"),
                "recomputed": event.get("recomputed_scenes"),
            })
        elif event_type == "stale":
            summary.append({
                "event": "stale",
                "ts": event.get("ts"),
                "node": event.get("node_id"),
                "cause": event.get("cause"),
            })
    return summary


def revised_scene_from_plan(
    scene_plan: Any, scene_id: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Describe the scene the Agent rewrote, if the plan names one."""
    if not isinstance(scene_plan, dict) or scene_id is None:
        return None
    scenes = scene_plan.get("scenes")
    if not isinstance(scenes, list):
        return None
    for scene in scenes:
        if isinstance(scene, dict) and str(scene.get("id")) == scene_id:
            return {"id": scene_id, "description": scene.get("description")}
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def _project_dir(args: argparse.Namespace) -> Path:
    if args.project_dir:
        return Path(args.project_dir)
    return PROJECTS_DIR / args.project


def cmd_snapshot(args: argparse.Namespace) -> int:
    project_dir = _project_dir(args)
    if not project_dir.is_dir():
        print(f"no such project directory: {project_dir}", file=sys.stderr)
        return 2
    payload = {
        "project": args.project,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "files": fingerprint_tree(project_dir),
    }
    output = Path(args.output) if args.output else None
    if output is None:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        _write_json(output, payload)
        print(f"fingerprints written: {output} ({len(payload['files'])} files)")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    project_dir = _project_dir(args)
    if not project_dir.is_dir():
        print(f"no such project directory: {project_dir}", file=sys.stderr)
        return 2
    before_path = Path(args.before_fingerprints)
    if not before_path.is_file():
        print(f"no such snapshot: {before_path}", file=sys.stderr)
        return 2
    snapshot = _load_json(before_path)
    before = snapshot.get("files") if isinstance(snapshot, dict) else None
    if not isinstance(before, dict):
        print(f"snapshot has no 'files' mapping: {before_path}", file=sys.stderr)
        return 2
    after = fingerprint_tree(project_dir)
    plan = asset_recompute_plan(args.project, project_dir=project_dir)
    revised = None
    if args.revised_scene_plan:
        revised_path = Path(args.revised_scene_plan)
        if not revised_path.is_file():
            print(f"no such revised scene plan: {revised_path}", file=sys.stderr)
            return 2
        revised = revised_scene_from_plan(_load_json(revised_path),
                                          args.revised_scene)
    evidence = {
        "project": args.project,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "plan": {
            key: plan.get(key) for key in
            ("changed_scenes", "stale_scenes", "retained_scenes",
             "recomputed_scenes", "recompute_units")
        },
        "files": diff_fingerprints(before, after),
        "revised_scene": revised,
        "invalidation_events": summarize_invalidation_events(
            read_invalidation_log(project_dir)),
    }
    output = Path(args.output) if args.output else (
        project_dir / "_pipeline" / EVIDENCE_FILENAME)
    _write_json(output, evidence)
    print(json.dumps(evidence, indent=2, ensure_ascii=False))
    print(f"\nevidence file: {output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    snapshot = sub.add_parser(
        "snapshot", help="record asset fingerprints before a run")
    snapshot.add_argument("--project", required=True)
    snapshot.add_argument("--project-dir", default=None)
    snapshot.add_argument("--output", default=None)
    snapshot.set_defaults(func=cmd_snapshot)

    verify = sub.add_parser(
        "verify", help="collect the recompute evidence after the run")
    verify.add_argument("--project", required=True)
    verify.add_argument("--project-dir", default=None)
    verify.add_argument("--before-fingerprints", required=True)
    verify.add_argument("--revised-scene-plan", default=None)
    verify.add_argument("--revised-scene", default=None)
    verify.add_argument("--output", default=None)
    verify.set_defaults(func=cmd_verify)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())