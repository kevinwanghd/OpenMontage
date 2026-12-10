"""CARD-T11 wiring — the paid providers must state how far their request got.

The rule lives in :mod:`lib.retry_safety`. These tests pin the call sites: a
provider that knows whether the request reached the provider says so, and an
unscoped call (no ledger to prove anything) says nothing and stays unknown.

Without this wiring every provider failure would look identical to the rule,
and the event stream could not tell a poll that tripped a 429 from a request
that never left the machine.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.generation_jobs import JOBS_FILE
from lib.retry_safety import SubmissionState
from tools.video import pixverse_video as pv


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / "artifacts").mkdir(parents=True)
    (project / "ep01" / "assets").mkdir(parents=True)
    return project


class _FakeClient:
    """Stands in for PixVerseClient without touching the network."""

    def __init__(self, *, fail_at: str | None = None, error: Exception | None = None):
        self.fail_at = fail_at
        self.error = error or RuntimeError("boom")

    def text_to_video(self, payload):  # noqa: D401 - test double
        if self.fail_at == "submit":
            raise self.error
        return 4242

    def image_to_video(self, payload):  # noqa: D401 - test double
        return self.text_to_video(payload)

    def upload_image(self, path):  # noqa: D401 - test double
        return "img-1"

    def wait_for_video(self, video_id, *, timeout_seconds=900, poll_interval=5.0):
        if self.fail_at == "poll":
            raise self.error
        return {"url": "https://cdn.example.test/clip.mp4"}


@pytest.fixture()
def api_key(monkeypatch):
    monkeypatch.setenv("PIXVERSE_API_KEY", "test-key")
    return "test-key"


@pytest.fixture()
def fake_client(monkeypatch):
    def _install(client):
        monkeypatch.setattr(pv, "PixVerseClient", lambda *a, **k: client)
    return _install


class TestPixVerseSubmissionState:
    def test_missing_prompt_is_a_pre_submit_failure(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient())
        project = _project(tmp_path)
        result = pv.PixVerseVideo().execute({
            "prompt": "",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        assert result.success is False
        assert result.submission_state == SubmissionState.NOT_SUBMITTED.value
        assert result.retry_safe is False

    def test_unscoped_call_is_unknown_even_before_submission(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient())
        result = pv.PixVerseVideo().execute({"prompt": ""})
        assert result.success is False
        assert result.submission_state == SubmissionState.UNKNOWN.value
        assert result.retry_safe is False

    def test_transport_failure_during_submit_is_unknown(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient(fail_at="submit", error=pv.PixVerseError("transport", "reset")))
        project = _project(tmp_path)
        result = pv.PixVerseVideo().execute({
            "prompt": "a cat",
            "operation": "text_to_video",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        assert result.success is False
        assert result.submission_state == SubmissionState.UNKNOWN.value
        assert result.retry_safe is False

    def test_failure_after_the_task_exists_is_submitted(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient(fail_at="poll", error=ValueError("provider said no")))
        project = _project(tmp_path)
        result = pv.PixVerseVideo().execute({
            "prompt": "a cat",
            "operation": "text_to_video",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        assert result.success is False
        assert result.submission_state == SubmissionState.SUBMITTED.value
        assert result.retry_safe is False

    def test_a_rate_limit_before_submission_is_the_one_auto_retry(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient(fail_at="submit",
                                error=pv.PixVerseError("rate_limited", "too many requests")))
        project = _project(tmp_path)
        result = pv.PixVerseVideo().execute({
            "prompt": "a cat",
            "operation": "text_to_video",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        assert result.success is False
        assert result.failure_kind is None  # the tool states facts, not verdicts
        assert result.retry_safe is True

    def test_the_ledger_records_the_attempt(self, tmp_path, api_key, fake_client):
        fake_client(_FakeClient(fail_at="poll", error=ValueError("provider said no")))
        project = _project(tmp_path)
        pv.PixVerseVideo().execute({
            "prompt": "a cat",
            "operation": "text_to_video",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        ledger = project / JOBS_FILE
        assert ledger.exists()
        records = json.loads(ledger.read_text(encoding="utf-8"))
        # The ledger keeps the latest state per job; a failed poll after a
        # successful submit still carries the provider task id.
        assert [record["state"] for record in records] == ["failed"]
        assert records[0]["metadata"]["provider_task_id"] == 4242


class TestMiniMaxSubmissionState:
    def test_missing_key_is_a_pre_submit_failure(self, tmp_path, monkeypatch):
        from tools.video import minimax_video as mv

        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
        project = _project(tmp_path)
        result = mv.MiniMaxVideo().execute({
            "prompt": "a cat",
            "output_path": str(project / "ep01" / "assets" / "clip.mp4"),
        })
        assert result.success is False
        assert result.submission_state == SubmissionState.NOT_SUBMITTED.value
        assert result.retry_safe is False

    def test_unscoped_call_is_unknown(self, monkeypatch):
        from tools.video import minimax_video as mv

        monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
        result = mv.MiniMaxVideo().execute({"prompt": "a cat"})
        assert result.success is False
        assert result.submission_state == SubmissionState.UNKNOWN.value
