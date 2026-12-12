"""CARD-T22 live-run evidence tool — pure helpers.

The live run itself is driven by the Agent; these tests cover the measurement
logic the evidence depends on: a sibling asset counts as untouched only when
its mtime *and* its sha256 are unchanged, and the production invalidation log
is summarized faithfully (including malformed lines being skipped).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from scripts.scene_invalidation_live_run import (
    diff_fingerprints,
    fingerprint_tree,
    read_invalidation_log,
    revised_scene_from_plan,
    summarize_invalidation_events,
)


def _project(tmp_path: Path) -> Path:
    (tmp_path / "assets" / "images").mkdir(parents=True)
    (tmp_path / "assets" / "audio").mkdir(parents=True)
    return tmp_path


def _write(path: Path, payload: bytes, mtime_ns: int) -> None:
    path.write_bytes(payload)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def test_untouched_requires_same_hash_and_same_mtime(tmp_path: Path) -> None:
    """A sibling scene's asset is untouched only if neither bytes nor mtime moved.

    Rewriting the same bytes would still be a regeneration in place, so the
    mtime must be part of the proof.
    """
    project = _project(tmp_path)
    _write(project / "assets" / "images" / "keep.png", b"same", 1_000_000_000)
    _write(project / "assets" / "images" / "moved.png", b"same", 1_000_000_000)

    before = fingerprint_tree(project)
    # keep.png is not rewritten; moved.png is rewritten with identical bytes
    _write(project / "assets" / "images" / "moved.png", b"same", 2_000_000_000)
    after = fingerprint_tree(project)

    diff = diff_fingerprints(before, after)
    assert diff["untouched"] == ["assets/images/keep.png"]
    assert diff["changed"] == ["assets/images/moved.png"]
    assert diff["new"] == []
    assert diff["missing"] == []


def test_regenerated_and_deleted_assets_are_classified(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write(project / "assets" / "images" / "sc1.png", b"one", 1_000_000_000)
    _write(project / "assets" / "images" / "sc2.png", b"two", 1_000_000_000)
    before = fingerprint_tree(project)

    _write(project / "assets" / "images" / "sc2.png", b"two-v2", 2_000_000_000)
    (project / "assets" / "images" / "sc1.png").unlink()
    _write(project / "assets" / "images" / "sc3.png", b"three", 2_000_000_000)
    after = fingerprint_tree(project)

    diff = diff_fingerprints(before, after)
    assert diff["missing"] == ["assets/images/sc1.png"]
    assert diff["new"] == ["assets/images/sc3.png"]
    assert diff["changed"] == ["assets/images/sc2.png"]
    assert diff["untouched"] == []


def test_fingerprints_cover_nested_asset_files(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _write(project / "assets" / "audio" / "narration-s1.wav", b"wav", 5)
    files = fingerprint_tree(project)
    assert list(files) == ["assets/audio/narration-s1.wav"]
    assert files["assets/audio/narration-s1.wav"]["size"] == 3


def test_invalidation_log_is_read_and_summarized(tmp_path: Path) -> None:
    project = _project(tmp_path)
    log = project / "_pipeline" / "invalidation.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        json.dumps({
            "event_type": "recompute_plan", "ts": "t1",
            "reason": "asset manifest written",
            "changed_scenes": ["sc2"], "stale_scenes": [],
            "retained_scenes": ["sc1", "sc3"], "recomputed_scenes": ["sc2"],
        }) + "\n"
        + "{not json}\n"
        + json.dumps({
            "event_type": "stale", "ts": "t2", "node_id": "assets:sc2",
            "cause": "scene sc2 changed",
        }) + "\n",
        encoding="utf-8",
    )

    events = read_invalidation_log(project)
    assert len(events) == 2  # the malformed line is skipped, not fatal

    summary = summarize_invalidation_events(events)
    assert summary[0] == {
        "event": "recompute_plan", "ts": "t1",
        "reason": "asset manifest written",
        "changed": ["sc2"], "stale": [],
        "retained": ["sc1", "sc3"], "recomputed": ["sc2"],
    }
    assert summary[1] == {
        "event": "stale", "ts": "t2", "node": "assets:sc2",
        "cause": "scene sc2 changed",
    }


def test_missing_log_reads_as_empty(tmp_path: Path) -> None:
    assert read_invalidation_log(_project(tmp_path)) == []


def test_revised_scene_is_read_from_the_agent_authored_plan() -> None:
    plan = {"scenes": [
        {"id": "sc1", "description": "old"},
        {"id": "sc2", "description": "new prompt"},
    ]}
    assert revised_scene_from_plan(plan, "sc2") == {
        "id": "sc2", "description": "new prompt"}
    assert revised_scene_from_plan(plan, "sc9") is None
    assert revised_scene_from_plan(plan, None) is None
    assert revised_scene_from_plan({"scenes": "bad"}, "sc2") is None