"""CARD-T17 — retention policy, archive layer and the disk gate.

Covers the acceptance criteria of the card:

* the configurable defaults (90 days, delete 74.4% / keep 25.6%, disk
  thresholds 80% / 90%);
* the reference count is the ledger references plus the asset references,
  and a referenced asset is never archived;
* the plan never writes: the accepted ledger is byte-identical after a plan
  and after an apply;
* ``om retention apply`` is a dry run by default — nothing moves;
* an apply moves the units into the archive layer, never an irreversible
  delete, and the unit can be restored byte for byte;
* the disk gate warns at 80% and pauses at 90%, the pause is visible to
  ``om retention status`` and lifted by ``om retention resume``, and a paid
  submission is refused while the gate is paused;
* every decision (keep / archive, with its reference counts) is recorded in
  the append-only decision log.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib import retention
from lib.acceptance_ledger import PREDICATE_VERSION, AcceptanceLedger, idempotency_key
from lib.disk_gate import (
    MODE_ENFORCE,
    MODE_OBSERVE,
    MODE_WARN,
    DiskGate,
    DiskThresholds,
)
from lib.retention import RetentionPolicy, RetentionError
from shortdrama.cli import main as cli_main

OLD = datetime(2024, 1, 1, tzinfo=timezone.utc)
RECENT = datetime(2026, 12, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _ledger_record(project_id: str, *, accepted_at: str, render_sha256: str = "abc") -> dict:
    key = idempotency_key(project_id, render_sha256, PREDICATE_VERSION)
    return {
        "version": "1.0",
        "project_id": project_id,
        "render_sha256": render_sha256,
        "render_path": f"{project_id}/renders/final.mp4",
        "predicate_version": PREDICATE_VERSION,
        "probe_version": "probes-v1",
        "accepted_at": accepted_at,
        "idempotency_key": key,
    }


def _write_ledger(projects_dir: Path, records: list[dict]) -> Path:
    path = projects_dir / "_acceptance" / "ledger.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def _make_unit(
    projects_dir: Path,
    project_id: str,
    *,
    render_bytes: int = 1000,
    age: datetime = OLD,
    ledger: bool = False,
    accepted_at: datetime | None = None,
    extra: dict | None = None,
) -> Path:
    """A project unit with one render and an old timestamp."""
    project_dir = projects_dir / project_id
    renders = project_dir / "renders"
    renders.mkdir(parents=True, exist_ok=True)
    (renders / "final.mp4").write_bytes(b"r" * render_bytes)
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": project_id}), encoding="utf-8"
    )
    stamp = (age - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
    for path in project_dir.rglob("*"):
        if path.is_file():
            os.utime(path, (stamp, stamp))
    if ledger:
        _write_ledger(
            projects_dir,
            [_ledger_record(project_id, accepted_at=(accepted_at or age).isoformat())],
        )
    if extra:
        for name, payload in extra.items():
            target = project_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return project_dir


@pytest.fixture()
def projects_dir(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    root.mkdir()
    return root


@pytest.fixture()
def disk_state(tmp_path: Path, monkeypatch) -> Path:
    """The disk-gate state file, redirected out of the repository."""
    state = tmp_path / "disk_gate.json"
    monkeypatch.setenv("OPENMONTAGE_DISK_GATE_STATE", str(state))
    return state


# ---------------------------------------------------------------------------
# policy defaults
# ---------------------------------------------------------------------------


def test_default_policy_matches_the_card() -> None:
    """90 days, delete 74.4% (keep 25.6%), disk thresholds 80% / 90%."""
    policy = RetentionPolicy()
    assert policy.retention_days == 90
    assert policy.delete_ratio == pytest.approx(0.744)
    assert policy.keep_ratio == pytest.approx(0.256)
    assert policy.archive_mode == "move"

    from lib.disk_gate import thresholds_from_config

    thresholds = thresholds_from_config()
    assert thresholds.warn_percent == 80.0
    assert thresholds.pause_percent == 90.0


def test_policy_is_configurable(tmp_path: Path) -> None:
    """Every default can be overridden from the configuration."""
    config = tmp_path / "config.yaml"
    config.write_text(
        "retention:\n"
        "  retention_days: 30\n"
        "  delete_ratio: 0.5\n"
        "  archive_mode: copy\n"
        "  protect_ledger_referenced: true\n"
        "  warn_disk_percent: 70.0\n"
        "  pause_disk_percent: 85.0\n"
        "  disk_gate_mode: warn\n",
        encoding="utf-8",
    )
    policy = retention.retention_policy(config_path=config)
    assert policy.retention_days == 30
    assert policy.delete_ratio == pytest.approx(0.5)
    assert policy.archive_mode == "copy"
    assert policy.protect_ledger_referenced is True

    from lib.disk_gate import mode_from_config, thresholds_from_config

    assert mode_from_config(config) == MODE_WARN
    thresholds = thresholds_from_config(config)
    assert thresholds.warn_percent == 70.0
    assert thresholds.pause_percent == 85.0


# ---------------------------------------------------------------------------
# reference accounting
# ---------------------------------------------------------------------------


def test_reference_count_is_ledger_plus_asset_references(projects_dir: Path) -> None:
    """The counter is the ledger references plus the asset references."""
    _make_unit(projects_dir, "ancient", ledger=True)
    _make_unit(
        projects_dir,
        "referrer",
        extra={
            "artifacts/asset_manifest.json": {"assets": ["ancient/renders/final.mp4"]}
        },
    )
    counters = retention.scan_references(projects_dir)
    ancient = counters["ancient/renders/final.mp4"]
    assert ancient["ledger_refs"] == 1
    assert ancient["asset_refs"] == 1
    assert ancient["ledger_refs"] + ancient["asset_refs"] == 2


def test_referenced_asset_is_never_archived(projects_dir: Path) -> None:
    """A unit another unit still points at stays where it is."""
    _make_unit(projects_dir, "target")
    _make_unit(
        projects_dir,
        "referrer",
        extra={
            "artifacts/asset_manifest.json": {"assets": ["target/renders/final.mp4"]}
        },
    )
    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    decisions = {item.project_id: item for item in plan.decisions}
    assert decisions["target"].action == "keep"
    assert decisions["target"].reason == "referenced_by_live_units"
    assert decisions["target"].asset_refs == 1
    assert "target" not in plan.archive_units


def test_ledger_referenced_asset_can_be_protected(projects_dir: Path) -> None:
    """``protect_ledger_referenced`` keeps a ledger-referenced unit in place."""
    _make_unit(projects_dir, "ancient", ledger=True)
    policy = RetentionPolicy(protect_ledger_referenced=True)
    plan = retention.plan_retention(projects_dir, policy)
    decisions = {item.project_id: item for item in plan.decisions}
    assert decisions["ancient"].action == "keep"
    assert decisions["ancient"].reason == "ledger_referenced_protected"
    assert decisions["ancient"].ledger_refs == 1


def test_unit_inside_the_retention_window_is_kept(projects_dir: Path) -> None:
    """A recent deliverable is not a candidate."""
    _make_unit(projects_dir, "fresh", age=RECENT)
    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    decisions = {item.project_id: item for item in plan.decisions}
    assert decisions["fresh"].action == "keep"
    assert decisions["fresh"].reason == "within_retention_window"


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


def test_plan_never_writes_the_ledger(projects_dir: Path) -> None:
    """A plan is a document, not an action."""
    _make_unit(projects_dir, "ancient", ledger=True)
    ledger = projects_dir / "_acceptance" / "ledger.jsonl"
    before = ledger.read_bytes()
    stamp = ledger.stat().st_mtime_ns

    retention.plan_retention(projects_dir, RetentionPolicy())

    assert ledger.read_bytes() == before
    assert ledger.stat().st_mtime_ns == stamp


def test_delete_ratio_caps_the_archived_bytes(projects_dir: Path) -> None:
    """The delete ratio is the budget on what stays in the active tree."""
    for index in range(40):
        _make_unit(projects_dir, f"old-{index:02d}", render_bytes=100)
    policy = RetentionPolicy(delete_ratio=0.5)
    plan = retention.plan_retention(projects_dir, policy)

    assert plan.planned_archive_bytes > 0
    # the kept share stays inside the budget (one unit of granularity)
    assert plan.achieved_keep_ratio <= policy.keep_ratio + (1 / 40)
    assert plan.to_dict()["target_keep_ratio"] == pytest.approx(0.5)
    # the oldest material is the first to go
    ages = {item.project_id: item.age_days for item in plan.decisions}
    archived = [item.project_id for item in plan.archive_decisions]
    kept = [item.project_id for item in plan.keep_decisions]
    assert min(ages[item] for item in archived) <= max(ages[item] for item in kept)


def test_default_ratio_keeps_about_a_quarter(projects_dir: Path) -> None:
    """The default policy deletes 74.4% and keeps 25.6%."""
    for index in range(200):
        _make_unit(projects_dir, f"old-{index:03d}", render_bytes=10)
    policy = RetentionPolicy()
    plan = retention.plan_retention(projects_dir, policy)
    assert plan.achieved_keep_ratio <= policy.keep_ratio + (1 / 200)
    assert plan.to_dict()["target_keep_ratio"] == pytest.approx(0.256)


def test_a_single_old_unit_is_archived(projects_dir: Path) -> None:
    """One old unit must not freeze the policy: it is archived."""
    _make_unit(projects_dir, "ancient")
    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    assert plan.archive_units == ["ancient"]
    assert plan.planned_archive_bytes == plan.total_bytes


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def test_apply_is_a_dry_run_by_default(projects_dir: Path) -> None:
    """``om retention apply`` without ``--execute`` moves nothing."""
    _make_unit(projects_dir, "ancient", ledger=True)
    ledger = projects_dir / "_acceptance" / "ledger.jsonl"
    before = ledger.read_bytes()

    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    result = retention.apply_plan(plan)

    assert result["dry_run"] is True
    assert result["executed"] is False
    assert result["would_archive"] == ["ancient"]
    assert (projects_dir / "ancient" / "renders" / "final.mp4").is_file()
    assert not (projects_dir / "_archive").exists()
    assert ledger.read_bytes() == before


def test_apply_moves_into_the_archive_layer_and_keeps_the_ledger(projects_dir: Path) -> None:
    """The archive layer is the only sink — and the ledger never changes."""
    _make_unit(projects_dir, "ancient", ledger=True)
    ledger = projects_dir / "_acceptance" / "ledger.jsonl"
    before = ledger.read_bytes()
    entries_before = AcceptanceLedger(projects_dir).read()

    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    result = retention.apply_plan(plan, execute=True)

    assert result["executed"] is True
    assert [item["project_id"] for item in result["archived"]] == ["ancient"]
    # moved, not deleted: the bytes are still there, in the archive layer
    archived = projects_dir / "_archive" / "ancient" / "renders" / "final.mp4"
    assert archived.is_file()
    assert archived.read_bytes() == b"r" * 1000
    assert not (projects_dir / "ancient").exists()
    # the accepted ledger is untouched — same bytes, same entries
    assert ledger.read_bytes() == before
    after = AcceptanceLedger(projects_dir).read()
    assert [item.project_id for item in after] == [item.project_id for item in entries_before]
    assert [item.render_sha256 for item in after] == [
        item.render_sha256 for item in entries_before
    ]


def test_archived_unit_can_be_restored(projects_dir: Path) -> None:
    """The archive layer is recoverable, byte for byte."""
    _make_unit(projects_dir, "ancient", ledger=True)
    original = (projects_dir / "ancient" / "renders" / "final.mp4").read_bytes()

    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    retention.apply_plan(plan, execute=True)

    result = retention.restore_project("ancient", projects_dir)
    assert result["restored"] is True
    restored = projects_dir / "ancient" / "renders" / "final.mp4"
    assert restored.is_file()
    assert restored.read_bytes() == original


def test_apply_rescans_before_anything_moves(projects_dir: Path) -> None:
    """A unit that became referenced after the plan is skipped, not archived."""
    _make_unit(projects_dir, "ancient")
    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    assert plan.archive_units == ["ancient"]

    # somebody starts pointing at the unit after the plan was written
    _make_unit(
        projects_dir,
        "referrer",
        extra={
            "artifacts/asset_manifest.json": {"assets": ["ancient/renders/final.mp4"]}
        },
    )

    result = retention.apply_plan(plan, execute=True)
    assert result["archived"] == []
    assert result["skipped"][0]["project_id"] == "ancient"
    assert result["skipped"][0]["reason"] == "referenced_by_live_units"
    assert (projects_dir / "ancient" / "renders" / "final.mp4").is_file()


def test_decisions_are_recorded_in_an_append_only_log(projects_dir: Path) -> None:
    """Every archive decision is written down with its reference counts."""
    _make_unit(projects_dir, "ancient", ledger=True)
    _make_unit(projects_dir, "fresh", age=RECENT)

    plan = retention.plan_retention(projects_dir, RetentionPolicy())
    retention.apply_plan(plan, execute=True)

    rows = retention.read_decisions(projects_dir)
    archived = [row for row in rows if row.get("action") == "archive"]
    assert len(archived) == 1
    row = archived[0]
    assert row["project_id"] == "ancient"
    assert row["reason"] == "older_than_retention_window"
    assert row["reference_count"]["ledger"] == 1
    assert row["reference_count"]["asset"] == 0
    assert row["archive_mode"] == "move"
    assert row["dry_run"] is False

    # the log only grows
    retention.append_decision(projects_dir, {"kind": "retention_decision", "action": "keep"})
    rows_after = retention.read_decisions(projects_dir)
    assert len(rows_after) == len(rows) + 1
    assert rows_after[0] == rows[0]


# ---------------------------------------------------------------------------
# the disk gate
# ---------------------------------------------------------------------------


def test_disk_gate_warns_at_80_and_pauses_at_90(tmp_path: Path) -> None:
    """The two thresholds do two different things."""
    state = tmp_path / "disk_gate.json"
    gate = DiskGate(state, thresholds=DiskThresholds(80.0, 90.0), watch_path=tmp_path)

    gate.evaluate(used_percent=79.0, force=True)
    assert gate.status()["status"] == "ok"

    gate.evaluate(used_percent=85.0, force=True)
    status = gate.status()
    assert status["status"] == "disk_warning"
    assert status["warning"]["used_percent"] == 85.0

    gate.evaluate(used_percent=95.0, force=True)
    status = gate.status()
    assert status["status"] == "disk_paused"
    assert status["paused"]["reason"] == "disk_pressure"


def test_disk_gate_pause_lifts_itself_when_the_disk_recovers(tmp_path: Path) -> None:
    """An automatic pause is not a manual one: it lifts itself."""
    state = tmp_path / "disk_gate.json"
    gate = DiskGate(state, thresholds=DiskThresholds(80.0, 90.0), watch_path=tmp_path)
    gate.evaluate(used_percent=95.0, force=True)
    assert gate.status()["paused"] is not None
    gate.evaluate(used_percent=50.0, force=True)
    assert gate.status()["paused"] is None


def test_manual_pause_survives_a_healthy_disk(tmp_path: Path) -> None:
    """A manual pause is lifted by ``resume``, not by a low reading."""
    state = tmp_path / "disk_gate.json"
    gate = DiskGate(state, thresholds=DiskThresholds(80.0, 90.0), watch_path=tmp_path)
    gate.pause("operator_request")
    gate.evaluate(used_percent=10.0, force=True)
    assert gate.status()["paused"] is not None
    gate.resume()
    assert gate.status()["paused"] is None


def test_disk_pause_is_visible_and_resumable_through_om(
    projects_dir: Path, disk_state: Path, monkeypatch, capsys
) -> None:
    """``om retention status`` shows the pause; ``om retention resume`` lifts it."""
    monkeypatch.setenv("OPENMONTAGE_PROJECTS_DIR", str(projects_dir))
    gate = DiskGate(disk_state, thresholds=DiskThresholds(80.0, 90.0), watch_path=projects_dir)
    gate.evaluate(used_percent=95.0, force=True)

    assert cli_main(["--projects-dir", str(projects_dir), "retention", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["disk"]["status"] == "disk_paused"
    assert payload["disk"]["paused"]["reason"] == "disk_pressure"
    assert payload["policy"]["retention_days"] == 90

    assert cli_main(["--projects-dir", str(projects_dir), "retention", "resume", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["paused"] is None


def test_paid_submission_is_refused_while_the_disk_gate_is_paused(
    tmp_path: Path, disk_state: Path, monkeypatch
) -> None:
    """The pause stops the next paid submission, not just the report."""
    from tools.base_tool import BaseTool, ToolResult, ToolRuntime

    class _PaidTool(BaseTool):
        name = "test_retention_paid_tool"
        provider = "pixverse"
        runtime = ToolRuntime.API
        billing_model = "metered"

        def estimate_cost(self, inputs):
            return 0.5

        def execute(self, inputs):
            return ToolResult(success=True, data={"ok": True}, cost_usd=0.4)

    monkeypatch.setenv("OPENMONTAGE_DISK_GATE_STATE", str(disk_state))
    gate = DiskGate(disk_state, thresholds=DiskThresholds(80.0, 90.0), watch_path=tmp_path)
    gate.evaluate(used_percent=95.0, force=True)

    out = tmp_path / "out.mp4"
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is False
    assert result.data["failure_kind"] == "disk_paused"
    assert not out.exists()


def test_paid_submission_is_allowed_on_a_healthy_disk(
    tmp_path: Path, disk_state: Path, monkeypatch
) -> None:
    """A healthy disk does not stop production."""
    from tools.base_tool import BaseTool, ToolResult, ToolRuntime

    class _PaidTool(BaseTool):
        name = "test_retention_healthy_tool"
        provider = "pixverse"
        runtime = ToolRuntime.API
        billing_model = "metered"

        def estimate_cost(self, inputs):
            return 0.5

        def execute(self, inputs):
            return ToolResult(success=True, data={"ok": True}, cost_usd=0.4)

    monkeypatch.setenv("OPENMONTAGE_DISK_GATE_STATE", str(disk_state))
    gate = DiskGate(disk_state, thresholds=DiskThresholds(80.0, 90.0), watch_path=tmp_path)
    gate.evaluate(used_percent=42.0, force=True)

    out = tmp_path / "out.mp4"
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
    assert result.success is True


# ---------------------------------------------------------------------------
# the CLI
# ---------------------------------------------------------------------------


def test_cli_plan_is_read_only(projects_dir: Path, capsys) -> None:
    """``om retention plan`` reports and writes nothing."""
    _make_unit(projects_dir, "ancient", ledger=True)
    ledger = projects_dir / "_acceptance" / "ledger.jsonl"
    before = ledger.read_bytes()

    assert cli_main(["--projects-dir", str(projects_dir), "retention", "plan", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["archive_units"] == ["ancient"]
    assert payload["policy"]["retention_days"] == 90
    assert ledger.read_bytes() == before
    assert (projects_dir / "ancient").is_dir()
    assert not (projects_dir / "_archive").exists()


def test_cli_apply_needs_execute(projects_dir: Path, capsys) -> None:
    """``om retention apply`` without ``--execute`` is a dry run."""
    _make_unit(projects_dir, "ancient", ledger=True)

    code = cli_main(
        ["--projects-dir", str(projects_dir), "retention", "apply", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["dry_run"] is True
    assert payload["executed"] is False
    assert (projects_dir / "ancient").is_dir()


def test_cli_apply_execute_archives_and_restore_brings_it_back(
    projects_dir: Path, capsys
) -> None:
    """The whole loop: plan, apply, restore."""
    _make_unit(projects_dir, "ancient", ledger=True)

    code = cli_main(
        [
            "--projects-dir",
            str(projects_dir),
            "retention",
            "apply",
            "--execute",
            "--yes",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["executed"] is True
    assert (projects_dir / "_archive" / "ancient").is_dir()
    assert not (projects_dir / "ancient").exists()

    code = cli_main(
        ["--projects-dir", str(projects_dir), "retention", "restore", "ancient", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["restored"] is True
    assert (projects_dir / "ancient" / "renders" / "final.mp4").is_file()


def test_cli_apply_execute_needs_confirmation(projects_dir: Path, capsys) -> None:
    """Without ``--yes`` the non-interactive CLI refuses to archive."""
    _make_unit(projects_dir, "ancient", ledger=True)
    code = cli_main(
        ["--projects-dir", str(projects_dir), "retention", "apply", "--execute", "--json"]
    )
    assert code == 2
    assert (projects_dir / "ancient").is_dir()


def test_cli_retention_check_reports_the_pause(
    projects_dir: Path, disk_state: Path, capsys
) -> None:
    """``om retention check`` is the machine-readable question."""
    gate = DiskGate(disk_state, thresholds=DiskThresholds(80.0, 90.0), watch_path=projects_dir)
    gate.pause("operator_request")

    code = cli_main(["--projects-dir", str(projects_dir), "retention", "check", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 5
    assert payload["allowed"] is False
    assert payload["reason"] == "operator_request"


def test_cli_pause_and_resume_round_trip(projects_dir: Path, disk_state: Path, capsys) -> None:
    """The pause is visible to ``om`` and lifted by ``om``."""
    assert cli_main(["--projects-dir", str(projects_dir), "retention", "pause", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["paused"]["manual"] is True

    assert cli_main(["--projects-dir", str(projects_dir), "retention", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["disk"]["status"] == "disk_paused"

    assert cli_main(["--projects-dir", str(projects_dir), "retention", "resume", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["paused"] is None


def test_restore_of_an_unknown_unit_is_an_error(projects_dir: Path) -> None:
    """Restoring something that is not archived fails loudly."""
    with pytest.raises(RetentionError):
        retention.restore_project("nope", projects_dir)


def test_a_broken_disk_gate_returns_a_tool_failure_not_an_exception(
    tmp_path: Path, monkeypatch
) -> None:
    """Every DiskGateError becomes a ToolResult; execute() never leaks one."""
    import tools.base_tool as base_tool
    from lib.disk_gate import DiskGateError
    from tools.base_tool import BaseTool, ToolResult, ToolRuntime

    class _PaidTool(BaseTool):
        name = "test_retention_broken_gate_tool"
        provider = "pixverse"
        runtime = ToolRuntime.API
        billing_model = "metered"

        def estimate_cost(self, inputs):
            return 0.5

        def execute(self, inputs):
            return ToolResult(success=True, data={"ok": True}, cost_usd=0.4)

    def broken(tool, inputs):
        raise DiskGateError("disk state is unreadable")

    monkeypatch.setattr(base_tool, "_disk_gate_check", broken)
    out = tmp_path / "out.mp4"
    result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})

    assert result.success is False
    assert result.data["failure_kind"] == "disk_unavailable"
    assert not out.exists()
