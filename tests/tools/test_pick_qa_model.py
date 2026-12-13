"""tools/qa/pick_qa_model.py —— QA 模型轮换挑选器。"""
from __future__ import annotations

import json
from pathlib import Path

from tools.qa.pick_qa_model import load_state, pick


def test_first_pick_is_least_used_candidate(tmp_path):
    state = {"agents": {}, "rounds": 0}
    chosen, state = pick(state, ["claude", "codex"], author_model=None)
    assert chosen in {"claude", "codex"}
    assert state["rounds"] == 1
    assert state["agents"][chosen]["uses"] == 1


def test_rotation_alternates_between_candidates(tmp_path):
    state = {"agents": {}, "rounds": 0}
    picks = []
    for _ in range(4):
        chosen, state = pick(state, ["claude", "codex"], author_model=None)
        picks.append(chosen)
    assert len(set(picks)) == 2, "轮换必须在候选之间切换，不能一直挑同一个"


def test_author_model_is_never_picked(tmp_path):
    state = {"agents": {}, "rounds": 0}
    for _ in range(6):
        chosen, state = pick(state, ["claude", "codex"], author_model="claude")
        assert chosen == "codex"


def test_load_state_handles_missing_and_broken_file(tmp_path):
    missing = tmp_path / "nope.json"
    assert load_state(missing) == {"agents": {}, "rounds": 0}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert load_state(broken) == {"agents": {}, "rounds": 0}


def test_load_state_reads_existing_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"agents": {"claude": {"uses": 3}}, "rounds": 7}), encoding="utf-8")
    state = load_state(path)
    assert state["rounds"] == 7
    assert state["agents"]["claude"]["uses"] == 3
