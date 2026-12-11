"""Shared fixtures for contract tests."""

from __future__ import annotations

import os

import pytest

from tools.tool_registry import ToolRegistry


@pytest.fixture()
def isolated_tool_registry(monkeypatch) -> ToolRegistry:
    """Provide a registry singleton replacement scoped to one test."""
    test_registry = ToolRegistry()
    monkeypatch.setattr("tools.tool_registry.registry", test_registry)
    return test_registry


@pytest.fixture(autouse=True)
def _clear_factory_context():
    """Keep the factory mark from leaking between tests.

    ``om factory`` / ``om agent-run`` set ``OM_FACTORY_CONTEXT`` for the whole
    process (T15b human guard). An in-process test caller would otherwise
    carry that mark into the next test and make every batch approval look
    like a daemon's.
    """
    previous = os.environ.get("OM_FACTORY_CONTEXT")
    yield
    if previous is None:
        os.environ.pop("OM_FACTORY_CONTEXT", None)
    else:
        os.environ["OM_FACTORY_CONTEXT"] = previous
