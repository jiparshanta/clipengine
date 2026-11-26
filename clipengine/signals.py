"""Per-second signals used by the scorer.

- audio energy: RMS in dB per 0.25 s, turned into a z-score against a rolling
  60 s baseline (shouting, laughter bursts and crowd reactions spike it)
- most-replayed heatmap from YouTube (via yt-dlp info), interpolated per second
- chat velocity (ported hot-window chat bucketing), when a chat replay exists
- reaction cues in the transcript ("(laughs)", "[laughter]", "haha")
All arrays are on the part's local timeline at 1 value per second.
"""
from __future__ import annotations

import re

import numpy as np

HOP = 0.25


def energy_db(audio: np.ndarray, sr: int = 16000, hop: float = HOP) -> np.ndarray:
    n = int(sr * hop)
    if len(audio) < n:
        return np.zeros(1)
    frames = audio[: len(audio) // n * n].reshape(-1, n)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    return 20 * np.log10(rms + 1e-9)


def rolling_z(x: np.ndarray, win: int) -> np.ndarray:
    if len(x) == 0:
        return x
    k = np.ones(win) / win
    pad = np.pad(x, (win // 2, win - win // 2 - 1), mode="edge")
    mean = np.convolve(pad, k, mode="valid")
    sq = np.convolve(pad ** 2, k, mode="valid")
    std = np.sqrt(np.maximum(sq - mean ** 2, 1e-6))
    return (x - mean) / std


def per_second(x: np.ndarray, hop: float, seconds: int, reduce=np.max) -> np.ndarray:
    per = int(round(1 / hop))
    out = np.zeros(seconds)
    for s in range(seconds):
        seg = x[s * per:(s + 1) * per]
        out[s] = reduce(seg) if len(seg) else 0.0
    return out


def heatmap_series(heatmap: list, offset: float, seconds: int) -> np.ndarray:
    out = np.zeros(seconds)
    for p in heatmap or []:
        a, b, v = float(p.get("start_time", 0)), float(p.get("end_time", 0)), float(p.get("value", 0))
        la, lb = int(max(0, a - offset)), int(min(seconds, b - offset + 1))
        if lb > la:
            out[la:lb] = np.maximum(out[la:lb], v)
    return out


def chat_series(messages: list, offset: float, seconds: int) -> np.ndarray:
    out = np.zeros(seconds)
    for m in messages or []:
        t = float(m.get("t", 0)) - offset
        if 0 <= t < seconds:
            out[int(t)] += 1
    if out.sum() == 0:
        return out
    # 10 s smoothing, then z-score against a 5-minute baseline
    sm = np.convolve(out, np.ones(10) / 10, mode="same")
    return rolling_z(sm, 300)


REACTION_RE = re.compile(r"\((?:laugh|laughs|laughing|laughter|applause)\)|\[(?:laugh|laughter|applause)\]|\bha(?:ha)+\b|\blol\b", re.I)


def reaction_series(words: list, seconds: int) -> np.ndarray:
    out = np.zeros(seconds)
    for w in words:
        if REACTION_RE.search(w["word"]):
            i = int(w["start"])
            if 0 <= i < seconds:
                out[i] = 1.0
    return out


LAUGH = ("laughter", "baby laughter", "giggle", "belly laugh", "chuckle, chortle", "snicker")
CROWD = ("applause", "cheering", "crowd", "clapping", "children shouting", "screaming", "whoop")


def audio_events(audio: np.ndarray, seconds: int, sr: int = 16000) -> dict:
    """YAMNet (AudioSet, 521 classes, Apache-2.0 TFLite via mediapipe) -> per-second laughter and crowd
    (applause / cheering / screaming) probabilities. ~0.13 s per minute of audio on CPU."""
    from .util import MODELS
    path = MODELS / "yamnet.tflite"
    z = {"laugh": np.zeros(seconds), "crowd": np.zeros(seconds)}
    if not path.exists() or len(audio) < sr:
        return z
    from mediapipe.tasks import python as mpp
    from mediapipe.tasks.python import audio as mpa
    from mediapipe.tasks.python.components.containers import audio_data as ad
    clf = mpa.AudioClassifier.create_from_options(mpa.AudioClassifierOptions(
        base_options=mpp.BaseOptions(model_asset_path=str(path)), max_results=-1,
        running_mode=mpa.RunningMode.AUDIO_CLIPS))
    try:
        chunk = sr * 600
        for off in range(0, len(audio), chunk):
            seg = audio[off:off + chunk]
            if len(seg) < sr:
                break
            for r in clf.classify(ad.AudioData.create_from_array(seg.astype(np.float32), sr)):
                t = off / sr + r.timestamp_ms / 1000.0
                lo, hi = int(t), min(seconds, int(t + 0.975) + 1)
                if lo >= seconds:
                    continue
                l = c = 0.0
                for cat in r.classifications[0].categories:
                    n = (cat.category_name or "").lower()
                    if n in LAUGH:
                        l = max(l, cat.score)
                    elif n in CROWD:
                        c = max(c, cat.score)
                z["laugh"][lo:hi] = np.maximum(z["laugh"][lo:hi], l)
                z["crowd"][lo:hi] = np.maximum(z["crowd"][lo:hi], c)
    finally:
        try:
            clf.close()
        except Exception:
            pass
    return z


def build(audio: np.ndarray, words: list, duration: float, offset: float, heatmap: list, chat: list) -> dict:
    seconds = max(1, int(np.ceil(duration)))
    e = energy_db(audio)
    ez = rolling_z(e, int(60 / HOP))
    return {
        "energy_z": per_second(ez, HOP, seconds, np.max),
        "energy_db": per_second(e, HOP, seconds, np.mean),
        "heatmap": heatmap_series(heatmap, offset, seconds),
        "chat_z": chat_series(chat, offset, seconds),
        "reaction": reaction_series(words, seconds),
        **audio_events(audio, seconds),
    }
