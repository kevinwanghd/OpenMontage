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
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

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
    if isinstance(inputs, dict):
        for key, namespace in (("resource_id", "resource"), ("voice_id", "voice_id"),
                               ("voice", "voice")):
            value = inputs.get(key)
            if isinstance(value, str) and value.strip():
                return f"{VOICE_SELECTION_PREFIX}:{namespace}:{value.strip()}"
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
    """

    def __init__(self, inputs: Any, category: str):
        self._inputs = inputs
        self._category = category
        self._scope = project_scope(inputs)
        self._frozen: Optional[dict[str, Any]] = None
        self._read = False
        self._broken = False
        self.explicit_route = has_explicit_route(inputs)

    @property
    def scoped(self) -> bool:
        """Whether the call belongs to a known project."""
        return self._scope is not None

    def frozen_selection(self) -> Optional[dict[str, Any]]:
        """The frozen selection for this call, or None."""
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

    def remember(self, selection: dict[str, Any]) -> None:
        """Freeze ``selection`` — first freeze wins, failures only warn."""
        if self.explicit_route or self._scope is None or self._broken:
            return
        if self.frozen_selection() is not None:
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
    "project_scope",
    "voice_lock_category",
]
