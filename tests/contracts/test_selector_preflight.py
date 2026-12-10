"""CARD-T14: a whole batch is validated once, before anything is paid for."""

from __future__ import annotations

import pytest

from lib.selector_preflight import (
    PreflightError,
    assert_runnable,
    preflight_calls,
)


class _Tool:
    input_schema = {
        "type": "object",
        "required": ["prompt"],
        "properties": {"prompt": {"type": "string"}},
    }

    def __init__(self, status="available", cost=0.25):
        self._status = status
        self._cost = cost

    def get_status(self):
        return self._status

    def estimate_cost(self, inputs):
        return self._cost


def test_a_schema_error_is_found_once_with_its_index():
    report = preflight_calls(
        "demo_tool",
        [{"prompt": "a"}, {"oops": 1}],
        tool=_Tool(),
    )
    assert report.runnable is False
    assert [item.index for item in report.blocked] == [1]
    assert "schema" in report.blocked[0].issues[0]


def test_an_unavailable_tool_blocks_the_whole_batch():
    report = preflight_calls("demo_tool", [{"prompt": "a"}], tool=_Tool(status="unavailable"))
    assert report.available is False
    assert report.runnable is False


def test_costs_are_summed_so_the_plan_can_refuse_before_spending():
    report = preflight_calls(
        "demo_tool", [{"prompt": "a"}, {"prompt": "b"}], tool=_Tool(cost=0.25)
    )
    assert report.to_dict()["estimated_cost_usd"] == 0.5


def test_assert_runnable_lists_every_blocking_issue():
    report = preflight_calls(
        "demo_tool",
        [{"oops": 1}, {"also": "wrong"}],
        tool=_Tool(),
    )
    with pytest.raises(PreflightError) as excinfo:
        assert_runnable(report)
    message = str(excinfo.value)
    assert "demo_tool" in message
    assert "call #0" in message and "call #1" in message


def test_a_clean_batch_passes():
    report = preflight_calls("demo_tool", [{"prompt": "a"}], tool=_Tool())
    assert report.runnable is True
    assert_runnable(report)