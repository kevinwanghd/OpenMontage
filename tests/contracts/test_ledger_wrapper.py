"""CARD-T02 — metered tools open a submission ledger around the paid call.

The wrapper is the enforcement point: a tool that declares ``metered`` cannot
make a paid call without first recording the intent, and a timeout cannot be
mistaken for a safe retry.
"""

from __future__ import annotations

import json

import pytest

from lib.generation_jobs import DuplicateSubmission, UnresolvedUnknown
from tools.base_tool import BaseTool, ToolResult, ToolRuntime


class _PaidTool(BaseTool):
    name = "test_paid_ledger_tool"
    provider = "test_provider"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def execute(self, inputs):
        return ToolResult(success=True, data={"ok": True})


class _PaidFailure(BaseTool):
    name = "test_paid_failure_tool"
    provider = "test_provider"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def execute(self, inputs):
        raise TimeoutError("provider timed out")


class _PaidAuthFailure(BaseTool):
    name = "test_paid_auth_tool"
    provider = "test_provider"
    runtime = ToolRuntime.API
    billing_model = "metered"

    def execute(self, inputs):
        return ToolResult(success=False, error="401 Unauthorized")


class _LocalTool(BaseTool):
    name = "test_local_ledger_tool"
    runtime = ToolRuntime.LOCAL
    billing_model = "local"

    def execute(self, inputs):
        return ToolResult(success=True, data={})


def _project(tmp_path):
    (tmp_path / "proj" / "artifacts").mkdir(parents=True)
    return tmp_path / "proj" / "artifacts" / "out.png"


def _records(tmp_path):
    path = tmp_path / "proj" / "artifacts" / "generation_jobs.json"
    return json.loads(path.read_text(encoding="utf-8"))


class TestPaidWrapper:
    def test_success_records_and_completes(self, tmp_path):
        out = _project(tmp_path)
        result = _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
        assert result.success is True
        records = _records(tmp_path)
        assert len(records) == 1
        assert records[0]["state"] == "completed"

    def test_duplicate_paid_call_is_refused(self, tmp_path):
        out = _project(tmp_path)
        _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})
        with pytest.raises(DuplicateSubmission):
            _PaidTool().execute({"output_path": str(out), "prompt": "a cat"})

    def test_timeout_becomes_unknown_and_blocks_retry(self, tmp_path):
        out = _project(tmp_path)
        with pytest.raises(TimeoutError):
            _PaidFailure().execute({"output_path": str(out), "prompt": "a cat"})
        records = _records(tmp_path)
        assert records[0]["state"] == "unknown"
        with pytest.raises(UnresolvedUnknown):
            _PaidFailure().execute({"output_path": str(out), "prompt": "a cat"})

    def test_pre_submit_failure_is_retryable(self, tmp_path):
        out = _project(tmp_path)
        result = _PaidAuthFailure().execute({"output_path": str(out), "prompt": "a cat"})
        assert result.success is False
        records = _records(tmp_path)
        assert records[0]["state"] == "failed"
        # A different prompt is a new request; the failed one does not block.
        _PaidTool().execute({"output_path": str(out), "prompt": "a dog"})

    def test_local_tool_writes_no_ledger(self, tmp_path):
        out = _project(tmp_path)
        _LocalTool().execute({"output_path": str(out)})
        assert not (tmp_path / "proj" / "artifacts" / "generation_jobs.json").exists()

    def test_unscoped_paid_call_writes_no_ledger(self, tmp_path):
        result = _PaidTool().execute({"prompt": "a cat"})
        assert result.success is True
        assert not (tmp_path / "proj" / "artifacts" / "generation_jobs.json").exists()