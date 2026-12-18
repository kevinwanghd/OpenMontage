"""MiniMax text-to-speech (speech-02-hd / speech-02-turbo).

Uses the MiniMax official T2A v2 endpoint with the existing MINIMAX_API_KEY
and MINIMAX_REGION (global -> api.minimax.io, cn -> api.minimaxi.com).
The response carries hex-encoded audio plus a sentence-level ``subtitle_file``
URL; sentence timings are downloaded and saved next to the audio as JSON.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)

logger = logging.getLogger(__name__)


class MiniMaxTTS(BaseTool):
    name = "minimax_tts"
    version = "0.1.0"
    tier = ToolTier.VOICE
    capability = "tts"
    provider = "minimax"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    runtime = ToolRuntime.API

    dependencies = ["env:MINIMAX_API_KEY"]
    install_instructions = (
        "Set MINIMAX_API_KEY to your MiniMax API key.\n"
        "  Get one at https://platform.minimax.io/user-center/basic-information/interface-key\n"
        "  Optionally set MINIMAX_REGION=global or cn."
    )
    fallback = "doubao_tts"
    fallback_tools = ["doubao_tts", "dashscope_tts", "piper_tts"]
    agent_skills = ["text-to-speech"]

    capabilities = [
        "text_to_speech",
        "voice_selection",
        "multilingual",
        "sentence_timestamps",
    ]
    supports = {
        "voice_cloning": False,
        "multilingual": True,
        "offline": False,
        "native_audio": True,
    }
    best_for = [
        "Mandarin narration via MiniMax speech-02 models",
        "direct MiniMax API voiceover when Doubao/DashScope keys are blocked",
        "sentence-level timing metadata for narration",
    ]
    not_good_for = [
        "fully offline production",
        "word-level timestamp output from the TTS API itself",
    ]

    input_schema = {
        "type": "object",
        "required": ["text"],
        "properties": {
            "text": {"type": "string", "description": "Text to convert to speech"},
            "voice_id": {
                "type": "string",
                "default": "male-qn-qingse",
                "description": "MiniMax voice_id, e.g. male-qn-qingse / female-shaonv",
            },
            "model": {
                "type": "string",
                "enum": ["speech-02-hd", "speech-02-turbo"],
                "default": "speech-02-hd",
            },
            "speed": {
                "type": "number",
                "description": "Voice speed, 0.5-2.0 (default 1.0).",
            },
            "speech_rate": {
                "type": "integer",
                "description": "Percent offset used by other TTS tools (+10 => speed 1.1). Ignored when speed is set.",
            },
            "vol": {"type": "number", "default": 1.0},
            "pitch": {"type": "number", "default": 0},
            "format": {"type": "string", "default": "mp3"},
            "sample_rate": {"type": "integer", "default": 24000},
            "bitrate": {"type": "integer", "default": 128000},
            "subtitle_enable": {"type": "boolean", "default": True},
            "output_path": {"type": "string"},
            "metadata_path": {"type": "string"},
        },
    }

    resource_profile = ResourceProfile(
        cpu_cores=1, ram_mb=256, vram_mb=0, disk_mb=50, network_required=True
    )
    retry_policy = RetryPolicy(
        max_retries=2, retryable_errors=["rate_limit", "timeout"]
    )
    idempotency_key_fields = [
        "text",
        "voice_id",
        "model",
        "speed",
        "speech_rate",
        "vol",
        "pitch",
    ]
    side_effects = [
        "writes audio file to output_path",
        "writes metadata/timing JSON next to the audio",
        "calls the MiniMax TTS API",
    ]
    user_visible_verification = [
        "Listen to generated audio for naturalness and pacing"
    ]

    REGION_BASE_URLS = {
        "global": "https://api.minimax.io",
        "global_en": "https://api.minimax.io",
        "cn": "https://api.minimaxi.com",
        "cn_zh": "https://api.minimaxi.com",
    }
    VALID_MODELS = ("speech-02-hd", "speech-02-turbo")
    DEFAULT_REGION = "global"
    DEFAULT_VOICE_ID = "male-qn-qingse"
    DEFAULT_MODEL = "speech-02-hd"

    def _region(self) -> str:
        region = os.environ.get("MINIMAX_REGION", self.DEFAULT_REGION).strip().lower()
        return region if region in self.REGION_BASE_URLS else self.DEFAULT_REGION

    def _base_url(self) -> str:
        override = os.environ.get("MINIMAX_BASE_URL", "").strip()
        if override:
            return override.rstrip("/")
        return self.REGION_BASE_URLS[self._region()]

    def get_status(self) -> ToolStatus:
        if os.environ.get("MINIMAX_API_KEY"):
            return ToolStatus.AVAILABLE
        return ToolStatus.UNAVAILABLE

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        # Conservative per-character estimate (same order as Doubao TTS);
        # MiniMax bills characters on the account and the response also
        # reports usage_characters.
        return round(len(inputs.get("text", "")) * 0.000015, 4)

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        api_key = os.environ.get("MINIMAX_API_KEY")
        if not api_key:
            return ToolResult(
                success=False,
                error="MINIMAX_API_KEY not set. " + self.install_instructions,
            )

        import requests

        from tools.analysis.audio_probe import probe_duration

        start = time.time()
        output_path = Path(inputs.get("output_path", "minimax_tts.mp3"))
        metadata_path = Path(
            inputs.get("metadata_path")
            or output_path.with_suffix(output_path.suffix + ".json")
        )

        try:
            payload = self._build_payload(inputs)
            response = requests.post(
                f"{self._base_url()}/v1/t2a_v2",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=(10, 120),
            )
            if response.status_code != 200:
                return ToolResult(
                    success=False,
                    error=(
                        f"MiniMax TTS failed: HTTP {response.status_code}: "
                        f"{self._safe_error_text(response.text)[:300]}"
                    ),
                )
            data = response.json()
            base_resp = data.get("base_resp") or {}
            if base_resp.get("status_code") not in (0, None):
                return ToolResult(
                    success=False,
                    error=(
                        "MiniMax TTS failed: "
                        f"code {base_resp.get('status_code')}: "
                        f"{base_resp.get('status_msg')}"
                    ),
                )

            audio_hex = (data.get("data") or {}).get("audio")
            if not audio_hex:
                return ToolResult(
                    success=False, error="MiniMax TTS returned no audio payload",
                )

            output_path.parent.mkdir(parents=True, exist_ok=True)
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(bytes.fromhex(audio_hex))

            subtitle_file = (data.get("data") or {}).get("subtitle_file")
            sentences = self._fetch_subtitle(requests, subtitle_file)
            extra_info = data.get("extra_info") or {}
            audio_duration = probe_duration(output_path)
            if not audio_duration:
                ms = extra_info.get("audio_length")
                audio_duration = (ms / 1000.0) if isinstance(ms, (int, float)) else None

            metadata = {
                "provider": "minimax",
                "model": payload["model"],
                "voice_id": payload["voice_setting"]["voice_id"],
                "speed": payload["voice_setting"]["speed"],
                "text": inputs["text"],
                "extra_info": extra_info,
                "subtitle_file": subtitle_file,
                "sentences": sentences,
                "audio_duration_seconds": (
                    round(audio_duration, 2) if audio_duration else None
                ),
            }
            metadata_path.write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        except Exception as e:  # network / decode / IO
            logger.warning("MiniMax TTS request failed: %s", self._safe_error(e))
            return ToolResult(
                success=False,
                error=f"MiniMax TTS failed: {self._safe_error(e)}",
            )

        return ToolResult(
            success=True,
            data={
                "provider": "minimax",
                "model": payload["model"],
                "voice_id": payload["voice_setting"]["voice_id"],
                "speed": payload["voice_setting"]["speed"],
                "text_length": len(inputs["text"]),
                "audio_duration_seconds": (
                    round(audio_duration, 2) if audio_duration else None
                ),
                "output": str(output_path),
                "metadata_path": str(metadata_path),
                "subtitle_file": subtitle_file,
                "sentences": sentences,
                "usage_characters": extra_info.get("usage_characters"),
            },
            artifacts=[str(output_path), str(metadata_path)],
            cost_usd=self.estimate_cost(inputs),
            duration_seconds=round(time.time() - start, 2),
            model=payload["model"],
        )

    def _build_payload(self, inputs: dict[str, Any]) -> dict[str, Any]:
        speed = inputs.get("speed")
        if speed is None:
            rate = inputs.get("speech_rate")
            speed = 1.0 + (float(rate) / 100.0) if rate is not None else 1.0
        speed = max(0.5, min(2.0, float(speed)))
        model = inputs.get("model", self.DEFAULT_MODEL)
        if model not in self.VALID_MODELS:
            raise ValueError(
                f"Unsupported MiniMax TTS model '{model}'. "
                f"Valid models: {', '.join(self.VALID_MODELS)}"
            )
        body: dict[str, Any] = {
            "model": model,
            "text": inputs["text"],
            "stream": False,
            "voice_setting": {
                "voice_id": inputs.get("voice_id", self.DEFAULT_VOICE_ID),
                "speed": speed,
                "vol": float(inputs.get("vol", 1.0)),
                "pitch": int(round(float(inputs.get("pitch", 0)))),
            },
            "audio_setting": {
                "sample_rate": int(inputs.get("sample_rate", 24000)),
                "bitrate": int(inputs.get("bitrate", 128000)),
                "format": inputs.get("format", "mp3"),
                "channel": 1,
            },
            "subtitle_enable": bool(inputs.get("subtitle_enable", True)),
        }
        return body

    @staticmethod
    def _fetch_subtitle(requests_module: Any, url: str | None) -> list[dict]:
        if not url:
            return []
        try:
            resp = requests_module.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            return data if isinstance(data, list) else []
        except Exception as exc:
            logger.warning(
                "MiniMax TTS subtitle fetch failed (%s); continuing without sentences",
                type(exc).__name__,
            )
            return []

    def _safe_error_text(self, text: str) -> str:
        key = os.environ.get("MINIMAX_API_KEY", "")
        return text.replace(key, "[redacted]") if key else text

    def _safe_error(self, exc: Exception) -> str:
        return self._safe_error_text(str(exc))