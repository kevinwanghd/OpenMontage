#!/usr/bin/env python
"""CARD-T03b — audit historical completed stages that required a review.

A `review_required: true` stage in a `review_blocking` pipeline cannot be
completed without a review payload. This script scans existing projects and
reports every historical violation, so the migration stays auditable after the
writer gate is in place.

Exit code: 0 when clean, 1 when violations exist, 2 on unreadable input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# risk:suppressed-warning reason:"import must follow the sys.path insertion above so the script resolves repo modules; the E402 suppression is intentional" owner:@kevinwanghd reviewed:2026-12-09
from lib.checkpoint import _review_required  # noqa: E402


def scan(projects_dir: Path) -> dict:
    violations: list[dict] = []
    errors: list[dict] = []
    for marker in sorted(projects_dir.glob("*/project.json")):
        try:
            project = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append({"project": marker.parent.name, "error": str(exc)})
            continue
        pipeline_type = project.get("pipeline_type")
        for checkpoint_path in sorted(marker.parent.glob("checkpoint_*.json")):
            try:
                checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                errors.append({"project": marker.parent.name,
                               "checkpoint": checkpoint_path.name,
                               "error": str(exc)})
                continue
            if checkpoint.get("status") != "completed":
                continue
            stage = checkpoint.get("stage")
            try:
                required = _review_required(pipeline_type, stage)
            except Exception as exc:
                errors.append({"project": marker.parent.name, "stage": stage,
                               "error": str(exc)})
                continue
            if required and checkpoint.get("review") is None:
                violations.append({
                    "project": marker.parent.name,
                    "stage": stage,
                    "checkpoint": checkpoint_path.name,
                })
    return {"violations": violations, "errors": errors,
            "count": len(violations)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects-dir", default=str(ROOT / "projects"))
    args = parser.parse_args(argv)
    report = scan(Path(args.projects_dir))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["errors"]:
        return 2
    return 1 if report["count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())