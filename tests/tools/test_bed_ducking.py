"""tools/audio/bed_ducking.py —— 按旁白时间轴生成带 ducking 的音乐床。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.audio.bed_ducking import build

pytestmark = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
                                reason="ffmpeg 不可用")


def _tone(path: Path, seconds: int = 3) -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"sine=frequency=440:duration={seconds}", "-ac", "1", "-ar", "44100",
                    str(path)], check=True)
    return path


def test_build_creates_a_bed_long_enough_for_the_timeline(tmp_path):
    segments = {"segments": [
        {"id": "s1", "start_seconds": 0.0, "duration_seconds": 2.0, "text": "a"},
        {"id": "s2", "start_seconds": 2.2, "duration_seconds": 2.0, "text": "b"},
    ]}
    seg_file = tmp_path / "segments.json"
    seg_file.write_text(json.dumps(segments), encoding="utf-8")
    source = _tone(tmp_path / "tone.wav", seconds=1)
    out = tmp_path / "bed.mp3"
    info = build(seg_file, source, out)
    assert out.is_file()
    assert info["duration_seconds"] > 4.0, "床长必须覆盖整条时间轴"
    assert info["segments"] == 2


def test_build_ignores_a_stale_raw_file(tmp_path):
    segments = {"segments": [{"id": "s1", "start_seconds": 0.0, "duration_seconds": 1.0, "text": "a"}]}
    seg_file = tmp_path / "segments.json"
    seg_file.write_text(json.dumps(segments), encoding="utf-8")
    source = _tone(tmp_path / "tone.wav", seconds=1)
    out = tmp_path / "bed.mp3"
    build(seg_file, source, out)
    assert not (out.parent / "_bed_raw.wav").exists(), "中间文件必须清掉"
