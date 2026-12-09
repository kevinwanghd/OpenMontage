"""CARD-T01 — every tool has one explicit, valid billing classification.

The registry is the choke point: a newly added tool without an entry in
``tools/billing_models.py`` must fail registration rather than silently emit
``unreported`` cost events forever.
"""

from __future__ import annotations

import pytest

from tools.base_tool import BaseTool, ToolResult
from tools.billing_models import BILLING_MODELS, VALID_BILLING_MODELS
from tools.tool_registry import ToolRegistry


class _UnclassifiedTool(BaseTool):
    name = "test_unclassified_tool"
    billing_model = None

    def execute(self, params):
        return ToolResult(success=True, data={})


class _InvalidTool(BaseTool):
    name = "sora_video"
    billing_model = "unknown"

    def execute(self, params):
        return ToolResult(success=True, data={})


class _ExplicitWithoutSupportTool(BaseTool):
    name = "test_explicit_without_support"
    billing_model = "metered"
    ledger_managed = "explicit"
    submission_state_supported = False

    def execute(self, params):
        return ToolResult(success=True, data={})


class _MismatchedTool(BaseTool):
    name = "molica_video"
    billing_model = "metered"

    def execute(self, params):
        return ToolResult(success=True, data={})


class TestBillingMap:
    def test_every_value_is_valid(self):
        assert set(BILLING_MODELS.values()) <= VALID_BILLING_MODELS

    def test_map_has_no_empty_names(self):
        assert all(name.strip() for name in BILLING_MODELS)

    def test_discovered_tools_match_map_exactly(self):
        registry = ToolRegistry()
        registry.discover()
        assert set(registry._tools) == set(BILLING_MODELS)

    def test_free_public_apis_are_not_billed_per_call(self):
        for name in ("pexels_image", "pexels_video", "pixabay_image",
                     "pixabay_video", "pixabay_music", "freesound_music"):
            assert BILLING_MODELS[name] == "local", name

    def test_selectors_are_routers_not_billed_callers(self):
        for name in ("image_selector", "video_selector", "tts_selector",
                     "screen_capture_selector"):
            assert BILLING_MODELS[name] == "local", name


class TestRegistryEnforcement:
    def test_unclassified_tool_fails_registration(self):
        with pytest.raises(ValueError, match="no billing_model declaration"):
            ToolRegistry().register(_UnclassifiedTool())

    def test_invalid_value_fails_registration(self):
        with pytest.raises(ValueError, match="invalid billing_model"):
            ToolRegistry().register(_InvalidTool())

    def test_class_declaration_must_match_central_map(self):
        with pytest.raises(ValueError, match="central map says"):
            ToolRegistry().register(_MismatchedTool())

    def test_explicit_ledger_requires_submission_state_support(self):
        with pytest.raises(ValueError, match="submission_state_supported"):
            ToolRegistry().register(_ExplicitWithoutSupportTool())

    def test_every_paid_tool_supports_submission_state(self):
        registry = ToolRegistry()
        registry.discover()
        paid = [t for t in registry._tools.values()
                if t.billing_model in ("metered", "membership")]
        assert paid
        assert all(t.submission_state_supported for t in paid)

    def test_membership_tool_keeps_its_declaration(self):
        registry = ToolRegistry()
        registry.discover()
        assert registry._tools["molica_video"].billing_model == "membership"