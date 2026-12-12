"""Per-provider cost extraction from the provider response body (CARD-T05, segment 2).

Segment 1 gave every paid tool a *declaration* (``tools/cost_reporting.py``).
This module is the other half of that promise: it reads the cost out of what
the provider actually returned -- a usage block, a character count, a credit
charge -- so the number in the event is the provider's own, not a guess.

Rules that matter more than the code:

* **Never fabricate.** No field, no number: the extractor returns ``None`` and
  the tool keeps its published-price estimate (or declares the cost
  unobservable, with a reason).
* **A provider-reported cost wins over an estimate.** The provider's own
  usage is closer to the invoice than a price table, so it replaces the
  estimate when both exist.
* **Tokens are not money until they are priced.** A token count becomes USD
  only through a published price; without one the extraction stays ``None``
  rather than inventing a rate.
* **Prices stay in the tool, quantities come from the provider.** The
  ``response_quantity`` route feeds the *billed* quantity a provider reports
  (images generated, seconds rendered, characters spoken) back into the tool's
  own ``estimate_cost``. No rate is duplicated here, so the two cannot drift.
* **A known zero is not an unknown.** A provider promotion or free tier that
  makes the call free is recorded as ``zero_cost`` with its basis, never as a
  silent ``0`` that reads like missing instrumentation.

The table below is the single source of truth for *where* each tool's real
cost comes from. ``tools/cost_coverage_audit.py`` reads it to decide whether a
paid tool can still emit the honest-unknown cost source.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

#: The cost source of a call whose cost came out of the provider response.
#: It is a *basis* (where the number came from), not an event ``cost_source``:
#: the event still says ``provider_reported`` because the number is real.
COST_SOURCE_PROVIDER_RESPONSE = "provider_response"

#: The ``cost_basis`` values written onto a result's data (and the event).
COST_BASIS_PROVIDER_RESPONSE = "provider_response"
COST_BASIS_PUBLISHED_PRICE = "published_price"
COST_BASIS_DECLARED_ZERO = "declared_zero"

#: The cost source of a call the provider charges nothing for (a promotion).
COST_SOURCE_ZERO_COST = "zero_cost"

#: The cost source of a call the provider never accepted (nothing billed).
COST_SOURCE_NOT_BILLED = "not_billed"

# --- published prices (USD) -------------------------------------------------
# Gemini bills input tokens, text output tokens and video output tokens at
# different rates; the numbers live here so the tool and the extractor cannot
# drift apart.
GEMINI_INPUT_USD_PER_MILLION = 1.50
GEMINI_OUTPUT_TEXT_USD_PER_MILLION = 9.00
GEMINI_OUTPUT_VIDEO_USD_PER_MILLION = 17.50

#: Volcengine bills Doubao Speech 2.0 per character.
DOUBAO_USD_PER_CHARACTER = 0.000015


@dataclass(frozen=True)
class TokenPrice:
    """A published USD price per million tokens."""

    input_per_million: float
    output_per_million: float
    #: Optional per-modality output rates (Gemini prices text and video output
    #: differently). ``(modality, usd per million)`` pairs.
    output_modality_rates: tuple[tuple[str, float], ...] = ()
    #: The rate applied to output tokens no modality claims.
    default_output_per_million: Optional[float] = None

    def usd(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        thought_tokens: int = 0,
        modality_tokens: tuple[tuple[str, int], ...] = (),
    ) -> float:
        """The USD cost of the given token counts."""
        cost = input_tokens * self.input_per_million
        classified = 0
        for modality, count in modality_tokens:
            rate = self._modality_rate(modality)
            cost += count * rate
            classified += count
        if classified > output_tokens:
            # The provider's own breakdown contradicts its total: refuse to
            # price a number we cannot trust.
            raise ValueError("modality token counts exceed the reported total")
        remaining = max(output_tokens - classified, 0)
        cost += remaining * self._output_rate()
        cost += thought_tokens * self._output_rate()
        return round(cost / 1_000_000, 6)

    def _modality_rate(self, modality: str) -> float:
        for name, rate in self.output_modality_rates:
            if name.strip().lower() == modality.strip().lower():
                return rate
        return self._output_rate()

    def _output_rate(self) -> float:
        if self.default_output_per_million is not None:
            return self.default_output_per_million
        return self.output_per_million


@dataclass(frozen=True)
class ExtractedCost:
    """One provider-reported cost, with the evidence it came from."""

    amount: float
    unit: str
    source: str
    basis: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderCostExtraction:
    """Where one tool's real cost comes from.

    ``extractor``
        The name of a built-in extractor in :data:`EXTRACTORS`.
    ``method``
        The name of a tool-owned method ``(payload, inputs) -> Optional[float]``
        -- for providers whose price depends on a table the tool owns.
    ``kind``
        ``response_usage`` (the default) reads the response body;
        ``known_zero`` marks a provider promotion that makes the call free.
    """

    tool: str
    kind: str = "response_usage"
    extractor: str = ""
    method: str = ""
    token_price: Optional[TokenPrice] = None
    #: The published USD price of one counted unit (a character, a credit).
    usd_per_unit: float = 0.0
    unit: str = "usd"
    basis: str = ""
    #: For ``response_quantity``: ``(usage_key, input_key)`` pairs. The value
    #: the provider billed is read from ``usage[usage_key]`` and written into
    #: ``inputs[input_key]`` before the tool prices the call.
    quantity_inputs: tuple[tuple[str, str], ...] = ()


# --- extractors -------------------------------------------------------------
def _token_count(value: Any) -> Optional[int]:
    """Read a token count, or None when the value is not a usable count.

    A fractional count is rejected: the providers report whole tokens, so a
    float means the payload is not what we think it is.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _usage_payload(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The usage mapping of a provider response, if it carries one."""
    usage = payload.get("usage")
    if isinstance(usage, dict) and usage:
        return usage
    usage = payload.get("usageMetadata")
    if isinstance(usage, dict) and usage:
        return usage
    return None


def extract_gemini_usage(
    payload: dict[str, Any], spec: ProviderCostExtraction
) -> Optional[ExtractedCost]:
    """The Gemini interactions usage block -> USD.

    Gemini reports ``total_input_tokens`` / ``total_output_tokens`` and may
    break the output down per modality (text output is priced below video
    output). A usage block without a complete token count is not priced, and
    a breakdown that contradicts the reported total is refused rather than
    guessed.
    """
    usage = _usage_payload(payload)
    if usage is None or spec.token_price is None:
        return None
    input_tokens = _token_count(usage.get("total_input_tokens"))
    output_tokens = _token_count(usage.get("total_output_tokens"))
    thought_tokens = _token_count(usage.get("total_thought_tokens", 0))
    if input_tokens is None or output_tokens is None or thought_tokens is None:
        return None
    input_breakdown = usage.get("input_tokens_by_modality")
    if input_breakdown is not None:
        if not isinstance(input_breakdown, list):
            return None
        classified_input = 0
        for item in input_breakdown:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("modality"), str)
                or not item["modality"].strip()
            ):
                return None
            count = _token_count(item.get("tokens"))
            if count is None:
                return None
            classified_input += count
        if classified_input > input_tokens:
            return None
    breakdown = usage.get("output_tokens_by_modality")
    modality_tokens: tuple[tuple[str, int], ...] = ()
    if breakdown is not None:
        if not isinstance(breakdown, list):
            return None
        pairs: list[tuple[str, int]] = []
        for item in breakdown:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("modality"), str)
                or not item["modality"].strip()
            ):
                return None
            count = _token_count(item.get("tokens"))
            if count is None:
                return None
            pairs.append((item["modality"], count))
        modality_tokens = tuple(pairs)
    try:
        amount = spec.token_price.usd(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            thought_tokens=thought_tokens,
            modality_tokens=modality_tokens,
        )
    except ValueError:
        return None
    if amount <= 0:
        return None
    return ExtractedCost(
        amount=amount,
        unit="usd",
        source=COST_SOURCE_PROVIDER_RESPONSE,
        basis=spec.basis or "provider-reported token usage",
        evidence={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thought_tokens": thought_tokens,
        },
    )


def extract_doubao_characters(
    payload: dict[str, Any], spec: ProviderCostExtraction
) -> Optional[ExtractedCost]:
    """Doubao Speech's ``usage.text_words`` -> USD per character.

    Volcengine bills Doubao Speech 2.0 per character and reports the count it
    billed; that count is the real one, not the length of the request.
    """
    usage = _usage_payload(payload)
    if usage is None:
        return None
    characters = usage.get("text_words")
    if isinstance(characters, bool) or not isinstance(characters, (int, float)):
        return None
    characters = int(characters)
    if characters <= 0:
        return None
    rate = spec.usd_per_unit
    if rate <= 0:
        # No published price: the count is real but the money is not.
        return None
    amount = round(characters * rate, 6)
    if amount <= 0:
        return None
    return ExtractedCost(
        amount=amount,
        unit="usd",
        source=COST_SOURCE_PROVIDER_RESPONSE,
        basis=spec.basis or "provider-reported character count",
        evidence={"characters": characters, "usd_per_character": rate},
    )


def extract_usage_quantity(
    payload: dict[str, Any],
    spec: ProviderCostExtraction,
    *,
    tool: Any = None,
    inputs: Optional[dict[str, Any]] = None,
) -> Optional[ExtractedCost]:
    """The quantity a provider says it billed, priced by the tool itself.

    Providers that bill per generated unit report the unit they charged for
    (``image_count``, ``duration``, ``total_seconds``). That count beats the
    count the request asked for: a provider that generated fewer images, or
    trimmed the clip, billed fewer units. The money still comes from the
    tool's published price, so no rate is duplicated in this table.
    """
    usage = _usage_payload(payload)
    if usage is None or not spec.quantity_inputs:
        return None
    merged = dict(inputs or {})
    evidence: dict[str, Any] = {}
    for usage_key, input_key in spec.quantity_inputs:
        if usage_key not in usage:
            continue
        value = usage[usage_key]
        if isinstance(value, str):
            value = value.strip()
            if not value:
                continue
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        elif value <= 0:
            continue
        merged[input_key] = value
        evidence[usage_key] = value
    if not evidence:
        return None
    estimate = getattr(tool, "estimate_cost", None)
    if not callable(estimate):
        return None
    try:
        amount = float(estimate(merged))
    except Exception:
        # A quote requirement or an unpriceable combination: the provider
        # reported a quantity but nobody published a price for it.
        return None
    if amount <= 0:
        return None
    return ExtractedCost(
        amount=round(amount, 6),
        unit="usd",
        source=COST_SOURCE_PROVIDER_RESPONSE,
        basis=spec.basis or "provider-reported billed quantity",
        evidence=evidence,
    )


#: The built-in extractors, keyed by name. Each takes ``(payload, spec)``;
#: ``extract_usage_quantity`` also takes the tool and the call inputs.
EXTRACTORS: dict[str, Callable[..., Optional[ExtractedCost]]] = {
    "gemini_usage": extract_gemini_usage,
    "doubao_characters": extract_doubao_characters,
    "usage_quantity": extract_usage_quantity,
}


@dataclass(frozen=True)
class ZeroCostBranch:
    """One branch of a tool that the provider charges nothing for.

    ``match`` maps an input key to the values that are free. A key absent from
    the call's inputs is resolved through the tool's schema default, so a
    caller who never named a model is matched against what the tool would have
    used. An empty ``match`` means every branch of the tool is free.

    The declaration is only honest while the tool agrees: the audit re-prices
    the branch with the tool's own ``estimate_cost`` and fails when it comes
    back non-zero.
    """

    tool: str
    basis: str
    match: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def matches(self, inputs: dict[str, Any], tool: Any = None) -> bool:
        for key, values in self.match:
            effective = _effective_input(key, inputs, tool)
            if effective is None or str(effective) not in values:
                return False
        return True


def _effective_input(key: str, inputs: dict[str, Any], tool: Any) -> Optional[str]:
    """The value the call really used: the input, else the schema default."""
    value = (inputs or {}).get(key)
    if value is None and tool is not None:
        schema = getattr(tool, "input_schema", None) or {}
        spec = (schema.get("properties") or {}).get(key) or {}
        value = spec.get("default")
    if value is None:
        return None
    return str(value)


# --- the per-tool registry --------------------------------------------------
#: Gemini Omni: input tokens, text output tokens and video output tokens are
#: billed at three different rates.
GEMINI_OMNI_EXTRACTION = ProviderCostExtraction(
    tool="gemini_omni_video",
    extractor="gemini_usage",
    token_price=TokenPrice(
        input_per_million=GEMINI_INPUT_USD_PER_MILLION,
        output_per_million=GEMINI_OUTPUT_VIDEO_USD_PER_MILLION,
        output_modality_rates=(("text", GEMINI_OUTPUT_TEXT_USD_PER_MILLION),),
        default_output_per_million=GEMINI_OUTPUT_VIDEO_USD_PER_MILLION,
    ),
    basis="provider-reported Gemini token usage at the published rates",
)

#: Doubao Speech 2.0 is billed per character.
DOUBAO_EXTRACTION = ProviderCostExtraction(
    tool="doubao_tts",
    extractor="doubao_characters",
    usd_per_unit=DOUBAO_USD_PER_CHARACTER,
    basis="provider-reported character count at the published per-character rate",
)

PROVIDER_COST_EXTRACTION: dict[str, ProviderCostExtraction] = {
    "gemini_omni_video": GEMINI_OMNI_EXTRACTION,
    "doubao_tts": DOUBAO_EXTRACTION,
    "seedance_ark": ProviderCostExtraction(
        tool="seedance_ark",
        method="_cost_from_task",
        basis="provider-reported completion tokens at the Ark CNY price table",
    ),
    # DashScope bills the units it generated, not the units that were asked
    # for: a request for 4 images that returned 3 is billed 3.
    "dashscope_image": ProviderCostExtraction(
        tool="dashscope_image",
        kind="response_quantity",
        extractor="usage_quantity",
        quantity_inputs=(("image_count", "n"),),
        basis="provider-reported image_count priced at the tool's per-image rate",
    ),
    "dashscope_video": ProviderCostExtraction(
        tool="dashscope_video",
        kind="response_quantity",
        extractor="usage_quantity",
        quantity_inputs=(
            ("duration", "duration_seconds"),
            ("video_duration", "duration_seconds"),
            ("resolution", "resolution"),
        ),
        basis="provider-reported billed seconds/resolution on the Bailian CNY sheet",
    ),
    "minimax_video": ProviderCostExtraction(
        tool="minimax_video",
        kind="response_quantity",
        extractor="usage_quantity",
        quantity_inputs=(("total_seconds", "duration"),),
        basis="provider-reported billed seconds at the tool's per-second rate",
    ),
}

#: Branches the provider charges nothing for. Each one is an explicit, named
#: zero -- the alternative is a `0` that reads as missing instrumentation.
ZERO_COST_BRANCHES: dict[str, tuple[ZeroCostBranch, ...]] = {
    "agnes_video": (
        ZeroCostBranch(
            tool="agnes_video",
            basis=(
                "both Agnes models are on a free provider promotion at the "
                "time of writing, so the call is charged 0 (list price "
                "$0.025/s flash, $0.005/s v2)"
            ),
        ),
    ),
    "zhipu_video": (
        ZeroCostBranch(
            tool="zhipu_video",
            basis=(
                "cogvideox-flash is BigModel's documented free tier: it spends "
                "account quota, not cash (cogvideox-2 / cogvideox-3 are priced)"
            ),
            match=(("model", ("cogvideox-flash",)),),
        ),
    ),
    "bailian_chat": (
        ZeroCostBranch(
            tool="bailian_chat",
            basis=(
                "DashScope free quota with 'stop when exhausted' enabled: the "
                "call never spills over into paid usage, so it costs no cash"
            ),
        ),
    ),
    "gemini_tts": (
        ZeroCostBranch(
            tool="gemini_tts",
            basis="listing the available voices is a free operation",
            match=(("operation", ("list_voices",)),),
        ),
    ),
}


def zero_cost_branches(tool_name: str) -> tuple[ZeroCostBranch, ...]:
    """The declared free branches of a tool (empty when none is free)."""
    return ZERO_COST_BRANCHES.get(tool_name, ())


def matching_zero_branch(
    tool_name: str, inputs: Optional[dict[str, Any]], tool: Any = None
) -> Optional[ZeroCostBranch]:
    """The free branch this call falls on, if the tool declared one."""
    for branch in zero_cost_branches(tool_name):
        if branch.matches(inputs or {}, tool):
            return branch
    return None


def extraction_for(tool_name: str) -> Optional[ProviderCostExtraction]:
    """The extraction entry of a tool, or None."""
    return PROVIDER_COST_EXTRACTION.get(tool_name)


def extract_provider_cost(
    tool_name: str,
    payload: Optional[dict[str, Any]],
    *,
    inputs: Optional[dict[str, Any]] = None,
    tool: Any = None,
) -> Optional[ExtractedCost]:
    """Read the real cost of one provider call out of its response body.

    Returns ``None`` when the provider reported nothing priceable -- the
    caller keeps its published-price estimate instead of inventing a number.
    """
    spec = PROVIDER_COST_EXTRACTION.get(tool_name)
    if spec is None:
        return None
    if not isinstance(payload, dict) or not payload:
        return None
    if spec.kind == "response_quantity":
        try:
            return extract_usage_quantity(
                payload, spec, tool=tool, inputs=inputs or {}
            )
        except Exception:
            # Extraction is observability: a malformed response must not
            # break the call that produced it.
            return None
    if spec.extractor:
        extractor = EXTRACTORS.get(spec.extractor)
        if extractor is None:
            return None
        try:
            return extractor(payload, spec)
        except Exception:
            # Extraction is observability: a malformed response must not
            # break the call that produced it.
            return None
    if spec.method:
        method = getattr(tool, spec.method, None) if tool is not None else None
        if not callable(method):
            return None
        try:
            amount = method(payload, inputs or {})
        except Exception:
            return None
        if amount is None:
            return None
        try:
            value = float(amount)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        return ExtractedCost(
            amount=round(value, 6),
            unit="usd",
            source=COST_SOURCE_PROVIDER_RESPONSE,
            basis=spec.basis or "provider-reported cost",
            evidence={},
        )
    return None


def apply_provider_cost(
    tool: Any,
    result: Any,
    *,
    inputs: Optional[dict[str, Any]] = None,
) -> Optional[ExtractedCost]:
    """Write the provider-reported cost of a finished call onto its result.

    A real cost replaces the tool's estimate; a declared free branch is
    recorded as ``zero_cost``. When the provider reported nothing priceable the
    result is left untouched -- the estimate (or the tool's own declaration)
    stands.
    """
    tool_name = getattr(tool, "name", "") or ""
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return None
    branch = matching_zero_branch(tool_name, inputs, tool)
    if branch is not None:
        if getattr(result, "success", True) is False:
            # A failed call is not a free call: its cost source is decided by
            # the failure, not by the promotion.
            return None
        data["cost_source"] = COST_SOURCE_ZERO_COST
        data["cost_basis"] = COST_BASIS_DECLARED_ZERO
        data["cost_evidence"] = {
            "amount": 0.0,
            "unit": "usd",
            "source": COST_SOURCE_ZERO_COST,
            "basis": branch.basis,
        }
        return None
    spec = PROVIDER_COST_EXTRACTION.get(tool_name)
    if spec is None:
        return None
    extracted = extract_provider_cost(
        tool_name, data, inputs=inputs, tool=tool
    )
    if extracted is None:
        return None
    result.cost_usd = extracted.amount
    data["cost_source"] = COST_SOURCE_PROVIDER_RESPONSE
    data["cost_basis"] = COST_BASIS_PROVIDER_RESPONSE
    data["cost_evidence"] = {
        "amount": extracted.amount,
        "unit": extracted.unit,
        "source": extracted.source,
        "basis": extracted.basis,
        **({"evidence": extracted.evidence} if extracted.evidence else {}),
    }
    return extracted
