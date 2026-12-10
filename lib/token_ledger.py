"""Token ledger — per-call LLM / inference token usage, queryable by project.

Money is not the only cost of a model call: tokens are. This ledger records
the token usage a provider *reported* for one inference call, so a run can be
queried by project, provider, model or stage.

Rules that matter more than the schema:

- **Never fabricate usage.** If the provider reported nothing, the row says
  ``usage_reported=False`` and the token counts stay ``None``. A zero would
  be indistinguishable from "this call was free".
- **Never raise into the production path.** The ledger is observability; a
  failed write must not fail the call that produced the tokens.
- **Append only.** Rows are added, never rewritten, so a run's token history
  stays auditable.

Storage: one ``tokens.jsonl`` per project workspace (``projects/<project>/``),
plus ``projects/tokens_unscoped.jsonl`` for calls that could not be attributed
to an existing project directory.
"""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from lib.paths import PROJECTS_DIR

TOKEN_LEDGER_FILENAME = "tokens.jsonl"
UNSCOPED_LEDGER_FILENAME = "tokens_unscoped.jsonl"

_write_lock = threading.Lock()

#: Provider usage keys seen in the wild (OpenAI-compatible vs. vendor-native).
_INPUT_KEYS = ("prompt_tokens", "input_tokens", "promptTokens")
_OUTPUT_KEYS = ("completion_tokens", "output_tokens", "completionTokens")
_TOTAL_KEYS = ("total_tokens", "totalTokens")


@dataclass(frozen=True)
class TokenUsage:
    """One recorded inference call."""

    provider: str
    model: str
    project: str
    stage: str
    tool: str
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    total_tokens: Optional[int]
    usage_reported: bool
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _coerce_int(value: Any) -> Optional[int]:
    """Read a token count, or None when the value is not a usable count."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 else None
    if isinstance(value, str):
        try:
            parsed = int(float(value))
        except ValueError:
            return None
        return parsed if parsed >= 0 else None
    return None


def _first_present(payload: dict[str, Any], keys: tuple[str, ...]) -> Optional[int]:
    for key in keys:
        if key in payload:
            value = _coerce_int(payload.get(key))
            if value is not None:
                return value
    return None


def parse_usage(usage: Any) -> tuple[Optional[int], Optional[int], Optional[int], bool]:
    """Normalise a provider usage payload.

    Returns ``(input, output, total, usage_reported)``. A payload that carries
    no usable count yields ``(None, None, None, False)`` — never zeros.
    """
    if not isinstance(usage, dict) or not usage:
        return None, None, None, False
    input_tokens = _first_present(usage, _INPUT_KEYS)
    output_tokens = _first_present(usage, _OUTPUT_KEYS)
    total_tokens = _first_present(usage, _TOTAL_KEYS)
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    reported = (
        input_tokens is not None or output_tokens is not None or total_tokens is not None
    )
    return input_tokens, output_tokens, total_tokens, reported


def _ledger_path(project: str, projects_dir: Path) -> Path:
    """Where the row belongs: the project's own file, or the unscoped one."""
    if project:
        candidate = projects_dir / project
        if candidate.is_dir():
            return candidate / TOKEN_LEDGER_FILENAME
    return projects_dir / UNSCOPED_LEDGER_FILENAME


def _resolve_project(project: Any, projects_dir: Path) -> tuple[str, Optional[Path]]:
    """Resolve the project label and the directory to write into.

    ``project`` may be a project name (``"demo"``), a project directory
    (``Path("projects/demo")``) or None. A directory is used as-is when it
    exists, so a caller that already knows the workspace never depends on the
    ledger's own projects root.
    """
    if isinstance(project, Path):
        label = project.name
        if project.is_dir():
            return label, project
        return label, None
    label = str(project or "")
    if not label:
        return "", None
    candidate = projects_dir / label
    return label, (candidate if candidate.is_dir() else None)


def record_token_usage(
    *,
    provider: str,
    model: str,
    usage: Any,
    project: Optional[str | Path] = None,
    stage: str = "",
    tool: str = "",
    projects_dir: Optional[Path] = None,
) -> Optional[TokenUsage]:
    """Record one inference call's token usage. Never raises.

    ``project`` may be a project name or the project directory. Returns the
    recorded row, or None when the row could not be written.
    """
    try:
        root = Path(projects_dir) if projects_dir is not None else Path(PROJECTS_DIR)
        input_tokens, output_tokens, total_tokens, reported = parse_usage(usage)
        label, project_dir = _resolve_project(project, root)
        row = TokenUsage(
            provider=str(provider or "unknown"),
            model=str(model or "unknown"),
            project=label,
            stage=str(stage or "unknown"),
            tool=str(tool or ""),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            usage_reported=reported,
            recorded_at=datetime.now(timezone.utc).isoformat(),
        )
        if project_dir is not None:
            path = project_dir / TOKEN_LEDGER_FILENAME
            is_unscoped = False
        else:
            path = _ledger_path(label, root)
            is_unscoped = True
        line = json.dumps(row.to_dict(), ensure_ascii=False)
        with _write_lock:
            if is_unscoped:
                # The projects root may not exist yet; the unscoped ledger is
                # not a project and must not pretend to be one.
                path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return row
    except Exception:
        # Observability must never break the call it observes.
        return None


def _iter_ledger_files(projects_dir: Path) -> list[Path]:
    files: list[Path] = []
    unscoped = projects_dir / UNSCOPED_LEDGER_FILENAME
    if unscoped.is_file():
        files.append(unscoped)
    if projects_dir.is_dir():
        for child in sorted(projects_dir.iterdir()):
            candidate = child / TOKEN_LEDGER_FILENAME
            if candidate.is_file():
                files.append(candidate)
    return files


def read_token_usage(
    *,
    project: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    stage: Optional[str] = None,
    tool: Optional[str] = None,
    projects_dir: Optional[Path] = None,
) -> list[TokenUsage]:
    """Read the ledger rows matching the given filters (oldest first)."""
    root = Path(projects_dir) if projects_dir is not None else Path(PROJECTS_DIR)
    rows: list[TokenUsage] = []
    for path in _iter_ledger_files(root):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(payload, dict):
                        continue
                    row = TokenUsage(
                        provider=str(payload.get("provider") or "unknown"),
                        model=str(payload.get("model") or "unknown"),
                        project=str(payload.get("project") or ""),
                        stage=str(payload.get("stage") or "unknown"),
                        tool=str(payload.get("tool") or ""),
                        input_tokens=_coerce_int(payload.get("input_tokens")),
                        output_tokens=_coerce_int(payload.get("output_tokens")),
                        total_tokens=_coerce_int(payload.get("total_tokens")),
                        usage_reported=bool(payload.get("usage_reported")),
                        recorded_at=str(payload.get("recorded_at") or ""),
                    )
                    if project is not None and row.project != project:
                        continue
                    if provider is not None and row.provider != provider:
                        continue
                    if model is not None and row.model != model:
                        continue
                    if stage is not None and row.stage != stage:
                        continue
                    if tool is not None and row.tool != tool:
                        continue
                    rows.append(row)
        except OSError:
            continue
    rows.sort(key=lambda row: row.recorded_at)
    return rows


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "calls_without_usage": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def _add(bucket: dict[str, Any], row: TokenUsage) -> None:
    bucket["calls"] += 1
    if not row.usage_reported:
        bucket["calls_without_usage"] += 1
        return
    bucket["input_tokens"] += row.input_tokens or 0
    bucket["output_tokens"] += row.output_tokens or 0
    bucket["total_tokens"] += row.total_tokens or 0


def aggregate_token_usage(
    *,
    project: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    stage: Optional[str] = None,
    tool: Optional[str] = None,
    projects_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Aggregate the ledger into totals plus per-dimension breakdowns.

    Rows whose provider reported no usage count as calls but contribute no
    tokens — the totals never include a fabricated zero.
    """
    rows = read_token_usage(
        project=project,
        provider=provider,
        model=model,
        stage=stage,
        tool=tool,
        projects_dir=projects_dir,
    )
    totals = _empty_bucket()
    by_provider: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_stage: dict[str, dict[str, Any]] = {}
    by_project: dict[str, dict[str, Any]] = {}

    for row in rows:
        _add(totals, row)
        for table, key in (
            (by_provider, row.provider),
            (by_model, row.model),
            (by_stage, row.stage),
            (by_project, row.project or "unscoped"),
        ):
            bucket = table.setdefault(key, _empty_bucket())
            _add(bucket, row)

    return {
        "calls": totals["calls"],
        "calls_without_usage": totals["calls_without_usage"],
        "input_tokens": totals["input_tokens"],
        "output_tokens": totals["output_tokens"],
        "total_tokens": totals["total_tokens"],
        "by_provider": dict(sorted(by_provider.items())),
        "by_model": dict(sorted(by_model.items())),
        "by_stage": dict(sorted(by_stage.items())),
        "by_project": dict(sorted(by_project.items())),
    }
