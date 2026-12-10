"""CARD-T13 — deterministic acceptance at artifact write time.

The checks that used to run at the stage-completion gate now run *before* the
artifact reaches the disk: schema, reference integrity, sha256 and the
voice/character identity. A broken artifact must never become a file that
two more stages are built on.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from lib import artifact_write

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "gate" / "male_voice_incident.json"


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _project(tmp_path: Path, manifest_name: str = "good_female_voice") -> Path:
    """Materialise a project with character cards, one audio asset, a plan."""
    data = _fixture()
    project = tmp_path / "proj"
    (project / "artifacts" / "characters").mkdir(parents=True, exist_ok=True)
    (project / "ep01" / "assets").mkdir(parents=True, exist_ok=True)

    for character_id, card in data["character_cards"].items():
        (project / "artifacts" / "characters" / f"{character_id}.json").write_text(
            json.dumps(card, ensure_ascii=False), encoding="utf-8"
        )

    audio_path = project / "ep01" / "assets" / "tts_s2_nora.mp3"
    audio_path.write_bytes(b"fake-mp3")
    digest = hashlib.sha256(b"fake-mp3").hexdigest()

    manifest = json.loads(json.dumps(data["manifests"][manifest_name]))
    for asset in manifest.get("assets", []):
        provenance = asset.get("provenance")
        if isinstance(provenance, dict) and provenance.get("sha256") == "FILE_HASH":
            provenance["sha256"] = digest

    # the scene the asset belongs to, so the reference check has a plan to
    # judge against
    (project / "artifacts" / "scene_plan.json").write_text(
        json.dumps({
            "version": "1.0",
            "scenes": [{
                "id": "m1_002",
                "type": "generated",
                "description": "a scene",
                "start_seconds": 0,
                "end_seconds": 5,
            }],
        }),
        encoding="utf-8",
    )
    return project, manifest


class TestSchemaAtWriteTime:

    def test_invalid_payload_never_reaches_the_disk(self, tmp_path: Path) -> None:
        project, _ = _project(tmp_path)
        original = (project / "artifacts" / "scene_plan.json").read_text(encoding="utf-8")
        broken = {"version": "1.0", "scenes": [{"id": "sc1"}]}  # missing required fields

        with pytest.raises(artifact_write.ArtifactWriteError) as excinfo:
            artifact_write.write_artifact(project, "scene_plan", broken)

        assert "scene_plan" in str(excinfo.value)
        # a refused write must leave the previous artifact byte-identical:
        # half-written or replaced artifacts are what the sink exists to stop
        assert (project / "artifacts" / "scene_plan.json").read_text(encoding="utf-8") == original

    def test_valid_payload_is_written(self, tmp_path: Path) -> None:
        project, _ = _project(tmp_path)
        plan = {
            "version": "1.0",
            "scenes": [{
                "id": "sc1",
                "type": "text_card",
                "description": "a title card",
                "start_seconds": 0,
                "end_seconds": 3,
            }],
        }
        path = artifact_write.write_artifact(project, "scene_plan", plan)
        assert path.is_file()
        assert json.loads(path.read_text(encoding="utf-8")) == plan

    def test_asset_manifest_schema_accepts_provenance(self, tmp_path: Path) -> None:
        """The schema and the gate must agree on the provenance block."""
        project, manifest = _project(tmp_path)
        report = artifact_write.validate_payload(project, "asset_manifest", manifest)
        assert report["blocking"] == []

    def test_unknown_artifact_name_is_not_blocked(self, tmp_path: Path) -> None:
        project, _ = _project(tmp_path)
        report = artifact_write.validate_payload(project, "not_a_known_artifact", {"x": 1})
        assert report["blocking"] == []


class TestReferenceIntegrity:

    def test_unknown_scene_reference_blocks_the_write(self, tmp_path: Path) -> None:
        project, manifest = _project(tmp_path)
        manifest["assets"][0]["scene_id"] = "does_not_exist"

        with pytest.raises(artifact_write.ArtifactWriteError) as excinfo:
            artifact_write.write_artifact(project, "asset_manifest", manifest)

        assert "does not exist" in str(excinfo.value)
        assert not (project / "artifacts" / "asset_manifest.json").exists()

    def test_unknown_script_section_blocks_the_write(self, tmp_path: Path) -> None:
        project, _ = _project(tmp_path)
        (project / "artifacts" / "script.json").write_text(
            json.dumps({
                "version": "1.0",
                "title": "t",
                "total_duration_seconds": 5,
                "sections": [{"id": "s1", "text": "hi", "start_seconds": 0, "end_seconds": 5}],
            }),
            encoding="utf-8",
        )
        plan = {
            "version": "1.0",
            "scenes": [{
                "id": "sc1",
                "type": "text_card",
                "description": "a title card",
                "start_seconds": 0,
                "end_seconds": 3,
                "script_section_id": "s404",
            }],
        }
        with pytest.raises(artifact_write.ArtifactWriteError):
            artifact_write.write_artifact(project, "scene_plan", plan)

    def test_missing_plan_does_not_block(self, tmp_path: Path) -> None:
        """No plan to judge against means no reference violation."""
        project = tmp_path / "bare"
        (project / "artifacts").mkdir(parents=True)
        (project / "assets").mkdir()
        (project / "assets" / "a.png").write_bytes(b"png")  # the gate wants the file present
        manifest = {
            "version": "1.0",
            "assets": [{
                "id": "a1", "type": "image", "path": "assets/a.png",
                "source_tool": "t", "scene_id": "sc1",
            }],
        }
        report = artifact_write.validate_payload(project, "asset_manifest", manifest)
        assert report["blocking"] == []


class TestProvenanceAndVoice:

    def test_hash_mismatch_blocks_the_write(self, tmp_path: Path) -> None:
        project, manifest = _project(tmp_path)
        manifest["assets"][0]["provenance"]["sha256"] = "0" * 64

        with pytest.raises(artifact_write.ArtifactWriteError) as excinfo:
            artifact_write.write_artifact(project, "asset_manifest", manifest)

        assert "hash" in str(excinfo.value)

    def test_wrong_voice_blocks_the_write(self, tmp_path: Path) -> None:
        project, manifest = _project(tmp_path, "bad_male_voice")

        with pytest.raises(artifact_write.ArtifactWriteError) as excinfo:
            artifact_write.write_artifact(project, "asset_manifest", manifest)

        assert "voice" in str(excinfo.value)

    def test_missing_character_card_blocks_the_write(self, tmp_path: Path) -> None:
        project, manifest = _project(tmp_path)
        (project / "artifacts" / "characters" / "ch_nora.json").unlink()

        with pytest.raises(artifact_write.ArtifactWriteError):
            artifact_write.write_artifact(project, "asset_manifest", manifest)

    def test_non_strict_write_reports_instead_of_raising(self, tmp_path: Path) -> None:
        project, manifest = _project(tmp_path, "bad_male_voice")
        path = artifact_write.write_artifact(
            project, "asset_manifest", manifest, strict=False
        )
        assert path.is_file()


def test_gate_and_write_path_agree(tmp_path: Path) -> None:
    """The completion gate and the write path must reach the same verdict."""
    from lib import artifact_gate

    project, manifest = _project(tmp_path, "bad_male_voice")
    write_report = artifact_write.validate_payload(project, "asset_manifest", manifest)
    (project / "artifacts" / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    gate_report = artifact_gate.validate(project)

    assert len(write_report["blocking"]) == len(gate_report["blocking"])
    assert write_report["blocking"][0]["issue"] == gate_report["blocking"][0]["issue"]
