"""tools/qa/frame_sweep.py —— 机械抽帧清单扫描（成片轮 QA）。

用 ffmpeg 现场生成几秒测试片，验证扫描器能抓到：黑帧、空白底卡、缺失的音频段，
以及"正常片子不误报"。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools.qa.frame_sweep import sweep

pytestmark = pytest.mark.skipif(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0,
                                reason="ffmpeg 不可用")


def _make_video(path: Path, seconds: int = 2, source: str = "testsrc2",
                with_audio: bool = True) -> Path:
    """默认用有运动的测试图（纯色会被正确地判成"空白底卡"）。

    默认带一条静音音轨 —— 没有音轨的片子本来就该被判 blocker（另有一个测试专门覆盖这点）。
    """
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
           "-i", f"{source}=s=320x568:r=30:d={seconds}"]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r=16000:cl=mono:d={seconds}",
                "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)
    return path


def _make_video_with_black(path: Path, seconds: int = 3) -> Path:
    """前 1 秒黑，后 2 秒灰 —— 应该被抓成黑帧。"""
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=320x568:r=30:d=1",
                    "-f", "lavfi", "-i", "color=c=gray:s=320x568:r=30:d=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def test_clean_video_passes(tmp_path):
    video = _make_video(tmp_path / "clean.mp4", seconds=2)
    report = sweep(video, segments_path=None, cues_path=None, project_dir=tmp_path)
    assert report["verdict"] == "pass"
    assert report["black_frames"] == 0
    assert report["findings"] == []


def test_black_frame_is_detected(tmp_path):
    video = _make_video_with_black(tmp_path / "black.mp4")
    report = sweep(video, segments_path=None, cues_path=None, project_dir=tmp_path)
    assert report["verdict"] == "needs_fix"
    assert report["black_frames"] > 0
    assert any(f["check"] == "black_frames" for f in report["findings"])


def test_missing_audio_track_is_flagged(tmp_path):
    video = _make_video(tmp_path / "silent.mp4", seconds=1, with_audio=False)
    report = sweep(video, segments_path=None, cues_path=None, project_dir=tmp_path)
    assert any(f["check"] == "audio_track" for f in report["findings"])


def test_segment_not_in_render_is_flagged(tmp_path):
    """报告里给了音频段，但成片里没有对应声音 → 必须报 blocker。"""
    video = _make_video(tmp_path / "flat.mp4", seconds=2)
    seg = {"segments": [{"id": "s1", "start_seconds": 0.0, "duration_seconds": 1.0,
                         "path": "assets/audio/missing.mp3"}]}
    (tmp_path / "assets" / "audio").mkdir(parents=True, exist_ok=True)
    # 造一个与成片毫无关系的音频
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=880:duration=1", "-ac", "1", "-ar", "16000",
                    str(tmp_path / "assets" / "audio" / "missing.mp3")], check=True)
    (tmp_path / "segments.json").write_text(json.dumps(seg), encoding="utf-8")
    report = sweep(video, segments_path=tmp_path / "segments.json", cues_path=None,
                   project_dir=tmp_path)
    assert any(f["check"] in ("segment_not_in_render", "audio_sync") for f in report["findings"])


def test_cue_report_lists_every_cue(tmp_path):
    video = _make_video(tmp_path / "cue.mp4", seconds=2)
    cues = {"title-card": 0.5, "s1-hook": 1.0}
    (tmp_path / "cues.json").write_text(json.dumps(cues), encoding="utf-8")
    report = sweep(video, segments_path=None, cues_path=tmp_path / "cues.json", project_dir=tmp_path)
    assert len(report["cue_report"]) == 2
    assert {c["element"] for c in report["cue_report"]} == {"title-card", "s1-hook"}
