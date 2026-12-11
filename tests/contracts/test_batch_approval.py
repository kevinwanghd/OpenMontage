"""T15b contract: batch approval of stage checkpoints.

One human decision may release up to five checkpoints of the same stage. The
batch is all-or-nothing (a failed write restores every file it touched),
human-only (a factory/daemon context may never approve), and idempotent.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import lib.batch_approval as batch_approval
from lib.batch_approval import (
    BatchApprovalError,
    FactoryCallerError,
    approve_batch,
    create_batch,
    read_batch,
)
from lib.checkpoint import read_checkpoint, write_checkpoint
from schemas.artifacts import validate_artifact
from shortdrama import cli
from shortdrama.errors import ErrorCode
from tests.contracts.test_phase0_contracts import sample_artifact

STAGE = "research"
PIPELINE = "framework-smoke"
APPROVER = "kevin"


def _seed(tmp_path: Path, count: int = 5) -> list[str]:
    """Create ``count`` projects, each with an awaiting_human checkpoint."""
    project_ids = [f"film{i}" for i in range(count)]
    for project_id in project_ids:
        write_checkpoint(
            tmp_path,
            project_id,
            STAGE,
            "awaiting_human",
            {"research_brief": sample_artifact("research_brief")},
            pipeline_type=PIPELINE,
            human_approval_required=True,
        )
    return project_ids


def _items(project_ids: list[str]) -> list[str]:
    return [f"{project_id}:{STAGE}" for project_id in project_ids]


@pytest.fixture()
def state_dir(tmp_path: Path) -> Path:
    """Batch manifest directory (repository state in production)."""
    return tmp_path / "approvals"


def _batch(tmp_path: Path, state_dir: Path, project_ids: list[str], **kwargs) -> dict:
    manifest = create_batch(
        STAGE,
        _items(project_ids),
        APPROVER,
        batch_id="batch-1",
        state_dir=state_dir,
        **kwargs,
    )
    return manifest


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_batch_of_five_approves_every_checkpoint(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 5)
    items = _items(project_ids)
    _batch(tmp_path, state_dir, project_ids)

    result = approve_batch("batch-1", tmp_path, state_dir=state_dir)

    assert result["status"] == "completed"
    assert result["items"] == items
    assert result["approver"] == APPROVER
    for project_id in project_ids:
        checkpoint = read_checkpoint(tmp_path, project_id, STAGE)
        assert checkpoint["status"] == "completed"
        assert checkpoint["human_approved"] is True
        ref = checkpoint["approval_ref"]
        assert ref["batch_id"] == "batch-1"
        assert ref["items"] == items
        assert ref["approver"] == APPROVER
        assert ref["approved_at"]


def test_successful_batch_appends_a_batch_approval_decision(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)
    approve_batch("batch-1", tmp_path, state_dir=state_dir)

    log = json.loads(
        (tmp_path / project_ids[0] / "decision_log.json").read_text(encoding="utf-8")
    )
    validate_artifact("decision_log", log)  # stays schema-valid
    entries = [d for d in log["decisions"] if d["category"] == "batch_approval"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["batch_id"] == "batch-1"
    assert entry["items"] == _items(project_ids)
    assert entry["approver"] == APPROVER
    assert entry["approved_at"]


def test_manifest_is_stored_in_the_state_directory(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 1)
    _batch(tmp_path, state_dir, project_ids)

    path = state_dir / "batch-1.json"
    assert path.is_file()
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["batch_id"] == "batch-1"
    assert manifest["stage"] == STAGE
    assert manifest["items"] == _items(project_ids)
    assert manifest["approver"] == APPROVER
    assert manifest["created_at"]
    assert read_batch("batch-1", state_dir=state_dir)["batch_id"] == "batch-1"


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


def test_more_than_five_items_are_rejected(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 6)
    with pytest.raises(BatchApprovalError):
        create_batch(
            STAGE, _items(project_ids), APPROVER, batch_id="batch-big", state_dir=state_dir
        )
    assert not (state_dir / "batch-big.json").exists()


def test_empty_batch_is_rejected(tmp_path, state_dir):
    with pytest.raises(BatchApprovalError):
        create_batch(STAGE, [], APPROVER, batch_id="batch-empty", state_dir=state_dir)


def test_mixed_stage_items_are_rejected(tmp_path, state_dir):
    with pytest.raises(BatchApprovalError):
        create_batch(
            STAGE,
            ["film0:research", "film1:script"],
            APPROVER,
            batch_id="batch-mixed",
            state_dir=state_dir,
        )
    assert not (state_dir / "batch-mixed.json").exists()


def test_duplicate_items_are_rejected(tmp_path, state_dir):
    with pytest.raises(BatchApprovalError):
        create_batch(
            STAGE,
            ["film0:research", "film0:research"],
            APPROVER,
            batch_id="batch-dup",
            state_dir=state_dir,
        )


def test_blank_approver_is_rejected(tmp_path, state_dir):
    with pytest.raises(BatchApprovalError):
        create_batch(STAGE, ["film0:research"], "  ", state_dir=state_dir)


def test_malformed_item_is_rejected(tmp_path, state_dir):
    with pytest.raises(BatchApprovalError):
        create_batch(STAGE, ["film0research"], APPROVER, state_dir=state_dir)


def test_wrong_approver_is_rejected_and_nothing_is_written(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)

    with pytest.raises(BatchApprovalError):
        approve_batch("batch-1", tmp_path, approver="mallory", state_dir=state_dir)

    for project_id in project_ids:
        assert read_checkpoint(tmp_path, project_id, STAGE)["status"] == "awaiting_human"


def test_missing_checkpoint_aborts_the_whole_batch(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)
    (tmp_path / project_ids[1] / "checkpoint_research.json").unlink()

    with pytest.raises(BatchApprovalError):
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    assert read_checkpoint(tmp_path, project_ids[0], STAGE)["status"] == "awaiting_human"


def test_same_batch_id_with_different_items_is_rejected(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)

    with pytest.raises(BatchApprovalError):
        create_batch(
            STAGE,
            _items(project_ids[:1]),
            APPROVER,
            batch_id="batch-1",
            state_dir=state_dir,
        )


def test_same_batch_id_with_a_different_approver_is_rejected(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)

    with pytest.raises(BatchApprovalError):
        create_batch(
            STAGE,
            _items(project_ids),
            "someone-else",
            batch_id="batch-1",
            state_dir=state_dir,
        )


# ---------------------------------------------------------------------------
# Human guard
# ---------------------------------------------------------------------------


def test_factory_context_cannot_create_a_batch(tmp_path, state_dir, monkeypatch):
    monkeypatch.setenv("OM_FACTORY_CONTEXT", "1")
    with pytest.raises(FactoryCallerError):
        create_batch(STAGE, ["film0:research"], APPROVER, state_dir=state_dir)


def test_factory_context_cannot_approve_a_batch(tmp_path, state_dir, monkeypatch):
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)

    monkeypatch.setenv("OM_FACTORY_CONTEXT", "1")
    with pytest.raises(FactoryCallerError):
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    for project_id in project_ids:
        assert read_checkpoint(tmp_path, project_id, STAGE)["status"] == "awaiting_human"


def test_explicit_factory_caller_is_refused(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 1)
    _batch(tmp_path, state_dir, project_ids)

    with pytest.raises(FactoryCallerError):
        approve_batch("batch-1", tmp_path, caller="factory", state_dir=state_dir)


def test_factory_command_marks_the_process_as_factory_context(tmp_path, state_dir, monkeypatch):
    """The guard must be live in production, not only when a test sets it."""
    monkeypatch.delenv("OM_FACTORY_CONTEXT", raising=False)

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "factory", "--once", "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    assert os.environ.get("OM_FACTORY_CONTEXT") == "1"


def test_agent_run_command_marks_the_process_as_factory_context(tmp_path, state_dir, monkeypatch):
    monkeypatch.delenv("OM_FACTORY_CONTEXT", raising=False)

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "agent-run", "--watch", "--once", "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    assert os.environ.get("OM_FACTORY_CONTEXT") == "1"


def test_factory_consumer_library_entry_marks_the_process(tmp_path, monkeypatch):
    """A daemon that calls the consumer library directly is marked too."""
    from lib.factory_consumer import consume_events

    monkeypatch.delenv("OM_FACTORY_CONTEXT", raising=False)
    consume_events(state_dir=tmp_path / "factory")
    assert os.environ.get("OM_FACTORY_CONTEXT") == "1"

    with pytest.raises(FactoryCallerError):
        create_batch(STAGE, ["film0:research"], APPROVER, state_dir=tmp_path / "approvals")


def test_factory_context_refuses_creating_and_applying_a_batch(tmp_path, state_dir, monkeypatch):
    """Inside a factory run, the batch APIs must refuse both directions."""
    project_ids = _seed(tmp_path, 2)
    monkeypatch.delenv("OM_FACTORY_CONTEXT", raising=False)

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "factory", "--once", "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    assert os.environ.get("OM_FACTORY_CONTEXT") == "1"

    with pytest.raises(FactoryCallerError):
        create_batch(STAGE, _items(project_ids), APPROVER, state_dir=state_dir)

    with pytest.raises(FactoryCallerError):
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    for project_id in project_ids:
        assert read_checkpoint(tmp_path, project_id, STAGE)["status"] == "awaiting_human"


def test_cli_refuses_a_factory_context(tmp_path, state_dir, monkeypatch, capsys):
    project_ids = _seed(tmp_path, 1)
    _batch(tmp_path, state_dir, project_ids)

    monkeypatch.setenv("OM_FACTORY_CONTEXT", "1")
    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--batch", "batch-1",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value
    assert "OM_FACTORY_CONTEXT" in envelope["what"]

    assert read_checkpoint(tmp_path, project_ids[0], STAGE)["status"] == "awaiting_human"


# ---------------------------------------------------------------------------
# All-or-nothing
# ---------------------------------------------------------------------------


def test_a_failing_write_rolls_the_whole_batch_back(tmp_path, state_dir, monkeypatch):
    project_ids = _seed(tmp_path, 5)
    _batch(tmp_path, state_dir, project_ids)

    before = {
        project_id: (tmp_path / project_id / "checkpoint_research.json").read_bytes()
        for project_id in project_ids
    }

    real_write = batch_approval.write_checkpoint
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("the disk gave up")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(batch_approval, "write_checkpoint", flaky_write)

    with pytest.raises(BatchApprovalError):
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    assert calls["n"] == 3
    for project_id in project_ids:
        path = tmp_path / project_id / "checkpoint_research.json"
        assert path.read_bytes() == before[project_id], "no partial success on disk"
        assert read_checkpoint(tmp_path, project_id, STAGE)["status"] == "awaiting_human"
        assert "approval_ref" not in read_checkpoint(tmp_path, project_id, STAGE)


def test_a_failing_rollback_is_reported_with_the_unrestored_paths(tmp_path, state_dir, monkeypatch):
    """A restore that fails must never be swallowed: the file is named."""
    project_ids = _seed(tmp_path, 3)
    _batch(tmp_path, state_dir, project_ids)

    real_write = batch_approval.write_checkpoint
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the disk gave up")
        return real_write(*args, **kwargs)

    def failing_restore(target, data):
        raise OSError("the disk refused the restore")

    monkeypatch.setattr(batch_approval, "write_checkpoint", flaky_write)
    monkeypatch.setattr(batch_approval, "atomic_write_bytes", failing_restore)

    with pytest.raises(batch_approval.RollbackIncompleteError) as excinfo:
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    message = str(excinfo.value)
    unrestored = str(tmp_path / project_ids[0] / "checkpoint_research.json")
    assert unrestored in message, "the unrestored file must be named in the error"
    assert "could NOT be fully rolled back" in message


def test_a_failed_batch_writes_no_decision_log(tmp_path, state_dir, monkeypatch):
    project_ids = _seed(tmp_path, 3)
    _batch(tmp_path, state_dir, project_ids)

    real_write = batch_approval.write_checkpoint
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the disk gave up")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(batch_approval, "write_checkpoint", flaky_write)

    with pytest.raises(BatchApprovalError):
        approve_batch("batch-1", tmp_path, state_dir=state_dir)

    assert not (tmp_path / project_ids[0] / "decision_log.json").exists()


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_cli_reports_a_failed_rollback_as_an_internal_error(tmp_path, state_dir, monkeypatch, capsys):
    """A batch that could not be rolled back is a partial state, not a usage error."""
    project_ids = _seed(tmp_path, 2)
    _batch(tmp_path, state_dir, project_ids)

    real_write = batch_approval.write_checkpoint
    calls = {"n": 0}

    def flaky_write(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("the disk gave up")
        return real_write(*args, **kwargs)

    def failing_restore(target, data):
        raise OSError("the disk refused the restore")

    monkeypatch.setattr(batch_approval, "write_checkpoint", flaky_write)
    monkeypatch.setattr(batch_approval, "atomic_write_bytes", failing_restore)

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--batch", "batch-1",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 1
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.INTERNAL_ERROR.value
    assert envelope["side_effects"] == "partial"
    assert "checkpoint_research.json" in envelope["what"]


def test_a_decision_id_collision_regenerates_the_id(tmp_path, state_dir, monkeypatch):
    """A colliding decision_id must be regenerated, never silently skipped."""
    project_ids = _seed(tmp_path, 1)
    _batch(tmp_path, state_dir, project_ids)

    log_path = tmp_path / project_ids[0] / "decision_log.json"
    existing = {
        "version": "1.0",
        "project_id": project_ids[0],
        "decisions": [
            {
                "decision_id": "d-aaaaaaaaaaaa",
                "stage": STAGE,
                "category": "approval_policy",
                "subject": "an older decision",
                "options_considered": [
                    {"option_id": "x", "label": "x", "score": 1.0, "reason": "r"},
                ],
                "selected": "x",
                "reason": "r",
            }
        ],
    }
    log_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

    class _FakeUuid:
        """uuid.UUID.hex is a property, not a method — mirror that."""

        def __init__(self, value: str) -> None:
            self.hex = value

    values = iter(["aaaaaaaaaaaa", "bbbbbbbbbbbb"])
    monkeypatch.setattr(batch_approval.uuid, "uuid4", lambda: _FakeUuid(next(values)))

    approve_batch("batch-1", tmp_path, state_dir=state_dir)

    log = json.loads(log_path.read_text(encoding="utf-8"))
    ids = [decision["decision_id"] for decision in log["decisions"]]
    assert ids == ["d-aaaaaaaaaaaa", "d-bbbbbbbbbbbb"]
    assert log["decisions"][-1]["category"] == "batch_approval"


def test_resubmitting_the_same_batch_is_a_no_op(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 3)
    _batch(tmp_path, state_dir, project_ids)

    first = approve_batch("batch-1", tmp_path, state_dir=state_dir)
    assert first["status"] == "completed"
    after_first = {
        project_id: (tmp_path / project_id / "checkpoint_research.json").read_bytes()
        for project_id in project_ids
    }

    second = approve_batch("batch-1", tmp_path, state_dir=state_dir)
    assert second["status"] == "already-approved"

    for project_id in project_ids:
        path = tmp_path / project_id / "checkpoint_research.json"
        assert path.read_bytes() == after_first[project_id]

    log = json.loads(
        (tmp_path / project_ids[0] / "decision_log.json").read_text(encoding="utf-8")
    )
    entries = [d for d in log["decisions"] if d["category"] == "batch_approval"]
    assert len(entries) == 1


def test_recreating_the_same_manifest_is_a_no_op(tmp_path, state_dir):
    project_ids = _seed(tmp_path, 2)
    first = _batch(tmp_path, state_dir, project_ids)
    second = _batch(tmp_path, state_dir, project_ids)
    assert first["batch_id"] == second["batch_id"]
    assert first["items"] == second["items"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_creates_and_applies_a_batch(tmp_path, state_dir, capsys):
    project_ids = _seed(tmp_path, 2)
    items = ",".join(_items(project_ids))

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "batch", "create", "--stage", STAGE, "--items", items,
        "--approver", APPROVER, "--batch-id", "batch-cli",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    created = json.loads(capsys.readouterr().out)
    assert created["batch_id"] == "batch-cli"
    assert created["items"] == _items(project_ids)

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--batch", "batch-cli",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "completed"

    for project_id in project_ids:
        checkpoint = read_checkpoint(tmp_path, project_id, STAGE)
        assert checkpoint["human_approved"] is True
        assert checkpoint["approval_ref"]["batch_id"] == "batch-cli"


def test_cli_rejects_an_oversized_batch(tmp_path, state_dir, capsys):
    project_ids = _seed(tmp_path, 6)
    items = ",".join(_items(project_ids))

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "batch", "create", "--stage", STAGE, "--items", items,
        "--approver", APPROVER, "--state-dir", str(state_dir), "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value


def test_cli_checkpoint_approve_needs_a_target(tmp_path, capsys):
    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value


def test_cli_checkpoint_approve_needs_both_project_and_stage(tmp_path, capsys):
    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--project", "film0", "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--stage", STAGE, "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value


def test_cli_batch_approve_needs_no_project_or_stage(tmp_path, state_dir, capsys):
    """--batch alone is enough: the batch manifest names the checkpoints."""
    project_ids = _seed(tmp_path, 2)
    items = ",".join(_items(project_ids))
    code = cli.main([
        "--projects-dir", str(tmp_path),
        "batch", "create", "--stage", STAGE, "--items", items,
        "--approver", APPROVER, "--batch-id", "batch-solo",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    capsys.readouterr()

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--batch", "batch-solo",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["status"] == "completed"

    for project_id in project_ids:
        checkpoint = read_checkpoint(tmp_path, project_id, STAGE)
        assert checkpoint["human_approved"] is True
        assert checkpoint["approval_ref"]["batch_id"] == "batch-solo"


def test_cli_batch_and_single_approve_are_mutually_exclusive(tmp_path, state_dir, capsys):
    project_ids = _seed(tmp_path, 2)
    items = ",".join(_items(project_ids))
    code = cli.main([
        "--projects-dir", str(tmp_path),
        "batch", "create", "--stage", STAGE, "--items", items,
        "--approver", APPROVER, "--batch-id", "batch-mutex",
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 0
    capsys.readouterr()

    code = cli.main([
        "--projects-dir", str(tmp_path),
        "checkpoint", "approve", "--batch", "batch-mutex",
        "--project", project_ids[0], "--stage", STAGE,
        "--state-dir", str(state_dir), "--json",
    ])
    assert code == 2
    envelope = json.loads(capsys.readouterr().err)
    assert envelope["code"] == ErrorCode.VALIDATION_ERROR.value

    for project_id in project_ids:
        assert read_checkpoint(tmp_path, project_id, STAGE)["status"] == "awaiting_human"
