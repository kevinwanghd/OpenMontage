"""Fixture tests for scripts/part1_acceptance.py (CARD-T18 / S1).

The command is the Part I acceptance gate, so its failure modes are the
point of these tests: missing evidence must never read as a pass, the
tool-declaration cost caliber must never stand in for the call caliber, and
the same input must always produce the same verdict and the same numbers.

No network, no paid calls, no writes outside ``tmp_path``.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the test resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-11
from lib.acceptance_ledger import (  # noqa: E402
    AcceptanceEntry,
    AcceptanceLedger,
    idempotency_key,
)
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the test resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-11
from lib import throughput_metrics as metrics  # noqa: E402


def _load_acceptance():
    path = PROJECT_ROOT / "scripts" / "part1_acceptance.py"
    spec = importlib.util.spec_from_file_location("part1_acceptance", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


acceptance = _load_acceptance()

#: Inside the PRD §1.4 window (after the mechanism go-live).
WINDOW_TS = "2026-12-11T09:00:00+00:00"
#: Before the mechanism go-live: baseline context only.
HISTORY_TS = "2026-12-01T09:00:00+00:00"

PIPELINE = "talking-head"  # no review_blocking stages -> the fixture is clean


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _events(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def _project(
    root: Path,
    name: str,
    *,
    ts: str = WINDOW_TS,
    calls: int = 10,
    assets: int = 9,
    failures: int = 0,
    cost_source: str | None = "provider_reported",
    rewrites: int = 0,
) -> str:
    """One accepted title with ``calls`` depth-0 finishes.

    ``assets`` of them write a first-time ``output_path`` (asset calls), the
    rest are orchestration waste. ``failures`` of them fail. ``cost_source``
    is written on every finish unless it is ``None`` (field absent).
    """
    project = root / name
    project.mkdir(parents=True)
    _write_json(project / "project.json", {"project_id": name, "pipeline_type": PIPELINE})
    (project / "renders").mkdir()
    (project / "renders" / "final.mp4").write_bytes(b"x" * 32)
    _write_json(
        project / "checkpoint_compose.json",
        {"stage": "compose", "status": "completed", "timestamp": ts},
    )
    _write_json(
        project / "checkpoint_publish.json",
        {"stage": "publish", "status": "completed", "human_approved": True, "timestamp": ts},
    )
    earlier = _shift(ts, -3600)
    # idea: in_progress -> completed is a protocol transition (not a rewrite)
    _write_json(
        project / "history" / "checkpoint_idea_previous.json",
        {"stage": "idea", "status": "in_progress", "timestamp": earlier},
    )
    _write_json(
        project / "checkpoint_idea.json",
        {"stage": "idea", "status": "completed", "timestamp": ts},
    )
    # scene_plan re-runs: completed -> completed is a rewrite
    for index in range(rewrites):
        _write_json(
            project / "history" / f"checkpoint_scene_plan_{index}.json",
            {"stage": "scene_plan", "status": "completed", "timestamp": _shift(ts, -3600 + index * 60)},
        )
    if rewrites:
        _write_json(
            project / "checkpoint_scene_plan.json",
            {"stage": "scene_plan", "status": "completed", "timestamp": ts},
        )
    rows = []
    for index in range(calls):
        success = index >= failures
        row = {
            "ts": ts,
            "event": "finish",
            "tool": "t",
            "depth": 0,
            "success": success,
            "duration_s": 1.0,
            "cost_usd": 0.1,
        }
        if success and (index - failures) < assets:
            row["output_path"] = f"assets/asset-{index}.mp4"
        if cost_source is not None:
            row["cost_source"] = cost_source
        rows.append(row)
    _events(project / "events.jsonl", rows)
    return name


def _shift(ts: str, seconds: int) -> str:
    """A timestamp shifted by ``seconds`` (checkpoint versions need distinct times)."""
    stamp = metrics.parse_ts(ts)
    assert stamp is not None
    return (stamp + timedelta(seconds=seconds)).isoformat()


def _ledger(root: Path, project_ids: list[str], accepted_at: str = "2026-12-11T10:00:00+00:00") -> None:
    """Freeze the accepted history for the given titles (append-only)."""
    ledger = AcceptanceLedger(root)
    for project_id in project_ids:
        digest = hashlib.sha256(project_id.encode("utf-8")).hexdigest()
        ledger.append(
            AcceptanceEntry(
                project_id=project_id,
                render_sha256=digest,
                accepted_at=accepted_at,
                idempotency_key=idempotency_key(project_id, digest, "accepted-v1"),
            )
        )


def _run(projects_dir: Path, capsys, extra: list[str] | None = None) -> tuple[int, str, str]:
    argv = ["--projects-dir", str(projects_dir)] + list(extra or [])
    code = acceptance.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _metric(result: dict, metric_id: str) -> dict:
    return next(row for row in result["metrics"] if row["id"] == metric_id)


def _result(projects_dir: Path) -> dict:
    """The acceptance result of a fixture, without running the mechanism scan."""
    report, provenance = acceptance.load_baseline_report(projects_dir, None)
    return acceptance.compute_acceptance(projects_dir, report, provenance)


# --- evidence gates --------------------------------------------------------

def test_production_sample_below_five_is_insufficient_evidence(tmp_path: Path, capsys) -> None:
    """Fewer than 5 production titles: exit 3 and the gap says what is missing."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(3)]
    _ledger(tmp_path, ids)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 3
    assert "I-A 指标验收：未通过（证据不足）" in out
    assert "production 样本 < 5 部" in out
    assert "还差 2 部" in out

    result = _result(tmp_path)
    assert result["status"]["i_a"] == "insufficient_evidence"
    kinds = [gap["kind"] for gap in result["evidence"]["gaps"]]
    assert "production_sample" in kinds
    assert result["evidence"]["sufficient"] is False


def test_probe_only_population_is_never_a_pass(tmp_path: Path, capsys) -> None:
    """Probe titles never count as the production sample (PRD §1.4 纪律 1)."""
    probe_names = [
        "holopix-e2e-1",
        "molica-LIVE1",
        "short-drama-01",
        "backlot-demo-run",
        "molica-cinematic-x",
        "molica_selector_demo",
    ]
    ids = [_project(tmp_path, name) for name in probe_names]
    _ledger(tmp_path, ids)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 3
    assert "I-A 指标验收：未通过（证据不足）" in out
    assert "production 样本 < 5 部" in out

    result = _result(tmp_path)
    assert result["population"]["production_titles_in_window"] == 0
    assert result["population"]["probe_titles"] == len(probe_names)
    assert result["status"]["i_a"] == "insufficient_evidence"


def test_history_only_window_is_insufficient_evidence(tmp_path: Path, capsys) -> None:
    """Pre-go-live data is baseline context, never a verdict (纪律 3 + 4)."""
    ids = [
        _project(tmp_path, f"old-title-{index}", ts=HISTORY_TS)
        for index in range(6)
    ]
    _ledger(tmp_path, ids, accepted_at=HISTORY_TS)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 3
    assert "数据窗口为空" in out
    assert "production 样本 < 5 部" in out

    result = _result(tmp_path)
    assert result["population"]["production_titles_in_window"] == 0
    assert result["population"]["window_events"] == 0
    # the historical numbers are reported as reference only
    assert result["reference"]["note"]
    assert result["status"]["i_a"] == "insufficient_evidence"


def test_missing_ledger_is_insufficient_evidence(tmp_path: Path, capsys) -> None:
    """A missing accepted ledger blocks the verdict even with 5 titles."""
    for index in range(5):
        _project(tmp_path, f"title-{index}")

    code, out, _ = _run(tmp_path, capsys)
    assert code == 3
    assert "accepted 账本缺失" in out
    # the gap tells how to close it and forbids a historical backfill
    assert "om accept <project>" in out
    assert "backfill" in out

    result = _result(tmp_path)
    assert any(gap["kind"] == "ledger_missing" for gap in result["evidence"]["gaps"])


def test_incomplete_ledger_is_insufficient_evidence(tmp_path: Path, capsys) -> None:
    """An accepted title missing from the ledger blocks the verdict."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids[:4])  # the fifth title is accepted on disk but not frozen

    code, out, _ = _run(tmp_path, capsys)
    assert code == 3
    assert "accepted 账本不完备" in out

    result = _result(tmp_path)
    gap = next(gap for gap in result["evidence"]["gaps"] if gap["kind"] == "ledger_incomplete")
    assert gap["missing_in_ledger"] == ["title-4"]


# --- verdicts --------------------------------------------------------------

def test_all_metrics_met_exits_zero(tmp_path: Path, capsys) -> None:
    """5 production titles inside the window, all four targets met -> exit 0."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 0
    assert "I-A 指标验收：通过" in out
    assert "M-A 机制验收：通过" in out

    result = _result(tmp_path)
    assert result["status"]["i_a"] == "pass"
    assert result["status"]["m_a"] == "pass"
    assert result["evidence"]["sufficient"] is True
    assert result["population"]["production_titles_in_window"] == 5
    for metric in result["metrics"]:
        assert metric["met"] is True, metric
    assert _metric(result, "I-1")["actual"] == 1.0
    assert _metric(result, "I-2")["actual"] == 0.0
    assert _metric(result, "I-3")["actual"] == 0.0
    assert _metric(result, "I-4")["actual"] == 1.0


def test_metric_above_target_exits_one(tmp_path: Path, capsys) -> None:
    """Evidence is sufficient but the waste caliber misses its target -> exit 1."""
    ids = [
        _project(tmp_path, f"title-{index}", calls=20, assets=1)
        for index in range(5)
    ]
    _ledger(tmp_path, ids)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 1
    assert "I-A 指标验收：未通过" in out
    assert "证据不足" not in out.split("## 2.")[0]

    result = _result(tmp_path)
    assert result["status"]["i_a"] == "fail"
    assert result["evidence"]["sufficient"] is True
    waste = _metric(result, "I-1")
    assert waste["actual"] == 19.0
    assert waste["met"] is False
    assert waste["target"] == 12.0


def test_rewrite_rate_above_target_exits_one(tmp_path: Path, capsys) -> None:
    """A rewrite-heavy production population fails I-2 (target <= 15%)."""
    ids = [
        _project(tmp_path, f"title-{index}", rewrites=4)
        for index in range(5)
    ]
    _ledger(tmp_path, ids)

    code, _out, _ = _run(tmp_path, capsys)
    result = _result(tmp_path)
    rewrite = _metric(result, "I-2")
    assert rewrite["actual"] is not None and rewrite["actual"] > 0.15
    assert rewrite["met"] is False
    assert code == 1


def test_cost_coverage_uses_the_call_caliber_not_the_declaration_caliber(
    tmp_path: Path, capsys
) -> None:
    """I-4 counts calls, not tool declarations (PRD §1.4 纪律 2).

    Every call in the fixture has no ``cost_source`` at all, so the call
    caliber is 0%. The declaration caliber (the repo-wide tool audit) stays
    at 100% and must not rescue I-4.
    """
    ids = [
        _project(tmp_path, f"title-{index}", cost_source=None)
        for index in range(5)
    ]
    _ledger(tmp_path, ids)

    code, out, _ = _run(tmp_path, capsys)
    assert code == 1

    result = _result(tmp_path)
    coverage = _metric(result, "I-4")
    assert coverage["actual"] == 0.0
    assert coverage["met"] is False
    assert coverage["denominator"] == 50
    assert coverage["numerator"] == 0
    # the two calibers are reported separately and never mixed
    declaration = result["cost_calibers"]["declaration_caliber"]
    assert declaration["ratio"] is not None
    assert declaration["ratio"] >= 0.99
    assert result["cost_calibers"]["calls_caliber"]["ratio"] == 0.0
    assert "calls_caliber" in out
    assert "declaration_caliber" in out


def test_cost_coverage_counts_reported_sources(tmp_path: Path, capsys) -> None:
    """A reported cost source counts; ``unreported`` does not."""
    ids = [_project(tmp_path, f"title-{index}", cost_source="provider_reported") for index in range(5)]
    _ledger(tmp_path, ids)
    result = _result(tmp_path)
    coverage = _metric(result, "I-4")
    assert coverage["numerator"] == coverage["denominator"] == 50
    assert coverage["met"] is True


# --- window discipline -----------------------------------------------------

def test_window_excludes_pre_go_live_events(tmp_path: Path) -> None:
    """Only the calls after the go-live count towards the verdict."""
    # the historical part of this title is pure waste (4 calls, no asset)
    _project(tmp_path, "mixed", calls=4, assets=0, ts=HISTORY_TS)
    # after the go-live the same title works cleanly (6 calls, 6 assets)
    rows = []
    for index in range(6):
        rows.append({
            "ts": WINDOW_TS,
            "event": "finish",
            "tool": "t",
            "depth": 0,
            "success": True,
            "duration_s": 1.0,
            "cost_usd": 0.1,
            "cost_source": "provider_reported",
            "output_path": f"assets/new-{index}.mp4",
        })
    _events(tmp_path / "mixed" / "events.jsonl", rows)
    _ledger(tmp_path, ["mixed"])

    result = _result(tmp_path)
    waste = _metric(result, "I-1")
    # the window drops the 4 wasteful historical calls: waste is 0, not 4
    assert waste["denominator"] == 1
    assert waste["numerator"] == 0
    assert result["population"]["production_titles_in_window"] == 1


def test_windowed_transitions_match_the_shared_implementation(tmp_path: Path) -> None:
    """Drift guard: the windowed transition list equals the shared one."""
    _project(tmp_path, "drift", rewrites=2)
    project_dir = tmp_path / "drift"
    shared = metrics.stage_transitions(project_dir)
    local = acceptance.windowed_transitions(project_dir, None)
    assert sorted(
        (row["stage"], row["from"], row["to"], row["kind"]) for row in shared
    ) == sorted(
        (row["stage"], row["from"], row["to"], row["kind"]) for row in local
    )


def test_pre_window_transitions_are_not_counted(tmp_path: Path) -> None:
    """A rewrite that happened before the go-live is baseline context."""
    _project(tmp_path, "old-rewrite", ts=HISTORY_TS, rewrites=2)
    _ledger(tmp_path, ["old-rewrite"], accepted_at=HISTORY_TS)
    result = _result(tmp_path)
    rewrite = _metric(result, "I-2")
    assert rewrite["actual"] is None  # nothing inside the window to judge


# --- reproducibility -------------------------------------------------------

def test_two_runs_produce_the_same_verdict_and_numbers(tmp_path: Path, capsys) -> None:
    """Same input, same verdict and same numbers (card acceptance 8)."""
    ids = [
        _project(tmp_path, f"title-{index}", calls=12, assets=8)
        for index in range(5)
    ]
    _ledger(tmp_path, ids)

    first = _result(tmp_path)
    second = _result(tmp_path)
    assert first["status"] == second["status"]
    assert first["metrics"] == second["metrics"]
    assert first["population"] == second["population"]

    code_a, out_a, _ = _run(tmp_path, capsys)
    code_b, out_b, _ = _run(tmp_path, capsys)
    assert code_a == code_b
    assert _strip_timestamp(out_a) == _strip_timestamp(out_b)


def _strip_timestamp(markdown: str) -> str:
    """Drop the generation timestamp so two reports can be compared."""
    return "\n".join(
        line for line in markdown.splitlines()
        if not line.startswith("生成时间：")
    )


# --- report contract -------------------------------------------------------

def test_report_never_suggests_lowering_the_target(tmp_path: Path, capsys) -> None:
    """PRD §1.4 纪律 5: the report never proposes a lower target."""
    ids = [_project(tmp_path, f"title-{index}", calls=30, assets=1) for index in range(5)]
    _ledger(tmp_path, ids)
    _code, out, _ = _run(tmp_path, capsys)
    for forbidden in ("降低目标", "下调目标", "放宽目标", "建议降低"):
        assert forbidden not in out


def test_baseline_json_input_is_used(tmp_path: Path, capsys) -> None:
    """``--baseline-json`` is read instead of running the baseline again."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)
    report, _ = acceptance.load_baseline_report(tmp_path, None)
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

    json_path = tmp_path / "part1.json"
    code, _out, _ = _run(
        tmp_path, capsys,
        ["--baseline-json", str(baseline_path), "--json-out", str(json_path)],
    )
    assert code == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["baseline"]["source"] == "file"
    assert payload["baseline"]["path"] == str(baseline_path)
    assert payload["baseline"]["projects_dir_match"] is True


def test_cap_fields_are_carried_read_only(tmp_path: Path, capsys) -> None:
    """The cap formula is carried out of the baseline report, never computed."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)
    report, _ = acceptance.load_baseline_report(tmp_path, None)
    report["cap"] = {
        "formula": "T = C × u × 24 / A ; capped = (T < 14)",
        "target_per_day": 14,
        "C": 4,
        "C_source": "config",
        "u": 0.00322449,
        "u_source": "fold_from_accepted_population_uniform_sessions",
        "u_measured_union": 0.026298,
        "A": 0.7864,
        "T": 0.3936,
        "T_unit": "accepted/天",
        "capped": True,
        "suggested_target": 0.39,
        "suggested_target_reason": "取最小值：人审容量 17.14",
        "capacity_constraints": {"agent_wall_clock": 0.3936, "human_five_gates": 17.14},
        "capacity_constraints_unavailable": {"local_render": "无本地渲染数据", "quota": None},
        "note": "目标变更需用户拍板，脚本不自动改",
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

    code, out, _ = _run(tmp_path, capsys, ["--baseline-json", str(baseline_path)])
    assert code == 0
    assert "需重新封顶" in out
    assert "| capped = (T < 目标) | True |" in out
    assert "fold_from_accepted_population_uniform_sessions" in out
    assert "0.7864" in out and "0.3936" in out
    assert "0.026298" in out or "2.63%" in out  # the union diagnostic travels too
    assert "人审容量 17.14" in out
    # the command must not change the target itself
    assert "不修改目标" in out


def test_tool_hours_calibers_use_the_acceptance_caliber(tmp_path: Path, capsys) -> None:
    """The tool-hours acceptance caliber follows the block's own caliber name.

    ``throughput.tool_ok_hours_per_accepted`` was removed upstream: the old
    name pointed at the accepted-only caliber (reference only). The report
    must show the full caliber as the acceptance caliber.
    """
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)
    report, _ = acceptance.load_baseline_report(tmp_path, None)
    report["tool_hours_calibers"] = {
        "acceptance_caliber": "full",
        "tool_ok_hours_per_accepted_full": 0.705,
        "tool_ok_hours_per_accepted_accepted_only": 0.38,
        "definition_full": "全量口径（**验收口径**）",
        "definition_accepted_only": "accepted-only 口径（**仅参考**）",
        "note": "PRD §6.1：验收只看全量口径",
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    json_path = tmp_path / "part1.json"

    code, out, _ = _run(
        tmp_path, capsys,
        ["--baseline-json", str(baseline_path), "--json-out", str(json_path)],
    )
    assert code == 0
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    calibers = payload["tool_hours_calibers"]
    assert calibers["acceptance_caliber"] == "full"
    assert calibers["acceptance_value"] == 0.705
    assert calibers["tool_ok_hours_per_accepted_accepted_only"] == 0.38
    assert "acceptance_caliber=full" in out
    assert "0.705" in out


def test_pipeline_split_is_carried_read_only(tmp_path: Path, capsys) -> None:
    """The per-pipeline buckets are carried out of the baseline report."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)
    report, _ = acceptance.load_baseline_report(tmp_path, None)
    report["pipeline_split"] = {
        "definition": "PRD §9.6-3：不得相加冒充 14/天",
        "buckets": [
            {"label": "5 门（cinematic + animated-explainer）", "accepted": 3, "production": 2,
             "accepted_per_day": 0.1, "production_per_day": 0.07},
            {"label": "short-drama（9 门）", "accepted": 1, "production": 1,
             "accepted_per_day": 0.03, "production_per_day": 0.03},
            {"label": "其他流水线", "accepted": 1, "production": 1,
             "accepted_per_day": 0.03, "production_per_day": 0.03},
        ],
        "totals": {"accepted": 5, "production": 4, "accepted_per_day": 0.16, "production_per_day": 0.13},
        "totals_note": "合计值，勿当作 14/天 目标的达成度",
    }
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

    code, out, _ = _run(tmp_path, capsys, ["--baseline-json", str(baseline_path)])
    assert code == 0
    assert "5 门（cinematic + animated-explainer）" in out
    assert "合计值，勿当作 14/天 目标的达成度" in out
    # the I-A population is the production one
    assert "production 人口" in out


def test_json_report_is_written(tmp_path: Path, capsys) -> None:
    """``--json-out`` writes the machine-readable report."""
    ids = [_project(tmp_path, f"title-{index}") for index in range(5)]
    _ledger(tmp_path, ids)
    json_path = tmp_path / "part1.json"
    md_path = tmp_path / "part1.md"
    _code, _out, _ = _run(
        tmp_path, capsys, ["--json-out", str(json_path), "--out", str(md_path)]
    )
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["status"]["i_a"] == "pass"
    assert payload["status"]["exit_code"] == 0
    assert payload["window"]["start"] == acceptance.MECHANISM_GO_LIVE
    assert len(payload["metrics"]) == 4
    assert md_path.read_text(encoding="utf-8").startswith("# Part I 验收报告")


def test_a_missing_project_directory_is_reported_not_a_crash(tmp_path: Path) -> None:
    """A title the baseline names but whose events are gone is data, not a crash."""
    cutoff = acceptance.datetime.fromisoformat(WINDOW_TS)
    stats = acceptance.collect_title_stats(tmp_path / "archived-title", cutoff, False)

    assert stats.missing_events is True
    assert stats.calls_finished == 0
    assert stats.calls_errored == 0
