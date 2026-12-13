"""Pick the QA agent for the next review round, rotating models (user rule, 2026-12-12).

Rationale: a fixed QA model accumulates its own blind spots. This session's
Codex rounds missed a mis-bound cue phrase and an empty-card flicker until the
mechanical sweep caught them. Rotating keeps the review honest.

Usage:
    python tools/qa/pick_qa_model.py --author-model MiniMax-M1
    python tools/qa/pick_qa_model.py --author-model claude --candidates claude,codex

Prints the chosen agent id on stdout and updates the rotation state.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

DEFAULT_CANDIDATES = "claude,codex"
DEFAULT_STATE = Path(".state/qa_rotation.json")


def load_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {"agents": {}, "rounds": 0}


def pick(state: dict, candidates: list[str], author_model: str | None) -> tuple[str, dict]:
    agents = state.setdefault("agents", {})
    eligible = [c for c in candidates if c.lower() != (author_model or "").lower()]
    if not eligible:
        eligible = list(candidates)
    # least recently used wins; a never-used agent outranks any used one
    chosen = min(eligible, key=lambda name: (agents.get(name, {}).get("last_used_ts", 0),
                                             agents.get(name, {}).get("uses", 0)))
    agents.setdefault(chosen, {"uses": 0, "last_used_ts": 0})
    agents[chosen]["uses"] += 1
    agents[chosen]["last_used_ts"] = time.time()
    state["rounds"] = int(state.get("rounds", 0)) + 1
    state["last_agent"] = chosen
    return chosen, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pick the next QA agent (rotation rule)")
    parser.add_argument("--author-model", default=None,
                        help="model the author is using; excluded from the rotation")
    parser.add_argument("--candidates", default=DEFAULT_CANDIDATES)
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    candidates = [c.strip() for c in args.candidates.split(",") if c.strip()]
    state_path = Path(args.state)
    state = load_state(state_path)
    chosen, state = pick(state, candidates, args.author_model)

    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(chosen)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
