"""Post-publish performance review recording (v2.9 OPEN-04).

A short-drama episode is published, the numbers are read out of the platform's
creator centre by a human, and this module turns them into the canonical
``performance_review`` artifact.

Design rules that come straight from the confirmed PRD:

* **Manual entry only.** No platform API, no scraper. ``source`` records
  whether the numbers came from an export or were typed in.
* **The derived metric is computed here, never by a model.**
  ``followers_per_10k_views = round(followers_gained / (views / 10000), 1)``.
* **``views == 0`` refuses to produce a review.** The ratio would be undefined
  and a review built on it would invite a conclusion the data cannot support.
  Nothing is written in that case.
* **Three buckets, read separately**: opening (2s bounce + 5s completion),
  body (full completion), follow (followers gained per 10k views). No threshold
  is applied to any of them.
* **Nothing is written back into a delivered render.** The only file this
  module writes is ``<project>/artifacts/performance_review.json``.

Usage (agent or human)::

    python -m lib.performance_review \\
        --project-id my-episode \\
        --episode-id ep01 --platform douyin \\
        --published-at 2026-12-01T20:00:00Z --captured-at 2026-12-08T09:00:00Z \\
        --source creator-center-export --duration-seconds 125 \\
        --views 1490200 --two-sec-bounce-rate 0.2103 \\
        --five-sec-completion-rate 0.6854 --full-completion-rate 0.1452 \\
        --followers-gained 9722 \\
        --opening "..." --body "..." --follow "..." --next-variable "..." \\
        --limitation "duration and publish time differ from the benchmark"

    # or feed the two blocks as JSON files
    python -m lib.performance_review --project-id my-episode \\
        --episode-id ep01 --platform douyin --source manual-entry \\
        --published-at 2026-12-01T20:00:00Z --captured-at 2026-12-08T09:00:00Z \\
        --duration-seconds 125 --metrics-file metrics.json \\
        --judgment-file judgment.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Optional

from lib.artifact_write import write_artifact
from lib.paths import PROJECTS_DIR
from schemas.artifacts import validate_artifact

ARTIFACT_NAME = "performance_review"

#: Accepted values for ``source`` (mirrors the schema enum).
SOURCE_VALUES = ("creator-center-export", "manual-entry")

#: The three buckets a review is read in. Labels only — no thresholds.
METRIC_LABELS: dict[str, str] = {
    "opening": "two_sec_bounce_rate + five_sec_completion_rate",
    "body": "full_completion_rate",
    "follow": "followers_gained per 10,000 views (followers_per_10k_views)",
}


class PerformanceReviewError(ValueError):
    """Raised when a performance review cannot be produced."""


def compute_followers_per_10k_views(views: Any, followers_gained: Any) -> float:
    """Return ``followers_gained / (views / 10000)`` rounded to one decimal.

    Deterministic arithmetic: this is a unit conversion, not a judgement, so it
    never goes through a model. ``views`` of zero (or a missing/negative value)
    is refused rather than turned into ``inf`` or ``null`` — a review whose
    headline number is undefined must not be written.
    """
    if isinstance(views, bool) or not isinstance(views, (int, float)):
        raise PerformanceReviewError(
            f"metrics.views must be a number, got {views!r}"
        )
    if views < 0:
        raise PerformanceReviewError(
            f"metrics.views must not be negative, got {views!r}"
        )
    if views == 0:
        raise PerformanceReviewError(
            "metrics.views is 0: followers_per_10k_views is undefined, so no "
            "performance_review is written. Re-read the creator centre once "
            "the episode has impressions, then record again."
        )
    if isinstance(followers_gained, bool) or not isinstance(
        followers_gained, (int, float)
    ):
        raise PerformanceReviewError(
            f"metrics.followers_gained must be a number, got {followers_gained!r}"
        )
    return round(followers_gained / (views / 10000), 1)


def metric_buckets(
    metrics: Mapping[str, Any], derived: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Split the numbers into the three buckets a review is read in."""
    return {
        "opening": {
            "two_sec_bounce_rate": metrics.get("two_sec_bounce_rate"),
            "five_sec_completion_rate": metrics.get("five_sec_completion_rate"),
        },
        "body": {
            "full_completion_rate": metrics.get("full_completion_rate"),
        },
        "follow": {
            "followers_gained": metrics.get("followers_gained"),
            "views": metrics.get("views"),
            "followers_per_10k_views": derived.get("followers_per_10k_views"),
        },
    }


def build_performance_review(
    *,
    project_id: str,
    episode_id: str,
    platform: str,
    published_at: str,
    captured_at: str,
    source: str,
    duration_seconds: Any,
    metrics: Mapping[str, Any],
    judgment: Mapping[str, Any],
    linked_breakdown: Optional[str] = None,
) -> dict[str, Any]:
    """Assemble the artifact payload, derived metric included.

    Raises :class:`PerformanceReviewError` when the derived metric cannot be
    computed; schema problems surface from :func:`record_performance_review`.
    """
    derived_value = compute_followers_per_10k_views(
        metrics.get("views"), metrics.get("followers_gained")
    )
    payload: dict[str, Any] = {
        "version": "1.0",
        "project_id": project_id,
        "episode_id": episode_id,
        "platform": platform,
        "published_at": published_at,
        "captured_at": captured_at,
        "source": source,
        "duration_seconds": duration_seconds,
        "metrics": dict(metrics),
        "derived": {"followers_per_10k_views": derived_value},
        "judgment": dict(judgment),
    }
    if linked_breakdown:
        payload["linked_breakdown"] = linked_breakdown
    return payload


def record_performance_review(
    project_dir: Path | str,
    *,
    episode_id: str,
    platform: str,
    published_at: str,
    captured_at: str,
    source: str,
    duration_seconds: Any,
    metrics: Mapping[str, Any],
    judgment: Mapping[str, Any],
    project_id: Optional[str] = None,
    linked_breakdown: Optional[str] = None,
) -> dict[str, Any]:
    """Validate and write ``<project_dir>/artifacts/performance_review.json``.

    Returns ``{"path", "artifact", "metric_labels", "metric_buckets"}``. The
    file is only written when the payload passes the canonical schema, so a
    rejected review leaves the project untouched.
    """
    project_dir = Path(project_dir)
    payload = build_performance_review(
        project_id=project_id or project_dir.name,
        episode_id=episode_id,
        platform=platform,
        published_at=published_at,
        captured_at=captured_at,
        source=source,
        duration_seconds=duration_seconds,
        metrics=metrics,
        judgment=judgment,
        linked_breakdown=linked_breakdown,
    )

    try:
        validate_artifact(ARTIFACT_NAME, payload)
    except Exception as exc:  # schema or semantic rejection — nothing is written
        raise PerformanceReviewError(
            f"performance_review rejected before writing: {exc}"
        ) from exc

    path = write_artifact(project_dir, ARTIFACT_NAME, payload)
    return {
        "path": str(path),
        "artifact": payload,
        "metric_labels": dict(METRIC_LABELS),
        "metric_buckets": metric_buckets(payload["metrics"], payload["derived"]),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_json_file(path: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PerformanceReviewError(f"cannot read {label} file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PerformanceReviewError(f"{label} file {path} must hold a JSON object")
    return data


def _metrics_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.metrics_file:
        return _load_json_file(args.metrics_file, "metrics")
    metrics: dict[str, Any] = {
        "views": args.views,
        "two_sec_bounce_rate": args.two_sec_bounce_rate,
        "five_sec_completion_rate": args.five_sec_completion_rate,
        "full_completion_rate": args.full_completion_rate,
        "followers_gained": args.followers_gained,
    }
    if args.likes is not None:
        metrics["likes"] = args.likes
    return metrics


def _judgment_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.judgment_file:
        return _load_json_file(args.judgment_file, "judgment")
    return {
        "opening": args.opening or "",
        "body": args.body or "",
        "follow": args.follow or "",
        "next_variable": args.next_variable or "",
        "limitations": list(args.limitation or []),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lib.performance_review",
        description=(
            "Record a post-publish performance_review artifact from manually "
            "entered creator-centre numbers (local only, no external calls)."
        ),
    )
    project = parser.add_mutually_exclusive_group(required=True)
    project.add_argument("--project-dir", help="explicit project directory")
    project.add_argument(
        "--project-id", help=f"project id under {PROJECTS_DIR}"
    )
    parser.add_argument("--episode-id", required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--published-at", required=True)
    parser.add_argument("--captured-at", required=True)
    parser.add_argument("--source", required=True, choices=list(SOURCE_VALUES))
    parser.add_argument("--duration-seconds", required=True, type=float)

    parser.add_argument("--metrics-file", help="JSON object with the metrics block")
    parser.add_argument("--views", type=float)
    parser.add_argument("--two-sec-bounce-rate", type=float)
    parser.add_argument("--five-sec-completion-rate", type=float)
    parser.add_argument("--full-completion-rate", type=float)
    parser.add_argument("--followers-gained", type=int)
    parser.add_argument("--likes", type=int)

    parser.add_argument("--judgment-file", help="JSON object with the judgment block")
    parser.add_argument("--opening")
    parser.add_argument("--body")
    parser.add_argument("--follow")
    parser.add_argument("--next-variable")
    parser.add_argument(
        "--limitation",
        action="append",
        default=[],
        help="one confounder per flag; repeat for several",
    )
    parser.add_argument("--linked-breakdown", help="path of the reference_breakdown")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    project_dir = (
        Path(args.project_dir) if args.project_dir else PROJECTS_DIR / args.project_id
    )
    try:
        result = record_performance_review(
            project_dir,
            episode_id=args.episode_id,
            platform=args.platform,
            published_at=args.published_at,
            captured_at=args.captured_at,
            source=args.source,
            duration_seconds=args.duration_seconds,
            metrics=_metrics_from_args(args),
            judgment=_judgment_from_args(args),
            project_id=args.project_id,
            linked_breakdown=args.linked_breakdown,
        )
    except PerformanceReviewError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
