"""Synthetic test media: harmonic "voices" (two speakers with different pitch), silence and a testsrc2 video, so
the scout and the renderer can be tested without real footage or network access."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

SR = 16000


def voice(rng, sec: float, f0: float, tilt: float, loud: float = 0.2) -> np.ndarray:
    t = np.arange(int(sec * SR)) / SR
    f = f0 * (1 + 0.03 * np.sin(2 * np.pi * 5 * t))
    ph = 2 * np.pi * np.cumsum(f) / SR
    x = sum((tilt ** k) * np.sin(k * ph) for k in range(1, 15))
    x = x * (0.55 + 0.45 * np.sin(2 * np.pi * 4 * t) ** 2)
    return x / np.max(np.abs(x)) * loud + rng.normal(0, 0.003, len(x))


def silence(rng, sec: float) -> np.ndarray:
    return rng.normal(0, 0.002, int(sec * SR))


def podcast(calm_before: int = 25, calm_after: int = 15, dead_air: float = 20.0, seed: int = 0) -> np.ndarray:
    """Calm monologue, then a loud fast back-and-forth between two speakers with a dramatic pause, dead air, calm."""
    rng = np.random.default_rng(seed)
    parts = []
    for _ in range(calm_before):
        parts += [voice(rng, 6.5, 120, 0.7, 0.12), silence(rng, 0.4)]
    heated_start = sum(len(p) for p in parts) / SR
    for _ in range(14):
        parts += [voice(rng, 2.0, 120, 0.7, 0.35), silence(rng, 0.2), voice(rng, 2.0, 230, 0.45, 0.35), silence(rng, 0.2)]
    parts += [voice(rng, 6, 120, 0.7, 0.15), silence(rng, 1.5), voice(rng, 4, 120, 0.7, 0.45)]
    heated_end = sum(len(p) for p in parts) / SR
    parts += [silence(rng, dead_air)]
    for _ in range(calm_after):
        parts += [voice(rng, 6.5, 120, 0.7, 0.12), silence(rng, 0.4)]
    x = np.concatenate(parts).astype(np.float32)
    podcast.heated = (heated_start, heated_end)  # type: ignore[attr-defined]
    return x


def write_wav(path: Path, x: np.ndarray) -> Path:
    sf.write(str(path), x, SR, subtype="PCM_16")
    return path


def write_video(path: Path, wav: Path, w: int = 1280, h: int = 720) -> Path:
    """testsrc2 video for the length of the WAV, with the WAV as its audio track."""
    dur = sf.info(str(wav)).duration
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=size={w}x{h}:rate=30:duration={dur:.3f}", "-i", str(wav), "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True)
    return path


SENTENCES = ["so here is the thing nobody tells you about this",
             "we spent three months building it and it failed",
             "then one customer called and changed everything",
             "the number went from 40 to 400 in a week",
             "and that is when I knew we had something real"]


def words_fixture(duration: float, step: float = 0.42) -> list[dict]:
    """A word list covering the whole source (source timeline), sentences separated by short gaps."""
    out, t, i = [], 0.5, 0
    while t < duration - 1:
        for w in SENTENCES[i % len(SENTENCES)].split():
            if t >= duration - 1:
                break
            out.append({"word": w, "start": round(t, 3), "end": round(t + step * 0.85, 3)})
            t += step
        t += 1.0
        i += 1
    return out
