"""CARD-T05 segment 2 — per-provider cost extraction from response bodies.

The rules under test: a real usage block becomes the provider-reported cost,
a broken or missing block yields *nothing* (never a fabricated number), a
promotion is a *known zero*, and a refused call is *not billed* rather than
*unreported*. Fixtures only -- no paid API is called.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.base_tool import (  # noqa: E402
    ToolResult,
    ToolRuntime,
    _cost_source,
)
from tools.provider_cost_extraction import (  # noqa: E402
    DOUBAO_EXTRACTION,
    GEMINI_OMNI_EXTRACTION,
    PROVIDER_COST_EXTRACTION,
    TokenPrice,
    apply_provider_cost,
    extract_doubao_characters,
    extract_gemini_usage,
    extract_provider_cost,
)

FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "cost"


def fixture(tool_name: str) -> dict:
    return json.loads((FIXTURE_DIR / f"{tool_name}.json").read_text(encoding="utf-8"))


# --- gemini -----------------------------------------------------------------
class TestGeminiExtraction:
    def test_usage_block_prices_input_and_video_output(self):
        payload = fixture("gemini_omni_video")["response"]
        usage = payload["usage"]
        # input at $1.50/M, text output at $9.00/M, video output and thought
        # tokens at $17.50/M.
        expected = (
            usage["total_input_tokens"] * 1.50
            + 120 * 9.00
            + 780 * 17.50
            + usage["total_thought_tokens"] * 17.50
        ) / 1_000_000
        extracted = extract_provider_cost("gemini_omni_video", payload)
        assert extracted is not None
        assert extracted.amount == pytest.approx(expected)
        assert extracted.source == "provider_response"
        assert extracted.evidence["input_tokens"] == usage["total_input_tokens"]

    def test_text_output_is_priced_below_video_output(self):
        payload = {
            "usage": {
                "total_input_tokens": 1_000,
                "total_output_tokens": 1_000,
                "total_thought_tokens": 0,
                "output_tokens_by_modality": [{"modality": "text", "tokens": 1_000}],
            }
        }
        extracted = extract_gemini_usage(payload, GEMINI_OMNI_EXTRACTION)
        assert extracted is not None
        # 1k input at $1.50/M + 1k text output at $9.00/M.
        assert extracted.amount == pytest.approx((1_000 * 1.50 + 1_000 * 9.00) / 1_000_000)

    def test_mixed_modality_remainder_uses_the_video_rate(self):
        payload = {
            "usage": {
                "total_input_tokens": 0,
                "total_output_tokens": 1_000,
                "total_thought_tokens": 0,
                "output_tokens_by_modality": [{"modality": "text", "tokens": 400}],
            }
        }
        extracted = extract_gemini_usage(payload, GEMINI_OMNI_EXTRACTION)
        assert extracted is not None
        assert extracted.amount == pytest.approx(
            (400 * 9.00 + 600 * 17.50) / 1_000_000
        )

    def test_modality_breakdown_exceeding_the_total_is_refused(self):
        payload = {
            "usage": {
                "total_input_tokens": 0,
                "total_output_tokens": 100,
                "total_thought_tokens": 0,
                "output_tokens_by_modality": [{"modality": "video", "tokens": 200}],
            }
        }
        assert extract_gemini_usage(payload, GEMINI_OMNI_EXTRACTION) is None

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"usage": {}},
            {"usage": "not-a-mapping"},
            {"usage": {"total_input_tokens": 10}},  # output missing
            {"usage": {"total_input_tokens": 10, "total_output_tokens": 1.5}},  # fractional
            {"usage": {"total_input_tokens": -1, "total_output_tokens": 2, "total_thought_tokens": 0}},
            {"usage": {"total_input_tokens": 0, "total_output_tokens": 0, "total_thought_tokens": 0}},  # $0 -> not a finding
            {"usage": {"total_input_tokens": 5, "total_output_tokens": 5, "total_thought_tokens": 0,
                       "output_tokens_by_modality": "junk"}},
        ],
    )
    def test_no_priceable_usage_yields_nothing(self, payload):
        assert extract_gemini_usage(payload, GEMINI_OMNI_EXTRACTION) is None


# --- doubao -----------------------------------------------------------------
class TestDoubaoExtraction:
    def test_billed_character_count_becomes_usd(self):
        payload = fixture("doubao_tts")["response"]
        extracted = extract_provider_cost("doubao_tts", payload)
        assert extracted is not None
        assert extracted.amount == pytest.approx(40 * 0.000015)
        assert extracted.evidence["characters"] == 40

    @pytest.mark.parametrize(
        "usage",
        [
            None,
            {},
            {"text_words": True},      # a bool is not a count
            {"text_words": "40"},      # a string is not a count
            {"text_words": 0},
            {"text_words": -5},
        ],
    )
    def test_unusable_usage_yields_nothing(self, usage):
        payload = {"usage": usage} if usage is not None else {}
        assert extract_doubao_characters(payload, DOUBAO_EXTRACTION) is None

    def test_count_without_a_published_price_is_not_money(self):
        spec = SimpleNamespace(**{**DOUBAO_EXTRACTION.__dict__, "usd_per_unit": 0.0})
        assert extract_doubao_characters({"usage": {"text_words": 40}}, spec) is None


# --- tool-method extraction (seedance ark) ----------------------------------
class TestMethodExtraction:
    def test_tool_owned_price_table_is_used(self):
        calls = []

        class _Tool:
            def _cost_from_task(self, payload, inputs):
                calls.append((payload, inputs))
                return 0.42

        payload = fixture("seedance_ark")["response"]
        extracted = extract_provider_cost(
            "seedance_ark", payload, inputs={"duration": 5}, tool=_Tool()
        )
        assert extracted is not None
        assert extracted.amount == pytest.approx(0.42)
        assert calls == [(payload, {"duration": 5})]

    @pytest.mark.parametrize("amount", [None, 0, 0.0, -1, "not-a-number"])
    def test_unusable_method_result_yields_nothing(self, amount):
        class _Tool:
            def _cost_from_task(self, payload, inputs):
                return amount

        assert extract_provider_cost(
            "seedance_ark", {"usage": {}}, tool=_Tool()
        ) is None

    def test_raising_method_is_swallowed(self):
        class _Tool:
            def _cost_from_task(self, payload, inputs):
                raise RuntimeError("price table exploded")

        assert extract_provider_cost(
            "seedance_ark", {"usage": {}}, tool=_Tool()
        ) is None

    def test_tool_without_the_method_yields_nothing(self):
        assert extract_provider_cost("seedance_ark", {"usage": {}}, tool=None) is None


# --- apply: writing the found cost onto the result ---------------------------
class TestApplyProviderCost:
    def test_provider_usage_replaces_the_estimate(self):
        payload = fixture("gemini_omni_video")["response"]
        result = ToolResult(
            success=True,
            cost_usd=1.23,  # the tool's own estimate
            data=dict(payload),
        )
        tool = SimpleNamespace(name="gemini_omni_video")
        extracted = apply_provider_cost(tool, result, inputs={})
        assert extracted is not None
        assert result.cost_usd == pytest.approx(extracted.amount)
        assert result.cost_usd != 1.23
        assert result.data["cost_source"] == "provider_response"
        assert result.data["cost_evidence"]["basis"]

    def test_unpriceable_response_leaves_the_estimate_in_place(self):
        result = ToolResult(success=True, cost_usd=0.9, data={"usage": {}})
        tool = SimpleNamespace(name="gemini_omni_video")
        assert apply_provider_cost(tool, result, inputs={}) is None
        assert result.cost_usd == 0.9
        assert "cost_source" not in result.data

    def test_promotion_records_a_known_zero_not_a_silence(self):
        result = ToolResult(success=True, cost_usd=0.0, data={})
        tool = SimpleNamespace(name="agnes_video")
        apply_provider_cost(tool, result, inputs={})
        assert result.data["cost_source"] == "zero_cost"
        assert result.data["cost_evidence"]["basis"]  # the promotion is named

    def test_a_failed_call_is_not_recorded_as_free(self):
        result = ToolResult(success=False, error="provider error", data={})
        tool = SimpleNamespace(name="agnes_video")
        apply_provider_cost(tool, result, inputs={})
        assert "cost_source" not in result.data

    def test_tool_without_an_extraction_spec_is_untouched(self):
        result = ToolResult(success=True, cost_usd=0.5, data={"usage": {"tokens": 1}})
        tool = SimpleNamespace(name="some_other_tool")
        assert apply_provider_cost(tool, result, inputs={}) is None
        assert "cost_source" not in result.data

    def test_result_without_a_mapping_data_is_ignored(self):
        result = ToolResult(success=True)
        result.data = None
        tool = SimpleNamespace(name="gemini_omni_video")
        assert apply_provider_cost(tool, result, inputs={}) is None


# --- cost_source contract for the new values ---------------------------------
class TestCostSourceNewValues:
    class _Paid:
        name = "some_other_tool"
        cost_reporting = None
        billing_model = "metered"
        runtime = ToolRuntime.API

    def test_declared_zero_cost_beats_the_honest_default(self):
        result = ToolResult(success=True, cost_usd=0.0, data={"cost_source": "zero_cost"})
        assert _cost_source(self._Paid(), result, 0.0) == "zero_cost"

    def test_declared_not_billed_is_honoured(self):
        result = ToolResult(success=False, data={"cost_source": "not_billed"})
        assert _cost_source(self._Paid(), result, None) == "not_billed"

    def test_a_garbage_declaration_falls_through(self):
        result = ToolResult(success=True, cost_usd=0.0, data={"cost_source": "probably_fine"})
        assert _cost_source(self._Paid(), result, 0.0) == "unreported"

    def test_a_refused_request_is_not_billed_not_unreported(self):
        for kind in ("auth", "invalid_input", "rate_limited", "quota_exhausted"):
            assert _cost_source(self._Paid(), None, None, kind) == "not_billed"

    def test_a_timeout_stays_unreported(self):
        # The provider may have taken the money before the link died.
        for kind in ("timeout", "connection", "provider_error", "unknown"):
            assert _cost_source(self._Paid(), None, None, kind) == "unreported"

    def test_membership_fixed_wins_over_a_declaration(self):
        class _Fixed:
            name = "molica_video"
            cost_reporting = None
            billing_model = "membership"
            runtime = ToolRuntime.API

        result = ToolResult(success=True, data={"cost_source": "zero_cost"})
        assert _cost_source(_Fixed(), result, None) == "membership"


# --- the extraction table itself ---------------------------------------------
class TestExtractionTable:
    def test_every_spec_names_a_real_route(self):
        from tools.provider_cost_extraction import EXTRACTORS

        for name, spec in PROVIDER_COST_EXTRACTION.items():
            assert spec.tool == name, name
            if spec.kind == "known_zero":
                assert spec.basis, name
            else:
                assert bool(spec.extractor) ^ bool(spec.method), name
                if spec.extractor:
                    assert spec.extractor in EXTRACTORS, name

    def test_fixtures_exist_for_every_response_usage_spec(self):
        for name, spec in PROVIDER_COST_EXTRACTION.items():
            if spec.kind == "response_usage" and spec.extractor:
                assert (FIXTURE_DIR / f"{name}.json").is_file(), name

    def test_token_price_refuses_a_contradictory_breakdown(self):
        price = TokenPrice(input_per_million=1.0, output_per_million=2.0)
        with pytest.raises(ValueError):
            price.usd(output_tokens=10, modality_tokens=(("text", 20),))
