#!/usr/bin/env python3
"""Part I acceptance command (CARD-T18 / S1): M-A and I-A in one run.

Read-only. PRD §1.4 splits "Part I is done" into two independent states and
both must hold:

* **M-A** (mechanism accepted) — the registry self-check, the paid-tool
  ledger wiring, the ``review_required`` scan and the existence of the
  mechanism's contract tests. M-A means *the mechanism is in place*. It never
  means a production metric is met, and it is never reported as "Part I done".
* **I-A** (metrics accepted) — the four PRD §1.4 metrics, all four taken
  from **one** baseline report, over **one** population (production) and
  **one** window (events after the mechanism go-live).

The metric numbers are never re-derived here. Every formula belongs to
``scripts/throughput_baseline.py`` and ``lib/throughput_metrics.py``; this
command only selects the population, applies the PRD §1.4 window and reports.
A second implementation of a metric would drift from the baseline and break
the PRD rule "the four metrics come from one baseline report".

Usage:
    python scripts/part1_acceptance.py --projects-dir projects
    python scripts/part1_acceptance.py --projects-dir projects \\
        --baseline-json baseline.json --out part1.md --json-out part1.json

Exit codes:
    0  I-A passed (all four metrics met their target, evidence is sufficient)
    1  I-A failed (a metric missed its target, or the mechanism is missing)
    2  no report could be produced (bad arguments / unreadable input)
    3  evidence insufficient (PRD §1.4): production sample < 5 titles, the
       accepted ledger is missing or incomplete, the data window is empty, or
       a metric has no denominator inside the window

Exit code 3 never falls back to the legacy event window and never reports a
pass: the gaps are listed with what is missing, how much is missing and how
to close them.

Read-only guarantee: nothing under ``projects/`` is created, modified or
deleted, no checkpoint is written, ``om accept --backfill`` is never called
and the accepted ledger is only read. (Reading the ledger takes the shared
file lock in ``lib.acceptance_ledger``, which briefly creates and removes
``projects/_acceptance/ledger.lock`` — that is the pre-existing behaviour of
the shared reader, not a write by this command.)
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-11
from lib import throughput_metrics as metrics  # noqa: E402
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-11
from lib.acceptance_ledger import PROBE_PATTERNS, LedgerCorruptError  # noqa: E402

# --- PRD §1.4 constants (read-only; changing them is a PRD decision) ------

#: PRD §1.4 口径纪律 3: the mechanism go-live. Only events at or after this
#: moment count towards the verdict; earlier data is baseline context only.
# risk:time-bypass reason:"验收窗口按 PRD §1.4 钉死在机制上线时点，窗口是验收口径的一部分，改动须先改 PRD" owner:@kevinwanghd reviewed:2026-12-11
MECHANISM_GO_LIVE = "2026-12-10T00:00:00+00:00"

#: PRD §1.4 证据要求: at least 5 production accepted titles after go-live.
MIN_PRODUCTION_TITLES = 5

#: PRD §1.4 table: I-3 failure rate target (the baseline has no constant).
TARGET_FAILURE_RATE = 0.10

#: PRD §1.4 table: I-4 real-call cost coverage target.
TARGET_COST_COVERAGE = 0.99

#: ``cost_source`` values that mean "the call did not report its cost". A
#: missing field is the baseline's "unrecorded" and counts as unreported too.
UNREPORTED_COST_SOURCES = frozenset({"unreported", "unrecorded"})

#: Contract tests whose existence is part of the M-A mechanism check
#: (one per mechanism card of PRD §1.4's M-A table).
MECHANISM_CONTRACT_TESTS = (
    "tests/contracts/test_billing_models.py",
    "tests/contracts/test_generation_ledger_wiring.py",
    "tests/contracts/test_reviewer_blocking.py",
    "tests/contracts/test_review_migration.py",
    "tests/contracts/test_acceptance_ledger.py",
    "tests/contracts/test_cost_reporting.py",
    "tests/contracts/test_cost_coverage_audit.py",
    "tests/contracts/test_quota_wrapper.py",
    "tests/contracts/test_state_file_concurrency.py",
    "tests/contracts/test_factory_wake_events.py",
    "tests/contracts/test_factory_wake_consumer.py",
    "tests/contracts/test_provider_sessions.py",
    "tests/contracts/test_retry_safety_wiring.py",
    "tests/contracts/test_provider_health.py",
    "tests/contracts/test_selection_wiring.py",
    "tests/contracts/test_checkpoint_approval_ref.py",
    "tests/contracts/test_batch_approval.py",
    "tests/contracts/test_brief_queue.py",
    "tests/contracts/test_sampling.py",
    "tests/contracts/test_retention.py",
)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def load_script_module(name: str, path: Path) -> Any:
    """Import a repo script by path (scripts/ is not an importable package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def is_depth_zero(event: dict[str, Any]) -> bool:
    """Top-level call; nested provider calls under a selector are depth >= 1."""
    return event.get("depth") in (None, 0)


def cost_source_reported(event: dict[str, Any]) -> bool:
    """True when the call reported where its cost came from.

    PRD §1.4 口径纪律 2: the I-4 numerator is the calls whose
    ``cost_source`` is not ``unreported``. A missing field is the baseline's
    ``unrecorded`` and means the same thing, so it does not count either.
    """
    raw = event.get("cost_source")
    if not isinstance(raw, str):
        return False
    value = raw.strip().lower()
    if not value:
        return False
    return value not in UNREPORTED_COST_SOURCES


def pct(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{round(value * 100, 2)}%"


def num(value: Optional[float], digits: int = 2) -> str:
    return "n/a" if value is None else f"{round(value, digits)}"


# --------------------------------------------------------------------------
# title window (PRD §1.4 口径纪律 3)
# --------------------------------------------------------------------------

@dataclass
class TitleStats:
    """What one title contributes inside the acceptance window."""

    project_id: str
    pipeline_type: str
    is_probe: bool
    in_window_events: int = 0
    pre_window_events: int = 0
    undated_events: int = 0
    calls_finished: int = 0
    calls_errored: int = 0
    calls_failed: int = 0
    asset_calls: int = 0
    cost_reported_calls: int = 0
    cost_usd_calls: int = 0
    first_event: Optional[str] = None
    last_event: Optional[str] = None
    missing_events: bool = False


def collect_title_stats(project_dir: Path, cutoff: datetime, is_probe: bool) -> TitleStats:
    """Count one title's depth-0 calls inside the window.

    The window is applied to the *event* timestamp (PRD §1.4 口径纪律 3):
    events before the go-live are baseline context, events without a
    parseable timestamp cannot be placed in the window and are excluded.
    The asset-call definition is ``lib.throughput_metrics.count_asset_calls``
    — the same one the baseline uses, so the waste caliber cannot drift.
    """
    events_path = project_dir / "events.jsonl"
    stats = TitleStats(
        project_id=project_dir.name,
        pipeline_type="unknown",
        is_probe=is_probe,
    )
    if not events_path.is_file():
        # The baseline report can name a project whose directory is gone (or
        # was archived). That is a data-quality fact, not a crash: report the
        # title with zero calls and let the evidence gaps explain it.
        stats.missing_events = True
        return stats
    events = metrics.read_jsonl(events_path)
    finishes: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    first_ts: Optional[datetime] = None
    last_ts: Optional[datetime] = None
    for event in events:
        stamp = metrics.parse_ts(event.get("ts"))
        if stamp is not None:
            first_ts = stamp if first_ts is None or stamp < first_ts else first_ts
            last_ts = stamp if last_ts is None or stamp > last_ts else last_ts
        if stamp is None:
            stats.undated_events += 1
            continue
        if stamp < cutoff:
            stats.pre_window_events += 1
            continue
        stats.in_window_events += 1
        kind = event.get("event")
        if kind == "finish" and is_depth_zero(event):
            finishes.append(event)
        elif kind == "error" and is_depth_zero(event):
            errors.append(event)
    stats.calls_finished = len(finishes)
    stats.calls_errored = len(errors)
    stats.calls_failed = sum(
        1 for event in finishes
        if event.get("success") is False or event.get("failure_kind")
    )
    stats.asset_calls = metrics.count_asset_calls(finishes)
    stats.cost_reported_calls = sum(1 for event in finishes if cost_source_reported(event))
    stats.cost_usd_calls = sum(
        1 for event in finishes if float(event.get("cost_usd") or 0.0) > 0
    )
    stats.first_event = first_ts.isoformat() if first_ts else None
    stats.last_event = last_ts.isoformat() if last_ts else None
    return stats


# --------------------------------------------------------------------------
# checkpoint transitions inside the window (I-2)
# --------------------------------------------------------------------------

def checkpoint_versions(project_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Checkpoint versions per stage, oldest first, with their timestamps.

    Mirrors ``lib.throughput_metrics._stage_versions`` (history first, then
    the current file, sorted by timestamp and file name) and keeps the
    timestamp so the PRD window can be applied to the transitions. The
    classification is not re-implemented: ``classify_transition`` decides
    protocol / failure / rewrite.
    """
    sources: list[Path] = []
    history_dir = project_dir / "history"
    if history_dir.is_dir():
        sources.extend(sorted(history_dir.glob("checkpoint_*.json")))
    sources.extend(sorted(project_dir.glob("checkpoint_*.json")))

    versions: dict[str, list[dict[str, Any]]] = {}
    for path in sources:
        data = metrics.read_json(path)
        if not isinstance(data, dict):
            continue
        stage = str(data.get("stage") or "")
        status = str(data.get("status") or "")
        if not stage or not status:
            continue
        stamp = metrics.parse_ts(data.get("timestamp"))
        if stamp is None:
            try:
                stamp = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:  # pragma: no cover - unreadable file
                stamp = None
        versions.setdefault(stage, []).append({
            "status": status,
            "timestamp": stamp,
            "key": stamp.timestamp() if stamp is not None else 0.0,
            "name": path.name,
        })
    for rows in versions.values():
        rows.sort(key=lambda row: (row["key"], row["name"]))
    return versions


def windowed_transitions(
    project_dir: Path,
    cutoff: Optional[datetime],
) -> list[dict[str, Any]]:
    """Checkpoint transitions of one title, optionally clipped to the window.

    A transition is attributed to the moment the *new* checkpoint version was
    written, so a transition is inside the window when its target version is
    dated at or after the go-live.
    """
    transitions: list[dict[str, Any]] = []
    for stage, rows in checkpoint_versions(project_dir).items():
        for index in range(1, len(rows)):
            source, target = rows[index - 1], rows[index]
            if cutoff is not None:
                stamp = target["timestamp"]
                if stamp is None or stamp < cutoff:
                    continue
            transitions.append({
                "stage": stage,
                "from": source["status"],
                "to": target["status"],
                "kind": metrics.classify_transition(source["status"], target["status"]),
            })
    return transitions


def transition_counts(transitions: list[dict[str, Any]]) -> dict[str, Any]:
    """protocol / failure / rewrite split and the rewrite rate.

    Same taxonomy and same rate as ``lib.throughput_metrics``'s
    ``checkpoint_transitions`` (rewrite / total transitions).
    """
    counts = {
        metrics.TRANSITION_KIND_PROTOCOL: 0,
        metrics.TRANSITION_KIND_FAILURE: 0,
        metrics.TRANSITION_KIND_REWRITE: 0,
    }
    for transition in transitions:
        kind = str(transition.get("kind"))
        counts[kind] = counts.get(kind, 0) + 1
    total = sum(counts.values())
    rewrite_rate = round(counts[metrics.TRANSITION_KIND_REWRITE] / total, 4) if total else None
    return {
        "counts": counts,
        "total": total,
        "rewrite_rate": rewrite_rate,
        "target_rewrite_rate": metrics.TARGET_REWRITE_RATE,
        "meets_target": (
            rewrite_rate is not None and rewrite_rate <= metrics.TARGET_REWRITE_RATE
        ),
    }


# --------------------------------------------------------------------------
# baseline report (the single source of the metric numbers)
# --------------------------------------------------------------------------

def build_baseline_report(projects_dir: Path) -> dict[str, Any]:
    """Run the baseline script in-process and return its report.

    The baseline owns every metric formula; this command never re-derives
    one. ``build_report`` is the same public entry point the baseline CLI
    uses.
    """
    baseline = load_script_module("throughput_baseline", ROOT / "scripts" / "throughput_baseline.py")
    return baseline.build_report(projects_dir, 30.0, tuple(PROBE_PATTERNS))


def load_baseline_report(projects_dir: Path, baseline_json: Optional[Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return ``(report, provenance)`` — a given JSON file or a fresh run."""
    if baseline_json is not None:
        path = Path(baseline_json)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read baseline JSON {path}: {exc}") from exc
        if not isinstance(data, dict) or "projects" not in data:
            raise ValueError(f"{path} is not a throughput baseline report")
        return data, {"source": "file", "path": str(path)}
    report = build_baseline_report(projects_dir)
    return report, {"source": "generated", "path": str(ROOT / "scripts" / "throughput_baseline.py")}


def find_cap_fields(report: dict[str, Any]) -> dict[str, Any]:
    """Carry the cap formula fields out of the baseline report (read-only).

    CARD-T20 owns the ``C×u×24/A`` formula and the ``capped`` flag. This
    command only reports what the baseline produced: it never computes the
    formula itself and never changes a target. The whole block travels
    through untouched (``block``) so a renamed field cannot silently vanish
    from the report.
    """
    holder = report.get("cap")
    if not isinstance(holder, dict) or "capped" not in holder:
        holder = _find_dict_with_key(report, "capped")
    if holder is None:
        return {
            "present": False,
            "note": "基线报告未包含封顶字段（CARD-T20 未合入本分支）；本命令只读带出，不自行计算。",
        }
    throughput = report.get("throughput") or {}
    accepted_per_day = throughput.get("accepted_per_day")
    out: dict[str, Any] = {
        "present": True,
        "source": "基线报告（只读带出）",
        "block": holder,
        "formula": holder.get("formula"),
        "target_per_day": holder.get("target_per_day"),
        "C": holder.get("C"),
        "C_source": holder.get("C_source"),
        "C_note": holder.get("C_note"),
        "u": holder.get("u"),
        "u_source": holder.get("u_source"),
        "u_note": holder.get("u_note"),
        "u_measured_accepted_population": holder.get("u_measured_accepted_population"),
        "u_measured_accepted_population_note": holder.get("u_measured_accepted_population_note"),
        "u_measured_union": holder.get("u_measured_union"),
        "u_measured_union_note": holder.get("u_measured_union_note"),
        "u_population_note": holder.get("u_population_note"),
        "u_population_rule": holder.get("u_population_rule"),
        "A": holder.get("A"),
        "A_caliber": holder.get("A_caliber"),
        "A_source": holder.get("A_source"),
        "T": holder.get("T"),
        "T_unit": holder.get("T_unit"),
        "capped": holder.get("capped"),
        "window": holder.get("window"),
        "capacity_constraints": holder.get("capacity_constraints"),
        "capacity_constraints_unavailable": holder.get("capacity_constraints_unavailable"),
        "suggested_target": holder.get("suggested_target"),
        "suggested_target_reason": holder.get("suggested_target_reason"),
        "note": holder.get("note"),
        "self_consistency": {
            "cap_T": holder.get("T"),
            "accepted_per_day": accepted_per_day,
            "note": (
                "同人口自洽：cap.T 与基线自身的 accepted_per_day 取自同一人口与同一窗口"
                "（u 与 A 同人口，u_source="
                f"{holder.get('u_source')}）；本命令只读带出这两个数，不重算封顶算式"
            ),
        },
    }
    if out.get("capped") is True:
        out["verdict"] = (
            f"需重新封顶：T = {out.get('T')} accepted/天 < {out.get('target_per_day')} accepted/天，"
            f"基线建议目标 {out.get('suggested_target')} accepted/天。目标变更须用户拍板"
            "（PRD §3.5 / CARD-T20），本命令不修改目标，也不自动采纳建议值。"
        )
    elif out.get("capped") is False:
        out["verdict"] = (
            f"封顶未触发：T = {out.get('T')} accepted/天 >= {out.get('target_per_day')} accepted/天。"
        )
    else:
        out["verdict"] = "封顶判定不可用（窗口内没有可测数据，capped 未知）。"
    return out


def tool_hours_calibers(report: dict[str, Any]) -> dict[str, Any]:
    """The two tool-hours calibers (PRD §6.1), read-only from the baseline.

    ``throughput.tool_ok_hours_per_accepted`` was removed upstream because the
    old name pointed at the accepted-only caliber (reference only) while the
    PRD §6.1 acceptance caliber is the full one. The caliber is read from the
    block's own ``acceptance_caliber`` field, so the value follows the name.
    """
    block = report.get("tool_hours_calibers")
    if not isinstance(block, dict) or not block:
        return {
            "present": False,
            "note": "基线报告未包含 tool_hours_calibers（工具工时两口径）；本命令不自行计算。",
        }
    caliber = str(block.get("acceptance_caliber") or "")
    return {
        "present": True,
        "acceptance_caliber": caliber or None,
        "acceptance_value": block.get(f"tool_ok_hours_per_accepted_{caliber}") if caliber else None,
        "tool_ok_hours_per_accepted_full": block.get("tool_ok_hours_per_accepted_full"),
        "tool_ok_hours_per_accepted_accepted_only": block.get("tool_ok_hours_per_accepted_accepted_only"),
        "definition_full": block.get("definition_full"),
        "definition_accepted_only": block.get("definition_accepted_only"),
        "note": block.get("note"),
        "caveat": block.get("caveat"),
        "block": block,
    }


def pipeline_split(report: dict[str, Any]) -> dict[str, Any]:
    """The per-pipeline buckets (PRD §9.6-3), read-only from the baseline.

    The buckets report accepted and production side by side. The I-A
    population is the production one; the split is a per-pipeline view of the
    same baseline report, never a second verdict.
    """
    block = report.get("pipeline_split")
    if not isinstance(block, dict) or not block:
        return {
            "present": False,
            "note": "基线报告未包含 pipeline_split（分流水线）；本命令不自行拆分。",
        }
    return {
        "present": True,
        "definition": block.get("definition"),
        "buckets": block.get("buckets") or [],
        "totals": block.get("totals") or {},
        "totals_note": block.get("totals_note"),
        "population_note": block.get("population_note"),
        "block": block,
    }


def _find_dict_with_key(node: Any, key: str) -> Optional[dict[str, Any]]:
    """Depth-first search for the first dict that carries ``key``."""
    if isinstance(node, dict):
        if key in node:
            return node
        for value in node.values():
            found = _find_dict_with_key(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_dict_with_key(value, key)
            if found is not None:
                return found
    return None


# --------------------------------------------------------------------------
# M-A: the mechanism check
# --------------------------------------------------------------------------

_MECHANISM_CACHE: Optional[dict[str, Any]] = None


def mechanism_check(projects_dir: Path) -> dict[str, Any]:
    """M-A: is the mechanism in place?

    Three signals, all read-only:
      * the registry self-check (``billing_model`` None/unknown = 0 and every
        paid tool wired to the submission ledger);
      * the ``review_required`` violation scan over ``projects/``;
      * the existence of the mechanism's contract tests.
    """
    global _MECHANISM_CACHE
    if _MECHANISM_CACHE is not None:
        return _MECHANISM_CACHE

    registry_result = registry_self_check()
    review_result = review_required_scan(projects_dir)
    tests_result = contract_test_presence()

    checks = [
        {"id": "registry_billing_model", "ok": registry_result["billing_ok"],
         "detail": f"{registry_result['tools_total']} 个工具，billing_model None/unknown = "
                   f"{registry_result['billing_model_unknown']}"},
        {"id": "paid_tool_ledger_wiring", "ok": registry_result["wiring_ok"],
         "detail": f"付费工具账本接线 {registry_result['paid_wired']}/{registry_result['paid_total']}"},
        {"id": "review_required_violations", "ok": review_result["ok"],
         "detail": f"review_required 违规 = {review_result['violations']}"},
        {"id": "contract_tests_present", "ok": tests_result["ok"],
         "detail": f"机制契约测试 {tests_result['present']}/{tests_result['total']} 存在"},
    ]
    passed = all(check["ok"] for check in checks)
    _MECHANISM_CACHE = {
        "status": "pass" if passed else "fail",
        "checks": checks,
        "registry": registry_result,
        "review_required": review_result,
        "contract_tests": tests_result,
        "note": "M-A = 机制在位；M-A 不代表任何生产指标达标（PRD §1.4）。",
    }
    return _MECHANISM_CACHE


def registry_self_check() -> dict[str, Any]:
    """Registry self-check: billing models declared, paid tools wired."""
    try:
        from tools.billing_models import VALID_BILLING_MODELS
        from tools.tool_registry import registry

        registry.discover()
        tools = list(registry._tools.values())
        unknown = [
            tool.name for tool in tools
            if getattr(tool, "billing_model", None) not in VALID_BILLING_MODELS
        ]
        paid = [
            tool for tool in tools
            if getattr(tool, "billing_model", None) in ("metered", "membership")
        ]
        wired = [
            tool for tool in paid
            if getattr(tool, "submission_state_supported", False)
        ]
        return {
            "ok": not unknown and len(wired) == len(paid),
            "billing_ok": not unknown,
            "wiring_ok": len(wired) == len(paid),
            "tools_total": len(tools),
            "billing_model_unknown": len(unknown),
            "billing_model_unknown_tools": unknown,
            "paid_total": len(paid),
            "paid_wired": len(wired),
            "paid_unwired": sorted(tool.name for tool in paid if tool not in wired),
            "error": None,
        }
    except Exception as exc:  # registry failures are a mechanism failure
        return {
            "ok": False,
            "billing_ok": False,
            "wiring_ok": False,
            "tools_total": 0,
            "billing_model_unknown": 0,
            "billing_model_unknown_tools": [],
            "paid_total": 0,
            "paid_wired": 0,
            "paid_unwired": [],
            "error": str(exc),
        }


def review_required_scan(projects_dir: Path) -> dict[str, Any]:
    """``review_required`` violations over ``projects/`` (read-only scan)."""
    try:
        module = load_script_module(
            "check_review_required", ROOT / "scripts" / "check_review_required.py"
        )
        report = module.scan(projects_dir)
        return {
            "ok": int(report.get("count") or 0) == 0 and not report.get("errors"),
            "violations": int(report.get("count") or 0),
            "violation_rows": report.get("violations") or [],
            "errors": report.get("errors") or [],
        }
    except Exception as exc:
        return {
            "ok": False,
            "violations": 0,
            "violation_rows": [],
            "errors": [{"error": str(exc)}],
        }


def declaration_caliber() -> dict[str, Any]:
    """The tool-declaration caliber — reference only, never a verdict.

    PRD §1.4 口径纪律 2: "工具声明口径（89/89 = 100%）不得替代" I-4. This
    number is shown so the two calibers can be told apart, not so the
    declaration caliber can stand in for the call caliber.
    """
    try:
        from tools.cost_coverage_audit import audit
        from tools.tool_registry import registry

        registry.discover()
        report = audit(registry=registry)
        return {
            "numerator": report.numerator,
            "denominator": report.denominator,
            "ratio": round(report.ratio, 4),
            "error": None,
        }
    except Exception as exc:  # pragma: no cover - audit is advisory here
        return {"numerator": None, "denominator": None, "ratio": None, "error": str(exc)}


def contract_test_presence() -> dict[str, Any]:
    """Do the mechanism's contract tests exist?"""
    missing = [name for name in MECHANISM_CONTRACT_TESTS if not (ROOT / name).is_file()]
    return {
        "ok": not missing,
        "total": len(MECHANISM_CONTRACT_TESTS),
        "present": len(MECHANISM_CONTRACT_TESTS) - len(missing),
        "missing": missing,
    }


# --------------------------------------------------------------------------
# the acceptance computation
# --------------------------------------------------------------------------

def count_window_events(projects_dir: Path, cutoff: datetime) -> int:
    """Every event inside the window, across every project (not only accepted).

    Used for the "数据窗口为空" evidence gap: the window is empty when the
    mechanism go-live produced no events at all, whatever the ledger says.
    """
    total = 0
    for project_dir in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        if project_dir.name.startswith("_"):
            continue
        for event in metrics.read_jsonl(project_dir / "events.jsonl"):
            stamp = metrics.parse_ts(event.get("ts"))
            if stamp is not None and stamp >= cutoff:
                total += 1
    return total


def gap(kind: str, what: str, missing: str, how: str, **extra: Any) -> dict[str, Any]:
    """One evidence gap: what is missing, how much, how to close it."""
    row = {"kind": kind, "what": what, "missing": missing, "how_to_fill": how}
    row.update(extra)
    return row


def compute_acceptance(
    projects_dir: Path,
    report: dict[str, Any],
    provenance: dict[str, Any],
) -> dict[str, Any]:
    """Compute M-A, I-A, the four metrics and the evidence gaps."""
    cutoff = metrics.parse_ts(MECHANISM_GO_LIVE)
    assert cutoff is not None  # constant is a valid timestamp

    rows = report.get("projects") or []
    ledger = report.get("acceptance_ledger") or {}

    # The baseline report and the projects directory must describe the same
    # data: the population comes from the report, the windowed events are
    # read from disk. A report from another directory is flagged, never
    # silently mixed.
    ledger_path = str(ledger.get("path") or "")
    projects_dir_match = True
    if ledger_path:
        try:
            projects_dir_match = (
                Path(ledger_path).resolve().parent.parent == projects_dir.resolve()
            )
        except OSError:  # pragma: no cover - unresolvable path
            projects_dir_match = False

    # --- population (PRD §1.4 口径纪律 1: one population, production) -----
    title_rows = [row for row in rows if row.get("accepted") and row.get("has_events")]
    stats: list[TitleStats] = []
    for row in title_rows:
        is_probe = row.get("probe_frozen_pattern") is not None
        stat = collect_title_stats(projects_dir / str(row["project_id"]), cutoff, is_probe)
        stat.pipeline_type = str(row.get("pipeline_type") or "unknown")
        stats.append(stat)

    production_stats: list[TitleStats] = []
    probe_stats: list[TitleStats] = []
    for row, stat in zip(title_rows, stats):
        if row.get("production"):
            production_stats.append(stat)
        else:
            probe_stats.append(stat)

    in_window = [stat for stat in production_stats if stat.in_window_events > 0]
    pre_window = [stat for stat in production_stats if stat.in_window_events == 0]

    # --- I-1: orchestration waste calls per production title -------------
    titles = [
        metrics.TitleWindow(
            project_id=stat.project_id,
            spans=(),
            calls_finished=stat.calls_finished,
            asset_calls=stat.asset_calls,
            series_root=stat.project_id,
            series_size=1,
            is_probe=False,
        )
        for stat in in_window
    ]
    calls_title = metrics.calls_per_title(
        titles,
        accepted_count=len(in_window),
        all_projects_calls=sum(stat.calls_finished for stat in in_window),
    )
    waste = calls_title["waste_calls"]
    i1_value = waste["production"]["waste_per_accepted"]
    i1_met = waste["production_meets_target"] if i1_value is not None else None

    # --- I-2: non-protocol rewrite rate ---------------------------------
    transitions: list[dict[str, Any]] = []
    for stat in in_window:
        transitions.extend(windowed_transitions(projects_dir / stat.project_id, cutoff))
    rewrite = transition_counts(transitions)
    i2_value = rewrite["rewrite_rate"]
    i2_met = rewrite["meets_target"] if i2_value is not None else None

    # --- I-3: depth-0 failure rate ---------------------------------------
    calls_finished = sum(stat.calls_finished for stat in in_window)
    calls_errored = sum(stat.calls_errored for stat in in_window)
    calls_failed = sum(stat.calls_failed for stat in in_window)
    failures = calls_failed + calls_errored
    denominator = calls_finished + calls_errored
    i3_value = round(failures / denominator, 4) if denominator else None
    i3_met = None if i3_value is None else (i3_value <= TARGET_FAILURE_RATE)

    # --- I-4: real-call cost coverage -------------------------------------
    cost_numerator = sum(stat.cost_reported_calls for stat in in_window)
    cost_denominator = calls_finished
    i4_value = round(cost_numerator / cost_denominator, 4) if cost_denominator else None
    i4_met = None if i4_value is None else (i4_value >= TARGET_COST_COVERAGE)
    # The declaration caliber (tools declare a cost source: 89/89) is a
    # different number and never substitutes for I-4 (PRD §1.4 口径纪律 2).
    cost_usd_numerator = sum(stat.cost_usd_calls for stat in in_window)

    population_label = (
        f"production titles in window (accepted ∧ ∉ probes-v1, "
        f"events after {MECHANISM_GO_LIVE})"
    )

    metrics_rows = [
        {
            "id": "I-1",
            "name": "每部编排浪费调用（production 口径）",
            "target": metrics.TARGET_WASTE_CALLS_PER_ACCEPTED,
            "comparator": "<=",
            "actual": i1_value,
            "unit": "calls/title",
            "met": i1_met,
            "numerator": waste["production"]["waste"],
            "denominator": waste["production"]["titles"],
            "population": population_label,
            "source": (
                "基线报告 projects 行的 production 桶 + 窗口内 depth-0 finished 调用"
                "（asset_calls 口径：lib.throughput_metrics.count_asset_calls；"
                "waste 口径：lib.throughput_metrics.calls_per_title）"
            ),
            "card": "T14",
        },
        {
            "id": "I-2",
            "name": "非协议性重写率",
            "target": metrics.TARGET_REWRITE_RATE,
            "comparator": "<=",
            "actual": i2_value,
            "unit": "rate",
            "met": i2_met,
            "numerator": rewrite["counts"][metrics.TRANSITION_KIND_REWRITE],
            "denominator": rewrite["total"],
            "population": population_label,
            "source": (
                "窗口内 checkpoint 状态转换（分类：lib.throughput_metrics.classify_transition；"
                "转换时点 = 新 checkpoint 版本的时间戳）"
            ),
            "card": "T13",
        },
        {
            "id": "I-3",
            "name": "失败率（depth 0）",
            "target": TARGET_FAILURE_RATE,
            "comparator": "<=",
            "actual": i3_value,
            "unit": "rate",
            "met": i3_met,
            "numerator": failures,
            "denominator": denominator,
            "population": population_label,
            "source": (
                "窗口内 depth-0 事件（失败 = success=false 或带 failure_kind 的 finish + error 事件；"
                "分母 = depth-0 finished + errored）"
            ),
            "card": "T12",
        },
        {
            "id": "I-4",
            "name": "真实调用成本覆盖率（调用口径）",
            "target": TARGET_COST_COVERAGE,
            "comparator": ">=",
            "actual": i4_value,
            "unit": "rate",
            "met": i4_met,
            "numerator": cost_numerator,
            "denominator": cost_denominator,
            "population": population_label,
            "source": (
                "窗口内 depth-0 finished 调用；分子 = cost_source 非 unreported/unrecorded 的调用，"
                "分母 = depth-0 finished 调用数（工具声明口径 89/89 不替代本项）"
            ),
            "card": "T05 / T05b",
        },
    ]

    # --- evidence gate (PRD §1.4 口径纪律 4) ------------------------------
    gaps: list[dict[str, Any]] = []
    if not ledger.get("present"):
        gaps.append(gap(
            "ledger_missing",
            "accepted 账本缺失",
            f"{ledger.get('path')} 不存在（accepted 无法追溯到冻结历史）",
            "用 `om accept <project>` 逐个冻结 accepted；禁止 `om accept --backfill` 回填历史",
        ))
    elif not ledger.get("ledger_complete"):
        missing = ledger.get("missing_in_ledger") or []
        unknown = ledger.get("unknown_finality") or []
        gaps.append(gap(
            "ledger_incomplete",
            "accepted 账本不完备",
            f"{len(missing)} 部 terminal 非 probe 项目满足 accepted-v1 但不在账本"
            f"（{', '.join(missing[:10]) or 'n/a'}）；{len(unknown)} 部 finality 未知",
            "对上面列出的项目执行 `om accept`，账本完备后重跑本命令",
            missing_in_ledger=missing,
            unknown_finality=unknown,
        ))

    if len(in_window) < MIN_PRODUCTION_TITLES:
        gaps.append(gap(
            "production_sample",
            f"production 样本 < {MIN_PRODUCTION_TITLES} 部",
            f"窗口内只有 {len(in_window)} 部 production accepted（还差 "
            f"{MIN_PRODUCTION_TITLES - len(in_window)} 部）",
            f"机制上线（{MECHANISM_GO_LIVE}）后跑 >= {MIN_PRODUCTION_TITLES} 部 production "
            "accepted（每部用 `om accept` 冻结），再重跑本命令",
        ))

    window_events = count_window_events(projects_dir, cutoff)
    if window_events == 0:
        gaps.append(gap(
            "window_empty",
            "数据窗口为空",
            f"{MECHANISM_GO_LIVE} 之后没有任何事件",
            "机制上线后跑真实 production 运行；历史事件只作基线对照，不计入达标判定",
        ))

    for row in metrics_rows:
        # An unmeasurable metric is only a separate gap when the population
        # itself is there — an empty population is already reported as a
        # sample / window gap and would otherwise be listed twice.
        if row["actual"] is None and in_window:
            gaps.append(gap(
                "metric_unmeasurable",
                f"{row['id']} 在窗口内无法判定",
                f"分母为 0（{row['name']}）",
                "补齐窗口内的真实运行数据后重跑；分母为 0 的指标不判达标，也不判不达标",
                metric=row["id"],
            ))

    evidence_sufficient = not gaps

    # --- M-A --------------------------------------------------------------
    mechanism = mechanism_check(projects_dir)

    # --- verdict ----------------------------------------------------------
    if not evidence_sufficient:
        i_a_status = "insufficient_evidence"
        exit_code = 3
    elif mechanism["status"] != "pass":
        i_a_status = "fail"
        exit_code = 1
    elif all(row["met"] for row in metrics_rows):
        i_a_status = "pass"
        exit_code = 0
    else:
        i_a_status = "fail"
        exit_code = 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tool": "scripts/part1_acceptance.py",
        "card": "CARD-T18 / S1",
        "projects_dir": str(projects_dir),
        "baseline": {
            **provenance,
            "projects_dir_match": projects_dir_match,
            "counts": report.get("counts") or {},
            "window": report.get("window") or {},
        },
        "window": {
            "start": MECHANISM_GO_LIVE,
            "rule": "只统计机制上线之后的事件（PRD §1.4 口径纪律 3）；历史数据仅作基线对照展示",
            "applies_to": "depth-0 事件（I-1 / I-3 / I-4）与 checkpoint 状态转换（I-2）",
        },
        "status": {
            "m_a": mechanism["status"],
            "i_a": i_a_status,
            "exit_code": exit_code,
            "m_a_meaning": "机制在位，不代表指标达标",
            "i_a_meaning": {
                "pass": "4 项指标全部达标且证据充分",
                "fail": "证据充分但指标未达标（或机制缺失）",
                "insufficient_evidence": "证据不足，按 PRD §1.4 判未通过",
            }[i_a_status],
        },
        "population": {
            "name": population_label,
            "accepted_titles": len(title_rows),
            "production_titles": len(production_stats),
            "production_titles_in_window": len(in_window),
            "production_titles_pre_window": len(pre_window),
            "probe_titles": len(probe_stats),
            "pre_window_project_ids": [stat.project_id for stat in pre_window],
            "window_events": window_events,
            "production_window_events": sum(stat.in_window_events for stat in in_window),
        },
        "metrics": metrics_rows,
        "disciplines": [
            {
                "id": 1,
                "rule": "4 项指标取自同一份基线报告的同一人口（production）",
                "implementation": (
                    f"同一份基线报告（{provenance.get('source')}）+ 同一人口：{population_label}"
                ),
            },
            {
                "id": 2,
                "rule": "I-4 的分母 = depth-0 finished 调用数，分子 = cost_source != unreported 的调用数；"
                        "工具声明口径不得替代",
                "implementation": (
                    f"分子 = cost_source 非 unreported/unrecorded 的 depth-0 finished 调用"
                    f"（{cost_numerator}），分母 = depth-0 finished 调用数（{cost_denominator}）；"
                    "声明口径单列在 cost_calibers.declaration_caliber，不参与判定"
                ),
            },
            {
                "id": 3,
                "rule": "数据窗口只取 2026-12-10 之后的事件；历史数据只作基线对照",
                "implementation": (
                    f"按事件时间戳过滤（ts >= {MECHANISM_GO_LIVE}）；checkpoint 状态转换按新版本"
                    "时间戳过滤（分类复用 lib.throughput_metrics.classify_transition，"
                    "无窗口时与 metrics.checkpoint_transitions 逐条一致，由漂移守卫测试锁定）；"
                    "历史全窗口数字单列在 reference，不计入判定"
                ),
            },
            {
                "id": 4,
                "rule": "证据不足判未通过，不得以「机制已实现」放行",
                "implementation": "证据不足时退出码 3，缺口列在 evidence.gaps；不回退 legacy 事件窗口径",
            },
            {
                "id": 5,
                "rule": "不得通过降低分辨率 / 时长 / 镜头数换达标",
                "implementation": "本命令不输出任何降目标建议，也不修改目标值",
            },
        ],
        "evidence": {
            "sufficient": evidence_sufficient,
            "min_production_titles": MIN_PRODUCTION_TITLES,
            "gaps": gaps,
            "rule": "证据不足即判未通过（退出码 3），不得以「机制已实现」放行，也不得回退到 legacy 事件窗口径",
        },
        "mechanism": mechanism,
        "cap": find_cap_fields(report),
        "tool_hours_calibers": tool_hours_calibers(report),
        "pipeline_split": pipeline_split(report),
        "reference": reference_numbers(report),
        "cost_calibers": {
            "calls_caliber": {
                "definition": "PRD §1.4 口径纪律 2（验收口径）：分子 = cost_source 非 unreported 的调用，"
                              "分母 = depth-0 finished 调用数",
                "numerator": cost_numerator,
                "denominator": cost_denominator,
                "ratio": i4_value,
            },
            "cost_usd_caliber": {
                "definition": "参考口径（PRD §1.4 表里 54.23% 的历史算法）：cost_usd > 0 的调用 / depth-0 finished 调用数",
                "numerator": cost_usd_numerator,
                "denominator": cost_denominator,
                "ratio": round(cost_usd_numerator / cost_denominator, 4) if cost_denominator else None,
            },
            "declaration_caliber": {
                "definition": "工具声明口径（tools.cost_coverage_audit）：每个付费工具是否声明了成本来源，"
                              "**不得**替代 I-4",
                **declaration_caliber(),
            },
        },
        "determinism": {
            "random_seed": None,
            "note": "无随机成分；同一份输入两次运行产出相同的判定与数字（窗口与人口随报告给出）",
        },
    }


def reference_numbers(report: dict[str, Any]) -> dict[str, Any]:
    """The baseline's whole-window numbers — context only, never a verdict."""
    waste = ((report.get("calls_per_title") or {}).get("waste_calls") or {})
    transitions = report.get("checkpoint_transitions") or {}
    tools = report.get("tools") or {}
    cost = report.get("cost") or {}
    return {
        "note": "基线全窗口数字，仅作历史对照，不计入达标判定（PRD §1.4 口径纪律 3）",
        "waste_per_accepted_production": (waste.get("production") or {}).get("waste_per_accepted"),
        "waste_per_accepted_headline": waste.get("waste_per_accepted"),
        "rewrite_rate": transitions.get("rewrite_rate"),
        "failure_rate": tools.get("failure_rate"),
        "cost_coverage_cost_usd": cost.get("cost_coverage"),
        "window": report.get("window") or {},
        "accepted_window": (report.get("window") or {}).get("ledger_window"),
    }


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _verdict_word(status: str) -> str:
    return {
        "pass": "通过",
        "fail": "未通过",
        "insufficient_evidence": "未通过（证据不足）",
    }[status]


def render_markdown(result: dict[str, Any]) -> str:
    """The human-readable Part I acceptance report."""
    status = result["status"]
    population = result["population"]
    evidence = result["evidence"]
    mechanism = result["mechanism"]
    lines: list[str] = []

    lines += [
        "# Part I 验收报告（M-A / I-A）",
        "",
        f"**M-A 机制验收：{_verdict_word(status['m_a'])}** — {mechanism['note']}",
        f"**I-A 指标验收：{_verdict_word(status['i_a'])}** — {status['i_a_meaning']}"
        f"（退出码 {status['exit_code']}）",
        "",
        f"- 项目目录：`{result['projects_dir']}`",
        f"- 基线报告：{result['baseline']['source']}"
        f"（`{result['baseline']['path']}`）",
        f"- 数据窗口：{result['window']['start']} 之后 — {result['window']['rule']}",
        f"- 验收人口：{population['name']}；窗口内 {population['production_titles_in_window']} 部"
        f"（accepted 标题 {population['accepted_titles']}，probe {population['probe_titles']}）",
        "",
    ]
    if not result["baseline"].get("projects_dir_match", True):
        lines.append(
            "- ⚠️ 基线报告来自另一个 projects 目录，人口与窗口数据可能不是同一份；"
            "请用同一个 `--projects-dir` 重跑。"
        )
    lines += [
        "## 1. I-A 四项指标（PRD §1.4）",
        "",
        "| # | 指标 | 目标 | 实际 | 判定 | 取值来源 |",
        "|---|---|---|---|---|---|",
    ]
    for row in result["metrics"]:
        actual = "n/a" if row["actual"] is None else (
            pct(row["actual"]) if row["unit"] == "rate" else num(row["actual"])
        )
        target = pct(row["target"]) if row["unit"] == "rate" else num(row["target"])
        verdict = "达标" if row["met"] else ("未达标" if row["met"] is False else "无法判定")
        lines.append(
            f"| {row['id']} | {row['name']}（{row['card']}） | {row['comparator']} {target} | "
            f"{actual} | {verdict} | {row['source']} |"
        )
    lines += [
        "",
        "| # | 分子 | 分母 | 人口 |",
        "|---|---|---|---|",
    ]
    for row in result["metrics"]:
        lines.append(
            f"| {row['id']} | {row['numerator']} | {row['denominator']} | {row['population']} |"
        )

    lines += ["", "## 2. 证据缺口清单", ""]
    if evidence["gaps"]:
        lines += ["| 缺什么 | 缺多少 | 怎么补 |", "|---|---|---|"]
        for item in evidence["gaps"]:
            lines.append(f"| {item['what']} | {item['missing']} | {item['how_to_fill']} |")
    else:
        lines.append(f"无缺口：production 样本与账本均满足要求（>={evidence['min_production_titles']} 部）。")
    lines += ["", f"判定规则：{evidence['rule']}"]

    lines += ["", "## 3. M-A 机制验收（机制在位）", "", "| 检查 | 结果 | 说明 |", "|---|---|---|"]
    for check in mechanism["checks"]:
        lines.append(
            f"| {check['id']} | {'通过' if check['ok'] else '未通过'} | {check['detail']} |"
        )
    lines += [
        "",
        f"> {mechanism['note']}",
        "",
        "## 4. 成本覆盖率的两个口径（不得混用）",
        "",
        "| 口径 | 分子 | 分母 | 值 | 说明 |",
        "|---|---|---|---|---|",
    ]
    calibers = result["cost_calibers"]
    for key in ("calls_caliber", "cost_usd_caliber"):
        caliber = calibers[key]
        ratio = "n/a" if caliber["ratio"] is None else pct(caliber["ratio"])
        lines.append(
            f"| {key} | {caliber['numerator']} | {caliber['denominator']} | {ratio} | "
            f"{caliber['definition']} |"
        )
    declaration = calibers["declaration_caliber"]
    declaration_value = (
        "n/a" if declaration.get("ratio") is None
        else f"{declaration.get('numerator')}/{declaration.get('denominator')} = {pct(declaration.get('ratio'))}"
    )
    lines.append(
        f"| declaration_caliber | {declaration.get('numerator')} | {declaration.get('denominator')} | "
        f"{declaration_value} | {declaration['definition']} |"
    )

    lines += ["", "## 5. 封顶状态（只读带出，CARD-T20 / PRD §3.5）", ""]
    cap = result["cap"]
    if cap.get("present"):
        lines += [
            f"- **{cap.get('verdict')}**",
            "",
            "| 量 | 值 | 说明 |",
            "|---|---|---|",
            f"| C 并发会话数 | {cap.get('C')} | {cap.get('C_note') or ''} |",
            f"| u 单会话活跃比例 | {pct(cap.get('u'))} | u_source={cap.get('u_source')}；"
            f"{cap.get('u_note') or ''} |",
            f"| u（实测，与 A 同人口） | {pct(cap.get('u_measured_accepted_population'))} | "
            f"{cap.get('u_measured_accepted_population_note') or ''} |",
            f"| u（诊断）全活动并集利用率 | {pct(cap.get('u_measured_union'))} | "
            f"{cap.get('u_measured_union_note') or ''} |",
            f"| A 每部串行墙钟工时 | {num(cap.get('A'), 4)} h | {cap.get('A_caliber') or ''} |",
            f"| T = C × u × 24 / A | {cap.get('T')} {cap.get('T_unit') or ''} | "
            f"封顶算式（阈值 {cap.get('target_per_day')}） |",
            f"| capped = (T < 目标) | {cap.get('capped')} | 判定 |",
            f"| 建议目标 | {cap.get('suggested_target')} accepted/天 | "
            f"{cap.get('suggested_target_reason') or ''} |",
        ]
        constraints = cap.get("capacity_constraints") or {}
        unavailable = cap.get("capacity_constraints_unavailable") or {}
        if constraints or unavailable:
            lines.append(
                f"| 容量约束 | {json.dumps(constraints, ensure_ascii=False)} | 取最小值 |"
            )
            lines.append(
                f"| 不可用约束 | {json.dumps(unavailable, ensure_ascii=False)} | 原因 |"
            )
        consistency = cap.get("self_consistency") or {}
        lines += [
            "",
            f"- 同人口自洽：cap.T = {consistency.get('cap_T')} accepted/天 vs 基线 "
            f"accepted_per_day = {consistency.get('accepted_per_day')} accepted/天；"
            f"{consistency.get('note')}",
            f"- {cap.get('note') or ''}",
        ]
    else:
        lines.append(f"- {cap.get('note')}")

    lines += ["", "## 6. 基线对照（历史全窗口，仅参考，不计入判定）", ""]
    reference = result["reference"]
    lines += [
        f"- {reference['note']}",
        f"- 编排浪费调用（production 口径）：{reference['waste_per_accepted_production']}",
        f"- 非协议性重写率：{pct(reference['rewrite_rate'])}",
        f"- 失败率（depth 0）：{pct(reference['failure_rate'])}",
        f"- 成本覆盖率（cost_usd 口径）：{pct(reference['cost_coverage_cost_usd'])}",
        "",
        "### 6.1 工具工时两口径（PRD §6.1）",
        "",
    ]
    tool_cal = result.get("tool_hours_calibers") or {}
    if tool_cal.get("present"):
        lines += [
            "| 口径 | 值 | 说明 |",
            "|---|---|---|",
            f"| 验收口径（acceptance_caliber={tool_cal.get('acceptance_caliber')}） | "
            f"{tool_cal.get('acceptance_value')} h | {tool_cal.get('definition_full') or ''} |",
            f"| 仅参考（accepted-only） | "
            f"{tool_cal.get('tool_ok_hours_per_accepted_accepted_only')} h | "
            f"{tool_cal.get('definition_accepted_only') or ''} |",
            "",
            f"> {tool_cal.get('note') or ''}",
        ]
        if tool_cal.get("caveat"):
            lines.append(f"> ⚠️ {tool_cal['caveat']}")
    else:
        lines.append(f"- {tool_cal.get('note')}")

    split = result.get("pipeline_split") or {}
    lines += ["", "### 6.2 分流水线（PRD §9.6-3，只读带出）", ""]
    if split.get("present"):
        lines += [
            "| 桶 | accepted | production | accepted/天 | production/天 |",
            "|---|---|---|---|---|",
        ]
        for bucket in split.get("buckets") or []:
            lines.append(
                f"| {bucket.get('label')} | {bucket.get('accepted')} | {bucket.get('production')} | "
                f"{bucket.get('accepted_per_day')} | {bucket.get('production_per_day')} |"
            )
        totals = split.get("totals") or {}
        lines.append(
            f"| 合计 | {totals.get('accepted')} | {totals.get('production')} | "
            f"{totals.get('accepted_per_day')} | {totals.get('production_per_day')} |"
        )
        lines += [
            "",
            f"- {split.get('totals_note') or ''}",
            f"- {split.get('population_note') or ''}",
            "- I-A 的 4 项指标用的是 production 人口（probe 排除），与上表的 production 列同源。",
        ]
    else:
        lines.append(f"- {split.get('note')}")

    lines += [
        "",
        "## 7. PRD §1.4 口径纪律逐条对照",
        "",
        "| # | 纪律 | 本命令的实现 |",
        "|---|---|---|",
        "| 1 | 4 项指标取自同一份基线报告的同一人口（production） | "
        f"同一份基线报告（{result['baseline']['source']}）+ 同一人口：{population['name']} |",
        "| 2 | I-4 用调用口径，不用工具声明口径 | "
        f"分子 = cost_source 非 unreported 的 depth-0 finished 调用（{calibers['calls_caliber']['numerator']}），"
        f"分母 = depth-0 finished 调用（{calibers['calls_caliber']['denominator']}）；"
        "工具声明口径单列，不参与判定 |",
        "| 3 | 只统计 2026-12-10 之后的事件 | "
        f"读取基线报告后按事件时间戳过滤（ts >= {result['window']['start']}），"
        "checkpoint 转换按新版本时间戳过滤；历史数字单列在第 6 节，不计入判定 |",
        "| 4 | 证据不足即判未通过 | "
        f"证据不足时退出码 3，缺口列在第 2 节；不回退 legacy 事件窗口径 |",
        "| 5 | 不得降规格换达标 | 本命令不输出任何降目标建议，也不修改目标值 |",
        "",
        "---",
        "",
        f"生成时间：{result['generated_at']}（{result['determinism']['note']}）",
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--projects-dir", default="projects", help="projects directory (default: projects)")
    parser.add_argument("--baseline-json", help="an existing throughput baseline report (JSON)")
    parser.add_argument("--out", help="write the Markdown report to this path")
    parser.add_argument("--json-out", help="write the JSON report to this path")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    projects_dir = Path(args.projects_dir)
    if not projects_dir.is_dir():
        print(f"no such directory: {projects_dir}", file=sys.stderr)
        return 2

    try:
        report, provenance = load_baseline_report(
            projects_dir,
            Path(args.baseline_json) if args.baseline_json else None,
        )
    except LedgerCorruptError as exc:
        print(f"acceptance ledger is corrupt: {exc}", file=sys.stderr)
        print("evidence insufficient — refusing to fall back to a disk scan.", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    result = compute_acceptance(projects_dir, report, provenance)
    markdown = render_markdown(result)

    if args.out:
        Path(args.out).write_text(markdown, encoding="utf-8")
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print(markdown)
    exit_code = int(result["status"]["exit_code"])
    if exit_code == 3:
        gaps = result["evidence"]["gaps"]
        print(
            f"evidence insufficient: {len(gaps)} gap(s) — {result['status']['i_a_meaning']}",
            file=sys.stderr,
        )
    elif exit_code == 1:
        missed = [row["id"] for row in result["metrics"] if row["met"] is not True]
        print(
            f"I-A failed: metric(s) {', '.join(missed) or 'mechanism'} did not pass",
            file=sys.stderr,
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
