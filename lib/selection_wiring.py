"""Selector ↔ selection-lock wiring (CARD-T14).

The lock mechanism in :mod:`lib.selection_lock` is only useful if the
selectors actually read it. This module is the glue: it decides whether a
call may touch the lock at all, resolves the frozen selection for the
project the call belongs to, and records the selection once a generation
succeeded.

Two rules keep the lock from overwriting a human:

* an **explicit route** (``preferred_tool`` / ``preferred_provider`` /
  ``allowed_providers`` / ``model``) skips both the read and the write —
  a manual decision is never frozen over;
* an **unreadable lock** only produces one warning — a broken file must
  never turn a generation into a failure.

One rule keeps a lock from being *dropped*: a category that was renamed
(the TTS freeze moved from the project-level ``voice_selection`` key to
per-voice keys) may carry a **legacy fallback** — a callable that reads
the old key and returns it only when it still fits the call. The fallback
is consulted only when the primary category resolves to nothing, and the
old entry is never written back: the next freeze always lands under the
new key, so an old lock is honoured once and then outgrown.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable, Optional

from lib.selection_lock import (
    SelectionLockError,
    freeze_selection,
    resolve_selection,
)

#: Input keys that mean "the caller pinned the route by hand".
EXPLICIT_ROUTE_KEYS = ("preferred_tool", "preferred_provider", "allowed_providers", "model")

#: Internal input key carrying a frozen tool as a *soft* hint.
#:
#: The lock must never behave like a public route: ``preferred_tool`` hard
#: filters the candidate list, so a frozen tool that cannot serve the current
#: operation (or whose provider is circuit-broken) would pin the run to a
#: dead end. The lock therefore travels under its own key and is honoured
#: only when the frozen tool is actually selectable.
LOCKED_TOOL_KEY = "_locked_tool"

#: Lock category prefix for the per-voice TTS freeze.
VOICE_SELECTION_PREFIX = "voice_selection"


def _text(value: Any) -> Optional[str]:
    """A non-empty string, or None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _voice_field(inputs: Any) -> tuple[str, Optional[str]]:
    """``(namespace, value)`` of the voice this call names."""
    if isinstance(inputs, dict):
        for key, namespace in (("resource_id", "resource"),
                               ("voice_id", "voice_id"), ("voice", "voice")):
            value = _text(inputs.get(key))
            if value is not None:
                return namespace, value
    return "", None


def voice_identity(inputs: Any) -> Optional[str]:
    """The voice this call names — first non-empty of the voice fields.

    Same priority as :func:`voice_lock_category`: a ``resource_id`` names
    the voice before a ``voice_id`` does, and a call without any voice
    field has no identity at all.
    """
    return _voice_field(inputs)[1]


def legacy_voice_lock_matches(inputs: Any, selection: Any) -> bool:
    """Whether a legacy project-level voice lock may serve this call.

    The old lock froze one provider for the whole project (the category
    ``lib.selection_lock.VOICE_SELECTION``); the per-voice freeze replaced
    it. Honouring the old entry unconditionally would put character A's
    provider on character B (or on the default narration), which is
    exactly the regression the per-voice freeze removed. The old entry is
    therefore only honoured when it names *this* voice:

    * the identity of the call (``resource_id`` / ``voice_id`` / ``voice``)
      must equal the ``voice_id`` stored in the old entry (both absent
      counts as equal);
    * the old entry's ``resource_id`` must be present exactly when the
      call has one, and equal to it.

    No data migration is involved: the old entry is read, honoured once,
    and every new freeze is written under the per-voice key.
    """
    if not isinstance(selection, dict):
        return False
    legacy_voice = _text(selection.get("voice_id"))
    if legacy_voice != voice_identity(inputs):
        return False
    legacy_resource = _text(selection.get("resource_id"))
    current_resource = _text(inputs.get("resource_id")) if isinstance(inputs, dict) else None
    if (legacy_resource is None) != (current_resource is None):
        return False
    if legacy_resource is not None and legacy_resource != current_resource:
        return False
    return True


def voice_lock_category(inputs: Any) -> str:
    """The lock category for a TTS call — one freeze per *voice*.

    A project can hold several characters, each with its own voice. A single
    project-level voice freeze freezes the first character's provider and
    injects it into every other character, which silently crosses providers
    (a doubao ``resource_id`` means nothing to elevenlabs). The freeze is per
    voice instead: the same voice reuses its frozen provider, different
    voices freeze independently.

    The category names the *source* of the voice on top of its value:
    ``resource_id`` and ``voice_id`` can carry the same literal for two
    different providers, and one shared bucket would let one provider's
    freeze decide another provider's voice. The source is therefore part of
    the key: ``voice_selection:resource:<value>``,
    ``voice_selection:voice_id:<value>``, ``voice_selection:voice:<value>``
    and ``voice_selection:default`` are four different buckets.
    """
    namespace, value = _voice_field(inputs)
    if namespace:
        return f"{VOICE_SELECTION_PREFIX}:{namespace}:{value}"
    return f"{VOICE_SELECTION_PREFIX}:default"


def has_explicit_route(inputs: Any) -> bool:
    """True when the caller pinned the provider/tool/model itself."""
    if not isinstance(inputs, dict):
        return False
    for key in EXPLICIT_ROUTE_KEYS:
        if key not in inputs:
            continue
        value = inputs[key]
        if value is None:
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            # "auto" is the schema default, not a route.
            if key == "preferred_provider" and text.lower() == "auto":
                continue
            return True
        if isinstance(value, (list, tuple, set, dict)):
            if len(value):
                return True
            continue
        return True
    return False


def project_scope(inputs: Any) -> Optional[tuple[Path, str]]:
    """``(projects_dir, project_id)`` for this call, or None when unknown."""
    from lib.events import infer_project_dir

    project_dir = infer_project_dir(inputs)
    if project_dir is None:
        return None
    return project_dir.parent, project_dir.name


def _warn(message: str) -> None:
    print(f"[selection-lock] {message}", file=sys.stderr)


class SelectionLockWire:
    """The lock view of one selector call.

    ``frozen_selection()`` reads the project's frozen selection (once);
    ``remember()`` writes it back after a successful generation. Both are
    no-ops when the call carries an explicit route or cannot be attributed
    to a project.

    ``legacy_fallback`` covers a renamed category: it is a callable that
    returns the old entry in the shape of :func:`resolve_selection` (or
    ``None``), and it is consulted **only** when the primary category
    resolves to nothing. An explicit route or a call without a project
    directory never reaches it, and the old entry is never written back —
    the next freeze always lands under the primary category, so the old
    lock is honoured once and then outgrown.
    """

    def __init__(
        self,
        inputs: Any,
        category: str,
        legacy_fallback: Optional[Callable[[], Optional[dict[str, Any]]]] = None,
    ):
        self._inputs = inputs
        self._category = category
        self._scope = project_scope(inputs)
        self._frozen: Optional[dict[str, Any]] = None
        self._read = False
        self._legacy_fallback = legacy_fallback
        self._legacy: Optional[dict[str, Any]] = None
        self._legacy_read = False
        self._broken = False
        self.explicit_route = has_explicit_route(inputs)

    @property
    def scoped(self) -> bool:
        """Whether the call belongs to a known project."""
        return self._scope is not None

    def _primary_selection(self) -> Optional[dict[str, Any]]:
        """The frozen selection under the primary category."""
        if self.explicit_route or self._scope is None:
            return None
        if self._read:
            return self._frozen
        self._read = True
        projects_dir, project_id = self._scope
        try:
            self._frozen = resolve_selection(projects_dir, project_id, self._category)
        except SelectionLockError as exc:
            self._broken = True
            _warn(f"lock unreadable ({exc}); continuing without a frozen selection")
            return None
        return self._frozen

    def _legacy_selection(self) -> Optional[dict[str, Any]]:
        """The frozen selection under the renamed category, if it still fits."""
        if self._legacy_read:
            return self._legacy
        self._legacy_read = True
        if self._legacy_fallback is None or self.explicit_route or self._scope is None:
            return None
        if self._broken:
            return None
        try:
            self._legacy = self._legacy_fallback()
        except SelectionLockError as exc:
            self._broken = True
            _warn(f"lock unreadable ({exc}); continuing without a frozen selection")
            return None
        return self._legacy

    def frozen_selection(self) -> Optional[dict[str, Any]]:
        """The frozen selection for this call, or None."""
        primary = self._primary_selection()
        if primary is not None:
            return primary
        return self._legacy_selection()

    def remember(self, selection: dict[str, Any]) -> None:
        """Freeze ``selection`` — first freeze wins, failures only warn.

        A selection that came from the legacy fallback is *not* a freeze of
        the primary category: the freeze is written under the primary
        (new) key so the call transitions to it, and the legacy entry is
        left untouched.
        """
        if self.explicit_route or self._scope is None or self._broken:
            return
        if self._primary_selection() is not None:
            return
        projects_dir, project_id = self._scope
        try:
            freeze_selection(projects_dir, project_id, self._category, dict(selection))
        except (SelectionLockError, OSError) as exc:
            _warn(f"selection not frozen ({exc}); the run continues")


__all__ = [
    "EXPLICIT_ROUTE_KEYS",
    "LOCKED_TOOL_KEY",
    "SelectionLockWire",
    "VOICE_SELECTION_PREFIX",
    "has_explicit_route",
    "legacy_voice_lock_matches",
    "project_scope",
    "voice_identity",
    "voice_lock_category",
]
