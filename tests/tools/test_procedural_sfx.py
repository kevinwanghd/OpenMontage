"""tools/audio/procedural_sfx.py —— 程序化音效生成器。"""
from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from tools.audio.procedural_sfx import RECIPES, _write, door, drip, tick

# 干净环境可能没装 ffmpeg —— 本文件的 _rms() 依赖它，没有就跳过（PR #155 AI 审查阻断项）
# 用 shutil.which 而不是 Unix 专有的 which 命令，保证 Windows 上也能收集测试。
pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg 不可用")


def _rms(path: Path) -> float:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le",
                          "-ar", "22050", "-ac", "1", "-"], capture_output=True).stdout
    samples = np.frombuffer(raw, dtype=np.float32)
    return float(np.sqrt((samples ** 2).mean())) if samples.size else 0.0


def test_every_recipe_produces_audio(tmp_path):
    for name, recipe in RECIPES.items():
        samples = recipe()
        assert samples.size > 0, f"{name} 没有产出音频"
        assert np.abs(samples).max() > 0.05, f"{name} 峰值过低，等于静音"


def test_door_has_the_declared_duration(tmp_path):
    samples = door()
    assert abs(len(samples) / 44100 - 1.1) < 0.05


def test_drip_a_and_b_differ_in_pitch():
    a, b = drip(820.0), drip(1180.0)
    spectrum_a = np.abs(np.fft.rfft(a[:8192]))
    spectrum_b = np.abs(np.fft.rfft(b[:8192]))
    peak_a = int(np.argmax(spectrum_a))
    peak_b = int(np.argmax(spectrum_b))
    assert peak_b > peak_a, "drip-b 的基频应该高于 drip-a"


def test_tick_contains_four_events():
    samples = tick()
    # 每 0.14 秒一记，共四记 → 能量峰值应不少于 4 个
    window = 44100 // 20
    energy = [float(np.sqrt((samples[i:i + window] ** 2).mean())) for i in range(0, len(samples), window)]
    loud = sum(1 for e in energy if e > 0.05)
    assert loud >= 4, f"tick 应该有四下咔哒，实际检测到 {loud}"


def test_write_produces_readable_wav(tmp_path):
    target = tmp_path / "x.wav"
    _write(target, door())
    with wave.open(str(target), "rb") as handle:
        assert handle.getnframes() > 0
        assert handle.getframerate() == 44100
    assert _rms(target) > 0.01