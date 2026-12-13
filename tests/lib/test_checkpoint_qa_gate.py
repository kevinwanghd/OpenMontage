"""QA 门禁（lib/checkpoint.py）——镜像 tests/lib/ 约定：test_checkpoint_*.py。

覆盖：缺报告被拦、verdict 非 pass 被拦、有 blockers 却写 pass 被 schema 拦、
awaiting_human 不拦、manifest 声明一致性。
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from lib.checkpoint import (
    CheckpointValidationError,
    init_project,
    write_checkpoint,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "schemas" / "artifacts" / "qa_report.schema.json").read_text(encoding="utf-8"))
PIPELINE = "animated-explainer"


def _report(**overrides) -> dict:
    report = {
        "version": "1.0",
        "stage": "script",
        "reviewer": "independent-agent:codex",
        "dispatch_id": "ctx_test123",
        "verdict": "pass",
        "scores": {"事实与口径": 4, "目标读者价值": 4},
        "blockers": [],
        "suggestions": [],
        "unverifiable_items": [{"item": "音色", "reason": "需人耳判断", "owner": "user"}],
    }
    report.update(overrides)
    return report


def _script() -> dict:
    return {"version": "1.0", "title": "t", "total_duration_seconds": 1,
            "sections": [{"id": "s1", "text": "x", "start_seconds": 0, "end_seconds": 1}]}


def _seed(tmp_path: Path) -> Path:
    base = tmp_path / "projects"
    init_project("qa-gate", title="t", pipeline_type=PIPELINE, pipeline_dir=base)
    research = {
        "version": "1.0", "topic": "t", "research_date": "2026-12-12",
        "landscape": {"existing_content": [{"title": f"a{i}", "source": "b", "angle": "c",
                                            "what_it_covers": "d"} for i in range(3)],
                      "saturated_angles": [], "underserved_gaps": ["g"]},
        "data_points": [{"claim": f"c{i}", "source_url": f"https://e.com/{i}",
                         "credibility": "secondary_source"} for i in range(3)],
        "audience_insights": {"common_questions": ["q1", "q2", "q3"], "misconceptions": [],
                              "knowledge_level": "low"},
        "angles_discovered": [{"name": f"n{i}", "hook": "h", "type": "trending",
                               "why_now": "w"} for i in range(3)],
        "sources": [{"url": f"https://e.com/{i}", "title": "t", "used_for": "u"} for i in range(5)],
    }
    write_checkpoint(base, "qa-gate", "research", "completed", {"research_brief": research},
                     pipeline_type=PIPELINE)
    proposal = {
        "version": "1.0",
        "concept_options": [{"id": f"c{i}", "title": "t", "hook": "h", "narrative_structure": "story",
                             "visual_approach": "v", "target_duration_seconds": 60,
                             "why_this_works": "w"} for i in range(3)],
        "selected_concept": {"concept_id": "c0", "rationale": "r"},
        "production_plan": {"pipeline": PIPELINE, "stages": [], "render_runtime": "hyperframes"},
        "cost_estimate": {"total_estimated_usd": 0.0, "line_items": [], "budget_verdict": "within_budget"},
        "approval": {"status": "approved"},
    }
    write_checkpoint(base, "qa-gate", "proposal", "completed",
                     {"proposal_packet": proposal,
                      "decision_log": {"version": "1.0", "project_id": "qa-gate", "decisions": []}},
                     pipeline_type=PIPELINE, human_approved=True)
    return base


class TestQaGate:
    def test_missing_report_blocks_completed(self, tmp_path):
        base = _seed(tmp_path)
        with pytest.raises(CheckpointValidationError, match="QA GATE VIOLATION"):
            write_checkpoint(base, "qa-gate", "script", "completed", {"script": _script()},
                             pipeline_type=PIPELINE, human_approved=True)

    def test_non_pass_verdict_blocks_completed(self, tmp_path):
        base = _seed(tmp_path)
        with pytest.raises(CheckpointValidationError, match="QA GATE VIOLATION"):
            write_checkpoint(base, "qa-gate", "script", "completed",
                             {"script": _script(),
                              "qa_report_script": _report(
                                  verdict="revise",
                                  blockers=[{"issue": "数据没出处", "evidence": "s2", "fix": "补脚注"}])},
                             pipeline_type=PIPELINE, human_approved=True)

    def test_passing_report_unblocks(self, tmp_path):
        base = _seed(tmp_path)
        path = write_checkpoint(base, "qa-gate", "script", "completed",
                                {"script": _script(), "qa_report_script": _report()},
                                pipeline_type=PIPELINE, human_approved=True)
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        assert checkpoint["status"] == "completed"
        assert "qa_report_script" in checkpoint["artifacts"]

    def test_awaiting_human_is_not_blocked(self, tmp_path):
        base = _seed(tmp_path)
        path = write_checkpoint(base, "qa-gate", "script", "awaiting_human", {"script": _script()},
                                pipeline_type=PIPELINE)
        assert json.loads(path.read_text(encoding="utf-8"))["status"] == "awaiting_human"

    def test_compose_stage_requires_its_own_report(self, tmp_path):
        base = _seed(tmp_path)
        with pytest.raises(CheckpointValidationError, match="QA GATE VIOLATION"):
            write_checkpoint(base, "qa-gate", "compose", "completed",
                             {"render_report": {"version": "1.0", "outputs": []},
                              "qa_report_script": _report()},
                             pipeline_type=PIPELINE)


class TestQaReportSchema:
    def test_valid_report(self):
        jsonschema.validate(_report(), SCHEMA)

    def test_blockers_cannot_claim_pass(self):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(_report(verdict="pass",
                                        blockers=[{"issue": "x", "evidence": "y", "fix": "z"}]), SCHEMA)

    def test_independent_agent_needs_dispatch_id(self):
        payload = _report()
        payload.pop("dispatch_id")
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(payload, SCHEMA)

    def test_unverifiable_items_required(self):
        payload = _report()
        payload.pop("unverifiable_items")
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(payload, SCHEMA)

    def test_scores_bounded(self):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(_report(scores={"事实与口径": 9}), SCHEMA)


class TestManifestDeclaration:
    def test_pipeline_declares_the_gate(self):
        from lib.pipeline_loader import load_pipeline_readonly
        manifest = load_pipeline_readonly(PIPELINE)
        assert manifest.get("qa_gate_stages") == {"script": "qa_report_script",
                                                  "compose": "qa_report_compose"}

    def test_manifest_schema_allows_the_declaration(self):
        schema = json.loads((ROOT / "schemas" / "pipelines" / "pipeline_manifest.schema.json")
                             .read_text(encoding="utf-8"))
        assert "qa_gate_stages" in schema["properties"]
