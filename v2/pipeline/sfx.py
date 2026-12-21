"""Procedural sound effects made with ffmpeg (no licensed audio files ship with the repo)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import ffmpeg_cmd as fc


def whoosh(cache_dir: Path, seconds: float = 0.45) -> Path:
    """A short pink-noise whoosh/rewind effect, generated once and cached."""
    p = Path(cache_dir) / f"sfx_whoosh_{seconds:.2f}.wav"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp.wav")
        subprocess.run(fc.sfx_whoosh_cmd(str(tmp), seconds), check=True, capture_output=True)
        tmp.replace(p)
    return p
