"""CARD-T12: provider health, demotion and auditable routing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from lib.provider_health import (
    OPEN_AFTER_CONSECUTIVE_FAILURES,
    STATE_CLOSED,
    STATE_OPEN,
    HealthSample,
    rank_with_health,
    record_routing_decision,
    summarize,
)


class _Score:
    def __init__(self, tool_name: str, provider: str, weighted_score: float):
        self.tool_name = tool_name
        self.provider = provider
        self.weighted_score = weighted_score


class _Tool:
    def __init__(self, provider: str):
        self.provider = provider


def _samples(provider: str, pattern: str) -> list[HealthSample]:
    now = datetime.now(timezone.utc)
    return [
        HealthSample(
            provider=provider,
            tool=f"{provider}_tool",
            success=flag == "1",
            ts=(now - timedelta(minutes=len(pattern) - index)).isoformat(),
        )
        for index, flag in enumerate(pattern)
    ]


def test_success_rate_and_consecutive_failures_open_a_provider():
    health = summarize(_samples("bad", "11000"))
    record = health["bad"]
    assert record.state == STATE_OPEN
    assert record.consecutive_failures == OPEN_AFTER_CONSECUTIVE_FAILURES
    assert "consecutive" in record.reason


def test_a_healthy_provider_stays_closed():
    health = summarize(_samples("good", "1111111111"))
    assert health["good"].state == STATE_CLOSED
    assert health["good"].success_rate == 1.0


def test_low_rate_with_enough_samples_opens_even_without_a_streak():
    health = summarize(_samples("shaky", "1010101010"))
    assert health["shaky"].state == STATE_OPEN
    assert "success rate" in health["shaky"].reason


def test_rank_with_health_sinks_an_open_provider():
    rankings = [
        _Score("bad_tool", "bad", 0.9),
        _Score("good_tool", "good", 0.5),
    ]
    tools = {"bad_tool": _Tool("bad"), "good_tool": _Tool("good")}
    health = {
        "bad": summarize(_samples("bad", "11000"))["bad"],
    }

    import lib.provider_health as module

    original = module.load_samples
    module.load_samples = lambda *a, **k: _samples("bad", "11000")
    try:
        ordered, decision = rank_with_health(rankings, tools)
    finally:
        module.load_samples = original

    assert [score.tool_name for score in ordered] == ["good_tool", "bad_tool"]
    assert decision.switched is True
    assert decision.demoted[0]["provider"] == "bad"
    assert health["bad"].state == STATE_OPEN


def test_every_provider_open_keeps_the_best_score_and_says_so(monkeypatch):
    import lib.provider_health as module

    monkeypatch.setattr(module, "load_samples", lambda *a, **k: _samples("bad", "00000"))
    rankings = [_Score("bad_tool", "bad", 0.9)]
    tools = {"bad_tool": _Tool("bad")}
    ordered, decision = rank_with_health(rankings, tools)
    assert ordered[0].tool_name == "bad_tool"
    assert decision.all_open is True


def test_routing_switch_is_written_to_the_decision_log(tmp_path):
    project = tmp_path / "drama"
    project.mkdir()
    rankings = [_Score("bad_tool", "bad", 0.9), _Score("good_tool", "good", 0.5)]
    tools = {"bad_tool": _Tool("bad"), "good_tool": _Tool("good")}

    import lib.provider_health as module

    original = module.load_samples
    module.load_samples = lambda *a, **k: _samples("bad", "11000")
    try:
        _ordered, decision = rank_with_health(rankings, tools)
    finally:
        module.load_samples = original

    record = record_routing_decision(project, decision, capability="video_generation")
    assert record["category"] == "provider_selection"
    assert record["decision"] == "good_tool"
    assert record["alternatives"][0]["label"] == "bad"
    rows = (project / "decision_log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1


def test_replay_of_149_historical_failures_switches_within_three_attempts(tmp_path):
    """The acceptance fixture is only (tool, success, ts) — no error text."""
    project = tmp_path / "drama"
    project.mkdir()
    events = []
    base = datetime.now(timezone.utc) - timedelta(days=1)
    for index in range(149):
        events.append({
            "ts": (base + timedelta(seconds=index)).isoformat(),
            "tool": "bad_tool",
            "provider": "bad",
            "event": "finish",
            "success_state": "failed",
        })
    (project / "events.jsonl").write_text(
        "\n".join(json.dumps(item) for item in events) + "\n", encoding="utf-8"
    )

    rankings = [_Score("bad_tool", "bad", 0.9), _Score("good_tool", "good", 0.5)]
    tools = {"bad_tool": _Tool("bad"), "good_tool": _Tool("good")}

    for attempt in range(1, 4):
        ordered, decision = rank_with_health(rankings, tools, projects_dir=tmp_path)
        if decision.tool_name == "good_tool":
            assert attempt <= 3
            break
    else:  # pragma: no cover - the assertion is the point
        pytest.fail("did not switch to a healthy provider within 3 attempts")