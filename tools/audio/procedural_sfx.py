"""程序化音效生成（ffmpeg_procedural 的可复现实现）。

短剧《short-drama-01》的音效当初就是用 ffmpeg 程序化合成的（不是下载素材），
所以配方在 asset_manifest 的描述里，可以重建——2026-12-13 项目清理把工作区删掉后，
靠这个脚本把音效床复原了。

用法：
    python tools/audio/procedural_sfx.py --out projects/short-drama-01/hyperframes/assets
    python tools/audio/procedural_sfx.py --out <dir> --only door drip-a tick
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np

SR = 44100


def _write(path: Path, samples: np.ndarray, sr: int = SR) -> None:
    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(pcm.tobytes())


def _noise(seconds: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal(int(seconds * SR)) * 0.5


def _lowpass(x: np.ndarray, cutoff: float) -> np.ndarray:
    """一阶 IIR 低通（够用且不用 scipy）。"""
    a = np.exp(-2 * np.pi * cutoff / SR)
    y = np.empty_like(x)
    acc = 0.0
    for i, v in enumerate(x):
        acc = (1 - a) * v + a * acc
        y[i] = acc
    return y


def _bandpass(x: np.ndarray, low: float, high: float) -> np.ndarray:
    return _lowpass(x, high) - _lowpass(x, low)


def _env(n: int, attack: float, decay: float) -> np.ndarray:
    env = np.zeros(n, dtype=np.float32)
    a = max(1, int(attack * SR))
    env[:a] = np.linspace(0, 1, a)
    d = np.linspace(1, 0, max(1, n - a))
    env[a:] = d
    return env


def cabin_hum(seconds: float = 130.0, seed: int = 11) -> np.ndarray:
    """低频轿厢嗡鸣底层。"""
    n = int(seconds * SR)
    base = _lowpass(_noise(seconds, seed), 110) * 3.2
    hum = np.sin(2 * np.pi * 48 * np.arange(n) / SR) * 0.055
    hum += np.sin(2 * np.pi * 96 * np.arange(n) / SR) * 0.02
    trem = 1 + 0.06 * np.sin(2 * np.pi * 0.07 * np.arange(n) / SR)
    out = (base * trem + hum)
    fade = int(3 * SR)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out * 0.7


def cable_ascend(seconds: float = 45.0, seed: int = 12) -> np.ndarray:
    """钢缆规律轻响：窄带噪声被慢速调幅调出"一根根"的节奏。"""
    n = int(seconds * SR)
    noise = _bandpass(_noise(seconds, seed), 900, 2200) * 2.6
    t = np.arange(n) / SR
    pulse = 0.5 + 0.5 * np.sign(np.sin(2 * np.pi * 1.15 * t))
    pulse = pulse ** 3
    sweep = 1 + 0.25 * np.sin(2 * np.pi * 0.08 * t)
    out = noise * pulse * sweep
    return out * 0.55


def corridor_amb(seconds: float = 8.0, seed: int = 13) -> np.ndarray:
    """走廊环境声：低通噪声 + 早期回声。"""
    n = int(seconds * SR)
    noise = _lowpass(_noise(seconds, seed), 1800) * 1.8
    delay = int(0.09 * SR)
    echo = np.zeros(n, dtype=np.float32)
    echo[delay:] = noise[:-delay] * 0.42
    delay2 = int(0.19 * SR)
    echo2 = np.zeros(n, dtype=np.float32)
    echo2[delay2:] = noise[:-delay2] * 0.2
    fade = int(1.2 * SR)
    out = noise + echo + echo2
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out * 0.5


def hush_breath(seconds: float = 4.0, seed: int = 14) -> np.ndarray:
    """安静的呼吸声：低通噪声被 0.28Hz 慢调幅。"""
    n = int(seconds * SR)
    t = np.arange(n) / SR
    breath = _lowpass(_noise(seconds, seed), 900) * 4.0
    lfo = 0.5 + 0.5 * np.sin(2 * np.pi * 0.28 * t - np.pi / 2)
    out = breath * (lfo ** 2)
    fade = int(0.6 * SR)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out * 0.45


def door(seconds: float = 1.1, seed: int = 15) -> np.ndarray:
    """门机液压声：嘶声 + 低频撞击。"""
    n = int(seconds * SR)
    t = np.arange(n) / SR
    hiss = _bandpass(_noise(seconds, seed), 1800, 5200) * 2.2 * np.exp(-2.2 * t)
    thud = np.sin(2 * np.pi * 74 * t) * np.exp(-14 * t) * 0.55
    clack = _bandpass(_noise(seconds, seed + 1), 700, 2600) * np.exp(-40 * t) * 0.5
    return (hiss + thud + clack) * 0.8


def drip(freq: float, seconds: float = 0.9, seed: int = 16) -> np.ndarray:
    """滴水声：快速衰减的正弦 + 一点水花噪声。"""
    n = int(seconds * SR)
    t = np.arange(n) / SR
    tone = np.sin(2 * np.pi * freq * t) * np.exp(-26 * t)
    splash = _bandpass(_noise(seconds, seed), 1500, 5000) * np.exp(-45 * t) * 0.25
    return (tone + splash) * 0.7


def tick(seconds: float = 0.7, seed: int = 17) -> np.ndarray:
    """滚数字的机械咔哒：0.14 秒一记，四下。"""
    n = int(seconds * SR)
    out = np.zeros(n, dtype=np.float32)
    for k in range(4):
        start = int(k * 0.14 * SR)
        length = int(0.05 * SR)
        if start + length > n:
            break
        click = _bandpass(_noise(0.05, seed + k), 900, 4200) * np.exp(-90 * np.arange(length) / SR)
        click += np.sin(2 * np.pi * 2400 * np.arange(length) / SR) * np.exp(-120 * np.arange(length) / SR) * 0.25
        out[start:start + length] += click * 0.75
    return out


def hum_legacy(seconds: float = 25.0, seed: int = 18) -> np.ndarray:
    """25 秒样片时期的嗡鸣底（已被 cabin-hum-bed 取代）。"""
    return cabin_hum(seconds=seconds, seed=seed) * 0.8


def creak_legacy(seconds: float = 6.0, seed: int = 19) -> np.ndarray:
    """钢缆吱呀（样片版）：带音高滑移的窄带噪声。"""
    n = int(seconds * SR)
    t = np.arange(n) / SR
    noise = _bandpass(_noise(seconds, seed), 600, 1800) * 2.2
    sweep = 1 + 0.4 * np.sin(2 * np.pi * 0.6 * t)
    out = noise * sweep
    fade = int(0.4 * SR)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return out * 0.5


RECIPES = {
    "cabin-hum-bed": cabin_hum,
    "cable-ascend-bed": cable_ascend,
    "corridor-amb": corridor_amb,
    "hush-breath": hush_breath,
    "door": door,
    "drip-a": lambda: drip(820.0),
    "drip-b": lambda: drip(1180.0, seed=26),
    "tick": tick,
    "hum": hum_legacy,
    "creak": creak_legacy,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate procedural SFX beds")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--only", nargs="*", default=None, help="only these names")
    parser.add_argument("--wav", action="store_true", help="write .wav instead of .mp3")
    args = parser.parse_args(argv)

    out = Path(args.out)
    names = args.only or list(RECIPES)
    for name in names:
        if name not in RECIPES:
            print(f"skip unknown: {name}")
            continue
        samples = RECIPES[name]()
        target = out / f"{name}.{'wav' if args.wav else 'mp3'}"
        if args.wav:
            _write(target, samples)
        else:
            tmp = out / f"{name}.tmp.wav"
            _write(tmp, samples)
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp), "-c:a", "libmp3lame", "-b:a", "192k",
                            str(target)], check=True)
            tmp.unlink()
        size = target.stat().st_size
        print(f"  {target.name}: {len(samples) / SR:.2f}s, {size / 1024:.0f}KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
