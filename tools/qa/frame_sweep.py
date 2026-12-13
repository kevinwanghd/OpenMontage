"""Mechanical frame-sweep QA for rendered video (the render round of the two-round gate).

Covers the render-layer failures that are mechanical to detect: black frames,
blank background cards, scene-boundary glitches, cues that never fired, and
audio/segment drift. It never judges content quality - that is the independent
QA agent's job (see skills/meta/qa-gate.md).

Usage as a tool:
    FrameSweep().execute({
        "video_path": "projects/p/renders/final.mp4",
        "segments_path": "projects/p/artifacts/segments_x.json",   # optional
        "cues_path": "projects/p/artifacts/cue_map_x.json",        # optional
        "output_path": "projects/p/artifacts/qa_sweep_final.json",  # optional
    })

Usage as a CLI:
    python tools/qa/frame_sweep.py <video> [--segments ...] [--cues ...] [--out ...]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any, Optional

import numpy as np

import sys
from pathlib import Path as _Path

sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ResumeSupport,
    ToolResult,
    ToolStability,
    ToolTier,
)

DARK_LUMA = 8.0          # below this a frame counts as black
BLANK_LUMA = 150.0       # bright enough to be a paper/flat card
BLANK_VARIANCE = 12.0    # local variance below this = flat background
BLANK_MIN_FRAMES = 3     # consecutive flat frames to report
BOUNDARY_PAD = 0.5       # seconds around a boundary to inspect
CUE_WINDOW = 0.4         # seconds around a cue to inspect
CUE_CHANGE_RATIO = 0.0004  # fraction of pixels that must change for a cue to count as fired
SYNC_TOLERANCE = 0.05    # seconds
SYNC_PEAK_MIN = 0.25     # below this the segment is considered absent from the render


class FrameSweep(BaseTool):
    name = "frame_sweep"
    version = "0.1.0"
    tier = ToolTier.ANALYZE
    capability = "analysis"
    provider = "local"
    stability = ToolStability.PRODUCTION
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.DETERMINISTIC

    dependencies = ["cmd:ffmpeg", "cmd:ffprobe", "python:numpy"]
    install_instructions = (
        "ffmpeg + ffprobe must be on PATH; pip install numpy"
    )
    # The two-round workflow (and the brief template) lives in
    # skills/meta/qa-gate.md - this tool is only its mechanical half.
    agent_skills = ["ffmpeg", "video-toolkit"]

    capabilities = ["black_frame_detection", "blank_card_detection", "cue_verification", "audio_sync_check"]

    input_schema = {
        "type": "object",
        "required": ["video_path"],
        "properties": {
            "video_path": {"type": "string", "description": "Rendered video to sweep"},
            "segments_path": {"type": "string", "description": "segments_*.json with the narration timeline"},
            "cues_path": {"type": "string", "description": "cue_map_*.json with element entrance times"},
            "output_path": {"type": "string", "description": "Where to write the JSON report"},
            "project_dir": {"type": "string", "description": "Project root (defaults to the video's parent's parent)"},
            "fps": {"type": "number", "default": 30},
        },
    }

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        video = Path(inputs["video_path"])
        if not video.is_file():
            return ToolResult(success=False, error=f"video not found: {video}")
        project_dir = Path(inputs.get("project_dir") or video.resolve().parents[1])
        try:
            report = sweep(
                video,
                segments_path=Path(inputs["segments_path"]) if inputs.get("segments_path") else None,
                cues_path=Path(inputs["cues_path"]) if inputs.get("cues_path") else None,
                project_dir=project_dir,
                fps=float(inputs.get("fps", 30)),
            )
        except Exception as exc:
            return ToolResult(success=False, error=f"{type(exc).__name__}: {exc}")

        out = Path(inputs["output_path"]) if inputs.get("output_path") else \
            project_dir / "artifacts" / f"qa_sweep_{video.stem}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        blockers = [f for f in report["findings"] if f["level"] == "blocker"]
        return ToolResult(
            success=not blockers,
            error=None if not blockers else f"{len(blockers)} blocker(s) found",
            data={"report_path": str(out), "verdict": report["verdict"], "report": report},
        )


# ── helpers ─────────────────────────────────────────────────────────────

def _probe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,size",
         "-show_entries", "stream=codec_name,width,height,r_frame_rate",
         "-of", "json", str(path)],
        capture_output=True, text=True).stdout
    return json.loads(out)


def _gray_frames(path: Path, width: int = 120) -> tuple[np.ndarray, dict[str, Any]]:
    info = _probe(path)
    video = next(s for s in info["streams"] if s.get("codec_name") == "h264")
    height = int(width * video["height"] / video["width"])
    # -y matters: without it ffmpeg keeps a stale file and the sweep compares against the wrong render.
    raw = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf", f"scale={width}:{height}",
         "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        capture_output=True).stdout
    frames = np.frombuffer(raw, dtype=np.uint8).reshape(-1, height, width).astype(np.float32)
    return frames, info


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as handle:
        data = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        return data, handle.getframerate()


def _load(path: Optional[Path]) -> Optional[dict[str, Any]]:
    if path is None:
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def sweep(video: Path, *, segments_path: Optional[Path] = None,
          cues_path: Optional[Path] = None, project_dir: Path, fps: float = 30.0) -> dict[str, Any]:
    frames, info = _gray_frames(video)
    count = len(frames)
    mean = frames.mean(axis=(1, 2))
    variance = frames.var(axis=(1, 2))
    duration = float(info["format"]["duration"])
    findings: list[dict[str, Any]] = []

    # 1) black frames
    dark = [i for i in range(count) if mean[i] < DARK_LUMA]
    if dark:
        findings.append({
            "level": "blocker", "check": "black_frames",
            "detail": f"{len(dark)} 帧平均亮度<{DARK_LUMA}（近全黑），首帧时刻 "
                      f"{[round(i / fps, 2) for i in dark[:10]]}",
        })

    # 2) blank background cards
    runs, run = [], []
    for i in range(count):
        if mean[i] > BLANK_LUMA and variance[i] < BLANK_VARIANCE:
            run.append(i)
        else:
            if len(run) >= BLANK_MIN_FRAMES:
                runs.append(run)
            run = []
    if len(run) >= BLANK_MIN_FRAMES:
        runs.append(run)
    runs = [r for r in runs if r[0] / fps > 2.0]
    if runs:
        findings.append({
            "level": "blocker", "check": "blank_background_cards",
            "detail": f"{len(runs)} 段纯背景空画面：" +
                      "; ".join(f"{r[0] / fps:.2f}s~{r[-1] / fps:.2f}s({len(r)}帧)" for r in runs[:8]),
        })

    segments_doc = _load(segments_path)
    segments = (segments_doc or {}).get("segments", [])
    silent = (segments_doc or {}).get("silent_sections", [])

    # 3) scene boundaries
    boundaries = [round(s["start_seconds"], 2) for s in segments[1:]] + \
                 [round(s["start_seconds"], 2) for s in silent]
    issues = []
    for boundary in boundaries:
        lo = max(0, int((boundary - 0.3) * fps))
        hi = min(count, int((boundary + 0.7) * fps))
        bad = [i for i in range(lo, hi)
               if mean[i] < DARK_LUMA or (mean[i] > BLANK_LUMA and variance[i] < BLANK_VARIANCE)]
        if bad:
            issues.append(f"{boundary}s 附近有 {len(bad)} 帧异常（{round(bad[0] / fps, 2)}s 起）")
    if issues:
        findings.append({"level": "blocker", "check": "scene_boundaries", "detail": "; ".join(issues)})

    # 4) cues fired?
    cue_report = []
    cues = _load(cues_path) or {}
    for element, cue_time in sorted(cues.items(), key=lambda kv: kv[1]):
        index = int(cue_time * fps)
        lo, hi = max(0, index - int(CUE_WINDOW * fps)), min(count - 1, index + int(CUE_WINDOW * fps))
        changed = float((np.abs(frames[hi] - frames[lo]) > 12).mean())
        fired = changed > CUE_CHANGE_RATIO
        cue_report.append({"element": element, "cue": cue_time,
                           "changed_px_ratio": round(changed, 5), "fired": fired})
        if not fired:
            findings.append({
                "level": "suggestion", "check": "cue_not_visible",
                "detail": f"{element} @ {cue_time}s 前后 {CUE_WINDOW}s 画面无显著变化"
                          f"（变化像素占比 {changed:.5f}），可能未按 cue 触发",
            })

    # 5) audio sync
    sync = []
    if segments:
        tmp = project_dir / "assets" / "probe" / "align"
        tmp.mkdir(parents=True, exist_ok=True)
        extract = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-ac", "1",
                                 "-ar", "16000", str(tmp / "full.wav")], capture_output=True)
        if not (tmp / "full.wav").is_file():
            findings.append({"level": "blocker", "check": "audio_track",
                             "detail": "成片没有可用音轨，无法做音画对位检查"})
            segments = []
        full, rate = _read_wav(tmp / "full.wav") if (tmp / "full.wav").is_file() else (np.zeros(0), 16000)
        worst = 0.0
        for seg in segments:
            source = project_dir / seg["path"]
            if not source.exists():
                findings.append({"level": "blocker", "check": "segment_missing",
                                 "detail": f"{seg['id']} 的源音频不存在：{source}"})
                continue
            wav = tmp / f"seg_{seg['id']}.wav"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(source), "-ac", "1",
                            "-ar", "16000", str(wav)], capture_output=True)
            if not wav.exists():
                continue
            clip, _ = _read_wav(wav)
            normed = clip / (np.linalg.norm(clip) + 1e-9)
            plan = float(seg["start_seconds"])
            start = int(max(0, plan - 2.5) * rate)
            window = full[start:start + len(clip) + int(2.5 * rate)]
            if len(window) < len(clip) + 1:
                window = np.pad(window, (0, len(clip) + 1 - len(window)))
            corr = np.correlate(window, normed, mode="valid")
            index = int(np.argmax(corr))
            measured = start / rate + index / rate
            drift = measured - plan
            worst = max(worst, abs(drift))
            sync.append({"id": seg["id"], "planned": plan, "measured": round(measured, 3),
                         "drift": round(drift, 3), "peak": round(float(corr[index]), 3)})
            if float(corr[index]) < SYNC_PEAK_MIN:
                findings.append({
                    "level": "blocker", "check": "segment_not_in_render",
                    "detail": f"{seg['id']} 在成片音轨中找不到对应音频（峰值 {float(corr[index]):.2f}）",
                })
        if worst > SYNC_TOLERANCE:
            findings.append({
                "level": "blocker", "check": "audio_sync",
                "detail": f"音画对位最大偏差 {worst:.3f}s（阈值 {SYNC_TOLERANCE}s）",
            })

    # 6) technical parameters
    has_audio = any(s.get("codec_name") == "aac" for s in info["streams"])
    if not has_audio:
        findings.append({"level": "blocker", "check": "audio_track", "detail": "成片无音轨"})

    blockers = [f for f in findings if f["level"] == "blocker"]
    return {
        "video": str(video),
        "duration_seconds": duration,
        "frames": count,
        "resolution": f"{info['streams'][0].get('width')}x{info['streams'][0].get('height')}",
        "has_audio": has_audio,
        "black_frames": len(dark),
        "blank_background_runs": len(runs),
        "boundaries_checked": boundaries,
        "cue_report": cue_report,
        "audio_sync": sync,
        "findings": findings,
        "verdict": "pass" if not blockers else "needs_fix",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mechanical frame-sweep QA for rendered video")
    parser.add_argument("video")
    parser.add_argument("--segments", default=None)
    parser.add_argument("--cues", default=None)
    parser.add_argument("--out", default=None)
    parser.add_argument("--project-dir", default=None)
    args = parser.parse_args(argv)

    video = Path(args.video)
    project = Path(args.project_dir) if args.project_dir else video.resolve().parents[1]
    report = sweep(video,
                   segments_path=Path(args.segments) if args.segments else None,
                   cues_path=Path(args.cues) if args.cues else None,
                   project_dir=project)
    out = Path(args.out) if args.out else project / "artifacts" / f"qa_sweep_{video.stem}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== 抽帧清单扫描：{video.name}  {report['duration_seconds']:.2f}s / {report['frames']} 帧 / {report['resolution']} ===")
    print(f"黑帧 {report['black_frames']} ｜ 空白底卡段 {report['blank_background_runs']} ｜ "
          f"交界检查 {len(report['boundaries_checked'])} 处 ｜ cue 检查 {len(report['cue_report'])} 项")
    if report["audio_sync"]:
        worst = max(abs(s["drift"]) for s in report["audio_sync"])
        print(f"音画对位最大偏差 {worst:.3f}s")
    for finding in report["findings"]:
        print(f"  [{finding['level'].upper()}] {finding['check']}: {finding['detail']}")
    if not report["findings"]:
        print("  全部通过")
    print(f"→ {out}")
    return 0 if report["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
