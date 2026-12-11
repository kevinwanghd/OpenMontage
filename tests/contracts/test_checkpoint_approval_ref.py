"""T15a contract: the optional ``approval_ref`` block of a checkpoint.

A batch approval (T15b) records its provenance on every checkpoint it
releases. The block is optional, so checkpoints written before batch approval
must keep validating, and an invalid block must be rejected before anything
reaches disk.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.checkpoint import (
    CheckpointValidationError,
    read_checkpoint,
    validate_checkpoint,
    write_checkpoint,
)
from tests.contracts.test_phase0_contracts import sample_artifact

STAGE = "research"
PIPELINE = "framework-smoke"


def _write(tmp_path: Path, approval_ref, *, status: str = "awaiting_human", **kwargs) -> Path:
    return write_checkpoint(
        tmp_path,
        "film",
        STAGE,
        status,
        {"research_brief": sample_artifact("research_brief")},
        pipeline_type=PIPELINE,
        human_approval_required=True,
        approval_ref=approval_ref,
        **kwargs,
    )


def _valid_ref() -> dict:
    return {
        "batch_id": "batch-abc",
        "items": ["film:research", "other:research"],
        "approver": "kevin",
        "approved_at": "2026-12-05T10:00:00+00:00",
    }


def test_valid_approval_ref_is_written_and_read_back(tmp_path):
    ref = _valid_ref()
    path = _write(tmp_path, ref)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["approval_ref"] == ref

    reread = read_checkpoint(tmp_path, "film", STAGE)
    assert reread["approval_ref"] == ref


def test_round_trip_keeps_every_field(tmp_path):
    ref = _valid_ref()
    _write(tmp_path, ref)

    reread = read_checkpoint(tmp_path, "film", STAGE)
    validate_checkpoint(reread)
    assert reread["approval_ref"]["batch_id"] == "batch-abc"
    assert reread["approval_ref"]["items"] == ["film:research", "other:research"]
    assert reread["approval_ref"]["approver"] == "kevin"
    assert reread["approval_ref"]["approved_at"] == "2026-12-05T10:00:00+00:00"


def test_legacy_checkpoint_without_approval_ref_still_validates(tmp_path):
    path = _write(tmp_path, None)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "approval_ref" not in stored

    validate_checkpoint(stored)
    assert read_checkpoint(tmp_path, "film", STAGE)["status"] == "awaiting_human"


@pytest.mark.parametrize(
    "ref",
    [
        {"items": ["film:research"], "approver": "kevin", "approved_at": "2026-12-05T10:00:00+00:00"},
        {"batch_id": "b", "approver": "kevin", "approved_at": "2026-12-05T10:00:00+00:00"},
        {"batch_id": "b", "items": ["film:research"], "approved_at": "2026-12-05T10:00:00+00:00"},
        {"batch_id": "b", "items": ["film:research"], "approver": "kevin"},
    ],
    ids=["missing-batch-id", "missing-items", "missing-approver", "missing-approved-at"],
)
def test_missing_field_is_rejected_and_nothing_is_written(tmp_path, ref):
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)

    assert not (tmp_path / "film" / "checkpoint_research.json").exists()


def test_duplicate_items_are_rejected(tmp_path):
    ref = _valid_ref()
    ref["items"] = ["film:research", "film:research"]
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)
    assert not (tmp_path / "film" / "checkpoint_research.json").exists()


def test_more_than_five_items_are_rejected(tmp_path):
    ref = _valid_ref()
    ref["items"] = [f"p{i}:research" for i in range(6)]
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)
    assert not (tmp_path / "film" / "checkpoint_research.json").exists()


def test_empty_items_are_rejected(tmp_path):
    ref = _valid_ref()
    ref["items"] = []
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)


def test_malformed_item_is_rejected(tmp_path):
    ref = _valid_ref()
    ref["items"] = ["filmresearch"]
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)


def test_non_datetime_approved_at_is_rejected(tmp_path):
    ref = _valid_ref()
    ref["approved_at"] = "yesterday"
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)


def test_blank_approver_is_rejected(tmp_path):
    ref = _valid_ref()
    ref["approver"] = "   "
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, ref)


def test_invalid_ref_does_not_overwrite_an_existing_checkpoint(tmp_path):
    good = _write(tmp_path, _valid_ref())
    before = good.read_bytes()

    bad = _valid_ref()
    bad["items"] = ["film:research", "film:research"]
    with pytest.raises(CheckpointValidationError):
        _write(tmp_path, bad)

    assert good.read_bytes() == before
