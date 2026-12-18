"""Unit tests for the MiniMax TTS provider (tools/audio/minimax_tts.py).

The real API is never called: ``requests.post`` / ``requests.get`` are patched
and ``probe_duration`` is stubbed. Covers registry + billing/cost declarations,
status gating, region routing, request payload mapping (including the integer
pitch contract), output/metadata writing, error redaction, and subtitle
fail-soft behaviour.
"""

from __future__ import annotations

import json

import pytest
import requests

from tools.audio.minimax_tts import MiniMaxTTS
from tools.base_tool import ToolStatus
from tools.billing_models import BILLING_MODELS
from tools.cost_reporting import COST_REPORTING
from tools.tool_registry import ToolRegistry


class _FakeResponse:
    def __init__(
        self,
        *,
        json_data=None,
        status_code: int = 200,
        text: str = "",
    ) -> None:
        self._json = json_data or {}
        self.status_code = status_code
        self.text = text

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json


@pytest.fixture(autouse=True)
def _isolate_minimax_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    monkeypatch.delenv("MINIMAX_REGION", raising=False)
    monkeypatch.delenv("MINIMAX_BASE_URL", raising=False)


def _success_body(
    *,
    audio_bytes: bytes = b"MP3DATA",
    subtitle_file: str | None = "https://cdn.example/titles.json",
    extra_info: dict | None = None,
) -> dict:
    return {
        "base_resp": {"status_code": 0, "status_msg": "success"},
        "data": {
            "audio": audio_bytes.hex(),
            "subtitle_file": subtitle_file,
        },
        "extra_info": extra_info or {"audio_length": 14712, "usage_characters": 4},
    }


def test_registry_billing_and_cost_contracts() -> None:
    registry = ToolRegistry()
    registry.discover()

    tool = registry.get("minimax_tts")
    assert tool is not None
    assert tool.provider == "minimax"
    assert tool.capability == "tts"
    assert tool.input_schema["properties"]["model"]["enum"] == [
        "speech-02-hd",
        "speech-02-turbo",
    ]
    assert BILLING_MODELS["minimax_tts"] == "metered"
    assert COST_REPORTING["minimax_tts"] == "provider"


def test_status_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MiniMaxTTS().get_status() == ToolStatus.UNAVAILABLE

    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    assert MiniMaxTTS().get_status() == ToolStatus.AVAILABLE


@pytest.mark.parametrize(
    ("region", "expected"),
    [
        ("global", "https://api.minimax.io"),
        ("global_en", "https://api.minimax.io"),
        ("cn", "https://api.minimaxi.com"),
        ("cn_zh", "https://api.minimaxi.com"),
        ("unknown", "https://api.minimax.io"),
    ],
)
def test_region_routes_to_official_endpoint(
    monkeypatch: pytest.MonkeyPatch, region: str, expected: str
) -> None:
    monkeypatch.setenv("MINIMAX_REGION", region)
    assert MiniMaxTTS()._base_url() == expected


def test_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINIMAX_BASE_URL", "https://proxy.example.com/")
    assert MiniMaxTTS()._base_url() == "https://proxy.example.com"


def test_build_payload_defaults_and_speed_mapping() -> None:
    tool = MiniMaxTTS()

    payload = tool._build_payload({"text": "你好"})
    assert payload["model"] == "speech-02-hd"
    assert payload["voice_setting"] == {
        "voice_id": "male-qn-qingse",
        "speed": 1.0,
        "vol": 1.0,
        "pitch": 0,
    }
    assert isinstance(payload["voice_setting"]["pitch"], int)
    assert payload["audio_setting"] == {
        "sample_rate": 24000,
        "bitrate": 128000,
        "format": "mp3",
        "channel": 1,
    }
    assert payload["subtitle_enable"] is True

    # speech_rate is the percent offset used by the other TTS tools.
    assert tool._build_payload({"text": "x", "speech_rate": 10})["voice_setting"]["speed"] == pytest.approx(1.1)
    # explicit speed wins over speech_rate
    assert tool._build_payload({"text": "x", "speed": 0.76, "speech_rate": 50})["voice_setting"]["speed"] == pytest.approx(0.76)
    # clamped to MiniMax's supported range
    assert tool._build_payload({"text": "x", "speed": 9})["voice_setting"]["speed"] == 2.0
    assert tool._build_payload({"text": "x", "speed": 0.1})["voice_setting"]["speed"] == 0.5
    # pitch is sent as an integer (MiniMax rejects float pitch with code 2013)
    pitch = tool._build_payload({"text": "x", "pitch": 0.6})["voice_setting"]["pitch"]
    assert pitch == 1 and isinstance(pitch, int)


def test_unsupported_model_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    result = MiniMaxTTS().execute(
        {"text": "你好", "model": "speech-99", "output_path": str(tmp_path / "a.mp3")}
    )
    assert result.success is False
    assert "Unsupported MiniMax TTS model" in result.error


def test_execute_writes_audio_and_sentence_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setenv("MINIMAX_REGION", "cn")
    monkeypatch.setattr("tools.analysis.audio_probe.probe_duration", lambda _p: 1.5)
    calls: dict = {}

    def fake_post(url, *, headers, json, timeout):
        calls.update(url=url, headers=headers, payload=json, timeout=timeout)
        return _FakeResponse(json_data=_success_body())

    def fake_get(url, *, timeout):
        calls["subtitle_url"] = url
        calls["subtitle_timeout"] = timeout
        return _FakeResponse(
            json_data=[
                {"text": "你好章鱼", "time_begin": 0, "time_end": 1500}
            ]
        )

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)

    out = tmp_path / "voice.mp3"
    result = MiniMaxTTS().execute(
        {
            "text": "你好章鱼",
            "voice_id": "male-qn-qingse",
            "speed": 0.76,
            "output_path": str(out),
        }
    )

    assert result.success, result.error
    assert calls["url"] == "https://api.minimaxi.com/v1/t2a_v2"
    assert calls["headers"]["Authorization"] == "Bearer test-minimax-key"
    assert calls["payload"]["voice_setting"]["speed"] == pytest.approx(0.76)
    assert calls["payload"]["voice_setting"]["pitch"] == 0
    assert calls["timeout"] == (10, 120)
    assert calls["subtitle_url"] == "https://cdn.example/titles.json"
    assert calls["subtitle_timeout"] == 30

    assert out.read_bytes() == b"MP3DATA"
    meta = json.loads((tmp_path / "voice.mp3.json").read_text(encoding="utf-8"))
    assert meta["provider"] == "minimax"
    assert meta["model"] == "speech-02-hd"
    assert meta["voice_id"] == "male-qn-qingse"
    assert meta["speed"] == pytest.approx(0.76)
    assert meta["audio_duration_seconds"] == 1.5
    assert meta["sentences"] == [{"text": "你好章鱼", "time_begin": 0, "time_end": 1500}]

    assert result.data["voice_id"] == "male-qn-qingse"
    assert result.data["model"] == "speech-02-hd"
    assert result.data["audio_duration_seconds"] == 1.5
    assert result.data["usage_characters"] == 4
    assert result.data["sentences"][0]["text"] == "你好章鱼"
    assert result.cost_usd == pytest.approx(round(4 * 0.000015, 4))
    assert result.model == "speech-02-hd"
    assert str(out) in result.artifacts


def test_duration_falls_back_to_extra_info(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setattr("tools.analysis.audio_probe.probe_duration", lambda _p: None)
    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **k: _FakeResponse(json_data=_success_body(subtitle_file=None)),
    )
    out = tmp_path / "voice.mp3"
    result = MiniMaxTTS().execute({"text": "你好", "output_path": str(out)})
    assert result.success, result.error
    assert result.data["audio_duration_seconds"] == 14.71
    assert result.data["sentences"] == []


def test_http_error_redacts_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    fixture_key = "-".join(["sk", "minimax", "redaction-fixture"])
    monkeypatch.setenv("MINIMAX_API_KEY", fixture_key)
    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **k: _FakeResponse(
            status_code=401, text=f"Unauthorized key {fixture_key}"
        ),
    )
    result = MiniMaxTTS().execute(
        {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
    )
    assert result.success is False
    assert fixture_key not in result.error
    assert "[redacted]" in result.error
    assert "HTTP 401" in result.error


def test_base_resp_error_is_returned(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **k: _FakeResponse(
            json_data={
                "base_resp": {"status_code": 2013, "status_msg": "invalid pitch"},
                "data": {},
            }
        ),
    )
    result = MiniMaxTTS().execute(
        {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
    )
    assert result.success is False
    assert "code 2013" in result.error
    assert "invalid pitch" in result.error


def test_missing_audio_payload_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **k: _FakeResponse(
            json_data={"base_resp": {"status_code": 0}, "data": {}}
        ),
    )
    result = MiniMaxTTS().execute(
        {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
    )
    assert result.success is False
    assert "no audio payload" in result.error


def test_subtitle_failure_is_fail_soft_and_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setattr("tools.analysis.audio_probe.probe_duration", lambda _p: 1.0)
    monkeypatch.setattr(
        requests,
        "post",
        lambda *a, **k: _FakeResponse(json_data=_success_body()),
    )

    def broken_get(*_a, **_k):
        raise requests.ConnectionError("subtitle CDN unreachable")

    monkeypatch.setattr(requests, "get", broken_get)

    with caplog.at_level("WARNING"):
        result = MiniMaxTTS().execute(
            {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
        )

    assert result.success, result.error
    assert result.data["sentences"] == []
    assert "subtitle fetch failed" in caplog.text


def test_network_exception_is_wrapped_and_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")

    def broken_post(*_a, **_k):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "post", broken_post)

    with caplog.at_level("WARNING"):
        result = MiniMaxTTS().execute(
            {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
        )

    assert result.success is False
    assert "MiniMax TTS failed: timed out" in result.error
    assert "MiniMax TTS request failed" in caplog.text


def test_execute_without_key_fails_before_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    def fail_if_called(*_a, **_k):
        raise AssertionError("network should not be touched without a key")

    monkeypatch.setattr(requests, "post", fail_if_called)
    result = MiniMaxTTS().execute(
        {"text": "你好", "output_path": str(tmp_path / "voice.mp3")}
    )
    assert result.success is False
    assert "MINIMAX_API_KEY not set" in result.error