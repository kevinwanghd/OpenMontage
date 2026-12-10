"""Disk-pressure gate for the retention policy (CARD-T17, PRD §7.3).

The retention policy is what keeps 14 accepted deliverables a day
sustainable, but a policy that only runs when somebody remembers to run it
is not a policy. The disk gate is the part that watches: it measures the
filesystem that holds the projects root and it has two thresholds.

* at the **warning** threshold (80% by default) the operator is told that the
  disk is filling up — the gate records the warning and ``om retention
  status`` shows it;
* at the **pause** threshold (90% by default) **no new paid submission may
  start**. The pause lives in a state file, so it survives a restart, it is
  visible to ``om retention status`` and it is lifted with ``om retention
  resume``.

Both thresholds are configurable (``retention.warn_disk_percent`` /
``retention.pause_disk_percent`` in ``config.yaml``).

The gate is deliberately conservative about what it does *not* do: it never
deletes anything, it never rewrites a ledger, and it never refuses a call
that submits nothing (a quote or an asset-cache hit is not a new
submission). It also never turns a healthy machine into a blocked one: with
the default thresholds a submission is only refused when the filesystem is
actually at or above 90% used.

Modes:

``enforce`` (default)
    the paid-call path refuses new submissions while the gate is paused;
``warn``
    the gate records the warning and the pause, reports both, and lets
    submissions through — an observation-only deployment;
``observe``
    read-only: nothing is written and nothing is enforced.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from lib.paths import PROJECTS_DIR, REPO_ROOT

SCHEMA_VERSION = "1.0"

#: Overrides the default state file location (tests, staging).
STATE_PATH_ENV = "OPENMONTAGE_DISK_GATE_STATE"

#: Overrides the repository configuration path.
CONFIG_PATH_ENV = "OPENMONTAGE_CONFIG"

#: Disk usage (percent) at which the operator is warned.
DEFAULT_WARN_PERCENT = 80.0

#: Disk usage (percent) at which new submissions are paused.
DEFAULT_PAUSE_PERCENT = 90.0

MODE_ENFORCE = "enforce"
MODE_WARN = "warn"
MODE_OBSERVE = "observe"
MODES = (MODE_ENFORCE, MODE_WARN, MODE_OBSERVE)

STATUS_OK = "ok"
STATUS_WARNING = "disk_warning"
STATUS_PAUSED = "disk_paused"

REASON_DISK_PRESSURE = "disk_pressure"
REASON_MANUAL = "manual_pause"

_LOCK_TIMEOUT_S = 5.0
_LOCK_STALE_S = 120.0

#: How long a usage reading stays fresh. The paid-call path asks the gate on
#: every metered call; re-measuring the filesystem that often is pointless.
_EVAL_INTERVAL_S = 30.0

_EPS = 1e-9


class DiskGateError(RuntimeError):
    """The disk-gate state is missing, malformed or otherwise unusable."""


class DiskPaused(DiskGateError):
    """A new paid submission is not allowed while the disk gate is paused."""

    def __init__(self, decision: "DiskDecision") -> None:
        super().__init__(decision.message)
        self.decision = decision


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def default_state_path() -> Path:
    """Where the disk-gate state lives unless the caller says otherwise."""
    override = os.environ.get(STATE_PATH_ENV)
    if override:
        return Path(override)
    return REPO_ROOT / ".state" / "retention" / "disk_gate.json"


def default_config_path() -> Path:
    """Where the repository configuration lives unless the caller says otherwise."""
    override = os.environ.get(CONFIG_PATH_ENV)
    if override:
        return Path(override)
    return REPO_ROOT / "config.yaml"


def disk_usage_percent(path: Path | str = PROJECTS_DIR) -> tuple[float, int, int]:
    """``(used_percent, used_bytes, total_bytes)`` of the filesystem holding ``path``.

    ``path`` is resolved to an existing ancestor first: a not-yet-created
    projects root still has a filesystem, and the answer must not depend on
    whether the directory happens to exist.
    """
    target = Path(path)
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(str(probe))
    except OSError as exc:  # pragma: no cover - unreadable mount
        raise DiskGateError(f"cannot read disk usage for {probe}: {exc}") from exc
    total = int(usage.total)
    used = int(usage.used)
    percent = 0.0 if total <= 0 else 100.0 * used / total
    return percent, used, total


@dataclass(frozen=True)
class DiskThresholds:
    """The two disk thresholds, in percent of the filesystem used."""

    warn_percent: float = DEFAULT_WARN_PERCENT
    pause_percent: float = DEFAULT_PAUSE_PERCENT

    def __post_init__(self) -> None:
        if not 0 < self.warn_percent < self.pause_percent <= 100:
            raise ValueError(
                "disk thresholds must satisfy 0 < warn < pause <= 100 "
                f"(got warn={self.warn_percent}, pause={self.pause_percent})"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "warn_percent": self.warn_percent,
            "pause_percent": self.pause_percent,
        }


@dataclass(frozen=True)
class DiskDecision:
    """Whether a new submission may start, and why."""

    allowed: bool
    status: str
    reason: Optional[str]
    message: str
    used_percent: float
    thresholds: DiskThresholds
    mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "reason": self.reason,
            "message": self.message,
            "used_percent": round(self.used_percent, 2),
            "thresholds": self.thresholds.to_dict(),
            "mode": self.mode,
        }


def thresholds_from_config(config_path: Optional[Path | str] = None) -> DiskThresholds:
    """Read the retention thresholds from the repository configuration.

    A missing or broken configuration reads as the documented defaults: the
    gate must not disappear because a config file is malformed.
    """
    path = Path(config_path) if config_path is not None else default_config_path()
    retention = _retention_config(path)
    try:
        return DiskThresholds(
            warn_percent=float(retention.warn_disk_percent),
            pause_percent=float(retention.pause_disk_percent),
        )
    except (TypeError, ValueError):
        return DiskThresholds()


def mode_from_config(config_path: Optional[Path | str] = None) -> str:
    """Read the disk-gate mode from the repository configuration."""
    path = Path(config_path) if config_path is not None else default_config_path()
    mode = str(_retention_config(path).disk_gate_mode or MODE_ENFORCE)
    return mode if mode in MODES else MODE_ENFORCE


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


def _empty_state() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "paused": None,
        "warning": None,
        "manual_pause": False,
        "last_evaluated": None,
        "last_used_percent": None,
        "updated_at": None,
    }


class DiskGate:
    """Reads the disk, keeps the pause state, and answers "may I submit?"."""

    def __init__(
        self,
        state_path: Optional[Path | str] = None,
        *,
        thresholds: Optional[DiskThresholds] = None,
        mode: Optional[str] = None,
        watch_path: Optional[Path | str] = None,
        config_path: Optional[Path | str] = None,
        clock=None,
    ):
        self.state_path = Path(state_path) if state_path is not None else default_state_path()
        self.thresholds = thresholds or thresholds_from_config(config_path)
        self.mode = mode or mode_from_config(config_path)
        self.watch_path = Path(watch_path) if watch_path is not None else PROJECTS_DIR
        self.clock = clock or _utc_now

    # -- state -----------------------------------------------------------

    def _now(self) -> str:
        return self.clock().isoformat()

    def exists(self) -> bool:
        return self.state_path.is_file()

    def _load(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return _empty_state()
        try:
            document = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DiskGateError(
                f"disk gate state is unreadable: {self.state_path}: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise DiskGateError(f"disk gate state must be a JSON object: {self.state_path}")
        state = _empty_state()
        state.update(document)
        return state

    def _save(self, state: dict[str, Any]) -> None:
        state["version"] = SCHEMA_VERSION
        state["updated_at"] = self._now()
        state["thresholds"] = self.thresholds.to_dict()
        state["mode"] = self.mode
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, indent=2, ensure_ascii=False, allow_nan=False)
        tmp = self.state_path.with_name(f"{self.state_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            self._replace(tmp)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _replace(self, tmp: Path) -> None:
        """Move the temp file over the state file, retrying on Windows."""
        last: Optional[OSError] = None
        for attempt in range(10):
            try:
                os.replace(tmp, self.state_path)
                return
            except PermissionError as exc:  # pragma: no cover - Windows only
                last = exc
                time.sleep(0.05 * (attempt + 1))
        raise DiskGateError(f"disk gate state could not be written: {last}")

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Serialize read-modify-write cycles on the state file."""
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        token = uuid.uuid4().hex
        deadline = time.monotonic() + _LOCK_TIMEOUT_S
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DiskGateError(
                f"disk gate state directory is not writable: {self.state_path.parent}: {exc}"
            ) from exc
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._lock_is_stale(lock_path):
                    _remove_lock(lock_path)
                    time.sleep(0.02)
                    continue
                if time.monotonic() >= deadline:
                    raise DiskGateError(
                        f"disk gate state is locked by another writer: {self.state_path}"
                    )
                time.sleep(0.05)
                continue
            try:
                os.write(
                    fd,
                    json.dumps({"token": token, "pid": os.getpid(), "at": time.time()}).encode(
                        "utf-8"
                    ),
                )
            finally:
                os.close(fd)
            break
        try:
            yield
        finally:
            try:
                document = json.loads(lock_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                document = {}
            if document.get("token") == token:
                _remove_lock(lock_path)

    def _lock_is_stale(self, lock_path: Path) -> bool:
        try:
            document = json.loads(lock_path.read_text(encoding="utf-8"))
            stamp = float(document.get("at") or 0.0)
            if stamp <= 0:
                raise ValueError("no timestamp")
        except (OSError, ValueError, TypeError):
            try:
                stamp = lock_path.stat().st_mtime
            except OSError:
                return False
        return (time.time() - stamp) > _LOCK_STALE_S

    # -- evaluation -----------------------------------------------------

    def evaluate(self, used_percent: Optional[float] = None, *, force: bool = False) -> dict[str, Any]:
        """Measure the disk and update the warning / pause state.

        ``used_percent`` injects a reading (tests, or an operator who knows
        better). ``force`` re-measures even when the last reading is fresh.
        The reading is cached for :data:`_EVAL_INTERVAL_S` seconds so the
        paid-call path can ask cheaply.
        """
        state = self._load()
        last = state.get("last_evaluated_at")
        fresh = False
        if not force and isinstance(last, (int, float)):
            fresh = (time.time() - float(last)) < _EVAL_INTERVAL_S
        if used_percent is None and fresh:
            used_percent = float(state.get("last_used_percent") or 0.0)
        if used_percent is None:
            used_percent, _used, _total = disk_usage_percent(self.watch_path)

        state["last_evaluated"] = self._now()
        state["last_evaluated_at"] = time.time()
        state["last_used_percent"] = float(used_percent)

        manual = bool(state.get("manual_pause"))
        paused = state.get("paused")
        if used_percent >= self.thresholds.pause_percent:
            if manual:
                # A manual pause outranks the disk reading: keep it, but
                # refresh the disk numbers so the operator sees both.
                state["paused"] = {**(paused or {}), "manual": True}
            else:
                state["paused"] = {
                    "reason": REASON_DISK_PRESSURE,
                    "message": (
                        f"disk usage {used_percent:.1f}% reached the pause threshold "
                        f"({self.thresholds.pause_percent:.1f}%) — new submissions are paused"
                    ),
                    "used_percent": round(float(used_percent), 2),
                    "at": self._now(),
                    "manual": False,
                }
        else:
            if manual:
                state["paused"] = {**(paused or {}), "manual": True}
            else:
                # The disk came back below the threshold: an automatic pause
                # lifts itself. A manual pause does not.
                state["paused"] = None

        if used_percent >= self.thresholds.warn_percent:
            state["warning"] = {
                "used_percent": round(float(used_percent), 2),
                "at": self._now(),
                "threshold": self.thresholds.warn_percent,
            }
        else:
            state["warning"] = None

        if self.mode == MODE_OBSERVE:
            # observe mode writes nothing: the state stays a report, not a gate.
            return self._status_from(state, used_percent)

        with self._write_lock():
            self._save(state)
        return self._status_from(state, used_percent)

    def _status_from(self, state: dict[str, Any], used_percent: float) -> dict[str, Any]:
        paused = state.get("paused")
        warning = state.get("warning")
        if paused:
            status = STATUS_PAUSED
        elif warning:
            status = STATUS_WARNING
        else:
            status = STATUS_OK
        return {
            "status": status,
            "mode": self.mode,
            "paused": paused,
            "warning": warning,
            "manual_pause": bool(state.get("manual_pause")),
            "used_percent": round(float(used_percent), 2),
            "thresholds": self.thresholds.to_dict(),
            "state_path": str(self.state_path),
            "watch_path": str(self.watch_path),
            "last_evaluated": state.get("last_evaluated"),
        }

    def status(self, *, refresh: bool = False) -> dict[str, Any]:
        """The gate's current state. Read-only unless ``refresh`` is asked for."""
        if refresh:
            return self.evaluate(force=True)
        state = self._load()
        used = float(state.get("last_used_percent") or 0.0)
        return self._status_from(state, used)

    def check_submission(self, *, refresh: bool = False) -> DiskDecision:
        """May a new paid submission start right now?"""
        status = self.evaluate(force=refresh) if refresh else self._evaluate_cached()
        paused = status.get("paused")
        warning = status.get("warning")
        used = float(status.get("used_percent") or 0.0)
        if self.mode == MODE_OBSERVE:
            return DiskDecision(
                allowed=True,
                status=STATUS_OK,
                reason=None,
                message="disk gate in observe mode: nothing is enforced",
                used_percent=used,
                thresholds=self.thresholds,
                mode=self.mode,
            )
        if paused and self.mode == MODE_ENFORCE:
            return DiskDecision(
                allowed=False,
                status=STATUS_PAUSED,
                reason=str(paused.get("reason") or REASON_DISK_PRESSURE),
                message=str(paused.get("message") or "new submissions are paused"),
                used_percent=used,
                thresholds=self.thresholds,
                mode=self.mode,
            )
        if paused:
            # warn mode: the pause is recorded and reported, but it does not
            # stop the submissions.
            return DiskDecision(
                allowed=True,
                status=STATUS_PAUSED,
                reason=str(paused.get("reason") or REASON_DISK_PRESSURE),
                message=(
                    f"{paused.get('message') or 'paused'} (advisory: warn mode does not block)"
                ),
                used_percent=used,
                thresholds=self.thresholds,
                mode=self.mode,
            )
        if warning:
            return DiskDecision(
                allowed=True,
                status=STATUS_WARNING,
                reason=None,
                message=(
                    f"disk usage {used:.1f}% is above the warning threshold "
                    f"({self.thresholds.warn_percent:.1f}%)"
                ),
                used_percent=used,
                thresholds=self.thresholds,
                mode=self.mode,
            )
        return DiskDecision(
            allowed=True,
            status=STATUS_OK,
            reason=None,
            message=f"disk usage {used:.1f}% is below the warning threshold",
            used_percent=used,
            thresholds=self.thresholds,
            mode=self.mode,
        )

    def _evaluate_cached(self) -> dict[str, Any]:
        """Evaluate without forcing a fresh measurement when one is available."""
        state = self._load()
        last = state.get("last_evaluated_at")
        if isinstance(last, (int, float)) and (time.time() - float(last)) < _EVAL_INTERVAL_S:
            return self._status_from(state, float(state.get("last_used_percent") or 0.0))
        return self.evaluate()

    # -- manual control --------------------------------------------------

    def pause(self, reason: str = REASON_MANUAL, *, message: Optional[str] = None) -> dict[str, Any]:
        """Pause the gate by hand (an operator decision, not a disk reading)."""
        with self._write_lock():
            state = self._load()
            state["manual_pause"] = True
            state["paused"] = {
                "reason": reason,
                "message": message or f"paused by hand: {reason}",
                "at": self._now(),
                "manual": True,
                "used_percent": state.get("last_used_percent"),
            }
            self._save(state)
        return self.status()

    def resume(self) -> dict[str, Any]:
        """Lift the pause — the only way out of a paused disk gate."""
        with self._write_lock():
            state = self._load()
            state["manual_pause"] = False
            state["paused"] = None
            self._save(state)
        return self.status()


def _remove_lock(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


__all__ = [
    "DEFAULT_PAUSE_PERCENT",
    "DEFAULT_WARN_PERCENT",
    "DiskDecision",
    "DiskGate",
    "DiskGateError",
    "DiskPaused",
    "DiskThresholds",
    "MODE_ENFORCE",
    "MODE_OBSERVE",
    "MODE_WARN",
    "MODES",
    "REASON_DISK_PRESSURE",
    "REASON_MANUAL",
    "STATUS_OK",
    "STATUS_PAUSED",
    "STATUS_WARNING",
    "default_state_path",
    "disk_usage_percent",
    "mode_from_config",
    "thresholds_from_config",
]
