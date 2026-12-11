"""Source & campaign intake.

Accepts a YouTube / Twitch VOD / Kick VOD / X (video or Spaces) URL, a local video/audio file, or a folder of
videos (a synced Google Drive folder works as a folder). Produces a `SourceInfo` with:

* a clean 16 kHz mono PCM WAV for the scout (`audio_16k_mono.wav`),
* the video as one or more `SourcePart`s with their offset on the source timeline.

Long URL sources (longer than `V2_FULL_DOWNLOAD_MINUTES`, default 75) are ingested audio-first: only the audio
is downloaded and scouted, then `fetch_sections()` downloads the video for the candidate windows alone. A 6 h
Twitch VOD therefore costs one audio download plus a few minutes of video.

`--start/--end` trim the source on the source timeline (yt-dlp `--download-sections`, or a local stream copy).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from .. import log
from ..config import Settings
from ..schemas import SourceInfo, SourcePart
from . import ffmpeg_cmd as fc

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".ts", ".flv"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
UUID = r"[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}"
KICK_VOD_RES = [re.compile(rf"^https?://(?:www\.)?kick\.com/video/(?P<id>{UUID})(?:[/?#]|$)", re.I),
                re.compile(rf"^https?://(?:www\.)?kick\.com/(?P<user>[\w-]+)/videos/(?P<id>{UUID})(?:[/?#]|$)", re.I)]
KICK_RESERVED = {"video", "videos", "categories", "search", "auth", "browse", "following", "clips", "dashboard"}
TWITCH_RESERVED = {"videos", "directory", "settings", "downloads", "p", "search", "subscriptions", "inventory", "wallet"}


class IngestError(RuntimeError):
    pass


# --------------------------------------------------------------------------- URL helpers (pure, unit-tested)
def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s or "", re.I))


def classify(ref: str) -> str:
    """youtube | twitch | kick | x | url | file"""
    if not is_url(ref):
        return "file"
    host = (urlparse(ref).hostname or "").lower().removeprefix("www.").removeprefix("m.")
    if host in ("youtube.com", "youtu.be", "music.youtube.com") or host.endswith(".youtube.com"):
        return "youtube"
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        return "twitch"
    if host == "kick.com" or host.endswith(".kick.com"):
        return "kick"
    if host in ("x.com", "twitter.com", "mobile.twitter.com"):
        return "x"
    return "url"


def kick_vod_id(url: str) -> str | None:
    for rx in KICK_VOD_RES:
        m = rx.match(url)
        if m:
            return m.group("id").lower()
    return None


def normalize_kick_url(url: str) -> str:
    """yt-dlp's Kick VOD extractor matches `kick.com/<user>/videos/<uuid>` only. Its playback API call uses the
    UUID alone, so `kick.com/video/<uuid>` is rewritten to that form with a placeholder channel slug."""
    m = KICK_VOD_RES[0].match(url)
    if m:
        return f"https://kick.com/vod/videos/{m.group('id').lower()}"
    return url


def is_live_channel_url(url: str) -> bool:
    """A channel page (live stream), not a VOD: twitch.tv/<channel> or kick.com/<channel>."""
    kind = classify(url)
    path = [p for p in (urlparse(url).path or "").split("/") if p]
    if kind == "twitch":
        return len(path) == 1 and path[0].lower() not in TWITCH_RESERVED
    if kind == "kick":
        return len(path) == 1 and path[0].lower() not in KICK_RESERVED
    return False


def section_offset(requested_start: float, requested_len: float, got_duration: float, exact: bool = False) -> float:
    """Stream-copied sections start on the keyframe at/before the requested time, so the file is a little longer
    than asked. The extra lead is at the start: shift the part offset back by it (capped at 10 s, as in v1)."""
    if exact:
        return requested_start
    lead = max(0.0, got_duration - requested_len)
    return requested_start - min(lead, 10.0)


def merge_windows(windows: list[tuple[float, float]], pad: float = 2.0, gap: float = 20.0) -> list[tuple[float, float]]:
    """Pad candidate windows and merge ones closer than `gap` seconds, so overlapping candidates share a download."""
    ws = sorted((max(0.0, a - pad), b + pad) for a, b in windows)
    out: list[list[float]] = []
    for a, b in ws:
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


# --------------------------------------------------------------------------- tools
def tool(name: str) -> str:
    """Prefer the copy installed next to this Python (the project venv), else PATH."""
    cand = Path(sys.executable).parent / name
    if cand.exists():
        return str(cand)
    found = shutil.which(name)
    if not found:
        raise IngestError(f"`{name}` is not installed (pip install -r v2/requirements.txt)")
    return found


def run(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise IngestError(f"{Path(cmd[0]).name} failed ({r.returncode}): {(r.stderr or r.stdout)[-1200:]}")
    return r


def ffprobe(path: str | Path) -> dict:
    from clipengine.util import ffprobe as v1_ffprobe  # v1 helper, reused
    return v1_ffprobe(path)


def _sha(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:12]


def _extract_wav(src: str, out: Path, start: float | None = None, end: float | None = None) -> Path:
    if not out.exists():
        tmp = out.with_suffix(".tmp.wav")
        run(fc.wav_cmd(src, str(tmp), start, end), timeout=7200)
        os.replace(tmp, out)
    return out


# --------------------------------------------------------------------------- local files
def list_folder(path: str | Path) -> list[Path]:
    p = Path(path).expanduser()
    return sorted(x for x in p.iterdir() if x.is_file() and x.suffix.lower() in VIDEO_EXT | AUDIO_EXT)


def _ingest_file(path: str, settings: Settings, start: float | None, end: float | None) -> SourceInfo:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise IngestError(f"file not found: {p}")
    if p.is_dir():
        raise IngestError(f"{p} is a folder: use ingest_many() / `--folder` to queue every video in it")
    meta = ffprobe(p)
    if meta["duration"] <= 0:
        raise IngestError(f"cannot read {p.name} (ffprobe found no duration)")
    audio_only = meta["width"] == 0
    if not meta["has_audio"]:
        raise IngestError(f"{p.name} has no audio track: v2 scouts on audio")
    wd = settings.work_dir / f"file-{_sha(str(p) + str(p.stat().st_mtime_ns))}"
    wd.mkdir(parents=True, exist_ok=True)
    a = float(start or 0.0)
    b = min(float(end), meta["duration"]) if end else meta["duration"]
    if b - a < 5:
        raise IngestError(f"range {a:.1f}-{b:.1f}s is too short")
    rng = (a, b) if (start or end) else None
    wav = _extract_wav(str(p), wd / (f"audio_16k_mono_{int(a)}-{int(b)}.wav" if rng else "audio_16k_mono.wav"),
                       a if rng else None, b if rng else None)
    part = SourcePart(path=str(p), offset=0.0, duration=meta["duration"], wav=None)
    src = SourceInfo(ref=str(p), kind="file", workdir=str(wd), title=p.stem, duration=meta["duration"],
                     width=meta["width"], height=meta["height"], audio_only=audio_only, parts=[part],
                     wav=str(wav), wav_offset=a, range=rng, meta={"fps": meta.get("fps")})
    (wd / "source.json").write_text(src.model_dump_json(indent=2))
    return src


# --------------------------------------------------------------------------- URLs
def probe_url(url: str, kind: str, settings: Settings, wd: Path) -> dict:
    cache = wd / "info.json"
    if cache.exists():
        return json.loads(cache.read_text())
    r = run(fc.ytdlp_probe_cmd(url, kind=kind, impersonate=settings.impersonate, user_agent=settings.kick_user_agent,
                               ytdlp=tool("yt-dlp")), timeout=300)
    info = json.loads(r.stdout)
    keep = {k: info.get(k) for k in ("id", "title", "uploader", "channel", "duration", "is_live", "live_status",
                                     "was_live", "webpage_url", "width", "height", "heatmap", "chapters", "extractor")}
    cache.write_text(json.dumps(keep))
    return keep


def _download(url: str, kind: str, out_tmpl: Path, settings: Settings, section=None, audio_only=False) -> Path:
    cmd = fc.ytdlp_cmd(url, str(out_tmpl), kind=kind, section=section, audio_only=audio_only,
                       impersonate=settings.impersonate, user_agent=settings.kick_user_agent, ytdlp=tool("yt-dlp"),
                       info_json=False)
    try:
        run(cmd, timeout=6 * 3600)
    except IngestError as e:
        if kind == "kick" and ("403" in str(e) or "Forbidden" in str(e) or "impersonat" in str(e).lower()):
            raise IngestError("Kick refused the download (HTTP 403). Update yt-dlp and make sure curl_cffi is installed "
                              "(`pip install -U yt-dlp curl_cffi`); Kick's Cloudflare check needs browser impersonation.\n"
                              + str(e)) from e
        raise
    stem = out_tmpl.name.split(".%(")[0]
    got = sorted(p for p in out_tmpl.parent.glob(stem + ".*") if p.suffix.lower() in VIDEO_EXT | AUDIO_EXT)
    if not got:
        raise IngestError(f"yt-dlp finished but wrote no media for {url}")
    return got[0]


def _ingest_url(url: str, settings: Settings, start: float | None, end: float | None) -> SourceInfo:
    kind = classify(url)
    if kind == "kick":
        url = normalize_kick_url(url)
    if is_live_channel_url(url):
        raise IngestError(f"{url} is a channel page (live stream). Use `--live` for rolling-chunk live mode.")
    wd = settings.work_dir / f"{kind}-{_sha(url)}"
    wd.mkdir(parents=True, exist_ok=True)
    info = probe_url(url, kind, settings, wd)
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise IngestError("This URL is live right now. Use `--live` (rolling 15-minute chunks) instead.")
    duration = float(info.get("duration") or 0.0)
    a = float(start or 0.0)
    b = min(float(end), duration) if (end and duration) else (float(end) if end else duration)
    if not b:
        raise IngestError("yt-dlp reported no duration; pass --end, or download the file and pass the path")
    if b - a < 5:
        raise IngestError(f"range {a:.1f}-{b:.1f}s is too short")
    rng = (a, b) if (start or end) else None
    span = b - a
    tag = f"{int(a)}-{int(b)}"
    long_src = span > settings.full_download_minutes * 60

    parts: list[SourcePart] = []
    audio_only = False
    width = height = 0
    if not long_src:
        out = next((p for p in wd.glob(f"video_{tag}.*") if p.suffix.lower() in VIDEO_EXT | AUDIO_EXT), None)
        if out is None:
            log.event(f"downloading {kind} source ({span / 60:.1f} min)", kind=kind)
            out = _download(url, kind, wd / f"video_{tag}.%(ext)s", settings, section=(a, b) if rng else None)
        meta = ffprobe(out)
        off = section_offset(a, span, meta["duration"]) if rng else 0.0
        audio_only = meta["width"] == 0
        width, height = meta["width"], meta["height"]
        wav = _extract_wav(str(out), wd / f"audio_16k_mono_{tag}.wav")
        parts = [SourcePart(path=str(out), offset=off, duration=meta["duration"])]
        wav_offset = off
    else:
        # audio first; video for the candidate windows later (fetch_sections)
        aud = next((p for p in wd.glob(f"audio_{tag}.*") if p.suffix.lower() in AUDIO_EXT | VIDEO_EXT), None)
        if aud is None:
            log.event(f"long source ({span / 60:.0f} min): downloading audio only for the scout", kind=kind)
            aud = _download(url, kind, wd / f"audio_{tag}.%(ext)s", settings, section=(a, b) if rng else None,
                            audio_only=True)
        ameta = ffprobe(aud)
        wav_offset = section_offset(a, span, ameta["duration"]) if rng else 0.0
        wav = _extract_wav(str(aud), wd / f"audio_16k_mono_{tag}.wav")
        audio_only = kind == "x" and not info.get("width")
        width, height = int(info.get("width") or 0), int(info.get("height") or 0)
        if audio_only:  # X Spaces: the audio is the whole source
            parts = [SourcePart(path=str(aud), offset=wav_offset, duration=ameta["duration"])]
    src = SourceInfo(ref=url, kind=kind, workdir=str(wd), title=info.get("title") or url,
                     uploader=info.get("uploader") or info.get("channel") or "", duration=duration,
                     width=width, height=height, audio_only=audio_only, parts=parts, wav=str(wav),
                     wav_offset=wav_offset, range=rng, deferred_video=long_src and not audio_only,
                     meta={"heatmap": info.get("heatmap") or [], "chapters": info.get("chapters") or [],
                           "webpage_url": info.get("webpage_url") or url})
    (wd / "source.json").write_text(src.model_dump_json(indent=2))
    return src


def fetch_sections(src: SourceInfo, windows: list[tuple[float, float]], settings: Settings) -> SourceInfo:
    """Download video for the candidate windows of an audio-first source (merged and padded). Twitch uses v1's
    parallel HLS segment fetcher (exact offsets); everything else uses yt-dlp sections."""
    if not src.deferred_video:
        return src
    wd = Path(src.workdir)
    need = [w for w in merge_windows(windows) if src.part_for(w[0] + 2.0, w[1] - 2.0) is None]
    hls_fmt = None
    if src.kind == "twitch" and need:
        try:
            from clipengine import hls
            r = run(fc.ytdlp_probe_cmd(src.ref, kind="twitch", ytdlp=tool("yt-dlp")), timeout=300)
            hls_fmt = hls.pick_format(json.loads(r.stdout))
        except Exception as e:  # fall back to yt-dlp sections
            log.warn(f"twitch HLS fast path unavailable: {e}")
    for a, b in need:
        out = wd / f"part_{int(a)}-{int(b)}.mp4"
        side = out.with_suffix(".offset.json")
        if not out.exists():
            log.event(f"fetching video {a:.0f}-{b:.0f}s", kind=src.kind)
            if hls_fmt:
                from clipengine import hls
                t0 = hls.download_section(hls_fmt["url"], a, b, out)
                side.write_text(json.dumps({"offset": t0}))
            else:
                got = _download(src.ref, src.kind, wd / f"part_{int(a)}-{int(b)}.%(ext)s", settings, section=(a, b))
                if got != out:
                    os.replace(got, out)
        meta = ffprobe(out)
        off = json.loads(side.read_text())["offset"] if side.exists() else section_offset(a, b - a, meta["duration"])
        src.parts.append(SourcePart(path=str(out), offset=float(off), duration=meta["duration"]))
        src.width, src.height = meta["width"], meta["height"]
    src.parts.sort(key=lambda p: p.offset)
    (wd / "source.json").write_text(src.model_dump_json(indent=2))
    return src


# --------------------------------------------------------------------------- entry points
def ingest(ref: str, settings: Settings, start: float | str | None = None, end: float | str | None = None) -> SourceInfo:
    s = fc.parse_hms(start) if isinstance(start, str) else start
    e = fc.parse_hms(end) if isinstance(end, str) else end
    if s is not None and e is not None and e <= s:
        raise IngestError("--end must be after --start")
    if is_url(ref):
        return _ingest_url(ref.strip(), settings, s, e)
    return _ingest_file(ref, settings, s, e)


def ingest_many(folder: str, settings: Settings) -> list[SourceInfo]:
    return [_ingest_file(str(p), settings, None, None) for p in list_folder(folder)]
