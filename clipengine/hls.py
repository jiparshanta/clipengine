"""Fast partial download of public HLS VODs (Twitch): fetch only the media segments that cover
[start, end] with many parallel connections, then remux to MP4 without re-encoding. A single
ffmpeg/yt-dlp section stream runs at ~0.4 MB/s from the Twitch CDN on the build box; 16 parallel
segment fetches run near line speed. Returns the exact start time of the first segment."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import httpx

from .util import run


def pick_format(info: dict, max_h: int = 1080) -> dict | None:
    fs = [f for f in info.get("formats") or [] if "m3u8" in (f.get("protocol") or "") and (f.get("height") or 0) <= max_h
          and f.get("vcodec") != "none"]
    return max(fs, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0)) if fs else None


def segments(playlist_url: str) -> tuple[list, str | None]:
    text = httpx.get(playlist_url, timeout=60, follow_redirects=True).text
    segs, t, dur, init = [], 0.0, None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line.startswith("#EXT-X-MAP:") and "URI=" in line:
            init = urljoin(playlist_url, line.split('URI="')[1].split('"')[0])
        elif line and not line.startswith("#") and dur is not None:
            segs.append((t, dur, urljoin(playlist_url, line)))
            t += dur
            dur = None
    return segs, init


def _get(url: str, dest: Path, tries: int = 10) -> Path:
    """Resumable segment fetch: keeps partial bytes and continues with a Range request after the CDN
    drops a connection (Twitch does this under parallel load)."""
    import time
    if dest.exists():
        return dest
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    for k in range(tries):
        have = tmp.stat().st_size if tmp.exists() else 0
        try:
            headers = {"Range": f"bytes={have}-"} if have else {}
            with httpx.stream("GET", url, timeout=httpx.Timeout(30, read=30), follow_redirects=True,
                              headers=headers) as r:
                if r.status_code == 416:  # already complete
                    break
                r.raise_for_status()
                mode = "ab" if have and r.status_code == 206 else "wb"
                with open(tmp, mode) as f:
                    for chunk in r.iter_bytes(1 << 16):
                        f.write(chunk)
            break
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(min(30, 2 ** k))
    tmp.rename(dest)
    return dest


def download_section(playlist_url: str, start: float, end: float, out: Path, workers: int = 8) -> float:
    segs, init = segments(playlist_url)
    pick = [s for s in segs if s[0] + s[1] > start and s[0] < end]
    if not pick:
        raise RuntimeError(f"no HLS segments cover {start}-{end}")
    tmp = out.parent / (out.stem + "_segs")
    tmp.mkdir(exist_ok=True)
    files = [tmp / f"{i:05d}{Path(u.split('?')[0]).suffix or '.ts'}" for i, (_, _, u) in enumerate(pick)]
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(lambda a: _get(*a), [(u, f) for (_, _, u), f in zip(pick, files)]))
    joined = tmp / ("joined" + files[0].suffix)
    with open(joined, "wb") as w:
        if init:
            w.write(httpx.get(init, timeout=60).content)
        for f in files:
            w.write(f.read_bytes())
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(joined), "-c", "copy",
         "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(out)], timeout=1800)
    for f in tmp.iterdir():
        f.unlink()
    tmp.rmdir()
    return pick[0][0]
