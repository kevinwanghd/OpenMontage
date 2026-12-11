#!/usr/bin/env python3
"""Reproducible throughput baseline for OpenMontage.

Read-only. Scans ``projects/`` and reports what the system actually produced,
how much calendar time it took, where the time went, what it cost, and which
measurements are *not yet instrumented*.

This exists because the first 100x proposal was rejected on baseline grounds:
the numerator counted "any mp4 produced" (including provider smoke tests) and
the denominator excluded the idle time between projects. Both are fixed here by
making every predicate explicit and auditable.

Definitions (all printed with the report so a reader can challenge them):

  window          first to last event timestamp across all projects
  active time     per project, time inside event sessions separated by
                  ``--session-gap-min`` (default 30); also a union across
                  projects so overlapping work is not double counted
  accepted        a project that has a render, a completed ``compose``
                  checkpoint, and — when a ``publish`` checkpoint exists —
                  a completed publish with ``human_approved: true``
  production      accepted minus projects matching a probe pattern

When the append-only acceptance ledger (``projects/_acceptance/ledger.jsonl``)
exists, it is the authority:

* the accepted / production window comes from the ledger's ``accepted_at``
  min/max — the disk event window is reported next to it, marked as
  non-canonical;
* ``accepted`` is lineage-deduplicated (variants of one source plan count
  once); ``accepted_deliverables`` counts the distinct project ids;
* the per-accepted metrics divide by the population they are measured on
  (accepted projects that still have disk state) — the frozen accepted count
  stays the north-star number;
* the ledger is *complete* when every terminal, non-probe project that
  satisfies accepted-v1 on disk is in the ledger. A project whose pipeline
  still owes a publish decision is in production (``pending_accept``) and does
  not block; a probe is not a deliverable. An incomplete ledger reports
  ``accepted_per_day`` as ``null``, ``ledger_complete=false``, a warning on
  stderr and exit code 3 — an empty or partial ledger never reports
  throughput silently.

A corrupt ledger is an error as well — this script refuses to fall back to the
disk scan.

Measurement gaps are reported as gaps, never guessed:
  * events written before 2026-12-08 carry no ``failure_kind`` /
    ``request_fingerprint`` / ``cost_source``; the report shows coverage so old
    and new data are never silently mixed
  * ``request_fingerprint`` is structural (path strings, not file content), so
    "fingerprint reuse" is an upper bound on resubmissions; confirmed
    duplicates only come from ``artifacts/generation_jobs.json``
  * ``cost_usd == 0`` is counted as "not reported" unless ``cost_source`` says
    otherwise
  * sums use depth 0 only: selector wrappers would otherwise double-book cost
    and tool time

S4 calibers (CARD-T13a, see ``docs/throughput-metrics.md``):

  a_caliber               A = 每部串行墙钟工时（该作品所有会话之和，不做并集）;
                          the legacy union caliber is reported next to it so
                          the delta on the same data is explainable
  calls_per_title         每部调用数 = accepted 项目自身 depth-0 finished
                          调用数 / accepted；CARD-T14 起仅作参考，不再作为验收口径
  waste_calls             编排浪费调用 = depth-0 finished 调用总数 - asset_calls
                          （asset_call = 成功、output_path 非空且本项目内首次出现的
                          depth-0 finish）；headline（含 probe）仅作报告；
                          验收口径 = production 桶的 waste / production 项目数
                          （≤12，probe 排除；PRD v1.16）
  checkpoint_transitions  protocol (in_progress->completed,
                          awaiting_human->completed) / failure / rewrite; the
                          rewrite rate is the CARD-T13 rework metric

CARD-T20 cap formula (PRD §3.5):

  T = C × u × 24 / A,  capped = (T < 14)

  C  并发会话数（配置值，默认 4 = PRD §3.4 的目标配置）
  u  单会话活跃比例（**假设值**）：与 A **同人口** —— accepted 标题集合的
     利用率（该人口活跃时长 ÷ 窗口时长），C>1 时按各会话均匀活跃假设折算
     u = 1 − (1 − U)^(1/C)；C=1 时退化为 u = U，因此 C=1 的 T 代数上等于
     实测 accepted/天（PRD §3.1 的基线校验 0.392 可复现）
     全活动并集利用率只作**诊断值**，人口与 A 不同，不得进主模型：
     跨人口相除会系统性高估 T（2026-12-11 基线高估 22.56/11.01 = 2.05 倍）
  A  每部串行墙钟工时（**求和口径**；并集口径只作诊断）

  C/u/A 取自同一窗口（账本窗优先，无账本时用事件窗，与 canonical_window 一致）。
  capped=true 时向 ``.state/cap/revisions.jsonl`` 追加一条**修订建议**
  （append-only，同 (C,u,A,T,window) 幂等）。脚本**不自动改目标**：目标变更
  须用户拍板（decision_log category=throughput_target）。

CARD-T18 / S2 report calibers:

  pipeline_split          按流水线分列 accepted/天（PRD §9.6-3）：5 门
                          （cinematic / animated-explainer）与 short-drama
                          分开列，其余归「其他」；合计值不得冒充 14/天
  tool_hours_calibers     每 accepted 成功工具工时的两个口径（PRD §6.1）：
                          全量口径（**验收口径**，0.705 h）与 accepted-only
                          口径（**仅参考**，0.38 h）同时输出；
                          throughput.tool_ok_hours_per_accepted 已删除
                          （旧名指向的是仅参考口径）

Usage:
    python scripts/throughput_baseline.py
    python scripts/throughput_baseline.py --json-out baseline.json
    python scripts/throughput_baseline.py --include-probes
    python scripts/throughput_baseline.py --probe-pattern "molica-*,holopix-*"
    python scripts/throughput_baseline.py --concurrency 4 --revisions-out .state/cap/revisions.jsonl

Exit codes: 0 report produced, 2 no events found (nothing to measure),
3 the acceptance ledger is corrupt or incomplete (never a silent fallback to a
disk scan, never a silent throughput number).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-10
from lib.acceptance_ledger import (  # noqa: E402  (path set up above)
    LEDGER_DIR_NAME,
    PREDICATE_VERSION,
    PROBE_PATTERNS,
    PROBE_VERSION,
    RENDER_SUFFIXES,
    AcceptanceLedger,
    LedgerCorruptError,
    ProjectIdentityError,
    acceptance_finality,
    evaluate_predicate as evaluate_accepted,
    find_render,
    ledger_counts,
    lineage_root,
    normalize_ts,
    resolve_project_id,
)
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-10
from lib import throughput_metrics as metrics  # noqa: E402  (path set up above)
# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-10
from lib import throughput_cap as cap  # noqa: E402  (path set up above)

MEDIA_SUFFIXES = {
    ".mp4", ".mov", ".webm", ".mkv",
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg",
}

#: Provider smoke tests and harness probes. Reported separately, never mixed
#: into production throughput. Override with --probe-pattern.
#: Frozen as ``probes-v1`` by PRD §1.2; the acceptance ledger records the same
#: version so a ledger entry can be traced to the pattern list that produced it.
DEFAULT_PROBE_PATTERNS = PROBE_PATTERNS

#: Target output rate used only for the storage projection. PRD §6.1 targets
#: 14 accepted titles per day; the old default (82) printed a pessimistic
#: days-until-full number that was not the PRD caliber.
DEFAULT_TARGET_PER_DAY = 14.0

#: PRD §9.6-1: the 14/day target population is the 5-gate pipelines only.
#: short-drama (9 gates) is reported on its own row and never summed into it.
FIVE_GATE_PIPELINES: tuple[str, ...] = ("cinematic", "animated-explainer")
SHORT_DRAMA_PIPELINES: tuple[str, ...] = ("short-drama",)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def is_depth_zero(event: dict[str, Any]) -> bool:
    """Top-level call. Nested provider calls under a selector are depth >= 1."""
    return event.get("depth") in (None, 0)


def parse_ts(value: str) -> Optional[datetime]:
    """Parse a timestamp into aware UTC (naive input is read as UTC)."""
    return metrics.parse_ts(value)


def matches_any(name: str, patterns: Iterable[str]) -> Optional[str]:
    from fnmatch import fnmatch

    for pattern in patterns:
        if fnmatch(name, pattern):
            return pattern
    return None


def session_spans(times: list[datetime], gap_seconds: float) -> list[tuple[datetime, datetime]]:
    """Split sorted timestamps into sessions; a session ends after a quiet gap."""
    return metrics.session_spans(times, gap_seconds)


def merge_spans(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Union of intervals so concurrent projects are not double counted."""
    return metrics.merge_spans(spans)


def span_seconds(spans: Iterable[tuple[datetime, datetime]]) -> float:
    return metrics.span_seconds(spans)


def human_hours(seconds: float) -> float:
    return round(seconds / 3600.0, 2)


def _format_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{key}={value}" for key, value in counts.items()) or "n/a"


def _merge_counts(counts: Iterable[dict[str, int]]) -> dict[str, int]:
    merged: dict[str, int] = {}
    for row in counts:
        for key, value in row.items():
            merged[key] = merged.get(key, 0) + int(value)
    return dict(sorted(merged.items(), key=lambda kv: -kv[1]))


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return metrics.read_jsonl(path)


def dir_bytes(path: Path, suffixes: set[str]) -> tuple[int, int]:
    total = count = 0
    if not path.is_dir():
        return 0, 0
    for item in path.rglob("*"):
        if not item.is_file() or item.suffix.lower() not in suffixes:
            continue
        try:
            total += item.stat().st_size
        except OSError:
            continue
        count += 1
    return total, count


# --------------------------------------------------------------------------
# per-project scan
# --------------------------------------------------------------------------

@dataclass
class ProjectReport:
    project_id: str
    pipeline_type: str
    probe_pattern: Optional[str]
    has_events: bool
    event_count: int
    first_event: Optional[str]
    last_event: Optional[str]
    active_seconds: float
    session_count: int
    calls_started: int
    calls_finished: int
    asset_calls: int
    calls_errored: int
    calls_nested: int
    calls_unfinished: int
    calls_ok: int
    calls_failed: int
    calls_unknown: int
    tool_seconds: float
    tool_ok_seconds: float
    tool_fail_seconds: float
    tool_unknown_seconds: float
    cost_usd_reported: float
    calls_with_cost: int
    path_reuse_starts: int
    confirmed_duplicate_jobs: int
    generation_jobs_present: bool
    calls_with_fingerprint: int
    fingerprint_reuse_starts: int
    failure_kinds: dict[str, int]
    cost_sources: dict[str, int]
    stages_current: int
    stages_archived: int
    stages_with_history: int
    compose_completed: bool
    publish_present: bool
    publish_completed: bool
    publish_human_approved: Optional[bool]
    render_files: int
    render_bytes: int
    render_present: bool
    media_files: int
    media_bytes: int
    accepted: bool
    accepted_reason: str
    production: bool
    publish_stage: Optional[bool]
    publish_checkpoint: bool
    acceptance_finality: str
    id_mismatch: bool
    probe_frozen_pattern: Optional[str]
    ledger_status: str


def _ledger_window(entries: list[Any]) -> dict[str, Any]:
    """The throughput window of the frozen ledger: min/max ``accepted_at``.

    The disk event window describes when work happened; the ledger window
    describes when the accepted history was frozen. They are different
    questions and only the second one belongs to accepted throughput.
    """
    stamps = sorted(
        ts for ts in (parse_ts(getattr(entry, "accepted_at", "")) for entry in entries) if ts
    )
    if not stamps:
        return {
            "first_accepted_at": None,
            "last_accepted_at": None,
            "days": 0.0,
            "hours": 0.0,
        }
    seconds = (stamps[-1] - stamps[0]).total_seconds()
    return {
        "first_accepted_at": stamps[0].isoformat(),
        "last_accepted_at": stamps[-1].isoformat(),
        "days": round(seconds / 86400.0, 4),
        "hours": round(seconds / 3600.0, 2),
    }


def _lineage_from_disk(
    projects_dir: Path,
    reports: list[ProjectReport],
) -> dict[str, tuple[str, int]]:
    """Lineage root and group size per project, from ``project.json``.

    The ledger records the same lineage, but the disk scan has to answer the
    series question too when no ledger exists (legacy runs).
    """
    parents: dict[str, str] = {}
    for row in reports:
        meta = read_json(projects_dir / row.project_id / "project.json") or {}
        raw = meta.get("derived_from")
        if isinstance(raw, str) and raw:
            parents[row.project_id] = raw
        elif isinstance(raw, list) and raw:
            parents[row.project_id] = str(raw[0])
    roots = {row.project_id: lineage_root(row.project_id, parents) for row in reports}
    sizes: dict[str, int] = {}
    for root in roots.values():
        sizes[root] = sizes.get(root, 0) + 1
    return {
        pid: (root, sizes.get(root, 1))
        for pid, root in roots.items()
    }


def scan_project(project_dir: Path, gap_seconds: float, probes: tuple[str, ...]) -> ProjectReport:
    project_id = project_dir.name
    meta = read_json(project_dir / "project.json") or {}
    pipeline_type = str(meta.get("pipeline_type") or "unknown")

    events = read_jsonl(project_dir / "events.jsonl")
    # Selector tools emit their own start/finish around the provider call they
    # delegate to. Counting both double-books cost and tool time; the project's
    # own contract is to sum paid work only at depth 0.
    starts_all = [e for e in events if e.get("event") == "start"]
    finishes_all = [e for e in events if e.get("event") == "finish"]
    errors_all = [e for e in events if e.get("event") == "error"]
    starts = [e for e in starts_all if is_depth_zero(e)]
    finishes = [e for e in finishes_all if is_depth_zero(e)]
    errors = [e for e in errors_all if is_depth_zero(e)]
    times = sorted(t for t in (parse_ts(e.get("ts", "")) for e in events) if t)

    spans = session_spans(times, gap_seconds)
    active_seconds = span_seconds(spans)

    tool_ok = tool_fail = tool_unknown = 0.0
    calls_ok = calls_failed = calls_unknown = 0
    calls_with_cost = 0
    cost = 0.0
    failure_kinds: dict[str, int] = {}
    cost_sources: dict[str, int] = {}
    for event in finishes:
        duration = float(event.get("duration_s") or 0.0)
        # Three states, not two: explicit true = pass, explicit false = failure,
        # missing/None = unknown. An explicit failure_kind on a missing success
        # wins (newer writers), otherwise the call is unknown rather than failed.
        success = event.get("success")
        if success is True:
            calls_ok += 1
            tool_ok += duration
        elif success is False or event.get("failure_kind"):
            calls_failed += 1
            tool_fail += duration
            kind = str(event.get("failure_kind") or "unrecorded")
            failure_kinds[kind] = failure_kinds.get(kind, 0) + 1
        else:
            calls_unknown += 1
            tool_unknown += duration
        source = str(event.get("cost_source") or "unrecorded")
        cost_sources[source] = cost_sources.get(source, 0) + 1
        value = float(event.get("cost_usd") or 0.0)
        if value > 0:
            calls_with_cost += 1
            cost += value

    for event in errors:
        kind = str(event.get("failure_kind") or "unrecorded")
        failure_kinds[kind] = failure_kinds.get(kind, 0) + 1
        source = str(event.get("cost_source") or "unrecorded")
        cost_sources[source] = cost_sources.get(source, 0) + 1

    # Request-identity reuse: the trustworthy duplicate signal once events
    # carry a fingerprint. Calls from before instrumentation are counted as
    # "no fingerprint" rather than silently treated as unique.
    fp_counts: dict[str, int] = {}
    for event in starts:
        fp = event.get("request_fingerprint")
        if fp:
            fp_counts[str(fp)] = fp_counts.get(str(fp), 0) + 1
    calls_with_fingerprint = sum(fp_counts.values())
    fingerprint_reuse = sum(count - 1 for count in fp_counts.values() if count > 1)

    path_counts: dict[tuple[str, str], int] = {}
    for event in starts:
        key = (str(event.get("tool") or "?"), str(event.get("output_path") or ""))
        path_counts[key] = path_counts.get(key, 0) + 1
    path_reuse = sum(count - 1 for count in path_counts.values() if count > 1)

    # Confirmed duplicates only where the job ledger exists and knows the
    # request fingerprint. This is the only trustworthy duplicate measure.
    jobs_path = project_dir / "artifacts" / "generation_jobs.json"
    confirmed_dupes = 0
    jobs_present = jobs_path.is_file()
    if jobs_present:
        try:
            jobs = json.loads(jobs_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            jobs = []
        if isinstance(jobs, list):
            by_fp: dict[str, list[dict[str, Any]]] = {}
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                fp = str(job.get("request_fingerprint") or "")
                if fp:
                    by_fp.setdefault(fp, []).append(job)
            submitted = {
                "submitted", "processing", "recovered", "completed",
                "reviewed", "accepted",
            }
            confirmed_dupes = 0
            for items in by_fp.values():
                if len(items) < 2 or not all(j.get("state") in submitted for j in items):
                    continue
                # idempotency_key is stable per (content, attempt). Two live
                # records sharing it are the same attempt submitted twice;
                # distinct keys are legal retries and must not count.
                by_key: dict[str, int] = {}
                for job in items:
                    key = str(job.get("idempotency_key") or "")
                    if not key:
                        continue  # no identity: cannot prove a duplicate
                    by_key[key] = by_key.get(key, 0) + 1
                confirmed_dupes += sum(count - 1 for count in by_key.values() if count > 1)

    current = sorted(project_dir.glob("checkpoint_*.json"))
    archived = sorted((project_dir / "history").glob("checkpoint_*.json")) if (project_dir / "history").is_dir() else []

    def stage_status(path: Path) -> tuple[dict[str, Any], bool]:
        data = read_json(path) or {}
        return data, data.get("status") == "completed"

    compose_completed = False
    publish_present = False
    publish_completed = False
    publish_approved: Optional[bool] = None
    stages_with_history = 0
    history_stages: set[str] = set()
    for path in current:
        data, completed = stage_status(path)
        if data.get("stage") == "compose" and completed:
            compose_completed = True
        if data.get("stage") == "publish":
            publish_present = True
            publish_completed = completed
            publish_approved = data.get("human_approved") is True
    for path in archived:
        data = read_json(path) or {}
        stage = str(data.get("stage") or "")
        if stage:
            history_stages.add(stage)
    stages_with_history = len(history_stages)

    renders = project_dir / "renders"
    # Same suffix set as the accepted predicate, and recursive like
    # find_render: a render in a sub-directory is still a render.
    render_bytes, render_files = dir_bytes(renders, set(RENDER_SUFFIXES))
    # Whole project tree: intermediates outside assets/ still consume disk.
    media_bytes, media_files = dir_bytes(project_dir, MEDIA_SUFFIXES)

    # The accepted predicate has exactly one implementation
    # (lib.acceptance_ledger.evaluate_predicate). The baseline must never
    # re-derive it: two implementations would drift and the ledger and the
    # report would disagree about which projects are accepted. The predicate
    # is evaluated without hashing the render — the hash is only needed when
    # an entry is written to the ledger.
    accepted, reason, _render = evaluate_accepted(project_dir)
    render_present = find_render(project_dir) is not None

    # Is the acceptance final, or is the project still in production? Only a
    # terminal project can be "missing from the ledger"; a project whose
    # pipeline still owes a publish decision is in production.
    finality = acceptance_finality(project_dir, meta.get("pipeline_type"))
    try:
        resolve_project_id(project_dir)
        id_mismatch = False
    except ProjectIdentityError:
        id_mismatch = True

    probe = matches_any(project_id, probes)
    probe_frozen = matches_any(project_id, PROBE_PATTERNS)

    return ProjectReport(
        project_id=project_id,
        pipeline_type=pipeline_type,
        probe_pattern=probe,
        has_events=bool(events),
        event_count=len(events),
        first_event=times[0].isoformat() if times else None,
        last_event=times[-1].isoformat() if times else None,
        active_seconds=round(active_seconds, 2),
        session_count=len(spans),
        calls_started=len(starts),
        calls_finished=len(finishes),
        asset_calls=metrics.count_asset_calls(finishes),
        calls_errored=len(errors),
        calls_nested=len(starts_all) - len(starts),
        calls_unfinished=len(starts) - len(finishes) - len(errors),
        calls_ok=calls_ok,
        calls_failed=calls_failed,
        calls_unknown=calls_unknown,
        tool_seconds=round(tool_ok + tool_fail + tool_unknown, 2),
        tool_ok_seconds=round(tool_ok, 2),
        tool_fail_seconds=round(tool_fail, 2),
        tool_unknown_seconds=round(tool_unknown, 2),
        cost_usd_reported=round(cost, 4),
        calls_with_cost=calls_with_cost,
        path_reuse_starts=path_reuse,
        confirmed_duplicate_jobs=confirmed_dupes,
        generation_jobs_present=jobs_present,
        calls_with_fingerprint=calls_with_fingerprint,
        fingerprint_reuse_starts=fingerprint_reuse,
        failure_kinds=dict(sorted(failure_kinds.items(), key=lambda kv: -kv[1])),
        cost_sources=dict(sorted(cost_sources.items(), key=lambda kv: -kv[1])),
        stages_current=len(current),
        stages_archived=len(archived),
        stages_with_history=stages_with_history,
        compose_completed=compose_completed,
        publish_present=publish_present,
        publish_completed=publish_completed,
        publish_human_approved=publish_approved,
        render_files=render_files,
        render_bytes=render_bytes,
        render_present=render_present,
        media_files=media_files,
        media_bytes=media_bytes,
        accepted=accepted,
        accepted_reason=reason,
        production=accepted and probe is None,
        publish_stage=finality["publish_stage"],
        publish_checkpoint=finality["publish_checkpoint"],
        acceptance_finality=finality["status"],
        id_mismatch=id_mismatch,
        probe_frozen_pattern=probe_frozen,
        ledger_status="no-ledger",
    )


# --------------------------------------------------------------------------
# aggregate
# --------------------------------------------------------------------------

def _storage_projection(
    projects_dir: Path,
    per_accepted_bytes: Optional[float],
    observed_gb_per_day: Optional[float],
    target_per_day: float,
) -> dict[str, Any]:
    """Disk headroom against the measured per-video footprint.

    Deliberately reports days-to-full instead of a monthly estimate: the
    constraint is the disk that exists, not a hypothetical month.
    """
    try:
        usage = __import__("shutil").disk_usage(projects_dir)
        free_gb = usage.free / 1e9
    except OSError:
        return {"disk_free_gb": None, "days_until_full_current": None, "days_until_full_target": None}

    out: dict[str, Any] = {"disk_free_gb": round(free_gb, 1)}
    if observed_gb_per_day:
        out["gb_per_day_current"] = round(observed_gb_per_day, 2)
        out["days_until_full_current"] = round(free_gb / observed_gb_per_day, 1) if observed_gb_per_day else None
    else:
        out["gb_per_day_current"] = None
        out["days_until_full_current"] = None
    if per_accepted_bytes:
        target_gb_per_day = per_accepted_bytes * target_per_day / 1e9
        out["gb_per_day_target"] = round(target_gb_per_day, 2)
        out["days_until_full_target"] = round(free_gb / target_gb_per_day, 1) if target_gb_per_day else None
    else:
        out["gb_per_day_target"] = None
        out["days_until_full_target"] = None
    return out


def build_report(
    projects_dir: Path,
    gap_minutes: float,
    probes: tuple[str, ...],
    target_per_day: float = DEFAULT_TARGET_PER_DAY,
    target_per_day_source: str = "default",
    concurrency: int = cap.DEFAULT_CONCURRENCY,
    u_assumed_override: Optional[float] = None,
) -> dict[str, Any]:
    reports: list[ProjectReport] = []
    all_spans: list[tuple[datetime, datetime]] = []
    for project_dir in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        if project_dir.name == LEDGER_DIR_NAME:
            # The acceptance ledger is not a project.
            continue
        report = scan_project(project_dir, gap_minutes * 60.0, probes)
        reports.append(report)
        events = read_jsonl(project_dir / "events.jsonl")
        times = sorted(t for t in (parse_ts(e.get("ts", "")) for e in events) if t)
        all_spans.extend(session_spans(times, gap_minutes * 60.0))

    with_events = [r for r in reports if r.has_events]
    by_id = {r.project_id: r for r in reports}

    # The ledger is the authority when it exists (CARD-T04). The disk
    # predicate is still evaluated, but only to prove the ledger is complete:
    # a project that satisfies accepted-v1 on disk and is missing from the
    # ledger means the frozen history is incomplete.
    ledger_state = ledger_counts(projects_dir)
    ledger_present = bool(ledger_state["present"])
    ledger_entries = ledger_state["ledger_entries"]
    ledger_ids = set(ledger_state["project_ids"])
    ledger_probe = ledger_state.get("member_probe_patterns") or {}
    groups = ledger_state["groups"]
    ledger_damage = ledger_state.get("state") or {}

    if ledger_present:
        # Completeness (P1-A): only a *terminal* accepted, non-probe project
        # that is missing from the ledger blocks the report. A project whose
        # pipeline still owes a publish decision is in production
        # (pending_accept), and a probe is not a deliverable. A project whose
        # finality cannot be proven (no pipeline type / unloadable manifest)
        # is NOT waved through as "in production" — it blocks as
        # unknown_finality.
        missing_in_ledger: list[str] = []
        pending_accept: list[str] = []
        probe_not_ledgered: list[str] = []
        id_mismatch_ids: list[str] = []
        unknown_finality: list[str] = []
        for row in reports:
            if not row.accepted:
                continue
            if row.id_mismatch:
                id_mismatch_ids.append(row.project_id)
                continue
            if row.probe_frozen_pattern is not None:
                if row.project_id not in ledger_ids:
                    probe_not_ledgered.append(row.project_id)
                continue
            if row.project_id not in ledger_ids:
                if row.acceptance_finality == "pending":
                    pending_accept.append(row.project_id)
                elif row.acceptance_finality == "unknown":
                    unknown_finality.append(row.project_id)
                else:
                    missing_in_ledger.append(row.project_id)
            elif row.acceptance_finality == "pending":
                pending_accept.append(row.project_id)
        # An empty ledger has frozen nothing: it cannot report throughput.
        ledger_complete = bool(ledger_entries) and not missing_in_ledger and not unknown_finality
        for report_row in reports:
            in_ledger = report_row.project_id in ledger_ids
            # The frozen ledger decides whether the project is accepted; the
            # disk reason is kept as-is and the ledger state is reported
            # separately so the two never overwrite each other.
            report_row.accepted = in_ledger
            report_row.ledger_status = "in-ledger" if in_ledger else "not-in-ledger"
            # The row's production flag uses the same probe list as
            # counts.production: the frozen list of the entry's probe_version.
            frozen_probe = ledger_probe.get(report_row.project_id)
            report_row.production = in_ledger and frozen_probe is None
        # Same population as the metric denominator (P1-B): one representative
        # per lineage root. A representative that is gone from disk contributes
        # no time and no cost, and is reported as accepted_without_disk_state.
        population = [
            by_id[group["representative"]]
            for group in groups
            if group["representative"] in by_id
        ]
        accepted_count = len(groups)
        production_count = int(ledger_state["production"])
        accepted_deliverables = int(ledger_state["accepted_deliverables"])
        ledger_window = _ledger_window(ledger_entries)
    else:
        missing_in_ledger = []
        pending_accept = []
        probe_not_ledgered = []
        id_mismatch_ids = [r.project_id for r in reports if r.id_mismatch]
        unknown_finality = []
        ledger_complete = None
        population = [r for r in with_events if r.accepted]
        accepted_count = len(population)
        production_count = len([r for r in with_events if r.production])
        accepted_deliverables = accepted_count
        ledger_window = None

    all_times = sorted(
        t for r in with_events if r.first_event and r.last_event
        for t in (parse_ts(r.first_event), parse_ts(r.last_event)) if t
    )
    window_seconds = (all_times[-1] - all_times[0]).total_seconds() if len(all_times) >= 2 else 0.0
    window_days = window_seconds / 86400.0 if window_seconds else 0.0

    # Throughput is measured over the ledger window when the ledger exists:
    # the window must describe the frozen history, not the disk events.
    metric_window_days = ledger_window["days"] if ledger_present else window_days

    union_spans = merge_spans(all_spans)
    union_active = span_seconds(union_spans)
    sum_active = sum(r.active_seconds for r in with_events)

    # --- the canonical window (CARD-T20: C/u/A must speak about one window) ---
    # The ledger window wins when a ledger exists (it is the frozen accepted
    # history); otherwise the disk event window is the canonical window.
    if ledger_present and ledger_window and ledger_window.get("first_accepted_at"):
        canonical_window = (
            parse_ts(ledger_window["first_accepted_at"]),
            parse_ts(ledger_window["last_accepted_at"]),
        )
        canonical_window_basis = "ledger"
    elif all_times:
        canonical_window = (all_times[0], all_times[-1])
        canonical_window_basis = "event"
    else:
        canonical_window = None
        canonical_window_basis = "none"
    canonical_union_utilization = metrics.union_utilization(union_spans, canonical_window)
    canonical_window_id = (
        f"{canonical_window_basis}:{canonical_window[0].isoformat()}"
        f"/{canonical_window[1].isoformat()}"
        if canonical_window
        else f"{canonical_window_basis}:none"
    )

    calls = sum(r.calls_finished for r in with_events)
    ok = sum(r.calls_ok for r in with_events)
    failed = sum(r.calls_failed for r in with_events)
    errored = sum(r.calls_errored for r in with_events)
    unknown = sum(r.calls_unknown for r in with_events)
    failures = failed + errored
    failure_kind_total = sum(sum(r.failure_kinds.values()) for r in with_events)
    tool_ok = sum(r.tool_ok_seconds for r in with_events)
    tool_fail = sum(r.tool_fail_seconds for r in with_events)
    tool_unknown = sum(r.tool_unknown_seconds for r in with_events)
    tool_total = tool_ok + tool_fail + tool_unknown
    cost = sum(r.cost_usd_reported for r in with_events)
    cost_calls = sum(r.calls_with_cost for r in with_events)

    # accepted_count / production_count are decided above: from the ledger
    # when it exists, otherwise from the disk scan.
    #
    # P1-B: the per-accepted metrics divide by the population they are
    # measured on (accepted projects that still have disk state), not by the
    # frozen accepted count. The frozen count stays the north-star number.
    metric_population_size = len(population)
    per_accepted_active = (sum(r.active_seconds for r in population) / metric_population_size / 3600.0) if metric_population_size else None
    # Capacity numbers divide *all* consumption by accepted output, because
    # probes and failed attempts also burn disk and money. The direct figures
    # answer a different question: what a delivered video itself costs.
    per_accepted_cost = (cost / metric_population_size) if metric_population_size else None
    per_accepted_cost_direct = (sum(r.cost_usd_reported for r in population) / metric_population_size) if metric_population_size else None
    per_accepted_media = (sum(r.media_bytes for r in with_events) / metric_population_size) if metric_population_size else None
    per_accepted_media_direct = (sum(r.media_bytes for r in population) / metric_population_size) if metric_population_size else None

    # --- CARD-T13a: A caliber / calls per title / protocol transitions ---
    # The title population is the accepted *deliverables* that still have disk
    # state (PRD: 每部 = 每部片子). Lineage-deduplicated representatives are
    # used for the throughput numbers; a series episode is a title of its own.
    title_rows = [r for r in reports if r.accepted and r.has_events]
    if ledger_present:
        lineage: dict[str, tuple[str, int]] = {}
        for group in groups:
            for pid in group["project_ids"]:
                lineage[pid] = (group["root"], len(group["project_ids"]))
    else:
        lineage = _lineage_from_disk(projects_dir, reports)

    titles = [
        metrics.TitleWindow(
            project_id=row.project_id,
            spans=tuple(
                metrics.project_session_spans(
                    projects_dir / row.project_id, gap_minutes * 60.0
                )
            ),
            calls_finished=row.calls_finished,
            asset_calls=row.asset_calls,
            series_root=lineage.get(row.project_id, (row.project_id, 1))[0],
            series_size=lineage.get(row.project_id, (row.project_id, 1))[1],
            is_probe=row.probe_frozen_pattern is not None,
        )
        for row in title_rows
    ]

    # The A window is the accepted window: the ledger window when the ledger
    # exists, the disk event window otherwise. Both are reported.
    if ledger_present and ledger_window:
        a_window = (
            parse_ts(ledger_window["first_accepted_at"]),
            parse_ts(ledger_window["last_accepted_at"]),
        )
        a_window_basis = "ledger"
    elif all_times:
        a_window = (all_times[0], all_times[-1])
        a_window_basis = "event"
    else:
        a_window = None
        a_window_basis = "none"

    a_caliber = metrics.a_caliber(
        titles,
        gap_minutes=gap_minutes,
        window=a_window,
        window_basis=a_window_basis,
    )
    calls_title = metrics.calls_per_title(
        titles,
        accepted_count=accepted_deliverables,
        all_projects_calls=calls,
    )
    transitions = metrics.checkpoint_transitions(
        [(row.project_id, projects_dir / row.project_id) for row in title_rows]
    )
    transitions_all = metrics.checkpoint_transitions(
        [(row.project_id, projects_dir / row.project_id) for row in with_events]
    )

    def throughput(count: int, days: float) -> Optional[float]:
        if ledger_present and not ledger_complete:
            # An incomplete ledger must not produce a throughput number.
            return None
        return round(count / days, 3) if days else None

    # --- CARD-T20: the cap formula (PRD §3.5) -----------------------------
    # u and A must share one population: A is the *sum* caliber over the
    # accepted titles, so u is that same population's active time divided by
    # the window. Feeding the all-activity union utilization here would put
    # failed and probe hours into the numerator and accepted-only hours into
    # the denominator - a cross-population division that overstates T (the
    # 2026-12-11 baseline overstated it by 22.56/11.01 = 2.05x).
    a_within = a_caliber.get("within_window") or {}
    a_for_cap = a_within.get("sum_hours_per_accepted")
    a_total_hours = a_within.get("sum_hours_total")
    if a_for_cap is None:
        a_for_cap = a_caliber.get("sum_hours_per_accepted")
        a_source = "a_caliber.sum_hours_per_accepted（求和口径）"
    else:
        a_source = (
            "a_caliber.within_window.sum_hours_per_accepted"
            f"（求和口径，裁剪到 {canonical_window_basis} 窗）"
        )
    canonical_window_hours = metric_window_days * 24.0 if metric_window_days else None
    u_accepted_population = (
        a_total_hours / canonical_window_hours
        if (a_total_hours is not None and canonical_window_hours)
        else None
    )
    cap_block = cap.cap_verdict(
        concurrency=concurrency,
        u_measured_accepted_population=u_accepted_population,
        u_measured_union=canonical_union_utilization,
        a_sum_hours=a_for_cap,
        window=canonical_window_id,
        window_basis=canonical_window_basis,
        window_start=canonical_window[0].isoformat() if canonical_window else None,
        window_end=canonical_window[1].isoformat() if canonical_window else None,
        window_days=round(metric_window_days, 4),
        u_assumed_override=u_assumed_override,
        a_source=a_source,
        a_unclipped_diagnostic=a_caliber.get("sum_hours_per_accepted"),
    )

    # --- PRD §9.6-3: 5-gate vs short-drama, never summed into 14/day ------
    split_pipelines = set(FIVE_GATE_PIPELINES) | set(SHORT_DRAMA_PIPELINES)

    def _split_bucket(
        names: Optional[tuple[str, ...]],
        label: str,
        gates: Optional[int],
    ) -> dict[str, Any]:
        rows = [
            r for r in reports
            if r.accepted and (r.pipeline_type in names if names else r.pipeline_type not in split_pipelines)
        ]
        production_rows = [r for r in rows if r.production]
        return {
            "label": label,
            "pipelines": list(names) if names else [],
            "gates": gates,
            "accepted": len(rows),
            "production": len(production_rows),
            "accepted_per_day": throughput(len(rows), metric_window_days),
            "production_per_day": throughput(len(production_rows), metric_window_days),
        }

    split_buckets = [
        _split_bucket(
            FIVE_GATE_PIPELINES,
            "5 门（cinematic + animated-explainer）",
            cap.GATES_FIVE,
        ),
        _split_bucket(
            SHORT_DRAMA_PIPELINES,
            "short-drama（9 门）",
            cap.GATES_NINE,
        ),
        _split_bucket(None, "其他流水线", None),
    ]
    split_totals = {
        "accepted": sum(bucket["accepted"] for bucket in split_buckets),
        "production": sum(bucket["production"] for bucket in split_buckets),
        "accepted_per_day": throughput(
            sum(bucket["accepted"] for bucket in split_buckets), metric_window_days
        ),
        "production_per_day": throughput(
            sum(bucket["production"] for bucket in split_buckets), metric_window_days
        ),
    }
    pipeline_split = {
        "definition": (
            "PRD §9.6-3：吞吐报表必须分开列「5 门 accepted/天」与「short-drama accepted/天」，"
            "不得相加冒充 14/天；14/天 的分子只含 5 门流水线（PRD §9.6-1）"
        ),
        "buckets": split_buckets,
        "totals": split_totals,
        "totals_note": "合计值，勿当作 14/天 目标的达成度",
        "population_note": (
            "分列按项目行统计（每行一个项目）；报告顶部的 accepted 计数是账本口径的"
            " lineage 去重数，两者可能不同"
        ),
    }

    # --- PRD §6.1: tool hours in two calibers -----------------------------
    tool_ok_accepted_only = sum(r.tool_ok_seconds for r in population)
    tool_hours_calibers = {
        "acceptance_caliber": "full",
        "accepted_denominator": accepted_count,
        "tool_ok_hours_total_all_projects": human_hours(tool_ok),
        "tool_ok_hours_total_accepted_only": human_hours(tool_ok_accepted_only),
        "tool_ok_hours_per_accepted_full": (
            round(tool_ok / 3600.0 / accepted_count, 3) if accepted_count else None
        ),
        "tool_ok_hours_per_accepted_accepted_only": (
            round(tool_ok_accepted_only / 3600.0 / accepted_count, 3)
            if accepted_count
            else None
        ),
        "definition_full": (
            "全量口径（**验收口径**）：全部项目（含失败与在制）的成功工具工时 ÷ accepted"
        ),
        "definition_accepted_only": (
            "accepted-only 口径（**仅参考**）：仅 accepted 项目自身的成功工具工时 ÷ accepted"
        ),
        "note": (
            "PRD §6.1：验收只看全量口径；accepted-only 口径把失败与探测项目的工具消耗"
            "排除在外，改口径即达标，不得用它替代验收口径"
        ),
    }
    if ledger_present and not ledger_complete:
        tool_hours_calibers["caveat"] = (
            "账本不完备：accepted 分母不可信，本段数字仅供诊断"
        )

    failure_by_tool: dict[str, dict[str, float]] = {}
    for project_dir in sorted(p for p in projects_dir.iterdir() if p.is_dir()):
        if project_dir.name == LEDGER_DIR_NAME:
            continue
        for event in read_jsonl(project_dir / "events.jsonl"):
            if event.get("event") not in ("finish", "error") or not is_depth_zero(event):
                continue
            tool = str(event.get("tool") or "?")
            row = failure_by_tool.setdefault(tool, {"calls": 0, "failures": 0, "seconds": 0.0, "fail_seconds": 0.0})
            duration = float(event.get("duration_s") or 0.0)
            row["calls"] += 1
            row["seconds"] += duration
            if (
                event.get("event") == "error"
                or event.get("success") is False
                or event.get("failure_kind")
            ):
                row["failures"] += 1
                row["fail_seconds"] += duration
    for row in failure_by_tool.values():
        row["failure_rate"] = round(row["failures"] / row["calls"], 3) if row["calls"] else 0.0
        row["calls"] = int(row["calls"])
        row["failures"] = int(row["failures"])
        row["seconds"] = round(row["seconds"], 1)
        row["fail_seconds"] = round(row["fail_seconds"], 1)

    return {
        "definitions": {
            "session_gap_minutes": gap_minutes,
            "probe_patterns": list(probes),
            "accepted": "accepted-v1: a render under renders/ (recursive, .mp4/.mov/.webm/.mkv, "
                        "final.* preferred) AND compose completed AND (publish absent OR "
                        "publish completed+human_approved); single implementation in "
                        "lib.acceptance_ledger.evaluate_predicate",
            "accepted_source": (
                "append-only acceptance ledger (projects/_acceptance/ledger.jsonl)"
                if ledger_present
                else "disk scan (no acceptance ledger present - legacy behaviour)"
            ),
            "accepted_window": (
                "ledger accepted_at min/max"
                if ledger_present
                else "disk event window (no ledger present - legacy behaviour)"
            ),
            "production": "accepted (lineage-deduplicated by derived_from root) AND no "
                          "deliverable in the lineage group matches a probe pattern",
            "depth": "sums use depth in (None, 0); nested provider calls under a selector are excluded",
            "success": "explicit true = pass; explicit false or a failure_kind = failure; "
                       "missing/None = unknown (its own bucket, not a failure)",
            "a_caliber": "A = 每部作品的流水线墙钟工时（该作品所有会话时长之和，串行口径，不做并集）；"
                         "legacy 并集口径同时给出，差值即被并集合并掉的重叠部分",
            "calls_per_title": "accepted 项目自身 depth-0 finished 调用数 / accepted；"
                               "仅作参考（reference only），不作为 CARD-T14 验收口径；"
                               "总调用数的 target 只在 calls_target_reference 内出现",
            "orchestration_waste_calls": metrics.ASSET_CALL_DEFINITION
                                        + "；waste = depth-0 finished 调用总数 - asset_calls；"
                                        "waste_calls_per_accepted = sum(waste_calls) / accepted 项目数（"
                                        "headline 含 probe，仅报告，不作为验收判定）；"
                                        "验收人口 = production（PRD v1.16）："
                                        "production_waste_per_accepted = sum(production waste) / production 项目数"
                                        "（CARD-T14 验收口径，目标 <= 12.0）；"
                                        "人口构成（titles_total / probe_titles / production_titles）"
                                        "随数字一同给出；production 桶为空时验收不达标",
            "acceptance_population": "production (PRD v1.16)：验收判定的人口只含 production 作品"
                                     "（probe 排除）；headline（含 probe）仅作报告",
            "checkpoint_transitions": "protocol = in_progress->completed、awaiting_human->completed；"
                                      "failure = 目标状态为 failed；其余为 rewrite（非协议性重写）",
            "cap_formula": (
                "PRD §3.5 封顶算式：T = C × u × 24 / A，capped = (T < 14)；"
                "C = 并发会话数（配置值，默认 4 = PRD §3.4 目标配置）；"
                "u = 单会话活跃比例（假设值，与 A **同人口**：accepted 标题集合的"
                "利用率，按各会话均匀活跃假设折算 u = 1 − (1 − U)^(1/C)，C=1 时"
                "等于同人口利用率）；"
                "A = 每部串行墙钟工时（求和口径，PRD §3.1）；"
                "C/u/A 取自同一窗口（账本窗优先，无账本时用事件窗）；"
                "u 与 A 必须同人口，跨人口相除会系统性高估 T"
            ),
            "u_caliber": (
                "u_measured_accepted_population = 与 A 同人口的实测利用率（进主模型）；"
                "u_measured_union = 全活动并集利用率（实测，**诊断值**，人口与 A 不同，"
                "不进主模型）"
            ),
            "pipeline_split": (
                "PRD §9.6-3：按流水线分列 accepted/天 —— 5 门（cinematic / animated-explainer）"
                "与 short-drama 分开列，其余归「其他」；合计值不得冒充 14/天 目标的达成度"
            ),
            "tool_hours_calibers": (
                "PRD §6.1 口径钉死：tool_ok_hours_per_accepted_full = 全量口径（**验收口径**，"
                "全部项目含失败与在制的成功工具工时 ÷ accepted）；"
                "tool_ok_hours_per_accepted_accepted_only = accepted-only 口径（**仅参考**，"
                "仅 accepted 项目自身工具工时 ÷ accepted）；"
                "throughput.tool_ok_hours_per_accepted 已删除（它指向的是仅参考口径 "
                "0.38 h，按旧名取数会拿到非验收口径的数字）——改读 tool_hours_calibers 下的"
                "两个字段"
            ),
        },
        "acceptance_ledger": {
            "present": ledger_present,
            "path": str(AcceptanceLedger(projects_dir).path),
            "entries": len(ledger_entries),
            "predicate_version": PREDICATE_VERSION,
            "probe_version": PROBE_VERSION,
            "ledger_complete": ledger_complete,
            "missing_in_ledger": missing_in_ledger,
            "pending_accept": pending_accept,
            "probe_not_ledgered": probe_not_ledgered,
            "project_id_mismatch": id_mismatch_ids,
            "unknown_finality": unknown_finality,
            "accepted_from_ledger": accepted_count if ledger_present else None,
            "accepted_deliverables": accepted_deliverables if ledger_present else None,
            "lineage_groups": len(groups) if ledger_present else None,
            "accepted_without_disk_state": sorted(
                pid for pid in ledger_ids if pid not in by_id
            ) if ledger_present else [],
            "torn_tail": bool(ledger_damage.get("torn_tail")),
            "dropped_tail": bool(ledger_damage.get("dropped_tail")),
            "duplicate_keys": int(ledger_damage.get("duplicate_keys") or 0),
            "repairs": ledger_damage.get("repairs") or [],
            "repair_log": ledger_damage.get("repair_log") or [],
            "note": (
                "accepted is read from the frozen ledger; deleted renders do not "
                "rewrite history"
                if ledger_present
                else (
                    "no ledger yet - 账本从新项目开始累积；历史基线为文档值"
                    "（PRD §1.2，不做历史回填）"
                )
            ),
        },
        "window": {
            "first_event": all_times[0].isoformat() if all_times else None,
            "last_event": all_times[-1].isoformat() if all_times else None,
            "days": round(window_days, 2),
            "hours": round(window_seconds / 3600.0, 1),
            "ledger_window": ledger_window,
            "accepted_window_days": round(metric_window_days, 4),
        },
        "counts": {
            "projects_total": len(reports),
            "projects_with_events": len(with_events),
            "projects_with_render": sum(1 for r in with_events if r.render_present),
            "accepted": accepted_count,
            "production": production_count,
            "probe_accepted": accepted_count - production_count,
            "accepted_deliverables": accepted_deliverables,
            "accepted_with_disk_state": len(population),
        },
        "time": {
            "active_hours_sum": human_hours(sum_active),
            "active_hours_union": human_hours(union_active),
            "tool_hours": human_hours(tool_total),
            "tool_ok_hours": human_hours(tool_ok),
            "tool_fail_hours": human_hours(tool_fail),
            "tool_unknown_hours": human_hours(tool_unknown),
            "utilization_union": round(union_active / window_seconds, 4) if window_seconds else None,
            "utilization_union_canonical": (
                round(canonical_union_utilization, 6)
                if canonical_union_utilization is not None
                else None
            ),
            "utilization_union_canonical_window": canonical_window_basis,
            "utilization_sum": round(sum_active / window_seconds, 4) if window_seconds else None,
            "tool_share_of_active": round(tool_total / union_active, 4) if union_active else None,
            "tool_share_of_calendar": round(tool_total / window_seconds, 4) if window_seconds else None,
            "sessions": sum(r.session_count for r in with_events),
            "avg_session_minutes": round(sum_active / max(1, sum(r.session_count for r in with_events)) / 60.0, 1),
        },
        "throughput": {
            # P1-C: both windows are reported; the ledger window is canonical.
            "accepted_per_day": throughput(accepted_count, metric_window_days),
            "production_per_day": throughput(production_count, metric_window_days),
            "accepted_per_day_event_window": throughput(accepted_count, window_days),
            "production_per_day_event_window": throughput(production_count, window_days),
            "canonical_window": "ledger" if ledger_present else "event",
            "active_hours_per_accepted": round(per_accepted_active, 2) if per_accepted_active is not None else None,
            # throughput.tool_ok_hours_per_accepted was removed: the name
            # pointed at the accepted-only caliber (0.38 h - reference only)
            # while the PRD §6.1 acceptance caliber is the full one (0.705 h).
            # Both live in tool_hours_calibers now, with the caliber in the
            # field name.
        },
        "metric_population": {
            "name": "accepted projects that still have disk state "
                    "(one representative per lineage root)",
            "size": metric_population_size,
            "accepted_frozen": accepted_count,
            "accepted_deliverables": accepted_deliverables,
            "without_disk_state": max(0, accepted_count - metric_population_size),
            "note": "the per-accepted metrics divide by this population; the "
                    "north-star accepted count is the frozen ledger value",
        },
        "a_caliber": a_caliber,
        "cap": cap_block,
        "pipeline_split": pipeline_split,
        "tool_hours_calibers": tool_hours_calibers,
        "calls_per_title": calls_title,
        "checkpoint_transitions": {
            **transitions,
            "population": "accepted titles with disk state",
            "all_projects": {
                "counts": transitions_all["counts"],
                "rewrite_rate": transitions_all["rewrite_rate"],
                "by_transition": transitions_all["by_transition"],
            },
        },
        "tools": {
            "calls_finished": calls,
            "calls_errored": errored,
            "calls_failed": failed,
            "calls_unknown": unknown,
            "calls_nested": sum(r.calls_nested for r in with_events),
            "calls_unfinished": sum(r.calls_unfinished for r in with_events),
            "failures": failures,
            "failure_rate": round(failures / (calls + errored), 4) if (calls + errored) else None,
            "failure_kinds": _merge_counts(r.failure_kinds for r in with_events),
            "failure_kind_total": failure_kind_total,
            "calls_ok": ok,
            # A real partition invariant: every finish must land in exactly
            # one of ok / failed / unknown.
            "partition_consistent": (ok + failed + unknown) == calls,
            "path_reuse_starts": sum(r.path_reuse_starts for r in with_events),
            "confirmed_duplicate_jobs": sum(r.confirmed_duplicate_jobs for r in with_events),
            "projects_with_job_ledger": sum(1 for r in with_events if r.generation_jobs_present),
            "calls_with_fingerprint": sum(r.calls_with_fingerprint for r in with_events),
            "fingerprint_coverage": round(
                sum(r.calls_with_fingerprint for r in with_events)
                / max(1, sum(r.calls_started for r in with_events)),
                4,
            ),
            "fingerprint_reuse_starts": sum(r.fingerprint_reuse_starts for r in with_events),
            "fingerprint_basis": "structural (path strings, not file content); upper bound on resubmissions",
            "by_tool": dict(sorted(failure_by_tool.items(), key=lambda kv: -kv[1]["seconds"])),
        },
        "cost": {
            "usd_reported": round(cost, 4),
            "calls_with_cost": cost_calls,
            "calls_finished": calls,
            "cost_coverage": round(cost_calls / calls, 4) if calls else None,
            "by_source": _merge_counts(r.cost_sources for r in with_events),
            "usd_per_accepted": round(per_accepted_cost, 4) if per_accepted_cost is not None else None,
            "usd_per_accepted_direct": round(per_accepted_cost_direct, 4) if per_accepted_cost_direct is not None else None,
            "note": "depth-0 calls only (selector wrappers excluded); cost_usd==0 is 'not reported', not 'free'; agent tokens are absent",
        },
        "storage": {
            "media_bytes": sum(r.media_bytes for r in with_events),
            "media_files": sum(r.media_files for r in with_events),
            "render_bytes": sum(r.render_bytes for r in with_events),
            "render_files": sum(r.render_files for r in with_events),
            "gb_per_accepted": round(per_accepted_media / 1e9, 3) if per_accepted_media else None,
            "gb_per_accepted_direct": round(per_accepted_media_direct / 1e9, 3) if per_accepted_media_direct else None,
            "target_per_day": target_per_day,
            "target_per_day_source": target_per_day_source,
            **_storage_projection(
                projects_dir,
                per_accepted_media,
                (sum(r.media_bytes for r in with_events) / window_days / 1e9) if window_days else None,
                target_per_day,
            ),
        },
        "rework": {
            "stages_current": sum(r.stages_current for r in with_events),
            "stages_archived": sum(r.stages_archived for r in with_events),
            "versioning_rate": round(
                sum(r.stages_archived for r in with_events)
                / max(1, sum(r.stages_current + r.stages_archived for r in with_events)),
                3,
            ),
            "note": "history contains protocol transitions (in_progress->completed). This is versioning, not waste.",
        },
        "measurement_gaps": [
            "failure_kind / request_fingerprint / cost_source were added on 2026-12-08; "
            "events written before that report them as 'unrecorded'. Coverage is shown above.",
            "events carry no prompt/model params: cache-hit potential cannot be measured from events",
            "agent inference tokens are not recorded anywhere in projects/",
            "cost_usd==0 on remote providers is still ambiguous where cost_source is 'unreported'",
        ],
        "projects": [asdict(r) for r in reports],
    }


# --------------------------------------------------------------------------
# markdown
# --------------------------------------------------------------------------

def render_markdown(report: dict[str, Any], include_probes: bool) -> str:
    w, c, t = report["window"], report["counts"], report["time"]
    tp, tools, cost, storage = report["throughput"], report["tools"], report["cost"], report["storage"]
    ledger = report.get("acceptance_ledger") or {}
    a_cal = report.get("a_caliber") or {}
    calls_title = report.get("calls_per_title") or {}
    waste_calls = calls_title.get("waste_calls") or {}
    transitions = report.get("checkpoint_transitions") or {}
    cap_block = report.get("cap") or {}
    cap_window = cap_block.get("window") or {}
    cap_human = cap_block.get("human_capacity") or {}
    cap_revision = cap_block.get("revision") or {}
    split = report.get("pipeline_split") or {}
    tool_cal = report.get("tool_hours_calibers") or {}

    def fmt(value: Any, suffix: str = "") -> str:
        return "n/a" if value is None else f"{value}{suffix}"

    def pct(value: Optional[float]) -> str:
        return "n/a" if value is None else f"{round(value * 100, 2)}%"

    # --- CARD-T20: the cap formula, stated up front -----------------------
    cap_threshold = cap_block.get("target_per_day")
    cap_threshold_label = (
        f"{cap_threshold:g}" if isinstance(cap_threshold, (int, float)) else cap_threshold
    )
    if cap_block.get("capped") is True:
        cap_banner = (
            f"⚠ **需重新封顶**：T = {fmt(cap_block.get('T'))} accepted/天 "
            f"< {cap_threshold_label} accepted/天 → 建议目标 "
            f"{fmt(cap_block.get('suggested_target'))} accepted/天。"
            "目标变更需用户拍板（decision_log category=throughput_target），脚本不自动改。"
        )
    elif cap_block.get("capped") is False:
        cap_banner = (
            f"封顶未触发：T = {fmt(cap_block.get('T'))} accepted/天 ≥ {cap_threshold_label} accepted/天。"
        )
    else:
        cap_banner = "封顶判定不可用（窗口内没有可测数据，capped 未知）。"

    cap_lines = [
        "## 封顶算式（CARD-T20，PRD §3.5）",
        "",
        cap_banner,
        "",
        "| 量 | 值 | 口径与来源 |",
        "|---|---|---|",
        f"| C 并发会话数 | {fmt(cap_block.get('C'))} | {cap_block.get('C_note')} |",
        f"| u 单会话活跃比例 | {pct(cap_block.get('u'))} | {cap_block.get('u_note')} |",
        f"| u（实测，与 A 同人口） | {pct(cap_block.get('u_measured_accepted_population'))} | "
        f"{cap_block.get('u_measured_accepted_population_note')}；"
        f"{cap_block.get('u_population_note')} |",
        f"| u（诊断）全活动并集利用率 | {pct(cap_block.get('u_measured_union'))} | "
        f"{cap_block.get('u_measured_union_note')} |",
        f"| A 每部串行墙钟工时 | {fmt(cap_block.get('A'), ' h')} | "
        f"{cap_block.get('A_caliber')}；来源 {cap_block.get('A_source')} |",
        f"| T = C × u × 24 / A | {fmt(cap_block.get('T'))} accepted/天 | "
        f"封顶算式（阈值 {cap_threshold_label}，PRD §3.5 / §6.1） |",
        f"| capped = (T < {cap_threshold_label}) | {cap_block.get('capped')} | 判定 |",
        f"| 窗口 | {cap_window.get('id')} | {cap_window.get('note')} |",
        f"| 人审容量（5 门 / 9 门） | "
        f"{fmt((cap_human.get('five_gates') or {}).get('capacity_per_day'))} / "
        f"{fmt((cap_human.get('nine_gates') or {}).get('capacity_per_day'))} 部/天 | "
        f"{cap_block.get('suggested_human_capacity_basis')} |",
        f"| 建议目标 | {fmt(cap_block.get('suggested_target'))} accepted/天 | "
        f"{cap_block.get('suggested_target_reason')} |",
        f"| 配额容量 | n/a（不参与取最小值） | {cap_block.get('suggested_quota_note')} |",
        f"| 修订建议账本 | {cap_revision.get('path', '.state/cap/revisions.jsonl')} | "
        f"append-only，同 (C,u,A,T,window) 幂等；本次："
        f"{'已追加' if cap_revision.get('appended') else cap_revision.get('reason', '未记录')} |",
        "",
        f"> {cap_block.get('note')}",
        "",
        f"> u 是**假设值**，不是实测值：{cap_block.get('u_fold_formula')}",
        "",
        f"> {cap_block.get('u_population_rule')}",
    ]

    # --- PRD §9.6-3: pipeline split ---------------------------------------
    split_lines = [
        "## 按流水线分列 accepted/天（PRD §9.6-3）",
        "",
        "| 流水线 | accepted | production | accepted/天 | production/天 |",
        "|---|---|---|---|---|",
    ]
    for bucket in split.get("buckets") or []:
        split_lines.append(
            f"| {bucket['label']} | {bucket['accepted']} | {bucket['production']} | "
            f"{fmt(bucket['accepted_per_day'])} | {fmt(bucket['production_per_day'])} |"
        )
    split_totals = split.get("totals") or {}
    split_lines += [
        f"| 合计 | {split_totals.get('accepted')} | {split_totals.get('production')} | "
        f"{fmt(split_totals.get('accepted_per_day'))} | "
        f"{fmt(split_totals.get('production_per_day'))} |",
        "",
        f"> {split.get('totals_note')}。{split.get('definition')}",
        "",
        f"> {split.get('population_note')}",
    ]

    # --- PRD §6.1: tool hours in two calibers ------------------------------
    tool_lines = [
        "## 工具工时两口径（PRD §6.1）",
        "",
        "| 口径 | 值 | 说明 |",
        "|---|---|---|",
        f"| 全量口径 `tool_ok_hours_per_accepted_full`（**验收口径**） | "
        f"{fmt(tool_cal.get('tool_ok_hours_per_accepted_full'), ' h')} | "
        f"{tool_cal.get('definition_full')} |",
        f"| accepted-only 口径 `tool_ok_hours_per_accepted_accepted_only`（仅参考） | "
        f"{fmt(tool_cal.get('tool_ok_hours_per_accepted_accepted_only'), ' h')} | "
        f"{tool_cal.get('definition_accepted_only')} |",
        f"| 分母 accepted | {tool_cal.get('accepted_denominator')} | 报告顶部的 accepted 计数 |",
        f"| 成功工具工时合计（全量 / accepted-only） | "
        f"{fmt(tool_cal.get('tool_ok_hours_total_all_projects'), ' h')} / "
        f"{fmt(tool_cal.get('tool_ok_hours_total_accepted_only'), ' h')} | |",
        "",
        f"> {tool_cal.get('note')}",
    ]
    if tool_cal.get("caveat"):
        tool_lines += ["", f"> ⚠ {tool_cal.get('caveat')}"]

    lines = [
        "# OpenMontage throughput baseline",
        "",
        f"Window: {w['first_event']} -> {w['last_event']} ({w['days']} days)",
        "",
    ]
    lines += cap_lines
    lines += [
        "",
        "## Output",
        "",
        "| metric | value |",
        "|---|---|",
        f"| projects (total / with events) | {c['projects_total']} / {c['projects_with_events']} |",
        f"| projects with render | {c['projects_with_render']} |",
        f"| accepted (predicate) | {c['accepted']} |",
        f"| production (accepted minus probes) | {c['production']} |",
        f"| accepted / day | {fmt(tp['accepted_per_day'])} (canonical: {tp.get('canonical_window')} window; "
        f"{split.get('totals_note', '合计值，勿当作 14/天 目标的达成度')}) |",
        f"| production / day | {fmt(tp['production_per_day'])} (canonical: {tp.get('canonical_window')} window) |",
        f"| accepted / day (event window) | {fmt(tp.get('accepted_per_day_event_window'))} |",
        f"| production / day (event window) | {fmt(tp.get('production_per_day_event_window'))} |",
        f"| active hours per accepted | {fmt(tp['active_hours_per_accepted'], ' h')} |",
        f"| successful tool hours per accepted | 见下方「工具工时两口径」"
        f"（验收口径 = {fmt(tool_cal.get('tool_ok_hours_per_accepted_full'), ' h')}） |",
        "",
    ]
    lines += split_lines
    lines += [
        "",
        *tool_lines,
        "",
        "## S4 calibers (CARD-T13a)",
        "",
        "| metric | value |",
        "|---|---|",
        f"| A sum caliber, hours per accepted | {fmt(a_cal.get('sum_hours_per_accepted'), ' h')} "
        f"(target <= {a_cal.get('target_hours_per_accepted')} h) |",
        f"| A legacy union caliber, hours per accepted | {fmt(a_cal.get('union_hours_per_accepted'), ' h')} |",
        f"| A caliber delta (sum - union) | {fmt(a_cal.get('delta_hours_per_accepted'), ' h')} |",
        f"| A window | {a_cal.get('window_basis')} "
        f"({a_cal.get('window_start')} -> {a_cal.get('window_end')}) |",
        f"| A within window, hours per accepted | "
        f"{fmt((a_cal.get('within_window') or {}).get('sum_hours_per_accepted'), ' h')} |",
        f"| calls per accepted title (depth-0 finished, reference only) | "
        f"{fmt(calls_title.get('calls_per_accepted'))} "
        f"(reference only — not an acceptance verdict; reference target <= "
        f"{(calls_title.get('calls_target_reference') or {}).get('target_calls_per_accepted')}) |",
        f"| accepted population (total / probe / production) | "
        f"{waste_calls.get('titles_total')} / {waste_calls.get('probe_titles')} / "
        f"{waste_calls.get('production_titles')} |",
        f"| orchestration waste calls per accepted (target <= "
        f"{waste_calls.get('target_waste_per_accepted')}) | "
        f"{fmt(waste_calls.get('waste_per_accepted'))} "
        f"(headline: includes probes, report only; "
        f"headline meets target: {'yes' if waste_calls.get('headline_meets_target') else 'no'}; "
        f"headline includes {waste_calls.get('probe_titles')} probe title(s)) |",
        f"| orchestration waste calls per accepted, production (acceptance = production) | "
        f"{fmt((waste_calls.get('production') or {}).get('waste_per_accepted'))} "
        f"(meets target: {'yes' if waste_calls.get('production_meets_target') else 'no'}) |",
        f"| orchestration waste calls per accepted, series / standalone | "
        f"{fmt((waste_calls.get('series') or {}).get('waste_per_accepted'))} / "
        f"{fmt((waste_calls.get('standalone') or {}).get('waste_per_accepted'))} |",
        f"| asset calls (first-time output paths) | {fmt(waste_calls.get('asset_calls'))} |",
        f"| orchestration waste calls (total) | {fmt(waste_calls.get('waste'))} |",
        f"| calls per title, median / p90 / max | "
        f"{fmt((calls_title.get('distribution') or {}).get('median'))} / "
        f"{fmt((calls_title.get('distribution') or {}).get('p90'))} / "
        f"{fmt((calls_title.get('distribution') or {}).get('max'))} |",
        f"| calls per title, series / standalone | "
        f"{fmt((calls_title.get('series') or {}).get('calls_per_title'))} / "
        f"{fmt((calls_title.get('standalone') or {}).get('calls_per_title'))} |",
        f"| calls per output, all projects (waste) | "
        f"{fmt((calls_title.get('waste') or {}).get('calls_per_output_all'))} |",
        f"| checkpoint transitions protocol / failure / rewrite | "
        f"{(transitions.get('counts') or {}).get('protocol')} / "
        f"{(transitions.get('counts') or {}).get('failure')} / "
        f"{(transitions.get('counts') or {}).get('rewrite')} |",
        f"| non-protocol rewrite rate | {pct(transitions.get('rewrite_rate'))} "
        f"(target <= {pct(transitions.get('target_rewrite_rate'))}) |",
        "",
        "## Acceptance ledger",
        "",
        "| metric | value |",
        "|---|---|",
        f"| ledger | {ledger.get('path')} |",
        f"| present | {ledger.get('present')} |",
        f"| entries | {ledger.get('entries')} |",
        f"| ledger complete | {ledger.get('ledger_complete')} |",
        f"| missing in ledger (terminal, non-probe) | {len(ledger.get('missing_in_ledger') or [])} |",
        f"| pending accept (still in production) | {len(ledger.get('pending_accept') or [])} |",
        f"| unknown finality (blocks) | {len(ledger.get('unknown_finality') or [])} |",
        f"| probes not in ledger | {len(ledger.get('probe_not_ledgered') or [])} |",
        f"| project id mismatch | {len(ledger.get('project_id_mismatch') or [])} |",
        f"| accepted (lineage-deduplicated, frozen) | {c['accepted']} |",
        f"| accepted deliverables | {c.get('accepted_deliverables')} |",
        f"| accepted window (canonical) | {report['definitions'].get('accepted_window')} |",
        f"| accepted window days | {report['window'].get('accepted_window_days')} |",
        f"| metric population | {report['metric_population']['name']} "
        f"({report['metric_population']['size']}) |",
        f"| predicate version | {ledger.get('predicate_version')} |",
        f"| probe version | {ledger.get('probe_version')} |",
        f"| accepted source | {report['definitions'].get('accepted_source')} |",
        f"| accepted without disk state | {len(ledger.get('accepted_without_disk_state') or [])} |",
        f"| torn tail tolerated | {ledger.get('torn_tail')} |",
        f"| duplicate idempotency keys | {ledger.get('duplicate_keys')} |",
        f"| repairs recorded | {len(ledger.get('repair_log') or [])} |",
        f"| note | {ledger.get('note')} |",
        "",
        "## Where the time goes",
        "",
        "| metric | value |",
        "|---|---|",
        f"| active hours (union of sessions) | {fmt(t['active_hours_union'], ' h')} |",
        f"| active hours (sum, overlaps double-counted) | {fmt(t['active_hours_sum'], ' h')} |",
        f"| tool hours (ok / fail / unknown) | {fmt(t['tool_ok_hours'])} / {fmt(t['tool_fail_hours'])} / "
        f"{fmt(t['tool_unknown_hours'])} |",
        f"| utilization (union / calendar) | {pct(t['utilization_union'])} |",
        f"| tool share of active | {pct(t['tool_share_of_active'])} |",
        f"| tool share of calendar | {pct(t['tool_share_of_calendar'])} |",
        f"| sessions / avg session | {t['sessions']} / {fmt(t['avg_session_minutes'], ' min')} |",
        "",
        "## Reliability",
        "",
        "| metric | value |",
        "|---|---|",
        f"| finished / errored / unknown / unfinished (depth 0) | {tools['calls_finished']} / "
        f"{tools['calls_errored']} / {tools['calls_unknown']} / {tools['calls_unfinished']} |",
        f"| nested calls excluded (depth >= 1) | {tools['calls_nested']} |",
        f"| failures (finished=false + errored) | {tools['failures']} "
        f"({pct(tools['failure_rate'])}) |",
        f"| failure-kind rows (equals failures by construction) | {tools['failure_kind_total']} |",
        f"| ok + failed + unknown == finished | "
        f"{'yes' if tools['partition_consistent'] else 'NO'} |",
        f"| path reuse (upper bound) | {tools['path_reuse_starts']} |",
        f"| confirmed duplicate jobs | {tools['confirmed_duplicate_jobs']} "
        f"(ledger present in {tools['projects_with_job_ledger']} projects) |",
        f"| calls with request fingerprint | {tools['calls_with_fingerprint']} "
        f"({pct(tools['fingerprint_coverage'])}) |",
        f"| fingerprint reuse (path-identical, upper bound) | {tools['fingerprint_reuse_starts']} |",
        f"| failure kinds | {_format_counts(tools['failure_kinds'])} |",
        "",
        "## Cost and storage",
        "",
        "| metric | value |",
        "|---|---|",
        f"| reported cost | ${cost['usd_reported']} |",
        f"| cost coverage | {pct(cost['cost_coverage'])} of finished calls report >0 |",
        f"| cost sources | {_format_counts(cost.get('by_source') or {})} |",
        f"| cost per accepted (all spend / accepted) | {fmt(cost['usd_per_accepted'])} |",
        f"| cost per accepted (accepted projects only) | {fmt(cost['usd_per_accepted_direct'])} |",
        f"| media | {storage['media_files']} files / {round(storage['media_bytes'] / 1e9, 2)} GB |",
        f"| GB per accepted (all media / accepted) | {fmt(storage['gb_per_accepted'])} |",
        f"| GB per accepted (accepted projects only) | {fmt(storage['gb_per_accepted_direct'])} |",
        f"| disk free | {fmt(storage.get('disk_free_gb'), ' GB')} |",
        f"| days until full at current rate | {fmt(storage.get('days_until_full_current'))} |",
        f"| days until full at target rate | {fmt(storage.get('days_until_full_target'))} |",
        f"| target rate used | {storage.get('target_per_day')}/day "
        f"(source: {storage.get('target_per_day_source')}) |",
        "",
        "## Versioning",
        "",
        f"| current / archived stage versions | {report['rework']['stages_current']} / {report['rework']['stages_archived']} |",
        f"| versioning rate | {pct(report['rework']['versioning_rate'])} |",
        f"| note | {report['rework']['note']} |",
        "",
        "## Top tools by time",
        "",
        "| tool | calls | failures | hours | fail hours |",
        "|---|---|---|---|---|",
    ]
    for name, row in list(tools["by_tool"].items())[:15]:
        lines.append(
            f"| {name} | {row['calls']} | {row['failures']} | {round(row['seconds'] / 3600, 2)} | "
            f"{round(row['fail_seconds'] / 3600, 2)} |"
        )

    lines += ["", "## Projects", "", "| project | pipeline | accepted | production | active h | tool ok h | calls | fail |", "|---|---|---|---|---|---|---|---|"]
    rows = [p for p in report["projects"] if p["has_events"]]
    if not include_probes:
        rows = [p for p in rows if p["probe_pattern"] is None]
    for p in sorted(rows, key=lambda r: -r["active_seconds"]):
        lines.append(
            f"| {p['project_id']} | {p['pipeline_type']} | {p['accepted']} | {p['production']} | "
            f"{round(p['active_seconds'] / 3600, 2)} | {round(p['tool_ok_seconds'] / 3600, 2)} | "
            f"{p['calls_finished']} | {p['calls_failed']} |"
        )

    lines += ["", "## Measurement gaps (not estimated)", ""]
    lines += [f"- {gap}" for gap in report["measurement_gaps"]]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--projects-dir", default="projects", help="projects directory (default: projects)")
    parser.add_argument("--session-gap-min", type=float, default=30.0, help="quiet gap that ends a session")
    parser.add_argument("--probe-pattern", default=",".join(DEFAULT_PROBE_PATTERNS),
                        help="comma-separated fnmatch patterns for smoke tests/probes")
    parser.add_argument("--include-probes", action="store_true", help="include probe projects in the markdown table")
    parser.add_argument("--target-per-day", type=float, default=DEFAULT_TARGET_PER_DAY,
                        help=(
                            "output rate used only for the storage projection "
                            "(default: 14（PRD §6.1 目标）)"
                        ))
    parser.add_argument("--concurrency", type=int, default=cap.DEFAULT_CONCURRENCY,
                        help=(
                            "并发会话数 C（封顶算式的配置值；"
                            f"default: {cap.DEFAULT_CONCURRENCY} = PRD §3.4 的目标配置）"
                        ))
    parser.add_argument("--session-utilization", type=float, default=None,
                        help=(
                            "单会话活跃比例 u 的假设值（覆盖折算结果；"
                            "默认由实测并集利用率按各会话均匀活跃假设折算）"
                        ))
    parser.add_argument("--revisions-out", default=str(cap.default_revisions_path()),
                        help=(
                            "封顶修订建议账本路径（append-only；"
                            "default: .state/cap/revisions.jsonl）"
                        ))
    parser.add_argument("--json-out", help="write the full report as JSON to this path")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        # The notes below are Chinese; a redirected stderr must not land as
        # mojibake (the console code page is not UTF-8 on Windows).
        sys.stderr.reconfigure(encoding="utf-8")

    projects_dir = Path(args.projects_dir)
    if not projects_dir.is_dir():
        print(f"no such directory: {projects_dir}", file=sys.stderr)
        return 2

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    target_source = (
        "cli"
        if any(arg == "--target-per-day" or arg.startswith("--target-per-day=") for arg in raw_argv)
        else "default"
    )

    probes = tuple(p.strip() for p in args.probe_pattern.split(",") if p.strip())
    try:
        report = build_report(
            projects_dir,
            args.session_gap_min,
            probes,
            args.target_per_day,
            target_source,
            args.concurrency,
            args.session_utilization,
        )
    except LedgerCorruptError as exc:
        # Fail loudly: the ledger is the frozen acceptance history. Falling
        # back to a disk scan would silently rewrite it (CARD-T04).
        print(f"acceptance ledger is corrupt: {exc}", file=sys.stderr)
        print(
            "refusing to fall back to a disk scan - repair or remove the ledger "
            "explicitly, then re-run.",
            file=sys.stderr,
        )
        return 3

    ledger = report.get("acceptance_ledger") or {}
    ledger_present = bool(ledger.get("present"))
    ledger_complete = ledger.get("ledger_complete")

    # P2-6: the exit code for "nothing to measure" does not depend on whether
    # a ledger exists.
    if not report["counts"]["projects_with_events"]:
        print("no events found; nothing to measure", file=sys.stderr)
        return 2

    if not ledger_present:
        print(
            "NOTE: no acceptance ledger at "
            f"{ledger.get('path')} - accepted is counted by disk scan (legacy). "
            "账本从新项目开始累积；历史基线为文档值（PRD §1.2，不做历史回填）。",
            file=sys.stderr,
        )
    elif not ledger_complete:
        missing = ledger.get("missing_in_ledger") or []
        pending = ledger.get("pending_accept") or []
        unknown = ledger.get("unknown_finality") or []
        print(
            "acceptance ledger is incomplete: "
            f"{len(missing)} terminal, non-probe project(s) satisfy accepted-v1 "
            "on disk but are not in the ledger. accepted_per_day is reported as null.",
            file=sys.stderr,
        )
        if missing:
            print(f"missing in ledger: {', '.join(missing[:20])}", file=sys.stderr)
        if unknown:
            print(
                f"{len(unknown)} project(s) have an unknown acceptance finality "
                "(no pipeline type / unloadable manifest) and block the report: "
                f"{', '.join(unknown[:20])}",
                file=sys.stderr,
            )
        if pending:
            print(
                f"{len(pending)} project(s) are still in production "
                "(publish pending) and do not block the report.",
                file=sys.stderr,
            )
        if not ledger.get("entries"):
            print("the ledger is empty - nothing has been frozen yet.", file=sys.stderr)
        print(
            "账本从新项目开始累积；历史基线为文档值（PRD §1.2，不做历史回填）。"
            "单项目验收用 `om accept <project>`。",
            file=sys.stderr,
        )

    # --- CARD-T20: the cap formula decides, and a capped run files a
    # revision *suggestion* (append-only). The suggestion is a ledger, not an
    # authorisation: the target itself is never touched by this script.
    cap_block = report.get("cap") or {}
    if cap_block.get("capped") is True:
        revision_record = cap.revision_record(cap_block)
        outcome = cap.record_revision(Path(args.revisions_out), revision_record)
        cap_block["revision"] = {**outcome, "record": revision_record}
        print(
            "NOTE: 封顶触发（CARD-T20）：T = "
            f"{cap_block.get('T')} accepted/天 < {cap_block.get('target_per_day'):g} "
            f"—— 需重新封顶，建议目标 {cap_block.get('suggested_target')} accepted/天。"
            "目标变更需用户拍板（decision_log category=throughput_target），脚本不自动改。"
            f"修订建议已记入 {args.revisions_out}（{'已追加' if outcome.get('appended') else '已存在，未重复追加'}）。",
            file=sys.stderr,
        )
    else:
        cap_block["revision"] = {
            "appended": False,
            "path": args.revisions_out,
            "reason": (
                "capped=false，不追加"
                if cap_block.get("capped") is False
                else "判定不可用（capped 未知），不追加"
            ),
        }

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(render_markdown(report, args.include_probes))
    if ledger_present and not ledger_complete:
        # The report is printed (with null throughput) and the exit code says
        # "do not trust these numbers yet".
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())