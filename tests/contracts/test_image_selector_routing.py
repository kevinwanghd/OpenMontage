"""CARD-T12 health routing for the image selector (P1-9).

The image selector ranked providers by score alone: a provider whose recent
calls fail 80% of the time still won the ranking and the failure never
reached the decision_log. The video selector already demotes such
providers (CARD-T12) — the image selector now does the same and writes the
switch to the project's decision_log.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tools.base_tool import ToolStatus
from tools.graphics.image_selector import ImageSelector


class _StubTool:
    """Minimal image provider stand-in for the routing logic."""

    capability = "image_generation"

    def __init__(self, name: str, provider: str) -> None:
        self.name = name
        self.provider = provider
        self.input_schema = {"properties": {"prompt": {}}}
        self.supports: dict[str, bool] = {}
        self.best_for = [name]

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE

    def get_info(self) -> dict:
        return {
            "name": self.name,
            "provider": self.provider,
            "agent_skills": [],
            "best_for": self.best_for,
            "supports": self.supports,
        }


class _ScoreStub:
    def __init__(self, tool_name: str, provider: str, weighted: float) -> None:
        self.tool_name = tool_name
        self.provider = provider
        self.weighted_score = weighted

    def explain(self) -> str:
        return f"{self.tool_name} ({self.provider}): {self.weighted_score:.2f}"

    def to_dict(self) -> dict:
        return {
            "tool_name": self.tool_name,
            "provider": self.provider,
            "weighted_score": self.weighted_score,
        }


def _write_failures(project: Path, provider: str, tool: str, count: int = 3) -> None:
    base = datetime.now(timezone.utc) - timedelta(minutes=count)
    rows = [
        json.dumps({
            "ts": (base + timedelta(seconds=index)).isoformat(),
            "tool": tool,
            "provider": provider,
            "event": "finish",
            "success_state": "failed",
        })
        for index in range(count)
    ]
    (project / "events.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")


def _decision_entries(project: Path) -> list[dict]:
    path = project / "decision_log.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _rankings(monkeypatch, scores: list[_ScoreStub]) -> None:
    def fake_rank(candidates, task_context):  # noqa: ANN001
        return list(scores)

    monkeypatch.setattr("lib.scoring.rank_providers", fake_rank)


def test_demoted_provider_is_skipped_and_the_switch_is_logged(tmp_path, monkeypatch):
    """The failing provider loses the ranking; the healthy one is selected."""
    project = tmp_path / "proj"
    project.mkdir()
    _write_failures(project, provider="badprov", tool="bad_image")
    monkeypatch.setattr("lib.events.infer_project_dir", lambda inputs: project)

    bad = _StubTool("bad_image", "badprov")
    good = _StubTool("good_image", "goodprov")
    _rankings(monkeypatch, [
        _ScoreStub("bad_image", "badprov", 0.90),
        _ScoreStub("good_image", "goodprov", 0.50),
    ])

    tool, _ = ImageSelector()._select_best_tool({"prompt": "a cat"}, [bad, good], {})
    assert tool is not None
    assert tool.name == "good_image"

    entries = [e for e in _decision_entries(project) if e["category"] == "provider_selection"]
    assert len(entries) == 1
    assert entries[0]["subject"] == "image_generation"
    assert entries[0]["decision"] == "good_image"


def test_demoted_preferred_provider_falls_through_to_the_next_candidate(tmp_path, monkeypatch):
    """An explicit preference cannot pin a circuit-broken provider."""
    project = tmp_path / "proj"
    project.mkdir()
    _write_failures(project, provider="badprov", tool="bad_image")
    monkeypatch.setattr("lib.events.infer_project_dir", lambda inputs: project)

    bad = _StubTool("bad_image", "badprov")
    good = _StubTool("good_image", "goodprov")
    _rankings(monkeypatch, [
        _ScoreStub("bad_image", "badprov", 0.90),
        _ScoreStub("good_image", "goodprov", 0.50),
    ])

    tool, _ = ImageSelector()._select_best_tool(
        {"prompt": "a cat", "preferred_provider": "badprov"}, [bad, good], {}
    )
    assert tool is not None
    assert tool.name == "good_image"

    entries = [e for e in _decision_entries(project) if e["category"] == "provider_selection"]
    assert entries and entries[0]["decision"] == "good_image"


def test_healthy_provider_is_still_preferred_when_nothing_is_demoted(tmp_path, monkeypatch):
    """Without failing history the original ranking semantics are unchanged."""
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setattr("lib.events.infer_project_dir", lambda inputs: project)

    first = _StubTool("first_image", "firstprov")
    second = _StubTool("second_image", "secondprov")
    _rankings(monkeypatch, [
        _ScoreStub("first_image", "firstprov", 0.90),
        _ScoreStub("second_image", "secondprov", 0.50),
    ])

    tool, _ = ImageSelector()._select_best_tool({"prompt": "a cat"}, [first, second], {})
    assert tool is not None
    assert tool.name == "first_image"
    assert _decision_entries(project) == []


def test_unreadable_health_history_leaves_the_selection_unchanged(tmp_path, monkeypatch):
    """An unreadable event history must not break provider selection."""
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.setattr("lib.events.infer_project_dir", lambda inputs: project)

    import lib.provider_health as health_module

    def boom(*args, **kwargs):
        raise OSError("events unreadable")

    monkeypatch.setattr(health_module, "load_samples", boom)

    first = _StubTool("first_image", "firstprov")
    second = _StubTool("second_image", "secondprov")
    _rankings(monkeypatch, [
        _ScoreStub("first_image", "firstprov", 0.90),
        _ScoreStub("second_image", "secondprov", 0.50),
    ])

    tool, _ = ImageSelector()._select_best_tool({"prompt": "a cat"}, [first, second], {})
    assert tool is not None
    assert tool.name == "first_image"
    assert _decision_entries(project) == []
