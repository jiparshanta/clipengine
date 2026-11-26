"""Audio pre-scan for long VODs that have no chat replay or YouTube heatmap (e.g. Twitch, where
chat-downloader's replay endpoint is broken): download only the audio of the allowed footage in
parallel chunks, score every 30 s for loudness spikes, laughter and crowd/screams (YAMNet), and
return hot windows for the partial video download."""
from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .util import log, run


def _chunk(url: str, a: float, b: float, out: Path, ytdlp: str) -> Path | None:
    if out.exists() and out.stat().st_size > 0:
        return out
    tmp = out.with_suffix(".part.mp4")
    cmd = [ytdlp, "-q", "--no-warnings", "--no-playlist", "-f", "bestaudio/worst", "--download-sections",
           f"*{a:.0f}-{b:.0f}", "-o", str(tmp), url]
    try:
        run(cmd, timeout=1800)
        tmp.rename(out)
        return out
    except Exception as e:
        log(f"  audio chunk {a:.0f}-{b:.0f} failed: {str(e)[:120]}")
        return None


def audio_windows(url: str, wd: Path, duration: float, allowed, ytdlp: str, chunk_s: int = 1800,
                  workers: int = 6, top_k: int = 8) -> tuple[list, dict]:
    from .signals import audio_events, energy_db, rolling_z, per_second, HOP
    from .transcribe import load_audio
    spans = [(a, duration if b is None else min(b, duration)) for a, b in (allowed or [(0.0, None)])]
    jobs = []
    for a, b in spans:
        t = a
        while t < b - 30:
            jobs.append((t, min(b, t + chunk_s)))
            t += chunk_s
    d = wd / "prescan"
    d.mkdir(exist_ok=True)
    log(f"audio pre-scan: {len(jobs)} chunk(s), {sum(b - a for a, b in jobs) / 3600:.1f} h of audio")
    with ThreadPoolExecutor(workers) as ex:
        files = list(ex.map(lambda j: _chunk(url, j[0], j[1], d / f"a{int(j[0])}-{int(j[1])}.mp4", ytdlp), jobs))
    rows = []
    for (a, b), f in zip(jobs, files):
        if f is None:
            continue
        audio = load_audio(str(f))
        secs = int(len(audio) / 16000)
        if secs < 30:
            continue
        e = energy_db(audio)
        ez = per_second(rolling_z(e, int(120 / HOP)), HOP, secs, np.max)
        ev = audio_events(audio, secs)
        for k in range(0, secs - 29, 30):
            sl = slice(k, k + 30)
            loud = float(np.mean(np.sort(ez[sl])[-5:]))
            laugh = float(np.mean(np.sort(ev["laugh"][sl])[-3:]))
            crowd = float(np.mean(np.sort(ev["crowd"][sl])[-3:]))
            rows.append({"t": a + k, "loud": loud, "laugh": laugh, "crowd": crowd})
    if not rows:
        return [], {"chunks": len(jobs), "ok": 0}
    L = np.array([r["loud"] for r in rows])
    Lz = (L - L.mean()) / (L.std() + 1e-6)
    score = Lz + 3.0 * np.array([r["laugh"] for r in rows]) + 2.0 * np.array([r["crowd"] for r in rows])
    order = np.argsort(-score)
    wins, used = [], []
    for i in order:
        t = rows[i]["t"]
        if any(abs(t - u) < 240 for u in used):
            continue
        used.append(t)
        r = rows[i]
        why = [f"audio score {score[i]:.2f}"] + (["laughter"] if r["laugh"] > 0.2 else []) + \
              (["crowd/screams"] if r["crowd"] > 0.2 else []) + (["loud"] if Lz[i] > 1.5 else [])
        wins.append({"start": t - 90, "end": t + 150, "score": float(score[i]), "reasons": why})
        if len(wins) >= top_k:
            break
    return wins, {"chunks": len(jobs), "ok": sum(1 for f in files if f), "buckets": len(rows)}
