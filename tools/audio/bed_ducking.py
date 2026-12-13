"""音乐床生成：按旁白时间轴把 ducking 烘进音频文件（人声时压低、留白时抬起）。

只做本地处理：读 music_library 的 CC0 曲目 → 循环铺满 → 按分段做增益包络 → 归一化 → 淡入淡出。
运行时不做音量动画（那在渲染里不可靠，实测过）。

用法：
    python tools/audio/bed_ducking.py --segments projects/p/artifacts/segments_ep2_v8.json \
        --source music_library/piano-lajos-serly-a-lifetime-o.mp3 \
        --out projects/p/assets/music/bgm_ducked.mp3
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

SR = 44100
GAP_GAIN = 0.90      # 无人说话时
DUCK_GAIN = 0.30     # 有人说话时（人声优先）
RAMP = 0.14          # 淡入淡出秒数
PEAK = 0.45          # 归一化峰值


def build(segments_path: Path, source: Path, out: Path, tail: float = 0.3) -> dict:
    doc = json.loads(segments_path.read_text(encoding="utf-8"))
    segments = doc["segments"] + doc.get("silent_sections", [])
    total = segments[-1]["start_seconds"] + segments[-1].get(
        "duration_seconds", segments[-1].get("dur", 0)) + tail

    raw = out.parent / "_bed_raw.wav"
    raw.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(source),
                    "-t", f"{total:.2f}", "-ac", "1", "-ar", str(SR), str(raw)], check=True)
    with wave.open(str(raw), "rb") as handle:
        data = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0

    gain = np.full(len(data), GAP_GAIN, dtype=np.float32)
    for seg in segments:
        start = int(max(0, (seg["start_seconds"] - 0.05) * SR))
        end = int(min(len(data), (seg["start_seconds"] + seg.get("duration_seconds", seg.get("dur", 0)) + 0.25) * SR))
        gain[start:end] = DUCK_GAIN
    ramp = int(RAMP * SR)
    for seg in segments:
        a = int(seg["start_seconds"] * SR)
        dur_s = seg.get("duration_seconds", seg.get("dur", 0))
        b = int((seg["start_seconds"] + dur_s) * SR)
        pre = max(0, a - ramp)
        for i in range(pre, a):
            if 0 <= i < len(gain):
                gain[i] = GAP_GAIN + (DUCK_GAIN - GAP_GAIN) * (i - pre) / max(1, a - pre)
        post = min(len(gain), b + ramp)
        for i in range(b, post):
            if 0 <= i < len(gain):
                gain[i] = DUCK_GAIN + (GAP_GAIN - DUCK_GAIN) * (i - b) / max(1, post - b)

    mixed = data * gain
    peak = float(np.abs(mixed).max())
    if peak > 0:
        mixed = mixed * (PEAK / peak)
    stereo = np.repeat(mixed[:, None], 2, axis=1)
    pcm = (np.clip(stereo, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(raw), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(pcm.tobytes())

    # 短时间轴不能把淡出起点算成负数（ffmpeg 会直接报错）
    fades = ["afade=t=in:st=0:d=2.0"]
    if total >= 3.0:
        fades.append(f"afade=t=out:st={total - 2.5:.2f}:d=2.5")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(raw),
                    "-af", ",".join(fades), "-c:a", "libmp3lame", "-b:a", "192k", str(out)], check=True)
    raw.unlink(missing_ok=True)
    return {"out": str(out), "duration_seconds": round(total, 2), "segments": len(segments)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a ducked music bed from a narration timeline")
    parser.add_argument("--segments", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    info = build(Path(args.segments), Path(args.source), Path(args.out))
    print(json.dumps(info, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
