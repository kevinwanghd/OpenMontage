"""Brief sources — where a queued brief comes from (CARD-T15c, PRD S5).

The queue's only real source today is the 选题库: briefs a human typed in. This
module makes that provenance a first-class field instead of a free-text note,
and reserves the seam for a future hot-topic feed.

Rules that are code, not intent:

* **No source here may reach the network.** ``ManualSource`` reads a local
  JSONL file; ``HotTopicSource`` is an *interface* whose base implementation
  refuses to run. Wiring a paid trend API is a separate card, and it has to
  subclass :class:`HotTopicSource` and register itself — nothing in this
  module imports an HTTP client, so a silent bill is not reachable by accident.
* A candidate is inert data. Deciding whether it enters the queue — dedup, the
  30-day published window, the P0 cap — belongs to :mod:`lib.brief_queue`,
  which is the single writer of queue state.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

#: Provenance kinds. ``manual`` is the only one the queue accepts by default.
SOURCE_MANUAL = "manual"
SOURCE_HOT_TOPIC = "hot_topic"
SOURCE_IMPORT = "import"

SOURCE_KINDS: tuple[str, ...] = (SOURCE_MANUAL, SOURCE_HOT_TOPIC, SOURCE_IMPORT)

#: JSONL keys a reader may use for one candidate, newest spelling first.
_ALIASES = {
    "title": ("title", "name", "hook"),
    "topic": ("topic", "theme", "subject"),
    "summary": ("summary", "description", "notes", "brief"),
    "priority": ("priority", "p"),
    "tags": ("tags", "keywords"),
    "ref": ("ref", "source_ref", "url", "link"),
}


class SourceError(ValueError):
    """A source was asked for candidates and could not answer cleanly."""


class SourceNotConfigured(SourceError):
    """The source exists as an interface only — no feed is wired up."""


@dataclass(frozen=True)
class BriefCandidate:
    """One proposed brief, before the queue decides whether it may enter."""

    title: str
    topic: str = ""
    summary: str = ""
    priority: str = "P2"
    tags: tuple[str, ...] = ()
    source_kind: str = SOURCE_MANUAL
    source_ref: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_source_dict(self) -> dict[str, Any]:
        return {
            "kind": self.source_kind,
            "ref": self.source_ref,
            "tags": list(self.tags),
        }


_KNOWN_KEYS = {
    "title", "name", "hook",
    "topic", "theme", "subject",
    "summary", "description", "notes", "brief",
    "priority", "p",
    "tags", "keywords",
    "ref", "source_ref", "url", "link",
    "source_kind",
}


def _first(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, ""):
            return mapping[key]
    return None


def candidate_from_mapping(raw: Mapping[str, Any], *, default_kind: str = SOURCE_MANUAL) -> BriefCandidate:
    """Normalize one loose dict into a candidate.

    Tolerates the shapes a human actually produces (``hook`` for a title,
    ``keywords`` for tags, a comma-separated tag string) while rejecting the
    one thing no source may omit: a title.
    """
    if not isinstance(raw, Mapping):
        raise SourceError(f"candidate must be a mapping, got {type(raw).__name__}")
    title = str(_first(raw, _ALIASES["title"]) or "").strip()
    if not title:
        raise SourceError("candidate is missing a title")
    tags_value = _first(raw, _ALIASES["tags"]) or ()
    if isinstance(tags_value, str):
        tags = tuple(tag.strip() for tag in tags_value.split(",") if tag.strip())
    else:
        tags = tuple(str(tag).strip() for tag in tags_value if str(tag).strip())
    return BriefCandidate(
        title=title,
        topic=str(_first(raw, _ALIASES["topic"]) or "").strip(),
        summary=str(_first(raw, _ALIASES["summary"]) or "").strip(),
        priority=str(_first(raw, _ALIASES["priority"]) or "P2").strip().upper(),
        tags=tags,
        source_kind=str(raw.get("source_kind") or default_kind),
        source_ref=str(_first(raw, _ALIASES["ref"]) or "").strip(),
        extra={k: v for k, v in raw.items() if k not in _KNOWN_KEYS},
    )


class BriefSource:
    """Source interface: hand me candidates, I do not touch the queue."""

    #: Registry key, also what ``source_kind`` records for items from this feed.
    kind: str = SOURCE_MANUAL
    #: Human-readable name for logs and future diagnostics.
    name: str = "manual"

    def collect(self, *, limit: Optional[int] = None) -> list[BriefCandidate]:
        raise NotImplementedError

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} name={self.name!r} kind={self.kind!r}>"


class ManualSource(BriefSource):
    """The 选题库 as it exists today: a local file a human maintains.

    Accepts a JSONL file (one candidate object per line) or a JSON document with
    a ``candidates`` / ``briefs`` / ``items`` list. Blank lines and ``#``
    comments are skipped so the library file stays editable by hand.
    """

    kind = SOURCE_MANUAL
    name = "manual"

    def __init__(self, path: Path | str, *, list_key: Optional[str] = None) -> None:
        self.path = Path(path)
        self.list_key = list_key

    def collect(self, *, limit: Optional[int] = None) -> list[BriefCandidate]:
        if not self.path.is_file():
            raise SourceError(f"brief source file not found: {self.path}")
        text = self.path.read_text(encoding="utf-8")
        raw_items = _parse_library(text, list_key=self.list_key, path=self.path)
        out: list[BriefCandidate] = []
        for index, raw in enumerate(raw_items, start=1):
            try:
                out.append(candidate_from_mapping(raw))
            except SourceError as exc:
                raise SourceError(f"{self.path}:{index}: {exc}") from exc
            if limit is not None and len(out) >= limit:
                break
        return out


def _parse_library(text: str, *, list_key: Optional[str], path: Path) -> list[Mapping[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("{") and list_key is None and _looks_like_document(stripped):
        # A JSON document wrapper, not JSONL: {"candidates": [...]}
        document = json.loads(stripped)
        key = next(
            (k for k in ("candidates", "briefs", "items") if isinstance(document.get(k), list)),
            None,
        )
        if key is None:
            raise SourceError(f"{path}: JSON document needs a 'candidates' list")
        values = document[key]
        return [v for v in values if isinstance(v, Mapping)]
    if stripped.startswith("["):
        values = json.loads(stripped)
        return [v for v in values if isinstance(v, Mapping)]
    items: list[Mapping[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        row = line.strip()
        if not row or row.startswith("#"):
            continue
        try:
            parsed = json.loads(row)
        except json.JSONDecodeError as exc:
            raise SourceError(f"{path}:{line_no}: invalid JSON line ({exc.msg})") from exc
        if not isinstance(parsed, Mapping):
            raise SourceError(f"{path}:{line_no}: expected an object, got {type(parsed).__name__}")
        items.append(parsed)
    return items


def _looks_like_document(stripped: str) -> bool:
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict)


class HotTopicSource(BriefSource):
    """Reserved seam for a trend/hot-topic feed. **Not wired to any vendor.**

    Subclass it, implement :meth:`collect`, and return
    :class:`BriefCandidate` objects with ``source_kind = "hot_topic"``. The base
    class raises :class:`SourceNotConfigured` rather than returning an empty
    list, so a caller that assumes a feed exists hears about it immediately
    instead of silently producing an empty queue.
    """

    kind = SOURCE_HOT_TOPIC
    name = "hot_topic"

    def collect(self, *, limit: Optional[int] = None) -> list[BriefCandidate]:
        raise SourceNotConfigured(
            "no hot-topic feed is configured; briefs come from the 选题库 "
            "(manual录入) until a HotTopicSource subclass is registered — "
            "attaching a paid trend API is a separate decision, not a default"
        )


class StaticSource(BriefSource):
    """Candidates held in memory — what tests and an agent session feed in."""

    def __init__(self, candidates: Iterable[Mapping[str, Any] | BriefCandidate], *, kind: str = SOURCE_MANUAL) -> None:
        self.kind = kind
        self.name = f"static:{kind}"
        self._candidates = [
            item if isinstance(item, BriefCandidate) else candidate_from_mapping(item, default_kind=kind)
            for item in candidates
        ]

    def collect(self, *, limit: Optional[int] = None) -> list[BriefCandidate]:
        return list(self._candidates if limit is None else self._candidates[:limit])


#: Explicit registry. Nothing auto-discovers, so no third-party module can
#: make the queue pull from a source nobody approved.
_REGISTRY: dict[str, BriefSource] = {}


def register_source(source: BriefSource) -> None:
    _REGISTRY[source.kind] = source


def unregister_source(kind: str) -> None:
    _REGISTRY.pop(kind, None)


def get_source(kind: str) -> BriefSource:
    if kind not in _REGISTRY:
        raise SourceNotConfigured(
            f"no source registered for kind {kind!r}; configured: {', '.join(sorted(_REGISTRY)) or 'manual (default)'}"
        )
    return _REGISTRY[kind]


def configured_kinds() -> list[str]:
    """Which feeds this process may pull from. Empty is the shipped default."""
    return sorted(_REGISTRY)
