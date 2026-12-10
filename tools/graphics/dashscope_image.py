"""DashScope (Alibaba Cloud Bailian) image generation via Qwen-Image models.

Uses the DashScope-native multimodal-generation endpoint (NOT OpenAI-compatible
mode, which only supports /chat/completions and /embeddings). The response
contains a temporary image URL (valid ~24h) that must be downloaded separately.
"""

from __future__ import annotations

import os
import time

import requests
from pathlib import Path
from typing import Any, Optional

from lib.generation_jobs import ledger_for_artifact
from lib.retry_safety import (
    SubmissionState,
    may_resubmit,
    may_retry_in_place,
    scope_submission_state,
    submission_state_for_transport,
)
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


class DashscopeImage(BaseTool):
    name = "dashscope_image"
    version = "0.1.0"
    tier = ToolTier.GENERATE
    capability = "image_generation"
    provider = "dashscope"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    runtime = ToolRuntime.API

    dependencies = []
    install_instructions = (
        "Set DASHSCOPE_API_KEY to your Alibaba Cloud DashScope API key.\n"
        "  Get one at https://dashscope.aliyun.com/"
    )
    fallback = "grok_image"
    fallback_tools = ["grok_image", "openai_image", "flux_image", "recraft_image"]
    agent_skills = ["dashscope"]

    capabilities = ["generate_image", "text_to_image"]
    supports = {
        "multiple_outputs": True,
        "aspect_ratio": True,
        "resolution": True,
        "negative_prompt": True,
        "seed": True,
    }
    best_for = [
        "high-quality image generation with Qwen-Image models",
        "Chinese-language prompt understanding",
        "cost-effective image generation via Alibaba Cloud",
    ]
    not_good_for = ["offline generation", "image editing (use grok_image edit mode)"]

    input_schema = {
        "type": "object",
        "required": ["prompt"],
        "properties": {
            "prompt": {"type": "string"},
            "model": {
                "type": "string",
                "enum": [
                    "qwen-image-2.0-pro",
                    "qwen-image-max",
                    "wan2.7-image",
                    "z-image-turbo",
                ],
                "default": "qwen-image-2.0-pro",
            },
            "size": {
                "type": "string",
                "default": "1024*1024",
                "description": (
                    'Image size as "W*H" (asterisk separator, NOT "x"). '
                    'Examples: "1024*1024", "2048*2048", "2688*1536".'
                ),
            },
            "n": {"type": "integer", "default": 1, "minimum": 1, "maximum": 6},
            "negative_prompt": {
                "type": "string",
                "description": "Negative prompt (max 500 chars). Things to avoid in the image.",
            },
            "prompt_extend": {
                "type": "boolean",
                "default": True,
                "description": "Enable DashScope prompt auto-rewrite for better results.",
            },
            "watermark": {"type": "boolean", "default": False},
            "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
            "output_path": {"type": "string"},
        },
    }

    resource_profile = ResourceProfile(
        cpu_cores=1, ram_mb=512, vram_mb=0, disk_mb=100, network_required=True
    )
    retry_policy = RetryPolicy(
        max_retries=2, retryable_errors=["rate_limit", "timeout"]
    )
    idempotency_key_fields = [
        "prompt",
        "model",
        "size",
        "n",
        "negative_prompt",
        "seed",
        "prompt_extend",
        "watermark",
    ]
    side_effects = [
        "writes image file to output_path",
        "calls DashScope (Alibaba Cloud) image generation API",
    ]
    user_visible_verification = [
        "Inspect generated image for relevance and quality"
    ]

    #: A Token Plan subscription serves the same API on its own host; honour
    #: DASHSCOPE_BASE_URL so the plan key is billed against the plan, never
    #: silently against pay-as-you-go balance.
    ENDPOINT = (
        os.environ.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com").rstrip("/")
        + "/api/v1/services/aigc/multimodal-generation/generation"
    )

    def get_status(self) -> ToolStatus:
        if os.environ.get("DASHSCOPE_API_KEY"):
            return ToolStatus.AVAILABLE
        return ToolStatus.UNAVAILABLE

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        # Conservative per-image estimate; DashScope bills per image.
        # Check the DashScope console for actual pricing.
        n = int(inputs.get("n", 1))
        return n * 0.02

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        # A ledger is what makes `not_submitted` a claim rather than a guess;
        # without one every state collapses to `unknown` (CARD-T11 default).
        output_hint = inputs.get("output_path")
        scoped = bool(output_hint) and (
            ledger_for_artifact(Path(str(output_hint))) is not None
        )

        def _state(state: SubmissionState) -> str:
            return scope_submission_state(state, scoped=scoped).value

        api_key = os.environ.get("DASHSCOPE_API_KEY")
        if not api_key:
            return ToolResult(
                success=False,
                error="DASHSCOPE_API_KEY not set. " + self.install_instructions,
                submission_state=_state(SubmissionState.NOT_SUBMITTED),
            )

        import requests

        start = time.time()
        # Set once the provider answers: from then on the paid request exists,
        # so a later failure can never authorise a new submission.
        reached_provider = False
        try:
            payload = self._build_payload(inputs)
            response = self._request_with_retry(
                requests.post,
                self.ENDPOINT,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=180,
                resubmit=True,
            )
            reached_provider = True
            data = response.json()

            image_urls = self._extract_image_urls(data)
            if not image_urls:
                return ToolResult(
                    success=False,
                    error="DashScope returned no image URLs",
                    submission_state=_state(SubmissionState.SUBMITTED),
                )

            # DashScope bills per image and URLs expire ~24h; save every one.
            output_paths = self._resolve_output_paths(
                inputs.get("output_path", "dashscope_image.png"),
                count=len(image_urls),
            )
            for path, url in zip(output_paths, image_urls):
                download = self._request_with_retry(requests.get, url, timeout=120)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(download.content)

            usage = data.get("usage", {})
            n_generated = len(image_urls)

        except Exception as e:
            state = (
                SubmissionState.SUBMITTED
                if reached_provider
                else submission_state_for_transport(
                    exception=e,
                    status_code=getattr(getattr(e, "response", None), "status_code", None),
                )
            )
            return ToolResult(
                success=False,
                error=f"DashScope image generation failed: {self._safe_error(e)}",
                submission_state=_state(state),
            )

        return ToolResult(
            success=True,
            data={
                "provider": "dashscope",
                "model": payload["model"],
                "prompt": inputs["prompt"],
                "size": payload["parameters"]["size"],
                "output": str(output_paths[0]),
                "outputs": [str(p) for p in output_paths],
                "images_generated": n_generated,
                "usage": usage,
            },
            artifacts=[str(p) for p in output_paths],
            cost_usd=self.estimate_cost(inputs),
            duration_seconds=round(time.time() - start, 2),
            model=payload["model"],
        )

    @staticmethod
    def _extract_image_urls(data: dict[str, Any]) -> list[str]:
        """Collect image URLs from every choice whose finish_reason is "stop".

        Per Qwen Cloud docs, a multi-output task is SUCCEEDED if at least one
        image is generated; failed choices carry finish_reason != "stop" and
        must be skipped to avoid downloading partial/empty results.
        """
        urls: list[str] = []
        for choice in data.get("output", {}).get("choices", []):
            if choice.get("finish_reason") != "stop":
                continue
            for item in choice.get("message", {}).get("content", []):
                url = item.get("image")
                if url:
                    urls.append(url)
        return urls

    @staticmethod
    def _resolve_output_paths(base: str, count: int) -> list[Path]:
        """Derive distinct paths for `count` images. Single image keeps the
        base path unchanged; multiple images insert an index before the
        extension (foo.png -> foo_1.png, foo_2.png, ...)."""
        base_path = Path(base)
        if count <= 1:
            return [base_path]
        stem = base_path.stem
        suffix = base_path.suffix
        parent = base_path.parent
        return [parent / f"{stem}_{i}{suffix}" for i in range(1, count + 1)]

    def _build_payload(self, inputs: dict[str, Any]) -> dict[str, Any]:
        parameters: dict[str, Any] = {
            "size": inputs.get("size", "1024*1024"),
            "n": int(inputs.get("n", 1)),
            "prompt_extend": bool(inputs.get("prompt_extend", True)),
            "watermark": bool(inputs.get("watermark", False)),
        }
        if inputs.get("negative_prompt"):
            parameters["negative_prompt"] = inputs["negative_prompt"]
        if inputs.get("seed") is not None:
            parameters["seed"] = int(inputs["seed"])

        return {
            "model": inputs.get("model", "qwen-image-2.0-pro"),
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"text": inputs["prompt"]}],
                    }
                ]
            },
            "parameters": parameters,
        }

    _MAX_ATTEMPTS = 3

    @classmethod
    def _request_with_retry(cls, fn, *args, resubmit: bool = False, **kwargs):
        """Retry one HTTP call, but only as far as CARD-T11 allows.

        ``resubmit=True`` marks a call that creates a NEW paid submission: the
        gate (``lib.retry_safety``) then allows exactly one case, a rate limit
        the provider refused before taking the request. A lost response or a 5xx
        says nothing about billing, so it surfaces instead of quietly paying
        twice. ``resubmit=False`` repeats a call the provider already holds
        (a url download), which is in-place backoff and cannot double-pay.
        Validation and auth errors stay immediate.
        """
        # Force the exceptions submodule to load; a test (or a partial import)
        # may have left ``requests`` in sys.modules without ``.exceptions``.
        import requests.exceptions  # noqa: F401

        last: Optional[Exception] = None
        for attempt in range(cls._MAX_ATTEMPTS):
            try:
                response = fn(*args, **kwargs)
                response.raise_for_status()
                return response
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    requests.exceptions.HTTPError) as exc:
                last = exc
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if resubmit:
                    allowed = may_resubmit(
                        exception=exc, status_code=status,
                        attempts_used=attempt + 1, max_attempts=cls._MAX_ATTEMPTS,
                    )
                else:
                    allowed = may_retry_in_place(
                        exception=exc, status_code=status, task_accepted=True,
                        attempts_used=attempt + 1, max_attempts=cls._MAX_ATTEMPTS,
                    )
                if not allowed:
                    raise
            if attempt + 1 < cls._MAX_ATTEMPTS:
                time.sleep(2.0 * (attempt + 1))
        raise last

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        return str(exc).replace(
            os.environ.get("DASHSCOPE_API_KEY", ""), "[redacted]"
        )
