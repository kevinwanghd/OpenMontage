"""Throughput metric primitives for the S4 baseline (CARD-T13a).

CARD-T13a exists because S4 could not be judged: the baseline measured a
union-based ``A``, never counted what a finished title costs in tool calls,
and had no way to tell a protocol checkpoint transition from real rework.
These three calibers are the ones S4 accepts against, so they live in one
module that the baseline script, the tests and the S4 cards share.

Calibers
--------

``A`` (每部串行墙钟工时, PRD §3.1)
    Per title: the sum of that title's session spans. The legacy number
    divided the *union* of every session by the accepted count, which pays for
    overlapping work only once. Both numbers are reported for the same
    population, so the delta on the same data is explainable.

每部调用数 (depth-0 finished)
    The finished depth-0 calls of the accepted titles themselves, divided by
    the accepted count. Consumption by titles that never got accepted answers a
    different question (failure rate / rework) and is reported separately.
    Since CARD-T14 this number is *reported only*: the acceptance caliber is
    the orchestration waste below.

编排浪费调用 (orchestration waste calls, CARD-T14 acceptance caliber)
    A depth-0 finished call is an *asset* when it succeeded, wrote a non-empty
    ``output_path`` and that path was not produced by an earlier call of the
    same project. Everything else is orchestration waste: failed calls,
    successful calls without an output, and successful calls that rewrote a
    path another call already produced. Waste per accepted title is what
    CARD-T14 is judged against; the total call count stays in the report as a
    reference number. The acceptance population is **production** (PRD v1.16):
    probes are excluded from the verdict and the probe-inclusive headline is
    reported only.

协议性转换 (protocol transitions)
    Checkpoint status transitions split into *protocol* (the forward path:
    ``in_progress->completed`` and ``awaiting_human->completed``), *failure*
    (the stage attempt ended in ``failed``) and *rewrite* (everything else).
    The rewrite rate is the CARD-T13 rework metric and must exclude the
    protocol path.

The targets below are PRD §6.1 numbers. They are read-only constants here:
changing a target is a PRD decision, not a code decision.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from lib.acceptance_ledger import normalize_ts

# --- PRD §6.1 targets (S4) -----------------------------------------------

#: 每部调用数 target: accepted 项目自身 depth-0 finished 调用数 / accepted.
#: Reference only since CARD-T14 — the acceptance caliber is the waste target.
TARGET_CALLS_PER_ACCEPTED = 12.0
#: 编排浪费调用 target: waste calls / accepted title. CARD-T14 acceptance.
TARGET_WASTE_CALLS_PER_ACCEPTED = 12.0
#: A target (每部串行墙钟工时), PRD §6.1.
TARGET_A_HOURS_PER_ACCEPTED = 1.40
#: 每 accepted 成功工具工时 target, PRD §6.1.
TARGET_TOOL_OK_HOURS_PER_ACCEPTED = 0.50
#: 非协议性重写率 target, PRD S4.
TARGET_REWRITE_RATE = 0.15

# --- transition taxonomy --------------------------------------------------

TRANSITION_KIND_PROTOCOL = "protocol"
TRANSITION_KIND_FAILURE = "failure"
TRANSITION_KIND_REWRITE = "rewrite"

#: The forward path of a stage. Every gated stage produces these; they are
#: versioning, not waste, so they are excluded from the rewrite rate.
PROTOCOL_TRANSITIONS: frozenset[tuple[str, str]] = frozenset({
    ("in_progress", "completed"),
    ("awaiting_human", "completed"),
})

PROTOCOL_TRANSITION_LABELS = tuple(
    f"{source}->{target}" for source, target in sorted(PROTOCOL_TRANSITIONS)
)


def classify_transition(source: str, target: str) -> str:
    """Classify one checkpoint status transition.

    protocol -> the stage moved forward along the normal path.
    failure  -> the attempt ended in ``failed``; a failure, not a rewrite.
    rewrite  -> everything else: a completed stage re-run, a failed stage
                redone to completion, a gate sent back. This is the metric
                CARD-T13 has to push down.
    """
    if (source, target) in PROTOCOL_TRANSITIONS:
        return TRANSITION_KIND_PROTOCOL
    if target == "failed":
        return TRANSITION_KIND_FAILURE
    return TRANSITION_KIND_REWRITE


# --- small helpers --------------------------------------------------------

def parse_ts(value: Any) -> Optional[datetime]:
    """Parse a timestamp into aware UTC (naive input is read as UTC)."""
    if not value:
        return None
    return normalize_ts(str(value))


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


#: The one definition of an asset call, quoted in every report.
ASSET_CALL_DEFINITION = (
    "asset_call = depth-0 finish 事件：success is True、output_path 为非空字符串，"
    "且该 output_path 在本项目内首次出现（按路径字符串去重）；"
    "其余 depth-0 finished 调用计入编排浪费（waste）"
)


def count_asset_calls(events: Iterable[dict[str, Any]]) -> int:
    """Count the depth-0 calls that produced a first-time asset.

    A call counts as an asset only when it finished successfully, wrote a
    non-empty ``output_path`` and that path was not already produced by an
    earlier call of the same project. Everything else — failures, successes
    without an output, and successes that rewrote an existing path — is
    orchestration waste.

    The de-duplication is per project: the caller passes the events of one
    project, so the same path in two different projects is two assets.
    """
    seen: set[str] = set()
    assets = 0
    for event in events:
        if event.get("event", "finish") != "finish":
            continue
        if event.get("depth") not in (None, 0):
            continue
        if event.get("success") is not True:
            continue
        path = event.get("output_path")
        if not isinstance(path, str) or not path:
            continue
        if path in seen:
            continue
        seen.add(path)
        assets += 1
    return assets


def session_spans(times: list[datetime], gap_seconds: float) -> list[tuple[datetime, datetime]]:
    """Split sorted timestamps into sessions; a session ends after a quiet gap."""
    if not times:
        return []
    spans: list[tuple[datetime, datetime]] = []
    start = prev = times[0]
    for ts in times[1:]:
        if (ts - prev).total_seconds() > gap_seconds:
            spans.append((start, prev))
            start = ts
        prev = ts
    spans.append((start, prev))
    return spans


def merge_spans(spans: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """Union of intervals so concurrent titles are not double counted."""
    ordered = sorted(spans)
    if not ordered:
        return []
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def span_seconds(spans: Iterable[tuple[datetime, datetime]]) -> float:
    return sum((end - start).total_seconds() for start, end in spans)


def _clip_spans(
    spans: Iterable[tuple[datetime, datetime]],
    window: Optional[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not window or window[0] is None or window[1] is None:
        return list(spans)
    start, end = window
    clipped: list[tuple[datetime, datetime]] = []
    for span_start, span_end in spans:
        low = max(span_start, start)
        high = min(span_end, end)
        if high > low:
            clipped.append((low, high))
    return clipped


def union_utilization(
    spans: Iterable[tuple[datetime, datetime]],
    window: Optional[tuple[datetime, datetime]],
) -> Optional[float]:
    """并集利用率：窗口内被会话占用的时间占窗口的比例。

    The spans are clipped to the window first, so the number always speaks
    about *one* window (the ledger window when a ledger exists, the event
    window otherwise). Mixing a window-scoped utilization with a
    window-less A is how a capacity formula starts lying.
    """
    if not window or window[0] is None or window[1] is None:
        return None
    seconds = (window[1] - window[0]).total_seconds()
    if seconds <= 0:
        return None
    clipped = _clip_spans(spans, window)
    return span_seconds(clipped) / seconds


def _percentile(values: list[float], quantile: float) -> Optional[float]:
    """Nearest-rank percentile; ``None`` for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = min(len(ordered) - 1, max(0, int(round(quantile * (len(ordered) - 1)))))
    return ordered[index]


def _distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"min": None, "median": None, "p90": None, "max": None, "mean": None}
    return {
        "min": round(min(values), 4),
        "median": round(statistics.median(values), 4),
        "p90": round(_percentile(values, 0.9) or 0.0, 4),
        "max": round(max(values), 4),
        "mean": round(statistics.fmean(values), 4),
    }


# --- title window ---------------------------------------------------------

@dataclass(frozen=True)
class TitleWindow:
    """One accepted title: its sessions, its tool calls and its lineage."""

    project_id: str
    spans: tuple[tuple[datetime, datetime], ...] = ()
    calls_finished: int = 0
    asset_calls: int = 0
    series_root: Optional[str] = None
    series_size: int = 1
    is_probe: bool = False

    @property
    def is_series(self) -> bool:
        """True when the title belongs to a lineage with more than one title."""
        return self.series_size > 1

    @property
    def a_seconds(self) -> float:
        """A for this title: the sum of its session spans."""
        return span_seconds(self.spans)


def project_session_spans(
    project_dir: Path,
    gap_seconds: float,
) -> list[tuple[datetime, datetime]]:
    """Session spans of one project, from its event log."""
    events = read_jsonl(project_dir / "events.jsonl")
    times = sorted(t for t in (parse_ts(e.get("ts", "")) for e in events) if t)
    return session_spans(times, gap_seconds)


# --- A caliber ------------------------------------------------------------

def a_caliber(
    titles: list[TitleWindow],
    *,
    gap_minutes: float,
    window: Optional[tuple[datetime, datetime]] = None,
    window_basis: str = "event",
) -> dict[str, Any]:
    """A (每部串行墙钟工时) for a population of accepted titles.

    ``sum_hours_per_accepted`` is the PRD §3.1 caliber: every session of a
    title is counted, sessions of different titles are never merged.
    ``union_hours_per_accepted`` is the legacy caliber: all sessions are
    merged first, so overlapping titles are paid for once. The delta between
    them is exactly the overlap the sum caliber charges for.
    """
    count = len(titles)
    per_title = [t.a_seconds / 3600.0 for t in titles]
    all_spans = [span for t in titles for span in t.spans]
    union_seconds = span_seconds(merge_spans(all_spans))
    sum_seconds = sum(t.a_seconds for t in titles)

    clipped_per_title: list[float] = []
    for title in titles:
        clipped = _clip_spans(title.spans, window)
        clipped_per_title.append(span_seconds(clipped) / 3600.0)

    sum_per_accepted = round(statistics.fmean(per_title), 4) if per_title else None
    union_per_accepted = round(union_seconds / count / 3600.0, 4) if count else None
    delta = (
        round(sum_per_accepted - union_per_accepted, 4)
        if sum_per_accepted is not None and union_per_accepted is not None
        else None
    )

    return {
        "definition": "A = 每部作品的流水线墙钟工时：该作品所有会话时长之和（串行口径，不做并集）",
        "legacy_definition": "union caliber: 所有作品会话先取并集再除以 accepted（重叠只算一次）",
        "session_gap_minutes": gap_minutes,
        "population": "accepted lineage representatives that still have disk state",
        "population_size": count,
        "window_basis": window_basis,
        "window_start": window[0].isoformat() if window and window[0] else None,
        "window_end": window[1].isoformat() if window and window[1] else None,
        "sum_hours_per_accepted": sum_per_accepted,
        "sum_hours_total": round(sum_seconds / 3600.0, 2),
        "union_hours_total": round(union_seconds / 3600.0, 2),
        "union_hours_per_accepted": union_per_accepted,
        "delta_hours_per_accepted": delta,
        "delta_explanation": (
            "sum - union = 跨作品重叠的会话时长；单会话基线（重叠约等于 0）下两者近似相等，"
            "差值即被并集口径合并掉的部分"
        ),
        "target_hours_per_accepted": TARGET_A_HOURS_PER_ACCEPTED,
        "meets_target": (
            sum_per_accepted is not None
            and sum_per_accepted <= TARGET_A_HOURS_PER_ACCEPTED
        ),
        "distribution_hours": _distribution(per_title),
        "within_window": {
            "definition": "每个作品的会话裁剪到 accepted 窗口后求和（窗口口径与吞吐窗口一致）",
            "sum_hours_per_accepted": (
                round(statistics.fmean(clipped_per_title), 4) if clipped_per_title else None
            ),
            # The population total behind the mean above. CARD-T20 needs it:
            # the cap formula's u must be measured on the *same* population as
            # A, and a utilization is that population's total active time
            # divided by the window.
            "sum_hours_total": (
                round(sum(clipped_per_title), 4) if clipped_per_title else None
            ),
            "titles_clipped": sum(
                1 for title in titles
                if _clip_spans(title.spans, window) != list(title.spans)
            ),
        },
        "titles": [
            {
                "project_id": title.project_id,
                "a_hours": round(title.a_seconds / 3600.0, 4),
                "sessions": len(title.spans),
                "calls_finished": title.calls_finished,
                "series_root": title.series_root,
                "series_size": title.series_size,
                "is_probe": title.is_probe,
            }
            for title in titles
        ],
    }


# --- calls per title ------------------------------------------------------

def calls_per_title(
    titles: list[TitleWindow],
    *,
    accepted_count: int,
    all_projects_calls: int = 0,
) -> dict[str, Any]:
    """每部调用数 (depth-0 finished) and 编排浪费调用 for the accepted titles.

    ``calls_per_accepted`` is the *reference* number: the finished depth-0
    calls of the accepted titles themselves. Since CARD-T14 it is reported but
    no longer decides acceptance — the historical review showed it is
    structurally unreachable under the current shot shape (optimistic
    estimate 13.0).

    ``waste_calls`` is the CARD-T14 acceptance caliber: the finished depth-0
    calls of the accepted titles minus the calls that produced a first-time
    asset. ``waste.calls_per_output_all`` stays what it always was: the calls
    burned by titles that never got accepted, which belongs to the failure /
    rework metrics instead.

    The acceptance population is **production** (PRD v1.16): the top-level
    ``meets_target`` is decided by the production bucket's waste, and
    ``acceptance_population`` names that population. A probe-heavy population
    dilutes the headline average, so the headline number (accepted titles,
    probes included) is kept for reporting only and carries
    ``headline_scope: "includes_probes_report_only"``. An empty production
    bucket is not a pass: an unmeasured caliber never reads as met.
    """
    count = len(titles)
    calls = sum(t.calls_finished for t in titles)
    asset_calls = sum(t.asset_calls for t in titles)
    waste = calls - asset_calls
    per_title = [float(t.calls_finished) for t in titles]

    def _bucket(rows: list[TitleWindow]) -> dict[str, Any]:
        bucket_calls = sum(r.calls_finished for r in rows)
        bucket_assets = sum(r.asset_calls for r in rows)
        bucket_waste = bucket_calls - bucket_assets
        return {
            "titles": len(rows),
            "calls": bucket_calls,
            "calls_per_title": (
                round(bucket_calls / len(rows), 2) if rows else None
            ),
            "asset_calls": bucket_assets,
            "waste": bucket_waste,
            "waste_per_accepted": (
                round(bucket_waste / len(rows), 2) if rows else None
            ),
        }

    per_accepted = round(calls / count, 2) if count else None
    waste_per_accepted = round(waste / count, 2) if count else None
    production_bucket = _bucket([t for t in titles if not t.is_probe])
    series_bucket = _bucket([t for t in titles if t.is_series])
    standalone_bucket = _bucket([t for t in titles if not t.is_series])
    probe_titles = sum(1 for t in titles if t.is_probe)
    production_titles = production_bucket["titles"]
    production_waste_per_accepted = production_bucket["waste_per_accepted"]
    # No production title means the production caliber was never measured:
    # it is *not* a pass.
    production_meets_target = (
        production_waste_per_accepted is not None
        and production_waste_per_accepted <= TARGET_WASTE_CALLS_PER_ACCEPTED
    )
    return {
        "definition": "accepted 项目自身 depth-0 finished 调用数 / accepted（不含失败项目消耗）",
        "accepted": accepted_count,
        "accepted_with_disk_state": count,
        "calls": calls,
        "calls_per_accepted": per_accepted,
        # CARD-T14: the acceptance caliber is the orchestration waste. The
        # total call count keeps a reference field, never the verdict.
        # The target of the *total* call count lives in
        # ``calls_target_reference`` only, so a reader can never pair the
        # headline total with a target and read a verdict out of it.
        # PRD v1.16: the acceptance population is production. The headline
        # average (accepted titles, probes included) is reported only.
        "meets_target": production_meets_target,
        "meets_target_caliber": "orchestration_waste",
        "acceptance_population": "production",
        "calls_target_reference": {
            "target_calls_per_accepted": TARGET_CALLS_PER_ACCEPTED,
            "calls_per_accepted": per_accepted,
            "meets_target": (
                per_accepted is not None and per_accepted <= TARGET_CALLS_PER_ACCEPTED
            ),
            "note": "总调用数仅作参考（reference only），不作为 CARD-T14 验收口径；"
                    "验收看 waste_calls.meets_target（口径见 meets_target_caliber）",
        },
        "distribution": _distribution(per_title),
        "production": production_bucket,
        "series": series_bucket,
        "standalone": standalone_bucket,
        "waste_calls": {
            "definition": ASSET_CALL_DEFINITION,
            "asset_calls": asset_calls,
            "waste": waste,
            "waste_per_accepted": waste_per_accepted,
            "target_waste_per_accepted": TARGET_WASTE_CALLS_PER_ACCEPTED,
            # The verdict follows the acceptance population (production).
            "meets_target": production_meets_target,
            "meets_target_population": "production",
            # The headline number keeps the accepted population (probes
            # included); it is reported only and never decides acceptance.
            "headline_scope": "includes_probes_report_only",
            "headline_meets_target": (
                waste_per_accepted is not None
                and waste_per_accepted <= TARGET_WASTE_CALLS_PER_ACCEPTED
            ),
            # Population composition of the headline number: a probe-heavy
            # population dilutes the average, so the counts travel with it.
            "titles_total": count,
            "probe_titles": probe_titles,
            "production_titles": production_titles,
            "production_meets_target": production_meets_target,
            "production": dict(production_bucket),
            "series": dict(series_bucket),
            "standalone": dict(standalone_bucket),
        },
        "waste": {
            "definition": "所有作品（含失败项目）的 depth-0 finished 调用数 / accepted",
            "calls": all_projects_calls,
            "calls_per_output_all": (
                round(all_projects_calls / accepted_count, 2) if accepted_count else None
            ),
        },
        "titles": [
            {
                "project_id": title.project_id,
                "calls_finished": title.calls_finished,
                "asset_calls": title.asset_calls,
                "waste_calls": title.calls_finished - title.asset_calls,
                "series_root": title.series_root,
                "series_size": title.series_size,
                "is_probe": title.is_probe,
            }
            for title in titles
        ],
    }


# --- checkpoint transitions ----------------------------------------------

def _stage_versions(project_dir: Path) -> dict[str, list[tuple[float, str, str]]]:
    """Every recorded checkpoint version per stage, ordered by time.

    ``history/`` holds the superseded versions, the project root the current
    one. ``in_progress`` refreshes are never archived (they are progress
    heartbeats), so a stage's sequence is its real version history.
    """
    sources: list[Path] = []
    history_dir = project_dir / "history"
    if history_dir.is_dir():
        sources.extend(sorted(history_dir.glob("checkpoint_*.json")))
    sources.extend(sorted(project_dir.glob("checkpoint_*.json")))

    versions: dict[str, list[tuple[float, str, str]]] = {}
    for path in sources:
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        stage = str(data.get("stage") or "")
        status = str(data.get("status") or "")
        if not stage or not status:
            continue
        stamp = parse_ts(data.get("timestamp"))
        if stamp is not None:
            key = stamp.timestamp()
        else:
            try:
                key = path.stat().st_mtime
            except OSError:
                key = 0.0
        versions.setdefault(stage, []).append((key, status, path.name))
    for rows in versions.values():
        rows.sort(key=lambda row: (row[0], row[2]))
    return versions


def stage_transitions(project_dir: Path) -> list[dict[str, Any]]:
    """The status transitions of one project, reconstructed from its history."""
    transitions: list[dict[str, Any]] = []
    for stage, rows in _stage_versions(project_dir).items():
        for index in range(1, len(rows)):
            source, target = rows[index - 1][1], rows[index][1]
            transitions.append({
                "stage": stage,
                "from": source,
                "to": target,
                "kind": classify_transition(source, target),
            })
    return transitions


def checkpoint_transitions(
    project_dirs: Iterable[tuple[str, Path]],
) -> dict[str, Any]:
    """Protocol / failure / rewrite split over a population of projects.

    ``project_dirs`` is ``(project_id, path)`` pairs so the report can name the
    title a transition belongs to.
    """
    by_transition: dict[str, int] = {}
    counts = {TRANSITION_KIND_PROTOCOL: 0, TRANSITION_KIND_FAILURE: 0, TRANSITION_KIND_REWRITE: 0}
    titles: list[dict[str, Any]] = []
    for project_id, project_dir in project_dirs:
        transitions = stage_transitions(project_dir)
        title_counts = {TRANSITION_KIND_PROTOCOL: 0, TRANSITION_KIND_FAILURE: 0, TRANSITION_KIND_REWRITE: 0}
        for transition in transitions:
            kind = transition["kind"]
            counts[kind] += 1
            title_counts[kind] += 1
            label = f"{transition['from']}->{transition['to']}"
            by_transition[label] = by_transition.get(label, 0) + 1
        if transitions:
            titles.append({
                "project_id": project_id,
                "counts": title_counts,
                "transitions": transitions,
            })

    total = sum(counts.values())
    rewrite_rate = round(counts[TRANSITION_KIND_REWRITE] / total, 4) if total else None
    return {
        "definition": "checkpoint 状态转换按 protocol / failure / rewrite 分类；"
                      "protocol = in_progress->completed、awaiting_human->completed",
        "protocol_transitions": list(PROTOCOL_TRANSITION_LABELS),
        "counts": {
            "protocol": counts[TRANSITION_KIND_PROTOCOL],
            "failure": counts[TRANSITION_KIND_FAILURE],
            "rewrite": counts[TRANSITION_KIND_REWRITE],
            "total": total,
        },
        "by_transition": dict(sorted(by_transition.items(), key=lambda kv: -kv[1])),
        "rewrite_rate": rewrite_rate,
        "target_rewrite_rate": TARGET_REWRITE_RATE,
        "meets_target": (
            rewrite_rate is not None and rewrite_rate <= TARGET_REWRITE_RATE
        ),
        "titles": titles,
    }


__all__ = [
    "ASSET_CALL_DEFINITION",
    "PROTOCOL_TRANSITIONS",
    "PROTOCOL_TRANSITION_LABELS",
    "TARGET_A_HOURS_PER_ACCEPTED",
    "TARGET_CALLS_PER_ACCEPTED",
    "TARGET_REWRITE_RATE",
    "TARGET_TOOL_OK_HOURS_PER_ACCEPTED",
    "TARGET_WASTE_CALLS_PER_ACCEPTED",
    "TRANSITION_KIND_FAILURE",
    "TRANSITION_KIND_PROTOCOL",
    "TRANSITION_KIND_REWRITE",
    "TitleWindow",
    "a_caliber",
    "calls_per_title",
    "checkpoint_transitions",
    "classify_transition",
    "count_asset_calls",
    "merge_spans",
    "parse_ts",
    "project_session_spans",
    "read_json",
    "read_jsonl",
    "session_spans",
    "span_seconds",
    "stage_transitions",
]
