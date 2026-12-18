"""Cost-reporting declarations for paid tools (CARD-T05, segment 1).

Every metered / membership tool must declare *how* its cost is observed:

``provider``
    The tool reports a per-call cost taken from the provider's published
    price or from provider-reported usage. ``ToolResult.cost_usd`` is the
    number; a zero here means the instrumentation is still missing.
``fixed``
    Subscription / membership gateway: one call always costs the same fixed
    charge, listed in ``MEMBERSHIP_FIXED_COSTS``. A membership call is never
    recorded as ``0`` -- a zero would tell the cost router "this provider is
    free" and hide the subscription spend.
``unavailable``
    The cost cannot be observed. The tool must say why (see
    ``COST_REPORTING_REASONS``): an enumerable exception, not a silent hole in
    the cost KPI.

The registry is the choke point, exactly like ``tools/billing_models.py``: a
paid tool without a declaration fails to register.

The tables are the single source of truth; a tool may repeat its declaration on
the class, but then the two must agree.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

#: The only accepted cost-reporting modes.
COST_REPORTING_MODES = frozenset({"provider", "fixed", "unavailable"})

#: The cost sources an event may carry. ``unreported`` is the honest unknown;
#: every other value says where the number (or the absence of one) comes from.
COST_SOURCE_VALUES = frozenset({
    "cache_hit",
    "membership",
    "provider_reported",
    "declared_unavailable",
    "zero_cost",
    "not_billed",
    "local",
    "unreported",
})

#: tool name -> cost-reporting mode. Every metered/membership tool has an
#: explicit entry; there is no implicit default.
COST_REPORTING: dict[str, str] = {
    # --- provider: the tool reports the provider's per-call cost ----------
    'agnes_video': 'provider',
    'atlas_3d': 'provider',
    'atlas_image': 'provider',
    'atlas_video': 'provider',
    'azure_stt': 'provider',
    'azure_tts': 'provider',
    'dashscope_image': 'provider',
    'dashscope_tts': 'provider',
    'dashscope_video': 'provider',
    'doubao_tts': 'provider',
    'elevenlabs_tts': 'provider',
    'fal_3d': 'provider',
    'fal_elevenlabs_music': 'provider',
    'fal_elevenlabs_tts': 'provider',
    'fish_audio_tts': 'provider',
    'flux_image': 'provider',
    'gemini_omni_fal': 'provider',
    'gemini_omni_video': 'provider',
    'google_imagen': 'provider',
    'google_music': 'provider',
    'google_tts': 'provider',
    'grok_image': 'provider',
    'grok_video': 'provider',
    'heygen_video': 'provider',
    'higgsfield_video': 'provider',
    'hunyuan_cloud_video': 'provider',
    'hunyuan_image': 'provider',
    'image_gen': 'provider',
    'inworld_tts': 'provider',
    'jimeng_video': 'provider',
    'kling_avatar': 'provider',
    'kling_lip_sync': 'provider',
    'kling_official_image': 'provider',
    'kling_official_video': 'provider',
    'kling_tts': 'provider',
    'kling_video': 'provider',
    'ltx_video_modal': 'provider',
    'minimax_fal_video': 'provider',
    'minimax_image': 'provider',
    'minimax_tts': 'provider',
    'minimax_video': 'provider',
    'music_gen': 'provider',
    'openai_image': 'provider',
    'openai_tts': 'provider',
    'recraft_image': 'provider',
    'runway_video': 'provider',
    'seedance_ark': 'provider',
    'seedance_replicate': 'provider',
    'seedance_video': 'provider',
    'seedream_image': 'provider',
    'sora_video': 'provider',
    'suno_music': 'provider',
    'veo_video': 'provider',
    'wan_replicate_video': 'provider',
    'zhipu_video': 'provider',
    # --- fixed: subscription/membership, one fixed charge per call -------
    'molica_video': 'fixed',
    # --- unavailable: cost not observable, reason required ---------------
    'atlas_refresh_image': 'unavailable',
    'bailian_chat': 'unavailable',
    'bfl_image': 'unavailable',
    'bria_fal_image': 'unavailable',
    'bria_image': 'unavailable',
    'cartesia_tts': 'unavailable',
    'dashscope_asr': 'unavailable',
    'elevenlabs_soundtrack': 'unavailable',
    'flux3_fal_image': 'unavailable',
    'flux3_replicate_image': 'unavailable',
    'flux3_video': 'unavailable',
    'gemini_fal_image': 'unavailable',
    'gemini_replicate_image': 'unavailable',
    'gemini_tts': 'unavailable',
    'grok_tts': 'unavailable',
    'h3_max_video': 'unavailable',
    'heygen_avatar': 'unavailable',
    'heygen_catalog_tts': 'unavailable',
    'heygen_tts': 'unavailable',
    'heygen_voice_convert': 'unavailable',
    'holopix_video': 'unavailable',
    'ideogram_fal_image': 'unavailable',
    'ideogram_image': 'unavailable',
    'ltx_api_video': 'unavailable',
    'mai_image': 'unavailable',
    'mai_tts': 'unavailable',
    'mistral_stt': 'unavailable',
    'mistral_tts': 'unavailable',
    'openai_fal_image': 'unavailable',
    'pixverse_video': 'unavailable',
    'realtime_audio': 'unavailable',
    'vidu_video': 'unavailable',
    'wan_atlas_video': 'unavailable',
    'wan_fal_video': 'unavailable',
}

#: Why a tool cannot report its cost. Required for every ``unavailable``
#: entry: an exception nobody can explain is indistinguishable from a bug.
COST_REPORTING_REASONS: dict[str, str] = {
    'atlas_refresh_image': (
        'Atlas image-refresh calls report no per-call price; the schema-media '
        'base class has no cost path.'
    ),
    'bailian_chat': (
        'Runs on the DashScope free quota with "stop when exhausted" enabled: '
        'no paid spill-over, so there is no per-call cash cost to report. The '
        'spend is tracked as tokens in the token ledger instead.'
    ),
    'bfl_image': (
        'FLUX 3 pricing needs a per-request quote; the tool reports no cost '
        'on the paid path.'
    ),
    'bria_fal_image': 'Bria-via-fal image calls report no per-call price.',
    'bria_image': 'Bria image calls report no per-call price.',
    'cartesia_tts': (
        'Cartesia prices by account plan; the tool reports no cost without a '
        'quote.'
    ),
    'dashscope_asr': (
        'DashScope ASR is priced per minute in the account console; the task '
        'response carries no cost field and the tool has no published rate, '
        'so the call is charged an unknown amount.'
    ),
    'elevenlabs_soundtrack': (
        'ElevenLabs soundtrack calls report no per-call price.'
    ),
    'flux3_fal_image': 'FLUX 3-via-fal image calls report no per-call price.',
    'flux3_replicate_image': (
        'FLUX 3-via-Replicate image calls report no per-call price.'
    ),
    'flux3_video': 'FLUX 3 video calls report no per-call price.',
    'gemini_fal_image': 'Gemini-via-fal image calls report no per-call price.',
    'gemini_replicate_image': (
        'Gemini-via-Replicate image calls report no per-call price.'
    ),
    'gemini_tts': (
        'Gemini TTS needs a current token-based price quote; the tool reports '
        'no cost without one.'
    ),
    'grok_tts': 'Grok TTS calls report no per-call price.',
    'h3_max_video': 'H3 Max video calls report no per-call price.',
    'heygen_avatar': (
        'HeyGen avatar pricing needs an account quote; the tool reports no '
        'cost without one.'
    ),
    'heygen_catalog_tts': (
        'HeyGen catalog TTS calls report no per-call price.'
    ),
    'heygen_tts': (
        'HeyGen voice pricing needs a current quote; the Turbo Free promotion '
        'ended 2026-11-30 and the response carries no cost field.'
    ),
    'heygen_voice_convert': (
        'HeyGen voice-convert calls report no per-call price.'
    ),
    'holopix_video': (
        'Membership compute points: the account exposes a balance, not a '
        'per-run charge, so the fixed cost of one call is not observable '
        '(account exhausted 2026-11).'
    ),
    'ideogram_fal_image': (
        'Ideogram-via-fal image calls report no per-call price.'
    ),
    'ideogram_image': (
        'Ideogram prices only through a dry-run quote; the tool reports no '
        'cost on the paid path.'
    ),
    'ltx_api_video': 'LTX API video calls report no per-call price.',
    'mai_image': 'MAI image calls report no per-call price.',
    'mai_tts': (
        'MAI Voice pricing depends on the Azure region/account; the tool '
        'reports no cost without a quote.'
    ),
    'mistral_stt': 'Mistral transcription calls report no per-call price.',
    'mistral_tts': 'Mistral TTS calls report no per-call price.',
    'openai_fal_image': (
        'OpenAI image-via-fal calls report no per-call price.'
    ),
    'pixverse_video': (
        "PixVerse prices per account plan; the per-second price table is empty "
        "until the plan's real unit price is recorded, and the response "
        "carries no cost field."
    ),
    'realtime_audio': 'Realtime audio calls report no per-call price.',
    'vidu_video': 'Vidu video calls report no per-call price.',
    'wan_atlas_video': 'Wan-via-Atlas video calls report no per-call price.',
    'wan_fal_video': 'Wan-via-fal video calls report no per-call price.',
}


@dataclass(frozen=True)
class FixedCost:
    """The fixed charge of one call on a membership / subscription gateway.

    ``amount`` is the charge in the gateway's own account unit (credits,
    compute points). It is always positive: a membership call is never free.

    The cash value is optional and operator-owned -- the site publishes no
    tariff, so the USD rate comes from the environment:

    ``usd_flat_env``
        a flat USD price per call (wins over the rate).
    ``usd_rate_env``
        the USD value of one account unit, multiplied by ``amount``.
    """

    amount: float
    unit: str
    basis: str
    usd_flat_env: str = ""
    usd_rate_env: str = ""

    def usd(self) -> Optional[float]:
        """Cash value of one call, or None when the account is unpriced."""
        return self.usd_for()

    def usd_for(self, amount: Optional[float] = None) -> Optional[float]:
        """Cash value of a charge of ``amount`` units, or None when unpriced."""
        value = self.amount if amount is None else float(amount)
        if self.usd_flat_env:
            raw = os.environ.get(self.usd_flat_env)
            if raw:
                try:
                    return float(raw)
                except ValueError:
                    pass
        if self.usd_rate_env:
            raw = os.environ.get(self.usd_rate_env)
            if raw:
                try:
                    return round(value * float(raw), 6)
                except ValueError:
                    pass
        return None


#: Membership / subscription tools and the fixed charge of one call.
MEMBERSHIP_FIXED_COSTS: dict[str, FixedCost] = {
    'molica_video': FixedCost(
        amount=105.0,
        unit='credits',
        basis=(
            'Minimum observed fast-queue charge: 105 credits (灵力) for one '
            '5s 480P wan30video run, measured in the account ledger '
            '2026-11-07. Per-model prices live in '
            'tools/video/molica_video.py (_MEASURED_MIN_CREDITS); this entry '
            'is the floor, so a recorded membership cost is never 0.'
        ),
        usd_flat_env='MOLICA_COST_USD_PER_VIDEO',
        usd_rate_env='MOLICA_USD_PER_CREDIT',
    ),
}


def fixed_cost_for(tool_name: str) -> Optional[FixedCost]:
    """The fixed-cost entry of a membership tool, or None."""
    return MEMBERSHIP_FIXED_COSTS.get(tool_name)


def cost_reporting_for(tool_name: str, declared: Optional[str] = None) -> Optional[str]:
    """Resolve a tool's cost-reporting mode.

    The class declaration wins; otherwise the central map answers. The
    fallback keeps a tool honest even when it is used without the registry
    (a direct instantiation must not silently lose its declaration).
    """
    if declared:
        return declared
    return COST_REPORTING.get(tool_name)


def cost_reporting_reason_for(tool_name: str, declared: str = "") -> str:
    """The reason a tool cannot report its cost (empty when it can)."""
    if declared.strip():
        return declared.strip()
    return COST_REPORTING_REASONS.get(tool_name, "")
