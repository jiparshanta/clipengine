"""Drop clips that are mostly a frozen screen (ad slate, BRB card, paused game).

A short, low-resolution grayscale sample is enough: consecutive frames of a
still slate barely change, while talking heads, gameplay and cuts do. Any
probe error keeps the clip (fail-open). Off with CLIPENGINE_FROZEN_CHECK=0.
"""
from __future__ import annotations

import os
import subprocess

import numpy as np

# Mean absolute pixel difference (0..255) below this counts as a still pair.
# A solid color or a static title card sits near 0; even a quiet talking head
# at 2 fps is typically several points.
STILL_DELTA = 1.25
DEFAULT_SHARE = 0.75
W, H, FPS = 160, 90, 2.0


def enabled() -> bool:
    return os.environ.get("CLIPENGINE_FROZEN_CHECK", "1").strip().lower() not in {"0", "false", "no", "off"}


def frame_deltas(path: str, start: float, end: float,
                 fps: float = FPS, width: int = W, height: int = H) -> list[float] | None:
    """Mean absolute difference between consecutive sampled frames, or None on error."""
    dur = max(0.0, end - start)
    if dur < 0.4 or not path:
        return None
    cmd = [
        "ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}",
        "-i", path, "-vf", f"fps={fps},scale={width}:{height},format=gray",
        "-f", "rawvideo", "-",
    ]
    try:
        raw = subprocess.run(cmd, capture_output=True, timeout=max(20, int(dur) + 15)).stdout
    except Exception:
        return None
    frame = width * height
    if frame <= 0 or len(raw) < 2 * frame:
        return None
    n = len(raw) // frame
    frames = np.frombuffer(raw[: n * frame], dtype=np.uint8).reshape(n, frame)
    diffs = np.abs(frames[1:].astype(np.int16) - frames[:-1].astype(np.int16)).mean(axis=1)
    return [float(x) for x in diffs]


def frozen_share(path: str, start: float, end: float, still: float = STILL_DELTA) -> float | None:
    """Fraction of sampled frame-pairs that barely change, or None when it cannot be measured."""
    diffs = frame_deltas(path, start, end)
    if not diffs:
        return None
    return sum(1 for d in diffs if d < still) / len(diffs)


def is_frozen(path: str, start: float, end: float, threshold: float = DEFAULT_SHARE) -> bool:
    """True only when the range was measured and is mostly still. Errors are False."""
    if not enabled():
        return False
    share = frozen_share(path, start, end)
    return share is not None and share >= threshold
