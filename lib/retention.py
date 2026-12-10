"""Retention policy, archive layer and reference accounting (CARD-T17).

Fourteen accepted deliverables a day write about 5.5 GB a day, so the disk
fills in about 23 days (PRD §6.1). The retention policy is what makes the
disk survivable: it keeps a **retention window** (90 days by default),
**archives** what falls out of that window into a recoverable **archive
layer**, and deletes at most a configured **ratio** of the footprint
(74.4% deleted / 25.6% kept by default, PRD §7.3).

Vocabulary — the words this card uses have exactly one meaning here:

``keep``
    the unit stays in the active projects tree;
``archive``
    the unit is **moved** into the archive layer. This is the only form of
    "deletion" in this card: there is no ``rm``. The archive layer is
    recoverable (``om retention restore <project>``), and pointing the
    archive at another filesystem is what actually frees bytes on the
    active volume;
``purge``
    deliberately **not implemented**. "删除走归档层（可恢复），不做不可逆 rm".

Reference counting — the card's rule is "引用计数 = 账本与 asset 引用数",
and the two counters are kept apart because they protect different things:

``ledger_refs``
    acceptance-ledger entries that point at a file (``render_path``). The
    ledger is the frozen history: the metric survives the file, which is
    exactly why archiving a render does not rewrite the accepted count. The
    ledger file itself is **never** written by this module;
``asset_refs``
    references from *other* units' artifacts (an ``asset_manifest`` entry,
    an evidence pack, a checkpoint artifact) to a file inside this unit. A
    file another unit still points at is **protected**: its unit is never
    archived and never deleted, because archiving it would leave the other
    unit pointing at nothing.

A unit is archivable only when nothing live points at it and it points at
nothing live: no incoming ``asset_refs`` (protected) and no outgoing
references into other units (they would dangle after the move).

Every decision — keep or archive, with the reference counts that produced
it and the copy/move mode that was used — is written to an **append-only**
decision log under ``projects/_retention/decisions.jsonl``. The decision is
explicit, not implied by a file that moved.

Nothing here deletes: the archive layer is the only sink, and it is
recoverable.
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from lib.paths import PROJECTS_DIR

#: Where the retention bookkeeping lives inside the projects root. The
#: underscore keeps it out of the Backlot board, which skips ``_`` dirs.
RETENTION_DIR_NAME = "_retention"

#: The archive layer: the tier that receives what falls out of the window.
ARCHIVE_DIR_NAME = "_archive"

#: Append-only decision log (one JSON object per line).
DECISIONS_FILE_NAME = "decisions.jsonl"

#: Per-unit archive manifest, written next to the archived unit.
ARCHIVE_MANIFEST_SUFFIX = ".archive.json"

#: Default retention window in days (CARD-T17: 保留 90 天).
DEFAULT_RETENTION_DAYS = 90

#: Default delete ratio: 74.4% deleted, 25.6% kept (PRD §7.3: 保留 25.6%).
DEFAULT_DELETE_RATIO = 0.744

#: Archive modes: ``move`` (default) or ``copy`` (the original stays).
ARCHIVE_MODE_MOVE = "move"
ARCHIVE_MODE_COPY = "copy"
ARCHIVE_MODES = (ARCHIVE_MODE_MOVE, ARCHIVE_MODE_COPY)

#: Artifact files that may carry references to other files.
_ARTIFACT_SUFFIXES = (".json", ".jsonl")

#: Artifacts bigger than this are not parsed for references (they are media
#: manifests by accident, not by design).
_MAX_ARTIFACT_BYTES = 4 * 1024 * 1024

_EPS = 1e-9


class RetentionError(RuntimeError):
    """The retention policy could not be applied safely."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _utc_now().isoformat()


# ---------------------------------------------------------------------------
# policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetentionPolicy:
    """The configurable retention defaults (CARD-T17).

    Every number here is a default that the operator can override in
    ``config.yaml`` under ``retention:`` — nothing about the policy is
    hardcoded into the behaviour.
    """

    retention_days: int = DEFAULT_RETENTION_DAYS
    delete_ratio: float = DEFAULT_DELETE_RATIO
    archive_mode: str = ARCHIVE_MODE_MOVE
    protect_ledger_referenced: bool = False
    archive_dir: Optional[Path] = None

    def __post_init__(self) -> None:
        if self.retention_days < 0:
            raise ValueError(f"retention_days must not be negative: {self.retention_days}")
        if not 0.0 <= self.delete_ratio <= 1.0:
            raise ValueError(f"delete_ratio must be between 0 and 1: {self.delete_ratio}")
        if self.archive_mode not in ARCHIVE_MODES:
            raise ValueError(
                f"archive_mode must be one of {ARCHIVE_MODES}: {self.archive_mode!r}"
            )

    @property
    def keep_ratio(self) -> float:
        """The share of the footprint that stays (1 - delete ratio)."""
        return 1.0 - self.delete_ratio

    def to_dict(self) -> dict[str, Any]:
        return {
            "retention_days": self.retention_days,
            "delete_ratio": self.delete_ratio,
            "keep_ratio": self.keep_ratio,
            "archive_mode": self.archive_mode,
            "protect_ledger_referenced": self.protect_ledger_referenced,
            "archive_dir": str(self.archive_dir) if self.archive_dir else None,
        }


def retention_policy(
    config_path: Optional[Path | str] = None,
    *,
    overrides: Optional[dict[str, Any]] = None,
) -> RetentionPolicy:
    """Build the policy from the repository configuration plus overrides.

    A missing or broken configuration reads as the documented defaults — the
    retention policy must not disappear because a YAML file is malformed.
    """
    values: dict[str, Any] = {}
    if config_path is None:
        config_path = os.environ.get("OPENMONTAGE_CONFIG") or (
            Path(__file__).resolve().parent.parent / "config.yaml"
        )
    path = Path(config_path)
    retention = _retention_config(path)
    values.update(
        {
            "retention_days": retention.retention_days,
            "delete_ratio": retention.delete_ratio,
            "archive_mode": retention.archive_mode,
            "protect_ledger_referenced": retention.protect_ledger_referenced,
            "archive_dir": retention.archive_dir,
        }
    )
    values.update(overrides or {})

    days = values.get("retention_days", DEFAULT_RETENTION_DAYS)
    ratio = values.get("delete_ratio", DEFAULT_DELETE_RATIO)
    mode = values.get("archive_mode", ARCHIVE_MODE_MOVE)
    protect = values.get("protect_ledger_referenced", False)
    archive_dir = values.get("archive_dir")
    try:
        days_value = int(days)
    except (TypeError, ValueError):
        days_value = DEFAULT_RETENTION_DAYS
    try:
        ratio_value = float(ratio)
    except (TypeError, ValueError):
        ratio_value = DEFAULT_DELETE_RATIO
    try:
        return RetentionPolicy(
            retention_days=days_value,
            delete_ratio=ratio_value,
            archive_mode=str(mode) if str(mode) in ARCHIVE_MODES else ARCHIVE_MODE_MOVE,
            protect_ledger_referenced=bool(protect),
            archive_dir=Path(archive_dir) if archive_dir else None,
        )
    except ValueError:
        return RetentionPolicy()


def _retention_config(config_path: Path):
    """The ``retention:`` block of the configuration, or the defaults."""
    from lib.config_model import OpenMontageConfig, RetentionConfig

    if not config_path.is_file():
        return RetentionConfig()
    try:
        config = OpenMontageConfig.load(config_path)
    except Exception:
        return RetentionConfig()
    return getattr(config, "retention", None) or RetentionConfig()


# ---------------------------------------------------------------------------
# reference accounting
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileFacts:
    """One file inside a unit, with its reference counters."""

    rel: str
    bytes: int
    ledger_refs: int = 0
    asset_refs: int = 0
    internal_refs: int = 0
    sources: tuple[str, ...] = ()

    @property
    def reference_count(self) -> int:
        """The card's reference count: ledger references plus asset references."""
        return self.ledger_refs + self.asset_refs


@dataclass
class UnitFacts:
    """One project unit under the projects root."""

    project_id: str
    path: Path
    rel: str
    bytes: int
    age_days: float
    anchor: str
    accepted_at: Optional[str] = None
    in_ledger: bool = False
    ledger_entries: list[str] = field(default_factory=list)
    files: list[FileFacts] = field(default_factory=list)
    outgoing_refs: int = 0

    @property
    def ledger_refs(self) -> int:
        return sum(item.ledger_refs for item in self.files)

    @property
    def asset_refs(self) -> int:
        """References from *other* units into this one."""
        return sum(item.asset_refs for item in self.files)

    @property
    def reference_count(self) -> int:
        return self.ledger_refs + self.asset_refs

    @property
    def protected_files(self) -> list[str]:
        return [item.rel for item in self.files if item.asset_refs > 0]


def _iter_units(projects_dir: Path) -> list[Path]:
    """The project directories under the projects root.

    Underscore directories are skipped: they hold the acceptance ledger, the
    retention bookkeeping and the archive layer — none of them is a unit.
    """
    units: list[Path] = []
    try:
        entries = sorted(projects_dir.iterdir())
    except OSError:
        return units
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith(("_", ".")):
            continue
        units.append(entry)
    return units


def _iter_strings(value: Any, prefix: str = "") -> Iterable[tuple[str, str]]:
    """Yield ``(json_path, string_value)`` for every string in a document."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _iter_strings(item, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _iter_strings(item, f"{prefix}[{index}]")
    elif isinstance(value, str):
        yield prefix, value


def _looks_like_path(value: str) -> bool:
    if not value or len(value) > 1024:
        return False
    if "://" in value:
        return False
    if "/" not in value and "\\" not in value:
        return False
    if value.startswith(("#", "$", "%")):
        return False
    return True


def _resolve_candidate(value: str, unit_dir: Path, projects_dir: Path) -> Optional[Path]:
    """Resolve a path-looking string to an existing file inside the projects root."""
    raw = Path(value)
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        candidates.append(unit_dir / raw)
        candidates.append(projects_dir / raw)
        candidates.append(unit_dir.parent / raw)
    root = projects_dir.resolve()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved != root and root not in resolved.parents:
            continue
        if resolved.is_file():
            return resolved
    return None


def _unit_of(projects_dir: Path, path: Path) -> Optional[str]:
    """The unit (project id) a file belongs to."""
    try:
        relative = path.resolve().relative_to(projects_dir.resolve())
    except ValueError:
        return None
    parts = relative.parts
    return parts[0] if parts else None


def _reference_graph(
    projects_dir: Path | str = PROJECTS_DIR,
) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Index the references to every file under the projects root.

    Returns ``(counters, outgoing)``. ``counters`` maps a relative path to
    ``{"ledger_refs": n, "asset_refs": n, "internal_refs": n,
    "sources": [...]}``: ``asset_refs`` counts the references coming from
    **other** units (the ones that protect a file), ``internal_refs`` counts
    the references a unit makes to its own files. ``outgoing`` counts, per
    unit, the references that unit makes into *other* units — those would
    dangle after the unit is archived, so they keep it in place.
    """
    root = Path(projects_dir)
    counters: dict[str, dict[str, Any]] = {}
    outgoing: dict[str, int] = {}

    def bump(rel: str, key: str, source: str) -> None:
        entry = counters.setdefault(
            rel, {"ledger_refs": 0, "asset_refs": 0, "internal_refs": 0, "sources": []}
        )
        entry[key] += 1
        if source not in entry["sources"]:
            entry["sources"].append(source)

    # -- ledger references ------------------------------------------------
    ledger_refs = _ledger_render_refs(root)
    for rel, source in ledger_refs.items():
        bump(rel, "ledger_refs", source)

    # -- artifact references ----------------------------------------------
    for unit_dir in _iter_units(root):
        source_unit = unit_dir.name
        for artifact in _iter_artifacts(unit_dir):
            for json_path, value in _iter_strings(_load_artifact(artifact)):
                if not _looks_like_path(value):
                    continue
                resolved = _resolve_candidate(value, unit_dir, root)
                if resolved is None:
                    continue
                try:
                    target_rel = resolved.relative_to(root.resolve()).as_posix()
                except ValueError:
                    continue
                target_unit = _unit_of(root, resolved)
                if target_unit == source_unit:
                    bump(target_rel, "internal_refs", f"{artifact.relative_to(root).as_posix()}")
                else:
                    bump(target_rel, "asset_refs", artifact.relative_to(root).as_posix())
                    outgoing[source_unit] = outgoing.get(source_unit, 0) + 1

    return counters, outgoing


def scan_references(projects_dir: Path | str = PROJECTS_DIR) -> dict[str, dict[str, Any]]:
    """Index the references to every file under the projects root.

    See :func:`_reference_graph` for the counters. This is the public view:
    the reference counts of every file under the projects root.
    """
    counters, _outgoing = _reference_graph(projects_dir)
    return counters


def _ledger_render_refs(projects_dir: Path) -> dict[str, str]:
    """``{relative render path: ledger source}`` for every ledger entry.

    A corrupt ledger raises: the ledger is the frozen history, and a
    retention scan that quietly ignored it would plan deletions on a
    half-known state.
    """
    from lib.acceptance_ledger import AcceptanceLedger, LedgerCorruptError

    try:
        entries = AcceptanceLedger(projects_dir).read()
    except LedgerCorruptError:
        raise
    refs: dict[str, str] = {}
    for entry in entries:
        if not entry.render_path:
            continue
        candidate = (Path(projects_dir) / entry.render_path).resolve()
        try:
            rel = candidate.relative_to(Path(projects_dir).resolve()).as_posix()
        except ValueError:
            continue
        refs[rel] = f"ledger:{entry.project_id}"
    return refs


def _iter_artifacts(unit_dir: Path) -> list[Path]:
    artifacts: list[Path] = []
    for path in unit_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _ARTIFACT_SUFFIXES:
            continue
        try:
            if path.stat().st_size > _MAX_ARTIFACT_BYTES:
                continue
        except OSError:
            continue
        artifacts.append(path)
    return artifacts


def _load_artifact(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if path.suffix.lower() == ".jsonl":
        documents: list[Any] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                documents.append(json.loads(line))
            except ValueError:
                continue
        return documents
    try:
        return json.loads(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------


def _unit_age(unit_dir: Path, entries: list[Any], now: datetime) -> tuple[float, str, Optional[str]]:
    """How old a unit is, and what the age is anchored on.

    An accepted unit is anchored on its **frozen acceptance time** from the
    ledger: the retention window counts from the moment the deliverable was
    accepted, not from the last file write. A unit that is not in the ledger
    is anchored on its newest file — a project that is still being written
    must not look old.
    """
    accepted_at: Optional[str] = None
    accepted_dt: Optional[datetime] = None
    for entry in entries:
        if entry.project_id != unit_dir.name:
            continue
        parsed = _parse_ts(entry.accepted_at)
        if parsed and (accepted_dt is None or parsed < accepted_dt):
            accepted_dt = parsed
            accepted_at = entry.accepted_at
    if accepted_dt is not None:
        return max(0.0, (now - accepted_dt).total_seconds() / 86400.0), "accepted_at", accepted_at

    newest = 0.0
    for path in unit_dir.rglob("*"):
        if not path.is_file():
            # A directory's mtime is when it was last touched, not how old
            # its content is: only files carry the age of the material.
            continue
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            continue
    if newest <= 0:
        return 0.0, "unknown", None
    anchor = datetime.fromtimestamp(newest, timezone.utc)
    return max(0.0, (now - anchor).total_seconds() / 86400.0), "mtime", anchor.isoformat()


def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _scan(
    projects_dir: Path | str = PROJECTS_DIR,
    *,
    now: Optional[datetime] = None,
) -> tuple[list[UnitFacts], dict[str, dict[str, Any]]]:
    """Measure every unit and index the references in one pass."""
    root = Path(projects_dir)
    moment = now or _utc_now()
    counters, outgoing = _reference_graph(root)

    from lib.acceptance_ledger import AcceptanceLedger

    entries = AcceptanceLedger(root).read()
    ledger_ids = {entry.project_id for entry in entries}

    units: list[UnitFacts] = []
    for unit_dir in _iter_units(root):
        files: list[FileFacts] = []
        total = 0
        for path in sorted(unit_dir.rglob("*")):
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            total += size
            try:
                rel = path.relative_to(root).as_posix()
            except ValueError:
                continue
            counter = counters.get(rel) or {}
            files.append(
                FileFacts(
                    rel=rel,
                    bytes=size,
                    ledger_refs=int(counter.get("ledger_refs") or 0),
                    asset_refs=int(counter.get("asset_refs") or 0),
                    internal_refs=int(counter.get("internal_refs") or 0),
                    sources=tuple(counter.get("sources") or ()),
                )
            )
        age_days, anchor, accepted_at = _unit_age(unit_dir, entries, moment)
        units.append(
            UnitFacts(
                project_id=unit_dir.name,
                path=unit_dir,
                rel=unit_dir.name,
                bytes=total,
                age_days=round(age_days, 3),
                anchor=anchor,
                accepted_at=accepted_at,
                in_ledger=unit_dir.name in ledger_ids,
                ledger_entries=[
                    entry.project_id for entry in entries if entry.project_id == unit_dir.name
                ],
                files=files,
                outgoing_refs=outgoing.get(unit_dir.name, 0),
            )
        )
    return units, counters


def scan_units(
    projects_dir: Path | str = PROJECTS_DIR,
    *,
    now: Optional[datetime] = None,
) -> list[UnitFacts]:
    """Measure every unit: bytes, age and reference counts."""
    units, _counters = _scan(projects_dir, now=now)
    return units


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


@dataclass
class UnitDecision:
    """What the policy decided about one unit, and why."""

    project_id: str
    action: str  # "keep" | "archive"
    reason: str
    bytes: int
    age_days: float
    ledger_refs: int
    asset_refs: int
    in_ledger: bool
    accepted_at: Optional[str] = None
    anchor: str = "mtime"
    protected_files: list[str] = field(default_factory=list)
    outgoing_refs: int = 0
    files: list[dict[str, Any]] = field(default_factory=list)

    @property
    def reference_count(self) -> int:
        return self.ledger_refs + self.asset_refs

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "action": self.action,
            "reason": self.reason,
            "bytes": self.bytes,
            "age_days": self.age_days,
            "anchor": self.anchor,
            "accepted_at": self.accepted_at,
            "in_ledger": self.in_ledger,
            "ledger_refs": self.ledger_refs,
            "asset_refs": self.asset_refs,
            "reference_count": self.reference_count,
            "protected_files": list(self.protected_files),
            "outgoing_refs": self.outgoing_refs,
            "files": list(self.files),
        }


@dataclass
class RetentionPlan:
    """The result of a scan: what would happen, before anything happens."""

    policy: RetentionPolicy
    projects_dir: Path
    archive_dir: Path
    decisions: list[UnitDecision] = field(default_factory=list)
    total_bytes: int = 0
    eligible_bytes: int = 0
    planned_archive_bytes: int = 0
    created_at: str = ""

    @property
    def archive_decisions(self) -> list[UnitDecision]:
        return [item for item in self.decisions if item.action == "archive"]

    @property
    def keep_decisions(self) -> list[UnitDecision]:
        return [item for item in self.decisions if item.action == "keep"]

    @property
    def archive_units(self) -> list[str]:
        return [item.project_id for item in self.archive_decisions]

    @property
    def keep_units(self) -> list[str]:
        return [item.project_id for item in self.keep_decisions]

    @property
    def achieved_keep_ratio(self) -> float:
        if self.total_bytes <= 0:
            return 1.0
        return 1.0 - (self.planned_archive_bytes / self.total_bytes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "created_at": self.created_at,
            "policy": self.policy.to_dict(),
            "projects_dir": str(self.projects_dir),
            "archive_dir": str(self.archive_dir),
            "total_bytes": self.total_bytes,
            "eligible_bytes": self.eligible_bytes,
            "planned_archive_bytes": self.planned_archive_bytes,
            "planned_keep_bytes": self.total_bytes - self.planned_archive_bytes,
            "achieved_keep_ratio": round(self.achieved_keep_ratio, 4),
            "target_keep_ratio": round(self.policy.keep_ratio, 4),
            "meets_keep_target": self.achieved_keep_ratio <= self.policy.keep_ratio + _EPS,
            "units": [item.to_dict() for item in self.decisions],
            "archive_units": [item.project_id for item in self.archive_decisions],
            "keep_units": [item.project_id for item in self.keep_decisions],
        }


def archive_dir_for(projects_dir: Path | str, policy: Optional[RetentionPolicy] = None) -> Path:
    """Where the archive layer lives for this projects root."""
    active = policy or RetentionPolicy()
    if active.archive_dir:
        return Path(active.archive_dir)
    return Path(projects_dir) / ARCHIVE_DIR_NAME


def plan_retention(
    projects_dir: Path | str = PROJECTS_DIR,
    policy: Optional[RetentionPolicy] = None,
    *,
    now: Optional[datetime] = None,
) -> RetentionPlan:
    """Scan the projects root and decide what to keep and what to archive.

    Read-only: the plan is a document, not an action. Applying it is
    :func:`apply_plan`, and even that does nothing without ``execute``.
    """
    root = Path(projects_dir)
    active = policy or retention_policy()
    units, _counters = _scan(root, now=now)

    plan = RetentionPlan(
        policy=active,
        projects_dir=root,
        archive_dir=archive_dir_for(root, active),
        created_at=_now_iso(),
    )

    decisions: list[UnitDecision] = []
    candidates: list[UnitFacts] = []
    for unit in units:
        decision = UnitDecision(
            project_id=unit.project_id,
            action="keep",
            reason="",
            bytes=unit.bytes,
            age_days=unit.age_days,
            ledger_refs=unit.ledger_refs,
            asset_refs=unit.asset_refs,
            in_ledger=unit.in_ledger,
            accepted_at=unit.accepted_at,
            anchor=unit.anchor,
            protected_files=unit.protected_files,
            outgoing_refs=unit.outgoing_refs,
            files=[
                {
                    "path": item.rel,
                    "bytes": item.bytes,
                    "ledger_refs": item.ledger_refs,
                    "asset_refs": item.asset_refs,
                    "reference_count": item.reference_count,
                }
                for item in unit.files
            ],
        )
        if unit.asset_refs > 0:
            decision.reason = "referenced_by_live_units"
        elif unit.outgoing_refs > 0:
            decision.reason = "references_live_units"
        elif active.protect_ledger_referenced and unit.ledger_refs > 0:
            decision.reason = "ledger_referenced_protected"
        elif unit.age_days < active.retention_days:
            decision.reason = "within_retention_window"
        else:
            decision.action = "archive"
            decision.reason = "older_than_retention_window"
            candidates.append(unit)
        decisions.append(decision)

    plan.decisions = decisions
    plan.total_bytes = sum(unit.bytes for unit in units)
    plan.eligible_bytes = sum(unit.bytes for unit in candidates)

    # The delete ratio is the budget of bytes that may leave the active
    # tree: the footprint may keep at most ``keep_ratio`` of itself. The
    # material that is protected or still inside the window already occupies
    # part of that budget, so only the rest may be spent on candidates.
    #
    # The candidates are considered **newest first**: the ones closest to the
    # window stay, the ones that fell out of it longest ago go to the archive
    # layer. A unit that does not fit the keep budget is archived even when
    # it is big — the budget is a budget, and one huge old unit must not
    # freeze the whole policy.
    keep_budget = max(
        0.0,
        active.keep_ratio * plan.total_bytes
        - (plan.total_bytes - plan.eligible_bytes),
    )
    archived = 0
    for unit in sorted(candidates, key=lambda item: (-item.age_days, item.project_id)):
        decision = next(item for item in decisions if item.project_id == unit.project_id)
        if keep_budget >= unit.bytes:
            keep_budget -= unit.bytes
            decision.action = "keep"
            decision.reason = "kept_by_ratio"
        else:
            archived += unit.bytes
    plan.planned_archive_bytes = archived
    return plan


# ---------------------------------------------------------------------------
# decisions log
# ---------------------------------------------------------------------------


def decisions_path(projects_dir: Path | str = PROJECTS_DIR) -> Path:
    """The append-only decision log of the retention policy."""
    return Path(projects_dir) / RETENTION_DIR_NAME / DECISIONS_FILE_NAME


def append_decision(projects_dir: Path | str, record: dict[str, Any]) -> dict[str, Any]:
    """Append one decision record. The log is append-only, never rewritten."""
    path = decisions_path(projects_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"ts": _now_iso(), **record}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return entry


def read_decisions(projects_dir: Path | str = PROJECTS_DIR) -> list[dict[str, Any]]:
    """Every recorded decision, oldest first."""
    path = decisions_path(projects_dir)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def _archive_manifest_path(archive_dir: Path, project_id: str) -> Path:
    return archive_dir / f"{project_id}{ARCHIVE_MANIFEST_SUFFIX}"


def apply_plan(
    plan: RetentionPlan,
    *,
    execute: bool = False,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Apply a retention plan.

    ``execute=False`` (the default) is a **dry run**: nothing moves, nothing
    is written, and the result only says what would happen. With
    ``execute=True`` the planned units are moved into the archive layer — a
    move, not a delete: the unit is recoverable with
    :func:`restore_project`.

    The scan runs again before anything moves ("先扫描再删"): a unit that
    became referenced since the plan was written is skipped, not archived.
    """
    summary: dict[str, Any] = {
        "executed": False,
        "dry_run": not execute,
        "policy": plan.policy.to_dict(),
        "projects_dir": str(plan.projects_dir),
        "archive_dir": str(plan.archive_dir),
        "planned_archive_bytes": plan.planned_archive_bytes,
        "archived": [],
        "skipped": [],
        "errors": [],
    }
    if not execute:
        summary["would_archive"] = [
            item.project_id for item in plan.archive_decisions
        ]
        return summary

    plan.archive_dir.mkdir(parents=True, exist_ok=True)
    fresh = plan_retention(plan.projects_dir, plan.policy, now=now)
    fresh_decisions = {item.project_id: item for item in fresh.decisions}

    for decision in plan.archive_decisions:
        current = fresh_decisions.get(decision.project_id)
        if current is None:
            summary["skipped"].append(
                {"project_id": decision.project_id, "reason": "unit_vanished"}
            )
            continue
        if current.action != "archive":
            summary["skipped"].append(
                {
                    "project_id": decision.project_id,
                    "reason": current.reason or "no_longer_eligible",
                }
            )
            continue
        try:
            manifest = _archive_unit(plan, decision)
        except OSError as exc:
            summary["errors"].append({"project_id": decision.project_id, "error": str(exc)})
            continue
        summary["archived"].append(manifest)
        append_decision(
            plan.projects_dir,
            {
                "kind": "retention_decision",
                "project_id": decision.project_id,
                "action": "archive",
                "reason": decision.reason,
                "bytes": decision.bytes,
                "age_days": decision.age_days,
                "accepted_at": decision.accepted_at,
                "in_ledger": decision.in_ledger,
                "reference_count": {
                    "ledger": decision.ledger_refs,
                    "asset": decision.asset_refs,
                    "total": decision.reference_count,
                },
                "archive_mode": plan.policy.archive_mode,
                "archive_path": manifest["archive_path"],
                "dry_run": False,
            },
        )
    summary["executed"] = True
    return summary


def _archive_unit(plan: RetentionPlan, decision: UnitDecision) -> dict[str, Any]:
    """Move one unit into the archive layer and write its manifest."""
    source = plan.projects_dir / decision.project_id
    if not source.is_dir():
        raise RetentionError(f"unit vanished before archiving: {source}")
    target = plan.archive_dir / decision.project_id
    if target.exists():
        raise RetentionError(f"archive target already exists: {target}")

    files = [
        {
            "path": path.relative_to(source).as_posix(),
            "bytes": path.stat().st_size,
            "mtime": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
        }
        for path in sorted(source.rglob("*"))
        if path.is_file()
    ]

    if plan.policy.archive_mode == ARCHIVE_MODE_COPY:
        shutil.copytree(source, target)
    else:
        shutil.move(str(source), str(target))

    manifest = {
        "version": "1.0",
        "project_id": decision.project_id,
        "archived_at": _now_iso(),
        "source": decision.project_id,
        "archive_path": str(target),
        "mode": plan.policy.archive_mode,
        "reason": decision.reason,
        "bytes": decision.bytes,
        "age_days": decision.age_days,
        "accepted_at": decision.accepted_at,
        "in_ledger": decision.in_ledger,
        "reference_count": {
            "ledger": decision.ledger_refs,
            "asset": decision.asset_refs,
            "total": decision.reference_count,
        },
        "policy": plan.policy.to_dict(),
        "files": files,
        "restore": f"om retention restore {decision.project_id}",
    }
    manifest_path = _archive_manifest_path(plan.archive_dir, decision.project_id)
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return {
        "project_id": decision.project_id,
        "archive_path": str(target),
        "manifest": str(manifest_path),
        "bytes": decision.bytes,
        "mode": plan.policy.archive_mode,
    }


def restore_project(
    project_id: str,
    projects_dir: Path | str = PROJECTS_DIR,
    *,
    archive_dir: Optional[Path | str] = None,
    policy: Optional[RetentionPolicy] = None,
) -> dict[str, Any]:
    """Move an archived unit back into the active projects tree.

    The archive layer is the only sink of this policy, so restoring is what
    makes the "deletion" recoverable. A unit that is already back in place
    is not an error — the restore is idempotent.
    """
    root = Path(projects_dir)
    active = policy or retention_policy()
    layer = Path(archive_dir) if archive_dir is not None else archive_dir_for(root, active)
    source = layer / project_id
    target = root / project_id
    if not source.is_dir():
        if target.is_dir():
            return {
                "project_id": project_id,
                "restored": False,
                "reason": "already_in_place",
                "path": str(target),
            }
        raise RetentionError(f"no archived unit named {project_id!r} in {layer}")
    if target.exists():
        raise RetentionError(f"cannot restore {project_id!r}: {target} already exists")
    root.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    append_decision(
        root,
        {
            "kind": "retention_decision",
            "project_id": project_id,
            "action": "restore",
            "reason": "operator_restore",
            "archive_path": str(source),
            "path": str(target),
            "dry_run": False,
        },
    )
    return {
        "project_id": project_id,
        "restored": True,
        "path": str(target),
        "archive_path": str(source),
    }


def archive_inventory(
    projects_dir: Path | str = PROJECTS_DIR,
    *,
    archive_dir: Optional[Path | str] = None,
    policy: Optional[RetentionPolicy] = None,
) -> list[dict[str, Any]]:
    """What is currently in the archive layer."""
    root = Path(projects_dir)
    active = policy or retention_policy()
    layer = Path(archive_dir) if archive_dir is not None else archive_dir_for(root, active)
    if not layer.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for manifest_path in sorted(layer.glob(f"*{ARCHIVE_MANIFEST_SUFFIX}")):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows.append(
            {
                "project_id": manifest.get("project_id"),
                "archived_at": manifest.get("archived_at"),
                "bytes": manifest.get("bytes"),
                "reason": manifest.get("reason"),
                "mode": manifest.get("mode"),
                "archive_path": manifest.get("archive_path"),
                "manifest": str(manifest_path),
            }
        )
    return rows


__all__ = [
    "ARCHIVE_DIR_NAME",
    "ARCHIVE_MANIFEST_SUFFIX",
    "ARCHIVE_MODE_COPY",
    "ARCHIVE_MODE_MOVE",
    "ARCHIVE_MODES",
    "DEFAULT_DELETE_RATIO",
    "DEFAULT_RETENTION_DAYS",
    "DECISIONS_FILE_NAME",
    "FileFacts",
    "RETENTION_DIR_NAME",
    "RetentionError",
    "RetentionPlan",
    "RetentionPolicy",
    "UnitDecision",
    "UnitFacts",
    "append_decision",
    "archive_dir_for",
    "archive_inventory",
    "apply_plan",
    "decisions_path",
    "plan_retention",
    "read_decisions",
    "restore_project",
    "retention_policy",
    "scan_references",
    "scan_units",
]
