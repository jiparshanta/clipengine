"""Small shared helpers: paths, subprocess, ffprobe, timing log."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]          # the OpenShorts clone root
PKG = Path(__file__).resolve().parent
MODELS = REPO / "models"
FONTS = REPO / "fonts"
WORK = Path(os.environ.get("CLIPENGINE_WORK") or (REPO / "work"))
OUT = Path(os.environ.get("CLIPENGINE_OUT") or (REPO / "out"))


def log(msg: str) -> None:
    print(f"[clipengine {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def run(cmd: list[str], check: bool = True, capture: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=capture, text=True, timeout=timeout)
    if check and r.returncode != 0:
        tail = (r.stderr or "")[-1500:]
        raise RuntimeError(f"command failed ({r.returncode}): {' '.join(map(str, cmd[:6]))} ...\n{tail}")
    return r


def ffprobe(path: str | Path) -> dict:
    r = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)])
    d = json.loads(r.stdout)
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    a = next((s for s in d.get("streams", []) if s.get("codec_type") == "audio"), {})
    fps = 0.0
    if v.get("avg_frame_rate") and v["avg_frame_rate"] != "0/0":
        n, dd = v["avg_frame_rate"].split("/")
        fps = float(n) / float(dd or 1)
    return {
        "duration": float(d.get("format", {}).get("duration") or 0),
        "width": int(v.get("width") or 0), "height": int(v.get("height") or 0),
        "fps": round(fps, 3), "has_audio": bool(a), "vcodec": v.get("codec_name"),
    }


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:12]


def write_json(path: str | Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False))
    os.replace(tmp, path)


def fmt_t(t: float) -> str:
    t = max(0, float(t))
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class Timer:
    """Collects stage timings for the run report."""

    def __init__(self):
        self.stages: dict[str, float] = {}
        self.t0 = time.time()

    @contextmanager
    def stage(self, name: str):
        t = time.time()
        log(f"▶ {name}")
        try:
            yield
        finally:
            dt = time.time() - t
            self.stages[name] = round(self.stages.get(name, 0) + dt, 2)
            log(f"✓ {name} ({dt:.1f}s)")

    def total(self) -> float:
        return round(time.time() - self.t0, 2)
