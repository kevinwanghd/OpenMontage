"""Contract tests for short-drama v2.9 OPEN-01..05.

Covers the opening-migration and performance-loop cards:

* **OPEN-01** — ``reference_breakdown`` schema, registration, cross-field
  semantics (unique node ids, ``changes[].node`` must reference a node).
* **OPEN-02** — the declarative ``reference_breakdown_gate`` and its
  write-time checkpoint enforcement (old checkpoints and old manifests keep
  working).
* **OPEN-03** — the "what outcome is the audience waiting for" review items in
  the manifest and the three director skills (plus the opening-first flow
  suggestion and the dual-agent critic prompt).
* **OPEN-04** — the ``performance_review`` schema and the local recording tool
  that computes ``followers_per_10k_views``.
* **OPEN-05** — the three cross-project libraries and their read/write tools.

Local only: no network, no provider call, nothing under ``projects/`` is
written by these tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from lib import checkpoint
from lib import performance_review as performance_review_tool
from lib import shortdrama_library as library
from lib.checkpoint import (
    CheckpointValidationError,
    SUPPLEMENTARY_ARTIFACTS,
    read_checkpoint,
    write_checkpoint,
)
from lib.performance_review import PerformanceReviewError
from lib.pipeline_loader import load_pipeline
from lib.shortdrama_library import ShortDramaLibraryError
from schemas.artifacts import ARTIFACT_NAMES, validate_artifact

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "pipeline_defs" / "short-drama.yaml"
MANIFEST_SCHEMA_PATH = REPO_ROOT / "schemas" / "pipelines" / "pipeline_manifest.schema.json"
SKILLS_DIR = REPO_ROOT / "skills" / "pipelines" / "short-drama"
LIBRARY_DIR = REPO_ROOT / "data" / "shortdrama_library"


# ---------------------------------------------------------------------------
# fixtures / builders
# ---------------------------------------------------------------------------


def _brief(**overrides) -> dict:
    brief = {
        "version": "1.0",
        "title": "The Last Bowl",
        "hook": "A greasy hand stops the shutter of a closing noodle shop.",
        "key_points": ["He asks", "The owner refuses", "He says why"],
        "tone": "restrained, warm",
        "style": "clean-professional",
        "target_platform": "tiktok",
        "target_duration_seconds": 120,
    }
    brief.update(overrides)
    return brief


def _five_node_breakdown(**overrides) -> dict:
    """The default five-node template from the director skill."""
    breakdown = {
        "version": "1.0",
        "source": {
            "title": "Late-night noodle shop",
            "url": "https://example.com/noodle-shop",
            "platform": "douyin",
            "selection": {
                "fresh_within_7d": True,
                "low_follower_hit": True,
                "production_feasible": True,
                "specific_hook_identified": True,
                "notes": "3.1k followers; the hand on the shutter is the hook.",
            },
        },
        "structure_name": "underdog asks for help",
        "nodes": [
            {
                "id": "n1",
                "label": "underdog",
                "what_happens": "A hungry man stands outside a closing shop.",
                "audience_state": "worry for him",
            },
            {
                "id": "n2",
                "label": "ask",
                "what_happens": "He asks for one bowl.",
                "audience_state": "hope",
            },
            {
                "id": "n3",
                "label": "refusal",
                "what_happens": "The owner says the kitchen is closed.",
                "audience_state": "tension",
            },
            {
                "id": "n4",
                "label": "truth",
                "what_happens": "He says why he needs it.",
                "audience_state": "sympathy",
            },
            {
                "id": "n5",
                "label": "rescue",
                "what_happens": "The owner cooks.",
                "audience_state": "relief",
            },
        ],
        "emotional_expectancy": "Whether he gets the bowl of noodles.",
        "kept": ["node order", "the refusal lands inside 0-6s"],
        "changes": [
            {
                "node": "n3",
                "variable": "refusal delivery",
                "from": "a spoken refusal",
                "to": "the owner flips the sign without a word",
                "knock_on": ["no dialogue in 0-6s", "the spoken line moves to n4"],
            }
        ],
        "originality": {
            "characters_rewritten": True,
            "setting_rewritten": True,
            "dialogue_rewritten": True,
            "visual_style_changed": True,
        },
    }
    breakdown.update(overrides)
    return breakdown


def _chinese_breakdown(**overrides) -> dict:
    """A breakdown whose structure, node and variable names are all Chinese.

    Regression fixture for the id-collision defect: a slug that dropped every
    non-ASCII character turned both changes below into the same
    ``<project>:unnamed:unnamed`` id, so the second write silently overwrote
    the first.
    """
    breakdown = _five_node_breakdown(
        structure_name="弱者求助五节点",
        nodes=[
            {
                "id": "弱者",
                "label": "弱者",
                "what_happens": "他站在关门的面馆外。",
                "audience_state": "替他着急",
            },
            {
                "id": "求助",
                "label": "求助",
                "what_happens": "他开口要一碗面。",
                "audience_state": "期待",
            },
            {
                "id": "被拒绝",
                "label": "被拒绝",
                "what_happens": "老板说厨房已经关了。",
                "audience_state": "紧张",
            },
        ],
        emotional_expectancy="这碗面到底吃不吃得上。",
        kept=["节点顺序", "拒绝落在前 6 秒"],
        changes=[
            {
                "node": "求助",
                "variable": "表达方式",
                "from": "台词",
                "to": "动作",
                "knock_on": ["前 6 秒无对白"],
            },
            {
                "node": "被拒绝",
                "variable": "拒绝方式",
                "from": "口头拒绝",
                "to": "老板默默翻牌",
                "knock_on": ["台词后移到下一节点"],
            },
        ],
    )
    breakdown.update(overrides)
    return breakdown


def _metrics(**overrides) -> dict:
    metrics = {
        "views": 1490200,
        "two_sec_bounce_rate": 0.2103,
        "five_sec_completion_rate": 0.6854,
        "full_completion_rate": 0.1452,
        "followers_gained": 9722,
    }
    metrics.update(overrides)
    return metrics


def _judgment(**overrides) -> dict:
    judgment = {
        "opening": "2s bounce 21% with a 5s completion of 69%: the hand holds.",
        "body": "Full completion is low; the middle sags after the refusal.",
        "follow": "9.7k followers on 1.49M views.",
        "next_variable": "Keep the refusal, change the prop.",
        "limitations": [
            "Duration and publish time differ from the benchmark; not a controlled test."
        ],
    }
    judgment.update(overrides)
    return judgment


def _record_kwargs(**overrides) -> dict:
    kwargs = {
        "episode_id": "ep01",
        "platform": "douyin",
        "published_at": "2026-12-01T20:00:00Z",
        "captured_at": "2026-12-08T09:00:00Z",
        "source": "creator-center-export",
        "duration_seconds": 125,
        "metrics": _metrics(),
        "judgment": _judgment(),
    }
    kwargs.update(overrides)
    return kwargs


def _write_idea(tmp_path, artifacts, *, status="completed", pipeline_type="short-drama"):
    return write_checkpoint(
        tmp_path,
        "proj",
        "idea",
        status,
        artifacts=artifacts,
        pipeline_type=pipeline_type,
        human_approved=True,
    )


# ---------------------------------------------------------------------------
# OPEN-01 — reference_breakdown schema + registration
# ---------------------------------------------------------------------------


class TestOpen01ReferenceBreakdown:
    def test_registered_as_supplementary_artifact(self):
        assert "reference_breakdown" in ARTIFACT_NAMES
        assert "reference_breakdown" in SUPPLEMENTARY_ARTIFACTS

    def test_default_five_node_template_passes(self):
        validate_artifact("reference_breakdown", _five_node_breakdown())

    def test_missing_emotional_expectancy_is_rejected(self):
        breakdown = _five_node_breakdown()
        del breakdown["emotional_expectancy"]
        with pytest.raises(Exception):
            validate_artifact("reference_breakdown", breakdown)

    def test_blank_emotional_expectancy_is_rejected(self):
        with pytest.raises(Exception):
            validate_artifact(
                "reference_breakdown", _five_node_breakdown(emotional_expectancy="")
            )

    def test_fewer_than_three_nodes_is_rejected(self):
        breakdown = _five_node_breakdown()
        breakdown["nodes"] = breakdown["nodes"][:2]
        with pytest.raises(Exception):
            validate_artifact("reference_breakdown", breakdown)

    @pytest.mark.parametrize(
        "field",
        [
            "characters_rewritten",
            "setting_rewritten",
            "dialogue_rewritten",
            "visual_style_changed",
        ],
    )
    def test_originality_must_be_all_true(self, field):
        breakdown = _five_node_breakdown()
        breakdown["originality"][field] = False
        with pytest.raises(Exception):
            validate_artifact("reference_breakdown", breakdown)

    def test_missing_originality_is_rejected(self):
        breakdown = _five_node_breakdown()
        del breakdown["originality"]
        with pytest.raises(Exception):
            validate_artifact("reference_breakdown", breakdown)

    def test_change_referencing_unknown_node_is_rejected(self):
        breakdown = _five_node_breakdown()
        breakdown["changes"][0]["node"] = "n9"
        with pytest.raises(Exception, match="n9"):
            validate_artifact("reference_breakdown", breakdown)

    def test_duplicate_node_ids_are_rejected(self):
        breakdown = _five_node_breakdown()
        breakdown["nodes"][1]["id"] = breakdown["nodes"][0]["id"]
        with pytest.raises(Exception, match="unique"):
            validate_artifact("reference_breakdown", breakdown)

    def test_unknown_top_level_field_is_rejected(self):
        with pytest.raises(Exception):
            validate_artifact(
                "reference_breakdown", _five_node_breakdown(shots="free text")
            )

    def test_non_underdog_structure_with_three_nodes_passes(self):
        """The five-node shape is a skill template, not a schema enum."""
        breakdown = _five_node_breakdown(
            structure_name="inheritance reveal",
            nodes=[
                {
                    "id": "a",
                    "label": "humiliation",
                    "what_happens": "She is written out of the will in public.",
                    "audience_state": "anger on her behalf",
                },
                {
                    "id": "b",
                    "label": "document",
                    "what_happens": "A sealed envelope names her.",
                    "audience_state": "curiosity",
                },
                {
                    "id": "c",
                    "label": "counterclaim",
                    "what_happens": "The family contests it.",
                    "audience_state": "dread",
                },
            ],
            changes=[
                {
                    "node": "b",
                    "variable": "prop",
                    "from": "an envelope",
                    "to": "a voicemail",
                    "knock_on": ["the reveal becomes audio, not paper"],
                }
            ],
        )
        validate_artifact("reference_breakdown", breakdown)

    def test_payoff_link_is_optional_but_shaped(self):
        validate_artifact(
            "reference_breakdown",
            _five_node_breakdown(
                payoff_link={"setup": "the sign in shot 1", "payoff": "the sign in the last shot"}
            ),
        )
        with pytest.raises(Exception):
            validate_artifact(
                "reference_breakdown", _five_node_breakdown(payoff_link={"setup": "only"})
            )

    def test_checkpoint_with_valid_breakdown_can_be_written(self, tmp_path):
        path = _write_idea(
            tmp_path,
            {
                "brief": _brief(reference_material=["https://example.com/noodle-shop"]),
                "reference_breakdown": _five_node_breakdown(),
            },
        )
        assert path.is_file()
        stored = json.loads(path.read_text(encoding="utf-8"))
        assert "reference_breakdown" in stored["artifacts"]

    def test_checkpoint_rejects_invalid_breakdown(self, tmp_path):
        breakdown = _five_node_breakdown()
        del breakdown["emotional_expectancy"]
        with pytest.raises(CheckpointValidationError, match="reference_breakdown"):
            _write_idea(
                tmp_path,
                {
                    "brief": _brief(reference_material=["https://example.com/x"]),
                    "reference_breakdown": breakdown,
                },
            )


# ---------------------------------------------------------------------------
# OPEN-02 — reference_breakdown_gate
# ---------------------------------------------------------------------------


class TestOpen02GateDeclaration:
    def test_manifest_schema_declares_the_field_with_default_false(self):
        schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
        declaration = schema["properties"]["reference_breakdown_gate"]
        assert declaration["type"] == "boolean"
        assert declaration["default"] is False

    def test_short_drama_declares_the_gate(self):
        manifest = load_pipeline("short-drama")
        assert manifest["reference_breakdown_gate"] is True
        assert checkpoint._reference_breakdown_gate("short-drama") is True

    def test_pipeline_without_the_declaration_does_not_trigger(self):
        assert checkpoint._reference_breakdown_gate("animated-explainer") is False

    def test_no_pipeline_type_means_no_gate(self):
        assert checkpoint._reference_breakdown_gate(None) is False

    def test_manifest_without_the_field_still_loads(self, tmp_path):
        """An old manifest is untouched by the new declaration."""
        (tmp_path / "legacy-drama.yaml").write_text(
            "name: legacy-drama\n"
            'version: "0.1"\n'
            "stages:\n"
            "  - name: idea\n"
            "    human_approval_default: true\n",
            encoding="utf-8",
        )
        manifest = load_pipeline("legacy-drama", defs_dir=tmp_path)
        assert "reference_breakdown_gate" not in manifest

    def test_unknown_pipeline_name_fails_closed(self):
        with pytest.raises(CheckpointValidationError):
            checkpoint._reference_breakdown_gate("no-such-pipeline")

    def test_corrupt_manifest_degrades_like_review_blocking(self, monkeypatch, caplog):
        import lib.pipeline_loader as loader

        def _boom(name, *args, **kwargs):
            raise ValueError("schema violation")

        monkeypatch.setattr(loader, "load_pipeline_readonly", _boom)
        with caplog.at_level("WARNING"):
            assert checkpoint._reference_breakdown_gate("short-drama") is False
            assert checkpoint._review_blocking("short-drama") is False
        assert "reference breakdown gate" in caplog.text


class TestOpen02CheckpointGate:
    def test_missing_breakdown_blocks_completed(self, tmp_path):
        with pytest.raises(CheckpointValidationError, match="REFERENCE BREAKDOWN GATE"):
            _write_idea(
                tmp_path,
                {"brief": _brief(reference_material=["https://example.com/noodle-shop"])},
            )

    def test_missing_breakdown_blocks_awaiting_human(self, tmp_path):
        with pytest.raises(CheckpointValidationError, match="REFERENCE BREAKDOWN GATE"):
            _write_idea(
                tmp_path,
                {"brief": _brief(reference_material=["https://example.com/noodle-shop"])},
                status="awaiting_human",
            )

    def test_valid_breakdown_passes(self, tmp_path):
        path = _write_idea(
            tmp_path,
            {
                "brief": _brief(reference_material=["https://example.com/noodle-shop"]),
                "reference_breakdown": _five_node_breakdown(),
            },
        )
        assert path.is_file()

    def test_empty_reference_material_needs_no_breakdown(self, tmp_path):
        path = _write_idea(tmp_path, {"brief": _brief(reference_material=[])})
        assert path.is_file()

    def test_missing_reference_material_needs_no_breakdown(self, tmp_path):
        path = _write_idea(tmp_path, {"brief": _brief()})
        assert path.is_file()

    def test_in_progress_heartbeat_is_not_gated(self, tmp_path):
        path = write_checkpoint(
            tmp_path,
            "proj",
            "idea",
            "in_progress",
            artifacts={"brief": _brief(reference_material=["https://example.com/x"])},
            pipeline_type="short-drama",
        )
        assert path.is_file()

    def test_manifest_without_declaration_does_not_trigger(self, tmp_path, monkeypatch):
        import lib.pipeline_loader as loader

        legacy = {
            "name": "legacy-drama",
            "version": "0.1",
            "stages": [{"name": "idea", "human_approval_default": False}],
        }
        monkeypatch.setattr(
            loader, "load_pipeline_readonly", lambda name, *a, **k: legacy
        )
        path = write_checkpoint(
            tmp_path,
            "proj",
            "idea",
            "completed",
            artifacts={"brief": _brief(reference_material=["https://example.com/x"])},
            pipeline_type="legacy-drama",
            human_approved=True,
        )
        assert path.is_file()

    def test_gate_is_write_time_only(self, tmp_path):
        """Reading an old checkpoint must not re-run the new gate."""
        legacy_checkpoint = {
            "version": "1.0",
            "project_id": "proj",
            "pipeline_type": "short-drama",
            "stage": "idea",
            "status": "completed",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "checkpoint_policy": "manual_all",
            "human_approval_required": True,
            "human_approved": True,
            "artifacts": {
                "brief": _brief(reference_material=["https://example.com/noodle-shop"])
            },
        }
        checkpoint.validate_checkpoint(legacy_checkpoint)  # must not raise

        project_dir = tmp_path / "proj"
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "checkpoint_idea.json").write_text(
            json.dumps(legacy_checkpoint, ensure_ascii=False), encoding="utf-8"
        )
        loaded = read_checkpoint(tmp_path, "proj", "idea")
        assert loaded is not None
        assert loaded["status"] == "completed"
        assert "reference_breakdown" not in loaded["artifacts"]


# ---------------------------------------------------------------------------
# OPEN-03 — "the outcome the audience is waiting for"
# ---------------------------------------------------------------------------


def _manifest_raw() -> dict:
    return yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))


def _stage(name: str) -> dict:
    return next(stage for stage in _manifest_raw()["stages"] if stage["name"] == name)


def _skill(name: str) -> str:
    return (SKILLS_DIR / name).read_text(encoding="utf-8")


IDEA_FOCUS_BEFORE = [
    "The hook lands inside the first 2-3 seconds and is stated as a visible conflict, not a title card",
    "One-sentence selling proposition is explicit",
    "Target audience, language, platform, and target duration are explicit",
    "Series continuity fields (series_id, episode_number) are recorded when this episode is not standalone",
]
BEAT_MAP_FOCUS_BEFORE = [
    "120-second retention shape is explicit (HOOK 0-3s, SETUP, RISING, MID-TURN, ESCALATION, CLIMAX, RESOLUTION)",
    "At least one beat or hook candidate every 15 seconds",
    "Conflict escalation curve and reversal positions are marked",
    "Machine-checkable hook density is satisfiable from the beat list alone",
]
ASSEMBLY_FOCUS_BEFORE = [
    "Visual change every 1-3 seconds; cuts land on beat",
    "Subtitle line breaks follow spoken phrasing and stay inside the safe area",
    "Loudness measures -14 LUFS (+/-1 LU) and true peak <= -1 dBTP",
    "render_runtime is carried unchanged from proposal",
]


class TestOpen03Manifest:
    def test_idea_review_focus_names_the_outcome(self):
        focus = _stage("idea")["review_focus"]
        assert any(
            "who the audience worries about" in item
            and "what outcome they are waiting for" in item
            and "director_brief.dramatic_question" in item
            for item in focus
        ), focus

    def test_beat_map_review_focus_names_the_expectation(self):
        focus = _stage("beat_map")["review_focus"]
        assert any(
            "0–10s establishes the expectation" in item
            and "hardship + request" in item
            and "obstacle/refusal" in item
            and "hook_candidate" in item
            for item in focus
        ), focus

    def test_assembly_review_focus_keeps_the_expectation(self):
        focus = _stage("assembly")["review_focus"]
        assert any(
            "first 5/10 seconds keep the expectation intact through the cut" in item
            for item in focus
        ), focus

    def test_existing_review_focus_entries_are_untouched(self):
        manifest = _manifest_raw()
        stages = {stage["name"]: stage for stage in manifest["stages"]}
        for stage_name, before in (
            ("idea", IDEA_FOCUS_BEFORE),
            ("beat_map", BEAT_MAP_FOCUS_BEFORE),
            ("assembly", ASSEMBLY_FOCUS_BEFORE),
        ):
            focus = stages[stage_name]["review_focus"]
            for entry in before:
                assert entry in focus, f"{stage_name} lost {entry!r}"

    def test_idea_stage_produces_the_breakdown(self):
        assert "reference_breakdown" in _stage("idea")["produces"]


class TestOpen03Skills:
    def test_idea_director_declares_the_breakdown_output(self):
        text = _skill("idea-director.md")
        front_matter = text.split("---", 2)[1]
        data = yaml.safe_load(front_matter)
        assert "reference_breakdown" in data["outputs"]
        assert data["schemas"]["reference_breakdown"] == (
            "schemas/artifacts/reference_breakdown.schema.json"
        )

    def test_idea_director_documents_the_breakdown_and_migrations(self):
        text = _skill("idea-director.md")
        for token in (
            "reference_breakdown.json",
            "emotional_expectancy",
            "dramatic_question",
            "fresh_within_7d",
            "originality",
            "underdog",
            "asks for help",
            "is refused",
            "tells the truth",
            "is helped",
            "Turn a line into an action",
            "Swap a prop",
            "Add the missing causality",
            "shortdrama_library query",
            "has_published_data",
        ):
            assert token in text, f"idea-director.md missing {token!r}"

    def test_beat_map_director_documents_the_expectation(self):
        text = _skill("beat-map-director.md")
        for token in ("0-10s", "hardship", "request", "obstacle or refusal", "hook_candidate"):
            assert token in text, f"beat-map-director.md missing {token!r}"

    def test_assembly_director_documents_the_expectation_check(self):
        text = _skill("assembly-director.md")
        assert "first 5 seconds" in text
        assert "first 10 seconds" in text
        assert "expectation" in text

    def test_keyframe_and_shot_gen_suggest_opening_first(self):
        for name in ("keyframe-director.md", "shot-gen-director.md"):
            text = _skill(name)
            assert "0-10s" in text, f"{name} missing the opening-first suggestion"
            assert "flow suggestion" in text

    def test_dual_agent_critic_checks_the_expectation(self):
        prompts = yaml.safe_load(_skill("dual-agent-prompts.yaml"))
        assert "expectation" in prompts["critic_system"]
        assert "expectation" in prompts["director_critic_system"]

    @pytest.mark.parametrize(
        "name",
        ["idea-director.md", "beat-map-director.md", "assembly-director.md"],
    )
    def test_existing_skill_sections_are_preserved(self, name):
        """The additions must not replace any existing template section."""
        text = _skill(name)
        for heading in (
            "## When to Use",
            "## Inputs",
            "## Outputs",
            "## Slots",
            "## Gates",
            "## Failure Modes",
            "## Process",
            "## Self-Evaluate",
        ):
            assert heading in text, f"{name} lost {heading!r}"


# ---------------------------------------------------------------------------
# OPEN-04 — performance_review schema + recording tool
# ---------------------------------------------------------------------------


class TestOpen04Schema:
    def test_registered_as_supplementary_artifact(self):
        assert "performance_review" in ARTIFACT_NAMES
        assert "performance_review" in SUPPLEMENTARY_ARTIFACTS

    def test_valid_review_passes(self):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs()
        )
        validate_artifact("performance_review", payload)

    def test_missing_limitations_is_rejected(self):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs()
        )
        del payload["judgment"]["limitations"]
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)

    def test_empty_limitations_is_rejected(self):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs(judgment=_judgment(limitations=[]))
        )
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)

    @pytest.mark.parametrize(
        "field,value",
        [
            ("two_sec_bounce_rate", 1.4),
            ("two_sec_bounce_rate", -0.1),
            ("five_sec_completion_rate", 2),
            ("full_completion_rate", -1),
        ],
    )
    def test_rate_outside_zero_to_one_is_rejected(self, field, value):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs(metrics=_metrics(**{field: value}))
        )
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)

    @pytest.mark.parametrize(
        "field",
        [
            "views",
            "two_sec_bounce_rate",
            "five_sec_completion_rate",
            "full_completion_rate",
            "followers_gained",
        ],
    )
    def test_missing_metric_field_is_rejected(self, field):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs()
        )
        del payload["metrics"][field]
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)

    def test_missing_metrics_block_is_rejected(self):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs()
        )
        del payload["metrics"]
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)

    def test_unknown_source_is_rejected(self):
        payload = performance_review_tool.build_performance_review(
            project_id="proj", **_record_kwargs(source="scraped")
        )
        with pytest.raises(Exception):
            validate_artifact("performance_review", payload)


class TestOpen04Tool:
    @pytest.mark.parametrize(
        "views,followers,expected",
        [(1490200, 9722, 65.2), (1033100, 522, 5.1)],
    )
    def test_followers_per_10k_views(self, views, followers, expected):
        assert (
            performance_review_tool.compute_followers_per_10k_views(views, followers)
            == expected
        )

    def test_zero_views_refuses_and_writes_nothing(self, tmp_path):
        project_dir = tmp_path / "proj"
        with pytest.raises(PerformanceReviewError, match="views"):
            performance_review_tool.record_performance_review(
                project_dir, **_record_kwargs(metrics=_metrics(views=0))
            )
        assert not (project_dir / "artifacts" / "performance_review.json").exists()

    def test_written_file_lives_in_project_artifacts_and_validates(self, tmp_path):
        project_dir = tmp_path / "proj"
        result = performance_review_tool.record_performance_review(
            project_dir, **_record_kwargs()
        )
        path = Path(result["path"])
        assert path == project_dir / "artifacts" / "performance_review.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        validate_artifact("performance_review", payload)
        assert payload["derived"]["followers_per_10k_views"] == 65.2
        assert payload["project_id"] == "proj"

    def test_returns_the_three_metric_buckets(self, tmp_path):
        result = performance_review_tool.record_performance_review(
            tmp_path / "proj", **_record_kwargs()
        )
        assert set(result["metric_labels"]) == {"opening", "body", "follow"}
        assert set(result["metric_buckets"]) == {"opening", "body", "follow"}
        assert result["metric_buckets"]["opening"]["two_sec_bounce_rate"] == 0.2103
        assert result["metric_buckets"]["body"]["full_completion_rate"] == 0.1452
        assert result["metric_buckets"]["follow"]["followers_per_10k_views"] == 65.2

    def test_invalid_payload_is_rejected_without_writing(self, tmp_path):
        project_dir = tmp_path / "proj"
        judgment = _judgment()
        del judgment["limitations"]
        with pytest.raises(PerformanceReviewError):
            performance_review_tool.record_performance_review(
                project_dir, **_record_kwargs(judgment=judgment)
            )
        assert not (project_dir / "artifacts" / "performance_review.json").exists()

    def test_delivered_render_is_never_touched(self, tmp_path):
        project_dir = tmp_path / "proj"
        renders = project_dir / "renders"
        renders.mkdir(parents=True)
        delivered = renders / "final.mp4"
        delivered.write_bytes(b"delivered-bytes")
        before = delivered.read_bytes()

        performance_review_tool.record_performance_review(project_dir, **_record_kwargs())

        assert delivered.read_bytes() == before
        assert sorted(p.name for p in renders.iterdir()) == ["final.mp4"]
        written = sorted(
            p.relative_to(project_dir).as_posix()
            for p in project_dir.rglob("*")
            if p.is_file()
        )
        assert written == ["artifacts/performance_review.json", "renders/final.mp4"]

    def test_cli_records_a_review(self, tmp_path, capsys):
        project_dir = tmp_path / "proj"
        exit_code = performance_review_tool.main(
            [
                "--project-dir",
                str(project_dir),
                "--episode-id",
                "ep01",
                "--platform",
                "douyin",
                "--published-at",
                "2026-12-01T20:00:00Z",
                "--captured-at",
                "2026-12-08T09:00:00Z",
                "--source",
                "manual-entry",
                "--duration-seconds",
                "125",
                "--views",
                "1033100",
                "--two-sec-bounce-rate",
                "0.17",
                "--five-sec-completion-rate",
                "0.58",
                "--full-completion-rate",
                "0.11",
                "--followers-gained",
                "522",
                "--opening",
                "opening read",
                "--body",
                "body read",
                "--follow",
                "follow read",
                "--next-variable",
                "change the prop",
                "--limitation",
                "not a controlled test",
            ]
        )
        assert exit_code == 0
        payload = json.loads(
            (project_dir / "artifacts" / "performance_review.json").read_text(
                encoding="utf-8"
            )
        )
        assert payload["derived"]["followers_per_10k_views"] == 5.1
        assert payload["source"] == "manual-entry"
        assert "opening" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# OPEN-05 — the three libraries
# ---------------------------------------------------------------------------


class TestOpen05LibraryFiles:
    @pytest.mark.parametrize(
        "name", ["structures.yaml", "variables.yaml", "experiments.yaml"]
    )
    def test_repo_library_file_exists_and_reloads(self, name):
        path = LIBRARY_DIR / name
        assert path.is_file(), f"missing library file {path}"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["version"] == "1.0"
        assert isinstance(data["entries"], list)


class TestOpen05RecordBreakdown:
    def test_writes_structures_and_variables(self, tmp_path):
        library_dir = tmp_path / "library"
        result = library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj",
            source_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
            recorded_at="2026-12-17T00:00:00+00:00",
        )
        assert result["structure"]["created"] is True
        assert result["variables"][0]["created"] is True

        structures = yaml.safe_load(
            (library_dir / "structures.yaml").read_text(encoding="utf-8")
        )
        entry = structures["entries"][0]
        assert entry["structure_name"] == "underdog asks for help"
        assert [node["label"] for node in entry["nodes"]] == [
            "underdog",
            "ask",
            "refusal",
            "truth",
            "rescue",
        ]
        assert all("audience_state" in node for node in entry["nodes"])
        # the benchmark's concrete plot text is never stored
        assert all("what_happens" not in node for node in entry["nodes"])
        assert entry["emotional_expectancy"] == "Whether he gets the bowl of noodles."
        assert entry["source"]["url"] == "https://example.com/noodle-shop"
        assert entry["provenance"] == {
            "project_id": "proj",
            "recorded_at": "2026-12-17T00:00:00+00:00",
            "source_path": "artifacts/reference_breakdown.json",
        }

        variables = yaml.safe_load(
            (library_dir / "variables.yaml").read_text(encoding="utf-8")
        )
        variable = variables["entries"][0]
        assert variable["node"] == "n3"
        assert variable["variable"] == "refusal delivery"
        assert variable["from"] == "a spoken refusal"
        assert variable["to"] == "the owner flips the sign without a word"
        assert variable["knock_on"] == [
            "no dialogue in 0-6s",
            "the spoken line moves to n4",
        ]
        assert variable["provenance"]["project_id"] == "proj"

    def test_repeat_write_is_idempotent(self, tmp_path):
        library_dir = tmp_path / "library"
        for _ in range(2):
            library.record_breakdown(
                _five_node_breakdown(),
                project_id="proj",
                source_path="artifacts/reference_breakdown.json",
                library_dir=library_dir,
            )
        structures = library.load_library("structures", library_dir)["entries"]
        variables = library.load_library("variables", library_dir)["entries"]
        assert len(structures) == 1
        assert len(variables) == 1

    def test_chinese_names_do_not_collide(self, tmp_path):
        """Two Chinese node/variable changes must stay two entries.

        Regression: a slug that dropped non-ASCII characters produced
        ``p1:unnamed:unnamed`` for both changes, so the second silently
        overwrote the first and one variable was lost.
        """
        library_dir = tmp_path / "library"
        result = library.record_breakdown(
            _chinese_breakdown(),
            project_id="p1",
            source_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
        )
        assert result["structure"]["created"] is True
        assert [item["created"] for item in result["variables"]] == [True, True]

        structures = library.load_library("structures", library_dir)["entries"]
        variables = library.load_library("variables", library_dir)["entries"]
        assert len(structures) == 1
        assert len(variables) == 2
        ids = [entry["id"] for entry in variables]
        assert len(set(ids)) == 2
        assert all(entry_id != "p1:unnamed:unnamed" for entry_id in ids)
        assert {entry["node"] for entry in variables} == {"求助", "被拒绝"}
        assert {entry["variable"] for entry in variables} == {"表达方式", "拒绝方式"}
        assert {entry["from"] for entry in variables} == {"台词", "口头拒绝"}
        # the readable part of the id keeps the Unicode name
        assert "弱者求助五节点" in structures[0]["id"]

    def test_two_chinese_structure_names_get_distinct_ids(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _chinese_breakdown(),
            project_id="p1",
            source_path="a.json",
            library_dir=library_dir,
        )
        library.record_breakdown(
            _chinese_breakdown(structure_name="继承反转三节点"),
            project_id="p1",
            source_path="b.json",
            library_dir=library_dir,
        )
        entries = library.load_library("structures", library_dir)["entries"]
        assert len(entries) == 2
        assert len({entry["id"] for entry in entries}) == 2
        assert {entry["structure_name"] for entry in entries} == {
            "弱者求助五节点",
            "继承反转三节点",
        }

    def test_chinese_breakdown_rewrite_is_idempotent(self, tmp_path):
        library_dir = tmp_path / "library"
        first = library.record_breakdown(
            _chinese_breakdown(),
            project_id="p1",
            source_path="card.json",
            library_dir=library_dir,
        )
        second = library.record_breakdown(
            _chinese_breakdown(),
            project_id="p1",
            source_path="card.json",
            library_dir=library_dir,
        )
        assert second["structure"]["created"] is False
        assert [item["created"] for item in second["variables"]] == [False, False]
        assert second["structure"]["id"] == first["structure"]["id"]
        assert [item["id"] for item in second["variables"]] == [
            item["id"] for item in first["variables"]
        ]
        assert len(library.load_library("structures", library_dir)["entries"]) == 1
        assert len(library.load_library("variables", library_dir)["entries"]) == 2

    def test_slug_is_stable_and_collision_free(self):
        """Same value -> same id; different values -> different ids.

        The readable slug is lossy (punctuation collapses, and an all-Chinese
        name used to collapse to ``unnamed``), so the digest must keep values
        that only differ by punctuation apart.
        """
        assert library._slug("求助") == library._slug("求助")
        assert library._slug("a/b") != library._slug("a b")
        assert library._slug("a-b") != library._slug("a b")
        assert library._slug("求助") != library._slug("被拒绝")
        assert library._slug(None) != library._slug("")
        for value in ("弱者求助五节点", "求助", "表达方式", "underdog asks for help"):
            assert "unnamed" not in library._slug(value)

    def test_second_project_gets_its_own_entry(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj-a",
            source_path="a.json",
            library_dir=library_dir,
        )
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj-b",
            source_path="b.json",
            library_dir=library_dir,
        )
        entries = library.load_library("structures", library_dir)["entries"]
        assert {entry["provenance"]["project_id"] for entry in entries} == {
            "proj-a",
            "proj-b",
        }

    def test_invalid_breakdown_is_refused(self, tmp_path):
        library_dir = tmp_path / "library"
        breakdown = _five_node_breakdown()
        del breakdown["emotional_expectancy"]
        with pytest.raises(ShortDramaLibraryError):
            library.record_breakdown(
                breakdown,
                project_id="proj",
                source_path="artifacts/reference_breakdown.json",
                library_dir=library_dir,
            )
        assert not (library_dir / "structures.yaml").exists()

    def test_library_write_never_touches_projects(self, tmp_path):
        project_dir = tmp_path / "proj"
        (project_dir / "artifacts").mkdir(parents=True)
        card = project_dir / "artifacts" / "reference_breakdown.json"
        card.write_text(json.dumps(_five_node_breakdown()), encoding="utf-8")
        before = {
            str(p.relative_to(project_dir)): p.read_bytes()
            for p in project_dir.rglob("*")
            if p.is_file()
        }

        library.record_breakdown(
            json.loads(card.read_text(encoding="utf-8")),
            project_id="proj",
            source_path=str(card),
            library_dir=tmp_path / "library",
        )

        after = {
            str(p.relative_to(project_dir)): p.read_bytes()
            for p in project_dir.rglob("*")
            if p.is_file()
        }
        assert after == before


class TestOpen05RecordExperiment:
    def _review(self, **overrides) -> dict:
        return performance_review_tool.build_performance_review(
            project_id=overrides.pop("project_id", "proj"), **_record_kwargs(**overrides)
        )

    def test_writes_an_experiment_entry(self, tmp_path):
        library_dir = tmp_path / "library"
        result = library.record_experiment(
            self._review(),
            source_path="artifacts/performance_review.json",
            breakdown=_five_node_breakdown(),
            breakdown_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
            recorded_at="2026-12-17T00:00:00+00:00",
        )
        assert result["experiment"]["created"] is True

        entries = library.load_library("experiments", library_dir)["entries"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["project_id"] == "proj"
        assert entry["episode_id"] == "ep01"
        assert entry["breakdown_ref"] == "artifacts/reference_breakdown.json"
        assert entry["structure_name"] == "underdog asks for help"
        assert entry["changes"][0]["variable"] == "refusal delivery"
        assert entry["metrics"]["views"] == 1490200
        assert entry["derived"]["followers_per_10k_views"] == 65.2
        assert entry["judgment"]["next_variable"].startswith("Keep the refusal")
        assert entry["captured_at"] == "2026-12-08T09:00:00Z"
        assert entry["provenance"]["project_id"] == "proj"
        assert entry["provenance"]["source_path"] == "artifacts/performance_review.json"
        assert (
            entry["provenance"]["breakdown_source_path"]
            == "artifacts/reference_breakdown.json"
        )

    def test_update_by_id_keeps_old_fields(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_experiment(
            self._review(),
            source_path="artifacts/performance_review.json",
            breakdown=_five_node_breakdown(),
            breakdown_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
        )
        # second review of the same episode, this time without the breakdown
        result = library.record_experiment(
            self._review(metrics=_metrics(views=2000000, followers_gained=1000)),
            source_path="artifacts/performance_review.json",
            library_dir=library_dir,
        )
        assert result["experiment"]["created"] is False

        entries = library.load_library("experiments", library_dir)["entries"]
        assert len(entries) == 1
        entry = entries[0]
        assert entry["metrics"]["views"] == 2000000  # updated
        assert entry["structure_name"] == "underdog asks for help"  # kept
        assert entry["changes"][0]["node"] == "n3"  # kept
        assert entry["breakdown_ref"] == "artifacts/reference_breakdown.json"  # kept

    def test_positive_and_negative_results_are_both_kept(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_experiment(
            self._review(),
            source_path="good.json",
            library_dir=library_dir,
        )
        library.record_experiment(
            self._review(
                project_id="proj-b",
                episode_id="ep02",
                metrics=_metrics(views=40000, followers_gained=3),
            ),
            source_path="bad.json",
            library_dir=library_dir,
        )
        entries = library.load_library("experiments", library_dir)["entries"]
        assert len(entries) == 2
        assert {entry["project_id"] for entry in entries} == {"proj", "proj-b"}

    def test_invalid_review_is_refused(self, tmp_path):
        library_dir = tmp_path / "library"
        review = self._review()
        del review["judgment"]["limitations"]
        with pytest.raises(ShortDramaLibraryError):
            library.record_experiment(
                review, source_path="artifacts/performance_review.json",
                library_dir=library_dir,
            )
        assert not (library_dir / "experiments.yaml").exists()


class TestOpen05Query:
    def test_records_carry_has_published_data(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj",
            source_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
        )

        before = library.query_library(library_dir=library_dir)
        assert before["counts"]["records"] == 2
        assert all(record["has_published_data"] is False for record in before["records"])
        assert len(before["unverified"]) == 2

        library.record_experiment(
            performance_review_tool.build_performance_review(
                project_id="proj", **_record_kwargs()
            ),
            source_path="artifacts/performance_review.json",
            breakdown=_five_node_breakdown(),
            breakdown_path="artifacts/reference_breakdown.json",
            library_dir=library_dir,
        )

        after = library.query_library(library_dir=library_dir)
        assert after["counts"]["records"] == 3
        assert all(record["has_published_data"] is True for record in after["records"])
        assert after["unverified"] == []
        assert {record["library"] for record in after["records"]} == {
            "structures",
            "variables",
            "experiments",
        }

    def test_query_is_read_only(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj",
            source_path="card.json",
            library_dir=library_dir,
        )
        snapshot = {
            path.name: path.read_bytes() for path in library_dir.glob("*.yaml")
        }
        library.query_library(structure_name="underdog", library_dir=library_dir)
        assert {
            path.name: path.read_bytes() for path in library_dir.glob("*.yaml")
        } == snapshot

    def test_filters_by_structure_node_and_variable(self, tmp_path):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj",
            source_path="card.json",
            library_dir=library_dir,
        )
        library.record_breakdown(
            _five_node_breakdown(
                structure_name="inheritance reveal",
                nodes=[
                    {
                        "id": "a",
                        "label": "humiliation",
                        "what_happens": "She is written out in public.",
                        "audience_state": "anger",
                    },
                    {
                        "id": "b",
                        "label": "document",
                        "what_happens": "An envelope names her.",
                        "audience_state": "curiosity",
                    },
                    {
                        "id": "c",
                        "label": "counterclaim",
                        "what_happens": "The family contests it.",
                        "audience_state": "dread",
                    },
                ],
                changes=[
                    {
                        "node": "b",
                        "variable": "prop",
                        "from": "an envelope",
                        "to": "a voicemail",
                        "knock_on": ["the reveal becomes audio"],
                    }
                ],
            ),
            project_id="proj-b",
            source_path="card-b.json",
            library_dir=library_dir,
        )

        by_structure = library.query_library(
            structure_name="inheritance", library_dir=library_dir
        )
        assert {record["entry"]["provenance"]["project_id"] for record in by_structure["records"]} == {
            "proj-b"
        }

        by_node = library.query_library(node="refusal", library_dir=library_dir)
        assert by_node["counts"]["records"] == 2  # structure + variable of proj
        assert all(
            record["entry"]["provenance"]["project_id"] == "proj"
            for record in by_node["records"]
        )

        by_variable = library.query_library(
            variable="refusal delivery", library_dir=library_dir
        )
        assert by_variable["counts"]["records"] == 1
        assert by_variable["records"][0]["library"] == "variables"

    def test_query_cli_returns_json(self, tmp_path, capsys):
        library_dir = tmp_path / "library"
        library.record_breakdown(
            _five_node_breakdown(),
            project_id="proj",
            source_path="card.json",
            library_dir=library_dir,
        )
        exit_code = library.main(
            ["query", "--structure-name", "underdog", "--library-dir", str(library_dir)]
        )
        assert exit_code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["counts"]["records"] == 2
