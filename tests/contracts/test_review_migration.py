"""CARD-T03b — the historical audit looks only at review_required stages."""

from __future__ import annotations

import json

from scripts.check_review_required import scan


def _project(tmp_path, pipeline_type="short-drama"):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "project.json").write_text(
        json.dumps({"pipeline_type": pipeline_type}), encoding="utf-8"
    )
    return project


def _checkpoint(project, stage, review="missing", status="completed"):
    payload = {"stage": stage, "status": status}
    if review != "missing":
        payload["review"] = review
    (project / f"checkpoint_{stage}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


class TestReviewMigrationAudit:
    def test_shot_gen_completed_without_review_is_a_violation(self, tmp_path):
        project = _project(tmp_path)
        _checkpoint(project, "shot_gen")
        report = scan(tmp_path)
        assert report["count"] == 1
        assert report["violations"][0]["stage"] == "shot_gen"

    def test_shot_gen_completed_with_review_is_clean(self, tmp_path):
        project = _project(tmp_path)
        _checkpoint(project, "shot_gen", review={"verdict": "pass"})
        assert scan(tmp_path)["count"] == 0

    def test_non_review_required_stage_is_not_a_violation(self, tmp_path):
        project = _project(tmp_path)
        _checkpoint(project, "script")
        assert scan(tmp_path)["count"] == 0

    def test_awaiting_human_is_not_a_violation(self, tmp_path):
        project = _project(tmp_path)
        _checkpoint(project, "shot_gen", status="awaiting_human")
        assert scan(tmp_path)["count"] == 0

    def test_unreadable_project_is_reported(self, tmp_path):
        project = tmp_path / "broken"
        project.mkdir()
        (project / "project.json").write_text("{not json", encoding="utf-8")
        report = scan(tmp_path)
        assert report["errors"]
        assert report["count"] == 0