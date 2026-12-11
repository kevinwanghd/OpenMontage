"""Canonical repository paths — single source of truth.

The projects root is the most load-bearing path in the system: checkpoints
are written under it, tool events are attributed against it, and the Backlot
board watches it. Define it once.
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Overridable for staging/screenshots/tests. Everything — checkpoint writes,
# event attribution, the Backlot board — follows the same root.
PROJECTS_DIR = Path(os.environ.get("OPENMONTAGE_PROJECTS_DIR") or (REPO_ROOT / "projects"))

# Factory clock state: the wake-event log and the consumer offset live in
# repository state, deliberately NOT under PROJECTS_DIR — the Backlot board
# watches that directory and would list the clock as a production project.
FACTORY_STATE_DIR = Path(
    os.environ.get("OPENMONTAGE_FACTORY_STATE_DIR") or (REPO_ROOT / ".state" / "factory")
)

# Batch approval manifests (T15b): one file per batch under
# .state/approvals/<batch_id>.json. Repository state, not a production project
# -- the Backlot board watches PROJECTS_DIR and would list the manifest as a
# project.
APPROVALS_STATE_DIR = Path(
    os.environ.get("OPENMONTAGE_APPROVALS_STATE_DIR") or (REPO_ROOT / ".state" / "approvals")
)
