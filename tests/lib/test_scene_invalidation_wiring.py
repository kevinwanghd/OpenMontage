"""CARD-T22 — invalidation wired into the animated-explainer production path.

The acceptance of CARD-T22 is not "the graph can compute it" (CARD-T13 proved
that) but "a real run recomputes only what changed". These tests drive the
*production* write path — ``lib.artifact_write.write_artifact`` and
``lib.checkpoint.write_checkpoint`` — and check what a re-run of the assets
stage is told to redo.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.artifact_write import ArtifactWriteError, write_artifact
from lib.checkpoint import (
    CheckpointValidationError,
    init_project,
    write_checkpoint,
)
from lib.invalidation import PipelineInvalidation
from lib.scene_invalidation import (
    accept_stale_reuse,
    asset_recompute_plan,
    main,
    stale_asset_findings,
    sync_pipeline_state,
)

PROJECT = "t22-demo"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

def _script() -> dict:
    return {
        "version": "1.0",
        "title": "three scenes",
        "total_duration_seconds": 30,
        "sections": [
            {"id": f"s{i}", "text": f"line {i}", "start_seconds": 10 * (i - 1),
             "end_seconds": 10 * i}
            for i in (1, 2, 3)
        ],
    }


def _plan(scene2_description: str = "prompt 2") -> dict:
    return {
        "version": "1.0",
        "style_playbook": "clean-professional",
        "scenes": [
            {"id": f"sc{i}", "type": "generated",
             "description": scene2_description if i == 2 else f"prompt {i}",
             "start_seconds": 10 * (i - 1), "end_seconds": 10 * i,
             "script_section_id": f"s{i}"}
            for i in (1, 2, 3)
        ],
    }


def _manifest(scene2_path: str = "assets/images/sc2.png") -> dict:
    return {
        "version": "1.0",
        "assets": [
            {"id": f"img-sc{i}", "type": "image", "path": f"assets/images/sc{i}.png",
             "source_tool": "image_selector", "scene_id": f"sc{i}"}
            for i in (1, 3)
        ] + [
            {"id": "img-sc2", "type": "image", "path": scene2_path,
             "source_tool": "image_selector", "scene_id": "sc2"},
        ],
        "total_cost_usd": 0.09,
    }


def _research_brief() -> dict:
    return {
        "version": "1.0",
        "topic": "invalidation",
        "research_date": "2026-12-11",
        "landscape": {
            "existing_content": [
                {"title": f"t{i}", "source": "s", "angle": "a",
                 "what_it_covers": "c", "what_it_misses": "m",
                 "engagement_signal": "e"}
                for i in range(3)
            ],
            "saturated_angles": ["x"],
            "underserved_gaps": ["y"],
        },
        "data_points": [
            {"claim": f"c{i}", "source_url": f"https://example.com/{i}",
             "credibility": "primary_source", "surprise_factor": "expected",
             "usable_as": "hook"}
            for i in range(3)
        ],
        "audience_insights": {
            "common_questions": ["q1", "q2", "q3"],
            "misconceptions": [],
            "knowledge_level": "beginner",
        },
        "angles_discovered": [
            {"name": f"n{i}", "hook": "h", "type": "evergreen", "why_now": "w"}
            for i in range(3)
        ],
        "sources": [
            {"url": f"https://example.com/{i}", "title": f"t{i}", "used_for": "s"}
            for i in range(5)
        ],
    }


def _proposal_packet() -> dict:
    return {
        "version": "1.0",
        "concept_options": [
            {"id": f"c{i}", "title": "t", "hook": "h",
             "narrative_structure": "analogy", "visual_approach": "v",
             "target_duration_seconds": 30, "why_this_works": "w"}
            for i in range(3)
        ],
        "selected_concept": {"concept_id": "c0", "rationale": "r"},
        "production_plan": {
            "pipeline": "animated-explainer",
            "stages": [{"stage": "assets", "tools": [
                {"tool_name": "image_selector", "role": "generate the scene image",
                 "available": True},
            ], "approach": "one image per scene"}],
            "render_runtime": "ffmpeg",
        },
        "cost_estimate": {
            "total_estimated_usd": 0.09,
            "line_items": [{"tool": "image_selector", "operation": "generate",
                            "estimated_usd": 0.09}],
            "budget_verdict": "within_budget",
        },
        "approval": {"status": "approved"},
    }


def _edit_decisions() -> dict:
    return {
        "version": "1.0", "render_runtime": "ffmpeg",
        "cuts": [{"id": "c1", "source": "img-sc1", "in_seconds": 0,
                  "out_seconds": 10}],
    }


def _render_report() -> dict:
    return {
        "version": "1.0",
        "outputs": [{"path": "renders/final.mp4", "format": "mp4",
                     "resolution": "1920x1080", "duration_seconds": 30}],
    }


def _materialise(project_dir: Path, manifest: dict) -> None:
    """Put the files the manifest points at on disk."""
    for asset in manifest["assets"]:
        path = project_dir / asset["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{asset['id']}-v1".encode())


def _qa_report(stage: str = "script") -> dict:
    """A QA report that satisfies the independent-QA gate (skills/meta/qa-gate.md)."""
    return {
        "version": "1.0",
        "stage": stage,
        "reviewer": "mechanical-sweep" if stage == "compose" else "independent-agent:codex",
        "dispatch_id": None if stage == "compose" else "ctx_scene_invalidation_fixture",
        "verdict": "pass",
        "scores": {"画面": 5, "音画对位": 5},
        "blockers": [],
        "suggestions": [],
        "unverifiable_items": [{"item": "音色与共鸣", "reason": "需人工判断", "owner": "user"}],
    }


def _project(tmp_path: Path, pipeline_type: str = "animated-explainer") -> Path:
    init_project(PROJECT, title="t22 demo", pipeline_type=pipeline_type,
                 pipeline_dir=tmp_path)
    project_dir = tmp_path / PROJECT
    write_artifact(project_dir, "script", _script())
    write_artifact(project_dir, "scene_plan", _plan())
    manifest = _manifest()
    _materialise(project_dir, manifest)
    write_artifact(project_dir, "asset_manifest", manifest)
    return project_dir


# ---------------------------------------------------------------------------
# the production write path
# ---------------------------------------------------------------------------

class TestProductionWritePath:

    def test_one_changed_scene_invalidates_only_itself_and_downstream(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        changed = _plan(scene2_description="a rewritten second scene")
        write_artifact(project_dir, "scene_plan", changed)

        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == ["sc2"]
        assert plan["recompute_scenes"] == ["sc2"]
        assert plan["retained_scenes"] == ["sc1", "sc3"]
        assert "assets:sc2" in plan["recompute_units"]

    def test_sibling_assets_stay_valid(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        pipe = PipelineInvalidation(PROJECT, projects_dir=tmp_path)
        stale = set(pipe.stale_units()["stale_nodes"])
        assert "assets:sc2" in stale
        assert "assets:sc1" not in stale
        assert "assets:sc3" not in stale

    def test_downstream_stages_are_marked_stale(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "edit_decisions", {
            "version": "1.0", "render_runtime": "ffmpeg",
            "cuts": [{"id": "c1", "source": "img-sc1", "in_seconds": 0,
                      "out_seconds": 10}],
        })
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        pipe = PipelineInvalidation(PROJECT, projects_dir=tmp_path)
        stale = set(pipe.stale_units()["stale_nodes"])
        assert {"assets:sc2", "edit"} <= stale

    def test_negative_control_unchanged_plan_creates_no_invalidation(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        before = len(PipelineInvalidation(PROJECT, projects_dir=tmp_path).log.events())

        write_artifact(project_dir, "scene_plan", _plan())

        pipe = PipelineInvalidation(PROJECT, projects_dir=tmp_path)
        assert pipe.stale_units()["stale_scenes"] == []
        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == []
        assert plan["retained_scenes"] == ["sc1", "sc2", "sc3"]
        assert len(pipe.log.events()) > before  # only the plan event, no invalidation

    def test_stale_asset_reuse_is_reported_not_refused(self, tmp_path: Path) -> None:
        """The write layer persists; the agent decides whether to regenerate.

        CARD-T22 keeps the orchestration decision in the skill layer, so a
        stale manifest is written and the graph reports the stale scene for
        the agent's next `plan` query.
        """
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        write_artifact(project_dir, "asset_manifest", _manifest())

        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == ["sc2"]
        assert plan["retained_scenes"] == ["sc1", "sc3"]

    def test_regenerated_asset_is_accepted_and_clears_the_stale_mark(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        # the agent regenerates the picture of scene 2 (same path, new bytes)
        (project_dir / "assets" / "images" / "sc2.png").write_bytes(b"img-sc2-v2")
        write_artifact(project_dir, "asset_manifest", _manifest())

        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == []
        # the record names the scene that was recomputed
        events = [
            json.loads(line)
            for line in (project_dir / "_pipeline" / "invalidation.jsonl")
            .read_text(encoding="utf-8").splitlines()
        ]
        plans = [e for e in events if e.get("event_type") == "recompute_plan"]
        written = [e for e in plans if e.get("reason") == "asset manifest written"]
        assert written[-1]["recomputed_scenes"] == ["sc2"]
        assert written[-1]["stale_scenes"] == []

    def test_accepted_reuse_is_recorded_and_lets_the_write_through(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        assert stale_asset_findings(project_dir, _manifest())
        accept_stale_reuse(PROJECT, ["sc2"], "the human kept the picture",
                           projects_dir=tmp_path)
        assert stale_asset_findings(project_dir, _manifest()) == []
        write_artifact(project_dir, "asset_manifest", _manifest())

    def test_pipeline_without_the_declaration_is_unaffected(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path, pipeline_type="cinematic")
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))
        # no invalidation graph, no refusal
        assert not (project_dir / "_pipeline" / "invalidation.jsonl").exists()
        write_artifact(project_dir, "asset_manifest", _manifest())
        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == []

    def test_downstream_stages_are_in_the_recompute_set(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "edit_decisions", _edit_decisions())
        write_artifact(project_dir, "render_report", _render_report())
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert set(plan["recompute_units"]) == {"assets:sc2", "edit", "compose"}

    def test_the_recompute_set_converges_when_the_stages_rerun(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "edit_decisions", _edit_decisions())
        write_artifact(project_dir, "render_report", _render_report())
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))

        # the edit and the compose stage run again. Their artifacts can be
        # byte-identical to the ones before the rewrite (the cuts reference the
        # asset id, which did not change) — the stages are still current.
        (project_dir / "assets" / "images" / "sc2.png").write_bytes(b"img-sc2-v2")
        write_artifact(project_dir, "asset_manifest", _manifest())
        write_artifact(project_dir, "edit_decisions", _edit_decisions())
        write_artifact(project_dir, "render_report", _render_report())

        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == []
        assert plan["recompute_units"] == []


# ---------------------------------------------------------------------------
# the checkpoint path
# ---------------------------------------------------------------------------

def _write_stage_checkpoints(project_dir: Path, projects_dir: Path) -> None:
    """Walk the animated-explainer stages up to (and including) scene_plan."""
    stages = [
        ("research", {"research_brief": _research_brief()}),
        ("proposal", {"proposal_packet": _proposal_packet()}),
        ("script", {"script": _script()}),
        ("scene_plan", {"scene_plan": _plan()}),
    ]
    for stage, artifacts in stages:
        # script 阶段现在受独立质检门约束（见 skills/meta/qa-gate.md），补一份通过的 QA 报告
        if stage == "script":
            artifacts = {**artifacts, "qa_report_script": _qa_report("script")}
        write_checkpoint(
            projects_dir, PROJECT, stage, "completed", artifacts,
            pipeline_type="animated-explainer", human_approved=True,
        )


class TestCheckpointPath:

    def test_scene_plan_checkpoint_records_the_recompute_plan(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        _write_stage_checkpoints(project_dir, tmp_path)

        changed = _plan(scene2_description="a rewritten second scene")
        path = write_checkpoint(
            tmp_path, PROJECT, "scene_plan", "completed",
            {"scene_plan": changed},
            pipeline_type="animated-explainer", human_approved=True,
        )
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        plan = checkpoint["metadata"]["scene_invalidation"]
        assert plan["stale_scenes"] == ["sc2"]
        assert plan["retained_scenes"] == ["sc1", "sc3"]

    def test_assets_checkpoint_records_stale_findings_as_metadata(
            self, tmp_path: Path) -> None:
        """The checkpoint persists the findings; it does not block the run."""
        project_dir = _project(tmp_path)
        _write_stage_checkpoints(project_dir, tmp_path)
        write_checkpoint(
            tmp_path, PROJECT, "scene_plan", "completed",
            {"scene_plan": _plan(scene2_description="a rewritten second scene")},
            pipeline_type="animated-explainer", human_approved=True,
        )

        path = write_checkpoint(
            tmp_path, PROJECT, "assets", "awaiting_human",
            {"asset_manifest": _manifest()},
            pipeline_type="animated-explainer",
        )

        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        plan = checkpoint["metadata"]["scene_invalidation"]
        assert plan["stale_scenes"] == ["sc2"]
        assert plan["stale_findings"]

    def test_assets_checkpoint_records_the_recomputed_scene(
            self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        _write_stage_checkpoints(project_dir, tmp_path)
        write_checkpoint(
            tmp_path, PROJECT, "scene_plan", "completed",
            {"scene_plan": _plan(scene2_description="a rewritten second scene")},
            pipeline_type="animated-explainer", human_approved=True,
        )
        (project_dir / "assets" / "images" / "sc2.png").write_bytes(b"img-sc2-v2")

        path = write_checkpoint(
            tmp_path, PROJECT, "assets", "awaiting_human",
            {"asset_manifest": _manifest()},
            pipeline_type="animated-explainer",
        )
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        plan = checkpoint["metadata"]["scene_invalidation"]
        assert plan["recomputed_scenes"] == ["sc2"]
        assert plan["stale_scenes"] == []


# ---------------------------------------------------------------------------
# the code entry the assets stage calls
# ---------------------------------------------------------------------------

class TestAssetsStageEntryPoint:
    def test_plan_on_a_fresh_project_recomputes_nothing(self, tmp_path: Path) -> None:
        _project(tmp_path)
        plan = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert plan["stale_scenes"] == []
        assert plan["retained_scenes"] == ["sc1", "sc2", "sc3"]

    def test_plan_is_idempotent(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))
        first = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        second = asset_recompute_plan(PROJECT, projects_dir=tmp_path)
        assert first["stale_scenes"] == second["stale_scenes"] == ["sc2"]

    def test_sync_reports_the_scene_that_changed(self, tmp_path: Path) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))
        plan = sync_pipeline_state(PROJECT, projects_dir=tmp_path)
        assert plan["changed_scenes"] == []
        assert plan["stale_scenes"] == ["sc2"]


class TestCli:

    def test_plan_prints_the_recompute_set(self, tmp_path: Path,
                                           capsys) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))
        exit_code = main([
            "plan", "--project", PROJECT, "--projects-dir", str(tmp_path),
        ])
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["stale_scenes"] == ["sc2"]
        assert payload["retained_scenes"] == ["sc1", "sc3"]

    def test_accept_records_the_decision(self, tmp_path: Path, capsys) -> None:
        project_dir = _project(tmp_path)
        write_artifact(project_dir, "scene_plan",
                       _plan(scene2_description="a rewritten second scene"))
        exit_code = main([
            "accept", "--project", PROJECT, "--projects-dir", str(tmp_path),
            "--scene", "sc2", "--reason", "the human kept the picture",
        ])
        assert exit_code == 0
        capsys.readouterr()
        assert stale_asset_findings(project_dir, _manifest()) == []
