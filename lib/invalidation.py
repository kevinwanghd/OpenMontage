"""Downstream invalidation / stale propagation for the short-drama pipeline (ORC-09, F19).

When an upstream artifact, config, media version or review target changes, the
dependent downstream artifacts, reviews and quality gates must be identified and
marked stale — WITHOUT deleting history and WITHOUT overwriting old versions.

Model:

- Nodes are versioned artifacts/records (``node_id`` like ``script:ep01``) of
  kinds: script, beat_map, character_ref, keyframe, shot_media, assembly,
  identity_score, review, quality_gate, binding, threshold, ...
- Edges are declared upstream -> downstream. Invalidating a node marks its
  transitive dependents stale, keeps currently-valid unrelated nodes, and
  returns the affected set plus the shots that must be re-queued.
- A re-run registers a NEW version; the old version stays queryable in history
  with ``superseded_by`` set. Staleness is recorded per (node, version), so the
  attached history remains auditable.

F19 specifics:

- ``binding_changed(old, new)`` marks every identity score computed under the
  old binding stale/UNKNOWN and re-queues its shots, then propagates downstream.
- ``threshold_changed(check, old_version, new_version)`` does the same for
  identity scores measured under the superseded threshold version.

The log is append-only (``invalidation.jsonl``); state is a projection.
M0: local files, zero external API calls.
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from lib.checkpoint import PROJECTS_DIR
from lib.state_file import append_jsonl, read_jsonl

STALE = "stale"
UNKNOWN = "UNKNOWN"


class InvalidationError(Exception):
    """Unknown node/edge or invalid invalidation request."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class NodeVersion:
    node_id: str
    kind: str
    version: str
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    superseded_by: Optional[str] = None
    stale: bool = False
    stale_cause: Optional[dict[str, Any]] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id, "kind": self.kind, "version": self.version,
            "payload": self.payload, "created_at": self.created_at,
            "superseded_by": self.superseded_by, "stale": self.stale,
            "stale_cause": self.stale_cause,
        }


class InvalidationLog:
    """Append-only version/dependency/staleness log for one episode."""

    _lock = threading.Lock()

    def __init__(self, project: str, episode: str, projects_dir: Path = PROJECTS_DIR):
        self.project = project
        self.episode = episode
        self.dir = Path(projects_dir) / project / episode
        self.path = self.dir / "invalidation.jsonl"

    # --- persistence ---

    def _append(self, record: dict[str, Any]) -> dict[str, Any]:
        rec = {"version": "1.0", "project": self.project,
               "episode": self.episode, "ts": _now(), **record}
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            append_jsonl(self.path, rec)
        return rec

    def events(self) -> list[dict[str, Any]]:
        return read_jsonl(self.path)

    def record_event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        """Append a non-projection event to the log.

        The projections (``versions``/``stale_nodes``/``_edges``) only read
        ``node``/``edge``/``stale``/``supersede`` events, so an extra event
        type is inert for them and cannot change any existing semantics.
        CARD-T22 uses it to record *why* a recompute set was computed.
        """
        return self._append({"event_type": event_type, **fields})

    # --- projections ---

    def versions(self) -> dict[str, list[NodeVersion]]:
        """All recorded versions per node, in append order."""
        out: dict[str, list[NodeVersion]] = {}
        for ev in self.events():
            if ev.get("event_type") != "node":
                continue
            out.setdefault(ev["node_id"], []).append(NodeVersion(
                node_id=ev["node_id"], kind=ev["kind"], version=ev["version"],
                payload=ev.get("payload") or {}, created_at=ev["ts"],
            ))
        # supersede + stale apply to (node, version)
        for ev in self.events():
            if ev.get("event_type") == "supersede":
                for nv in out.get(ev["node_id"], []):
                    if nv.version == ev["version"]:
                        nv.superseded_by = ev["superseded_by"]
            elif ev.get("event_type") == "stale":
                for nv in out.get(ev["node_id"], []):
                    if nv.version == ev["version"]:
                        nv.stale = True
                        nv.stale_cause = ev.get("cause")
        return out

    def current(self) -> dict[str, NodeVersion]:
        return {node_id: versions[-1]
                for node_id, versions in self.versions().items() if versions}

    def _edges(self) -> list[tuple[str, str]]:
        return [(ev["upstream"], ev["downstream"]) for ev in self.events()
                if ev.get("event_type") == "edge"]

    # --- graph maintenance ---

    def register_node(self, node_id: str, kind: str, *, version: Optional[str] = None,
                      payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Register a new version of a node; previous versions are retained."""
        current = self.current().get(node_id)
        if version is None:
            version = f"v{len(self.versions().get(node_id, [])) + 1}"
        record = self._append({
            "event_type": "node", "node_id": node_id, "kind": kind,
            "version": version, "payload": payload or {},
        })
        if current is not None:
            self._append({"event_type": "supersede", "node_id": node_id,
                          "version": current.version, "superseded_by": version})
        return record

    def add_dependency(self, upstream: str, downstream: str) -> None:
        known = self.current()
        for node_id in (upstream, downstream):
            if node_id not in known:
                raise InvalidationError(f"unknown node '{node_id}'")
        if (upstream, downstream) in self._edges():
            return
        self._append({"event_type": "edge", "upstream": upstream,
                      "downstream": downstream})

    def register_review(self, review_id: str, *, targets: Iterable[str],
                        payload: Optional[dict[str, Any]] = None) -> str:
        """Register a review node depending on the artifacts/records it judged."""
        node_id = f"review:{review_id}"
        if node_id not in self.current():
            self.register_node(node_id, "review", payload=payload or {"review_id": review_id})
        for target in targets:
            self.add_dependency(target, node_id)
        return node_id

    def register_quality_gate(self, gate_id: str, *, targets: Iterable[str],
                              payload: Optional[dict[str, Any]] = None) -> str:
        node_id = f"quality_gate:{gate_id}"
        if node_id not in self.current():
            self.register_node(node_id, "quality_gate",
                               payload=payload or {"gate_id": gate_id})
        for target in targets:
            self.add_dependency(target, node_id)
        return node_id

    # --- traversal / staleness ---

    def dependents(self, node_id: str) -> set[str]:
        """Transitive downstream closure (excluding the node itself)."""
        adj: dict[str, set[str]] = {}
        for up, down in self._edges():
            adj.setdefault(up, set()).add(down)
        seen: set[str] = set()
        queue = deque(adj.get(node_id, ()))
        while queue:
            cur = queue.popleft()
            if cur in seen or cur == node_id:
                continue
            seen.add(cur)
            queue.extend(adj.get(cur, ()))
        return seen

    def _mark_stale(self, node_id: str, cause: dict[str, Any]) -> Optional[str]:
        current = self.current().get(node_id)
        if current is None or current.stale:
            return None
        self._append({"event_type": "stale", "node_id": node_id,
                      "version": current.version, "cause": cause})
        return current.version

    def stale_nodes(self) -> dict[str, NodeVersion]:
        return {nid: nv for nid, nv in self.current().items() if nv.stale}

    def requeue_shots(self) -> list[str]:
        """Shots whose identity score went stale/UNKNOWN and need re-queuing."""
        shots = set()
        for nid, nv in self.stale_nodes().items():
            if nv.kind == "identity_score":
                shot = nv.payload.get("shot_id")
                if shot:
                    shots.add(shot)
        return sorted(shots)

    def status_of(self, node_id: str) -> str:
        nv = self.current().get(node_id)
        if nv is None:
            raise InvalidationError(f"unknown node '{node_id}'")
        if not nv.stale:
            return str(nv.payload.get("status", "CURRENT"))
        if nv.kind == "identity_score":
            return UNKNOWN
        return STALE

    # --- invalidation ---

    def invalidate(self, node_id: str, *, new_version: Optional[str] = None,
                   reason: str = "", payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Register an upstream change and mark all transitive dependents stale."""
        if node_id not in self.current():
            raise InvalidationError(f"unknown node '{node_id}'")
        prior = self.current()[node_id]
        self.register_node(node_id, prior.kind, version=new_version,
                           payload=payload if payload is not None else dict(prior.payload))
        new_version = self.current()[node_id].version
        cause = {"type": "upstream_changed", "node_id": node_id,
                 "new_version": new_version, "reason": reason}
        affected = sorted(self.dependents(node_id))
        stale_versions = {}
        for dep in affected:
            version = self._mark_stale(dep, cause)
            if version:
                stale_versions[dep] = version
        return self._report(node_id, new_version, affected, stale_versions, reason)

    def binding_changed(self, old_binding_id: str, new_binding_id: str, *,
                        reason: str = "") -> dict[str, Any]:
        """Binding switch (F19): identity scores from the old binding are stale.

        Affected shots are re-queued; downstream reviews/gates are marked stale.
        """
        new_node = f"binding:{new_binding_id}"
        if new_node not in self.current():
            self.register_node(new_node, "binding",
                               payload={"binding_id": new_binding_id})
        cause = {"type": "binding_changed", "from": old_binding_id,
                 "to": new_binding_id, "reason": reason}
        affected = set()
        stale_versions = {}
        for nid, nv in self.current().items():
            if nv.kind == "identity_score" and nv.payload.get("binding_id") == old_binding_id:
                affected.add(nid)
                version = self._mark_stale(nid, cause)
                if version:
                    stale_versions[nid] = version
                affected.update(self.dependents(nid))
        for dep in sorted(affected):
            if dep not in stale_versions:
                version = self._mark_stale(dep, cause)
                if version:
                    stale_versions[dep] = version
        return self._report(old_binding_id, new_binding_id, sorted(affected),
                            stale_versions, reason)

    def threshold_changed(self, check_id: str, old_version: str, new_version: str, *,
                          reason: str = "") -> dict[str, Any]:
        """Threshold version bump (ORC-09): scores judged by the old version stale."""
        threshold_node = f"threshold:{check_id}"
        current = self.current().get(threshold_node)
        if current is None:
            self.register_node(threshold_node, "threshold", version=old_version,
                               payload={"check_id": check_id, "threshold_version": old_version})
        self.register_node(threshold_node, "threshold", version=new_version,
                           payload={"check_id": check_id, "threshold_version": new_version})
        cause = {"type": "threshold_changed", "check_id": check_id,
                 "from": old_version, "to": new_version, "reason": reason}
        affected = set()
        stale_versions = {}
        for nid, nv in self.current().items():
            if (nv.kind == "identity_score"
                    and nv.payload.get("check_id", "identity") == check_id
                    and nv.payload.get("threshold_version") == old_version):
                affected.add(nid)
                version = self._mark_stale(nid, cause)
                if version:
                    stale_versions[nid] = version
                affected.update(self.dependents(nid))
        for dep in sorted(affected):
            if dep not in stale_versions:
                version = self._mark_stale(dep, cause)
                if version:
                    stale_versions[dep] = version
        return self._report(threshold_node, new_version, sorted(affected),
                            stale_versions, reason)

    # --- helpers ---

    def register_identity_score(self, shot_id: str, *, binding_id: str,
                                threshold_version: str, score: Optional[float],
                                status: str = "PASS",
                                check_id: str = "identity") -> str:
        node_id = f"identity_score:{shot_id}"
        self.register_node(node_id, "identity_score", payload={
            "shot_id": shot_id, "binding_id": binding_id,
            "threshold_version": threshold_version, "score": score,
            "status": status, "check_id": check_id,
        })
        return node_id

    def history(self, node_id: str) -> list[NodeVersion]:
        return self.versions().get(node_id, [])

    def version(self, node_id: str, version: str) -> NodeVersion:
        for nv in self.history(node_id):
            if nv.version == version:
                return nv
        raise InvalidationError(f"node '{node_id}' has no version '{version}'")

    def summary(self) -> dict[str, Any]:
        nodes = {nid: {**nv.as_dict(), "status": self.status_of(nid)}
                 for nid, nv in self.current().items()}
        return {
            "version": "1.0",
            "project": self.project,
            "episode": self.episode,
            "nodes": nodes,
            "edges": [{"upstream": u, "downstream": d} for u, d in self._edges()],
            "stale_nodes": sorted(self.stale_nodes()),
            "requeue_shots": self.requeue_shots(),
        }

    def _report(self, source: str, new_version: str, affected: list[str],
                stale_versions: dict[str, str], reason: str) -> dict[str, Any]:
        current = self.current()
        retained = sorted(set(current) - set(affected) - {source})
        requeue = sorted({
            current[nid].payload["shot_id"]
            for nid in affected
            if nid in current and current[nid].kind == "identity_score"
            and current[nid].payload.get("shot_id")
        })
        return {
            "version": "1.0",
            "source": source,
            "new_version": new_version,
            "reason": reason,
            "affected": affected,
            "stale_versions": stale_versions,
            "retained": retained,
            "requeue_shots": requeue,
            "stale_identity_scores": sorted(
                nid for nid in affected
                if nid in current and current[nid].kind == "identity_score"),
            "evaluated_at": _now(),
        }


# ---------------------------------------------------------------------------
# CARD-T13 — per-pipeline node mapping (generalized invalidation)
#
# The short-drama graph above is episode-scoped (script/beat_map/keyframe/
# shot_media/identity_score). The canonical seven-stage pipeline needs the
# same machinery at *scene* granularity: rewriting one scene's prompt must
# re-queue that scene's assets and their downstream (edit, compose, reviews),
# and must not touch sibling scenes. This mapping is derived from the
# canonical artifacts themselves — no per-pipeline hand-maintained graph.
#
# Independent of :mod:`lib.artifact_write` by design (CARD-T13 "可独立回退"):
# either half can be reverted without breaking the other.
# ---------------------------------------------------------------------------

#: Scope segment used inside a project directory for pipeline-level logs.
#: Underscore-prefixed so it cannot collide with a short-drama episode dir.
PIPELINE_SCOPE = "_pipeline"

#: canonical artifact name -> pipeline node id
PIPELINE_ARTIFACT_NODES = {
    "script": "script",
    "scene_plan": "scene_plan",
    "asset_manifest": "asset_manifest",
    "edit_decisions": "edit",
    "render_report": "compose",
}


def content_version(payload: dict[str, Any]) -> str:
    """Deterministic version for a node payload: its canonical JSON hash.

    Public since CARD-T22: the production wiring (:mod:`lib.scene_invalidation`)
    compares a node's current version against the version derived from the
    artifact on disk to decide what changed. Same hash as before — only the
    name changed.
    """
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return "sha:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


#: Backward-compatible alias for the pre-CARD-T22 private name.
_content_version = content_version


def map_pipeline_nodes(
    script: Optional[dict[str, Any]] = None,
    scene_plan: Optional[dict[str, Any]] = None,
    asset_manifest: Optional[dict[str, Any]] = None,
    edit_decisions: Optional[dict[str, Any]] = None,
    render_report: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """Build the per-pipeline node map from canonical artifacts.

    Returns ``(nodes, edges)`` where ``nodes`` maps node_id -> {"kind",
    "payload"} and ``edges`` are ``(upstream, downstream)`` pairs. Node ids:

    * ``script`` / ``script section:<id>`` — one section node per script
      section, so editing one section does not implicate the others;
    * ``scene_plan`` / ``scene:<id>`` — one node per planned scene;
    * ``asset_manifest`` / ``assets:<scene_id>`` — the scene's generated
      assets as one unit (``assets:general`` for unscoped assets);
    * ``edit`` and ``compose`` — whole-piece stages downstream of every
      scene unit they consume.
    """
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[tuple[str, str]] = []

    def add(node_id: str, kind: str, payload: dict[str, Any]) -> None:
        nodes[node_id] = {"kind": kind, "payload": payload}

    def edge(upstream: str, downstream: str) -> None:
        pair = (upstream, downstream)
        if upstream in nodes and downstream in nodes and pair not in edges:
            edges.append(pair)

    if isinstance(script, dict):
        add("script", "artifact", {"artifact": "script"})
        for section in script.get("sections") or []:
            if isinstance(section, dict) and section.get("id"):
                sid = str(section["id"])
                add(f"section:{sid}", "script_section", {
                    "section_id": sid, "prompt": str(section.get("text") or ""),
                })
                edge("script", f"section:{sid}")

    scene_ids: list[str] = []
    if isinstance(scene_plan, dict):
        add("scene_plan", "artifact", {"artifact": "scene_plan"})
        for scene in scene_plan.get("scenes") or []:
            if not isinstance(scene, dict) or not scene.get("id"):
                continue
            scene_id = str(scene["id"])
            scene_ids.append(scene_id)
            add(f"scene:{scene_id}", "scene", {
                "scene_id": scene_id,
                "prompt": str(scene.get("description") or ""),
                "shot_language": str(scene.get("shot_language") or ""),
            })
            edge("scene_plan", f"scene:{scene_id}")
            section_id = scene.get("script_section_id")
            if section_id and f"section:{section_id}" in nodes:
                edge(f"section:{section_id}", f"scene:{scene_id}")

    unit_scenes: list[str] = []
    if isinstance(asset_manifest, dict):
        add("asset_manifest", "artifact", {"artifact": "asset_manifest"})
        units: dict[str, list[Any]] = {}
        for asset in asset_manifest.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            scene_id = str(asset.get("scene_id") or "general")
            units.setdefault(scene_id, []).append(asset)
        for scene_id, assets in units.items():
            unit = f"assets:{scene_id}"
            add(unit, "asset_unit", {
                "scene_id": scene_id,
                "asset_ids": sorted(str(a.get("id") or "") for a in assets),
                "version": _content_version({"assets": assets}),
            })
            unit_scenes.append(scene_id)
            edge("asset_manifest", unit)
            if f"scene:{scene_id}" in nodes:
                edge(f"scene:{scene_id}", unit)

    if isinstance(edit_decisions, dict):
        add("edit", "artifact", {"artifact": "edit_decisions"})
        for scene_id in unit_scenes or scene_ids:
            edge(f"assets:{scene_id}" if f"assets:{scene_id}" in nodes
                  else f"scene:{scene_id}", "edit")
    if isinstance(render_report, dict):
        add("compose", "artifact", {"artifact": "render_report"})
        if "edit" in nodes:
            edge("edit", "compose")
        for scene_id in unit_scenes:
            edge(f"assets:{scene_id}", "compose")

    return nodes, edges


class PipelineInvalidation:
    """Scene-granular invalidation for one pipeline project.

    ``sync()`` mirrors the canonical artifacts into the versioned graph
    (idempotent: unchanged content produces no new version). The change
    methods register the new version and return the exact recompute set:
    the changed unit plus its transitive dependents. Everything else is
    reported as retained.
    """

    def __init__(self, project: str, projects_dir: Path = PROJECTS_DIR):
        self.project = project
        self.log = InvalidationLog(project, PIPELINE_SCOPE, projects_dir)

    # --- graph sync ---

    def sync(
        self,
        *,
        script: Optional[dict[str, Any]] = None,
        scene_plan: Optional[dict[str, Any]] = None,
        asset_manifest: Optional[dict[str, Any]] = None,
        edit_decisions: Optional[dict[str, Any]] = None,
        render_report: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Register/refresh the pipeline node map. Returns the node summary."""
        nodes, edges = map_pipeline_nodes(
            script, scene_plan, asset_manifest, edit_decisions, render_report,
        )
        current = self.log.current()
        created: list[str] = []
        for node_id, spec in nodes.items():
            existing = current.get(node_id)
            version = _content_version(spec["payload"])
            if existing is not None and existing.version == version:
                continue  # unchanged content: no new version, no churn
            self.log.register_node(node_id, spec["kind"], version=version,
                                   payload=spec["payload"])
            created.append(node_id)
        for upstream, downstream in edges:
            self.log.add_dependency(upstream, downstream)
        return {
            "project": self.project,
            "nodes": sorted(nodes),
            "edges": [list(e) for e in edges],
            "changed_nodes": created,
        }

    # --- change entry points ---

    def scene_prompt_changed(self, scene_id: str, *, new_prompt: str = "",
                             reason: str = "scene prompt changed") -> dict[str, Any]:
        """Rewrite one scene: only that scene's unit and downstream recompute."""
        node_id = f"scene:{scene_id}"
        current = self.log.current().get(node_id)
        if current is None:
            raise InvalidationError(
                f"scene '{scene_id}' is not in the pipeline graph; sync() first")
        payload = dict(current.payload, scene_id=scene_id)
        if new_prompt:
            payload["prompt"] = new_prompt
        return self._impact(node_id, reason, payload=payload)

    def script_section_changed(self, section_id: str, *, reason: str =
                               "script section changed") -> dict[str, Any]:
        node_id = f"section:{section_id}"
        if node_id not in self.log.current():
            raise InvalidationError(f"section '{section_id}' is not in the graph")
        return self._impact(node_id, reason)

    def asset_unit_changed(self, scene_id: str, *, reason: str =
                           "assets regenerated") -> dict[str, Any]:
        node_id = f"assets:{scene_id}"
        if node_id not in self.log.current():
            raise InvalidationError(f"asset unit '{scene_id}' is not in the graph")
        return self._impact(node_id, reason)

    def _impact(self, node_id: str, reason: str,
                payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        report = self.log.invalidate(node_id, reason=reason, payload=payload)
        dependents = [n for n in report["affected"]]
        recompute = sorted({node_id, *dependents})
        scenes = sorted(
            n for n in report["retained"] if n.startswith("scene:")
        )
        return {
            **report,
            "recompute": recompute,
            "untouched_scenes": [
                s for s in scenes if not s.startswith(node_id)
            ],
        }

    # --- read-only views ---

    def stale_units(self) -> dict[str, Any]:
        """Which scenes need regeneration vs. which are untouched.

        A scene is implicated when its own node is stale or re-versioned
        (the prompt changed), or when its asset unit went stale.
        """
        stale = self.log.stale_nodes()
        changed = {
            nid for nid, history in self.log.versions().items() if len(history) > 1
        }
        dirty = set(stale) | changed
        current = self.log.current()

        implicated: set[str] = set()
        for nid in dirty:
            if nid.startswith("scene:"):
                implicated.add(nid.split(":", 1)[1])
            elif nid.startswith("assets:"):
                scene_id = nid.split(":", 1)[1]
                if f"scene:{scene_id}" in current:
                    implicated.add(scene_id)
        all_scenes = {
            str(current[nid].payload.get("scene_id") or nid.split(":", 1)[1])
            for nid in current if nid.startswith("scene:")
        }
        return {
            "stale_scenes": sorted(implicated),
            "stale_nodes": sorted(stale),
            "current_scenes": sorted(all_scenes - implicated),
        }

    def summary(self) -> dict[str, Any]:
        return self.log.summary()