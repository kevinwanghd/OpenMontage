"""Token ledger — token usage is recorded, aggregated, and never fabricated.

CARD-T05: the ledger answers "how many tokens did this project spend, on
which provider/model/stage?". A provider that reports no usage must not turn
into a row of zeros.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import lib.events as events  # noqa: E402
from lib.token_ledger import (  # noqa: E402
    TOKEN_LEDGER_FILENAME,
    aggregate_token_usage,
    parse_usage,
    read_token_usage,
    record_token_usage,
)


class TestParseUsage:
    def test_openai_compatible_payload(self):
        usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        assert parse_usage(usage) == (10, 2, 12, True)

    def test_vendor_payload(self):
        usage = {"input_tokens": 7, "output_tokens": 3}
        assert parse_usage(usage) == (7, 3, 10, True)

    def test_missing_payload_is_not_zero(self):
        assert parse_usage({}) == (None, None, None, False)
        assert parse_usage(None) == (None, None, None, False)
        assert parse_usage("nonsense") == (None, None, None, False)

    def test_unusable_values_are_not_counts(self):
        assert parse_usage({"prompt_tokens": "many"}) == (None, None, None, False)

    def test_negative_counts_are_rejected(self):
        assert parse_usage({"prompt_tokens": -5}) == (None, None, None, False)


class TestLedgerRecording:
    def test_records_and_aggregates_by_project(self, tmp_path):
        projects = tmp_path / "projects"
        (projects / "alpha").mkdir(parents=True)
        (projects / "beta").mkdir(parents=True)

        record_token_usage(
            provider="bailian",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            project="alpha",
            stage="script",
            tool="bailian_chat",
            projects_dir=projects,
        )
        record_token_usage(
            provider="bailian",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
            project="alpha",
            stage="assets",
            tool="bailian_chat",
            projects_dir=projects,
        )
        record_token_usage(
            provider="bailian",
            model="qwen-mt-lite",
            usage={"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            project="beta",
            stage="script",
            tool="bailian_chat",
            projects_dir=projects,
        )

        alpha = aggregate_token_usage(project="alpha", projects_dir=projects)
        assert alpha["calls"] == 2
        assert alpha["total_tokens"] == 180
        assert alpha["input_tokens"] == 150
        assert alpha["output_tokens"] == 30
        assert alpha["by_stage"]["script"]["total_tokens"] == 120
        assert alpha["by_model"]["qwen3.7-plus"]["calls"] == 2

        everything = aggregate_token_usage(projects_dir=projects)
        assert everything["calls"] == 3
        assert everything["total_tokens"] == 186
        assert everything["by_project"]["alpha"]["total_tokens"] == 180
        assert everything["by_project"]["beta"]["total_tokens"] == 6

    def test_unknown_usage_is_recorded_without_fabricated_tokens(self, tmp_path):
        projects = tmp_path / "projects"
        (projects / "alpha").mkdir(parents=True)

        row = record_token_usage(
            provider="bailian",
            model="qwen3.7-plus",
            usage={},
            project="alpha",
            stage="script",
            tool="bailian_chat",
            projects_dir=projects,
        )
        assert row is not None
        assert row.usage_reported is False
        assert row.input_tokens is None
        assert row.output_tokens is None
        assert row.total_tokens is None

        summary = aggregate_token_usage(project="alpha", projects_dir=projects)
        assert summary["calls"] == 1
        assert summary["calls_without_usage"] == 1
        # The point: no fake zeros are summed in as if they were real usage.
        assert summary["total_tokens"] == 0
        assert summary["input_tokens"] == 0
        assert summary["output_tokens"] == 0
        assert summary["by_stage"]["script"]["calls_without_usage"] == 1

    def test_rows_land_in_the_project_workspace(self, tmp_path):
        projects = tmp_path / "projects"
        (projects / "alpha").mkdir(parents=True)
        record_token_usage(
            provider="bailian",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 1, "completion_tokens": 1},
            project="alpha",
            projects_dir=projects,
        )
        ledger = projects / "alpha" / TOKEN_LEDGER_FILENAME
        assert ledger.is_file()
        payload = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
        assert payload["project"] == "alpha"
        assert payload["total_tokens"] == 2

    def test_unattributed_calls_go_to_the_unscoped_ledger(self, tmp_path):
        projects = tmp_path / "projects"
        projects.mkdir(parents=True)
        row = record_token_usage(
            provider="bailian",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 3, "completion_tokens": 1},
            projects_dir=projects,
        )
        assert row is not None
        assert row.project == ""
        assert (projects / "tokens_unscoped.jsonl").is_file()

    def test_malformed_lines_are_skipped(self, tmp_path):
        projects = tmp_path / "projects"
        (projects / "alpha").mkdir(parents=True)
        ledger = projects / "alpha" / TOKEN_LEDGER_FILENAME
        ledger.write_text("not json\n", encoding="utf-8")
        record_token_usage(
            provider="bailian",
            model="m",
            usage={"prompt_tokens": 2, "completion_tokens": 1},
            project="alpha",
            projects_dir=projects,
        )
        rows = read_token_usage(project="alpha", projects_dir=projects)
        assert len(rows) == 1


class TestBailianWiring:
    def test_bailian_records_the_provider_usage(self, tmp_path, monkeypatch):
        import lib.token_ledger as token_ledger

        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setattr(token_ledger, "PROJECTS_DIR", tmp_path)
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")

        class _FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [
                        {"message": {"content": "收到"}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 3,
                        "total_tokens": 14,
                    },
                }

        monkeypatch.setattr(
            "requests.post", lambda *a, **k: _FakeResponse()
        )

        from tools.text.bailian_chat import BailianChat

        project = tmp_path / "demo"
        project.mkdir()
        result = BailianChat().execute(
            {
                "task": "summarize",
                "prompt": "hello",
                "output_path": str(project / "out.txt"),
                "stage": "script",
            }
        )
        assert result.success is True

        summary = aggregate_token_usage(project="demo", projects_dir=tmp_path)
        assert summary["calls"] == 1
        assert summary["total_tokens"] == 14
        assert summary["by_provider"]["bailian"]["total_tokens"] == 14
        assert summary["by_model"]["qwen3.7-plus"]["total_tokens"] == 14
        assert summary["by_stage"]["script"]["total_tokens"] == 14

    def test_an_unattributed_call_is_still_recorded(self, tmp_path, monkeypatch):
        """Tokens were spent: a call without a project goes to the unscoped ledger."""
        import lib.token_ledger as token_ledger

        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setattr(token_ledger, "PROJECTS_DIR", tmp_path)
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")

        class _FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [
                        {"message": {"content": "收到"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 1},
                }

        monkeypatch.setattr("requests.post", lambda *a, **k: _FakeResponse())

        from tools.text.bailian_chat import BailianChat

        result = BailianChat().execute({"task": "summarize", "prompt": "hi"})
        assert result.success is True

        unscoped = tmp_path / "tokens_unscoped.jsonl"
        assert unscoped.is_file()
        payload = json.loads(unscoped.read_text(encoding="utf-8").splitlines()[0])
        assert payload["project"] == ""
        assert payload["total_tokens"] == 5
        assert payload["stage"] == "unknown"

    def test_a_project_dir_input_attributes_the_call(self, tmp_path, monkeypatch):
        import lib.token_ledger as token_ledger

        monkeypatch.setattr(events, "PROJECTS_DIR", tmp_path)
        monkeypatch.setattr(token_ledger, "PROJECTS_DIR", tmp_path)
        monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")

        class _FakeResponse:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [
                        {"message": {"content": "收到"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 2},
                }

        monkeypatch.setattr("requests.post", lambda *a, **k: _FakeResponse())

        from tools.text.bailian_chat import BailianChat

        project = tmp_path / "demo"
        project.mkdir()
        BailianChat().execute(
            {
                "task": "summarize",
                "prompt": "hi",
                "project_dir": str(project),
                "stage": "script",
            }
        )
        summary = aggregate_token_usage(project="demo", projects_dir=tmp_path)
        assert summary["calls"] == 1
        assert summary["total_tokens"] == 10
        assert summary["by_stage"]["script"]["total_tokens"] == 10
