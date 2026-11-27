"""Source ingest: a YouTube/Twitch URL (yt-dlp) or a local file.

Short sources (<= max_full_minutes) are downloaded whole. Longer sources use the
ported Clipwright hot-window planner: chat spikes, YouTube most-replayed heatmap
and chapters pick the windows worth downloading, and only those sections are
fetched with yt-dlp --download-sections. Each downloaded piece is a "part" with
its offset on the original timeline.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field, asdict
from pathlib import Path

from . import hotwindows
from .util import WORK, ffprobe, log, run, sha1, write_json

YTDLP_FORMAT = "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/bv*[height<=1080]+ba/b"


@dataclass
class Part:
    path: str
    offset: float      # seconds on the original timeline where this part starts
    duration: float
    reasons: list = field(default_factory=list)


@dataclass
class Source:
    ref: str            # url or absolute file path
    kind: str           # "url" | "file"
    workdir: str
    title: str
    duration: float
    width: int
    height: int
    parts: list
    heatmap: list = field(default_factory=list)
    chapters: list = field(default_factory=list)
    chat: list = field(default_factory=list)
    uploader: str = ""
    webpage_url: str = ""
    plan: dict = field(default_factory=dict)

    def to_json(self):
        d = asdict(self)
        d["chat"] = f"{len(self.chat)} messages"
        return d


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s or ""))


def _ytdlp():
    venv_bin = Path(os.sys.executable).parent / "yt-dlp"
    return str(venv_bin) if venv_bin.exists() else "yt-dlp"


def probe_url(url: str) -> dict:
    r = run([_ytdlp(), "-J", "--no-warnings", "--no-playlist", url], timeout=180)
    return json.loads(r.stdout)


def _download(url: str, out_tmpl: str, sections: list[str] | None = None) -> None:
    cmd = [_ytdlp(), "-q", "--no-warnings", "--no-playlist", "-f", YTDLP_FORMAT,
           "--merge-output-format", "mp4", "-o", out_tmpl]
    for s in sections or []:
        # stream copy (cuts snap to the previous keyframe); re-encoding a 1080p60 section costs minutes
        cmd += ["--download-sections", s] + (["--force-keyframes-at-cuts"] if os.environ.get("CLIPENGINE_EXACT_CUTS") else [])
    cmd.append(url)
    run(cmd, timeout=3600)


def ingest(ref: str, max_full_minutes: float = 75.0, use_chat: bool = True, allowed=None) -> Source:
    if is_url(ref):
        return _ingest_url(ref, max_full_minutes, use_chat, allowed)
    return _ingest_file(ref)


def _ingest_file(path: str) -> Source:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    st = p.stat()
    wd = WORK / f"file-{sha1(f'{p}:{st.st_size}:{int(st.st_mtime)}')}"
    wd.mkdir(parents=True, exist_ok=True)
    meta = ffprobe(p)
    info = {}
    side = p.with_suffix(".info.json")
    if not side.exists():
        alt = p.parent / (p.stem + ".info.json")
        side = alt if alt.exists() else side
    if side.exists():
        try:
            info = json.loads(side.read_text())
        except Exception:
            info = {}
    src = Source(ref=str(p), kind="file", workdir=str(wd), title=info.get("title") or p.stem,
                 duration=meta["duration"], width=meta["width"], height=meta["height"],
                 parts=[Part(str(p), 0.0, meta["duration"], ["whole file"])],
                 heatmap=info.get("heatmap") or [], chapters=info.get("chapters") or [],
                 uploader=info.get("uploader") or info.get("channel") or "",
                 webpage_url=info.get("webpage_url") or "")
    write_json(wd / "source.json", src.to_json())
    if info:
        write_json(wd / "info.json", info)
    return src


def restrict_windows(windows: list, allowed, duration: float) -> tuple[list, list]:
    """Clip hot windows to the brief's allowed source ranges; returns (kept, dropped)."""
    if not allowed:
        return windows, []
    kept, dropped = [], []
    for w in windows:
        best = None
        for a, b in allowed:
            b = duration if b is None else b
            s, e = max(w["start"], a), min(w["end"], b)
            if e - s >= 30 and (best is None or e - s > best[1] - best[0]):
                best = (s, e)
        if best:
            kept.append({**w, "start": best[0], "end": best[1],
                         "reasons": list(w.get("reasons", [])) + (["clipped to allowed range"] if best != (w["start"], w["end"]) else [])})
        else:
            dropped.append(w)
    return kept, dropped


def _ingest_url(url: str, max_full_minutes: float, use_chat: bool, allowed=None) -> Source:
    wd = WORK / f"url-{sha1(url)}"
    wd.mkdir(parents=True, exist_ok=True)
    info_path = wd / "info.json"
    if info_path.exists():
        info = json.loads(info_path.read_text())
    else:
        log(f"probing {url}")
        info = probe_url(url)
        info_path.write_text(json.dumps(info))
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise RuntimeError("Live streams are not supported in the week-1 prototype (live mode is week 3).")
    duration = float(info.get("duration") or 0)
    heatmap, chapters = info.get("heatmap") or [], info.get("chapters") or []
    chat = []
    if use_chat and (info.get("was_live") or "twitch.tv" in url):
        home = os.environ.get("HOME")
        try:
            log("fetching public chat replay (best effort)")
            chat, err = hotwindows.fetch_chat_messages(url, timeout=600)
            if err:
                log(f"chat replay skipped: {err[:120]}")
        finally:
            if home:
                os.environ["HOME"] = home

    parts: list[Part] = []
    plan = {}
    if duration <= max_full_minutes * 60:
        out = wd / "source.mp4"
        if not out.exists():
            log(f"downloading full source ({duration/60:.1f} min)")
            _download(url, str(wd / "source.%(ext)s"))
        meta = ffprobe(out)
        parts = [Part(str(out), 0.0, meta["duration"], ["whole video"])]
        w, h = meta["width"], meta["height"]
    else:
        plan = hotwindows.plan_windows(duration, signals={"messages": chat, "heatmap": heatmap, "chapters": chapters})
        if not chat and not heatmap and not os.environ.get("CLIPENGINE_NO_PRESCAN"):
            from .prescan import audio_windows
            aw, ainfo = audio_windows(url, wd, duration, allowed, _ytdlp())
            plan["prescan"] = ainfo
            if aw:
                found = aw + [dict(w, score=w.get("score", 1.0) * 0.5) for w in plan["windows"] if "chapter" in " ".join(w.get("reasons", []))]
                plan = {**plan, "mode": "scan", "signals": ["audio-prescan"] + [s for s in plan["signals"] if s != "fallback"],
                        "windows": hotwindows.merge_and_pad(found, duration, top_k=8)}
        if allowed:
            kept, dropped = restrict_windows(plan["windows"], allowed, duration)
            plan["dropped_outside_allowed"] = dropped
            if not kept:  # no hot window inside the allowed footage: take the allowed ranges themselves
                rng = [(a, min(duration if b is None else b, a + 2700)) for a, b in allowed]
                kept = hotwindows.plan_windows(duration, ranges=rng)["windows"]
                plan["signals"] = list(plan.get("signals", [])) + ["allowed-range fallback"]
            log(f"allowed ranges {allowed}: kept {len(kept)} window(s), dropped {len(dropped)} outside")
            plan["windows"] = kept
        mx = int(os.environ.get("CLIPENGINE_MAX_WINDOWS", "0") or 0)
        if mx and len(plan["windows"]) > mx:  # bound download time: keep the top-scored windows
            plan["windows"] = sorted(sorted(plan["windows"], key=lambda w: -float(w.get("score") or 0))[:mx],
                                     key=lambda w: w["start"])
        log(f"long source ({duration/60:.0f} min): downloading {len(plan['windows'])} hot windows via {plan['signals']}")
        w = h = 0
        from concurrent.futures import ThreadPoolExecutor

        from . import hls
        hls_fmt = hls.pick_format(info) if "twitch.tv" in url else None

        def _get(i_win):
            i, win = i_win
            out = wd / f"part_{int(win['start'])}-{int(win['end'])}.mp4"  # keyed by window, so cached parts survive a changed window list
            side = out.with_suffix(".offset.json")
            if not out.exists():
                if hls_fmt:
                    t0 = hls.download_section(hls_fmt["url"], win["start"], win["end"], out)
                    side.write_text(json.dumps({"offset": t0}))
                else:
                    _download(url, str(out.with_suffix(".%(ext)s")), [hotwindows.section_arg(win["start"], win["end"])])
            return out
        # parallel section downloads: a single HLS section stream runs at ~1 MB/s, four together ~4x
        with ThreadPoolExecutor(int(os.environ.get("CLIPENGINE_DL_WORKERS", "2" if hls_fmt else "4"))) as ex:
            outs = list(ex.map(_get, enumerate(plan["windows"])))
        for i, win in enumerate(plan["windows"]):
            out = outs[i]
            meta = ffprobe(out)
            w, h = meta["width"], meta["height"]
            # stream-copied sections start at the keyframe before the requested time: shift the offset back
            side = out.with_suffix(".offset.json")
            if side.exists():  # HLS segments: exact start time of the first segment
                off = float(json.loads(side.read_text())["offset"])
            else:
                lead = max(0.0, meta["duration"] - (win["end"] - win["start"])) if not os.environ.get("CLIPENGINE_EXACT_CUTS") else 0.0
                off = float(win["start"]) - min(lead, 10.0)
            parts.append(Part(str(out), off, meta["duration"], win.get("reasons", [])))
    src = Source(ref=url, kind="url", workdir=str(wd), title=info.get("title") or url, duration=duration,
                 width=w, height=h, parts=parts, heatmap=heatmap, chapters=chapters, chat=chat,
                 uploader=info.get("uploader") or info.get("channel") or "",
                 webpage_url=info.get("webpage_url") or url, plan=plan)
    write_json(wd / "source.json", src.to_json())
    return src
