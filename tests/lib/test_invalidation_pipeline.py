"""CARD-T13 — generalized invalidation: per-pipeline node mapping.

Acceptance: 改一个 scene 的提示词，只有该 scene 及下游重算。The mapping is
derived from the canonical artifacts, scene-granular, and independent of the
write-time sink in :mod:`lib.artifact_write` (the two halves of T13 can be
reverted separately).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from lib.invalidation import (
    PIPELINE_ARTIFACT_NODES,
    InvalidationError,
    PipelineInvalidation,
    map_pipeline_nodes,
)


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


def _plan() -> dict:
    return {
        "version": "1.0",
        "style_playbook": "clean-professional",
        "scenes": [
            {"id": f"sc{i}", "type": "generated", "description": f"prompt {i}",
             "start_seconds": 10 * (i - 1), "end_seconds": 10 * i,
             "script_section_id": f"s{i}"}
            for i in (1, 2, 3)
        ],
    }


def _manifest() -> dict:
    return {
        "version": "1.0",
        "assets": [
            {"id": f"a{i}", "type": "video", "path": f"assets/video/sc{i}.mp4",
             "source_tool": "video_selector", "scene_id": f"sc{i}"}
            for i in (1, 2, 3)
        ] + [
            {"id": "music_bed", "type": "music", "path": "assets/music/bed.mp3",
             "source_tool": "music_gen", "scene_id": "general"},
        ],
    }


@pytest.fixture()
def pipe(tmp_path: Path) -> PipelineInvalidation:
    p = PipelineInvalidation("demo-project", projects_dir=tmp_path)
    p.sync(script=_script(), scene_plan=_plan(), asset_manifest=_manifest(),
           edit_decisions={"version": "1.0"}, render_report={"version": "1.0"})
    return p


class TestMapping:

    def test_artifact_node_names_are_the_canonical_stages(self) -> None:
        assert set(PIPELINE_ARTIFACT_NODES.values()) == {
            "script", "scene_plan", "asset_manifest", "edit", "compose"}

    def test_scene_and_asset_units_are_nodes(self) -> None:
        nodes, edges = map_pipeline_nodes(
            _script(), _plan(), _manifest(),
            edit_decisions={"version": "1.0"}, render_report={"version": "1.0"},
        )
        for i in (1, 2, 3):
            assert f"scene:sc{i}" in nodes
            assert f"assets:sc{i}" in nodes
        assert "assets:general" in nodes  # the music bed is unscoped
        assert ("scene:sc2", "assets:sc2") in edges
        assert ("assets:sc2", "edit") in edges
        assert ("edit", "compose") in edges

    def test_map_is_pure(self) -> None:
        a, ea = map_pipeline_nodes(_script(), _plan(), _manifest())
        b, eb = map_pipeline_nodes(_script(), _plan(), _manifest())
        assert a == b and ea == eb


class TestSceneGranularity:

    def test_one_scene_change_recomputes_only_that_scene_and_downstream(
            self, pipe: PipelineInvalidation) -> None:
        report = pipe.scene_prompt_changed("sc2", new_prompt="rewritten shot")

        assert report["recompute"] == ["assets:sc2", "compose", "edit", "scene:sc2"]
        assert report["untouched_scenes"] == ["scene:sc1", "scene:sc3"]
        stale = pipe.stale_units()
        assert stale["stale_scenes"] == ["sc2"]
        assert stale["current_scenes"] == ["sc1", "sc3"]

    def test_sibling_asset_survives(self, pipe: PipelineInvalidation) -> None:
        pipe.scene_prompt_changed("sc2")
        stale = set(pipe.stale_units()["stale_nodes"])
        assert "assets:sc1" not in stale
        assert "assets:sc3" not in stale

    def test_second_scene_change_adds_only_its_own_unit(self,
            pipe: PipelineInvalidation) -> None:
        pipe.scene_prompt_changed("sc2")
        report = pipe.scene_prompt_changed("sc3", new_prompt="another rewrite")
        assert "assets:sc3" in report["recompute"]
        assert set(pipe.stale_units()["stale_scenes"]) == {"sc2", "sc3"}

    def test_unknown_scene_fails_fast(self, pipe: PipelineInvalidation) -> None:
        with pytest.raises(InvalidationError):
            pipe.scene_prompt_changed("sc404")

    def test_change_without_sync_fails_fast(self, tmp_path: Path) -> None:
        p = PipelineInvalidation("unsynced", projects_dir=tmp_path)
        with pytest.raises(InvalidationError):
            p.scene_prompt_changed("sc1")


class TestSectionGranularity:

    def test_section_change_touches_only_its_scene(self,
            pipe: PipelineInvalidation) -> None:
        report = pipe.script_section_changed("s2")
        assert "scene:sc2" in report["affected"]
        assert "scene:sc1" not in report["affected"]
        assert "scene:sc3" not in report["affected"]

    def test_script_change_touches_every_section(self,
            pipe: PipelineInvalidation) -> None:
        report = pipe.log.invalidate("script", reason="full rewrite")
        assert {"section:s1", "section:s2", "section:s3"} <= set(report["affected"])


class TestSyncIdempotence:

    def test_resync_with_same_content_creates_no_versions(
            self, pipe: PipelineInvalidation) -> None:
        events_before = len(pipe.log.events())
        summary = pipe.sync(script=_script(), scene_plan=_plan(),
                            asset_manifest=_manifest(),
                            edit_decisions={"version": "1.0"},
                            render_report={"version": "1.0"})
        assert summary["changed_nodes"] == []
        assert len(pipe.log.events()) == events_before  # no version churn

    def test_asset_change_syncs_a_new_unit_version(self,
            pipe: PipelineInvalidation) -> None:
        manifest = _manifest()
        manifest["assets"][0]["path"] = "assets/video/sc1_v2.mp4"
        summary = pipe.sync(script=_script(), scene_plan=_plan(),
                            asset_manifest=manifest,
                            edit_decisions={"version": "1.0"},
                            render_report={"version": "1.0"})
        assert "assets:sc1" in summary["changed_nodes"]

    def test_log_lives_under_the_pipeline_scope(self, tmp_path: Path) -> None:
        p = PipelineInvalidation("demo-project", projects_dir=tmp_path)
        p.sync(scene_plan=_plan())
        assert (tmp_path / "demo-project" / "_pipeline" / "invalidation.jsonl").is_file()
        assert not (tmp_path / "demo-project" / "artifacts").exists()


class TestReviewsFollowUnits:

    def test_review_of_a_scene_goes_stale_with_the_scene(self,
            pipe: PipelineInvalidation) -> None:
        pipe.log.register_review("sc2-visual", targets=["assets:sc2"])
        report = pipe.scene_prompt_changed("sc2")
        assert "review:sc2-visual" in report["affected"]
        # a review of a sibling stays current
        pipe.log.register_review("sc1-visual", targets=["assets:sc1"])
        assert "review:sc1-visual" not in pipe.stale_units()["stale_nodes"]
