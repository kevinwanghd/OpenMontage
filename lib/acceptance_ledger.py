"""Append-only acceptance ledger (CARD-T04, PRD §1.2).

The throughput PRD freezes the ``accepted`` predicate as ``accepted-v1``:

    a project is accepted when it has a render, its ``compose`` checkpoint is
    ``completed`` and — if a ``publish`` checkpoint exists — that checkpoint is
    ``completed`` with ``human_approved: true``.

Freezing the *result* of that predicate in an append-only ledger is what makes
historical throughput independent of the retention policy: once a project is
accepted, deleting or archiving its render must not rewrite history.

Contract (CARD-T04, PRD §1.2):

* only ``om accept`` writes the ledger — this module is the only writer and
  ``write_checkpoint`` / the Backlot board never touch it;
* the ledger is append-only: entries are appended, never rewritten or removed;
* the idempotency key is ``sha256(project_id + render_sha256 + predicate_version)``,
  so the same acceptance can never be recorded twice;
* a corrupt ledger is an error — never a silent fallback to a disk scan, because
  a fallback would quietly rewrite the frozen history the ledger exists to keep.

Two kinds of damage are explicitly *not* corruption:

* a torn last line (a crashed writer left half a line at the end of the
  file) is tolerated and repaired on the next append (the file is truncated at
  the last newline, never rewritten). "Torn" means *not a valid entry*: a
  tail that is valid JSON but misses a required field — or whose idempotency
  key does not match its content — is truncated too, otherwise it would become
  a permanent corrupt line;
* a repeated idempotency key is an idempotent hit — the first record wins.

Reads take the same file lock as writes, so a reader never observes a half
written line.

Completeness (used by the throughput baseline): a project that satisfies
accepted-v1 on disk but is missing from the ledger only counts as a gap when
its acceptance is *final* — the pipeline manifest has no publish stage, or a
publish checkpoint exists (completed / awaiting_human). A project whose
pipeline still owes a publish decision is in production (``pending_accept``).
A project whose finality cannot be proven (no pipeline type, or an unloadable
manifest) is **not** waved through: it is reported as ``unknown_finality`` and
blocks the report.

The ledger lives at ``projects/_acceptance/ledger.jsonl``. The leading
underscore keeps it out of the Backlot board, which skips underscore
directories when it enumerates projects.

The predicate and probe versions are frozen: changing either requires a
separate proposal (PRD §1.2), never a ride along with a throughput change.

This module is the **single implementation** of ``accepted-v1``: the throughput
baseline imports :func:`evaluate` and :func:`find_render` instead of
re-deriving them, so the ledger and the baseline can never disagree about
which projects are accepted.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from lib.paths import PROJECTS_DIR

try:  # pragma: no cover - exercised by whichever backend is installed
    import filelock  # type: ignore
    _HAVE_FILELOCK = True
except ImportError:  # pragma: no cover
    _HAVE_FILELOCK = False

#: Frozen by PRD v1.5 §1.2. Changing it requires a separate proposal.
PREDICATE_VERSION = "accepted-v1"

#: Frozen by PRD v1.5 §1.2 — version of the probe pattern list below.
PROBE_VERSION = "probes-v1"

#: Ledger location inside the projects root. The underscore prefix keeps the
#: Backlot board (which skips ``_``/``.`` directories) from showing it.
LEDGER_DIR_NAME = "_acceptance"
LEDGER_FILE_NAME = "ledger.jsonl"
LOCK_FILE_NAME = "ledger.lock"
REPAIR_LOG_NAME = "repairs.jsonl"

#: Record schema version of a single ledger line.
LEDGER_RECORD_VERSION = "1.0"

#: Render file extensions that count as "has a render" for accepted-v1.
RENDER_SUFFIXES = (".mp4", ".mov", ".webm", ".mkv")

#: Provider smoke tests and harness probes — the frozen ``probes-v1`` list.
#: ``production`` is ``accepted`` minus the projects matching these patterns.
PROBE_PATTERNS: tuple[str, ...] = (
    "_selftest",
    "backlot-demo-run",
    "*-e2e*",
    "*-flow-check*",
    "holopix-*",
    "molica-LIVE*",
    "molica-cinematic-*",
    "molica_selector_demo",
    "molica-two-scene",
    "short-drama-01",
)

#: Frozen probe lists by version. A ledger entry records the probe version it
#: was judged with; production is classified with *that* list, never with the
#: current one — a later pattern list must not rewrite history.
PROBE_LISTS: dict[str, tuple[str, ...]] = {
    PROBE_VERSION: PROBE_PATTERNS,
}

_REQUIRED_FIELDS = (
    "project_id",
    "render_sha256",
    "predicate_version",
    "probe_version",
    "accepted_at",
    "idempotency_key",
)


class AcceptanceError(Exception):
    """Base class for acceptance-ledger failures."""


class LedgerCorruptError(AcceptanceError):
    """The ledger file cannot be trusted; callers must not fall back to disk."""


class ProjectNotAcceptedError(AcceptanceError):
    """The project does not satisfy the frozen accepted-v1 predicate."""

    def __init__(self, evaluation: "AcceptanceEvaluation"):
        super().__init__(evaluation.reason)
        self.evaluation = evaluation


class ProjectPathError(AcceptanceError):
    """The requested project path escapes the projects root."""


class ProjectIdentityError(AcceptanceError):
    """``project.json`` declares a project_id that differs from the directory."""


class RenderPathError(AcceptanceError):
    """The render lives outside the projects root; refuse to record it."""


def _repair_key(record: dict[str, Any]) -> str:
    """A stable identity for a repair record (used to de-duplicate them)."""
    kind = str(record.get("kind") or "")
    detail = json.dumps(
        {k: v for k, v in record.items() if k not in ("ts", "kind")},
        sort_keys=True,
        ensure_ascii=False,
    )
    return f"{kind}|{detail}"


def probe_patterns_for(probe_version: str) -> Optional[tuple[str, ...]]:
    """The frozen probe list of a version; ``None`` when the version is unknown.

    An unknown version is *not* silently judged with the current list: the
    caller has to report it instead of retroactively re-classifying history.
    """
    return PROBE_LISTS.get(str(probe_version))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def idempotency_key(
    project_id: str,
    render_sha256: str,
    predicate_version: str = PREDICATE_VERSION,
) -> str:
    """``sha256(project_id + render_sha256 + predicate_version)`` (CARD-T04)."""
    payload = f"{project_id}{render_sha256}{predicate_version}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# path safety
# ---------------------------------------------------------------------------


def resolve_project_dir(projects_dir: Path | str, project: str) -> Path:
    """Resolve a user-supplied project id to a directory inside ``projects_dir``.

    Rejects absolute paths, ``..`` traversal, the projects root itself and
    anything that resolves outside the projects root (symlink escape). The
    returned path is the resolved directory; the caller must not widen it
    again.
    """
    root = Path(projects_dir).resolve()
    raw = str(project or "").strip()
    if not raw:
        raise ProjectPathError("project id is empty")
    candidate = Path(raw)
    if candidate.is_absolute() or candidate.drive or raw.startswith("~"):
        raise ProjectPathError(f"project id must be relative to the projects root: {raw!r}")
    if ".." in candidate.parts:
        raise ProjectPathError(f"project id must not contain '..': {raw!r}")
    resolved = (root / candidate).resolve()
    if resolved == root:
        raise ProjectPathError("the projects root itself is not a project")
    if root not in resolved.parents:
        raise ProjectPathError(f"project id escapes the projects root: {raw!r}")
    if not resolved.is_dir():
        raise ProjectPathError(f"no such project: {raw}")
    return resolved


def resolve_project_id(project_dir: Path) -> str:
    """The project id of a project directory.

    ``project.json`` is the marker that declares the id; when it declares one,
    it must equal the directory name — otherwise the ledger would freeze an
    id that does not match the workspace it came from.
    """
    project_dir = Path(project_dir)
    declared = _read_json(project_dir / "project.json").get("project_id")
    if declared and str(declared) != project_dir.name:
        raise ProjectIdentityError(
            f"project.json declares project_id {declared!r} but the directory is "
            f"{project_dir.name!r}"
        )
    return project_dir.name


# ---------------------------------------------------------------------------
# predicate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AcceptanceEvaluation:
    """Outcome of evaluating the frozen accepted-v1 predicate on disk."""

    project_id: str
    accepted: bool
    reason: str
    render_path: Optional[str] = None
    render_sha256: Optional[str] = None
    derived_from: Optional[str] = None
    accepted_at: Optional[str] = None
    accepted_at_source: Optional[str] = None


@dataclass(frozen=True)
class AcceptanceEntry:
    """One frozen acceptance record."""

    project_id: str
    render_sha256: str
    accepted_at: str
    predicate_version: str = PREDICATE_VERSION
    probe_version: str = PROBE_VERSION
    derived_from: Optional[str] = None
    render_path: Optional[str] = None
    idempotency_key: str = ""
    accepted_at_source: Optional[str] = None

    def to_record(self) -> dict[str, Any]:
        return {
            "version": LEDGER_RECORD_VERSION,
            "project_id": self.project_id,
            "render_sha256": self.render_sha256,
            "render_path": self.render_path,
            "predicate_version": self.predicate_version,
            "probe_version": self.probe_version,
            "accepted_at": self.accepted_at,
            "accepted_at_source": self.accepted_at_source,
            "derived_from": self.derived_from,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_record(cls, record: Any) -> "AcceptanceEntry":
        if not isinstance(record, dict):
            raise LedgerCorruptError(f"ledger line is not a JSON object: {record!r}")
        missing = [name for name in _REQUIRED_FIELDS if not record.get(name)]
        if missing:
            raise LedgerCorruptError(
                f"ledger line is missing required field(s): {', '.join(missing)}"
            )
        predicate_version = str(record.get("predicate_version"))
        expected = idempotency_key(
            str(record["project_id"]),
            str(record["render_sha256"]),
            predicate_version,
        )
        if str(record["idempotency_key"]) != expected:
            raise LedgerCorruptError(
                "ledger line has an idempotency key that does not match "
                f"sha256(project_id + render_sha256 + predicate_version): {record['idempotency_key']}"
            )
        derived_from = record.get("derived_from")
        render_path = record.get("render_path")
        return cls(
            project_id=str(record["project_id"]),
            render_sha256=str(record["render_sha256"]),
            accepted_at=str(record["accepted_at"]),
            predicate_version=predicate_version,
            probe_version=str(record["probe_version"]),
            derived_from=str(derived_from) if derived_from else None,
            render_path=str(render_path) if render_path else None,
            idempotency_key=expected,
            accepted_at_source=str(record["accepted_at_source"]) if record.get("accepted_at_source") else None,
        )


def find_render(project_dir: Path) -> Optional[Path]:
    """The render that ``accepted-v1`` hashes — the single implementation.

    ``renders/`` is searched recursively (a render may live in a per-scene
    sub-directory), only ``.mp4 / .mov / .webm / .mkv`` count, and
    ``final.*`` wins over everything else. The choice is deterministic on
    purpose: a re-run of ``om accept`` must produce the same hash, and
    therefore the same idempotency key, as the first run.
    """
    renders = Path(project_dir) / "renders"
    if not renders.is_dir():
        return None
    videos = sorted(
        path for path in renders.rglob("*")
        if path.is_file() and path.suffix.lower() in RENDER_SUFFIXES
    )
    if not videos:
        return None
    finals = [path for path in videos if path.stem.lower() == "final"]
    return finals[0] if finals else videos[0]


def _publish_state(project_dir: Path) -> tuple[bool, bool, bool, bool]:
    """``(compose_completed, publish_present, publish_completed, publish_approved)``.

    Mirrors the semantics the throughput baseline uses: current checkpoints
    only, archived history does not count as a stage state.
    """
    compose_completed = False
    publish_present = False
    publish_completed = False
    publish_approved = False
    for path in sorted(Path(project_dir).glob("checkpoint_*.json")):
        data = _read_json(path)
        stage = str(data.get("stage") or "")
        completed = data.get("status") == "completed"
        if stage == "compose" and completed:
            compose_completed = True
        elif stage == "publish":
            publish_present = True
            publish_completed = completed
            publish_approved = data.get("human_approved") is True
    return compose_completed, publish_present, publish_completed, publish_approved


def resolve_derived_from(project_dir: Path, explicit: Optional[str] = None) -> Optional[str]:
    """Source plan id for lineage (PRD §1.1 ratio variants).

    Priority: explicit argument, then ``project.json``'s ``derived_from``.
    ``None`` means "no lineage recorded" — the field is always present in the
    ledger record, it is not invented when the project does not declare one.
    """
    if explicit:
        return str(explicit)
    raw = _read_json(Path(project_dir) / "project.json").get("derived_from")
    if isinstance(raw, str) and raw:
        return raw
    if isinstance(raw, list) and raw:
        return str(raw[0])
    return None


def normalize_ts(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp into an **aware UTC** datetime.

    A naive timestamp is read as UTC; an offset timestamp is converted to UTC.
    Normalizing everywhere keeps mixed naive/aware inputs from raising a
    TypeError when they are sorted or compared.
    """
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


def parse_ts(value: str) -> Optional[datetime]:
    """Alias of :func:`normalize_ts` kept for readability at call sites."""
    return normalize_ts(value)


def _acceptance_timestamp(project_dir: Path) -> tuple[Optional[str], Optional[str]]:
    """Best evidence of *when* the project satisfied accepted-v1.

    The acceptance moment is the point where the last gate of the predicate
    opened: the publish approval when there is one, otherwise the compose
    completion; the render mtime is the last resort. Stamping a backfilled
    project with "now" would move its acceptance into the present and collapse
    the ledger window, so the evidence on disk is used instead.
    """
    compose_ts: Optional[str] = None
    publish_ts: Optional[str] = None
    for path in sorted(Path(project_dir).glob("checkpoint_*.json")):
        data = _read_json(path)
        stage = str(data.get("stage") or "")
        timestamp = data.get("timestamp")
        if not timestamp:
            continue
        if stage == "compose" and data.get("status") == "completed":
            compose_ts = compose_ts or str(timestamp)
        elif (
            stage == "publish"
            and data.get("status") == "completed"
            and data.get("human_approved") is True
        ):
            publish_ts = publish_ts or str(timestamp)

    if compose_ts and publish_ts:
        compose_dt, publish_dt = parse_ts(compose_ts), parse_ts(publish_ts)
        if compose_dt and publish_dt and publish_dt > compose_dt:
            return publish_ts, "publish checkpoint"
        return compose_ts, "compose checkpoint"
    if compose_ts:
        return compose_ts, "compose checkpoint"
    if publish_ts:
        return publish_ts, "publish checkpoint"
    render = find_render(project_dir)
    if render is not None:
        try:
            mtime = datetime.fromtimestamp(render.stat().st_mtime, timezone.utc)
        except OSError:
            return None, None
        return mtime.isoformat(), "render mtime"
    return None, None


def evaluate_predicate(project_dir: Path) -> tuple[bool, str, Optional[Path]]:
    """Evaluate accepted-v1 **without** hashing the render.

    Returns ``(accepted, reason, render_path)``. The render hash is only
    needed to write a ledger entry, so a reader (the throughput baseline)
    can evaluate the predicate without re-hashing gigabytes of renders.
    """
    project_dir = Path(project_dir)
    render = find_render(project_dir)
    if render is None:
        return False, "no render", None
    compose_completed, publish_present, publish_completed, publish_approved = _publish_state(project_dir)
    if not compose_completed:
        return False, "compose not completed", render
    if publish_present and not publish_completed:
        return False, "publish not completed", render
    if publish_present and not publish_approved:
        return False, "publish not human-approved", render
    reason = "publish gate passed" if publish_present else "compose only (no publish stage)"
    return True, reason, render


def evaluate(project_dir: Path, *, derived_from: Optional[str] = None) -> AcceptanceEvaluation:
    """Evaluate the frozen accepted-v1 predicate against the project on disk."""
    project_dir = Path(project_dir)
    accepted, reason, render = evaluate_predicate(project_dir)
    lineage = resolve_derived_from(project_dir, derived_from)
    if not accepted:
        return AcceptanceEvaluation(
            project_id=project_dir.name,
            accepted=False,
            reason=reason,
            render_path=str(render) if render else None,
            derived_from=lineage,
        )
    accepted_at, accepted_at_source = _acceptance_timestamp(project_dir)
    return AcceptanceEvaluation(
        project_id=project_dir.name,
        accepted=True,
        reason=reason,
        render_path=str(render),
        render_sha256=sha256_file(render),
        derived_from=lineage,
        accepted_at=accepted_at,
        accepted_at_source=accepted_at_source,
    )


def _relative_render_path(projects_dir: Path | str, render_path: Optional[str]) -> Optional[str]:
    """Store the render path relative to the projects root.

    An absolute path would freeze the machine layout into the ledger and leak
    a local directory layout into a frozen historical record. A render that
    resolves outside the projects root is refused outright — it cannot be
    described relative to the root, and silently storing it absolute would
    hide exactly the escape the path checks exist to catch.
    """
    if not render_path:
        return None
    path = Path(render_path)
    root = Path(projects_dir).resolve()
    try:
        resolved = path.resolve()
    except OSError as exc:  # pragma: no cover - unreadable path
        raise RenderPathError(f"cannot resolve render path {render_path!r}: {exc}") from exc
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError as exc:
        raise RenderPathError(
            f"render {render_path!r} resolves outside the projects root {root}"
        ) from exc


def build_entry(
    evaluation: AcceptanceEvaluation,
    projects_dir: Path | str = PROJECTS_DIR,
) -> AcceptanceEntry:
    """Turn an accepted evaluation into a ledger entry (with its key)."""
    if not evaluation.accepted or not evaluation.render_sha256:
        raise ValueError("build_entry needs an accepted evaluation with a render hash")
    return AcceptanceEntry(
        project_id=evaluation.project_id,
        render_sha256=evaluation.render_sha256,
        accepted_at=evaluation.accepted_at or _now(),
        accepted_at_source=evaluation.accepted_at_source or "acceptance time",
        predicate_version=PREDICATE_VERSION,
        probe_version=PROBE_VERSION,
        derived_from=evaluation.derived_from,
        render_path=_relative_render_path(projects_dir, evaluation.render_path),
        idempotency_key=idempotency_key(
            evaluation.project_id,
            evaluation.render_sha256,
            PREDICATE_VERSION,
        ),
    )


# ---------------------------------------------------------------------------
# ledger
# ---------------------------------------------------------------------------


class AcceptanceLedger:
    """Append-only reader/writer for ``projects/_acceptance/ledger.jsonl``."""

    # In-process guard. The cross-process guard is the file lock below; this
    # one only avoids pointless lock contention inside a single process.
    _lock = threading.RLock()

    def __init__(self, projects_dir: Path | str = PROJECTS_DIR):
        self.projects_dir = Path(projects_dir)
        self.dir = self.projects_dir / LEDGER_DIR_NAME
        self.path = self.dir / LEDGER_FILE_NAME
        self.lock_path = self.dir / LOCK_FILE_NAME
        self.repair_log_path = self.dir / REPAIR_LOG_NAME

    # -- locking ---------------------------------------------------------

    @contextmanager
    def _locked(self, timeout: float = 60.0) -> Iterator[None]:
        """Exclusive lock around read-check-append.

        Prefers ``filelock.FileLock``; falls back to a naive O_EXCL create-file
        lock with polling retry so the ledger still works without ``filelock``
        installed (same pattern as ``lib/asset_cache.py``).
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        if _HAVE_FILELOCK:
            lock = filelock.FileLock(str(self.lock_path), timeout=timeout)
            with lock:
                yield
            return

        deadline = time.time() + timeout
        acquired = False
        while time.time() < deadline:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                acquired = True
                break
            except FileExistsError:
                time.sleep(0.05)
        if not acquired:
            raise TimeoutError(
                f"acceptance ledger: could not acquire lock at {self.lock_path}"
            )
        try:
            yield
        finally:
            try:
                os.unlink(self.lock_path)
            except OSError:
                pass

    # -- reading ---------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    def _read_entries_unlocked(self) -> tuple[list[AcceptanceEntry], dict[str, Any]]:
        """Parse the ledger, tolerating a torn tail and repeated keys.

        The caller holds the lock. Returns ``(entries, state)``. ``state``
        reports what had to be tolerated or repaired:

        * ``torn_tail`` — the last line was not newline-terminated;
        * ``dropped_tail`` — that torn line was not parseable and was dropped;
        * ``duplicate_keys`` — repeated idempotency keys (first record wins);
        * ``repairs`` — the same information as repair-log records.
        """
        state: dict[str, Any] = {
            "torn_tail": False,
            "dropped_tail": False,
            "duplicate_keys": 0,
            "repairs": [],
        }
        if not self.path.exists():
            return [], state
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LedgerCorruptError(f"cannot read acceptance ledger {self.path}: {exc}") from exc

        lines = text.split("\n")
        tail = ""
        if lines and lines[-1] == "":
            lines.pop()  # the file ends with a newline
        elif lines:
            tail = lines.pop()  # no trailing newline: a possibly torn last line

        entries: list[AcceptanceEntry] = []
        seen: set[str] = set()
        repair_seen: set[str] = set()
        for lineno, line in enumerate(lines, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise LedgerCorruptError(
                    f"{self.path}:{lineno}: line is not valid JSON ({exc})"
                ) from exc
            try:
                entry = AcceptanceEntry.from_record(record)
            except LedgerCorruptError as exc:
                raise LedgerCorruptError(f"{self.path}:{lineno}: {exc}") from exc
            if entry.idempotency_key in seen:
                # A repeated idempotency key is an idempotent hit, not damage:
                # the first record is the accepted one and it stays untouched.
                state["duplicate_keys"] += 1
                repair = {
                    "kind": "duplicate_idempotency_key",
                    "line": lineno,
                    "idempotency_key": entry.idempotency_key,
                }
                if _repair_key(repair) not in repair_seen:
                    repair_seen.add(_repair_key(repair))
                    state["repairs"].append(repair)
                continue
            seen.add(entry.idempotency_key)
            entries.append(entry)

        if tail.strip():
            state["torn_tail"] = True
            try:
                record = json.loads(tail)
                entry = AcceptanceEntry.from_record(record)
            except (ValueError, LedgerCorruptError):
                state["dropped_tail"] = True
                repair = {"kind": "torn_tail_dropped", "bytes": len(tail)}
                if _repair_key(repair) not in repair_seen:
                    repair_seen.add(_repair_key(repair))
                    state["repairs"].append(repair)
            else:
                if entry.idempotency_key not in seen:
                    seen.add(entry.idempotency_key)
                    entries.append(entry)
                repair = {
                    "kind": "torn_tail_terminated",
                    "idempotency_key": entry.idempotency_key,
                }
                if _repair_key(repair) not in repair_seen:
                    repair_seen.add(_repair_key(repair))
                    state["repairs"].append(repair)
        state["repair_log"] = self.repair_log()
        return entries, state

    def read(self) -> list[AcceptanceEntry]:
        """All entries, oldest first.

        Raises :class:`LedgerCorruptError` for an unreadable, malformed or
        self-inconsistent ledger. There is no "best effort" mode: a ledger
        that cannot be trusted must not silently degrade into a disk scan.
        """
        if not self.path.exists():
            return []
        with self._locked():
            return self._read_entries_unlocked()[0]

    def entries_with_state(self) -> tuple[list[AcceptanceEntry], dict[str, Any]]:
        """Entries plus the tolerance/repair state of the file."""
        if not self.path.exists():
            return [], {
                "torn_tail": False,
                "dropped_tail": False,
                "duplicate_keys": 0,
                "repairs": [],
                "repair_log": [],
            }
        with self._locked():
            return self._read_entries_unlocked()

    def read_state(self) -> dict[str, Any]:
        """Read the ledger and report the tolerance/repair state."""
        entries, state = self.entries_with_state()
        state["entries"] = len(entries)
        return state

    def repair_log(self) -> list[dict[str, Any]]:
        """Historical repair records (append-only sidecar, de-duplicated)."""
        if not self.repair_log_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            text = self.repair_log_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return []
        seen: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            key = _repair_key(row)
            if key in seen:
                continue  # the same repair must not pile up in the log
            seen.add(key)
            rows.append(row)
        return rows

    def _record_repair(self, kind: str, **detail: Any) -> None:
        record = {"ts": _now(), "kind": kind, **detail}
        key = _repair_key(record)
        if any(_repair_key(row) == key for row in self.repair_log()):
            return  # already recorded
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with self.repair_log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass  # a repair log is a diagnostic, never a reason to fail the write

    def _repair_tail(self) -> list[dict[str, Any]]:
        """Make the file appendable again after a torn write.

        A newline-terminated file needs nothing. A file whose last line is not
        newline-terminated is repaired by *appending* the missing newline (when
        the tail is a complete record) or by truncating the file at the last
        newline (when it is not). The file is never rewritten wholesale.
        """
        if not self.path.exists():
            return []
        try:
            with self.path.open("rb") as handle:
                data = handle.read()
        except OSError:
            return []
        if not data or data.endswith(b"\n"):
            return []
        cut = data.rfind(b"\n") + 1  # 0 when there is no newline at all
        tail = data[cut:]
        repaired: list[dict[str, Any]] = []
        if not self._tail_is_valid_entry(tail):
            # The tail is not a complete, self-consistent entry (unparseable,
            # missing fields, or an idempotency key that does not match its
            # content): it must be cut off, not merely terminated.
            os.truncate(self.path, cut)
            repaired.append({"kind": "torn_tail_dropped", "bytes": len(tail)})
            self._record_repair("torn_tail_dropped", bytes=len(tail))
        else:
            with self.path.open("ab") as handle:
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            repaired.append({"kind": "torn_tail_terminated", "bytes": len(tail)})
            self._record_repair("torn_tail_terminated", bytes=len(tail))
        return repaired

    @staticmethod
    def _tail_is_valid_entry(tail: bytes) -> bool:
        """Whether the trailing bytes are a complete, consistent ledger entry.

        "Valid JSON" is not enough: a line that parses but misses a required
        field (or whose idempotency key does not match its content) is not a
        ledger entry. Terminating such a line would turn it into a permanent
        corrupt line; it has to be truncated away.
        """
        if not tail.strip():
            return False
        try:
            record = json.loads(tail.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        try:
            AcceptanceEntry.from_record(record)
        except LedgerCorruptError:
            return False
        return True

    # -- writing ---------------------------------------------------------

    def append(self, entry: AcceptanceEntry) -> tuple[AcceptanceEntry, bool]:
        """Append an entry. Returns ``(entry, created)``.

        ``created`` is ``False`` when an entry with the same idempotency key
        already exists — the ledger is append-only, so the existing record
        stays exactly as it was. The whole read-check-append sequence runs
        under the file lock, so two concurrent writers cannot both pass the
        duplicate check.
        """
        with self._lock, self._locked():
            entries, _ = self._read_entries_unlocked()
            if any(item.idempotency_key == entry.idempotency_key for item in entries):
                return entry, False
            self._repair_tail()
            self.dir.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry.to_record(), ensure_ascii=False) + "\n"
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            return entry, True

    def project_ids(self) -> list[str]:
        return [entry.project_id for entry in self.read()]


# ---------------------------------------------------------------------------
# high level operations
# ---------------------------------------------------------------------------


def pipeline_has_publish_stage(pipeline_type: Optional[str]) -> Optional[bool]:
    """Whether the pipeline manifest declares a ``publish`` stage.

    ``None`` when the manifest cannot be loaded — an unknown pipeline must not
    be guessed into either answer.
    """
    if not pipeline_type:
        return None
    try:
        from lib.pipeline_loader import get_stage_order, load_pipeline_readonly

        manifest = load_pipeline_readonly(pipeline_type)
        return "publish" in get_stage_order(manifest)
    except Exception:
        return None


def has_publish_checkpoint(project_dir: Path) -> bool:
    """Whether a publish checkpoint exists (completed or awaiting_human)."""
    for path in sorted(Path(project_dir).glob("checkpoint_*.json")):
        data = _read_json(path)
        if str(data.get("stage") or "") != "publish":
            continue
        if data.get("status") in ("completed", "awaiting_human"):
            return True
    return False


def acceptance_finality(project_dir: Path, pipeline_type: Optional[str]) -> dict[str, Any]:
    """Is the acceptance final, is the project still in production, or is it
    unknown?

    ``terminal`` — the pipeline manifest has no publish stage, or a publish
    checkpoint exists (completed / awaiting_human). Only a terminal project
    can be "missing from the ledger".

    ``pending`` — the pipeline has a publish stage and no publish checkpoint
    yet: the project is still in production, so it must not block the
    completeness check.

    ``unknown`` — the pipeline type is missing or its manifest cannot be
    loaded. The finality cannot be proven, so the project must NOT be waved
    through as "still in production": it blocks the completeness check.
    """
    publish_stage = pipeline_has_publish_stage(pipeline_type)
    publish_checkpoint = has_publish_checkpoint(project_dir)
    if publish_stage is False:
        status = "terminal"
    elif publish_stage is True and publish_checkpoint:
        status = "terminal"
    elif publish_stage is True:
        status = "pending"
    else:
        status = "unknown"
    return {
        "status": status,
        "terminal": status == "terminal",
        "publish_stage": publish_stage,
        "publish_checkpoint": publish_checkpoint,
    }


def accept_project(
    project_dir: Path,
    projects_dir: Path | str = PROJECTS_DIR,
    *,
    derived_from: Optional[str] = None,
) -> tuple[AcceptanceEntry, bool, AcceptanceEvaluation]:
    """Evaluate accepted-v1 for one project and freeze the result.

    Returns ``(entry, created, evaluation)``. ``created`` is ``False`` when the
    project was already accepted with the same render (idempotent re-run).
    Raises :class:`ProjectNotAcceptedError` when the predicate does not hold
    and :class:`ProjectIdentityError` when ``project.json`` declares a
    project_id that differs from the directory name.
    """
    project_dir = Path(project_dir)
    resolve_project_id(project_dir)
    evaluation = evaluate(project_dir, derived_from=derived_from)
    if not evaluation.accepted:
        raise ProjectNotAcceptedError(evaluation)
    entry = build_entry(evaluation, projects_dir)
    ledger = AcceptanceLedger(projects_dir)
    stored, created = ledger.append(entry)
    return stored, created, evaluation


def backfill(projects_dir: Path | str = PROJECTS_DIR) -> dict[str, Any]:
    """Accept every project on disk that already satisfies accepted-v1.

    Idempotent: a project already in the ledger is not written again. Probe
    projects are included — "production" (accepted minus probes) is derived
    from the frozen probe pattern list at read time, not at write time.

    Internal / test use only. PRD §1.2 决定不做历史回填（历史数字冻结为文档值，
    账本从新项目开始累积，新旧账本窗口不得混算），因此本函数不得由 CLI 暴露：
    ``om accept --backfill`` 直接拒绝。
    """
    projects_dir = Path(projects_dir)
    ledger = AcceptanceLedger(projects_dir)
    scanned = accepted = appended = already = 0
    rejected: dict[str, int] = {}
    for project_dir in sorted(
        path for path in projects_dir.iterdir()
        if path.is_dir() and path.name != LEDGER_DIR_NAME
    ):
        scanned += 1
        try:
            resolve_project_id(project_dir)
        except ProjectIdentityError:
            rejected["project id mismatch"] = rejected.get("project id mismatch", 0) + 1
            continue
        evaluation = evaluate(project_dir)
        if not evaluation.accepted:
            rejected[evaluation.reason] = rejected.get(evaluation.reason, 0) + 1
            continue
        accepted += 1
        _, created = ledger.append(build_entry(evaluation, projects_dir))
        if created:
            appended += 1
        else:
            already += 1
    return {
        "scanned": scanned,
        "accepted": accepted,
        "appended": appended,
        "already_accepted": already,
        "rejected": dict(sorted(rejected.items())),
        "ledger": str(ledger.path),
        "predicate_version": PREDICATE_VERSION,
        "probe_version": PROBE_VERSION,
    }


def lineage_root(project_id: str, parents: dict[str, str]) -> str:
    """Walk ``derived_from`` up to the lineage root.

    A link that points outside the ledger (an upstream plan id that was never
    accepted itself) ends the chain: that id *is* the root. Cycles are broken
    instead of looping forever.
    """
    current = project_id
    seen = {current}
    while True:
        parent = parents.get(current)
        if not parent:
            return current
        if parent in seen:
            return current
        seen.add(parent)
        current = parent


def ledger_groups(entries: list[AcceptanceEntry]) -> list[dict[str, Any]]:
    """Group ledger entries by lineage root.

    Every accepted deliverable counts once in ``accepted_deliverables``; the
    lineage-deduplicated ``accepted`` count is the number of groups. A group is
    a probe group when any of its deliverables matches a probe pattern *of the
    frozen list of that entry's ``probe_version``* — the current list is never
    applied retroactively.
    """
    from fnmatch import fnmatch

    parents = {
        entry.project_id: entry.derived_from
        for entry in entries
        if entry.derived_from
    }
    by_root: dict[str, list[AcceptanceEntry]] = {}
    for entry in entries:
        root = lineage_root(entry.project_id, parents)
        by_root.setdefault(root, []).append(entry)

    groups: list[dict[str, Any]] = []
    for root, members in sorted(by_root.items()):
        members = sorted(members, key=lambda item: (item.accepted_at, item.project_id))
        representative = next(
            (item for item in members if item.project_id == root), members[0]
        )
        probe = None
        member_probe: dict[str, Optional[str]] = {}
        unknown_probe_version = False
        for item in members:
            patterns = probe_patterns_for(item.probe_version)
            if patterns is None:
                unknown_probe_version = True
                member_probe[item.project_id] = None
                continue
            pattern = next(
                (pattern for pattern in patterns if fnmatch(item.project_id, pattern)),
                None,
            )
            member_probe[item.project_id] = pattern
            probe = probe or pattern
        groups.append({
            "root": root,
            "project_ids": [item.project_id for item in members],
            "representative": representative.project_id,
            "probe_pattern": probe,
            "member_probe_patterns": member_probe,
            "is_probe": probe is not None,
            "unknown_probe_version": unknown_probe_version,
            "accepted_at": representative.accepted_at,
        })
    return groups


def ledger_counts(
    projects_dir: Path | str = PROJECTS_DIR,
) -> dict[str, Any]:
    """Accepted / production counts read from the ledger.

    ``accepted`` is lineage-deduplicated (variants of one source plan count
    once); ``accepted_deliverables`` is the number of distinct project ids in
    the ledger. ``production`` is ``accepted`` minus the groups whose
    deliverables match a probe pattern of the frozen list registered for the
    entry's ``probe_version``.
    """
    ledger = AcceptanceLedger(projects_dir)
    entries, state = ledger.entries_with_state()
    groups = ledger_groups(entries)
    deliverables = sorted({entry.project_id for entry in entries})
    member_probe: dict[str, Optional[str]] = {}
    for group in groups:
        member_probe.update(group.get("member_probe_patterns") or {})
    return {
        "present": ledger.exists(),
        "path": str(ledger.path),
        "accepted": len(groups),
        "production": sum(1 for group in groups if not group["is_probe"]),
        "accepted_deliverables": len(deliverables),
        # the entry list is "ledger_entries"; "entries" in the report is the
        # count — the same name must never mean two different things
        "ledger_entries": entries,
        "project_ids": deliverables,
        "groups": groups,
        "member_probe_patterns": member_probe,
        "state": state,
    }


__all__ = [
    "AcceptanceEntry",
    "AcceptanceError",
    "AcceptanceEvaluation",
    "AcceptanceLedger",
    "LedgerCorruptError",
    "ProjectIdentityError",
    "ProjectNotAcceptedError",
    "ProjectPathError",
    "RenderPathError",
    "LEDGER_DIR_NAME",
    "LEDGER_FILE_NAME",
    "PREDICATE_VERSION",
    "PROBE_PATTERNS",
    "PROBE_VERSION",
    "accept_project",
    "backfill",
    "acceptance_finality",
    "build_entry",
    "evaluate",
    "evaluate_predicate",
    "find_render",
    "has_publish_checkpoint",
    "idempotency_key",
    "ledger_counts",
    "ledger_groups",
    "lineage_root",
    "pipeline_has_publish_stage",
    "probe_patterns_for",
    "resolve_derived_from",
    "resolve_project_dir",
    "resolve_project_id",
    "sha256_file",
]
