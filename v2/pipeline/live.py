"""`--live`: record a live Twitch / Kick / YouTube channel in rolling 15-minute MP4 chunks and run the pipeline on
each finished chunk while the stream is still going.

    streamlink --stdout <channel> best | ffmpeg -i pipe:0 -c copy -f segment -segment_time 900 ...
        -> v2/queue/live_chunks/<channel>_<YYYYmmdd-HHMMSS>.mp4

* A chunk is finished once ffmpeg has opened the next one, or when the recorder has exited.
* Each chunk is scouted together with the last 60 s of the previous chunk (stream-copy join), so a moment split by
  a chunk boundary is still found. Windows already covered by the previous chunk's run are skipped.
* If streamlink fails before writing anything (a broken plugin), the recorder retries with `yt-dlp -o -`.
* Disk guard: recording stops below `LIVE_MIN_FREE_GB`; chunks older than `LIVE_KEEP_HOURS` are deleted once processed.
* One worker processes chunks in order, so scoring never overlaps itself.
"""
from __future__ import annotations

import json
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .. import log
from ..config import Settings
from . import ffmpeg_cmd as fc
from .ingest import classify, tool

STAMP_RE = re.compile(r"_(\d{8}-\d{6})\.mp4$")


# --------------------------------------------------------------------------- pure helpers (unit-tested)
def channel_slug(url: str) -> str:
    path = [p for p in (urlparse(url).path or "").split("/") if p]
    return re.sub(r"[^A-Za-z0-9_-]+", "", path[0] if path else "live")[:40] or "live"


def chunk_pattern(chunks_dir: Path, url: str) -> str:
    return str(chunks_dir / f"{channel_slug(url)}_%Y%m%d-%H%M%S.mp4")


def chunk_start(path: str | Path) -> float | None:
    """Wall-clock start of a chunk from its strftime name (epoch seconds, local time)."""
    m = STAMP_RE.search(str(path))
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()


def finished_chunks(files: list[Path], recorder_alive: bool) -> list[Path]:
    """All chunks but the newest are finished; the newest is finished only once the recorder has exited."""
    fs = sorted(files, key=lambda p: p.name)
    return fs if not recorder_alive else fs[:-1]


def concat_list(prev: Path | None, prev_duration: float, cur: Path, overlap_s: float) -> str:
    """ffconcat list that prepends the last `overlap_s` seconds of the previous chunk."""
    lines = ["ffconcat version 1.0"]
    if prev is not None and prev_duration > overlap_s + 1:
        lines += [f"file '{prev.as_posix()}'", f"inpoint {prev_duration - overlap_s:.3f}"]
    lines += [f"file '{cur.as_posix()}'"]
    return "\n".join(lines) + "\n"


def free_gb(path: Path) -> float:
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free / 1e9


# --------------------------------------------------------------------------- recorder
class Recorder:
    def __init__(self, url: str, settings: Settings, quality: str = "best"):
        self.url, self.s, self.quality = url, settings, quality
        self.kind = classify(url)
        self.dir = settings.live_chunks
        self.dir.mkdir(parents=True, exist_ok=True)
        self.procs: list[subprocess.Popen] = []
        self.used_fallback = False

    def _start(self, src_cmd: list[str]) -> None:
        seg = fc.segmenter_cmd(chunk_pattern(self.dir, self.url), self.s.live_segment_s)
        p1 = subprocess.Popen(src_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p2 = subprocess.Popen(seg, stdin=p1.stdout, stderr=subprocess.PIPE)
        p1.stdout.close()  # p2 owns the pipe
        self.procs = [p1, p2]

    def start(self) -> None:
        cmd = fc.streamlink_cmd(self.url, self.quality, kind=self.kind, streamlink=tool("streamlink"),
                                user_agent=self.s.kick_user_agent if self.kind == "kick" else None)
        log.event(f"live: recording {self.url} in {self.s.live_segment_s // 60}-minute chunks", kind=self.kind)
        self._start(cmd)

    def alive(self) -> bool:
        return bool(self.procs) and self.procs[-1].poll() is None

    def maybe_fallback(self, chunks_written: int) -> bool:
        """streamlink died before any chunk: switch to yt-dlp once."""
        if self.used_fallback or chunks_written or self.alive():
            return False
        err = (self.procs[0].stderr.read() or b"").decode(errors="replace")[-600:] if self.procs else ""
        log.warn(f"streamlink stopped without output ({err.strip() or 'no error text'}); retrying with yt-dlp")
        self.used_fallback = True
        self._start(fc.ytdlp_live_stdout_cmd(self.url, kind=self.kind, impersonate=self.s.impersonate,
                                             user_agent=self.s.kick_user_agent, ytdlp=tool("yt-dlp")))
        return True

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.send_signal(signal.SIGINT)
        for p in self.procs:
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()


# --------------------------------------------------------------------------- live loop
def run_live(url: str, brief, settings: Settings, *, quality: str = "best", poll_s: float = 10.0,
             max_hours: float | None = None, process=None) -> list[dict]:
    """Record until the stream ends (or Ctrl-C / `max_hours`), processing each finished chunk on a worker thread.
    `process(chunk_path, run_id, skip_spans_wall)` defaults to the full pipeline. Returns one entry per chunk."""
    from ..schemas import CampaignBrief
    brief = brief or CampaignBrief()
    rec = Recorder(url, settings, quality)
    jobs: queue.Queue = queue.Queue()
    done: list[dict] = []
    state_path = settings.live_chunks / f"{channel_slug(url)}_state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"processed": [], "covered": []}
    process = process or (lambda chunk, prev: _process_chunk(chunk, prev, brief, settings, state))

    def worker():
        prev = None
        while True:
            item = jobs.get()
            if item is None:
                return
            try:
                info = process(item, prev)
                done.append(info)
                state["processed"].append(item.name)
                state_path.write_text(json.dumps(state))
            except Exception as e:
                log.warn(f"live chunk {item.name} failed: {type(e).__name__}: {e}")
                done.append({"chunk": item.name, "error": str(e)[:400]})
            prev = item
            _cleanup(settings)

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    queued: set[str] = set(state["processed"])
    t0 = time.time()
    rec.start()
    try:
        while True:
            time.sleep(poll_s)
            files = sorted(settings.live_chunks.glob(f"{channel_slug(url)}_*.mp4"))
            files = [f for f in files if chunk_start(f) and chunk_start(f) >= t0 - 5]  # this session's chunks
            alive = rec.alive()
            if not alive and rec.maybe_fallback(len(files)):
                continue
            for f in finished_chunks(files, alive):
                if f.name not in queued and f.stat().st_size > 0:
                    queued.add(f.name)
                    log.event(f"live: chunk {f.name} finished, queued for scoring")
                    jobs.put(f)
            if not alive:
                log.event("live: stream ended")
                break
            if free_gb(settings.live_chunks) < settings.live_min_free_gb:
                log.warn(f"live: less than {settings.live_min_free_gb:g} GB free, stopping the recording")
                rec.stop()
            if max_hours and time.time() - t0 > max_hours * 3600:
                log.event("live: max hours reached, stopping")
                rec.stop()
    except KeyboardInterrupt:
        log.event("live: stopping (Ctrl-C); the current chunk is finished and processed")
        rec.stop()
        for f in sorted(settings.live_chunks.glob(f"{channel_slug(url)}_*.mp4")):
            if f.name not in queued and (chunk_start(f) or 0) >= t0 - 5 and f.stat().st_size > 0:
                queued.add(f.name)
                jobs.put(f)
    jobs.put(None)
    th.join()
    return done


def _process_chunk(chunk: Path, prev: Path | None, brief, settings: Settings, state: dict) -> dict:
    from . import orchestrate
    from .ingest import ffprobe
    scan = chunk
    offset_wall = chunk_start(chunk) or 0.0
    if prev is not None and prev.exists():
        pdur = ffprobe(prev)["duration"]
        lst = chunk.with_suffix(".ffconcat")
        lst.write_text(concat_list(prev, pdur, chunk, settings.live_overlap_s))
        scan = chunk.with_name(chunk.stem + "_scan.mp4")
        subprocess.run(fc.FFMPEG + ["-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(scan)],
                       check=True, capture_output=True)
        offset_wall = (chunk_start(prev) or offset_wall) + pdur - settings.live_overlap_s
    skip = [(a - offset_wall, b - offset_wall) for a, b in state.get("covered", [])]
    run_id = f"live_{chunk.stem}"
    r = orchestrate.run(orchestrate.RunOptions(ref=str(scan), brief=brief, run_id=run_id, skip_spans=skip), settings)
    state.setdefault("covered", []).extend([(c.start + offset_wall, c.end + offset_wall) for c in r.candidates])
    state["covered"] = state["covered"][-200:]
    return {"chunk": chunk.name, "run_id": r.run_id, "clips": len(r.clips),
            "rendered": sum(1 for c in r.clips if c.get("rendered")), "errors": r.errors}


def _cleanup(settings: Settings) -> None:
    cutoff = time.time() - settings.live_keep_hours * 3600
    for f in settings.live_chunks.glob("*.mp4"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass
