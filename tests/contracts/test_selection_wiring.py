"""CARD-T14: the selectors read and write the selection lock.

One selection per project: the first successful call freezes it, later
calls reuse it, and an explicit human route is never frozen over.

The video freeze is a project-level *hint*: it may never pin a tool that
cannot serve the current operation, nor a circuit-broken provider. The TTS
freeze is per *voice*, so two characters in one project never overwrite
each other's provider.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib.selection_lock import (
    LOCK_FILENAME,
    PROVIDER_SELECTION,
    VOICE_SELECTION,
    freeze_selection,
)
from lib.selection_wiring import voice_lock_category
from lib.selector_preflight import PreflightError, assert_runnable, preflight_calls
from lib.scoring import ProviderScore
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

    def __init__(self, name: str | None = None, provider: str | None = None,
                 *, supports: dict | None = None):
        self.inputs: list[dict] = []
        if name:
            self.name = name
        if provider:
            self.provider = provider
        if supports is not None:
            self.supports = supports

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

    def __init__(self, name: str | None = None, provider: str | None = None):
        self.inputs: list[dict] = []
        if name:
            self.name = name
        if provider:
            self.provider = provider

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE

    def estimate_cost(self, inputs: dict) -> float:
        return 0.0

    def execute(self, inputs: dict) -> ToolResult:
        self.inputs.append(dict(inputs))
        return ToolResult(success=True, data={"audio_path": "x.mp3"})


def _rank_stub(order: list[str]):
    """A deterministic ranking: ``order`` is the tool names, best first.

    The list is read at call time, so a test can re-rank between two calls.
    """
    def fake_rank(candidates, task_context):  # noqa: ANN001
        scores = []
        for index, name in enumerate(order):
            provider = next(
                (t.provider for t in candidates if t.name == name), "unknown"
            )
            scores.append(
                ProviderScore(
                    tool_name=name,
                    provider=provider,
                    task_fit=1.0 - index * 0.1,
                )
            )
        return scores

    return fake_rank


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
    frozen_provider = _FakeVideoProvider()
    other_provider = _FakeVideoProvider(name="other_video", provider="othervideo")
    monkeypatch.setattr(
        VideoSelector, "_providers", lambda self: [frozen_provider, other_provider]
    )
    order = ["fake_video", "other_video"]
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(order))
    selector = VideoSelector()

    first = selector.execute({
        "prompt": "a cat yawning",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })
    assert first.success

    frozen = _lock(projects, pid)["locks"][PROVIDER_SELECTION]["selection"]
    assert frozen == {"tool": "fake_video", "provider": "fakevideo"}

    # The other tool now ranks first — only the frozen selection keeps the
    # run on the tool the project already committed to.
    order[:] = ["other_video", "fake_video"]
    second = selector.execute({
        "prompt": "a cat yawning again",
        "output_path": _out(projects, pid, "video/sc2.mp4"),
    })
    assert second.success
    assert second.data["selected_tool"] == "fake_video"
    assert frozen_provider.inputs[1]["prompt"] == "a cat yawning again"
    # The lock is a hint, not a public route: it never reaches the provider
    # as `preferred_tool`, and it never hard-filters the candidate list.
    assert "preferred_tool" not in frozen_provider.inputs[1]
    assert "_locked_tool" not in frozen_provider.inputs[1]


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

    category = voice_lock_category({"voice_id": "voice-1"})
    assert category == "voice_selection:voice_id:voice-1"
    frozen = _lock(projects, pid)["locks"][category]["selection"]
    assert frozen == {
        "provider": "fakevoice",
        "tool": "fake_tts",
        "voice_id": "voice-1",
    }

    second = selector.execute({
        "text": "second narration line",
        "voice_id": "voice-1",
        "output_path": _out(projects, pid, "audio/sc2.mp3"),
    })
    assert second.success
    assert provider.inputs[1]["preferred_provider"] == "fakevoice"
    assert provider.inputs[1]["voice_id"] == "voice-1"


def test_each_voice_freezes_its_own_provider(project, monkeypatch):
    """P0-1: a project-level voice freeze overwrote itself across characters.

    Two characters, two providers: the second character's call must not be
    handed the first character's provider (a doubao ``resource_id`` means
    nothing to another provider — the wrong voice, silently).
    """
    projects, pid = project
    provider_a = _FakeTTSProvider(name="fake_tts_a", provider="fakevoice_a")
    provider_b = _FakeTTSProvider(name="fake_tts_b", provider="fakevoice_b")
    monkeypatch.setattr(
        TTSSelector, "_providers", lambda self: [provider_a, provider_b]
    )
    order = ["fake_tts_a", "fake_tts_b"]
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(order))
    selector = TTSSelector()

    first = selector.execute({
        "text": "line of character A",
        "voice_id": "A",
        "resource_id": "A",
        "output_path": _out(projects, pid, "audio/a.mp3"),
    })
    assert first.success
    assert provider_a.inputs[0]["voice_id"] == "A"

    # Character B: a different voice, a different freeze.
    order[:] = ["fake_tts_b", "fake_tts_a"]
    second = selector.execute({
        "text": "line of character B",
        "voice_id": "B",
        "resource_id": "B",
        "output_path": _out(projects, pid, "audio/b.mp3"),
    })
    assert second.success
    assert provider_b.inputs, "character B must be routed to its own provider"
    assert "preferred_provider" not in provider_b.inputs[0], (
        "character B must not inherit character A's frozen provider"
    )

    locks = _lock(projects, pid)["locks"]
    assert locks[voice_lock_category({"resource_id": "A"})]["selection"]["provider"] \
        == "fakevoice_a"
    assert locks[voice_lock_category({"resource_id": "B"})]["selection"]["provider"] \
        == "fakevoice_b"

    # The same voice again reuses its own frozen provider.
    third = selector.execute({
        "text": "another line of character A",
        "voice_id": "A",
        "resource_id": "A",
        "output_path": _out(projects, pid, "audio/a2.mp3"),
    })
    assert third.success
    assert provider_a.inputs[1]["preferred_provider"] == "fakevoice_a"


# ---------------------------------------------------------------------------
# The legacy project-level voice lock (the first TTS freeze) is not dropped
# ---------------------------------------------------------------------------


def _tts_pair(monkeypatch):
    """Two TTS providers, the first one ranked first."""
    provider_a = _FakeTTSProvider(name="fake_tts_a", provider="fakevoice_a")
    provider_b = _FakeTTSProvider(name="fake_tts_b", provider="fakevoice_b")
    monkeypatch.setattr(
        TTSSelector, "_providers", lambda self: [provider_a, provider_b]
    )
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(["fake_tts_a", "fake_tts_b"]))
    return provider_a, provider_b


def test_a_legacy_project_level_voice_lock_still_serves_its_own_voice(project, monkeypatch):
    """The old ``voice_selection`` lock is honoured when the voice matches."""
    projects, pid = project
    provider_a, provider_b = _tts_pair(monkeypatch)
    freeze_selection(projects, pid, VOICE_SELECTION, {
        "provider": "fakevoice_b",
        "tool": "fake_tts_b",
        "voice_id": "voice-1",
    })

    result = TTSSelector().execute({
        "text": "narration line",
        "voice_id": "voice-1",
        "output_path": _out(projects, pid, "audio/sc1.mp3"),
    })

    assert result.success
    # The old lock still decides the provider for the voice it names.
    assert provider_b.inputs[0]["preferred_provider"] == "fakevoice_b"
    assert not provider_a.inputs


def test_a_legacy_voice_lock_does_not_cross_voices(project, monkeypatch):
    """Character A's old lock must not be handed to character B."""
    projects, pid = project
    provider_a, provider_b = _tts_pair(monkeypatch)
    freeze_selection(projects, pid, VOICE_SELECTION, {
        "provider": "fakevoice_b",
        "tool": "fake_tts_b",
        "voice_id": "A",
    })

    result = TTSSelector().execute({
        "text": "line of character B",
        "voice_id": "B",
        "output_path": _out(projects, pid, "audio/b.mp3"),
    })

    assert result.success
    assert provider_a.inputs, "character B must not inherit character A's provider"
    assert "preferred_provider" not in provider_a.inputs[0]
    assert not provider_b.inputs


def test_a_legacy_voice_lock_does_not_serve_the_default_narration(project, monkeypatch):
    """A voice's old lock must not land on a narration without a voice."""
    projects, pid = project
    provider_a, provider_b = _tts_pair(monkeypatch)
    freeze_selection(projects, pid, VOICE_SELECTION, {
        "provider": "fakevoice_b",
        "tool": "fake_tts_b",
        "voice_id": "A",
    })

    result = TTSSelector().execute({
        "text": "plain narration",
        "output_path": _out(projects, pid, "audio/n.mp3"),
    })

    assert result.success
    assert provider_a.inputs
    assert "preferred_provider" not in provider_a.inputs[0]
    assert not provider_b.inputs


def test_a_legacy_voice_lock_transitions_to_the_per_voice_key(project, monkeypatch):
    """The honoured old lock freezes the *new* key; the old entry stays as it was."""
    projects, pid = project
    _provider_a, provider_b = _tts_pair(monkeypatch)
    freeze_selection(projects, pid, VOICE_SELECTION, {
        "provider": "fakevoice_b",
        "tool": "fake_tts_b",
        "voice_id": "voice-1",
    })
    legacy_before = _lock(projects, pid)["locks"][VOICE_SELECTION]

    result = TTSSelector().execute({
        "text": "narration line",
        "voice_id": "voice-1",
        "output_path": _out(projects, pid, "audio/sc1.mp3"),
    })

    assert result.success
    locks = _lock(projects, pid)["locks"]
    # The new per-voice key carries the freeze ...
    category = voice_lock_category({"voice_id": "voice-1"})
    assert category == "voice_selection:voice_id:voice-1"
    assert locks[category]["selection"] == {
        "provider": "fakevoice_b",
        "tool": "fake_tts_b",
        "voice_id": "voice-1",
    }
    # ... and the old project-level entry is untouched.
    assert locks[VOICE_SELECTION] == legacy_before


def test_without_a_legacy_lock_the_per_voice_key_still_works(project, monkeypatch):
    """No legacy entry: the per-voice freeze is the only source of truth."""
    projects, pid = project
    provider_a, _provider_b = _tts_pair(monkeypatch)

    first = TTSSelector().execute({
        "text": "narration line",
        "voice_id": "voice-1",
        "output_path": _out(projects, pid, "audio/sc1.mp3"),
    })
    assert first.success
    assert provider_a.inputs

    locks = _lock(projects, pid)["locks"]
    assert VOICE_SELECTION not in locks
    assert locks[voice_lock_category({"voice_id": "voice-1"})]["selection"]["provider"] \
        == "fakevoice_a"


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


# ---------------------------------------------------------------------------
# P0-2 / P0-3 — the video lock is a hint, never a veto
# ---------------------------------------------------------------------------


def test_the_frozen_tool_does_not_pin_a_mixed_operation(project, monkeypatch):
    """A text_to_video freeze must not block a later image_to_video call.

    The frozen tool cannot serve image_to_video, so the lock is ignored and
    the tool that supports the operation is selected instead.
    """
    projects, pid = project
    text_only = _FakeVideoProvider(supports={"text_to_video": True})
    image_tool = _FakeVideoProvider(
        name="image_video", provider="imagevideo",
        supports={"text_to_video": True, "image_to_video": True},
    )
    monkeypatch.setattr(
        VideoSelector, "_providers", lambda self: [text_only, image_tool]
    )
    order = ["fake_video", "image_video"]
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(order))
    selector = VideoSelector()

    first = selector.execute({
        "prompt": "a cat yawning",
        "operation": "text_to_video",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })
    assert first.success
    assert first.data["selected_tool"] == "fake_video"
    assert _lock(projects, pid)["locks"][PROVIDER_SELECTION]["selection"]["tool"] \
        == "fake_video"

    order[:] = ["image_video", "fake_video"]
    second = selector.execute({
        "prompt": "the same cat, now moving",
        "operation": "image_to_video",
        "reference_image_path": str(projects / pid / "assets" / "cat.png"),
        "output_path": _out(projects, pid, "video/sc2.mp4"),
    })
    assert second.success
    assert second.data["selected_tool"] == "image_video"


def test_the_frozen_tool_does_not_pin_a_circuit_broken_provider(project, monkeypatch):
    """P0-3: a demoted (circuit-broken) provider must not be pinned back."""
    projects, pid = project
    from lib.provider_health import RoutingDecision

    broken = _FakeVideoProvider(name="broken_video", provider="brokenvideo")
    healthy = _FakeVideoProvider(name="healthy_video", provider="healthyvideo")
    monkeypatch.setattr(
        VideoSelector, "_providers", lambda self: [broken, healthy]
    )
    order = ["broken_video", "healthy_video"]
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(order))
    selector = VideoSelector()

    first = selector.execute({
        "prompt": "a cat yawning",
        "output_path": _out(projects, pid, "video/sc1.mp4"),
    })
    assert first.success
    assert first.data["selected_tool"] == "broken_video"

    def fake_rank_with_health(rankings, tools_by_name, **kwargs):  # noqa: ANN001
        decision = RoutingDecision(
            tool_name="healthy_video",
            provider="healthyvideo",
            demoted=[{
                "tool_name": "broken_video",
                "provider": "brokenvideo",
                "reason": "circuit open",
                "success_rate": 0.0,
            }],
        )
        # The real implementation sinks open providers below healthy ones.
        healthy = [s for s in rankings if getattr(s, "tool_name", "") != "broken_video"]
        open_items = [s for s in rankings if getattr(s, "tool_name", "") == "broken_video"]
        return healthy + open_items, decision

    monkeypatch.setattr(
        "lib.provider_health.rank_with_health", fake_rank_with_health
    )
    second = selector.execute({
        "prompt": "a cat yawning again",
        "output_path": _out(projects, pid, "video/sc2.mp4"),
    })
    assert second.success
    assert second.data["selected_tool"] == "healthy_video"


def test_a_child_project_inherits_the_parents_frozen_selection(project, monkeypatch):
    """A series episode resolves against the root project's lock."""
    projects, pid = project
    parent = "series-root"
    child = "ep01"
    for name in (parent, child):
        (projects / name).mkdir(parents=True, exist_ok=True)
    (projects / child / "project.json").write_text(
        json.dumps({"project_id": child, "derived_from": parent}),
        encoding="utf-8",
    )

    frozen_provider = _FakeVideoProvider()
    other_provider = _FakeVideoProvider(name="other_video", provider="othervideo")
    monkeypatch.setattr(
        VideoSelector, "_providers", lambda self: [frozen_provider, other_provider]
    )
    order = ["other_video", "fake_video"]
    monkeypatch.setattr("lib.scoring.rank_providers", _rank_stub(order))

    freeze_selection(
        projects, parent, PROVIDER_SELECTION,
        {"tool": "fake_video", "provider": "fakevideo"},
    )

    result = VideoSelector().execute({
        "prompt": "the episode scene",
        "output_path": _out(projects, child, "video/sc1.mp4"),
    })
    assert result.success
    # The root's lock wins over the (better ranked) other provider.
    assert result.data["selected_tool"] == "fake_video"
    # Inherited, not copied: the episode writes no lock file of its own.
    assert not (projects / child / LOCK_FILENAME).exists()


# ---------------------------------------------------------------------------
# P1-6 — a blocked preflight is a hard gate; reuse is the only way through
# ---------------------------------------------------------------------------


def test_a_blocked_preflight_with_reusable_assets_switches_to_reuse_only(capsys):
    """The paid path stays closed; the run falls back to reuse only.

    Reusing an existing clip is not a generation and costs nothing, so it
    may survive a blocked preflight. The generation path may not.
    """
    from scripts.molica_cinematic_run import _preflight_video_batch

    blocked = [{"no_prompt": 1}]  # violates the video_selector schema

    code, reuse_only = _preflight_video_batch(blocked, reuse_available=True)
    assert code == 0
    assert reuse_only is True

    err = capsys.readouterr().err
    assert "preflight blocked" in err
    assert "reuse-assets" in err
    assert "no generation call" in err


def test_a_blocked_preflight_without_reusable_assets_refuses_the_run(capsys):
    from scripts.molica_cinematic_run import _preflight_video_batch

    blocked = [{"no_prompt": 1}]  # violates the video_selector schema

    code, reuse_only = _preflight_video_batch(blocked, reuse_available=False)
    assert code == 2
    assert reuse_only is False
    assert "preflight blocked" in capsys.readouterr().err


def test_a_runnable_preflight_stays_on_the_generation_path(capsys, monkeypatch):
    import lib.selector_preflight as preflight

    monkeypatch.setattr(
        preflight, "preflight_calls",
        lambda *a, **k: SimpleNamespace(runnable=True),
    )
    from scripts.molica_cinematic_run import _preflight_video_batch

    planned = [{
        "prompt": "a ginger cat yawning",
        "operation": "text_to_video",
        "preferred_tool": "molica_video",
        "model": "wan30video",
        "duration": 5,
        "aspect_ratio": "16:9",
        "resolution": "1080p",
        "expand_prompt": False,
        "output_path": "assets/video/sc1.mp4",
    }]

    code, reuse_only = _preflight_video_batch(planned, reuse_available=True)
    assert code == 0
    assert reuse_only is False
    assert capsys.readouterr().err == ""


def test_the_same_source_and_value_share_one_lock_bucket():
    """The source namespace is part of the key: two providers, two freezes."""
    assert voice_lock_category({"resource_id": "A", "voice_id": "A"}) \
        == "voice_selection:resource:A"
    assert voice_lock_category({"voice_id": "A"}) == "voice_selection:voice_id:A"
    assert voice_lock_category({"voice": "A"}) == "voice_selection:voice:A"
    assert voice_lock_category({}) == "voice_selection:default"
    # A resource_id and a voice_id may carry the same literal for two
    # different providers — they must not share a bucket.
    assert voice_lock_category({"resource_id": "A"}) \
        != voice_lock_category({"voice_id": "A"})


class _CountingSelector:
    """A selector that records every call — it must never be called."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def execute(self, inputs: dict):
        self.calls.append(inputs)
        raise AssertionError("reuse-only mode must not call the selector")


def _molica_args(reuse_index: Path | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        reuse_assets=str(reuse_index) if reuse_index else None,
        tool="molica_video",
        model="wan30video",
        duration=5,
        scale="16:9",
        resolution="1080p",
        fast_queue=False,
        timeout_seconds=60,
        adopt_task=None,
        budget_usd=100.0,
    )


def _reuse_index(tmp_path: Path, count: int = 1) -> Path:
    """A Molica clip index with ``count`` reusable clips next to it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    entries = []
    for index in range(count):
        name = f"clip{index}.mp4"
        (tmp_path / name).write_bytes(b"fake-clip")
        entries.append({
            "file": name,
            "video_id": f"task-{index}",
            "model": "wan30video",
            "duration_seconds": 5.0,
            "video_url": f"https://example.test/{name}",
        })
    index_path = tmp_path / "index.json"
    index_path.write_text(json.dumps(entries), encoding="utf-8")
    return index_path


def _molica_project(tmp_path: Path, monkeypatch) -> Path:
    """A project directory with the driver helpers stubbed out."""
    import scripts.molica_cinematic_run as driver

    pdir = tmp_path / "project"
    pdir.mkdir()
    monkeypatch.setattr(driver, "_artifact", lambda *a, **k: None)
    monkeypatch.setattr(driver, "write_checkpoint", lambda *a, **k: None)
    return pdir


def test_a_reuse_only_run_issues_no_generation_call(tmp_path, monkeypatch):
    """The whole point: a blocked preflight costs no generation call."""
    from scripts.molica_cinematic_run import _acquire_scene_clips

    pdir = _molica_project(tmp_path, monkeypatch)
    index_path = _reuse_index(tmp_path / "assets_index")
    scenes = [{"id": "sc1", "prompt": "a ginger cat yawning"}]
    selector = _CountingSelector()
    manifest = {"version": "1.0", "assets": [], "total_cost_usd": 0.0}
    done_ids: list[str] = []

    code = _acquire_scene_clips(
        selector, scenes,
        pdir=pdir, args=_molica_args(index_path), manifest=manifest,
        done_ids=done_ids, reuse_only=True,
    )

    assert code == 0
    assert selector.calls == [], "reuse-only mode must not generate anything"
    assert done_ids == ["sc1"]
    assert manifest["assets"][0]["source_tool"] == "molica_video"
    assert (pdir / "assets" / "video" / "sc1.mp4").is_file()


def test_a_reuse_only_run_without_a_reusable_clip_exits_three(tmp_path, monkeypatch):
    from scripts.molica_cinematic_run import _acquire_scene_clips

    pdir = _molica_project(tmp_path, monkeypatch)
    scenes = [{"id": "sc1", "prompt": "a ginger cat yawning"}]
    selector = _CountingSelector()
    manifest = {"version": "1.0", "assets": [], "total_cost_usd": 0.0}
    done_ids: list[str] = []

    code = _acquire_scene_clips(
        selector, scenes,
        pdir=pdir, args=_molica_args(tmp_path / "missing.json"), manifest=manifest,
        done_ids=done_ids, reuse_only=True,
    )

    assert code == 3
    assert selector.calls == []


def test_a_scene_with_a_clip_is_skipped_in_both_modes(tmp_path, monkeypatch):
    from scripts.molica_cinematic_run import _acquire_scene_clips

    pdir = _molica_project(tmp_path, monkeypatch)
    clip = pdir / "assets" / "video" / "sc1.mp4"
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b"already-there")
    scenes = [{"id": "sc1", "prompt": "a ginger cat yawning"}]
    selector = _CountingSelector()
    manifest = {
        "version": "1.0",
        "assets": [{"id": "clip_sc1", "type": "video", "path": "assets/video/sc1.mp4",
                    "scene_id": "sc1", "source_tool": "molica_video"}],
        "total_cost_usd": 0.0,
    }
    done_ids: list[str] = []

    code = _acquire_scene_clips(
        selector, scenes,
        pdir=pdir, args=_molica_args(), manifest=manifest,
        done_ids=done_ids, reuse_only=True,
    )

    assert code == 0
    assert selector.calls == []
    assert done_ids == ["sc1"]


def test_the_scene_action_never_generates_in_reuse_only_mode():
    from scripts.molica_cinematic_run import _scene_action

    assert _scene_action(True, scene_has_clip=False) == "reuse"
    assert _scene_action(True, scene_has_clip=True) == "skip"
    assert _scene_action(False, scene_has_clip=False) == "generate"


# ---------------------------------------------------------------------------
# P1-7 — the freeze write goes through the cross-process lock
# ---------------------------------------------------------------------------


def test_concurrent_freezes_keep_the_lock_file_valid(project):
    """Two writers, two categories: neither entry may be lost."""
    projects, pid = project
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(category: str, selection: dict) -> None:
        try:
            barrier.wait(timeout=10)
            freeze_selection(projects, pid, category, selection)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("voice_selection:a", {"provider": "a"})),
        threading.Thread(target=worker, args=("voice_selection:b", {"provider": "b"})),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    locks = _lock(projects, pid)["locks"]
    assert locks["voice_selection:a"]["selection"] == {"provider": "a"}
    assert locks["voice_selection:b"]["selection"] == {"provider": "b"}


def test_concurrent_freezes_of_one_category_keep_the_first_value(project):
    """First freeze wins even when two writers race on the same category."""
    projects, pid = project
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def worker(selection: dict) -> None:
        barrier.wait(timeout=10)
        results.append(freeze_selection(projects, pid, "provider_selection", selection))

    threads = [
        threading.Thread(target=worker, args=({"tool": "first"},)),
        threading.Thread(target=worker, args=({"tool": "second"},)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    frozen = _lock(projects, pid)["locks"]["provider_selection"]["selection"]
    winners = [r for r in results if not r["already_frozen"]]
    assert len(winners) == 1
    assert frozen == winners[0]["selection"]
