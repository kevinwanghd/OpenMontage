"""Cross-project short-drama libraries (v2.9 OPEN-05).

Three YAML files under ``data/shortdrama_library/`` carry what one episode
learned into the next one:

======================  =====================================================
``structures.yaml``     hit-structure library — abstract node shapes and the
                        emotional expectancy they set up
``variables.yaml``      creative-variable library — which node variable was
                        changed, from what, to what, and the knock-on edits
``experiments.yaml``    adaptation-experiment library — what a published
                        episode actually measured, positive or negative
======================  =====================================================

Rules this module keeps:

* **Only structured input.** A breakdown or review that does not pass its
  canonical schema is refused; nothing is written from free text.
* **Idempotent.** Re-recording the same project produces no duplicate entry —
  entries are keyed by id and updated in place, and an update never drops a
  field the new payload does not carry.
* **Nothing is filtered by result.** An experiment that flopped stays.
* **Provenance on every entry**: ``project_id``, ``recorded_at``,
  ``source_path``.
* **Project data is never touched.** Writes go to the library directory only.

Usage::

    python -m lib.shortdrama_library record-breakdown \\
        --project-id my-episode \\
        --breakdown projects/my-episode/artifacts/reference_breakdown.json

    python -m lib.shortdrama_library record-experiment \\
        --project-id my-episode \\
        --review projects/my-episode/artifacts/performance_review.json \\
        --breakdown projects/my-episode/artifacts/reference_breakdown.json

    python -m lib.shortdrama_library query \\
        --structure-name "underdog asks for help" --node refusal

``query`` is read-only and annotates every record with ``has_published_data``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from lib.paths import REPO_ROOT
from schemas.artifacts import validate_artifact

LIBRARY_DIR = REPO_ROOT / "data" / "shortdrama_library"

#: library name -> file name
LIBRARY_FILES: dict[str, str] = {
    "structures": "structures.yaml",
    "variables": "variables.yaml",
    "experiments": "experiments.yaml",
}

LIBRARY_VERSION = "1.0"


class ShortDramaLibraryError(ValueError):
    """Raised when a library write or read cannot be served."""


# ---------------------------------------------------------------------------
# file helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(value: Any) -> str:
    """Stable, collision-resistant id fragment for any Unicode name.

    Two properties matter for the library ids:

    * **same value -> same id**, so re-recording the same breakdown updates the
      existing entry instead of appending a duplicate;
    * **different values -> different ids**, so two entries can never overwrite
      each other.

    The readable part keeps Unicode letters and digits (a Chinese structure,
    node or variable name stays recognisable in the YAML) and collapses
    everything else to ``-``. That normalisation is lossy on its own — ``"a/b"``
    and ``"a b"`` collapse to the same text, and an all-non-ASCII name used to
    collapse to the single token ``unnamed`` — so a short digest of the exact
    original value (type included, so ``None`` and ``""`` stay apart) is
    appended as the safety net.
    """
    raw = "" if value is None else str(value)
    readable = re.sub(r"[^\w]+", "-", raw.strip().lower()).strip("-")
    digest = hashlib.sha256(
        f"{type(value).__name__}:{raw}".encode("utf-8")
    ).hexdigest()[:12]
    return f"{readable or 'unnamed'}-{digest}"


def library_path(name: str, library_dir: Optional[Path | str] = None) -> Path:
    if name not in LIBRARY_FILES:
        raise ShortDramaLibraryError(
            f"unknown library {name!r}; expected one of {sorted(LIBRARY_FILES)}"
        )
    base = Path(library_dir) if library_dir else LIBRARY_DIR
    return base / LIBRARY_FILES[name]


def load_library(name: str, library_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """Read one library file. A missing file reads as an empty library."""
    path = library_path(name, library_dir)
    if not path.is_file():
        return {"version": LIBRARY_VERSION, "entries": []}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ShortDramaLibraryError(f"cannot read library {path}: {exc}") from exc
    if data is None:
        return {"version": LIBRARY_VERSION, "entries": []}
    if not isinstance(data, dict):
        raise ShortDramaLibraryError(
            f"library {path} must hold a mapping with version + entries"
        )
    entries = data.get("entries")
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ShortDramaLibraryError(f"library {path}: entries must be a list")
    return {"version": str(data.get("version") or LIBRARY_VERSION), "entries": entries}


def _save_library(
    name: str, data: Mapping[str, Any], library_dir: Optional[Path | str] = None
) -> Path:
    path = library_path(name, library_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": str(data.get("version") or LIBRARY_VERSION),
               "entries": list(data.get("entries") or [])}
    path.write_text(
        yaml.safe_dump(
            payload, sort_keys=False, allow_unicode=True, default_flow_style=False
        ),
        encoding="utf-8",
    )
    return path


def _merge(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Update ``old`` with ``new`` without dropping fields ``new`` omits.

    Mappings merge key by key; lists and scalars are replaced by the new value.
    """
    merged: dict[str, Any] = dict(old)
    for key, value in new.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _drop_none(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Drop top-level keys the payload does not actually carry.

    An update must never erase a field the new payload simply has nothing to
    say about, so an absent value is expressed by omitting the key rather than
    by writing ``null`` over the recorded one.
    """
    return {key: value for key, value in entry.items() if value is not None}


def _upsert(
    entries: list[dict[str, Any]], entry: dict[str, Any]
) -> tuple[list[dict[str, Any]], bool]:
    """Insert or update ``entry`` by id. Returns (entries, created?)."""
    entry_id = entry["id"]
    for index, existing in enumerate(entries):
        if isinstance(existing, dict) and existing.get("id") == entry_id:
            entries[index] = _merge(existing, entry)
            return entries, False
    entries.append(entry)
    return entries, True


def _validate(artifact: str, payload: Any, label: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ShortDramaLibraryError(f"{label} must be a JSON object")
    try:
        validate_artifact(artifact, payload)
    except Exception as exc:
        raise ShortDramaLibraryError(
            f"{label} does not match the {artifact} schema: {exc}"
        ) from exc
    return payload


def _provenance(
    project_id: str, recorded_at: str, source_path: str, **extra: Any
) -> dict[str, Any]:
    provenance = {
        "project_id": project_id,
        "recorded_at": recorded_at,
        "source_path": source_path,
    }
    provenance.update({key: value for key, value in extra.items() if value})
    return provenance


# ---------------------------------------------------------------------------
# writers
# ---------------------------------------------------------------------------


def record_breakdown(
    breakdown: Mapping[str, Any],
    *,
    project_id: str,
    source_path: str,
    library_dir: Optional[Path | str] = None,
    recorded_at: Optional[str] = None,
) -> dict[str, Any]:
    """Record one ``reference_breakdown`` into structures + variables.

    Idempotent: the structure entry is keyed by ``<project_id>:<structure>``
    and each variable entry by ``<project_id>:<node>:<variable>``, so recording
    the same breakdown twice updates the existing entries instead of appending
    duplicates.
    """
    if not project_id:
        raise ShortDramaLibraryError("project_id is required for provenance")
    breakdown = _validate("reference_breakdown", breakdown, "breakdown")
    recorded_at = recorded_at or _now()

    structure_name = str(breakdown["structure_name"])
    nodes = [node for node in breakdown.get("nodes") or [] if isinstance(node, dict)]
    node_labels = {str(node.get("id")): str(node.get("label") or "") for node in nodes}

    source = breakdown.get("source") or {}
    structure_entry = {
        "id": f"{project_id}:{_slug(structure_name)}",
        "structure_name": structure_name,
        "nodes": [
            {
                "id": str(node.get("id")),
                "label": str(node.get("label") or ""),
                "audience_state": str(node.get("audience_state") or ""),
            }
            for node in nodes
        ],
        "emotional_expectancy": str(breakdown["emotional_expectancy"]),
        "source": {
            "title": source.get("title"),
            "url": source.get("url"),
            "platform": source.get("platform"),
        },
        "provenance": _provenance(project_id, recorded_at, source_path),
    }

    structures = load_library("structures", library_dir)
    structures["entries"], structure_created = _upsert(
        list(structures["entries"]), _drop_none(structure_entry)
    )
    _save_library("structures", structures, library_dir)

    variable_results: list[dict[str, Any]] = []
    variables = load_library("variables", library_dir)
    variable_entries = list(variables["entries"])
    for change in breakdown.get("changes") or []:
        if not isinstance(change, dict):
            continue
        node_id = str(change.get("node"))
        variable = str(change.get("variable"))
        entry = {
            "id": f"{project_id}:{_slug(node_id)}:{_slug(variable)}",
            "structure_name": structure_name,
            "node": node_id,
            "node_label": node_labels.get(node_id, ""),
            "variable": variable,
            "from": change.get("from"),
            "to": change.get("to"),
            "knock_on": list(change.get("knock_on") or []),
            "provenance": _provenance(project_id, recorded_at, source_path),
        }
        variable_entries, created = _upsert(variable_entries, _drop_none(entry))
        variable_results.append({"id": entry["id"], "created": created})
    variables["entries"] = variable_entries
    _save_library("variables", variables, library_dir)

    return {
        "structure": {"id": structure_entry["id"], "created": structure_created},
        "variables": variable_results,
    }


def record_experiment(
    review: Mapping[str, Any],
    *,
    project_id: Optional[str] = None,
    source_path: str,
    breakdown: Optional[Mapping[str, Any]] = None,
    breakdown_path: Optional[str] = None,
    library_dir: Optional[Path | str] = None,
    recorded_at: Optional[str] = None,
) -> dict[str, Any]:
    """Record (or update) one ``performance_review`` in the experiment library.

    Keyed by ``<project_id>:<episode_id>``. Re-recording the same episode
    updates that entry in place and keeps any field the new payload does not
    carry; entries are never removed, so a negative result stays on the record
    next to a positive one.
    """
    review = _validate("performance_review", review, "review")
    project_id = project_id or str(review.get("project_id") or "")
    if not project_id:
        raise ShortDramaLibraryError("project_id is required for provenance")
    recorded_at = recorded_at or _now()

    if breakdown is not None:
        breakdown = _validate("reference_breakdown", breakdown, "breakdown")

    entry: dict[str, Any] = {
        "id": f"{project_id}:{_slug(review.get('episode_id'))}",
        "project_id": project_id,
        "episode_id": review.get("episode_id"),
        "platform": review.get("platform"),
        "published_at": review.get("published_at"),
        "captured_at": review.get("captured_at"),
        "breakdown_ref": breakdown_path or review.get("linked_breakdown"),
        "metrics": review.get("metrics"),
        "derived": review.get("derived"),
        "judgment": review.get("judgment"),
        "provenance": _provenance(
            project_id,
            recorded_at,
            source_path,
            breakdown_source_path=breakdown_path,
        ),
    }
    if breakdown is not None:
        entry["structure_name"] = breakdown.get("structure_name")
        entry["emotional_expectancy"] = breakdown.get("emotional_expectancy")
        entry["changes"] = [
            {
                "node": change.get("node"),
                "variable": change.get("variable"),
                "from": change.get("from"),
                "to": change.get("to"),
            }
            for change in breakdown.get("changes") or []
            if isinstance(change, dict)
        ]

    experiments = load_library("experiments", library_dir)
    experiments["entries"], created = _upsert(
        list(experiments["entries"]), _drop_none(entry)
    )
    _save_library("experiments", experiments, library_dir)
    return {"experiment": {"id": entry["id"], "created": created}}


# ---------------------------------------------------------------------------
# reader
# ---------------------------------------------------------------------------


def _matches(value: Any, needle: Optional[str]) -> bool:
    if not needle:
        return True
    return str(needle).strip().casefold() in str(value or "").casefold()


def _structure_matches(entry: Mapping[str, Any], needle: Optional[str]) -> bool:
    if not needle:
        return True
    if _matches(entry.get("structure_name"), needle):
        return True
    for node in entry.get("nodes") or []:
        if isinstance(node, dict) and (
            _matches(node.get("id"), needle) or _matches(node.get("label"), needle)
        ):
            return True
    return False


def _variable_matches(entry: Mapping[str, Any], needle: Optional[str]) -> bool:
    if not needle:
        return True
    return _matches(entry.get("variable"), needle)


def _node_matches(entry: Mapping[str, Any], needle: Optional[str]) -> bool:
    if not needle:
        return True
    return _matches(entry.get("node"), needle) or _matches(
        entry.get("node_label"), needle
    )


def _experiment_matches(entry: Mapping[str, Any], needle: Optional[str]) -> bool:
    if not needle:
        return True
    for change in entry.get("changes") or []:
        if isinstance(change, dict) and _matches(change.get("variable"), needle):
            return True
    return False


def _experiment_node_matches(entry: Mapping[str, Any], needle: Optional[str]) -> bool:
    if not needle:
        return True
    for change in entry.get("changes") or []:
        if isinstance(change, dict) and _matches(change.get("node"), needle):
            return True
    return False


def query_library(
    *,
    structure_name: Optional[str] = None,
    node: Optional[str] = None,
    variable: Optional[str] = None,
    library_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Read-only query across the three libraries.

    Every returned record carries ``has_published_data``: ``true`` when a
    published episode's review backs it, ``false`` when it is a structure or
    variable that has only been written down. Records are also returned split
    into ``with_published_data`` and ``unverified`` so the two never get mixed
    in a brief.
    """
    structures = load_library("structures", library_dir)["entries"]
    variables = load_library("variables", library_dir)["entries"]
    experiments = load_library("experiments", library_dir)["entries"]

    published_projects = {
        str(entry.get("project_id") or (entry.get("provenance") or {}).get("project_id"))
        for entry in experiments
        if isinstance(entry, dict)
    }

    records: list[dict[str, Any]] = []

    for entry in structures:
        if not isinstance(entry, dict):
            continue
        if variable:
            continue  # a structure carries no variable; ask the variables library
        if not _structure_matches(entry, structure_name):
            continue
        if not _structure_matches(entry, node):
            continue
        project = str((entry.get("provenance") or {}).get("project_id") or "")
        records.append(
            {
                "library": "structures",
                "id": entry.get("id"),
                "has_published_data": project in published_projects,
                "entry": entry,
            }
        )

    for entry in variables:
        if not isinstance(entry, dict):
            continue
        if not _matches(entry.get("structure_name"), structure_name):
            continue
        if not _node_matches(entry, node):
            continue
        if not _variable_matches(entry, variable):
            continue
        project = str((entry.get("provenance") or {}).get("project_id") or "")
        records.append(
            {
                "library": "variables",
                "id": entry.get("id"),
                "has_published_data": project in published_projects,
                "entry": entry,
            }
        )

    for entry in experiments:
        if not isinstance(entry, dict):
            continue
        if not _matches(entry.get("structure_name"), structure_name):
            continue
        if not _experiment_node_matches(entry, node):
            continue
        if not _experiment_matches(entry, variable):
            continue
        records.append(
            {
                "library": "experiments",
                "id": entry.get("id"),
                "has_published_data": True,
                "entry": entry,
            }
        )

    with_data = [record for record in records if record["has_published_data"]]
    unverified = [record for record in records if not record["has_published_data"]]
    return {
        "records": records,
        "with_published_data": with_data,
        "unverified": unverified,
        "counts": {
            "records": len(records),
            "with_published_data": len(with_data),
            "unverified": len(unverified),
        },
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _read_json(path: str, label: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ShortDramaLibraryError(f"cannot read {label} {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ShortDramaLibraryError(f"{label} {path} must hold a JSON object")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lib.shortdrama_library",
        description=(
            "Read/write the cross-project short-drama libraries "
            "(structures / variables / experiments). Local only."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    breakdown = sub.add_parser(
        "record-breakdown", help="record a reference_breakdown (idempotent)"
    )
    breakdown.add_argument("--project-id", required=True)
    breakdown.add_argument("--breakdown", required=True, help="path to the JSON card")
    breakdown.add_argument(
        "--source-path", help="provenance path (defaults to --breakdown)"
    )
    breakdown.add_argument("--library-dir", help="override data/shortdrama_library")
    breakdown.add_argument("--recorded-at", help="ISO timestamp override")

    experiment = sub.add_parser(
        "record-experiment", help="record or update a performance_review"
    )
    experiment.add_argument("--project-id", help="defaults to review.project_id")
    experiment.add_argument("--review", required=True, help="path to the JSON review")
    experiment.add_argument("--breakdown", help="path to the matching breakdown card")
    experiment.add_argument(
        "--source-path", help="provenance path (defaults to --review)"
    )
    experiment.add_argument("--library-dir", help="override data/shortdrama_library")
    experiment.add_argument("--recorded-at", help="ISO timestamp override")

    query = sub.add_parser("query", help="read-only query across the three libraries")
    query.add_argument("--structure-name")
    query.add_argument("--node")
    query.add_argument("--variable")
    query.add_argument("--library-dir", help="override data/shortdrama_library")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "record-breakdown":
            result = record_breakdown(
                _read_json(args.breakdown, "breakdown"),
                project_id=args.project_id,
                source_path=args.source_path or args.breakdown,
                library_dir=args.library_dir,
                recorded_at=args.recorded_at,
            )
        elif args.command == "record-experiment":
            breakdown = (
                _read_json(args.breakdown, "breakdown") if args.breakdown else None
            )
            result = record_experiment(
                _read_json(args.review, "review"),
                project_id=args.project_id,
                source_path=args.source_path or args.review,
                breakdown=breakdown,
                breakdown_path=args.breakdown,
                library_dir=args.library_dir,
                recorded_at=args.recorded_at,
            )
        else:
            result = query_library(
                structure_name=args.structure_name,
                node=args.node,
                variable=args.variable,
                library_dir=args.library_dir,
            )
    except ShortDramaLibraryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
