"""T15b contract: `batch_approval` is a valid decision_log category.

The batch approval records one human decision in the project decision log.
The category vocabulary is closed in code (``lib.decision_log.DECISION_CATEGORIES``)
and in the schema; adding a category must stay additive -- logs written before
it remain valid, and code and schema must not drift.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from lib.decision_log import (
    DECISION_CATEGORIES,
    DecisionEntry,
    DecisionLog,
    DecisionValidationError,
)
from schemas.artifacts import validate_artifact

SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "schemas"
    / "artifacts"
    / "decision_log.schema.json"
)
CATEGORY = "batch_approval"


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _artifact_decision_log(category: str) -> dict:
    return {
        "version": "1.0",
        "project_id": "batch-approval-test",
        "decisions": [
            {
                "decision_id": "d-001",
                "stage": "research",
                "category": category,
                "subject": "Batch approval batch-1",
                "options_considered": [
                    {
                        "option_id": "batch_approve",
                        "label": "Approve 2 research checkpoints as one batch",
                        "score": 1.0,
                        "reason": "human approval by kevin",
                    }
                ],
                "selected": "batch_approve",
                "reason": "batch batch-1 approved by kevin",
                "user_visible": True,
                "user_approved": True,
                "batch_id": "batch-1",
                "items": ["film0:research", "film1:research"],
                "approver": "kevin",
                "approved_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    }


def test_batch_approval_is_a_valid_artifact_category():
    validate_artifact("decision_log", _artifact_decision_log(CATEGORY))


def test_batch_approval_carries_its_provenance():
    decision = _artifact_decision_log(CATEGORY)["decisions"][0]
    assert decision["batch_id"] == "batch-1"
    assert decision["items"] == ["film0:research", "film1:research"]
    assert decision["approver"] == "kevin"
    assert decision["approved_at"]


def test_logs_written_before_the_category_stay_valid():
    """Additive only: an older log without batch_approval still validates."""
    validate_artifact("decision_log", _artifact_decision_log("approval_policy"))
    validate_artifact("decision_log", _artifact_decision_log("provider_selection"))


def test_unknown_category_is_still_rejected():
    with pytest.raises(Exception):
        validate_artifact("decision_log", _artifact_decision_log("not_a_real_category"))


def test_code_constant_contains_the_category():
    assert CATEGORY in DECISION_CATEGORIES


def test_code_constant_and_schema_enums_agree():
    schema = _schema()
    record = schema["$defs"]["shortdrama_decision_record"]
    artifact = schema["properties"]["decisions"]["items"]
    assert set(record["properties"]["category"]["enum"]) == DECISION_CATEGORIES
    assert CATEGORY in artifact["properties"]["category"]["enum"]
    assert CATEGORY in record["properties"]["category"]["enum"]


def test_decision_log_accepts_a_batch_approval_record(tmp_path):
    log = DecisionLog("batch-approval-test", projects_dir=tmp_path)
    entry = DecisionEntry(
        category=CATEGORY,
        subject="Batch approval batch-1",
        decision="batch_approve",
        reason="one human decision released 2 gates",
        alternatives=[
            {"option_id": "batch_approve", "label": "Approve the batch"},
            {"option_id": "approve_one_by_one", "label": "Approve each gate alone"},
        ],
    )
    record = log.append(entry)
    assert record["category"] == CATEGORY
    Draft202012Validator(_schema()["$defs"]["shortdrama_decision_record"]).validate(record)


def test_unknown_category_is_still_rejected_by_the_log(tmp_path):
    log = DecisionLog("batch-approval-test", projects_dir=tmp_path)
    with pytest.raises(DecisionValidationError):
        log.append(
            DecisionEntry(
                category="not_a_real_category",
                subject="x",
                decision="y",
                reason="z",
            )
        )
