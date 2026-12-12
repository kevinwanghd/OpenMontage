"""``om`` command line — the short-drama M0 entry point (T8, §10.2 / NFR-12).

The CLI is a thin, non-interactive presentation layer over
:class:`shortdrama.api.ShortdramaService`, the same application layer the HTTP
handlers use. Review mutations therefore run through the real
``lib.review.ReviewStore.decide`` authority and the CLI rejects the same
illegal input with the same machine code as the API (X-11 parity is
structural, not re-implemented).

Contract highlights:

- grammar: ``om review list|show|decide|policy|batch|undo|watch|stats``,
  ``om doctor``, ``om profile list|use``, ``om demo --mock``,
  ``om accept <project>`` (CARD-T04: the only writer of the append-only
  acceptance ledger; ``om accept --backfill`` is refused — PRD §1.2 forbids
  historical backfill);
- ``--json`` writes a stable machine-readable document to stdout;
- failures write the shared §10.3 error envelope to **stderr** and exit with
  the code mapped by :class:`shortdrama.errors.ApiError`
  (0 ok / 2 usage / 3 nothing pending / 4 stale-blocked / 5 budget / 1 internal);
- M0 makes zero external API calls: ``demo --mock`` seeds a local episode and
  the whole hello-world path is local files only.
"""
# risk:untested reason:"CLI 由 tests/contracts/test_shortdrama_cli.py 覆盖, thin 模式静态门禁无法绑定运行证据, 按仓库规范登记豁免" owner:@kevinwanghd reviewed:2026-11-11
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml
from pydantic import ValidationError as PydanticValidationError

from lib import capability_slots as slots
from lib.checkpoint import read_checkpoint, write_checkpoint
from lib.episode_log import EpisodeLog
from lib.state_file import atomic_write_text, state_lock
from lib.review import (
    ReviewDecision,
    ReviewItem,
    ReviewStore,
    ReviewValidationError,
    StaleReviewError,
    UnknownReviewError,
)
from shortdrama.api import ShortdramaService
from shortdrama.driver import Driver
from shortdrama.errors import ApiError, ErrorCode, classify_review_rejection
from shortdrama.models import (
    BatchRequest,
    DecideRequest,
    ReviewPolicyModel,
    canonical_action,
)

#: Actions that trigger regeneration/cost and therefore need explicit consent.
CONSEQUENTIAL_ACTIONS = {"reject", "send_back", "edit_prompt"}

#: Review stages that carry a whole-film watch pass (REV-11).
WATCH_STAGES = ("assembly", "delivery")

_ITEM_FIELDS = {field.name for field in fields(ReviewItem)}

EPISODE_MANIFEST_TEMPLATE = {
    "version": "1.0",
    "series_id": "demo-series",
    "episode_id": "ep01",
    "project_id": "demo",
    "target_platform": "tiktok",
    "duration_s": 30,
    "review_policy": {
        "mode": "sampled",
        "detail_ratio": 0.35,
        "face_sim_threshold": 0.75,
        "sampling_salt": "ep01",
    },
    "language": "en",
}


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _encoding_safe(text: str, stream: Any) -> str:
    """Return ``text`` writable on ``stream`` without a UnicodeEncodeError.

    Windows consoles default to GBK, which cannot encode every character the
    report may carry (e.g. ``¥``). Only the unencodable characters are degraded
    at the output boundary -- the CLI must never crash on a console encoding.
    """
    encoding = getattr(stream, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    return text


def _write(data: Any, as_json: bool, *, stream: Optional[Any] = None) -> None:
    stream = stream or sys.stdout
    if as_json:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        text = _human(data)
    stream.write(_encoding_safe(text + "\n", stream))


def _write_text(text: str, *, stream: Optional[Any] = None) -> None:
    """Write a human-readable block (never part of the JSON contract)."""
    stream = stream or sys.stdout
    stream.write(_encoding_safe(text + "\n", stream))


def _human(data: Any) -> str:
    """Compact human rendering; JSON is the contract, this is for eyeballs."""
    if isinstance(data, dict):
        lines = []
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                rendered = json.dumps(value, ensure_ascii=False)
            else:
                rendered = str(value)
            lines.append(f"{key}: {rendered}")
        return "\n".join(lines)
    if isinstance(data, list):
        return "\n".join(_human(item) for item in data) if data else "(empty)"
    return str(data)


def _emit_error(exc: ApiError, as_json: bool) -> None:
    envelope = exc.to_envelope(include_trace=True)
    if as_json:
        text = json.dumps(envelope, ensure_ascii=False, indent=2)
    else:
        lines = [f"{exc.code.value}: {exc.what}"]
        if exc.fix:
            lines.append(f"  fix: {exc.fix}")
        lines.append(f"  recovery: {exc.recovery} | side_effects: {exc.side_effects}")
        if exc.context:
            lines.append(f"  context: {json.dumps(exc.context, ensure_ascii=False)}")
        if exc.trace:
            lines.append(f"  trace: {exc.trace}")
        text = "\n".join(lines)
    sys.stderr.write(_encoding_safe(text + "\n", sys.stderr))


# ---------------------------------------------------------------------------
# Context helpers
# ---------------------------------------------------------------------------


def _service(args: argparse.Namespace) -> ShortdramaService:
    projects = getattr(args, "projects_dir", None)
    return ShortdramaService(Path(projects) if projects else None)


def _require_yes(args: argparse.Namespace, action: str, what: str) -> None:
    """Confirmation gate for consequential actions (non-interactive safe)."""
    if action not in CONSEQUENTIAL_ACTIONS or getattr(args, "yes", False):
        return
    if sys.stdin.isatty():
        answer = input(f"{what} [{action}] — confirm? [y/N] ").strip().lower()
        if answer in ("y", "yes"):
            return
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"{what} aborted by the operator",
            "re-run and confirm, or pass --yes",
            recovery="retry",
            exit_code=2,
        )
    raise ApiError(
        ErrorCode.VALIDATION_ERROR,
        f"{what} needs explicit confirmation for action '{action}'",
        "re-run with --yes (non-interactive mode never assumes consent)",
        recovery="fix-then-retry",
        context={"action": action},
        exit_code=2,
    )


def _validate_decision(
    service: ShortdramaService,
    review_id: str,
    decision: ReviewDecision,
    candidate_version: Optional[str],
) -> None:
    """Run the real authority against a throwaway store (``--dry-run``).

    Seeds a temporary ``ReviewStore`` with the effective item and calls the
    unmodified ``ReviewStore.decide``. Nothing in the real episode log is
    touched, and a dry run rejects exactly what a real decide rejects.
    """
    item = service.get_review(review_id)["item"]
    with tempfile.TemporaryDirectory(prefix="om-dry-run-") as tmp:
        store = ReviewStore("dry-run", "dry-run", Path(tmp))
        store.add_item(ReviewItem(**{k: item[k] for k in _ITEM_FIELDS if k in item}))
        # Replay this review's prior decisions/undos so gate ordering (DIR-02)
        # validates against the real history: a creative approval checks for
        # a prior technical PASS that lives in the episode log.
        for rec in service.review_history(review_id):
            if rec.get("event_type") == "item":
                continue
            with store.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(rec, ensure_ascii=False) + "\n")
        try:
            store.decide(review_id, decision, candidate_version=candidate_version)
        except StaleReviewError:
            raise ApiError(
                ErrorCode.STALE_REVIEW,
                f"decision targets candidate version '{candidate_version}', "
                f"current is '{item.get('candidate_version')}'",
                "reload the review item and decide on the current candidate",
                recovery="retry",
                http_status=409,
                context={"review_id": review_id},
            )
        except ReviewValidationError:
            code, what, fix = classify_review_rejection(decision, item)
            raise ApiError(
                code,
                what,
                fix,
                http_status=422,
                context={"review_id": review_id, "stage": item.get("stage")},
            )


# ---------------------------------------------------------------------------
# review
# ---------------------------------------------------------------------------


def _cmd_review_list(args: argparse.Namespace) -> int:
    service = _service(args)
    if args.creative_recheck:
        result = service.creative_recheck(episode=args.episode)
        _write(result, args.json)
        if not args.json:
            for review_id in result["review_ids"]:
                sys.stdout.write(f"  {review_id}\tcreative-recheck\n")
        return 0 if result["count"] else 3
    result = service.list_pending(
        episode=args.episode,
        stage=args.stage,
        priority=args.priority,
        stale=args.stale,
    )
    policy = result["policy"]
    policy_dict = policy.model_dump() if hasattr(policy, "model_dump") else policy
    result = {**result, "policy": policy_dict}
    if args.json:
        _write(result, True)
    else:
        rows = [
            {
                "review_id": item["review_id"],
                "stage": item.get("stage"),
                "slot": item.get("slot"),
                "priority": item.get("priority", 0),
                "candidates": len(item.get("candidates") or []),
            }
            for item in result["items"]
        ]
        _write(
            {
                "pending": result["count"],
                "policy": result["policy"].model_dump(),
                "items": rows,
            },
            False,
        )
        for row in rows:
            sys.stdout.write(
                f"  {row['review_id']}\t{row['stage']}\t{row['slot']}\t"
                f"priority={row['priority']}\tcandidates={row['candidates']}\n"
            )
    return 0 if result["count"] else 3


def _cmd_review_show(args: argparse.Namespace) -> int:
    service = _service(args)
    result = service.get_review(args.review_id)
    _write(result, args.json)
    return 0


def _cmd_review_decide(args: argparse.Namespace) -> int:
    service = _service(args)
    action = canonical_action(args.action)
    decision = ReviewDecision(
        action=action,
        chosen_candidate=args.candidate,
        reason_code=args.reason,
        note=args.note or "",
        prompt_patch=args.prompt_patch,
        override=args.override,
        evidence=args.evidence or "",
        gate_type=getattr(args, "gate_type", None),
    )

    # Validate through the real authority even on a dry run, so the CLI rejects
    # the same illegal input as the API (X-11) and a dry run never mutates.
    _validate_decision(service, args.review_id, decision, args.candidate_version)
    if args.dry_run:
        _write(
            {
                "dry_run": True,
                "review_id": args.review_id,
                "decision": asdict(decision),
                "would_write": True,
            },
            args.json,
        )
        return 0

    _require_yes(args, action, f"decide {args.review_id}")
    result = service.decide(
        args.review_id,
        DecideRequest(
            action=action,
            chosen_candidate=args.candidate,
            reason_code=args.reason,
            note=args.note or "",
            gate_type=getattr(args, "gate_type", None),
            prompt_patch=args.prompt_patch,
            override=args.override,
            evidence=args.evidence or "",
            candidate_version=args.candidate_version,
        ),
    )
    if args.json:
        _write(result, True)
    else:
        _write(
            {
                "review_id": result["review_id"],
                "action": result["decision"]["action"],
                "candidate_version": result.get("candidate_version"),
                "review_version": result.get("review_version"),
            },
            False,
        )
    return 0


def _cmd_review_policy(args: argparse.Namespace) -> int:
    service = _service(args)
    current = service.get_policy(args.episode)
    if args.mode is None and args.ratio is None:
        _write(current.model_dump(), args.json)
        return 0

    updated = ReviewPolicyModel(**current.model_dump())
    if args.mode is not None:
        updated.mode = args.mode
    if args.ratio is not None:
        updated.detail_ratio = args.ratio
    result = service.put_policy(args.episode, updated)
    _write(result.model_dump(), args.json)
    return 0


def _cmd_review_batch(args: argparse.Namespace) -> int:
    service = _service(args)
    request = BatchRequest(episode=args.episode, dry_run=args.dry_run)
    try:
        result = service.batch(request)
    except PydanticValidationError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"batch request failed validation: {exc.errors()[0]['msg']}",
            "check --episode and retry",
            exit_code=2,
        )
    _write(result, args.json)
    if result["ok"]:
        return 0
    first = result["errors"][0]
    return ApiError(ErrorCode(first["code"]), first["what"], first["fix"]).exit_code


def _cmd_review_undo(args: argparse.Namespace) -> int:
    service = _service(args)
    result = service.undo(args.review_id, reason=args.reason)
    _write(result, args.json)
    return 0


def _time_ms() -> str:
    return datetime.now(timezone.utc).isoformat()


def _find_watch_media(episode_dir: Path) -> Optional[Path]:
    """Return the newest whole-film media file under the episode, if any."""
    explicit = [
        episode_dir / "media" / "final.mp4",
        episode_dir / "renders" / "final.mp4",
        episode_dir / "media" / "assembly.mp4",
        episode_dir / "media" / "delivery.mp4",
    ]
    for path in explicit:
        if path.is_file():
            return path
    found: list[Path] = []
    for pattern in ("media/*.mp4", "renders/*.mp4"):
        found.extend(p for p in episode_dir.glob(pattern) if p.is_file())
    if not found:
        return None
    return max(found, key=lambda p: p.stat().st_mtime)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cmd_review_watch(args: argparse.Namespace) -> int:
    service = _service(args)
    manifest = service.get_episode(args.episode)
    project, episode = manifest["project_id"], manifest["episode_id"]
    episode_dir = service.projects_dir / project / episode
    media = _find_watch_media(episode_dir)
    duration = manifest.get("duration_s")

    shot_states = EpisodeLog(project, episode, service.projects_dir).shot_states()
    payload: dict[str, Any] = {
        "episode_id": episode,
        "stage": args.stage,
        "state": "ready" if media else "not-generated",
        "duration_s": duration,
        "shots": {sid: s["state"] for sid, s in sorted(shot_states.items())},
    }
    if media is not None:
        relative = media.relative_to(episode_dir).as_posix()
        payload["media_url"] = f"/media/{episode}/{relative}"
        payload["version"] = _sha256(media)
        if args.verbose:
            payload["media_path"] = str(media)

    if not args.verify:
        _write(payload, args.json)
        return 0 if media else 3

    if media is None:
        raise ApiError(
            ErrorCode.MEDIA_NOT_FOUND,
            f"episode '{episode}' has no assembled media under {episode_dir}",
            "assemble the episode first, then re-run `om review watch --verify`",
            recovery="do-X-first",
            context={"episode_id": episode, "stage": args.stage},
        )

    unfinished = {
        sid: state for sid, state in payload["shots"].items()
        if state not in ("accepted", "assembled", "skipped")
    }
    if unfinished:
        raise ApiError(
            ErrorCode.BATCH_PRECONDITION_FAILED,
            f"cannot full-watch stage '{args.stage}': shots are not assembled",
            "finish or explicitly skip the remaining shots, then re-run",
            recovery="do-X-first",
            context={"episode_id": episode, "unfinished": unfinished},
        )

    if args.watched_seconds is not None and duration and args.watched_seconds < duration:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"watched {args.watched_seconds}s of {duration}s; full watch required (REV-11)",
            "watch the whole film before recording a full_watch decision",
            recovery="fix-then-retry",
            context={"watched_seconds": args.watched_seconds, "duration_s": duration},
        )

    version = payload["version"]
    review_id = f"fw:{episode}:{args.stage}"
    store = ReviewStore(project, episode, service.projects_dir)
    try:
        existing = store.get(review_id)
    except UnknownReviewError:
        existing = None

    if existing and existing["item"].get("candidate_version") == version:
        if existing["decision"] is not None:
            payload.update({"verified": True, "already_verified": True, "review_id": review_id})
            _write(payload, args.json)
            return 0
        review_version = existing["item"].get("review_version", "1")
    else:
        previous = 1
        if existing:
            previous = int(existing["item"].get("review_version") or 1) + 1
        store.add_item(ReviewItem(
            review_id=review_id,
            project=project,
            episode=episode,
            stage=args.stage,
            slot="full_watch",
            candidates=[version],
            criteria=["full_watch"],
            priority=0,
            candidate_version=version,
            review_version=str(previous),
        ))
        review_version = str(previous)

    watched = args.watched_seconds if args.watched_seconds is not None else duration
    judgments = (args.hook, args.emotion, args.pacing)
    if any(judgments):
        if not all(judgments):
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                "--hook, --emotion and --pacing must be given together "
                "(DIR-05 requires all three creative judgments)",
                "re-run om review watch --verify with all three judgments",
                recovery="fix-then-retry",
            )
        # DIR-05: the deterministic spec checks above close the technical
        # gate; the operator's three judgments close the creative one, bound
        # to this exact render version.
        store.decide(
            review_id,
            ReviewDecision(
                action="accept",
                gate_type="technical",
                note=f"delivery spec QC by om review watch: duration={duration}s "
                f"watched={watched}s",
                evidence=f"ffprobe duration={duration}s version={version[:12]}",
                decided_by="owner",
            ),
            candidate_version=version,
        )
        from lib import director_gates

        record = director_gates.record_full_watch(
            store,
            review_id,
            version,
            hook=str(args.hook),
            emotion=str(args.emotion),
            pacing=str(args.pacing),
        )
        note = record["decision"]["note"]
    else:
        note = (
            f"full_watch stage={args.stage} duration={duration}s "
            f"watched={watched}s version={version[:12]}"
        )
        store.decide(
            review_id,
            ReviewDecision(
                action="accept",
                note=note,
                evidence=f"full_watch sha256:{version} stage:{args.stage} at:{_now()}",
                decided_by="owner",
            ),
            candidate_version=version,
        )
    payload.update(
        {
            "verified": True,
            "already_verified": False,
            "review_id": review_id,
            "review_version": review_version,
            "note": note,
        }
    )
    _write(payload, args.json)
    return 0


def _cmd_review_stats(args: argparse.Namespace) -> int:
    service = _service(args)
    if args.episode:
        result = service.stats(args.episode)
        _write(result, args.json)
        return 0

    review = {
        "total_items": 0,
        "decided": 0,
        "pending": 0,
        "action_distribution": {},
        "reason_code_distribution": {},
        "first_pass_accept_rate": None,
    }
    accepted = 0
    shot_states: dict[str, int] = {}
    episodes: set[str] = set()
    projects_dir = service.projects_dir
    if projects_dir.is_dir():
        for path in sorted(projects_dir.glob("*/*/reviews.jsonl")):
            project, episode = path.parent.parent.name, path.parent.name
            episodes.add(episode)
            stats = ReviewStore(project, episode, projects_dir).stats()
            for key in ("total_items", "decided", "pending"):
                review[key] += stats[key]
            for key in ("action_distribution", "reason_code_distribution"):
                for name, count in stats[key].items():
                    review[key][name] = review[key].get(name, 0) + count
            accepted += stats["action_distribution"].get("accept", 0)
            for shot in EpisodeLog(project, episode, projects_dir).shot_states().values():
                shot_states[shot["state"]] = shot_states.get(shot["state"], 0) + 1
    if review["decided"]:
        review["first_pass_accept_rate"] = accepted / review["decided"]
    _write(
        {
            "scope": "all",
            "episodes": sorted(episodes),
            "review": review,
            "total_shots": sum(shot_states.values()),
            "shot_states": shot_states,
        },
        args.json,
    )
    return 0


# ---------------------------------------------------------------------------
# doctor / profile / demo
# ---------------------------------------------------------------------------


def _cmd_doctor(args: argparse.Namespace) -> int:
    profile = args.profile or slots.active_profile()
    report = slots.doctor(profile)
    from lib.pricing_coverage import format_coverage, pricing_coverage
    from lib.quota_gate import gate_report

    report["quota"] = gate_report()
    # CARD-T19: before a run the operator has to see which paid tools the
    # current configuration refuses.
    report["quota"]["pricing"] = pricing_coverage()
    if args.json:
        _write(report, True)
    else:
        # The text output prints the coverage as a readable block; the raw
        # JSON of the same section would only repeat it.
        coverage = report["quota"].pop("pricing")
        _write(report, False)
        _write_text(format_coverage(coverage))
    return 4 if report.get("status") == "BLOCKED" else 0


def _cmd_provider_health(args: argparse.Namespace) -> int:
    """Sliding-window success rate and circuit state per provider (CARD-T12)."""
    from lib.paths import PROJECTS_DIR
    from lib.provider_health import health_report

    root = getattr(args, "projects_dir", None) or PROJECTS_DIR
    _write(health_report(root), args.json)
    return 0


def _profiles_dir() -> Path:
    return slots.bindings_dir() / "profiles"


def _cmd_profile_list(args: argparse.Namespace) -> int:
    directory = _profiles_dir()
    names = sorted(p.stem for p in directory.glob("*.yaml")) if directory.is_dir() else []
    _write({"active": slots.active_profile(), "profiles": names}, args.json)
    return 0


def _append_profile_decision(
    bindings_dir: Path,
    previous: str,
    chosen: str,
) -> str:
    """Append a provider_selection decision to the bindings audit log."""
    decision_id = f"dec_profile_{uuid.uuid4().hex[:12]}"
    path = bindings_dir / "decision_log.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    else:
        data = {"version": "1.0", "decisions": []}
    data.setdefault("decisions", []).append(
        {
            "decision_id": decision_id,
            "category": "provider_selection",
            "subject": "active_profile",
            "options_considered": [previous, chosen],
            "chosen": chosen,
            "reason": "om profile use (operator-confirmed binding switch)",
            "decided_at": _now(),
            "decided_by": "owner",
        }
    )
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return decision_id


def _cmd_profile_use(args: argparse.Namespace) -> int:
    bindings_dir = slots.bindings_dir()
    try:
        slots.load_profile(args.name)  # validates the profile before touching config
    except slots.UnknownProfileError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            "run `om profile list` and choose a listed profile",
            context={"profile": args.name},
            exit_code=2,
        )
    previous = slots.active_profile()
    if previous == args.name:
        _write({"active": previous, "changed": False}, args.json)
        return 0

    if not args.yes:
        if sys.stdin.isatty():
            answer = input(f"switch active profile {previous!r} -> {args.name!r}? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                raise ApiError(
                    ErrorCode.VALIDATION_ERROR,
                    "profile switch aborted by the operator",
                    "re-run and confirm, or pass --yes",
                    recovery="retry",
                    exit_code=2,
                )
        else:
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                f"switching to profile '{args.name}' needs explicit confirmation",
                "re-run with --yes (non-interactive mode never assumes consent)",
                recovery="fix-then-retry",
                context={"profile": args.name},
                exit_code=2,
            )

    pointer = bindings_dir / "model_bindings.yaml"
    # Atomic replace (CARD-T07): a profile switch must never leave a
    # half-written bindings pointer behind.
    with state_lock(pointer):
        data = yaml.safe_load(pointer.read_text(encoding="utf-8")) if pointer.is_file() else {}
        data = data if isinstance(data, dict) else {}
        data["version"] = str(data.get("version") or "1.0")
        data["active_profile"] = args.name
        data.setdefault("profiles_dir", "profiles")
        atomic_write_text(pointer, yaml.safe_dump(data, sort_keys=False))

    decision_id = _append_profile_decision(bindings_dir, previous, args.name)
    _write(
        {
            "active": args.name,
            "previous": previous,
            "changed": True,
            "decision_id": decision_id,
        },
        args.json,
    )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    """Run the §10 API plus the static review console (UI-11) on one origin."""
    import uvicorn
    from fastapi.staticfiles import StaticFiles

    from shortdrama.api import create_app

    service = _service(args)
    app = create_app(
        projects_dir=service.projects_dir,
        allow_remote=bool(args.allow_remote),
        auth_token=args.auth_token,
    )
    console_dir = Path(__file__).resolve().parents[1] / "web" / "review-console"
    console_url = None
    if console_dir.is_dir():
        app.mount(
            "/review-console",
            StaticFiles(directory=str(console_dir), html=True),
            name="review-console",
        )
        # risk:hardcoded-url reason:"loopback console URL is assembled from runtime host/port, not a fixed deployment endpoint" owner:@kevinwanghd reviewed:2026-11-12
        console_url = f"http://{args.host}:{args.port}/review-console/"
    _write(
        {
            "serving": f"http://{args.host}:{args.port}",
            "review_console": console_url,
            "loopback_only": not args.allow_remote,
        },
        bool(getattr(args, "json", False)),
    )
    uvicorn.run(app, host=str(args.host), port=int(args.port))
    return 0


def _cmd_demo_real(args: argparse.Namespace) -> int:
    """Drive all nine stages for real — only behind explicit consent + budget."""
    service = _service(args)
    driver = Driver(
        getattr(args, "project", None) or "demo",
        getattr(args, "episode", None) or "ep01",
        projects_dir=service.projects_dir,
        profile=args.profile or "",
        keyframes_required=not getattr(args, "without_keyframes", False),
        max_item_cost_cny=getattr(args, "max_item_cost_cny", None),
    )
    if getattr(args, "dry_run_cost", False):
        _write({"cost_estimate": driver.cost_preview()}, True)
        return 0
    result = driver.run(
        real=True,
        approve_live=args.approve_live,
        budget_usd=args.budget_usd,
        pause_for_review=True,
        stop_after=getattr(args, "stop_after", None),
        start_at=getattr(args, "start_at", None),
    )
    if getattr(args, "without_keyframes", False):
        result["keyframes_required"] = False
    if args.json:
        _write(result, True)
    else:
        _write(
            {
                "real": True,
                "profile": result["profile"],
                "stages": [
                    {"stage": stage["stage"], "executed": stage["executed"],
                     "slots": [item["slot"] for item in stage["slots"]]}
                    for stage in result["stages"]
                ],
                "external_api_calls": result["external_api_calls"],
                "budget": result["budget"],
                "cost_estimate": result.get("cost_estimate"),
                "status": result.get("status"),
                "waiting_for": result.get("waiting_for"),
            },
            False,
        )
    return 0


def _cmd_ledger_reconcile(args: argparse.Namespace) -> int:
    """Resolve an UNKNOWN billing entry after checking the provider console."""
    from lib.submission_ledger import LedgerError, SubmissionLedger

    service = _service(args)
    ledger = SubmissionLedger(args.project, args.episode, service.projects_dir)
    try:
        entry = ledger.get(args.entry_id)
    except LedgerError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR, str(exc),
            "list the ledger entries and retry with an existing entry id",
            recovery="do-X-first", exit_code=2,
        ) from exc
    if entry.get("billing_state") != "unknown" and not args.force:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"entry '{args.entry_id}' is '{entry.get('billing_state')}', not 'unknown'",
            "pass --force only if the provider console contradicts the ledger",
            recovery="ask-human", exit_code=2,
        )
    updated = ledger.mark_result(args.entry_id, args.state)
    _write(
        {
            "entry_id": args.entry_id,
            "billing_state": updated["billing_state"],
            "resolved_at": updated.get("resolved_at"),
            "note": args.note or "",
        },
        args.json,
    )
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    """Resolve the run plan; never executes a stage or a provider call."""
    from lib.lessons import LessonConfigError

    service = _service(args)
    driver = Driver(
        args.project,
        args.episode,
        projects_dir=service.projects_dir,
        profile=args.profile or "",
    )
    try:
        plan = driver.plan()
    except LessonConfigError as exc:
        _write({"error": str(exc)}, args.json)
        return 2
    _write(plan, args.json)
    return 0


def _cmd_lesson_capture(args: argparse.Namespace) -> int:
    """Turn a user objection into a structured pending lesson (v2.6 LESSON-02)."""
    from lib import lesson_capture

    root = args.root or Path(__file__).resolve().parents[1]
    predicate = {"kind": args.predicate_kind} if args.predicate_kind else None
    try:
        path = lesson_capture.capture_manual(
            root,
            reason_code=args.reason_code,
            stage=args.stage,
            evidence=args.evidence,
            enforcement=args.enforcement,
            fix=args.fix or "",
            regression=args.regression or "",
            predicate=predicate,
            regression_fixture=args.fixture,
        )
    except lesson_capture.LessonCaptureError as exc:
        _write({"error": str(exc)}, args.json)
        return 2
    _write({"written": str(path), "reason_code": args.reason_code,
            "enforcement": args.enforcement}, args.json)
    return 0


def _cmd_lesson_list(args: argparse.Namespace) -> int:
    """List repository lessons; invalid records fail loudly (CARD-L01)."""
    from lib import lessons

    try:
        loaded = lessons.load(args.path)
    except lessons.LessonConfigError as exc:
        _write({"error": str(exc)}, args.json)
        return 2
    _write(
        {
            "count": len(loaded),
            "lessons": [
                {
                    "id": lesson.id,
                    "enforcement": lesson.enforcement,
                    "status": lesson.status,
                    "reason_code": lesson.reason_code,
                    "stages": list(lesson.applies_to_stages),
                }
                for lesson in loaded
            ],
        },
        args.json,
    )
    return 0


def _accept_ledger_error(exc: Exception) -> ApiError:
    return ApiError(
        ErrorCode.VALIDATION_ERROR,
        f"acceptance ledger is corrupt: {exc}",
        "restore the ledger from backup or repair the bad line; do not delete history",
        recovery="ask-human",
        exit_code=3,
        context={"ledger": "projects/_acceptance/ledger.jsonl"},
    )


def _cmd_accept(args: argparse.Namespace) -> int:
    """Freeze an accepted project into the append-only acceptance ledger.

    CARD-T04: the ledger is the only frozen record of "this project was
    accepted". It is written here and nowhere else — ``write_checkpoint`` and
    the Backlot board never touch it — so that a retention policy deleting the
    render cannot rewrite history.
    """
    from lib import acceptance_ledger

    if getattr(args, "backfill", False):
        # PRD §1.2: 不做历史回填。历史数字冻结为文档值，账本从新项目开始累积，
        # 新旧账本窗口不得混算。没有 --force 逃生口（决策就是不做）。
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "历史回填已按 PRD §1.2 禁用：不做历史回填，历史数字冻结为文档值，"
            "账本从新项目开始累积",
            "单项目验收用 `om accept <project>`",
            recovery="fix-then-retry",
            side_effects="none",
            exit_code=2,
        )

    service = _service(args)
    projects_dir = Path(service.projects_dir)
    if not projects_dir.is_dir():
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"no such projects root: {projects_dir}",
            "point --projects-dir at the OpenMontage projects root",
            recovery="do-X-first",
            exit_code=2,
        )
    ledger = acceptance_ledger.AcceptanceLedger(projects_dir)

    if not args.project:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "`om accept` needs a project id",
            "run `om accept <project>`",
            recovery="fix-then-retry",
            exit_code=2,
        )

    # The project id is a name inside the projects root — never a path that
    # can escape it (P1-1): absolute paths, "..", and symlink escapes are
    # refused before anything is read or written.
    try:
        project_dir = acceptance_ledger.resolve_project_dir(projects_dir, args.project)
        project_id = acceptance_ledger.resolve_project_id(project_dir)
    except acceptance_ledger.ProjectPathError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"invalid project id: {exc}",
            "pass a project directory name relative to the projects root",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc
    except acceptance_ledger.ProjectIdentityError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"project identity mismatch: {exc}",
            "fix project.json so its project_id matches the directory name",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc

    try:
        entry, created, evaluation = acceptance_ledger.accept_project(
            project_dir, projects_dir, derived_from=getattr(args, "derived_from", None)
        )
    except acceptance_ledger.RenderPathError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"render is outside the projects root: {exc}",
            "move the render under the project workspace before accepting",
            recovery="do-X-first",
            exit_code=2,
        ) from exc
    except acceptance_ledger.ProjectNotAcceptedError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"project '{args.project}' does not satisfy accepted-v1: {exc.evaluation.reason}",
            "finish compose (and, when present, publish with human approval) before accepting",
            recovery="do-X-first",
            exit_code=2,
            context={"predicate_version": acceptance_ledger.PREDICATE_VERSION},
        ) from exc
    except acceptance_ledger.LedgerCorruptError as exc:
        raise _accept_ledger_error(exc) from exc

    _write(
        {
            "status": "accepted" if created else "already-accepted",
            "created": created,
            "project_id": project_id,
            "ledger": str(ledger.path),
            "entry": entry.to_record(),
        },
        args.json,
    )
    return 0


def _quota_gate(args: argparse.Namespace):
    """Open the quota gate the command should act on.

    The state file is the single source of truth for the CLI *and* the tool
    wrapper: ``$OPENMONTAGE_QUOTA_STATE`` or the repository default. A
    command-local path would configure a file the paid tools never read.
    """
    from lib.quota_gate import QuotaGate

    return QuotaGate()


def _quota_guard(action, *args, **kwargs):
    """Run a quota action, mapping gate errors to the shared usage exit code."""
    from lib.quota_gate import QuotaGateError

    try:
        return action(*args, **kwargs)
    except QuotaGateError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            "check the quota arguments and retry",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc


def _non_negative_float(value: str) -> float:
    """argparse type: a spend or point amount may never be negative."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"{value!r} is not a number")
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError(f"{value!r} must be finite")
    if number < 0:
        raise argparse.ArgumentTypeError(f"{value!r} must be non-negative")
    return number


def _cmd_quota_status(args: argparse.Namespace) -> int:
    """Show the quota picture: daily spend, limits, balances and pauses.

    Read-only on purpose: reporting must not create the state file, because a
    state file turns the gate on for every later paid call.
    """
    from lib.pricing_coverage import format_coverage, pricing_coverage
    from lib.quota_gate import gate_policy

    gate = _quota_gate(args)
    policy = gate_policy()
    status = _quota_guard(gate.status, args.provider)
    if status.get("daily_limit_usd") is None and policy.daily_limit_usd is not None:
        status["daily_limit_usd"] = policy.daily_limit_usd
        spent = float(status.get("spent_usd") or 0.0)
        status["usage_pct"] = (
            round(spent / float(policy.daily_limit_usd) * 100, 2)
            if float(policy.daily_limit_usd) > 0
            else None
        )
    status["active"] = policy.active
    status["policy"] = policy.to_dict()
    # CARD-T19: the pricing coverage of the paid fleet and the exemptions.
    status["pricing"] = pricing_coverage()
    if args.json:
        _write(status, True)
    else:
        # The text output prints the coverage as a readable block; the raw
        # JSON of the same section would only repeat it.
        coverage = status.pop("pricing")
        _write(status, False)
        _write_text(format_coverage(coverage))
    return 0


def _cmd_quota_check(args: argparse.Namespace) -> int:
    """Ask the gate whether a new paid submission may happen.

    Exit code 5 (``BUDGET_EXCEEDED``) means the gate is paused.
    """
    gate = _quota_gate(args)
    decision = _quota_guard(gate.check, args.provider, cost_usd=args.cost_usd or 0.0)
    _write(decision.to_dict(), args.json)
    return 0 if decision.allowed else 5


def _cmd_quota_limit(args: argparse.Namespace) -> int:
    """Set (or clear) the daily spend cap (USD)."""
    switches_only = args.require_pricing or args.allow_unpriced
    if not args.clear and args.daily_usd is None and not switches_only:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "a daily cap needs --daily-usd USD or --clear",
            "run `om quota limit --daily-usd 16` (or `--clear` to remove the cap)",
            recovery="fix-then-retry",
            exit_code=2,
        )
    gate = _quota_gate(args)
    options: dict[str, Any] = {}
    if args.clear:
        options["daily_limit_usd"] = None
    elif args.daily_usd is not None:
        options["daily_limit_usd"] = args.daily_usd
    if args.currency:
        options["currency"] = args.currency
    if args.require_pricing:
        options["require_pricing"] = True
    elif args.allow_unpriced:
        options["require_pricing"] = False
    _quota_guard(gate.configure, **options)
    _write(gate.status(), args.json)
    return 0


def _cmd_quota_balance(args: argparse.Namespace) -> int:
    """Report a provider's point balance and pause threshold."""
    gate = _quota_gate(args)
    if args.set_balance is not None or args.threshold is not None or args.unit:
        _quota_guard(
            gate.set_provider,
            args.provider,
            balance=args.set_balance,
            threshold=args.threshold,
            unit=args.unit,
        )
    _write(gate.provider_status(args.provider), args.json)
    return 0


def _cmd_quota_resume(args: argparse.Namespace) -> int:
    """Lift a quota pause — the only way out of ``paused_quota``."""
    gate = _quota_gate(args)
    result = _quota_guard(gate.resume, args.provider)
    _write({**result, "status": gate.status(args.provider)}, args.json)
    return 0


def _cmd_quota_pause(args: argparse.Namespace) -> int:
    """Pause the gate by hand."""
    gate = _quota_gate(args)
    paused = _quota_guard(gate.pause, args.reason, provider=args.provider)
    _write({"paused": paused}, args.json)
    return 0


def _cmd_quota_record(args: argparse.Namespace) -> int:
    """Record spend that was not reserved through the tool wrapper."""
    gate = _quota_gate(args)
    entry = _quota_guard(
        gate.record,
        args.provider,
        tool=args.tool,
        cost_usd=args.cost_usd or 0.0,
        points=args.points or 0.0,
        state=args.entry_state,
        failure_kind=args.failure_kind,
    )
    _write({"entry": entry, "status": gate.status(args.provider)}, args.json)
    return 0


# ---------------------------------------------------------------------------
# retention
# ---------------------------------------------------------------------------


def _retention_projects_dir(args: argparse.Namespace) -> Path:
    return Path(_service(args).projects_dir)


def _retention_policy(args: argparse.Namespace):
    """The retention policy in force: configured defaults plus CLI overrides."""
    from lib.retention import retention_policy

    overrides: dict[str, Any] = {}
    days = getattr(args, "retention_days", None)
    ratio = getattr(args, "delete_ratio", None)
    archive_dir = getattr(args, "archive_dir", None)
    if days is not None:
        overrides["retention_days"] = days
    if ratio is not None:
        overrides["delete_ratio"] = ratio
    if archive_dir:
        overrides["archive_dir"] = archive_dir
    return retention_policy(overrides=overrides or None)


def _retention_gate(args: argparse.Namespace):
    """The disk gate for this projects root."""
    from lib.disk_gate import DiskGate

    return DiskGate(watch_path=_retention_projects_dir(args))


def _retention_decision_log(args: argparse.Namespace, record: dict[str, Any]) -> None:
    """Record a disk-gate decision in the append-only retention log."""
    from lib.retention import append_decision

    try:
        append_decision(_retention_projects_dir(args), record)
    except OSError:
        pass


def _cmd_retention_plan(args: argparse.Namespace) -> int:
    """Scan the projects root and report what the policy would do.

    Read-only: the plan never moves a file. It is also the dry run of
    ``om retention apply``.
    """
    from lib.retention import plan_retention

    projects_dir = _retention_projects_dir(args)
    policy = _retention_policy(args)
    plan = plan_retention(projects_dir, policy)
    _write(plan.to_dict(), args.json)
    return 0


def _cmd_retention_apply(args: argparse.Namespace) -> int:
    """Apply the retention plan — a dry run unless ``--execute`` is given.

    The default is the dry run on purpose: archiving is a consequence for
    the operator's disk, and the archive layer is the only place anything
    goes. Nothing is ever deleted irreversibly.
    """
    from lib.retention import apply_plan, plan_retention

    projects_dir = _retention_projects_dir(args)
    policy = _retention_policy(args)
    plan = plan_retention(projects_dir, policy)
    execute = bool(getattr(args, "execute", False))
    if execute:
        _require_retention_confirm(args, plan)
    result = apply_plan(plan, execute=execute)
    result["decisions"] = [
        {
            "project_id": item.project_id,
            "action": item.action,
            "reason": item.reason,
            "bytes": item.bytes,
            "age_days": item.age_days,
            "reference_count": {
                "ledger": item.ledger_refs,
                "asset": item.asset_refs,
                "total": item.reference_count,
            },
        }
        for item in plan.decisions
    ]
    _write(result, args.json)
    return 0


def _require_retention_confirm(args: argparse.Namespace, plan: Any) -> None:
    """Archiving is consequential: it needs an explicit yes."""
    if getattr(args, "yes", False):
        return
    units = [item.project_id for item in plan.archive_decisions]
    what = f"archive {len(units)} unit(s) into the archive layer: {', '.join(units) or '-'}"
    if sys.stdin.isatty():
        answer = input(f"{what} — confirm? [y/N] ").strip().lower()
        if answer in ("y", "yes"):
            return
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"{what} aborted by the operator",
            "re-run and confirm, or pass --yes",
            recovery="retry",
            exit_code=2,
        )
    raise ApiError(
        ErrorCode.VALIDATION_ERROR,
        f"{what} needs explicit confirmation",
        "re-run with --yes (non-interactive mode never assumes consent)",
        recovery="fix-then-retry",
        context={"units": units},
        exit_code=2,
    )


def _cmd_retention_status(args: argparse.Namespace) -> int:
    """Disk pressure, the policy in force and what is already archived."""
    from lib.retention import archive_inventory, retention_policy

    projects_dir = _retention_projects_dir(args)
    gate = _retention_gate(args)
    disk = gate.status(refresh=bool(getattr(args, "refresh", False)))
    inventory = archive_inventory(projects_dir)
    payload = {
        "disk": disk,
        "policy": retention_policy().to_dict(),
        "archive": inventory,
        "archive_bytes": sum(int(item.get("bytes") or 0) for item in inventory),
    }
    _write(payload, args.json)
    return 0


def _cmd_retention_check(args: argparse.Namespace) -> int:
    """May a new paid submission start? Exit code 5 means "no"."""
    gate = _retention_gate(args)
    decision = gate.check_submission(refresh=True)
    _write(decision.to_dict(), args.json)
    return 0 if decision.allowed else 5


def _cmd_retention_pause(args: argparse.Namespace) -> int:
    """Pause new submissions by hand."""
    gate = _retention_gate(args)
    result = gate.pause(getattr(args, "reason", None) or "manual_pause")
    _retention_decision_log(
        args,
        {"kind": "disk_gate", "action": "pause", "reason": getattr(args, "reason", None)},
    )
    _write(result, args.json)
    return 0


def _cmd_retention_resume(args: argparse.Namespace) -> int:
    """Lift the pause — the only way out of a paused disk gate."""
    gate = _retention_gate(args)
    result = gate.resume()
    _retention_decision_log(args, {"kind": "disk_gate", "action": "resume"})
    _write(result, args.json)
    return 0


def _cmd_retention_restore(args: argparse.Namespace) -> int:
    """Bring an archived unit back into the active projects tree."""
    from lib.retention import RetentionError, restore_project

    projects_dir = _retention_projects_dir(args)
    try:
        result = restore_project(args.project, projects_dir)
    except RetentionError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"cannot restore {args.project!r}: {exc}",
            "run `om retention status` to see what is in the archive layer",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc
    _write(result, args.json)
    return 0


# ---------------------------------------------------------------------------
# factory clock (CARD-T08 wake source / CARD-T09 wake consumer)
# ---------------------------------------------------------------------------


def _factory_state_dir(args: argparse.Namespace) -> Path:
    """Where the wake log and the consumer offset live."""
    from lib.paths import FACTORY_STATE_DIR

    override = getattr(args, "state_dir", None)
    return Path(override) if override else FACTORY_STATE_DIR


def _print_wake(event: Any, key: str, as_json: bool) -> None:
    """One wake line — the agent layer's cue to look at a project."""
    if as_json:
        line = json.dumps({**event.to_dict(), "idempotency_key": key}, ensure_ascii=False)
    else:
        line = (
            f"wake {event.id}\t{event.project_id}\t{event.stage}\t"
            f"{event.checkpoint_ts}\t{event.reason}"
        )
    sys.stdout.write(_encoding_safe(line + "\n", sys.stdout))
    sys.stdout.flush()


def _mark_factory_context() -> None:
    """Mark this process as a factory/daemon run (T15b human guard).

    :func:`lib.batch_approval.assert_human_caller` refuses a batch approval
    while ``OM_FACTORY_CONTEXT`` is set. The mark has to be process-level, not
    a parameter: every subprocess this factory run starts inherits it, so a
    daemon cannot approve a batch through a child process.
    """
    from lib.batch_approval import FACTORY_CONTEXT_ENV

    os.environ[FACTORY_CONTEXT_ENV] = "1"


def _cmd_factory(args: argparse.Namespace) -> int:
    """Emit wake events. The clock wakes the agent; it never advances a stage."""
    # A factory run is not a human: mark the process before anything else so
    # the human-approval guard (T15b) is live for this run and its children.
    _mark_factory_context()
    from lib.factory_events import (
        REASON_CHECKPOINT_CHANGED,
        REASON_INTERVAL,
        WILDCARD,
        emit_checkpoint_wakes,
        emit_wake,
        events_path,
    )

    if not args.watch_checkpoints and args.interval is None and not args.once:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "factory has no wake mode",
            "pass --interval SECONDS for a fixed tick, or --watch-checkpoints for checkpoint changes",
            recovery="fix-then-retry",
            exit_code=2,
        )
    if args.count is not None and args.count < 1:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"--count must be >= 1, got {args.count}",
            "pass --count 1 or more",
            recovery="fix-then-retry",
            exit_code=2,
        )
    if args.interval is not None and args.interval <= 0:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"--interval must be > 0, got {args.interval}",
            "pass a positive interval in seconds",
            recovery="fix-then-retry",
            exit_code=2,
        )

    state_dir = _factory_state_dir(args)
    projects_dir = Path(args.projects_dir) if args.projects_dir else None
    mode = "checkpoint" if args.watch_checkpoints else "interval"
    reason = args.reason or (
        REASON_CHECKPOINT_CHANGED if mode == "checkpoint" else REASON_INTERVAL
    )

    emitted: list[Any] = []
    deadline = time.monotonic() + args.duration if args.duration else None
    while True:
        if mode == "checkpoint":
            batch = emit_checkpoint_wakes(
                projects_dir=projects_dir, state_dir=state_dir
            )
        else:
            batch = [
                emit_wake(
                    project_id=args.project or WILDCARD,
                    stage=args.stage or WILDCARD,
                    reason=reason,
                    state_dir=state_dir,
                )
            ]
        emitted.extend(batch)
        if args.once:
            break
        if mode == "checkpoint" and args.interval is None:
            break
        if args.count is not None and len(emitted) >= args.count:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(args.interval)

    payload = {
        "mode": mode,
        "emitted_count": len(emitted),
        "events_path": str(events_path(state_dir)),
        "events": [event.to_dict() for event in emitted],
    }
    if args.json:
        _write(payload, True)
    else:
        _write(
            {
                "mode": mode,
                "emitted": len(emitted),
                "events_path": payload["events_path"],
            },
            False,
        )
        for event in emitted:
            sys.stdout.write(
                _encoding_safe(
                    f"  wake {event.id}\t{event.project_id}\t{event.stage}\t"
                    f"{event.checkpoint_ts}\t{event.reason}\n",
                    sys.stdout,
                )
            )
    return 0


def _cmd_agent_run(args: argparse.Namespace) -> int:
    """Consume wake events; one idempotency key authorises at most one advance."""
    # The consumer is the daemon side of the factory: same human-approval
    # guard as the emitter (T15b).
    _mark_factory_context()
    from lib.factory_consumer import consume_events, load_offset, offset_path

    if not args.watch:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "agent-run has no one-shot mode",
            "run 'om agent-run --watch' to consume wake events",
            recovery="fix-then-retry",
            exit_code=2,
        )
    if args.max_events is not None and args.max_events < 1:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"--max-events must be >= 1, got {args.max_events}",
            "pass --max-events 1 or more",
            recovery="fix-then-retry",
            exit_code=2,
        )
    if args.interval <= 0:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"--interval must be > 0, got {args.interval}",
            "pass a positive interval in seconds",
            recovery="fix-then-retry",
            exit_code=2,
        )
    state_dir = _factory_state_dir(args)
    totals = {"delivered": 0, "duplicates": 0, "skipped": 0}
    deadline = time.monotonic() + args.duration if args.duration else None
    while True:
        remaining = (
            None if args.max_events is None else args.max_events - totals["delivered"]
        )
        if remaining is not None and remaining <= 0:
            break
        result = consume_events(
            state_dir=state_dir,
            handler=lambda event, key: _print_wake(event, key, args.json),
            max_events=remaining,
        )
        totals["delivered"] += result["delivered_count"]
        totals["duplicates"] += result["duplicates"]
        totals["skipped"] += result["skipped"]
        if args.once:
            break
        if args.max_events is not None and totals["delivered"] >= args.max_events:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(args.interval)

    summary = {
        "delivered": totals["delivered"],
        "duplicates": totals["duplicates"],
        "skipped": totals["skipped"],
        "last_event_id": load_offset(state_dir).last_event_id,
        "offset_path": str(offset_path(state_dir)),
    }
    if args.json:
        sys.stdout.write(_encoding_safe(json.dumps(summary, ensure_ascii=False) + "\n", sys.stdout))
    else:
        _write(summary, False)
    sys.stdout.flush()
    return 0


def _cmd_qa(args: argparse.Namespace) -> int:
    """Deterministic review gate; exit 0 only when nothing blocking remains."""
    from shortdrama import qa

    service = _service(args)
    project_dir = service.projects_dir / args.project
    result = qa.review(project_dir, args.stage, episode=getattr(args, "episode", "ep01") or "ep01")
    _write(result, args.json)
    return 0 if result["passed"] else 1


def _cmd_checkpoint_approve(args: argparse.Namespace) -> int:
    """Promote an awaiting_human checkpoint after a human reviewed its files."""
    if getattr(args, "batch", None):
        if args.project or args.stage:
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                "`om checkpoint approve` takes --batch or --project/--stage, "
                "not both",
                "drop --project/--stage to approve a batch, or drop --batch to "
                "approve one checkpoint",
                recovery="fix-then-retry",
                exit_code=2,
            )
        return _cmd_checkpoint_approve_batch(args)
    if not args.project or not args.stage:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "`om checkpoint approve` needs --project and --stage, or --batch",
            "approve one checkpoint with --project/--stage, or a whole batch "
            "with --batch <batch_id>",
            recovery="fix-then-retry",
            exit_code=2,
        )
    service = _service(args)
    stage = args.stage
    checkpoint = read_checkpoint(service.projects_dir, args.project, stage)
    if checkpoint is None:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"no checkpoint for stage '{stage}' in project '{args.project}'",
            "run the stage first, then approve its generated files",
            recovery="do-X-first",
            exit_code=2,
        )
    if checkpoint.get("status") == "completed" and checkpoint.get("human_approved"):
        _write({"stage": stage, "project": args.project, "status": "already-approved"}, args.json)
        return 0
    metadata = dict(checkpoint.get("metadata") or {})
    metadata["approved_note"] = args.note or ""
    path = write_checkpoint(
        service.projects_dir,
        args.project,
        stage,
        "completed",
        checkpoint.get("artifacts") or {},
        pipeline_type=checkpoint.get("pipeline_type"),
        style_playbook=checkpoint.get("style_playbook"),
        checkpoint_policy=checkpoint.get("checkpoint_policy") or "manual_all",
        human_approval_required=True,
        human_approved=True,
        review=checkpoint.get("review"),
        cost_snapshot=checkpoint.get("cost_snapshot"),
        metadata=metadata,
    )
    _write(
        {"stage": stage, "project": args.project, "status": "completed",
         "human_approved": True, "checkpoint": str(path)},
        args.json,
    )
    return 0


def _cmd_batch_create(args: argparse.Namespace) -> int:
    """Declare a batch approval (T15b): one human decision, up to five gates."""
    from lib.batch_approval import BatchApprovalError, create_batch

    items = [part.strip() for part in (args.items or "").split(",") if part.strip()]
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    try:
        manifest = create_batch(
            args.stage,
            items,
            args.approver,
            batch_id=getattr(args, "batch_id", None),
            state_dir=state_dir,
        )
    except BatchApprovalError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            "fix the batch arguments (1-5 items of '<project_id>:<stage>', one "
            "stage, a non-empty approver) and retry",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc
    _write(
        {
            "batch_id": manifest["batch_id"],
            "stage": manifest["stage"],
            "items": manifest["items"],
            "approver": manifest["approver"],
            "created_at": manifest["created_at"],
            "status": "created",
        },
        args.json,
    )
    return 0


def _cmd_checkpoint_approve_batch(args: argparse.Namespace) -> int:
    """Approve every checkpoint of a batch (T15b)."""
    from lib.batch_approval import (
        BatchApprovalError,
        RollbackIncompleteError,
        approve_batch,
    )

    service = _service(args)
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    try:
        result = approve_batch(
            args.batch,
            service.projects_dir,
            state_dir=state_dir,
            note=args.note,
        )
    except RollbackIncompleteError as exc:
        # The batch could not be undone: some checkpoints still hold the batch
        # write. That is a partial state, not a usage error.
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            str(exc),
            "repair the named checkpoints by hand before re-running the batch",
            recovery="ask-human",
            side_effects="partial",
            exit_code=1,
        ) from exc
    except BatchApprovalError as exc:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            "fix the batch (create it with `om batch create`, then approve it "
            "from a human shell)",
            recovery="fix-then-retry",
            exit_code=2,
        ) from exc
    _write(result, args.json)
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    if getattr(args, "real", False):
        if args.mock:
            raise ApiError(
                ErrorCode.VALIDATION_ERROR,
                "`om demo` accepts either --mock or --real, not both",
                "re-run with exactly one of --mock / --real",
                recovery="fix-then-retry",
                exit_code=2,
            )
        return _cmd_demo_real(args)
    if not args.mock:
        raise ApiError(
            ErrorCode.VALIDATION_ERROR,
            "`om demo` requires --mock in M0 (real generation is M1)",
            "re-run: om demo --mock",
            recovery="fix-then-retry",
            exit_code=2,
        )
    service = _service(args)
    project, episode = "demo", "ep01"
    episode_dir = service.projects_dir / project / episode
    episode_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = episode_dir / "episode_manifest.json"
    created_manifest = False
    if not manifest_path.exists():
        manifest_path.write_text(
            json.dumps(EPISODE_MANIFEST_TEMPLATE, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        created_manifest = True

    store = ReviewStore(project, episode, service.projects_dir)
    seeded_items = []
    demo_items = [
        dict(
            review_id="r_demo_hook",
            stage="shot_gen",
            slot="sh_001",
            candidates=["sh_001_v1.mp4", "sh_001_v2.mp4"],
            criteria=["face_similarity", "motion"],
            priority=0,
            priority_reasons=["hook"],
        ),
        dict(
            review_id="r_demo_reaction",
            stage="shot_gen",
            slot="sh_002",
            candidates=["sh_002_v1.mp4"],
            criteria=["motion"],
            priority=0,
            priority_reasons=["character_consistency"],
        ),
    ]
    for spec in demo_items:
        try:
            store.get(spec["review_id"])
        except UnknownReviewError:
            store.add_item(ReviewItem(project=project, episode=episode, **spec))
            seeded_items.append(spec["review_id"])

    result = {
        "mock": True,
        "project_id": project,
        "episode_id": episode,
        "episode_dir": str(episode_dir),
        "created_manifest": created_manifest,
        "seeded_items": seeded_items,
        "external_api_calls": 0,
        "next": [
            f"om review list --episode {episode} --json",
            f"om review decide r_demo_hook --action accept --yes",
            "om review stats --json",
        ],
    }
    if args.json:
        _write(result, True)
    else:
        _write(
            {
                "mock": True,
                "episode": episode,
                "created_manifest": created_manifest,
                "seeded_items": seeded_items,
            },
            False,
        )
        sys.stdout.write("next:\n")
        for step in result["next"]:
            sys.stdout.write(f"  {step}\n")
    return 0


# ---------------------------------------------------------------------------
# brief queue (CARD-T15c)
# ---------------------------------------------------------------------------


def _brief_queue(args: argparse.Namespace):
    """Build the queue from flags + env. The queue owns its own state dir."""
    from lib.brief_queue import BriefQueue

    kwargs: dict[str, Any] = {}
    if getattr(args, "state_dir", None):
        kwargs["state_dir"] = Path(args.state_dir)
    p0_limit = getattr(args, "p0_limit", None)
    if p0_limit not in (None, ""):
        kwargs["p0_daily_limit"] = p0_limit
    if getattr(args, "published_ledger", None):
        kwargs["published_ledger"] = Path(args.published_ledger)
    window = getattr(args, "published_window_days", None)
    if window is not None:
        kwargs["published_window_days"] = window
    return BriefQueue(**kwargs)


def _brief_error(exc: Exception) -> ApiError:
    """Map a queue rejection onto the shared §10.3 envelope (no new codes)."""
    from lib import brief_queue as bq

    context: dict[str, Any] = {}
    if isinstance(exc, bq.NoRunnableBriefError):
        return ApiError(
            ErrorCode.NOTHING_PENDING,
            str(exc),
            f"queue a brief with `om brief add`, or raise {bq.P0_LIMIT_ENV}; "
            "`om brief status --json` shows what is blocked and why",
            recovery="fix-then-retry",
            context={"blocked": exc.blocked, "reason": "no_runnable_brief"},
        )
    if isinstance(exc, bq.IllegalTransitionError):
        allowed = ", ".join(exc.allowed) or "nothing (terminal state)"
        context = {
            "reason": "illegal_transition",
            "brief_id": exc.brief_id,
            "current": exc.current,
            "target": exc.target,
            "allowed": exc.allowed,
        }
        return ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            f"allowed moves from '{exc.current}': {allowed}",
            recovery="fix-then-retry",
            context=context,
        )
    if isinstance(exc, bq.P0DailyCapError):
        context = {
            "reason": "p0_daily_cap",
            "brief_id": exc.brief_id,
            "used": exc.used,
            "limit": exc.limit,
            "day": exc.day,
        }
        return ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            f"the brief stays queued; raise {bq.P0_LIMIT_ENV} or wait for "
            f"{exc.day} to roll over, or take a P1/P2 brief instead",
            recovery="fix-then-retry",
            context=context,
        )
    if isinstance(exc, bq.PublishedLedgerError):
        return ApiError(
            ErrorCode.VALIDATION_ERROR,
            str(exc),
            "fix the published ledger file (one JSON object per line with "
            "title/topic and published_at), or drop --published-ledger",
            recovery="fix-then-retry",
            context={"reason": "published_ledger_unusable"},
        )
    return ApiError(
        ErrorCode.VALIDATION_ERROR,
        str(exc),
        "check the arguments; `om brief status --json` shows the live queue",
        recovery="fix-then-retry",
    )


def _brief_tags(raw: Optional[str]) -> list[str]:
    return [tag.strip() for tag in (raw or "").split(",") if tag.strip()]


def _cmd_brief_add(args: argparse.Namespace) -> int:
    """Queue one brief, or a whole 选题库 file with ``--from``."""
    from lib import brief_queue as bq
    from lib.brief_sources import SourceError, ManualSource

    queue = _brief_queue(args)
    if args.from_file:
        try:
            candidates = ManualSource(Path(args.from_file)).collect()
        except (SourceError, OSError) as exc:
            raise _brief_error(BriefQueueError := bq.BriefQueueError(str(exc)))
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for candidate in candidates:
            try:
                result = queue.add_candidate(candidate)
            except bq.BriefQueueError as exc:
                rejected.append({
                    "title": candidate.title,
                    "priority": candidate.priority,
                    "error": str(exc),
                })
                continue
            accepted.append(result["brief"])
        document = {
            "mode": "import",
            "source": str(args.from_file),
            "total": len(candidates),
            "accepted_count": len(accepted),
            "rejected_count": len(rejected),
            "briefs": accepted,
            "rejected": rejected,
        }
        _write(document, args.json)
        return 0 if accepted or not candidates else 2
    if not args.title:
        raise _brief_error(bq.BriefQueueError("a brief title is required (or pass --from FILE)"))
    try:
        result = queue.add(
            args.title,
            priority=args.priority,
            topic=args.topic,
            summary=args.summary,
            tags=_brief_tags(args.tags),
            source={
                "kind": args.source_kind,
                "ref": args.source_ref,
                "recorded_at": args.source_recorded,
            },
        )
    except bq.BriefQueueError as exc:
        raise _brief_error(exc)
    _write(result, args.json)
    return 0


def _cmd_brief_list(args: argparse.Namespace) -> int:
    from lib import brief_queue as bq

    queue = _brief_queue(args)
    try:
        items = queue.list(state=args.state, priority=args.priority, limit=args.limit)
    except bq.BriefQueueError as exc:
        raise _brief_error(exc)
    _write(
        {
            "count": len(items),
            "state": args.state or "live",
            "briefs": [
                {
                    "brief_id": item["brief_id"],
                    "title": item["title"],
                    "topic": item.get("topic") or "",
                    "priority": item["priority"],
                    "state": item["state"],
                    "source": item.get("source") or {},
                    "created_at": item.get("created_at"),
                    "started_at": item.get("started_at"),
                    "finished_at": item.get("finished_at"),
                    "p0_deferred": bool(item.get("p0_deferred")),
                }
                for item in items
            ],
        },
        args.json,
    )
    return 0


def _cmd_brief_next(args: argparse.Namespace) -> int:
    """Hand out one runnable brief. Never advances a pipeline (§7.6)."""
    from lib import brief_queue as bq

    queue = _brief_queue(args)
    try:
        # The daily P0 cap is an operator policy applied at the command
        # boundary; the queue library itself stays a passive store.
        result = queue.next(
            peek=args.peek,
            owner=args.owner,
            allow_priorities=_brief_tags(args.only_priority) or None,
            enforce_p0_cap=True,
        )
    except bq.BriefQueueError as exc:
        raise _brief_error(exc)
    _write(result, args.json)
    return 0


def _cmd_brief_update(args: argparse.Namespace) -> int:
    """Priority, note, or a legal state move — recorded, never overwritten."""
    from lib import brief_queue as bq

    if not any([args.to, args.priority, args.note, args.reason and not args.to]):
        raise _brief_error(bq.BriefQueueError(
            "nothing to change: pass --to, --priority or --note"
        ))
    queue = _brief_queue(args)
    try:
        if args.priority:
            queue.set_priority(args.id, args.priority, reason=args.reason)
        if args.note:
            queue.note(args.id, args.note)
        item = queue.set_state(args.id, args.to, reason=args.reason, owner=args.owner, enforce_p0_cap=True) if args.to else queue.get(args.id)
    except bq.BriefQueueError as exc:
        raise _brief_error(exc)
    _write({"brief": item, "state": item["state"], "priority": item["priority"]}, args.json)
    return 0


def _cmd_brief_status(args: argparse.Namespace) -> int:
    _write(_brief_queue(args).status(), args.json)
    return 0


def _cmd_brief_rebuild(args: argparse.Namespace) -> int:
    """Re-derive the snapshot from the append-only log (crash recovery)."""
    _write(_brief_queue(args).rebuild_snapshot(), args.json)
    return 0


# ---------------------------------------------------------------------------
# sampling (CARD-T16)
# ---------------------------------------------------------------------------


def _sampling_error(exc: Exception) -> ApiError:
    """Map a sampler rejection onto the shared §10.3 envelope (no new codes)."""
    return ApiError(
        ErrorCode.VALIDATION_ERROR,
        str(exc),
        "check the sampler arguments (`om sampling plan|record|status --help`)",
        recovery="fix-then-retry",
        context={"reason": "invalid_sampling_input"},
    )


def _sampling_units(raw: str) -> list[str]:
    """Split the comma separated ``--units`` list."""
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _cmd_sampling_plan(args: argparse.Namespace) -> int:
    """Draw one day's sample for a stage and persist the plan (seed included)."""
    from lib import sampling

    units = _sampling_units(args.units)
    if not units:
        raise _sampling_error(sampling.SamplingError("--units must list at least one approval unit"))
    try:
        plan = sampling.plan_day(
            args.stage,
            units,
            seed=args.seed,
            state_dir=getattr(args, "state_dir", None),
        )
    except sampling.SamplingError as exc:
        raise _sampling_error(exc)
    _write(plan, True)
    return 0


def _cmd_sampling_record(args: argparse.Namespace) -> int:
    """Append one review record for a sampled unit (append-only, never a verdict)."""
    from lib import sampling

    try:
        payload = sampling.record(
            args.unit,
            args.severity or [],
            args.reviewer,
            args.batch_verdict,
            stage=getattr(args, "stage", None),
            day=getattr(args, "day", None),
            state_dir=getattr(args, "state_dir", None),
            approver=getattr(args, "approver", None),
            approval_batch_id=getattr(args, "approval_batch_id", None),
            blind_note=getattr(args, "blind_note", None),
            review_seconds=getattr(args, "review_seconds", None),
        )
    except sampling.SamplingError as exc:
        raise _sampling_error(exc)
    _write(payload, True)
    return 0


def _cmd_sampling_status(args: argparse.Namespace) -> int:
    """Report the sampling caliber for one stage (or every stage)."""
    from lib import sampling

    try:
        payload = sampling.status(
            getattr(args, "stage", None),
            state_dir=getattr(args, "state_dir", None),
        )
    except sampling.SamplingError as exc:
        raise _sampling_error(exc)
    _write(payload, args.json)
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="machine-readable output")


def _add_retention_overrides(parser: argparse.ArgumentParser) -> None:
    """Policy overrides for the retention commands.

    The configured defaults are the policy; these flags exist so an
    operator can try a different window or ratio without editing the
    repository configuration.
    """
    parser.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="retention window in days (default: the configured value, 90)",
    )
    parser.add_argument(
        "--delete-ratio",
        type=float,
        default=None,
        help="share of the footprint that may leave the active tree (default: 0.744)",
    )
    parser.add_argument(
        "--archive-dir",
        type=Path,
        default=None,
        help="archive layer path (default: projects/_archive)",
    )
def _add_brief_common(parser: argparse.ArgumentParser) -> None:
    """Queue state lives in repository state, never under ``projects/``."""
    parser.add_argument("--state-dir", default=None,
                        help=f"brief queue state dir (default: {bq_default_hint()})")
    parser.add_argument("--p0-limit", default=None,
                        help="daily P0 start cap: a whole number, or off/none for unlimited")
    parser.add_argument("--published-ledger", default=None,
                        help="JSONL of already-published titles/topics to dedup against")
    parser.add_argument("--published-window-days", type=int, default=None,
                        help="how far back a published match blocks (default 30)")
    _add_json(parser)


def bq_default_hint() -> str:
    try:
        # risk:suppressed-warning reason:"the two names are imported only to quote their env var names in the help text; the F401 is intentional" owner:@kevinwanghd reviewed:2026-12-10
        from lib.brief_queue import P0_LIMIT_ENV, STATE_DIR_ENV  # noqa: F401

        return f".state/brief, or ${STATE_DIR_ENV}"
    except ImportError:  # pragma: no cover - import failure is a real bug
        return ".state/brief"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="om",
        description="OpenMontage short-drama CLI (M0: local files only, zero external API calls).",
    )
    parser.add_argument("--projects-dir", type=Path, default=None,
                        help="projects root (default: OPENMONTAGE_PROJECTS_DIR or ./projects)")
    parser.add_argument("--bindings-dir", type=Path, default=None,
                        help="bindings root (default: ./bindings)")
    parser.add_argument("--verbose", action="store_true",
                        help="include absolute media paths (REV-09 / X-12)")
    commands = parser.add_subparsers(dest="command", required=True)

    review = commands.add_parser("review", help="review queue and decisions")
    review_sub = review.add_subparsers(dest="review_command", required=True)

    p = review_sub.add_parser("list", help="list pending review items")
    p.add_argument("--episode")
    p.add_argument("--stage")
    p.add_argument("--priority", type=int)
    p.add_argument("--stale", action="store_true", help="decisions made on superseded candidates")
    p.add_argument("--creative-recheck", action="store_true",
                   help="DIR-04: draw the seeded creative-gate human re-check queue")
    _add_json(p)
    p.set_defaults(func=_cmd_review_list)

    p = review_sub.add_parser("show", help="show one review item and its decision")
    p.add_argument("review_id")
    _add_json(p)
    p.set_defaults(func=_cmd_review_show)

    p = review_sub.add_parser("decide", help="record a decision (six canonical actions)")
    p.add_argument("review_id")
    p.add_argument("--action", required=True,
                   help="accept|reject|pick-variant|edit-prompt|send-back|skip (hyphen or underscore)")
    p.add_argument("--candidate")
    p.add_argument("--reason", help="REASON_CODE (required for reject)")
    p.add_argument("--note", default="")
    p.add_argument("--prompt-patch")
    p.add_argument("--override", action="store_true", help="human resolves an UNKNOWN")
    p.add_argument("--evidence", default="", help="required with --override")
    p.add_argument("--candidate-version")
    p.add_argument("--gate-type", choices=["creative", "technical"],
                   help="v2.5 DIR-02: which gate this decision closes; a "
                        "creative approval requires a prior technical PASS")
    p.add_argument("--yes", action="store_true", help="confirm consequential actions")
    p.add_argument("--dry-run", action="store_true", help="validate without writing")
    _add_json(p)
    p.set_defaults(func=_cmd_review_decide)

    p = review_sub.add_parser("policy", help="show or update an episode review policy")
    p.add_argument("episode")
    p.add_argument("--mode", choices=["all", "sampled"])
    p.add_argument("--ratio", type=float)
    _add_json(p)
    p.set_defaults(func=_cmd_review_policy)

    p = review_sub.add_parser("batch", help="REV-07 batch precondition check")
    p.add_argument("--episode", required=True)
    p.add_argument("--dry-run", action="store_true")
    _add_json(p)
    p.set_defaults(func=_cmd_review_batch)

    p = review_sub.add_parser("undo", help="compensate a decision (REV-13, append-only)")
    p.add_argument("review_id")
    p.add_argument("--reason", required=True)
    _add_json(p)
    p.set_defaults(func=_cmd_review_undo)

    p = review_sub.add_parser("watch", help="whole-film watch surface (REV-11)")
    p.add_argument("episode")
    p.add_argument("--stage", choices=list(WATCH_STAGES), required=True)
    p.add_argument("--verify", action="store_true",
                   help="record a full_watch decision for the current media version")
    p.add_argument("--watched-seconds", type=float, default=None,
                   help="playback progress asserted by the operator")
    p.add_argument("--hook", help="DIR-05 creative judgment: does the hook grab?")
    p.add_argument("--emotion", help="DIR-05 creative judgment: does the emotion land?")
    p.add_argument("--pacing", help="DIR-05 creative judgment: does the rhythm hold?")
    _add_json(p)
    p.set_defaults(func=_cmd_review_watch)

    p = review_sub.add_parser("stats", help="review and shot statistics (REV-01)")
    p.add_argument("--episode")
    _add_json(p)
    p.set_defaults(func=_cmd_review_stats)

    p = commands.add_parser("doctor", help="profile health: GREEN / DEGRADED / BLOCKED")
    p.add_argument("--profile")
    _add_json(p)
    p.set_defaults(func=_cmd_doctor)

    profile = commands.add_parser("profile", help="inspect or switch binding profiles")
    profile_sub = profile.add_subparsers(dest="profile_command", required=True)
    p = profile_sub.add_parser("list", help="list registered profiles")
    _add_json(p)
    p.set_defaults(func=_cmd_profile_list)
    p = profile_sub.add_parser("use", help="switch the active profile (writes decision_log)")
    p.add_argument("name")
    p.add_argument("--yes", action="store_true")
    _add_json(p)
    p.set_defaults(func=_cmd_profile_use)

    checkpoint = commands.add_parser(
        "checkpoint", help="approve generated stage files after human review"
    )
    checkpoint_sub = checkpoint.add_subparsers(dest="checkpoint_command", required=True)
    p = checkpoint_sub.add_parser(
        "approve", help="promote an awaiting_human checkpoint to completed"
    )
    p.add_argument("--project", default=None)
    p.add_argument("--stage", default=None)
    p.add_argument("--batch", default=None,
                   help="approve a whole batch created by `om batch create`")
    p.add_argument("--state-dir", default=None,
                   help="batch manifest directory (default: .state/approvals)")
    p.add_argument("--note", default=None, help="what the reviewer checked")
    _add_json(p)
    p.set_defaults(func=_cmd_checkpoint_approve)

    batch = commands.add_parser(
        "batch", help="batch approval of stage checkpoints (T15b)"
    )
    batch_sub = batch.add_subparsers(dest="batch_command", required=True)
    p = batch_sub.add_parser(
        "create", help="declare a batch of checkpoints one human approves at once"
    )
    p.add_argument("--stage", required=True, help="stage every item belongs to")
    p.add_argument("--items", required=True,
                   help="comma-separated '<project_id>:<stage>' items (1-5)")
    p.add_argument("--approver", required=True, help="who approves the batch")
    p.add_argument("--batch-id", dest="batch_id", default=None,
                   help="batch id (default: generated)")
    p.add_argument("--state-dir", default=None,
                   help="batch manifest directory (default: .state/approvals)")
    _add_json(p)
    p.set_defaults(func=_cmd_batch_create)

    qa_parser = commands.add_parser(
        "qa", help="run the deterministic review gate for a project/stage"
    )
    qa_parser.add_argument("--project", required=True)
    qa_parser.add_argument("--stage", default="shot_gen",
                           choices=["keyframe", "shot_gen", "assembly", "delivery"])
    qa_parser.add_argument("--episode", default="ep01")
    _add_json(qa_parser)
    qa_parser.set_defaults(func=_cmd_qa)

    ledger = commands.add_parser(
        "ledger", help="reconcile UNKNOWN billing entries after provider checks"
    )
    ledger_sub = ledger.add_subparsers(dest="ledger_command", required=True)
    p = ledger_sub.add_parser("reconcile", help="mark an UNKNOWN entry resolved")
    p.add_argument("--project", required=True)
    p.add_argument("--episode", required=True)
    p.add_argument("--entry-id", required=True)
    p.add_argument("--state", required=True, choices=["free", "billed"])
    p.add_argument("--note", default=None)
    p.add_argument("--force", action="store_true")
    _add_json(p)
    p.set_defaults(func=_cmd_ledger_reconcile)

    p = commands.add_parser(
        "accept",
        help="freeze an accepted project into the append-only acceptance ledger",
    )
    p.add_argument("project", nargs="?", help="project id to accept")
    p.add_argument(
        "--backfill",
        action="store_true",
        help=(
            "拒绝执行：PRD §1.2 不做历史回填（账本从新项目开始累积）。"
            "保留此参数只为给出明确错误"
        ),
    )
    p.add_argument(
        "--derived-from",
        dest="derived_from",
        default=None,
        help="source plan id recorded as derived_from (variant lineage)",
    )
    _add_json(p)
    p.set_defaults(func=_cmd_accept)

    p = commands.add_parser(
        "plan", help="resolve stages/slots and list applicable lessons (read-only)"
    )
    p.add_argument("--project", default="demo")
    p.add_argument("--episode", default="ep01")
    p.add_argument("--profile", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_plan)

    lesson = commands.add_parser(
        "lesson", help="capture and inspect governance lessons (v2.6 LESSON-02)"
    )
    lesson_sub = lesson.add_subparsers(dest="lesson_command", required=True)

    p = lesson_sub.add_parser(
        "capture", help="record a user objection as a structured pending lesson"
    )
    p.add_argument("--reason-code", required=True,
                   help="registered reason code (lib/review.py REASON_CODES)")
    p.add_argument("--stage", required=True, help="stage where the objection applies")
    p.add_argument("--evidence", required=True, help="what the user said, quoted")
    p.add_argument("--enforcement", choices=["soft", "hard"], default="soft",
                   help="soft (default) records; hard requires predicate + fixture")
    p.add_argument("--fix", default="", help="the corrective rule")
    p.add_argument("--regression", default="", help="what happened (incident description)")
    p.add_argument("--predicate-kind", default=None,
                   help="registered predicate primitive (required for hard)")
    p.add_argument("--fixture", default=None,
                   help="regression fixture path taken from the real incident (hard only)")
    p.add_argument("--root", type=Path, default=None,
                   help="repository root that holds .governance/ (default: repo root)")
    _add_json(p)
    p.set_defaults(func=_cmd_lesson_capture)

    p = lesson_sub.add_parser("list", help="list lessons from the repository lesson file")
    p.add_argument("--path", type=Path, default=None, help="lesson file (default: repository.yml)")
    _add_json(p)
    p.set_defaults(func=_cmd_lesson_list)

    quota = commands.add_parser(
        "quota", help="quota hard gate: daily spend cap, point balances, pauses"
    )
    quota_sub = quota.add_subparsers(dest="quota_command", required=True)

    p = quota_sub.add_parser("status", help="show spend, limits, balances and pauses")
    p.add_argument("--provider", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_status)

    p = quota_sub.add_parser(
        "check", help="ask the gate whether a new paid submission may happen"
    )
    p.add_argument("--provider", default=None)
    p.add_argument("--cost-usd", type=_non_negative_float, default=0.0)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_check)

    p = quota_sub.add_parser("limit", help="set or clear the daily spend cap in USD")
    p.add_argument("--daily-usd", type=_non_negative_float, default=None)
    p.add_argument("--clear", action="store_true", help="remove the daily cap")
    p.add_argument("--currency", default=None)
    p.add_argument(
        "--require-pricing",
        action="store_true",
        help="refuse paid calls that cannot be priced (the default: a cap cannot cover them)",
    )
    p.add_argument(
        "--allow-unpriced",
        action="store_true",
        help="allow paid calls that cannot be priced again (the state file wins over config.yaml)",
    )
    _add_json(p)
    p.set_defaults(func=_cmd_quota_limit)

    p = quota_sub.add_parser(
        "balance", help="report or set a provider's point balance and threshold"
    )
    p.add_argument("--provider", required=True)
    p.add_argument("--set-balance", type=float, default=None)
    p.add_argument("--threshold", type=float, default=None)
    p.add_argument("--unit", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_balance)

    p = quota_sub.add_parser("resume", help="lift a quota pause (explicit action)")
    p.add_argument("--provider", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_resume)

    p = quota_sub.add_parser("pause", help="pause the gate by hand")
    p.add_argument("--reason", default="manual_pause")
    p.add_argument("--provider", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_pause)

    p = quota_sub.add_parser("record", help="record spend that bypassed the wrapper")
    p.add_argument("--provider", required=True)
    p.add_argument("--tool", default=None)
    p.add_argument("--cost-usd", type=_non_negative_float, default=0.0)
    p.add_argument("--points", type=_non_negative_float, default=0.0)
    p.add_argument(
        "--entry-state", dest="entry_state", default="completed",
        choices=["completed", "unknown", "failed"],
    )
    p.add_argument("--failure-kind", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_quota_record)

    retention = commands.add_parser(
        "retention",
        help="retention policy, archive layer and the disk gate (CARD-T17)",
    )
    retention_sub = retention.add_subparsers(dest="retention_command", required=True)

    p = retention_sub.add_parser(
        "plan", help="scan the projects root and report what would be archived"
    )
    _add_retention_overrides(p)
    _add_json(p)
    p.set_defaults(func=_cmd_retention_plan)

    p = retention_sub.add_parser(
        "apply", help="apply the retention plan (dry run unless --execute)"
    )
    p.add_argument(
        "--execute",
        action="store_true",
        help="actually move the units into the archive layer (default: dry run)",
    )
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    _add_retention_overrides(p)
    _add_json(p)
    p.set_defaults(func=_cmd_retention_apply)

    p = retention_sub.add_parser(
        "status", help="disk pressure, the policy in force and the archive layer"
    )
    p.add_argument(
        "--refresh",
        action="store_true",
        help="re-measure the disk instead of reporting the last reading",
    )
    _add_json(p)
    p.set_defaults(func=_cmd_retention_status)

    p = retention_sub.add_parser(
        "check", help="ask whether a new paid submission may start"
    )
    _add_json(p)
    p.set_defaults(func=_cmd_retention_check)

    p = retention_sub.add_parser("pause", help="pause new submissions by hand")
    p.add_argument("--reason", default="manual_pause")
    _add_json(p)
    p.set_defaults(func=_cmd_retention_pause)

    p = retention_sub.add_parser("resume", help="lift the disk gate pause")
    _add_json(p)
    p.set_defaults(func=_cmd_retention_resume)

    p = retention_sub.add_parser(
        "restore", help="bring an archived unit back into the projects tree"
    )
    p.add_argument("project", help="project id to restore")
    _add_json(p)
    p.set_defaults(func=_cmd_retention_restore)

    factory = commands.add_parser(
        "factory",
        help="emit wake events (resident clock; never writes a checkpoint)",
    )
    factory.add_argument(
        "--interval",
        type=float,
        default=None,
        help="fixed tick interval in seconds (e.g. 60)",
    )
    factory.add_argument(
        "--watch-checkpoints",
        action="store_true",
        help="emit a wake whenever a checkpoint timestamp changes",
    )
    factory.add_argument("--once", action="store_true", help="emit one wake and exit")
    factory.add_argument("--count", type=int, default=None, help="stop after N wakes")
    factory.add_argument(
        "--duration", type=float, default=None, help="stop after N seconds"
    )
    factory.add_argument("--project", default=None, help="project id of a tick wake")
    factory.add_argument("--stage", default=None, help="stage of a tick wake")
    factory.add_argument("--reason", default=None, help="reason recorded on the wake")
    factory.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="wake log directory (default: .state/factory)",
    )
    _add_json(factory)
    factory.set_defaults(func=_cmd_factory)

    agent_run = commands.add_parser(
        "agent-run", help="consume wake events emitted by the factory clock"
    )
    agent_run.add_argument(
        "--watch", action="store_true", help="poll the wake log for new wakes"
    )
    agent_run.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="poll interval in seconds (default 60)",
    )
    agent_run.add_argument(
        "--once", action="store_true", help="one pass over the wake log, then exit"
    )
    agent_run.add_argument(
        "--max-events", type=int, default=None, help="stop after N wakes"
    )
    agent_run.add_argument(
        "--duration", type=float, default=None, help="stop after N seconds"
    )
    agent_run.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="wake log directory (default: .state/factory)",
    )
    _add_json(agent_run)
    agent_run.set_defaults(func=_cmd_agent_run)
    provider = commands.add_parser(
        "provider", help="provider health and routing signals (CARD-T12)"
    )
    provider_sub = provider.add_subparsers(dest="provider_command", required=True)
    p = provider_sub.add_parser(
        "health", help="sliding-window success rate and circuit state per provider"
    )
    _add_json(p)
    p.set_defaults(func=_cmd_provider_health)

    brief = commands.add_parser(
        "brief", help="brief queue: sources, dedupe, priority and state (CARD-T15c)"
    )
    brief_sub = brief.add_subparsers(dest="brief_command", required=True)

    p = brief_sub.add_parser("add", help="queue one brief, or import a topic-library file")
    p.add_argument("title", nargs="?", default=None)
    p.add_argument("--from", dest="from_file", default=None,
                   help="JSON or JSONL topic-library file")
    p.add_argument("--priority", default="P2", choices=["P0", "P1", "P2"])
    p.add_argument("--topic", default=None)
    p.add_argument("--summary", default=None)
    p.add_argument("--tags", default=None, help="comma-separated tags")
    p.add_argument("--source-kind", dest="source_kind", default="manual")
    p.add_argument("--source-ref", dest="source_ref", default=None)
    p.add_argument("--source-recorded", dest="source_recorded", default=None)
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_add)

    p = brief_sub.add_parser("list", help="list queued/running/done briefs")
    p.add_argument("--state", default=None)
    p.add_argument("--priority", default=None)
    p.add_argument("--limit", type=int, default=None)
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_list)

    p = brief_sub.add_parser("next", help="claim one runnable brief (never advances a pipeline)")
    p.add_argument("--peek", action="store_true", help="show the choice without claiming it")
    p.add_argument("--only-priority", dest="only_priority", default=None,
                   help="comma-separated priorities to consider")
    p.add_argument("--owner", default=None)
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_next)

    p = brief_sub.add_parser("update", help="set priority, add a note, or move state")
    p.add_argument("id")
    p.add_argument("--to", default=None,
                   choices=["queued", "running", "done", "dropped"])
    p.add_argument("--priority", default=None, choices=["P0", "P1", "P2"])
    p.add_argument("--note", default=None)
    p.add_argument("--reason", default=None)
    p.add_argument("--owner", default=None)
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_update)

    p = brief_sub.add_parser("status", help="backlog, empty queue and today's P0 usage")
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_status)

    p = brief_sub.add_parser("rebuild", help="re-derive the snapshot from the append-only log")
    _add_brief_common(p)
    p.set_defaults(func=_cmd_brief_rebuild)

    sampling = commands.add_parser(
        "sampling", help="sample the review gates and report the sampling caliber"
    )
    sampling_sub = sampling.add_subparsers(dest="sampling_command", required=True)

    p = sampling_sub.add_parser("plan", help="draw one day's sample for a stage")
    p.add_argument("--stage", required=True, help="the stage whose units are sampled")
    p.add_argument("--units", required=True,
                   help="comma separated approval units (<project_id>:<stage>)")
    p.add_argument("--seed", type=int, default=None,
                   help="draw seed (default: drawn and recorded, so it is reproducible)")
    p.add_argument("--state-dir", default=None,
                   help="sampler state dir (default: .state/sampling)")
    _add_json(p)
    p.set_defaults(func=_cmd_sampling_plan)

    p = sampling_sub.add_parser("record", help="append one review record")
    p.add_argument("--unit", required=True, help="the sampled approval unit")
    p.add_argument("--severity", action="append", default=None,
                   help="P0|P1|P2 (repeatable); only P0/P1 count as defects")
    p.add_argument("--reviewer", required=True, help="who reviewed the unit")
    p.add_argument("--batch-verdict", required=True, choices=["passed", "rejected"],
                   help="the verdict of the sampling batch")
    p.add_argument("--stage", default=None,
                   help="stage (default: derived from the unit id)")
    p.add_argument("--day", default=None, help="YYYY-MM-DD (default: today, UTC)")
    p.add_argument("--approver", default=None,
                   help="who approved the batch the unit came from")
    p.add_argument("--approval-batch-id", dest="approval_batch_id", default=None,
                   help="the T15b approval batch id (e.g. batch_20261211_001)")
    p.add_argument("--blind-note", dest="blind_note", default=None,
                   help="blind-audit declaration; without it the record does not "
                        "count toward the defect-rate bound or the miss-rate denominator")
    p.add_argument("--review-seconds", dest="review_seconds", default=None,
                   help="seconds spent reading this approval unit (no batch overhead)")
    p.add_argument("--state-dir", default=None,
                   help="sampler state dir (default: .state/sampling)")
    _add_json(p)
    p.set_defaults(func=_cmd_sampling_record)

    p = sampling_sub.add_parser("status", help="report the sampling caliber")
    p.add_argument("--stage", default=None, help="one stage (default: every stage)")
    p.add_argument("--state-dir", default=None,
                   help="sampler state dir (default: .state/sampling)")
    _add_json(p)
    p.set_defaults(func=_cmd_sampling_status)

    p = commands.add_parser("demo", help="seed a mock episode or drive the 9-stage pipeline")
    p.add_argument("--mock", action="store_true",
                   help="seed a local episode: zero external API (default hello-world)")
    p.add_argument("--real", action="store_true",
                   help="drive all nine stages for real (requires --approve-live and --budget-usd)")
    p.add_argument("--approve-live", action="store_true",
                   help="explicit consent to make paid provider calls in --real mode")
    p.add_argument("--budget-usd", type=float, default=None,
                   help="hard cash budget in USD for the --real run")
    p.add_argument("--profile", default=None,
                   help="binding profile for --real (default: active profile)")
    p.add_argument("--project", default=None,
                   help="project id for --real (default: demo)")
    p.add_argument("--episode", default=None,
                   help="episode id for --real (default: ep01)")
    p.add_argument("--stop-after", default=None,
                   help="stop after this stage instead of running all nine")
    p.add_argument("--start-at", default=None,
                   help="start at this stage, ignoring earlier checkpoints")
    p.add_argument("--without-keyframes", action="store_true",
                   help="declared fallback: animate shots from text when the "
                        "image slot is blocked (no keyframe review)")
    p.add_argument("--max-item-cost-cny", type=float, default=None,
                   help="hard per-shot ceiling in CNY; any pricier item blocks "
                        "the run before it is submitted")
    p.add_argument("--dry-run-cost", action="store_true",
                   help="print the per-shot cost estimate and exit without "
                        "calling any provider")
    _add_json(p)
    p.set_defaults(func=_cmd_demo)

    p = commands.add_parser(
        "serve", help="serve the review API and console on localhost"
    )
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument(
        "--allow-remote",
        action="store_true",
        help="expose beyond loopback (requires --auth-token, UI-02)",
    )
    p.add_argument("--auth-token", default=None)
    p.add_argument("--projects-dir", default=None)
    _add_json(p)
    p.set_defaults(func=_cmd_serve)

    return parser


def _make_console_encoding_safe() -> None:
    """Degrade unencodable characters instead of raising on a GBK console."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


def main(argv: Optional[Iterable[str]] = None) -> int:
    _make_console_encoding_safe()
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "json", False))
    previous_bindings = os.environ.get(slots.BINDINGS_DIR_ENV)
    if getattr(args, "bindings_dir", None):
        os.environ[slots.BINDINGS_DIR_ENV] = str(args.bindings_dir)
    try:
        return _dispatch(args, as_json)
    finally:
        # A CLI process exits anyway; in-process callers (tests, embedding)
        # must not inherit a bindings override.
        if previous_bindings is None:
            os.environ.pop(slots.BINDINGS_DIR_ENV, None)
        else:
            os.environ[slots.BINDINGS_DIR_ENV] = previous_bindings


def _dispatch(args: argparse.Namespace, as_json: bool) -> int:
    try:
        return int(args.func(args))
    except ApiError as exc:
        _emit_error(exc, as_json)
        return exc.exit_code
    except PydanticValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {"msg": "invalid value"}
        error = ApiError(
            ErrorCode.VALIDATION_ERROR,
            f"invalid value: {first.get('msg', '')}",
            "check the command arguments and retry",
            exit_code=2,
            context={"errors": [
                {"loc": list(err.get("loc", [])), "msg": err.get("msg", "")}
                for err in exc.errors()
            ]},
        )
        _emit_error(error, as_json)
        return error.exit_code
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # defensive: §10.3 trace is only for unexpected failures
        error = ApiError(
            ErrorCode.INTERNAL_ERROR,
            f"unexpected error: {type(exc).__name__}",
            "retry once; if it persists, ask a human to inspect the CLI log",
            recovery="ask-human",
            side_effects="unknown",
            trace=str(exc),
        )
        _emit_error(error, as_json)
        return error.exit_code


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())