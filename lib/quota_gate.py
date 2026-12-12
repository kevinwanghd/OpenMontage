"""Quota hard gate (CARD-T06a).

Three independent signals become one machine-decidable gate:

* the **daily spend cap** (USD) — how much a day may cost;
* the **unknown-submission reserve** — money that may already have been paid
  because the provider never answered, counted at its full reserved amount;
* the **provider point balance** — a membership account's remaining points,
  which must stop the run before the account goes negative.

The daily window reuses :class:`lib.batch.QuotaAccount`: the rolling-window
reservation semantics (atomic reserve, window reset) are the same problem, so
the limit decision is ``QuotaAccount.try_reserve`` instead of a second,
subtly different comparison.

Contract:

* :meth:`QuotaGate.check` never spends and never submits — it answers "may a
  new paid submission happen?";
* over a limit the gate **auto-pauses**: the answer becomes ``paused_quota``
  and every later check stays paused until somebody calls
  :meth:`QuotaGate.resume` explicitly. Nothing self-heals, because a budget
  that silently refills is not a cap;
* a refused submission raises :class:`QuotaPaused` *before* the provider call,
  so neither a provider request nor a ledger entry is produced.

The gate is **inactive** until a state file exists: a repository with no
quota configuration spends exactly as before. The state file is the single
source of truth for both the CLI and the tool wrapper, so it is addressed by
one path — ``$OPENMONTAGE_QUOTA_STATE`` or the repository default.

The repository configuration decides what "no state file" means
(``config.yaml`` → ``budget.mode``):

* ``cap`` — the gate is **activated from the config**: the configured
  ``budget.total_usd`` becomes the daily cap and the state file is created
  on first use. A cap that is only a number in a YAML file is not a cap.
* ``warn`` / ``observe`` — the gate stays inactive and the paid-call path
  warns **once per process** that the daily cap is not enforced.

Two rules that are easy to misread:

* the spend window resets at **UTC midnight** (a new calendar day starts the
  cap over);
* a **pause never lifts itself**: it survives the day rollover and only an
  explicit ``resume()`` clears it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from lib.batch import BatchError, QuotaAccount
from lib.paths import REPO_ROOT

SCHEMA_VERSION = "1.0"

#: The gate answered "go ahead".
STATUS_OK = "ok"
#: The gate answered "stop": no new paid submission may happen.
STATUS_PAUSED = "paused_quota"

REASON_DAILY_LIMIT = "daily_limit_exceeded"
#: The 80% warning reason (CARD-T06b): the day's spend reached the warning
#: share of the cap. It is a warning, never a pause.
REASON_WARN_80PCT = "daily_limit_80pct"
REASON_PROVIDER_LIMIT = "provider_daily_limit_exceeded"
REASON_POINTS_THRESHOLD = "points_below_threshold"
REASON_COST_UNKNOWN = "cost_unknown"
REASON_MANUAL = "manual_pause"

#: A submission was reserved but nothing is known about the outcome yet.
ENTRY_PENDING = "pending"
#: The provider answered; the reserved amount became real spend.
ENTRY_COMPLETED = "completed"
#: The provider never answered: the reserved amount may already be spent.
ENTRY_UNKNOWN = "unknown"
#: The call failed before the provider could take it: the reserve is released.
ENTRY_FAILED = "failed"

#: States whose reserved amount still counts against the daily cap.
RESERVED_STATES = frozenset({ENTRY_PENDING, ENTRY_UNKNOWN})

#: Share of the daily cap at which the gate warns (CARD-T06b, PRD §9.1).
#: Below it nothing is said; at it one warning per day; at 100% the gate
#: pauses. The warning never changes a decision.
WARN_USAGE_PCT = 0.80

#: Overrides the default state file location (used by tests and by the CLI).
STATE_PATH_ENV = "OPENMONTAGE_QUOTA_STATE"

#: Overrides the repository configuration path (budget mode + total).
CONFIG_PATH_ENV = "OPENMONTAGE_CONFIG"

#: How long a writer waits for the state lock before giving up (fail closed).
_LOCK_TIMEOUT_S = 5.0
#: A lock older than this is treated as debris from a crashed writer.
_LOCK_STALE_S = 120.0

_EPS = 1e-9

#: Sentinel: "argument not given" is different from "argument given as None".
_UNSET = object()


class QuotaGateError(RuntimeError):
    """The quota state is missing, malformed or otherwise unusable."""


class QuotaPaused(QuotaGateError):
    """A new paid submission is not allowed while the gate is paused."""

    def __init__(self, decision: "QuotaDecision") -> None:
        super().__init__(decision.message())
        self.decision = decision


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def default_state_path() -> Path:
    """Where the quota state lives unless the caller says otherwise."""
    override = os.environ.get(STATE_PATH_ENV)
    if override:
        return Path(override)
    return REPO_ROOT / ".state" / "quota" / "quota_state.json"


def default_config_path() -> Path:
    """Where the repository configuration lives unless the caller says otherwise."""
    override = os.environ.get(CONFIG_PATH_ENV)
    if override:
        return Path(override)
    return REPO_ROOT / "config.yaml"


def pricing_exemptions(config_path: Optional[Path | str] = None) -> list[dict[str, str]]:
    """The pricing exemptions declared in the repository config (CARD-T19).

    Each entry names a tool and says why it may be called without a price.
    An entry without a reason never reaches this function: the config model
    rejects it at load time, so a broken exemption list surfaces as a config
    error instead of a silent hole in the budget.
    """
    budget = budget_config(config_path)
    if budget is None:
        return []
    entries = getattr(budget, "pricing_exemptions", None) or []
    return [{"tool": entry.tool, "reason": entry.reason} for entry in entries]


def pricing_exemption_map(config_path: Optional[Path | str] = None) -> dict[str, str]:
    """The exemptions as ``tool -> reason``."""
    return {entry["tool"]: entry["reason"] for entry in pricing_exemptions(config_path)}


def require_pricing_policy(
    state_path: Optional[Path | str] = None,
    *,
    config_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """The effective pricing requirement: whether it is on, and who said so.

    Only an **operator's** explicit switch wins: ``om quota limit
    --require-pricing`` / ``--allow-unpriced`` writes the value *and* marks
    it as the operator's. Everything else — a state file written before this
    switch existed, or one written when the gate was armed from the config —
    leaves the decision to ``config.yaml``, which is where the default
    lives. The state file therefore keeps the operator's choice without
    freezing the repository's default into it.
    """
    path = Path(state_path) if state_path is not None else default_state_path()
    state_value: Optional[bool] = None
    state_effective = False
    if path.is_file():
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            document = {}
        if isinstance(document, dict):
            raw = document.get("require_pricing")
            if isinstance(raw, bool):
                state_value = raw
                state_effective = document.get("require_pricing_set_by") == "operator"
    config_value: Optional[bool] = None
    budget = budget_config(config_path)
    if budget is not None:
        config_value = bool(getattr(budget, "require_pricing", True))
    if state_effective and state_value is not None:
        effective, source = state_value, "state"
    elif config_value is not None:
        effective, source = config_value, "config"
    else:
        effective, source = True, "default"
    return {
        "require_pricing": effective,
        "require_pricing_source": source,
        "state_value": state_value,
        "state_value_is_effective": state_effective,
        "config_value": config_value,
        "mismatch": (
            state_effective
            and state_value is not None
            and config_value is not None
            and state_value != config_value
        ),
    }


#: Cached budget config, keyed by path, invalidated by the file's mtime.
_budget_cache: dict[str, tuple[Any, Any]] = {}
#: Why the last read of a config failed, keyed by path. A broken config must
#: not look like "no budget declared": the operator has to be told that the
#: cap they believe is on is not on.
_budget_errors: dict[str, str] = {}
#: What a config's last read rejected but the budget survived, keyed by path.
#: A rejected pricing exemption list does not disarm the daily cap: the
#: exemption simply does not take effect, so the tool stays refused.
_budget_warnings: dict[str, str] = {}
_log = logging.getLogger(__name__)


def _budget_without_exemptions(path: Path):
    """The budget of a config whose pricing exemption list was rejected.

    A rejected exemption list must not disarm the daily cap: the exemption
    does not take effect, so the tool stays refused -- the fail-closed
    direction. Everything else in the budget section is still read.
    """
    try:
        import yaml

        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    section = raw.get("budget") if isinstance(raw, dict) else None
    if not isinstance(section, dict):
        return None
    section = {key: value for key, value in section.items() if key != "pricing_exemptions"}
    try:
        from lib.config_model import BudgetConfig

        return BudgetConfig.model_validate(section)
    except Exception:
        return None


def budget_config(config_path: Optional[Path | str] = None):
    """The repository budget config (``mode`` + ``total_usd``), or ``None``.

    The config is read through :class:`lib.config_model.OpenMontageConfig`,
    so the gate and the rest of the repository agree on what ``budget.mode``
    means. A missing or broken config reads as "no budget declared".
    """
    path = Path(config_path) if config_path is not None else default_config_path()
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = None
    cached = _budget_cache.get(str(path))
    if cached is not None and cached[0] == stamp:
        return cached[1]
    budget = None
    try:
        from lib.config_model import OpenMontageConfig

        budget = OpenMontageConfig.load(path).budget
    except Exception as exc:
        # A broken config must not make the gate explode, but it must not look
        # like an absent one either: the policy below reports the error so the
        # operator learns the cap is not enforced.
        if path.exists():
            error = f"{type(exc).__name__}: {exc}"
            recovered = _budget_without_exemptions(path)
            if recovered is not None:
                # The budget itself is usable: only the pricing exemption
                # list was rejected. The cap stays enforced and the rejected
                # exemptions do not take effect (the tools stay refused).
                budget = recovered
                error = (
                    f"budget config could not be read ({error}) — the budget "
                    f"was read without the pricing exemption list"
                )
                _budget_warnings[str(path)] = error
                _budget_errors.pop(str(path), None)
            else:
                _budget_warnings.pop(str(path), None)
                _budget_errors[str(path)] = error
            _log.error("quota budget config %s could not be read: %s", path, error)
    else:
        _budget_errors.pop(str(path), None)
        _budget_warnings.pop(str(path), None)
    _budget_cache[str(path)] = (stamp, budget)
    return budget


@dataclass(frozen=True)
class GatePolicy:
    """How the gate should behave for this repository right now."""

    active: bool
    mode: str
    daily_limit_usd: Optional[float]
    reason: str
    state_path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "mode": self.mode,
            "daily_limit_usd": self.daily_limit_usd,
            "reason": self.reason,
            "state_path": str(self.state_path),
        }


def gate_policy(
    state_path: Optional[Path | str] = None,
    *,
    config_path: Optional[Path | str] = None,
) -> GatePolicy:
    """Decide whether the gate enforces anything, and why.

    A state file means the operator configured the gate: it enforces the
    limits in that file. Without a state file the repository config decides —
    ``budget.mode: cap`` activates the gate with the configured daily cap,
    ``warn``/``observe`` leave it inactive (and the paid-call path says so).
    """
    path = Path(state_path) if state_path is not None else default_state_path()
    config_key = str(default_config_path() if config_path is None else config_path)
    budget = budget_config(config_path)
    config_error = _budget_errors.get(config_key)
    # A config whose exemption list was rejected still carries its budget:
    # the warning says what was dropped, the cap keeps working.
    config_warning = _budget_warnings.get(config_key)
    if path.is_file():
        return GatePolicy(
            active=True,
            mode="configured",
            daily_limit_usd=None,
            reason=(
                "a quota state file exists: the gate enforces its limits"
                + (f" ({config_warning})" if config_warning else "")
            ),
            state_path=path,
        )
    if config_error:
        return GatePolicy(
            active=False,
            mode="config_error",
            daily_limit_usd=None,
            reason=(
                f"budget config could not be read ({config_error}): "
                f"the daily cap is NOT enforced"
            ),
            state_path=path,
        )
    mode = getattr(getattr(budget, "mode", None), "value", None) or "warn"
    if mode == "cap":
        total = float(getattr(budget, "total_usd", 0.0) or 0.0)
        return GatePolicy(
            active=True,
            mode="cap",
            daily_limit_usd=total,
            reason=(
                f"budget mode 'cap': the gate is activated with the configured "
                f"{total} USD daily cap"
                + (f" ({config_warning})" if config_warning else "")
            ),
            state_path=path,
        )
    return GatePolicy(
        active=False,
        mode=mode,
        daily_limit_usd=None,
        reason=(
            f"no quota state file and budget mode is '{mode}': "
            f"the daily cap is NOT enforced"
        ),
        state_path=path,
    )


def activate_from_config(
    state_path: Optional[Path | str] = None,
    *,
    config_path: Optional[Path | str] = None,
) -> Optional[Path]:
    """Create the state file from the repository budget config (cap mode).

    Returns the state path when a file was created, ``None`` when the gate
    was already configured or the config does not ask for a hard cap.
    """
    policy = gate_policy(state_path, config_path=config_path)
    if policy.mode != "cap" or policy.state_path.is_file():
        return None
    gate = QuotaGate(policy.state_path)
    gate.configure(
        daily_limit_usd=policy.daily_limit_usd,
        # The pricing switch is *not* copied from the config: the config
        # stays the default and the state file only carries the operator's
        # explicit choice (CARD-T19).
        source="config.yaml budget.mode=cap",
    )
    return policy.state_path


def gate_report(
    state_path: Optional[Path | str] = None,
    *,
    config_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """A one-screen report of the gate: active or not, and why."""
    policy = gate_policy(state_path, config_path=config_path)
    report = policy.to_dict()
    report["usage_pct"] = None
    report["warning_threshold_pct"] = int(round(WARN_USAGE_PCT * 100))
    # The pricing requirement is part of the gate's policy (CARD-T19): whether
    # an unpriceable paid call is refused, and who decided.
    report.update(require_pricing_policy(policy.state_path, config_path=config_path))
    report["pricing_exemptions"] = pricing_exemptions(config_path)
    if policy.state_path.is_file():
        status = QuotaGate(policy.state_path).status()
        report.update(
            {
                "daily_limit_usd": status.get("daily_limit_usd"),
                "spent_usd": status.get("spent_usd"),
                "usage_pct": status.get("usage_pct"),
                "warning_threshold_pct": status.get("warning_threshold_pct"),
                "paused": status.get("paused"),
                "any_paused": status.get("any_paused"),
            }
        )
    elif policy.daily_limit_usd:
        # The cap is configured but the ledger does not exist yet: nothing was
        # spent today.
        report["daily_limit_usd"] = policy.daily_limit_usd
        report["usage_pct"] = 0.0
    return report


def _amount(value: Any, name: str) -> float:
    """Validate a non-negative, finite amount (spend, points, limits)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuotaGateError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise QuotaGateError(f"{name} must be finite, got {value!r}")
    if number < 0:
        raise QuotaGateError(f"{name} must be non-negative, got {value!r}")
    return number


def _number(value: Any, name: str) -> float:
    """Validate a finite number (a balance may legitimately be negative)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuotaGateError(f"{name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise QuotaGateError(f"{name} must be finite, got {value!r}")
    return number


def _remove_lock(path: Path) -> None:
    """Delete the lock file, tolerating a Windows sharing violation.

    Another process may still be reading the lock file; a leftover lock is
    reclaimed as stale later, so a failed delete is not fatal.
    """
    for attempt in range(5):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.02 * (attempt + 1))
        except OSError:
            return


def _empty_state() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "day": None,
        "daily_limit_usd": None,
        "currency": "USD",
        # ``None`` means "not set here": the repository config decides.
        "require_pricing": None,
        "paused": None,
        "provider_pauses": {},
        "entries": [],
        "providers": {},
        "events": [],
    }


@dataclass(frozen=True)
class QuotaDecision:
    """The gate's answer to "may a new paid submission happen?"."""

    status: str
    reason: Optional[str] = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.status == STATUS_OK

    @property
    def paused(self) -> bool:
        return self.status == STATUS_PAUSED

    def message(self) -> str:
        if self.allowed:
            return "quota ok"
        return f"quota paused ({self.reason}): {self.detail.get('message', 'no new submissions')}"

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "detail": dict(self.detail)}


class QuotaGate:
    """Persistent quota state plus the decisions taken from it."""

    def __init__(
        self,
        state_path: Optional[Path | str] = None,
        *,
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.state_path = Path(state_path) if state_path is not None else default_state_path()
        self.clock = clock or _utc_now

    # -- state ----------------------------------------------------------

    @classmethod
    def state_exists(cls) -> bool:
        """True when a quota state file is configured (the gate is active)."""
        return default_state_path().is_file()

    def exists(self) -> bool:
        return self.state_path.is_file()

    def _now(self) -> str:
        return self.clock().isoformat()

    def _today(self) -> str:
        return self.clock().date().isoformat()

    def _load(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return _empty_state()
        try:
            document = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Fail closed: an unreadable cap must not read as "no cap".
            raise QuotaGateError(f"quota state is unreadable: {self.state_path}: {exc}") from exc
        if not isinstance(document, dict):
            raise QuotaGateError(f"quota state must be a JSON object: {self.state_path}")
        state = _empty_state()
        state.update(document)
        state.setdefault("entries", [])
        state.setdefault("providers", {})
        state.setdefault("provider_pauses", {})
        state.setdefault("events", [])
        if not isinstance(state["entries"], list) or not all(
            isinstance(entry, dict) for entry in state["entries"]
        ):
            raise QuotaGateError(f"quota state entries are malformed: {self.state_path}")
        if not isinstance(state["providers"], dict):
            raise QuotaGateError(f"quota state providers are malformed: {self.state_path}")
        limit = state.get("daily_limit_usd")
        if limit is not None:
            state["daily_limit_usd"] = _amount(limit, "daily_limit_usd")
        return state

    def _save(self, state: dict[str, Any]) -> None:
        state["version"] = SCHEMA_VERSION
        state["updated_at"] = self._now()
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            payload = json.dumps(state, indent=2, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise QuotaGateError(f"quota state holds a non-finite number: {exc}") from exc
        # A unique temp name: two writers must never share a scratch file.
        tmp = self.state_path.with_name(f"{self.state_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            self._replace(tmp)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def _replace(self, tmp: Path) -> None:
        """Move the temp file over the state file, retrying on Windows.

        On Windows a reader that has the file open without delete sharing
        makes ``os.replace`` fail with ``PermissionError``; a short retry
        keeps a concurrent ``om quota status`` from breaking a paid call.
        """
        last: Optional[OSError] = None
        for attempt in range(10):
            try:
                os.replace(tmp, self.state_path)
                return
            except PermissionError as exc:  # pragma: no cover - Windows only
                last = exc
                time.sleep(0.05 * (attempt + 1))
        raise QuotaGateError(f"quota state could not be written: {last}")

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Serialize read-modify-write cycles on the state file.

        Two paid tools running in parallel must not both read the same
        snapshot and write it back: the second write would drop the first
        one's reservation, and the money would vanish from the account.

        A lock left behind by a crashed writer is debris, not a live holder:
        it is reclaimed once it is older than :data:`_LOCK_STALE_S`.
        """
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        token = uuid.uuid4().hex
        deadline = time.monotonic() + _LOCK_TIMEOUT_S
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise QuotaGateError(
                f"quota state directory is not writable: {self.state_path.parent}: {exc}"
            ) from exc
        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._lock_is_stale(lock_path):
                    _remove_lock(lock_path)
                    time.sleep(0.02)
                    continue
                if time.monotonic() >= deadline:
                    raise QuotaGateError(
                        f"quota state is locked by another writer: {self.state_path}"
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
        """True when the lock file is debris from a crashed writer.

        A lock that was just created is empty until its owner writes the
        token, so an unreadable file is judged by its modification time
        instead: a fresh lock is not stale, a crashed one is.
        """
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

    # -- accounting -----------------------------------------------------

    def _day_entries(
        self, state: dict[str, Any], provider: Optional[str] = None, day: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Entries of one calendar day (UTC).

        The spend window resets at UTC midnight: yesterday's spend is not
        counted against today's cap. A *pause* is not part of that reset —
        it survives the day rollover and only an explicit ``resume()`` lifts
        it.
        """
        today = day or self._today()
        entries = [e for e in state.get("entries", []) if e.get("day") == today]
        if provider is not None:
            entries = [e for e in entries if e.get("provider") == provider]
        return entries

    @staticmethod
    def _entry_spend(entry: dict[str, Any]) -> float:
        """Amount an entry contributes to the daily cap.

        ``pending`` and ``unknown`` contribute their **full reserve**: the
        provider may already have billed the call, so the money is spent for
        accounting purposes until reconciliation proves otherwise.
        """
        state = entry.get("state")
        if state == ENTRY_FAILED:
            actual = entry.get("actual_usd")
            return float(actual) if isinstance(actual, (int, float)) else 0.0
        if state == ENTRY_COMPLETED:
            actual = entry.get("actual_usd")
            if isinstance(actual, (int, float)):
                return float(actual)
        reserved = entry.get("reserved_usd")
        return float(reserved) if isinstance(reserved, (int, float)) else 0.0

    def _day_spend(self, state: dict[str, Any], provider: Optional[str] = None) -> float:
        return sum(self._entry_spend(e) for e in self._day_entries(state, provider))

    def _day_points(self, state: dict[str, Any], provider: str) -> tuple[float, float]:
        """(consumed, reserved) points for one provider today."""
        consumed = 0.0
        reserved = 0.0
        for entry in self._day_entries(state, provider):
            points = entry.get("points")
            if not isinstance(points, (int, float)):
                continue
            if entry.get("state") in (ENTRY_COMPLETED, ENTRY_UNKNOWN):
                consumed += float(points)
            elif entry.get("state") == ENTRY_PENDING:
                reserved += float(points)
        return consumed, reserved

    def _unpriced_today(self, state: dict[str, Any], provider: Optional[str] = None) -> int:
        """Paid submissions whose cost could not be priced.

        A cap cannot cover a call nobody could price: those submissions are
        counted, priced at zero, and reported so the operator knows.
        """
        return len(
            [
                e
                for e in self._day_entries(state, provider)
                if e.get("cost_unknown") and e.get("state") != ENTRY_FAILED
            ]
        )

    def _pricing_refusals_today(self, state: dict[str, Any]) -> int:
        """How many calls the pricing requirement refused today (CARD-T19)."""
        today = self._today()
        return sum(
            1
            for event in state.get("events", [])
            if event.get("type") == "quota_paused"
            and event.get("reason") == REASON_COST_UNKNOWN
            and str(event.get("at", ""))[:10] == today
        )

    def _paid_submissions_today(
        self, state: dict[str, Any], provider: Optional[str] = None
    ) -> int:
        """Submissions that actually cost something.

        A free call (a cache hit, a quote, collecting a task that was already
        paid for) is a reservation, not a paid submission.
        """
        return len(
            [
                e
                for e in self._day_entries(state, provider)
                if e.get("state") in (ENTRY_COMPLETED, ENTRY_UNKNOWN)
                and self._entry_spend(e) > 0
            ]
        )

    def _maybe_warn_usage(self, state: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Warn once a day when the day's spend reaches 80% of the cap.

        The warning is an observation, never a decision: it never changes
        whether a submission is allowed. At 100% the gate pauses (that is
        :meth:`_evaluate`'s job); at 80% the operator is told early, once
        per day, so a swap of key or a wait for tomorrow can be planned.
        """
        limit = state.get("daily_limit_usd")
        if not isinstance(limit, (int, float)) or float(limit) <= 0:
            return None
        spent = self._day_spend(state)
        if spent / float(limit) < WARN_USAGE_PCT:
            return None
        today = self._today()
        for event in state.get("events", []):
            if (
                event.get("type") == "quota_warning"
                and event.get("reason") == REASON_WARN_80PCT
                and str(event.get("at", ""))[:10] == today
            ):
                return None
        event = {
            "type": "quota_warning",
            "reason": REASON_WARN_80PCT,
            "at": self._now(),
            "spent_usd": round(spent, 6),
            "daily_limit_usd": float(limit),
        }
        state.setdefault("events", []).append(event)
        _log.warning(
            "daily spend %.4f USD reached %.0f%% of the daily limit %.4f USD",
            spent,
            spent / float(limit) * 100,
            float(limit),
        )
        return event

    def _quota_account(self, state: dict[str, Any]) -> QuotaAccount:
        """The daily spend window, backed by :class:`lib.batch.QuotaAccount`."""
        limit = state.get("daily_limit_usd")
        quota = QuotaAccount(
            float(limit) if isinstance(limit, (int, float)) else 0.0,
            window_seconds=86400,
            used=0.0,
            window_started_at=self._now(),
            clock=self.clock,
        )
        quota.used = self._day_spend(state)
        return quota

    # -- pause bookkeeping ---------------------------------------------

    def _active_pause(
        self, state: dict[str, Any], provider: Optional[str]
    ) -> Optional[dict[str, Any]]:
        """The pause that applies to ``provider`` (or any pause, if None)."""
        global_pause = state.get("paused")
        provider_pauses = state.get("provider_pauses") or {}
        if provider is None:
            if global_pause:
                return global_pause
            if provider_pauses:
                name = sorted(provider_pauses)[0]
                return {**provider_pauses[name], "provider": name}
            return None
        if global_pause:
            return global_pause
        pause = provider_pauses.get(provider)
        return {**pause, "provider": provider} if pause else None

    def _set_pause(
        self, state: dict[str, Any], pause: dict[str, Any], provider: Optional[str]
    ) -> None:
        if provider:
            state.setdefault("provider_pauses", {})[provider] = pause
        else:
            state["paused"] = pause

    def _pause_decision(
        self, pause: dict[str, Any], provider: Optional[str] = None
    ) -> QuotaDecision:
        return QuotaDecision(
            STATUS_PAUSED,
            pause.get("reason"),
            {
                **pause,
                "message": pause.get("message", "no new submissions"),
                "provider": pause.get("provider", provider),
                "scope": pause.get("scope", "global"),
            },
        )

    # -- decisions ------------------------------------------------------

    def _evaluate(
        self,
        state: dict[str, Any],
        provider: Optional[str],
        *,
        cost_usd: float,
        points: float,
    ) -> tuple[QuotaDecision, bool]:
        """Decide, and report whether the state changed (a pause was set)."""
        paused = self._active_pause(state, provider)
        if paused is not None:
            return self._pause_decision(paused, provider), False

        provider_state = state.get("providers", {}).get(provider) if provider else None

        # A membership account below its point threshold is a hard stop.
        if provider_state:
            balance = provider_state.get("balance")
            threshold = provider_state.get("threshold")
            if (
                isinstance(balance, (int, float))
                and isinstance(threshold, (int, float))
                and float(balance) < float(threshold)
            ):
                pause = {
                    "reason": REASON_POINTS_THRESHOLD,
                    "scope": "provider",
                    "provider": provider,
                    "message": f"{provider} balance {balance} is below the threshold {threshold}",
                    "at": self._now(),
                    "detail": {
                        "balance": float(balance),
                        "threshold": float(threshold),
                        "unit": provider_state.get("unit", "points"),
                    },
                }
                self._set_pause(state, pause, provider)
                state.setdefault("events", []).append(
                    {
                        "type": "quota_paused",
                        "reason": REASON_POINTS_THRESHOLD,
                        "provider": provider,
                        "at": pause["at"],
                    }
                )
                return self._pause_decision(pause, provider), True

        # The daily spend cap — decided by QuotaAccount.try_reserve.
        limit = state.get("daily_limit_usd")
        if isinstance(limit, (int, float)):
            quota = self._quota_account(state)
            try:
                fits = quota.try_reserve(float(cost_usd))
            except BatchError as exc:
                raise QuotaGateError(f"quota window is invalid: {exc}") from exc
            if not fits:
                spent = quota.used
                pause = {
                    "reason": REASON_DAILY_LIMIT,
                    "scope": "global",
                    "provider": None,
                    "message": (
                        f"daily spend {spent:.4f} + {float(cost_usd):.4f} exceeds "
                        f"the daily limit {float(limit):.4f} {state.get('currency', 'USD')}"
                    ),
                    "at": self._now(),
                    "detail": {
                        "spent_usd": round(spent, 6),
                        "requested_usd": round(float(cost_usd), 6),
                        "daily_limit_usd": float(limit),
                        "currency": state.get("currency", "USD"),
                    },
                }
                self._set_pause(state, pause, None)
                state.setdefault("events", []).append(
                    {
                        "type": "quota_paused",
                        "reason": REASON_DAILY_LIMIT,
                        "provider": None,
                        "at": pause["at"],
                    }
                )
                return self._pause_decision(pause, None), True

        # A per-provider spend cap, if one is configured.
        if provider_state:
            provider_limit = provider_state.get("daily_limit_usd")
            if isinstance(provider_limit, (int, float)):
                spent = self._day_spend(state, provider)
                if spent + float(cost_usd) > float(provider_limit) + _EPS:
                    pause = {
                        "reason": REASON_PROVIDER_LIMIT,
                        "scope": "provider",
                        "provider": provider,
                        "message": (
                            f"{provider} spend {spent:.4f} + {float(cost_usd):.4f} exceeds "
                            f"its limit {float(provider_limit):.4f}"
                        ),
                        "at": self._now(),
                        "detail": {
                            "provider": provider,
                            "spent_usd": round(spent, 6),
                            "requested_usd": round(float(cost_usd), 6),
                            "daily_limit_usd": float(provider_limit),
                        },
                    }
                    self._set_pause(state, pause, provider)
                    state.setdefault("events", []).append(
                        {
                            "type": "quota_paused",
                            "reason": REASON_PROVIDER_LIMIT,
                            "provider": provider,
                            "at": pause["at"],
                        }
                    )
                    return self._pause_decision(pause, provider), True

        return (
            QuotaDecision(
                STATUS_OK,
                None,
                {
                    "provider": provider,
                    "requested_usd": round(float(cost_usd), 6),
                    "requested_points": round(float(points), 6),
                    "spent_usd_today": round(self._day_spend(state), 6),
                    "daily_limit_usd": limit,
                },
            ),
            False,
        )

    def check(
        self,
        provider: Optional[str] = None,
        *,
        cost_usd: float = 0.0,
        points: float = 0.0,
    ) -> QuotaDecision:
        """Answer "may a new paid submission happen?" without spending."""
        cost_usd = _amount(cost_usd, "cost_usd")
        points = _amount(points, "points")
        with self._write_lock():
            state = self._load()
            decision, mutated = self._evaluate(
                state, provider, cost_usd=cost_usd, points=points
            )
            if mutated:
                self._save(state)
            return decision

    # -- mutation -------------------------------------------------------

    def _require_pricing(self, state: dict[str, Any]) -> tuple[bool, str]:
        """The effective pricing requirement and where it came from.

        Only the operator's own switch (written by ``om quota limit
        --require-pricing`` / ``--allow-unpriced``) overrides the
        repository config; anything else in the state file leaves the
        decision to ``config.yaml``.
        """
        raw = state.get("require_pricing")
        if isinstance(raw, bool) and state.get("require_pricing_set_by") == "operator":
            return raw, "state"
        budget = budget_config()
        if budget is not None:
            return bool(getattr(budget, "require_pricing", True)), "config"
        return True, "default"

    def reserve(
        self,
        provider: str,
        *,
        tool: Optional[str] = None,
        cost_usd: float = 0.0,
        points: float = 0.0,
        cost_unknown: bool = False,
    ) -> dict[str, Any]:
        """Reserve budget for one paid submission.

        Raises :class:`QuotaPaused` when the gate says no — the caller must
        not reach the provider.
        """
        cost_usd = _amount(cost_usd, "cost_usd")
        points = _amount(points, "points")
        with self._write_lock():
            state = self._load()
            decision, mutated = self._evaluate(
                state, provider, cost_usd=cost_usd, points=points
            )
            if mutated:
                self._save(state)
            if not decision.allowed:
                raise QuotaPaused(decision)
            if cost_unknown:
                require_pricing, _source = self._require_pricing(state)
                exemptions = pricing_exemption_map()
                if require_pricing and (tool or "") not in exemptions:
                    # The operator asked for a cap that only counts priced
                    # calls: an unpriced one cannot be evaluated, so it is
                    # refused before the provider is contacted. The refusal
                    # belongs to this tool, not to its provider, so it does
                    # not pause the whole provider.
                    pause = {
                        "reason": REASON_COST_UNKNOWN,
                        "scope": "call",
                        "provider": provider,
                        "tool": tool,
                        "message": (
                            f"{tool or provider} could not price this call; the daily cap "
                            f"cannot be evaluated without a price"
                        ),
                        "at": self._now(),
                        "detail": {"provider": provider, "tool": tool},
                    }
                    state.setdefault("events", []).append(
                        {
                            "type": "quota_paused",
                            "reason": REASON_COST_UNKNOWN,
                            "provider": provider,
                            "tool": tool,
                            "at": pause["at"],
                        }
                    )
                    self._save(state)
                    raise QuotaPaused(self._pause_decision(pause, provider))
            entry = {
                "id": uuid.uuid4().hex,
                "provider": provider,
                "tool": tool,
                "state": ENTRY_PENDING,
                "reserved_usd": round(cost_usd, 6),
                "actual_usd": None,
                "points": round(points, 6),
                "cost_unknown": bool(cost_unknown),
                "failure_kind": None,
                "at": self._now(),
                "day": self._today(),
            }
            state.setdefault("entries", []).append(entry)
            # The reservation is on the books: warn if it crossed 80% of the
            # daily cap. The warning is written with the entry, in one save.
            self._maybe_warn_usage(state)
            self._save(state)
            return entry

    def settle(
        self,
        entry_id: str,
        *,
        state: str = ENTRY_COMPLETED,
        actual_usd: Optional[float] = None,
        points: Optional[float] = None,
        failure_kind: Optional[str] = None,
    ) -> dict[str, Any]:
        """Close a reservation with what actually happened."""
        if state not in (ENTRY_COMPLETED, ENTRY_UNKNOWN, ENTRY_FAILED, ENTRY_PENDING):
            raise QuotaGateError(f"invalid quota entry state {state!r}")
        if actual_usd is not None:
            actual_usd = _amount(actual_usd, "actual_usd")
        if points is not None:
            points = _amount(points, "points")
        with self._write_lock():
            document = self._load()
            for entry in document.get("entries", []):
                if entry.get("id") != entry_id:
                    continue
                entry["state"] = state
                if actual_usd is not None:
                    entry["actual_usd"] = round(actual_usd, 6)
                if points is not None:
                    entry["points"] = round(points, 6)
                if failure_kind is not None:
                    entry["failure_kind"] = failure_kind
                entry["settled_at"] = self._now()
                # The actual cost may differ from the reserve: the day's usage
                # can cross the warning share here too.
                self._maybe_warn_usage(document)
                self._save(document)
                return entry
        raise QuotaGateError(f"unknown quota entry {entry_id!r}")

    def record(
        self,
        provider: str,
        *,
        tool: Optional[str] = None,
        cost_usd: float = 0.0,
        points: float = 0.0,
        state: str = ENTRY_COMPLETED,
        failure_kind: Optional[str] = None,
    ) -> dict[str, Any]:
        """Record a spend that was not reserved (offline accounting)."""
        if state not in (ENTRY_COMPLETED, ENTRY_UNKNOWN, ENTRY_FAILED):
            raise QuotaGateError(f"invalid quota entry state {state!r}")
        cost_usd = _amount(cost_usd, "cost_usd")
        points = _amount(points, "points")
        with self._write_lock():
            document = self._load()
            entry = {
                "id": uuid.uuid4().hex,
                "provider": provider,
                "tool": tool,
                "state": state,
                "reserved_usd": round(cost_usd, 6),
                "actual_usd": round(cost_usd, 6) if state == ENTRY_COMPLETED else None,
                "points": round(points, 6),
                "cost_unknown": False,
                "failure_kind": failure_kind,
                "at": self._now(),
                "day": self._today(),
            }
            document.setdefault("entries", []).append(entry)
            # Offline accounting is spend too: the day's usage may cross the
            # warning share without a reservation.
            self._maybe_warn_usage(document)
            self._save(document)
            return entry

    def configure(
        self,
        *,
        daily_limit_usd: Any = _UNSET,
        currency: Optional[str] = None,
        require_pricing: Optional[bool] = None,
        source: Optional[str] = None,
    ) -> dict[str, Any]:
        """Set the daily spend cap.

        ``daily_limit_usd=None`` clears the cap; omitting the argument leaves
        it unchanged. ``require_pricing=True`` refuses paid calls that cannot
        be priced, because a cap cannot cover what it cannot measure;
        ``None`` leaves that switch as it is. ``source`` records where the
        setting came from (e.g. the repository budget config).
        """
        with self._write_lock():
            document = self._load()
            if daily_limit_usd is not _UNSET:
                if daily_limit_usd is None:
                    document["daily_limit_usd"] = None
                else:
                    document["daily_limit_usd"] = round(
                        _amount(daily_limit_usd, "daily_limit_usd"), 6
                    )
            if currency:
                document["currency"] = str(currency)
            if require_pricing is not None:
                document["require_pricing"] = bool(require_pricing)
                # Marked as the operator's choice: only an explicit switch
                # overrides the repository config (CARD-T19).
                document["require_pricing_set_by"] = "operator"
            if source:
                document["initialized_from"] = str(source)
            document["day"] = self._today()
            self._save(document)
            return document

    def set_provider(
        self,
        provider: str,
        *,
        balance: Optional[float] = None,
        threshold: Optional[float] = None,
        unit: Optional[str] = None,
        daily_limit_usd: Optional[float] = None,
    ) -> dict[str, Any]:
        """Configure one provider's balance, threshold and optional spend cap."""
        with self._write_lock():
            document = self._load()
            entry = dict(document.setdefault("providers", {}).get(provider) or {})
            if balance is not None:
                entry["balance"] = _number(balance, "balance")
                entry["updated_at"] = self._now()
            if threshold is not None:
                entry["threshold"] = _number(threshold, "threshold")
            if unit is not None:
                entry["unit"] = str(unit)
            if daily_limit_usd is not None:
                entry["daily_limit_usd"] = round(_amount(daily_limit_usd, "daily_limit_usd"), 6)
            entry.setdefault("unit", "points")
            document["providers"][provider] = entry
            document["day"] = self._today()
            self._save(document)
            return entry

    def report_balance(
        self, provider: str, balance: float, *, unit: str = "points"
    ) -> bool:
        """Record a balance the provider reported itself.

        A no-op when no gate is configured: reading a balance must never
        create a state file and switch the gate on.
        """
        if not self.state_path.is_file():
            return False
        balance = _number(balance, "balance")
        with self._write_lock():
            document = self._load()
            entry = dict(document.setdefault("providers", {}).get(provider) or {})
            entry["balance"] = balance
            entry["unit"] = unit
            entry["updated_at"] = self._now()
            document["providers"][provider] = entry
            self._save(document)
        return True

    def pause(
        self, reason: str = REASON_MANUAL, *, provider: Optional[str] = None
    ) -> dict[str, Any]:
        """Pause the gate by hand. Only :meth:`resume` lifts it."""
        with self._write_lock():
            document = self._load()
            paused = {
                "reason": reason,
                "scope": "provider" if provider else "global",
                "provider": provider,
                "message": f"paused by operator: {reason}",
                "at": self._now(),
                "detail": {},
            }
            self._set_pause(document, paused, provider)
            document.setdefault("events", []).append(
                {
                    "type": "quota_paused",
                    "reason": reason,
                    "provider": provider,
                    "at": paused["at"],
                }
            )
            self._save(document)
            return paused

    def resume(self, provider: Optional[str] = None) -> dict[str, Any]:
        """Lift a pause. Explicit by design — nothing resumes on its own.

        ``provider=None`` lifts every pause; naming a provider lifts only
        that provider's pause and never the global one.
        """
        with self._write_lock():
            document = self._load()
            cleared: list[dict[str, Any]] = []
            provider_pauses = document.setdefault("provider_pauses", {})
            if provider is None:
                if document.get("paused"):
                    cleared.append(document["paused"])
                    document["paused"] = None
                for name in list(provider_pauses):
                    cleared.append({**provider_pauses[name], "provider": name})
                    provider_pauses.pop(name, None)
            else:
                pause = provider_pauses.pop(provider, None)
                if pause:
                    cleared.append({**pause, "provider": provider})
            document.setdefault("events", []).append(
                {
                    "type": "quota_resumed",
                    "provider": provider,
                    "cleared": [p.get("reason") for p in cleared],
                    "at": self._now(),
                }
            )
            self._save(document)
            return {
                "resumed": bool(cleared),
                "cleared": cleared,
                "paused": self._active_pause(document, provider),
            }

    # -- queries --------------------------------------------------------

    def provider_status(self, provider: str) -> dict[str, Any]:
        """Balance and consumption for one provider."""
        document = self._load()
        entry = dict(document.get("providers", {}).get(provider) or {})
        consumed, reserved = self._day_points(document, provider)
        balance = entry.get("balance")
        threshold = entry.get("threshold")
        below = (
            isinstance(balance, (int, float))
            and isinstance(threshold, (int, float))
            and float(balance) < float(threshold)
        )
        return {
            "provider": provider,
            "unit": entry.get("unit", "points"),
            "balance": balance,
            "threshold": threshold,
            "below_threshold": below,
            "daily_limit_usd": entry.get("daily_limit_usd"),
            "spent_usd_today": round(self._day_spend(document, provider), 6),
            "consumed_points_today": round(consumed, 6),
            "reserved_points_today": round(reserved, 6),
            "submissions_today": self._paid_submissions_today(document, provider),
            "reservations_today": len(self._day_entries(document, provider)),
            "unpriced_submissions_today": self._unpriced_today(document, provider),
            "paused": self._active_pause(document, provider),
            "updated_at": entry.get("updated_at"),
        }

    def status(self, provider: Optional[str] = None) -> dict[str, Any]:
        """The whole quota picture (optionally narrowed to one provider)."""
        document = self._load()
        limit = document.get("daily_limit_usd")
        spent = self._day_spend(document)
        usage_pct = (
            round(spent / float(limit) * 100, 2)
            if isinstance(limit, (int, float)) and float(limit) > 0
            else None
        )
        providers = {}
        names = set(document.get("providers", {}))
        names.update(
            e.get("provider") for e in self._day_entries(document) if e.get("provider")
        )
        for name in sorted(names):
            providers[name] = self.provider_status(name)
        provider_pauses = document.get("provider_pauses") or {}
        require_pricing, require_pricing_source = self._require_pricing(document)
        return {
            "day": self._today(),
            "currency": document.get("currency", "USD"),
            "daily_limit_usd": limit,
            "spent_usd": round(spent, 6),
            "usage_pct": usage_pct,
            "warning_threshold_pct": int(round(WARN_USAGE_PCT * 100)),
            "remaining_usd": (
                round(float(limit) - spent, 6) if isinstance(limit, (int, float)) else None
            ),
            "unpriced_submissions_today": self._unpriced_today(document),
            "require_pricing": require_pricing,
            "require_pricing_source": require_pricing_source,
            "pricing_exemptions": pricing_exemptions(),
            "pricing_refusals_today": self._pricing_refusals_today(document),
            "paused": self._active_pause(document, provider),
            "any_paused": bool(document.get("paused") or provider_pauses),
            "global_pause": document.get("paused"),
            "provider_pauses": dict(provider_pauses),
            "providers": providers,
            "state_path": str(self.state_path),
        }


__all__ = [
    "CONFIG_PATH_ENV",
    "ENTRY_COMPLETED",
    "ENTRY_FAILED",
    "ENTRY_PENDING",
    "ENTRY_UNKNOWN",
    "GatePolicy",
    "QuotaDecision",
    "QuotaGate",
    "QuotaGateError",
    "QuotaPaused",
    "REASON_DAILY_LIMIT",
    "REASON_COST_UNKNOWN",
    "REASON_MANUAL",
    "REASON_POINTS_THRESHOLD",
    "REASON_PROVIDER_LIMIT",
    "REASON_WARN_80PCT",
    "RESERVED_STATES",
    "STATE_PATH_ENV",
    "STATUS_OK",
    "STATUS_PAUSED",
    "WARN_USAGE_PCT",
    "activate_from_config",
    "budget_config",
    "default_config_path",
    "default_state_path",
    "gate_policy",
    "gate_report",
    "pricing_exemption_map",
    "pricing_exemptions",
    "require_pricing_policy",
]
