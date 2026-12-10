"""CARD-T14: the selectors read and write the selection lock.

One selection per project: the first successful call freezes it, later
calls reuse it, and an explicit human route is never frozen over.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.selection_lock import LOCK_FILENAME, PROVIDER_SELECTION, VOICE_SELECTION
from lib.selector_preflight import PreflightError, assert_runnable, preflight_calls
from tools.audio.tts_selector import TTSSelector
from tools.base_tool import (
    BaseTool,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)
from tools.video.video_selector import VideoSelector


class _FakeVideoProvider(BaseTool):
    name = "fake_video"
    version = "0.1.0"
    tier = ToolTier.GENERATE
    capability = "video_generation"
    provider = "fakevideo"
    stability = ToolStability.BETA
    runtime = ToolRuntime.API
    input_schema = {
        "type": "object",
        "required": ["prompt"],
        "properties": {"prompt": {"type": "string"}},
    }
    supports = {"text_to_video": True}
    best_for = ["tests"]

    def __init__(self):
        self.inputs: list[dict] = []

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE

    def estimate_cost(self, inputs: dict) -> float:
        return 0.0

    def execute(self, inputs: dict) -> ToolResult:
        self.inputs.append(dict(inputs))
        return ToolResult(success=True, data={"video_url": "https://example.test/x.mp4"})


class _FakeTTSProvider(BaseTool):
    name = "fake_tts"
    version = "0.1.0"
    tier = ToolTier.VOICE
    capability = "tts"
    provider = "fakevoice"
    stability = ToolStability.BETA
    runtime = ToolRuntime.API
    input_schema = {
        "type": "object",
        "required": ["text"],
        "properties": {
            "text": {"type": "string"},
            "voice_id": {"type": "string"},
        },
    }
    supports = {"text_to_speech": True}
    best_for = ["tests"]

    def __init__(self):
        self.inputs: list[dict] = []

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE

    def estimate_cost(self, inputs: dict) -> float:
        return 0.0

    def execute(self, inputs: dict) -> ToolResult:
        self.inputs.append(dict(inputs))
        return ToolResult(success=True, data={"audio_path": "x.mp3"})


@pytest.fixture()
def project(tmp_path, monkeypatch) -> tuple[Path, str]:
    """A project directory the selectors can attribute their calls to."""
    projects = tmp_path / "projects"
    monkeypatch.setattr("lib.events.PROJECTS_DIR", projects)
    pid = "demo"
    (projects / pid).mkdir(parents=True)
    return projects, pid


def _out(projects: Path, pid: str, name: str) -> str:
    path = projects / pid / "assets" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def _lock(projects: Path, pid: str) -> dict:
    return json.loads((projects / pid / LOCK_FILENAME).read_text(encoding="utf-8"))


def test_the_first_call_freezes_the_selection_and_the_second_reuses_it(project, monkeypatch):
    projects, pid = project
    provider = _FakeVideoProvider()
    monkeypatch.setattr(VideoSelector, "_providers", lambda self: [provider])
    selector = VideoSelector()

    first = selector.execute({
        "prompt": "a cat yawning",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })
    assert first.success

    frozen = _lock(projects, pid)["locks"][PROVIDER_SELECTION]["selection"]
    assert frozen == {"tool": "fake_video", "provider": "fakevideo"}

    second = selector.execute({
        "prompt": "a cat yawning again",
        "output_path": _out(projects, pid, "video/sc2.mp4"),
    })
    assert second.success
    # The frozen tool is injected, so the provider is routed to it again.
    assert provider.inputs[1]["preferred_tool"] == "fake_video"
    assert provider.inputs[1]["prompt"] == "a cat yawning again"


def test_an_explicit_route_neither_reads_nor_writes_the_lock(project, monkeypatch):
    projects, pid = project
    provider = _FakeVideoProvider()
    monkeypatch.setattr(VideoSelector, "_providers", lambda self: [provider])

    reads: list = []
    writes: list = []
    monkeypatch.setattr(
        "lib.selection_wiring.resolve_selection",
        lambda *a, **k: reads.append(a) or None,
    )
    monkeypatch.setattr(
        "lib.selection_wiring.freeze_selection",
        lambda *a, **k: writes.append(a),
    )

    result = VideoSelector().execute({
        "prompt": "explicit route",
        "preferred_tool": "fake_video",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })

    assert result.success
    assert reads == []
    assert writes == []
    assert not (projects / pid / LOCK_FILENAME).exists()


def test_an_explicit_provider_route_skips_the_lock_too(project, monkeypatch):
    projects, pid = project
    provider = _FakeVideoProvider()
    monkeypatch.setattr(VideoSelector, "_providers", lambda self: [provider])

    writes: list = []
    monkeypatch.setattr(
        "lib.selection_wiring.freeze_selection",
        lambda *a, **k: writes.append(a),
    )

    result = VideoSelector().execute({
        "prompt": "explicit provider",
        "preferred_provider": "fakevideo",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })

    assert result.success
    assert writes == []
    assert not (projects / pid / LOCK_FILENAME).exists()


def test_the_tts_selector_freezes_the_provider_and_voice_and_reuses_them(project, monkeypatch):
    projects, pid = project
    provider = _FakeTTSProvider()
    monkeypatch.setattr(TTSSelector, "_providers", lambda self: [provider])
    selector = TTSSelector()

    first = selector.execute({
        "text": "narration line",
        "voice_id": "voice-1",
        "output_path": _out(projects, pid, "audio/sc1.mp3"),
    })
    assert first.success

    frozen = _lock(projects, pid)["locks"][VOICE_SELECTION]["selection"]
    assert frozen == {
        "provider": "fakevoice",
        "tool": "fake_tts",
        "voice_id": "voice-1",
    }

    second = selector.execute({
        "text": "second narration line",
        "output_path": _out(projects, pid, "audio/sc2.mp3"),
    })
    assert second.success
    assert provider.inputs[1]["preferred_provider"] == "fakevoice"
    assert provider.inputs[1]["voice_id"] == "voice-1"


def test_a_broken_lock_file_does_not_break_the_generation(project, monkeypatch, capsys):
    projects, pid = project
    provider = _FakeVideoProvider()
    monkeypatch.setattr(VideoSelector, "_providers", lambda self: [provider])
    (projects / pid / LOCK_FILENAME).write_text("{not json", encoding="utf-8")

    result = VideoSelector().execute({
        "prompt": "still generates",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })

    assert result.success is True
    assert provider.inputs[0]["prompt"] == "still generates"
    assert "selection-lock" in capsys.readouterr().err


def test_a_call_without_a_project_directory_behaves_as_before(monkeypatch):
    provider = _FakeVideoProvider()
    monkeypatch.setattr(VideoSelector, "_providers", lambda self: [provider])

    result = VideoSelector().execute({"prompt": "no project"})

    assert result.success is True
    assert "preferred_tool" not in provider.inputs[0]


def test_a_schema_invalid_planned_call_is_blocked_with_its_index():
    report = preflight_calls(
        "video_selector",
        [{"prompt": "fine"}, {"oops": 1}],
        tool=VideoSelector(),
    )

    with pytest.raises(PreflightError) as excinfo:
        assert_runnable(report)
    assert "call #1" in str(excinfo.value)
