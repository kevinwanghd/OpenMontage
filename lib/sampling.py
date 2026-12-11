"""抽样审核器 — sampled audit of the review gates (CARD-T16).

What this module is
-------------------

A *sampling plan* decides which approval units a human reviews on a given day,
and this module is the only place that arithmetic lives. It is a local,
offline store plus arithmetic: no network call, no provider, no approval
decision. It records what was sampled, what was found and what the numbers
mean — a human (or a later gate) still decides whether anything is accepted.

The unit of sampling is the *approval unit*: one string that identifies one
thing a reviewer can approve, in practice ``"<project_id>:<stage>"``. The
interface knows nothing about T15b or any other producer of approval units:
it takes unit-id strings and returns unit-id strings.

The caliber (口径)
------------------

* **Sample size** — with ``U`` approval units in the population, the daily
  sample is ``min(U, max(4, ceil(5% × U)))``. The floor of 4 keeps a small
  population from being reviewed less than a handful of times; the cap of
  ``U`` keeps the plan honest when the population is tiny.
* **Certification round** — a stage accumulates ``n`` sampled-and-reviewed
  units per round. The certification target is ``n = 60``. Every transition of
  the full-inspection state (entering *or* leaving it) opens a new round: the
  samples taken before the transition describe a regime that no longer holds.
* **Defect** — only ``P0`` and ``P1`` findings count as defects. ``P2`` is
  recorded but never enters the defect rate or the miss rate.
* **Miss** — a defect that was *missed*: the record says the batch passed
  while the same record carries a P0/P1 finding.
* **Defect-rate upper bound** — rule of three: ``3 / n`` at 95% confidence.
  With a full round (``n = 60``) and zero defects this is exactly
  ``3/60 = 0.05`` (5%).
* **Miss rate** — ``missed P0/P1 instances / all P0/P1 instances``. With
  **zero** P0/P1 instances the miss rate is **not estimable**: it is returned
  as ``None`` with an explanation, never as ``0%`` and never as a "pass".
  Zero defects and zero misses are different claims, and only one of them is
  evidence about the miss rate.
* **Full inspection** — three consecutive sampling batches that each contain
  a P0/P1 put the stage into full inspection. Three consecutive batches with
  zero P0/P1 release it again.

Storage
-------

Repository state, deliberately not under ``projects/`` (the Backlot board
watches that directory and would list the sampler as a production project)::

    .state/sampling/records.jsonl   append-only review records — the truth
    .state/sampling/plans.jsonl     append-only daily plans (seed + draw)

Both files are append-only: a record is never rewritten and never deleted.
Every write goes through :func:`lib.state_file.append_jsonl`, so two sessions
sampling at the same time cannot lose a record or interleave a half line.
"""

from __future__ import annotations

import math
import os
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from lib.paths import REPO_ROOT
from lib.state_file import append_jsonl, read_jsonl

#: Environment override for the sampler state directory.
STATE_DIR_ENV = "OPENMONTAGE_SAMPLING_STATE_DIR"

RECORDS_FILENAME = "records.jsonl"
PLANS_FILENAME = "plans.jsonl"

#: Every severity a reviewer may report.
SEVERITIES: tuple[str, ...] = ("P0", "P1", "P2")
#: Only these two count as defects.
DEFECT_SEVERITIES: tuple[str, ...] = ("P0", "P1")
#: Batch verdicts a sampling batch may carry.
BATCH_VERDICTS: tuple[str, ...] = ("passed", "rejected")

#: Share of the population reviewed per day.
SAMPLE_RATE = 0.05
#: Floor of the daily sample size.
MIN_SAMPLE_SIZE = 4
#: Sampled units a certification round accumulates.
CERTIFICATION_TARGET = 60
#: Consecutive defect batches that trigger full inspection.
FULL_INSPECTION_TRIGGER = 3
#: Consecutive clean batches that release full inspection.
FULL_INSPECTION_RELEASE = 3


class SamplingError(ValueError):
    """Rejected input: bad unit, bad severity, bad verdict, empty plan."""


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def sampling_state_dir(state_dir: Optional[Path | str] = None) -> Path:
    """Repository state directory for the sampler (never ``projects/``)."""
    if state_dir is not None:
        return Path(state_dir)
    env = os.environ.get(STATE_DIR_ENV)
    if env:
        return Path(env)
    return REPO_ROOT / ".state" / "sampling"


def records_path(state_dir: Optional[Path | str] = None) -> Path:
    """Append-only review records."""
    return sampling_state_dir(state_dir) / RECORDS_FILENAME


def plans_path(state_dir: Optional[Path | str] = None) -> Path:
    """Append-only daily plans."""
    return sampling_state_dir(state_dir) / PLANS_FILENAME


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def sample_size(units_total: int) -> int:
    """Daily sample size for a population of ``units_total`` approval units.

    ``min(U, max(4, ceil(5% × U)))`` — see the module docstring.
    """
    if units_total < 0:
        raise SamplingError(f"units_total must be >= 0, got {units_total}")
    if units_total == 0:
        return 0
    return min(units_total, max(MIN_SAMPLE_SIZE, math.ceil(SAMPLE_RATE * units_total)))


def _moment(now: Optional[datetime] = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now


def _day(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def _check_day(day: str) -> str:
    """A batch day is an ISO calendar date — the batch identity depends on it."""
    text = str(day).strip()
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise SamplingError(f"day must be YYYY-MM-DD, got {day!r}") from exc
    return text


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def stage_of_unit(unit: str) -> Optional[str]:
    """The stage carried by an approval unit id (``"<project_id>:<stage>"``)."""
    if ":" not in unit:
        return None
    stage = unit.rsplit(":", 1)[1].strip()
    return stage or None


def _clean_units(units: Iterable[str]) -> list[str]:
    """Unique, order-preserving list of unit ids; blanks are rejected."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in units:
        unit = str(raw).strip()
        if not unit:
            raise SamplingError("an approval unit id must not be empty")
        if unit in seen:
            continue
        seen.add(unit)
        cleaned.append(unit)
    return cleaned


def _validate_severities(severities: Iterable[str]) -> list[str]:
    result: list[str] = []
    for raw in severities:
        severity = str(raw).strip().upper()
        if severity not in SEVERITIES:
            raise SamplingError(
                f"unknown severity {raw!r}; expected one of {', '.join(SEVERITIES)}"
            )
        result.append(severity)
    return result


def read_records(state_dir: Optional[Path | str] = None) -> list[dict[str, Any]]:
    """Every review record ever appended (in append order)."""
    return read_jsonl(records_path(state_dir))


def read_plans(state_dir: Optional[Path | str] = None) -> list[dict[str, Any]]:
    """Every daily plan ever appended (in append order)."""
    return read_jsonl(plans_path(state_dir))


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SamplingPlan:
    """One day's draw for one stage."""

    day: str
    stage: str
    seed: int
    units_total: int
    sample_size: int
    units: tuple[str, ...]
    sampled_at: str
    batch_id: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "stage": self.stage,
            "seed": self.seed,
            "units_total": self.units_total,
            "sample_size": self.sample_size,
            "units": list(self.units),
            "sampled_at": self.sampled_at,
            "batch_id": self.batch_id,
        }


def plan_day(
    stage: str,
    units: Sequence[str] | Iterable[str],
    *,
    seed: Optional[int] = None,
    now: Optional[datetime] = None,
    state_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Draw today's sample for ``stage`` and persist the plan (seed included).

    The draw is made by :class:`random.Random` seeded with ``seed``, so the
    same seed and the same population reproduce the same plan. When no seed
    is given one is drawn and *recorded*, which makes the draw reproducible
    afterwards.
    """
    stage_name = str(stage).strip()
    if not stage_name:
        raise SamplingError("stage is required")

    population = _clean_units(units)
    units_total = len(population)
    if units_total == 0:
        raise SamplingError("at least one approval unit is required to plan a sample")

    effective_seed = int(seed) if seed is not None else random.SystemRandom().randrange(2**32)
    count = sample_size(units_total)
    chosen = random.Random(effective_seed).sample(population, count)

    moment = _moment(now)
    plan = SamplingPlan(
        day=_day(moment),
        stage=stage_name,
        seed=effective_seed,
        units_total=units_total,
        sample_size=count,
        units=tuple(chosen),
        sampled_at=_iso(moment),
        batch_id=f"{stage_name}:{_day(moment)}",
    )
    payload = plan.as_dict()
    append_jsonl(plans_path(state_dir), payload)
    return payload


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def record(
    unit: str,
    severities: Sequence[str] | Iterable[str],
    reviewer: str,
    batch_verdict: str,
    *,
    stage: Optional[str] = None,
    day: Optional[str] = None,
    now: Optional[datetime] = None,
    seed: Optional[int] = None,
    state_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Append one review record for a sampled unit.

    A record whose ``batch_verdict`` is ``passed`` while it carries a P0/P1
    finding is a **miss** (``missed=True``): the batch was accepted with a
    defect inside it.
    """
    unit_id = str(unit).strip()
    if not unit_id:
        raise SamplingError("unit is required")
    reviewer_name = str(reviewer).strip()
    if not reviewer_name:
        raise SamplingError("reviewer is required")
    verdict = str(batch_verdict).strip().lower()
    if verdict not in BATCH_VERDICTS:
        raise SamplingError(
            f"unknown batch verdict {batch_verdict!r}; expected one of "
            f"{', '.join(BATCH_VERDICTS)}"
        )
    severity_list = _validate_severities(severities)

    stage_name = (str(stage).strip() if stage else "") or stage_of_unit(unit_id) or ""
    if not stage_name:
        raise SamplingError(
            f"cannot derive a stage from unit {unit_id!r}; pass stage explicitly"
        )

    moment = _moment(now)
    record_day = _check_day(day) if day else _day(moment)
    effective_seed = seed if seed is not None else _seed_for_unit(unit_id, stage_name, state_dir)

    has_defect = any(severity in DEFECT_SEVERITIES for severity in severity_list)
    missed = verdict == "passed" and has_defect

    payload: dict[str, Any] = {
        "day": record_day,
        "stage": stage_name,
        "unit": unit_id,
        "seed": effective_seed,
        "sampled_at": _iso(moment),
        "reviewer": reviewer_name,
        "batch_id": f"{stage_name}:{record_day}",
        "severities": severity_list,
        "batch_verdict": verdict,
        "missed": missed,
    }
    append_jsonl(records_path(state_dir), payload)
    return payload


def _seed_for_unit(
    unit: str, stage: str, state_dir: Optional[Path | str]
) -> Optional[int]:
    """The seed of the newest plan that drew ``unit`` (reproducibility)."""
    found: Optional[int] = None
    for plan in read_plans(state_dir):
        if plan.get("stage") != stage:
            continue
        if unit in (plan.get("units") or []):
            found = plan.get("seed")
    return found


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Batch:
    """One sampling batch: all records of one natural day for one stage."""

    day: str
    batch_id: str
    records: int
    defect_instances: int
    missed_instances: int

    @property
    def has_defect(self) -> bool:
        return self.defect_instances > 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "batch_id": self.batch_id,
            "records": self.records,
            "defect_instances": self.defect_instances,
            "missed_instances": self.missed_instances,
            "has_defect": self.has_defect,
        }


def _batches(records: Sequence[dict[str, Any]]) -> list[_Batch]:
    grouped: dict[str, dict[str, Any]] = {}
    for rec in records:
        day = str(rec.get("day") or "")
        bucket = grouped.setdefault(
            day,
            {"batch_id": rec.get("batch_id") or day, "records": 0, "defect": 0, "missed": 0},
        )
        bucket["records"] += 1
        severities = rec.get("severities") or []
        defects = sum(1 for severity in severities if severity in DEFECT_SEVERITIES)
        bucket["defect"] += defects
        if rec.get("missed"):
            bucket["missed"] += defects
    ordered = []
    for day in sorted(grouped):
        bucket = grouped[day]
        ordered.append(
            _Batch(
                day=day,
                batch_id=str(bucket["batch_id"]),
                records=int(bucket["records"]),
                defect_instances=int(bucket["defect"]),
                missed_instances=int(bucket["missed"]),
            )
        )
    return ordered


def _full_inspection_state(
    batches: Sequence[_Batch],
) -> tuple[bool, int, Optional[str]]:
    """Replay the batches: full inspection on/off, defect streak, regime day.

    The three-batch rules are replayed over the *whole* history of the stage,
    so the answer does not depend on where a reader starts.

    ``regime_start_day`` is the day of the **last** transition of the
    full-inspection state — entering *or* leaving it. Every transition opens a
    new regime, so it opens a new certification round: the samples taken
    before it describe a regime that no longer holds and must not be counted
    into the new round. ``None`` means the stage never transitioned.
    """
    full_inspection = False
    defect_streak = 0
    clean_streak = 0
    regime_start_day: Optional[str] = None
    for batch in batches:
        if batch.has_defect:
            defect_streak += 1
            clean_streak = 0
        else:
            clean_streak += 1
            defect_streak = 0
        if not full_inspection and defect_streak >= FULL_INSPECTION_TRIGGER:
            full_inspection = True
            regime_start_day = batch.day
            clean_streak = 0
        elif full_inspection and clean_streak >= FULL_INSPECTION_RELEASE:
            full_inspection = False
            regime_start_day = batch.day
            defect_streak = 0
    return full_inspection, defect_streak, regime_start_day


def status(
    stage: Optional[str] = None,
    *,
    state_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """The sampling status of one stage (or of every stage when omitted).

    The numbers are reported, never a verdict: this module does not accept or
    reject anything.
    """
    records = read_records(state_dir)
    plans = read_plans(state_dir)

    if stage is not None:
        stage_name = str(stage).strip()
        if not stage_name:
            raise SamplingError("stage is required")
        return _stage_status(stage_name, records, plans)

    stage_names = sorted(
        {str(rec.get("stage")) for rec in records if rec.get("stage")}
        | {str(plan.get("stage")) for plan in plans if plan.get("stage")}
    )
    return {
        "stages": {
            name: _stage_status(name, records, plans) for name in stage_names
        },
        "stage_count": len(stage_names),
    }


def _stage_status(
    stage: str,
    records: Sequence[dict[str, Any]],
    plans: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    stage_records = [rec for rec in records if rec.get("stage") == stage]
    stage_plans = [plan for plan in plans if plan.get("stage") == stage]

    batches = _batches(stage_records)
    full_inspection, defect_streak, regime_start_day = _full_inspection_state(batches)

    # The certification round counts the records of the current regime: every
    # transition of the full-inspection state (entering *or* leaving it) opens
    # a new round, because the samples taken before it describe a regime that
    # no longer holds.
    if regime_start_day is None:
        round_records = stage_records
    else:
        round_records = [
            rec for rec in stage_records if str(rec.get("day") or "") >= regime_start_day
        ]

    n = len(round_records)
    defect_instances = 0
    missed_instances = 0
    p2_instances = 0
    for rec in round_records:
        severities = rec.get("severities") or []
        defects = sum(1 for severity in severities if severity in DEFECT_SEVERITIES)
        defect_instances += defects
        p2_instances += sum(1 for severity in severities if severity == "P2")
        if rec.get("missed"):
            missed_instances += defects

    sample_full = n >= CERTIFICATION_TARGET
    if n == 0:
        defect_rate: Optional[float] = None
        upper_bound: Optional[float] = None
        upper_note = "尚无抽样记录，缺陷率与上界均不可估计"
    elif defect_instances == 0 and sample_full:
        defect_rate = 0.0
        upper_bound = round(3.0 / CERTIFICATION_TARGET, 6)
        upper_note = (
            f"样本已满 (n={n}>= {CERTIFICATION_TARGET})，0 个 P0/P1，"
            "rule of three 上界 3/60 = 0.05 (95%)"
        )
    else:
        defect_rate = round(defect_instances / n, 6)
        upper_bound = round(3.0 / n, 6)
        upper_note = (
            f"样本未满 (n={n} < {CERTIFICATION_TARGET})，按 rule of three 给上界 3/n"
            if not sample_full
            else f"样本已满 (n={n}) 但已发现 {defect_instances} 个 P0/P1 实例，"
            "按 rule of three 给上界 3/n"
        )

    if defect_instances == 0:
        miss_rate: Optional[float] = None
        miss_note = (
            "0 个 P0/P1 缺陷实例，漏检率不可估计（None）；"
            "没发现缺陷不等于不会漏检，不得据此宣称漏检率为零或达标"
        )
    else:
        miss_rate = round(missed_instances / defect_instances, 6)
        miss_note = f"漏检 {missed_instances} / 缺陷实例 {defect_instances}"

    return {
        "stage": stage,
        "certification_round": {
            "n": n,
            "target": CERTIFICATION_TARGET,
            "sample_full": sample_full,
            "started_at_day": regime_start_day,
        },
        "n_sampled": n,
        "defect_instances": defect_instances,
        "missed_instances": missed_instances,
        "p2_instances": p2_instances,
        "defect_rate": defect_rate,
        "defect_rate_upper_bound": upper_bound,
        "defect_rate_upper_bound_note": upper_note,
        "miss_rate": miss_rate,
        "miss_rate_note": miss_note,
        "miss_rate_estimable": defect_instances > 0,
        "consecutive_reject_batches": defect_streak,
        "full_inspection": full_inspection,
        "full_inspection_trigger": FULL_INSPECTION_TRIGGER,
        "full_inspection_release": FULL_INSPECTION_RELEASE,
        "batches": [batch.as_dict() for batch in batches],
        "batch_count": len(batches),
        "plan_count": len(stage_plans),
    }
