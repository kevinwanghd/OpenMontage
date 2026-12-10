"""CARD-T04 — append-only acceptance ledger.

Covers the acceptance criteria of the card and the review fixes:

* deleting / archiving the render leaves the ledger unchanged;
* accepting the same project twice produces no duplicate entry;
* a corrupt ledger raises instead of silently degrading to a disk scan;
* a torn last line is tolerated and repaired, a repeated idempotency key is an
  idempotent hit — neither is corruption;
* concurrent accepts produce exactly one entry;
* ``om accept --backfill`` is idempotent;
* the ledger is append-only (earlier lines are never rewritten);
* the baseline window comes from the ledger, an empty or partial ledger
  reports no throughput and exits 3;
* project ids are confined to the projects root;
* variants of one source plan are deduplicated by lineage.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lib import acceptance_ledger
from lib.acceptance_ledger import (
    AcceptanceLedger,
    LedgerCorruptError,
    ProjectIdentityError,
    ProjectNotAcceptedError,
    ProjectPathError,
    PREDICATE_VERSION,
    PROBE_VERSION,
    RenderPathError,
)
from shortdrama.cli import main as cli_main

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_baseline():
    path = PROJECT_ROOT / "scripts" / "throughput_baseline.py"
    spec = importlib.util.spec_from_file_location("throughput_baseline_t04", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


baseline = _load_baseline()
build_report = baseline.build_report


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _make_project(
    root: Path,
    project_id: str,
    *,
    render: bool = True,
    render_name: str = "final.mp4",
    render_subdir: str | None = None,
    compose: bool = True,
    publish: str | None = None,
    derived_from: str | None = None,
    events: bool = True,
    declare_id: bool = True,
    pipeline_type: str = "short-drama",
) -> Path:
    """Create a minimal project tree that satisfies (or fails) accepted-v1.

    ``short-drama`` has no ``publish`` stage in its manifest, so a project
    built with it is *terminal* for acceptance. Use ``cinematic`` (which has a
    publish stage) to model a project that is still in production.
    """
    project_dir = root / project_id
    project_dir.mkdir(parents=True, exist_ok=True)
    meta = {"project_id": project_id, "pipeline_type": pipeline_type}
    if derived_from is not None:
        meta["derived_from"] = derived_from
    if declare_id:
        (project_dir / "project.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
    if render:
        renders = project_dir / "renders"
        if render_subdir:
            renders = renders / render_subdir
        renders.mkdir(parents=True, exist_ok=True)
        (renders / render_name).write_bytes(b"fake-render-bytes")
    if compose:
        (project_dir / "checkpoint_compose.json").write_text(
            json.dumps({
                "stage": "compose",
                "status": "completed",
                "timestamp": "2026-12-01T10:00:00+00:00",
            }),
            encoding="utf-8",
        )
    if publish is not None:
        status = {
            "approved": "completed",
            "unapproved": "completed",
            "pending": "awaiting_human",
        }[publish]
        (project_dir / "checkpoint_publish.json").write_text(
            json.dumps(
                {
                    "stage": "publish",
                    "status": status,
                    "human_approved": publish == "approved",
                }
            ),
            encoding="utf-8",
        )
    if events:
        (project_dir / "events.jsonl").write_text(
            json.dumps({"event": "start", "ts": "2026-12-01T10:00:00", "depth": 0}) + "\n"
            + json.dumps({"event": "finish", "ts": "2026-12-01T10:05:00", "depth": 0,
                          "success": True, "duration_s": 300}) + "\n",
            encoding="utf-8",
        )
    return project_dir


@pytest.fixture()
def projects_dir(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    root.mkdir()
    return root


def _ledger_path(projects_dir: Path) -> Path:
    return projects_dir / "_acceptance" / "ledger.jsonl"


def _lines(projects_dir: Path) -> list[str]:
    path = _ledger_path(projects_dir)
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_ledger(projects_dir: Path, records: list[dict]) -> None:
    path = _ledger_path(projects_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )


def _record(project_id: str, *, accepted_at: str, render_sha256: str = "abc",
            derived_from: str | None = None) -> dict:
    key = acceptance_ledger.idempotency_key(project_id, render_sha256, PREDICATE_VERSION)
    return {
        "version": "1.0",
        "project_id": project_id,
        "render_sha256": render_sha256,
        "render_path": f"{project_id}/renders/final.mp4",
        "predicate_version": PREDICATE_VERSION,
        "probe_version": PROBE_VERSION,
        "accepted_at": accepted_at,
        "derived_from": derived_from,
        "idempotency_key": key,
    }


# ---------------------------------------------------------------------------
# predicate
# ---------------------------------------------------------------------------


def test_accept_requires_render_compose_and_publish_approval(projects_dir: Path) -> None:
    _make_project(projects_dir, "no-render", render=False)
    _make_project(projects_dir, "no-compose", compose=False)
    _make_project(projects_dir, "publish-unapproved", publish="pending")

    for project_id, reason in (
        ("no-render", "no render"),
        ("no-compose", "compose not completed"),
        ("publish-unapproved", "publish not completed"),
    ):
        evaluation = acceptance_ledger.evaluate(projects_dir / project_id)
        assert evaluation.accepted is False
        assert evaluation.reason == reason


def test_accept_requires_publish_human_approval(projects_dir: Path) -> None:
    _make_project(projects_dir, "published", publish="unapproved")
    evaluation = acceptance_ledger.evaluate(projects_dir / "published")
    assert evaluation.accepted is False
    assert evaluation.reason == "publish not human-approved"


def test_accept_writes_entry_with_frozen_versions(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    entry, created, evaluation = acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    assert created is True
    assert evaluation.accepted is True
    assert entry.predicate_version == PREDICATE_VERSION == "accepted-v1"
    assert entry.probe_version == PROBE_VERSION == "probes-v1"
    assert entry.accepted_at
    assert entry.render_sha256
    assert entry.derived_from is None

    record = json.loads(_lines(projects_dir)[0])
    for field in ("project_id", "render_sha256", "predicate_version", "probe_version",
                  "accepted_at", "derived_from", "idempotency_key"):
        assert field in record
    assert record["project_id"] == "good"
    assert record["derived_from"] is None


def test_derived_from_is_recorded(projects_dir: Path) -> None:
    _make_project(projects_dir, "variant", derived_from="source-plan")
    entry, _, _ = acceptance_ledger.accept_project(projects_dir / "variant", projects_dir)
    assert entry.derived_from == "source-plan"


def test_idempotency_key_is_sha256_of_project_render_predicate(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    entry, _, _ = acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    expected = hashlib.sha256(
        f"good{entry.render_sha256}{PREDICATE_VERSION}".encode("utf-8")
    ).hexdigest()
    assert entry.idempotency_key == expected


# ---------------------------------------------------------------------------
# render discovery (single implementation)
# ---------------------------------------------------------------------------


def test_find_render_searches_render_subdirectories(projects_dir: Path) -> None:
    _make_project(projects_dir, "nested", render_name="scene-01.mp4", render_subdir="shots")
    render = acceptance_ledger.find_render(projects_dir / "nested")
    assert render is not None
    assert render.name == "scene-01.mp4"
    assert render.parent.name == "shots"

    evaluation = acceptance_ledger.evaluate(projects_dir / "nested")
    assert evaluation.accepted is True
    assert evaluation.render_sha256

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["counts"]["projects_with_render"] == 1


def test_find_render_prefers_final_mkv(projects_dir: Path) -> None:
    _make_project(projects_dir, "mkv", render_name="final.mkv")
    (projects_dir / "mkv" / "renders" / "scene.mp4").write_bytes(b"other")
    render = acceptance_ledger.find_render(projects_dir / "mkv")
    assert render is not None
    assert render.name == "final.mkv"

    evaluation = acceptance_ledger.evaluate(projects_dir / "mkv")
    assert evaluation.accepted is True


def test_baseline_uses_the_same_predicate_as_the_ledger(projects_dir: Path) -> None:
    _make_project(projects_dir, "ok")
    _make_project(projects_dir, "nested", render_name="scene-01.mp4", render_subdir="shots")
    _make_project(projects_dir, "no-compose", compose=False)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    rows = {row["project_id"]: row for row in report["projects"]}
    for project_dir in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        expected = acceptance_ledger.evaluate(project_dir).accepted
        assert rows[project_dir.name]["accepted"] is expected


# ---------------------------------------------------------------------------
# append-only + idempotency
# ---------------------------------------------------------------------------


def test_repeated_accept_does_not_duplicate_entries(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    first = _lines(projects_dir)

    _, created, _ = acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    assert created is False
    assert _lines(projects_dir) == first
    assert len(_lines(projects_dir)) == 1


def test_ledger_is_append_only_across_projects(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.accept_project(projects_dir / "a", projects_dir)
    first = _lines(projects_dir)
    acceptance_ledger.accept_project(projects_dir / "b", projects_dir)
    second = _lines(projects_dir)
    assert second[: len(first)] == first
    assert len(second) == 2
    assert json.loads(second[1])["project_id"] == "b"


def test_deleting_the_render_leaves_the_ledger_unchanged(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(project_dir, projects_dir)
    before = _ledger_path(projects_dir).read_text(encoding="utf-8")

    for render in (project_dir / "renders").rglob("*"):
        if render.is_file():
            render.unlink()

    assert _ledger_path(projects_dir).read_text(encoding="utf-8") == before
    with pytest.raises(ProjectNotAcceptedError):
        acceptance_ledger.accept_project(project_dir, projects_dir)
    assert _ledger_path(projects_dir).read_text(encoding="utf-8") == before


def test_acceptance_survives_project_directory_removal(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(project_dir, projects_dir)
    import shutil

    shutil.rmtree(project_dir)
    entries = AcceptanceLedger(projects_dir).read()
    assert [entry.project_id for entry in entries] == ["good"]


# ---------------------------------------------------------------------------
# damage: corruption vs tolerated damage
# ---------------------------------------------------------------------------


def test_corrupt_ledger_raises(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    path.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(LedgerCorruptError):
        AcceptanceLedger(projects_dir).read()


def test_corrupt_ledger_detects_tampered_idempotency_key(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    record = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    record["idempotency_key"] = "0" * 64
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(LedgerCorruptError):
        AcceptanceLedger(projects_dir).read()


def test_baseline_refuses_to_fall_back_when_ledger_is_corrupt(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    path.write_text("not json at all\n", encoding="utf-8")
    with pytest.raises(LedgerCorruptError):
        build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 3


def test_duplicate_idempotency_key_is_an_idempotent_hit_not_corruption(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    line = path.read_text(encoding="utf-8").splitlines()[0]
    path.write_text(line + "\n" + line + "\n", encoding="utf-8")

    ledger = AcceptanceLedger(projects_dir)
    entries = ledger.read()  # must not raise
    assert len(entries) == 1
    state = ledger.read_state()
    assert state["duplicate_keys"] == 1
    assert any(r["kind"] == "duplicate_idempotency_key" for r in state["repairs"])


def test_torn_last_line_is_tolerated_and_repaired(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    complete = path.read_text(encoding="utf-8")
    # a crashed writer left half a line at the end of the file
    path.write_text(complete + '{"project_id": "half", "render_sha', encoding="utf-8")

    ledger = AcceptanceLedger(projects_dir)
    entries = ledger.read()  # tolerated, not corruption
    assert [entry.project_id for entry in entries] == ["good"]
    state = ledger.read_state()
    assert state["torn_tail"] is True
    assert state["dropped_tail"] is True

    # the next append repairs the file instead of concatenating onto it
    _make_project(projects_dir, "second")
    acceptance_ledger.accept_project(projects_dir / "second", projects_dir)
    repaired = path.read_text(encoding="utf-8")
    assert '{"project_id": "half"' not in repaired
    ids = [json.loads(line)["project_id"] for line in repaired.splitlines() if line]
    assert ids == ["good", "second"]
    assert AcceptanceLedger(projects_dir).read_state()["torn_tail"] is False
    assert any(r["kind"] == "torn_tail_dropped" for r in
               AcceptanceLedger(projects_dir).read_state()["repair_log"])


# ---------------------------------------------------------------------------
# concurrency
# ---------------------------------------------------------------------------


def test_concurrent_threads_write_one_entry(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: acceptance_ledger.accept_project(projects_dir / "good", projects_dir),
            range(8),
        ))
    assert sum(1 for _, created, _ in results if created) == 1
    assert len(_lines(projects_dir)) == 1


def test_concurrent_processes_write_one_entry(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "shortdrama.cli", "--projects-dir", str(projects_dir),
             "accept", "good", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(PROJECT_ROOT),
        )
        for _ in range(5)
    ]
    codes = []
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        codes.append(proc.returncode)
        assert proc.returncode == 0, err.decode("utf-8", "replace")
    assert codes == [0] * 5
    assert len(_lines(projects_dir)) == 1


# ---------------------------------------------------------------------------
# completeness: terminal vs pending vs probe (P1-A)
# ---------------------------------------------------------------------------


def test_project_in_production_is_pending_not_missing(projects_dir: Path) -> None:
    """A project whose pipeline still owes a publish decision is pending."""
    # cinematic has a publish stage; no publish checkpoint yet -> in production
    _make_project(projects_dir, "in-production", pipeline_type="cinematic")
    acceptance_ledger.backfill(projects_dir)

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    ledger = report["acceptance_ledger"]
    assert ledger["pending_accept"] == ["in-production"]
    assert ledger["missing_in_ledger"] == []
    assert ledger["ledger_complete"] is True
    # a single-entry ledger has a zero-length window, so no rate is printed —
    # but the report is produced and the exit code is 0
    assert report["throughput"]["accepted_per_day"] is None
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 0


def test_probe_not_in_ledger_does_not_block(projects_dir: Path) -> None:
    """A probe that was never accepted into the ledger is not a gap."""
    _make_project(projects_dir, "real", publish="approved")
    _make_project(projects_dir, "holopix-demo", publish="approved")
    # the probe is not in the ledger; the real deliverable is
    _write_ledger(projects_dir, [_record("real", accepted_at="2026-12-01T00:00:00+00:00")])

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    ledger = report["acceptance_ledger"]
    assert ledger["probe_not_ledgered"] == ["holopix-demo"]
    assert ledger["missing_in_ledger"] == []
    assert ledger["pending_accept"] == []
    assert ledger["ledger_complete"] is True
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 0


def test_terminal_project_missing_from_the_ledger_blocks(projects_dir: Path) -> None:
    _make_project(projects_dir, "done", publish="approved")
    _make_project(projects_dir, "done-2", publish="approved")
    _write_ledger(projects_dir, [_record("done", accepted_at="2026-12-01T00:00:00+00:00")])

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["acceptance_ledger"]["missing_in_ledger"] == ["done-2"]
    assert report["acceptance_ledger"]["ledger_complete"] is False
    assert report["throughput"]["accepted_per_day"] is None
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 3


def test_project_id_mismatch_is_reported_and_does_not_block(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "mismatched", publish="approved")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "other", "pipeline_type": "short-drama"}), encoding="utf-8"
    )
    _write_ledger(projects_dir, [_record("mismatched", accepted_at="2026-12-01T00:00:00+00:00")])

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    ledger = report["acceptance_ledger"]
    assert ledger["project_id_mismatch"] == ["mismatched"]
    assert ledger["missing_in_ledger"] == []
    assert ledger["ledger_complete"] is True


def test_backfill_reports_project_id_mismatch(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "mismatched")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "other"}), encoding="utf-8"
    )
    result = acceptance_ledger.backfill(projects_dir)
    assert result["rejected"].get("project id mismatch") == 1
    assert result["appended"] == 0
    assert _lines(projects_dir) == []


# ---------------------------------------------------------------------------
# metric population and the two windows (P1-B / P1-C)
# ---------------------------------------------------------------------------


def test_per_accepted_metrics_divide_by_the_measured_population(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    population = report["metric_population"]
    assert population["size"] == 2
    assert population["accepted_frozen"] == 2
    # 300 s of active time per project -> 300 s per accepted, not 150 s
    assert report["throughput"]["active_hours_per_accepted"] == round(300 / 3600.0, 2)


def test_report_carries_both_windows_with_the_ledger_window_canonical(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    _write_ledger(projects_dir, [
        _record("a", accepted_at="2026-12-01T00:00:00+00:00"),
        _record("b", accepted_at="2026-12-08T00:00:00+00:00"),
    ])
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    throughput = report["throughput"]
    assert throughput["canonical_window"] == "ledger"
    assert throughput["accepted_per_day"] == round(2 / 7.0, 3)
    # the event window is minutes wide, so its number is much larger
    assert throughput["accepted_per_day_event_window"] != throughput["accepted_per_day"]
    assert report["window"]["ledger_window"]["days"] == 7.0
    assert report["window"]["hours"] > 0


def test_zero_events_exits_the_same_with_and_without_a_ledger(projects_dir: Path) -> None:
    _make_project(projects_dir, "a", events=False)
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 2
    _write_ledger(projects_dir, [_record("a", accepted_at="2026-12-01T00:00:00+00:00")])
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 2


# ---------------------------------------------------------------------------
# frozen probe list per entry (P2-8)
# ---------------------------------------------------------------------------


def test_production_uses_the_frozen_list_of_the_entry_probe_version(projects_dir: Path) -> None:
    # an entry judged with an unknown probe version must not be classified
    # with the current list
    record = _record("holopix-demo", accepted_at="2026-12-01T00:00:00+00:00")
    record["probe_version"] = "probes-v0"
    _write_ledger(projects_dir, [record])

    state = acceptance_ledger.ledger_counts(projects_dir)
    assert state["production"] == 1
    assert state["groups"][0]["is_probe"] is False
    assert state["groups"][0]["unknown_probe_version"] is True

    # the frozen probes-v1 list still classifies its own entries as probes
    _write_ledger(projects_dir, [
        _record("holopix-demo", accepted_at="2026-12-01T00:00:00+00:00"),
    ])
    state = acceptance_ledger.ledger_counts(projects_dir)
    assert state["production"] == 0
    assert state["groups"][0]["is_probe"] is True


def test_probe_patterns_for_known_and_unknown_versions() -> None:
    assert acceptance_ledger.probe_patterns_for("probes-v1") == acceptance_ledger.PROBE_PATTERNS
    assert acceptance_ledger.probe_patterns_for("probes-v99") is None


# ---------------------------------------------------------------------------
# concurrency, repair and locking (P2-4 / P2-5 / P2-7)
# ---------------------------------------------------------------------------


def test_repair_truncates_instead_of_rewriting_the_file(projects_dir: Path, monkeypatch) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    complete = path.read_text(encoding="utf-8")
    path.write_text(complete + '{"project_id": "half"', encoding="utf-8")
    # Compare against the bytes actually on disk: text-mode writes translate
    # newlines on Windows, so len(complete) is not the byte offset there.
    torn = path.read_bytes()
    expected_cut = torn.rfind(b"\n") + 1

    calls: list[tuple] = []
    real_truncate = acceptance_ledger.os.truncate

    def spy(file, length):
        calls.append((file, length))
        return real_truncate(file, length)

    monkeypatch.setattr(acceptance_ledger.os, "truncate", spy)
    _make_project(projects_dir, "second")
    acceptance_ledger.accept_project(projects_dir / "second", projects_dir)

    assert calls, "the torn tail must be truncated, not rewritten"
    # the last newline is kept: the file is cut right after it
    assert calls[0][1] == expected_cut
    ids = [json.loads(line)["project_id"] for line in path.read_text(encoding="utf-8").splitlines() if line]
    assert ids == ["good", "second"]


def test_read_path_takes_the_same_lock(projects_dir: Path, monkeypatch) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)

    ledger = acceptance_ledger.AcceptanceLedger(projects_dir)
    calls: list[int] = []
    original = acceptance_ledger.AcceptanceLedger._locked

    def counting_lock(self, timeout: float = 60.0):
        calls.append(1)
        return original(self, timeout)

    monkeypatch.setattr(acceptance_ledger.AcceptanceLedger, "_locked", counting_lock)
    ledger.read()
    ledger.entries_with_state()
    assert len(calls) >= 2


def test_repairs_are_deduplicated(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    complete = path.read_text(encoding="utf-8")
    path.write_text(complete + '{"project_id": "half"', encoding="utf-8")

    ledger = acceptance_ledger.AcceptanceLedger(projects_dir)
    for _ in range(3):
        ledger.read_state()
        ledger._repair_tail()

    log = ledger.repair_log()
    kinds = [row["kind"] for row in log]
    assert kinds.count("torn_tail_dropped") <= 1
    assert len(log) == len({(row["kind"], row.get("bytes")) for row in log})


# ---------------------------------------------------------------------------
# tail validation, unknown finality, timestamps (P1-1 / P1-2 / P2-1)
# ---------------------------------------------------------------------------


def test_tail_with_valid_json_but_missing_fields_is_truncated(projects_dir: Path) -> None:
    """A JSON-valid tail that is not a valid entry must be cut away."""
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    complete = path.read_text(encoding="utf-8")
    # valid JSON, but the record misses the required fields; the writer was
    # interrupted, so the line is not newline-terminated
    path.write_text(complete + json.dumps({"project_id": "half", "note": "x"}),
                    encoding="utf-8")

    ledger = acceptance_ledger.AcceptanceLedger(projects_dir)
    # the read tolerates it as a torn tail ...
    assert [entry.project_id for entry in ledger.read()] == ["good"]
    # ... and the repair cuts it away instead of terminating the line
    _make_project(projects_dir, "second")
    acceptance_ledger.accept_project(projects_dir / "second", projects_dir)

    text = path.read_text(encoding="utf-8")
    assert '"note"' not in text
    ids = [json.loads(line)["project_id"] for line in text.splitlines() if line]
    assert ids == ["good", "second"]
    # the ledger is still readable and consistent
    entries = acceptance_ledger.AcceptanceLedger(projects_dir).read()
    assert [entry.project_id for entry in entries] == ["good", "second"]


def test_tail_with_a_wrong_idempotency_key_is_truncated(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    path = _ledger_path(projects_dir)
    record = _record("half", accepted_at="2026-12-01T00:00:00+00:00")
    record["idempotency_key"] = "0" * 64
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(record), encoding="utf-8")

    ledger = acceptance_ledger.AcceptanceLedger(projects_dir)
    assert [entry.project_id for entry in ledger.read()] == ["good"]
    _make_project(projects_dir, "second")
    acceptance_ledger.accept_project(projects_dir / "second", projects_dir)
    entries = acceptance_ledger.AcceptanceLedger(projects_dir).read()
    assert [entry.project_id for entry in entries] == ["good", "second"]


def test_project_without_pipeline_type_blocks_the_report(projects_dir: Path) -> None:
    """An unknown finality must not be waved through as "still in production"."""
    project_dir = _make_project(projects_dir, "no-type")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "no-type"}), encoding="utf-8"
    )
    _write_ledger(projects_dir, [_record("other", accepted_at="2026-12-01T00:00:00+00:00")])

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    ledger = report["acceptance_ledger"]
    assert ledger["unknown_finality"] == ["no-type"]
    assert ledger["missing_in_ledger"] == []
    assert ledger["pending_accept"] == []
    assert ledger["ledger_complete"] is False
    assert report["throughput"]["accepted_per_day"] is None
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 3


def test_ledger_window_survives_naive_and_aware_timestamps(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    _write_ledger(projects_dir, [
        _record("a", accepted_at="2026-12-01T00:00:00"),        # naive
        _record("b", accepted_at="2026-12-08T00:00:00+00:00"),  # aware
    ])
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    window = report["window"]["ledger_window"]
    assert window["days"] == 7.0
    assert window["first_accepted_at"].endswith("+00:00")
    assert window["last_accepted_at"].endswith("+00:00")


def test_normalize_ts_makes_every_timestamp_aware_utc() -> None:
    naive = acceptance_ledger.normalize_ts("2026-12-01T00:00:00")
    aware = acceptance_ledger.normalize_ts("2026-12-01T08:00:00+08:00")
    assert naive is not None and aware is not None
    assert naive.tzinfo is not None and aware.tzinfo is not None
    assert naive == aware
    assert acceptance_ledger.normalize_ts("not a timestamp") is None


# ---------------------------------------------------------------------------
# row level reporting (P2-2 / P2-3 / P2-4)
# ---------------------------------------------------------------------------


def test_rows_keep_the_disk_reason_and_report_the_ledger_status(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    rows = {row["project_id"]: row for row in report["projects"]}
    assert rows["a"]["ledger_status"] == "in-ledger"
    assert rows["a"]["accepted_reason"] == "compose only (no publish stage)"
    assert rows["b"]["ledger_status"] == "in-ledger"


def test_row_production_uses_the_same_probe_list_as_the_counts(projects_dir: Path) -> None:
    _make_project(projects_dir, "real")
    _make_project(projects_dir, "holopix-demo")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    rows = {row["project_id"]: row for row in report["projects"]}
    assert rows["holopix-demo"]["production"] is False
    assert rows["real"]["production"] is True
    # the counts agree with the rows: one production deliverable
    assert report["counts"]["production"] == 1


def test_ledger_entries_and_the_report_count_are_not_the_same_thing(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    acceptance_ledger.backfill(projects_dir)
    state = acceptance_ledger.ledger_counts(projects_dir)
    assert isinstance(state["ledger_entries"], list)
    assert "entries" not in state

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert isinstance(report["acceptance_ledger"]["entries"], int)
    assert report["acceptance_ledger"]["entries"] == len(state["ledger_entries"])


# ---------------------------------------------------------------------------
# path safety
# ---------------------------------------------------------------------------


def test_resolve_project_dir_rejects_absolute_and_traversal(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    for bad in (str(projects_dir / "good"), "../outside", "good/../../outside"):
        with pytest.raises(ProjectPathError):
            acceptance_ledger.resolve_project_dir(projects_dir, bad)
    # the projects root itself is not a project
    with pytest.raises(ProjectPathError):
        acceptance_ledger.resolve_project_dir(projects_dir, ".")
    with pytest.raises(ProjectPathError):
        acceptance_ledger.resolve_project_dir(projects_dir, "")
    with pytest.raises(ProjectPathError):
        acceptance_ledger.resolve_project_dir(projects_dir, "missing")
    resolved = acceptance_ledger.resolve_project_dir(projects_dir, "good")
    assert resolved.name == "good"


def test_accept_project_validates_the_project_id_at_library_level(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "good")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "other"}), encoding="utf-8"
    )
    with pytest.raises(ProjectIdentityError):
        acceptance_ledger.accept_project(project_dir, projects_dir)
    assert _lines(projects_dir) == []


def test_resolve_project_id_rejects_a_mismatched_marker(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "good")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "other"}), encoding="utf-8"
    )
    with pytest.raises(ProjectIdentityError):
        acceptance_ledger.resolve_project_id(project_dir)


def test_render_outside_the_projects_root_is_refused(projects_dir: Path) -> None:
    outside = projects_dir.parent / "outside.mp4"
    outside.write_bytes(b"x")
    with pytest.raises(RenderPathError):
        acceptance_ledger._relative_render_path(projects_dir, str(outside))


def test_cli_accept_rejects_unsafe_project_ids(projects_dir: Path, capsys) -> None:
    _make_project(projects_dir, "good")
    for bad in (str(projects_dir / "good"), "../good", "good/../../good", "."):
        code = cli_main(["--projects-dir", str(projects_dir), "accept", bad, "--json"])
        assert code == 2
    assert not _ledger_path(projects_dir).exists()


def test_cli_accept_rejects_a_project_id_mismatch(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "good")
    (project_dir / "project.json").write_text(
        json.dumps({"project_id": "other"}), encoding="utf-8"
    )
    assert cli_main(["--projects-dir", str(projects_dir), "accept", "good", "--json"]) == 2
    assert not _ledger_path(projects_dir).exists()


# ---------------------------------------------------------------------------
# backfill
# ---------------------------------------------------------------------------


def test_backfill_is_idempotent(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    _make_project(projects_dir, "not-accepted", compose=False)

    first = acceptance_ledger.backfill(projects_dir)
    assert first["appended"] == 2
    assert first["already_accepted"] == 0
    assert first["rejected"].get("compose not completed") == 1
    lines = _lines(projects_dir)
    assert len(lines) == 2

    second = acceptance_ledger.backfill(projects_dir)
    assert second["appended"] == 0
    assert second["already_accepted"] == 2
    assert _lines(projects_dir) == lines


def test_backfill_skips_the_ledger_directory(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    acceptance_ledger.backfill(projects_dir)
    result = acceptance_ledger.backfill(projects_dir)
    assert result["scanned"] == 1


# ---------------------------------------------------------------------------
# baseline counts, window and completeness
# ---------------------------------------------------------------------------


def test_baseline_counts_accepted_from_the_ledger(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.backfill(projects_dir)

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["counts"]["accepted"] == 2
    assert report["counts"]["accepted_deliverables"] == 2
    assert report["acceptance_ledger"]["present"] is True
    assert report["acceptance_ledger"]["entries"] == 2
    assert report["acceptance_ledger"]["ledger_complete"] is True


def test_baseline_accepted_survives_render_deletion(projects_dir: Path) -> None:
    project_dir = _make_project(projects_dir, "a")
    acceptance_ledger.backfill(projects_dir)
    for render in (project_dir / "renders").rglob("*"):
        if render.is_file():
            render.unlink()

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["counts"]["accepted"] == 1


def test_baseline_without_ledger_keeps_disk_behaviour(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["acceptance_ledger"]["present"] is False
    assert report["counts"]["accepted"] == 1
    assert report["throughput"]["accepted_per_day"] is not None


def test_baseline_does_not_count_the_ledger_directory_as_a_project(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["counts"]["projects_total"] == 1
    assert all(p["project_id"] != "_acceptance" for p in report["projects"])


def test_baseline_uses_the_ledger_window_for_accepted_per_day(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    _write_ledger(projects_dir, [
        _record("a", accepted_at="2026-12-01T00:00:00+00:00"),
        _record("b", accepted_at="2026-12-08T00:00:00+00:00"),
    ])
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    # 7 ledger days, not the disk event window (which is minutes)
    assert report["window"]["ledger_window"]["days"] == 7.0
    assert report["throughput"]["accepted_per_day"] == round(2 / 7.0, 3)


def test_baseline_with_empty_ledger_reports_no_throughput(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _write_ledger(projects_dir, [])
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["acceptance_ledger"]["ledger_complete"] is False
    assert report["acceptance_ledger"]["missing_in_ledger"] == ["a"]
    assert report["throughput"]["accepted_per_day"] is None
    assert report["throughput"]["production_per_day"] is None
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 3


def test_baseline_with_partial_ledger_reports_no_throughput(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    _write_ledger(projects_dir, [_record("a", accepted_at="2026-12-01T00:00:00+00:00")])
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["acceptance_ledger"]["ledger_complete"] is False
    assert report["acceptance_ledger"]["missing_in_ledger"] == ["b"]
    assert report["throughput"]["accepted_per_day"] is None
    assert baseline.main(["--projects-dir", str(projects_dir)]) == 3


def test_baseline_per_accepted_metrics_use_the_accepted_population(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    accepted = report["counts"]["accepted"]
    assert accepted == 2
    assert report["counts"]["accepted_with_disk_state"] == 2
    # both projects carry 300 s of active time
    assert report["throughput"]["active_hours_per_accepted"] == round(300 * 2 / 2 / 3600.0, 2)


# ---------------------------------------------------------------------------
# lineage
# ---------------------------------------------------------------------------


def test_lineage_groups_deduplicate_variants(projects_dir: Path) -> None:
    _make_project(projects_dir, "source")
    _make_project(projects_dir, "variant-16x9", derived_from="source")
    _make_project(projects_dir, "variant-9x16", derived_from="source")
    acceptance_ledger.backfill(projects_dir)

    state = acceptance_ledger.ledger_counts(projects_dir)
    assert state["accepted"] == 1            # one lineage root
    assert state["accepted_deliverables"] == 3
    assert state["production"] == 1
    assert state["groups"][0]["root"] == "source"
    assert sorted(state["groups"][0]["project_ids"]) == ["source", "variant-16x9", "variant-9x16"]

    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["counts"]["accepted"] == 1
    assert report["counts"]["accepted_deliverables"] == 3
    # the per-accepted metrics divide by the same accepted count
    assert report["counts"]["accepted_with_disk_state"] == 1


def test_lineage_root_follows_the_chain(projects_dir: Path) -> None:
    parents = {"c": "b", "b": "a"}
    assert acceptance_ledger.lineage_root("c", parents) == "a"
    assert acceptance_ledger.lineage_root("b", parents) == "a"
    assert acceptance_ledger.lineage_root("a", parents) == "a"
    # a cycle must not loop forever
    assert acceptance_ledger.lineage_root("x", {"x": "y", "y": "x"}) in {"x", "y"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_acceptance_timestamp_comes_from_the_compose_checkpoint(projects_dir: Path) -> None:
    _make_project(projects_dir, "good")
    entry, _, _ = acceptance_ledger.accept_project(projects_dir / "good", projects_dir)
    # a backfilled project must not be stamped with "now": the window would
    # collapse and the historical rate would be meaningless
    assert entry.accepted_at == "2026-12-01T10:00:00+00:00"
    assert entry.accepted_at_source == "compose checkpoint"


def test_backfill_keeps_the_historical_window(projects_dir: Path) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    acceptance_ledger.backfill(projects_dir)
    report = build_report(projects_dir, 30.0, acceptance_ledger.PROBE_PATTERNS)
    assert report["window"]["ledger_window"]["first_accepted_at"] == "2026-12-01T10:00:00+00:00"
    assert report["acceptance_ledger"]["ledger_complete"] is True


def test_cli_accept_is_idempotent(projects_dir: Path, capsys) -> None:
    _make_project(projects_dir, "good")
    code = cli_main(["--projects-dir", str(projects_dir), "accept", "good", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "accepted"
    assert payload["entry"]["project_id"] == "good"

    code = cli_main(["--projects-dir", str(projects_dir), "accept", "good", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "already-accepted"
    assert len(_lines(projects_dir)) == 1


def test_cli_accept_rejects_a_project_that_fails_the_predicate(projects_dir: Path) -> None:
    _make_project(projects_dir, "bad", compose=False)
    code = cli_main(["--projects-dir", str(projects_dir), "accept", "bad", "--json"])
    assert code == 2
    assert not _ledger_path(projects_dir).exists()


def test_cli_accept_backfill_is_idempotent(projects_dir: Path, capsys) -> None:
    _make_project(projects_dir, "a")
    _make_project(projects_dir, "b")
    code = cli_main(["--projects-dir", str(projects_dir), "accept", "--backfill", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["appended"] == 2
    lines = _lines(projects_dir)

    code = cli_main(["--projects-dir", str(projects_dir), "accept", "--backfill", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["appended"] == 0
    assert payload["already_accepted"] == 2
    assert _lines(projects_dir) == lines


def test_cli_accept_requires_a_project_or_backfill(projects_dir: Path) -> None:
    assert cli_main(["--projects-dir", str(projects_dir), "accept", "--json"]) == 2
