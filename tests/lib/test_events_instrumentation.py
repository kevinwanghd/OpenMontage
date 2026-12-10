"""Tests for the event instrumentation fields (failure_kind / fingerprint / cost_source).

These exercise the observability contract added for throughput measurement:
a failed call must say *why* it failed, every call must carry a stable request
identity so resubmissions can be detected, and a zero cost must say whether it
is a local run, a membership gateway, or simply unreported.

No network, no paid calls. Project attribution is redirected to ``tmp_path``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import lib.events as events  # noqa: E402
from lib.events import classify_failure  # noqa: E402
from tools.base_tool import BaseTool, ToolResult, ToolRuntime, _cost_source  # noqa: E402


# ----------------------------------------------------------------------
# classify_failure
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("429 Too Many Requests", "rate_limited"),
        ("rate limit exceeded, retry later", "rate_limited"),
        ("insufficient quota for this account", "quota_exhausted"),
        ("402 Payment Required", "quota_exhausted"),
        ("401 Unauthorized", "auth"),
        ("invalid api key", "auth"),
        ("request timed out after 600s", "timeout"),
        ("Connection reset by peer", "connection"),
        ("content policy violation", "rejected"),
        ("404 not found", "not_found"),
        ("400 invalid parameter: duration", "invalid_input"),
        ("prompt is required", "invalid_input"),
        ("target_lang is required for qwen-mt-* models", "invalid_input"),
        ("missing required field: seed", "invalid_input"),
        ("duration_seconds is required", "invalid_input"),
        ("music_gen: duration_seconds is required.", "invalid_input"),
        ("image_url or image_path is required for text_to_video", "invalid_input"),
        ("503 Service Unavailable", "unknown_submission"),
        ("something weird happened", "unknown"),
        ("", "unknown"),
    ],
)
def test_classify_failure_from_message(message: str, expected: str) -> None:
    assert classify_failure(message=message) == expected


class _StatusError(RuntimeError):
    def __init__(self, status: int, text: str = "") -> None:
        super().__init__(text or f"HTTP {status}")
        self.status_code = status


@pytest.mark.parametrize(
    ("status", "text", "expected"),
    [
        (401, "", "auth"),
        (403, "", "auth"),
        (404, "", "not_found"),
        (422, "", "invalid_input"),
        (429, "", "rate_limited"),
        (429, "insufficient quota", "quota_exhausted"),
        (500, "", "provider_error"),
        (402, "", "quota_exhausted"),
    ],
)
def test_status_code_wins_over_text(status: int, text: str, expected: str) -> None:
    assert classify_failure(exc=_StatusError(status, text)) == expected


class _BrokenStr(Exception):
    def __str__(self) -> str:
        raise ValueError("boom")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"exc": _BrokenStr()},
        {"message": {"code": 429}},
        {"message": RuntimeError("429")},
        {"message": None, "exc": None},
    ],
)
def test_classify_failure_never_raises(kwargs: dict) -> None:
    assert classify_failure(**kwargs) in events.FAILURE_KINDS


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("No video generation provider available.", "no_provider"),
        ("Unknown provider: foo", "no_provider"),
        ("provider returned no task id", "unknown_submission"),
        ("HTTP 504", "unknown_submission"),
        ("504 Gateway Timeout", "unknown_submission"),
        ("[Errno 13] Permission denied: 'out.mp4'", "local_error"),
        ("invalid parameter: timeout must be > 0", "invalid_input"),
        ("connection refused", "connection"),
        # A provider sentence that merely mentions a required input is not a
        # local rejection: the call may have been submitted and charged.
        ("video generated but download is required", "unknown"),
        ("the model is required to respond within 300s", "unknown"),
        ("model is required to respond within 300s", "unknown"),
        ("provider response missing input tokens", "unknown"),
        # A bare number is not an HTTP status: "500 credits" is a balance.
        ("the account holds 500 credits, needs 105. No task was created.", "unknown"),
        ("500 Internal Server Error", "provider_error"),
        ("http 500", "provider_error"),
    ],
)
def test_classify_failure_real_world_strings(message: str, expected: str) -> None:
    assert classify_failure(message=message) == expected


def test_status_and_text_agree_on_gateway_timeout() -> None:
    assert classify_failure(exc=_StatusError(504)) == classify_failure(message="HTTP 504")
    assert classify_failure(exc=_StatusError(500, "gateway timeout")) == "unknown_submission"
    assert classify_failure(exc=_StatusError(403, "permission denied")) == "auth"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("403 Permission denied", "auth"),
        ("[Errno 13] Permission denied", "local_error"),
        ("ffmpeg status: [Errno 13] Permission denied", "local_error"),
        ("provider asset file not found: s3://bucket/key", "not_found"),
        ("Cap provider not found in registry.", "no_provider"),
        ("provider failed to return a task id", "unknown_submission"),
        ("submission status unknown", "unknown_submission"),
        ("limit 502 exceeded", "provider_error"),
    ],
)
def test_remote_and_local_context_do_not_cross(message: str, expected: str) -> None:
    assert classify_failure(message=message) == expected


def test_only_rate_limit_is_retry_safe() -> None:
    """A local or provider error can happen *after* a paid submission."""
    assert events.RETRY_SAFE_FAILURE_KINDS == frozenset({"rate_limited"})


# ----------------------------------------------------------------------
# request fingerprint
# ----------------------------------------------------------------------


class _NoDeclaredFields(BaseTool):
    name = "test_no_declared_fields"
    runtime = ToolRuntime.API

    def execute(self, inputs: dict) -> ToolResult:  # pragma: no cover - unused
        return ToolResult(success=True)


class _DeclaredFields(BaseTool):
    name = "test_declared_fields"
    idempotency_key_fields = ["prompt"]
    runtime = ToolRuntime.API

    def execute(self, inputs: dict) -> ToolResult:  # pragma: no cover - unused
        return ToolResult(success=True)


def test_fallback_fingerprint_ignores_output_path() -> None:
    tool = _NoDeclaredFields()
    a = tool.event_fingerprint({"prompt": "same", "output_path": "projects/a/x.png"})
    b = tool.event_fingerprint({"prompt": "same", "output_path": "projects/b/y.png"})
    assert a == b


def test_fallback_fingerprint_changes_with_request() -> None:
    tool = _NoDeclaredFields()
    assert tool.event_fingerprint({"prompt": "one"}) != tool.event_fingerprint({"prompt": "two"})


def test_declared_fields_fingerprint_is_stable_across_paths() -> None:
    tool = _DeclaredFields()
    a = tool.event_fingerprint({"prompt": "same", "output_path": "projects/a/x.png"})
    b = tool.event_fingerprint({"prompt": "same", "output_path": "projects/b/x.png"})
    assert a == b
    assert tool.event_fingerprint({"prompt": "different", "output_path": "projects/a/x.png"}) != a


def test_fingerprint_keeps_scene_scope() -> None:
    """Two scenes with the same prompt are two requests, not a resubmission."""
    tool = _NoDeclaredFields()
    a = tool.event_fingerprint({"prompt": "p", "scene_id": "sc1"})
    b = tool.event_fingerprint({"prompt": "p", "scene_id": "sc2"})
    assert a != b


def test_fingerprint_distinguishes_equal_length_bytes() -> None:
    tool = _NoDeclaredFields()
    assert tool.event_fingerprint({"blob": b"abcd"}) != tool.event_fingerprint({"blob": b"wxyz"})
    a = b"A" * 200
    b = a[:100] + b"B" + a[101:]
    assert tool.event_fingerprint({"blob": a}) != tool.event_fingerprint({"blob": b})


def test_fingerprint_cap_is_serialized_size_not_element_count() -> None:
    """A wide-but-small payload stays fingerprinted; an oversized one is None."""
    tool = _NoDeclaredFields()
    assert tool.event_fingerprint({"items": [""] * 10_000}) is not None
    assert tool.event_fingerprint({"items": [""] * 150_000}) is None


def test_fingerprint_with_mixed_key_types_does_not_collapse() -> None:
    """An uncanonicalisable payload must not hash to one shared constant."""
    tool = _NoDeclaredFields()
    a = tool.event_fingerprint({1: "a", "b": 2})
    b = tool.event_fingerprint({2: "a", "b": 2})
    assert a != b


# ----------------------------------------------------------------------
# cost_source
# ----------------------------------------------------------------------


def test_cost_source_cache_hit() -> None:
    tool = _NoDeclaredFields()
    assert _cost_source(tool, ToolResult(success=True, from_cache=True), 0.0) == "cache_hit"


def test_cost_source_provider_reported() -> None:
    tool = _NoDeclaredFields()
    assert _cost_source(tool, ToolResult(success=True), 0.12) == "provider_reported"


def test_cost_source_local() -> None:
    class LocalTool(_NoDeclaredFields):
        name = "test_local"
        runtime = ToolRuntime.LOCAL

    assert _cost_source(LocalTool(), ToolResult(success=True), 0.0) == "local"


def test_cost_source_membership() -> None:
    class MembershipTool(_NoDeclaredFields):
        name = "test_membership"
        billing_model = "membership"

    assert _cost_source(MembershipTool(), ToolResult(success=True), 0.0) == "membership"


def test_cost_source_unreported_for_zero_remote_cost() -> None:
    assert _cost_source(_NoDeclaredFields(), ToolResult(success=True), 0.0) == "unreported"
    assert _cost_source(_NoDeclaredFields(), ToolResult(success=True), None) == "unreported"


def test_cost_source_local_even_without_a_reported_cost() -> None:
    class LocalTool(_NoDeclaredFields):
        name = "test_local_no_cost"
        runtime = ToolRuntime.LOCAL

    assert _cost_source(LocalTool(), None, None) == "local"


def test_success_flag_normalises_numpy_and_int() -> None:
    import numpy as np

    from tools.base_tool import _success_flag

    assert _success_flag(True) is True
    assert _success_flag(np.True_) is True
    assert _success_flag(np.False_) is False
    assert _success_flag(1) is True
    assert _success_flag(0) is False
    assert _success_flag(None) is None


# ----------------------------------------------------------------------
# end-to-end emission
# ----------------------------------------------------------------------


class _FailingTool(BaseTool):
    name = "test_failing_tool"
    idempotency_key_fields = ["prompt"]
    runtime = ToolRuntime.API

    def execute(self, inputs: dict) -> ToolResult:
        return ToolResult(success=False, error="429 Too Many Requests")


class _RaisingTool(BaseTool):
    name = "test_raising_tool"
    runtime = ToolRuntime.API

    def execute(self, inputs: dict) -> ToolResult:
        raise RuntimeError("401 Unauthorized")


class _SuccessLocalTool(BaseTool):
    name = "test_success_local"
    runtime = ToolRuntime.LOCAL

    def execute(self, inputs: dict) -> ToolResult:
        return ToolResult(success=True, cost_usd=0.0)


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
    proj = tmp_path / "demo"
    proj.mkdir()
    return proj


def _read_events(project: Path) -> list[dict]:
    path = project / "events.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_failed_finish_carries_kind_and_fingerprint(project: Path) -> None:
    _FailingTool().execute({"prompt": "x", "output_path": str(project / "out.png")})
    entries = _read_events(project)
    start = next(e for e in entries if e["event"] == "start")
    finish = next(e for e in entries if e["event"] == "finish")

    assert start["request_fingerprint"] == finish["request_fingerprint"]
    assert len(finish["request_fingerprint"]) == 64
    assert finish["failure_kind"] == "rate_limited"
    # CARD-T11: retry_safe comes from (failure_kind, submission_state). A tool
    # result that does not scope its submission state defaults to unknown, and
    # unknown is never retry-safe.
    assert finish["submission_state"] == "unknown"
    assert finish["retry_safe"] is False
    # CARD-T05 segment 2: a refusal the provider never accepted is a *known*
    # zero (nothing was billed), not the honest unknown.
    assert finish["cost_source"] == "not_billed"


def test_exception_event_carries_kind(project: Path) -> None:
    with pytest.raises(RuntimeError):
        _RaisingTool().execute({"output_path": str(project / "out.png")})
    error = next(e for e in _read_events(project) if e["event"] == "error")
    assert error["failure_kind"] == "auth"
    assert error["retry_safe"] is False
    assert error["cost_source"] == "not_billed"  # see segment-2 note above


class _UnknownStateTool(BaseTool):
    name = "test_unknown_state"
    runtime = ToolRuntime.API

    def execute(self, inputs: dict) -> ToolResult:
        return ToolResult(success=None)  # type: ignore[arg-type]


def test_unknown_success_state_is_not_a_failure(project: Path) -> None:
    _UnknownStateTool().execute({"output_path": str(project / "out.png")})
    finish = next(e for e in _read_events(project) if e["event"] == "finish")
    assert finish["success_state"] == "unknown"
    assert "failure_kind" not in finish
    assert "retry_safe" not in finish


def test_success_event_omits_failure_kind(project: Path) -> None:
    _SuccessLocalTool().execute({"output_path": str(project / "out.png")})
    finish = next(e for e in _read_events(project) if e["event"] == "finish")
    assert "failure_kind" not in finish
    assert finish["cost_source"] == "local"


class _CacheableTool(BaseTool):
    name = "test_cacheable"
    idempotency_key_fields = ["prompt"]
    runtime = ToolRuntime.LOCAL

    def execute(self, inputs: dict) -> ToolResult:
        dest = Path(inputs["output_path"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("live", encoding="utf-8")
        return ToolResult(success=True, artifacts=[str(dest)], data={"output": str(dest)})


class _FakeCache:
    def __init__(self) -> None:
        self.hit = False

    def try_restore(self, key: str, dest: Path):
        if not self.hit:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("cached", encoding="utf-8")
        return {"data": {"output": str(dest)}, "model": "", "seed": None}

    def store(self, *args, **kwargs) -> None:
        return None


def test_cache_hit_emits_event(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A cache hit is the only observable zero-cost class; it must be emitted."""
    import lib.asset_cache as asset_cache

    fake = _FakeCache()
    monkeypatch.setattr(asset_cache, "asset_cache_enabled", lambda: True)
    monkeypatch.setattr(asset_cache, "get_default_asset_cache", lambda: fake)

    inputs = {"prompt": "p", "output_path": str(project / "out.txt")}
    _CacheableTool().execute(inputs)
    fake.hit = True
    _CacheableTool().execute(inputs)

    finishes = [e for e in _read_events(project) if e["event"] == "finish"]
    assert len(finishes) == 2
    assert finishes[0]["cost_source"] == "local"
    assert finishes[1]["cost_source"] == "cache_hit"