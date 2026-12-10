"""CARD-T11 — retry_safe is decided by (failure_kind, submission_state).

The PRD rule is narrow on purpose: only a rate limit on a request that was
*provably never submitted* may be retried automatically. Everything else -- a
request the provider may already hold, an outage, a dead key, a bad prompt --
must reach a human instead of being silently re-paid.

These tests pin the rule, the taxonomy that feeds it, and the two transports
the PRD names: the ToolResult and the exception context. They also pin the
negative controls, because a rule that only ever returns True is not a rule.
"""

from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest

from lib.failure_classification import FailureKind, classify_failure
from lib.retry_safety import (
    AUTO_RETRY_COMBINATIONS,
    RetryAction,
    SubmissionFailure,
    SubmissionState,
    attach_failure_context,
    decide,
    exception_context,
    is_retry_safe,
    resolve_submission_state,
    retry_safe_for_result,
    scope_submission_state,
    submission_state_from_job,
)
from tools.base_tool import BaseTool, ToolResult

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "retry_safety"
MATRIX = json.loads((FIXTURES / "failure_kind_matrix.json").read_text(encoding="utf-8"))
CLASSIFICATION = json.loads((FIXTURES / "classification_cases.json").read_text(encoding="utf-8"))


class TestMatrixFixture:
    """The synthetic matrix is a deliverable: it must stay complete."""

    def test_matrix_covers_every_combination(self):
        combos = {(case["failure_kind"], case["submission_state"]) for case in MATRIX["cases"]}
        expected = {
            (kind.value, state.value)
            for kind in FailureKind
            for state in SubmissionState
        }
        assert combos == expected
        assert len(MATRIX["cases"]) == len(expected)

    def test_matrix_agrees_with_the_rule(self):
        for case in MATRIX["cases"]:
            decision = decide(case["failure_kind"], case["submission_state"])
            assert decision.retry_safe is case["retry_safe"], case
            assert decision.action == case["action"], case

    def test_matrix_contains_no_duplicate_case(self):
        combos = [(case["failure_kind"], case["submission_state"]) for case in MATRIX["cases"]]
        assert len(combos) == len(set(combos))


class TestRule:
    def test_only_not_submitted_rate_limited_is_retry_safe(self):
        """Positive control: the PRD's single automatic retry."""
        assert is_retry_safe("rate_limited", "not_submitted") is True
        assert AUTO_RETRY_COMBINATIONS == {
            (FailureKind.RATE_LIMITED, SubmissionState.NOT_SUBMITTED)
        }

    def test_submitted_state_is_never_retry_safe(self):
        """Negative control: a paid submission is never re-paid automatically."""
        for kind in FailureKind:
            assert is_retry_safe(kind.value, "submitted") is False, kind

    def test_unknown_state_is_never_retry_safe(self):
        for kind in FailureKind:
            assert is_retry_safe(kind.value, "unknown") is False, kind

    def test_missing_state_defaults_to_unknown_and_blocks_retry(self):
        assert resolve_submission_state(None) is SubmissionState.UNKNOWN
        assert resolve_submission_state("") is SubmissionState.UNKNOWN
        assert resolve_submission_state("nonsense") is SubmissionState.UNKNOWN
        assert is_retry_safe("rate_limited", None) is False

    def test_unscoped_call_is_unknown_even_when_the_tool_knows_more(self):
        assert scope_submission_state("not_submitted", scoped=False) is SubmissionState.UNKNOWN
        assert scope_submission_state("submitted", scoped=False) is SubmissionState.UNKNOWN
        assert scope_submission_state("not_submitted", scoped=True) is SubmissionState.NOT_SUBMITTED

    def test_submitted_rate_limit_backs_off_in_place(self):
        decision = decide("rate_limited", "submitted")
        assert decision.retry_safe is False
        assert decision.action == RetryAction.BACKOFF_IN_PLACE.value

    def test_unknown_rate_limit_must_be_reconciled(self):
        decision = decide("rate_limited", "unknown")
        assert decision.retry_safe is False
        assert decision.action == RetryAction.RECONCILE.value

    def test_unknown_failure_kind_cannot_unlock_a_retry(self):
        assert is_retry_safe("made_up_kind", "not_submitted") is False


class TestClassification:
    def test_classification_fixture_is_100_percent_correct(self):
        for case in CLASSIFICATION["cases"]:
            if "exception_type" in case:
                exc_type = getattr(builtins, case["exception_type"])
                got = classify_failure(exc_type("boom"))
            else:
                got = classify_failure(
                    case.get("error"),
                    status_code=case.get("status_code"),
                    kind=case.get("kind"),
                )
            assert got.value == case["expected"], case

    def test_explicit_kind_beats_a_generic_message(self):
        assert classify_failure("rate limit", kind="provider_unavailable") is (
            FailureKind.PROVIDER_UNAVAILABLE
        )

    def test_unclassifiable_error_stays_unknown(self):
        assert classify_failure("the flux capacitor gave up") is FailureKind.UNKNOWN_ERROR
        assert classify_failure(None) is FailureKind.UNKNOWN_ERROR


class TestJobStateMapping:
    def test_planned_job_was_never_submitted(self):
        assert submission_state_from_job({"state": "planned"}) is SubmissionState.NOT_SUBMITTED

    def test_live_job_was_submitted(self):
        for state in ("submitted", "processing", "recovered", "completed"):
            assert submission_state_from_job({"state": state}) is SubmissionState.SUBMITTED

    def test_unknown_job_stays_unknown(self):
        assert submission_state_from_job({"state": "unknown"}) is SubmissionState.UNKNOWN

    def test_failed_job_with_a_task_id_was_submitted(self):
        assert submission_state_from_job(
            {"state": "failed", "provider_task_id": "task-1"}
        ) is SubmissionState.SUBMITTED

    def test_failed_job_without_a_task_id_was_not_submitted(self):
        assert submission_state_from_job({"state": "failed"}) is SubmissionState.NOT_SUBMITTED

    def test_missing_job_is_unknown(self):
        assert submission_state_from_job(None) is SubmissionState.UNKNOWN


class TestTransports:
    """The PRD names two channels: ToolResult and the exception context."""

    def test_tool_result_retry_safe_is_computed_not_declared(self):
        result = ToolResult(success=False, error="429 Too Many Requests",
                             failure_kind="rate_limited",
                             submission_state="not_submitted")
        assert result.retry_safe is True

    def test_tool_result_without_a_state_is_not_retry_safe(self):
        result = ToolResult(success=False, error="429 Too Many Requests",
                             failure_kind="rate_limited")
        assert result.retry_safe is False
        assert retry_safe_for_result(result) is False

    def test_submitted_result_is_never_retry_safe(self):
        result = ToolResult(success=False, error="429 Too Many Requests",
                             failure_kind="rate_limited",
                             submission_state="submitted")
        assert result.retry_safe is False

    def test_exception_context_carries_the_decision(self):
        exc = attach_failure_context(
            RuntimeError("429 Too Many Requests"),
            failure_kind="rate_limited",
            submission_state="submitted",
        )
        carried = exception_context(exc)
        assert carried is not None
        assert carried.retry_safe is False
        assert carried.action == RetryAction.BACKOFF_IN_PLACE.value
        assert exc.failure_kind == "rate_limited"
        assert exc.submission_state == "submitted"

    def test_submission_failure_carries_its_own_decision(self):
        exc = SubmissionFailure("429 Too Many Requests",
                                failure_kind="rate_limited",
                                submission_state="submitted")
        assert exc.retry_safe is False
        assert exc.action == RetryAction.BACKOFF_IN_PLACE.value

    def test_plain_exception_without_context_reads_as_unknown(self):
        assert exception_context(RuntimeError("boom")) is None


class _PollingTool(BaseTool):
    """A fake paid tool: it submits, then trips a 429 while polling."""

    name = "test_polling_tool"
    version = "1.0.0"
    provider = "test-provider"

    def execute(self, inputs: dict) -> ToolResult:
        raise attach_failure_context(
            RuntimeError("429 Too Many Requests while polling the task"),
            failure_kind="rate_limited",
            submission_state="submitted",
        )


class _PreSubmitTool(BaseTool):
    """A fake paid tool that is refused before it reaches the provider."""

    name = "test_pre_submit_tool"
    version = "1.0.0"
    provider = "test-provider"

    def execute(self, inputs: dict) -> ToolResult:
        raise attach_failure_context(
            RuntimeError("429 Too Many Requests"),
            failure_kind="rate_limited",
            submission_state="not_submitted",
        )


class TestEndToEnd:
    """A submitted request that trips a 429 while polling must not be retried."""

    def test_submitted_poll_429_is_not_retry_safe(self, tmp_path, monkeypatch):
        from lib import events as events_module

        monkeypatch.setattr(events_module, "PROJECTS_DIR", tmp_path)
        project = tmp_path / "demo"
        project.mkdir()
        output = project / "assets" / "clip.mp4"

        with pytest.raises(RuntimeError):
            _PollingTool().execute({"output_path": str(output), "prompt": "x"})

        emitted = [
            json.loads(line)
            for line in (project / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        errors = [e for e in emitted if e.get("event") == "error"]
        assert errors, "the failure must be visible in the event stream"
        assert errors[0]["failure_kind"] == "rate_limited"
        assert errors[0]["submission_state"] == "submitted"
        assert errors[0]["retry_safe"] is False
        assert errors[0]["action"] == "backoff_in_place"

    def test_pre_submit_429_is_retry_safe(self, tmp_path, monkeypatch):
        from lib import events as events_module

        monkeypatch.setattr(events_module, "PROJECTS_DIR", tmp_path)
        project = tmp_path / "demo2"
        project.mkdir()
        output = project / "assets" / "clip.mp4"

        with pytest.raises(RuntimeError):
            _PreSubmitTool().execute({"output_path": str(output), "prompt": "x"})

        emitted = [
            json.loads(line)
            for line in (project / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        errors = [e for e in emitted if e.get("event") == "error"]
        assert errors[0]["failure_kind"] == "rate_limited"
        assert errors[0]["submission_state"] == "not_submitted"
        assert errors[0]["retry_safe"] is True

    def test_failed_result_carries_the_same_state_into_the_event(self, tmp_path, monkeypatch):
        from lib import events as events_module

        monkeypatch.setattr(events_module, "PROJECTS_DIR", tmp_path)
        project = tmp_path / "demo3"
        project.mkdir()
        output = project / "assets" / "clip.mp4"

        class _FailingTool(BaseTool):
            name = "test_failing_tool"
            version = "1.0.0"
            provider = "test-provider"

            def execute(self, inputs: dict) -> ToolResult:
                return ToolResult(success=False, error="429 Too Many Requests",
                                  failure_kind="rate_limited",
                                  submission_state="submitted")

        _FailingTool().execute({"output_path": str(output), "prompt": "x"})

        emitted = [
            json.loads(line)
            for line in (project / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        finishes = [e for e in emitted if e.get("event") == "finish"]
        assert finishes[0]["failure_kind"] == "rate_limited"
        assert finishes[0]["submission_state"] == "submitted"
        assert finishes[0]["retry_safe"] is False
