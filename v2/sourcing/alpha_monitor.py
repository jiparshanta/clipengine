"""Hidden Alpha Radar: poll a watchlist of underserved sources and queue every new upload or replay for clipping.

    python -m v2.sourcing.alpha_monitor --watchlist sources.yaml --once      # one poll, queue what is new
    python -m v2.sourcing.alpha_monitor --watchlist sources.yaml             # poll every --interval seconds
    python -m v2.sourcing.alpha_monitor --watchlist sources.yaml --dry-run   # show what would be queued
    python -m v2.run monitor --watchlist sources.yaml --once --run           # also run the queued jobs here

Source types (see v2/sourcing/sources.example.yaml):
  rss       RSS 2.0 or Atom feed (podcasts, blogs, YouTube's channel feed). The item's video-platform link is
            preferred, else its media enclosure, else its link.
  youtube   a channel or playlist page, listed with `yt-dlp --flat-playlist`.
  twitch    a channel: its past broadcasts (archives) are listed.
  kick      a channel: its VODs are listed (best effort, Kick changes its pages often).
  x_spaces  one or more Space URLs: each is queued once its replay is available.

The first poll of a source only records what is already there (so a new watchlist does not flood the queue) and
queues the newest `backfill` items. Live streams are skipped: `python -m v2.run --live` is the tool for those.
Seen ids live in <queue_dir>/alpha/state.json. Jobs go into the normal queue (kind "run") with the source's brand,
niche and --translate-to settings, and run in the dashboard worker or with `--run`.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .. import log
from ..config import Settings, get
from ..pipeline import ffmpeg_cmd as fc
from ..pipeline import ingest

SOURCE_TYPES = ("rss", "youtube", "twitch", "kick", "x_spaces")
MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_SEEN = 500
USER_AGENT = "Mozilla/5.0 (compatible; ClipEngine-alpha-monitor/2)"


# --------------------------------------------------------------------------- watchlist
class WatchDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")
    campaign: str | None = None
    brief: str | None = Field(None, description="campaign_brief.json applied to every job")
    niche: str | None = None
    brand: str | None = None
    translate_to: str | None = None
    source_lang: str | None = None
    max_age_hours: float = Field(72, gt=0, description="ignore items published longer ago than this")
    backfill: int = Field(0, ge=0, le=20, description="on the first poll of a source, queue its newest N items")
    limit: int = Field(10, ge=1, le=50, description="items listed per source per poll")
    max_render: int | None = None


class WatchSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    type: Literal["rss", "youtube", "twitch", "kick", "x_spaces"]
    url: str | None = None
    urls: list[str] = Field(default_factory=list)
    enabled: bool = True
    campaign: str | None = None
    brief: str | None = None
    niche: str | None = None
    brand: str | None = None
    translate_to: str | None = None
    source_lang: str | None = None
    max_age_hours: float | None = Field(None, gt=0)
    backfill: int | None = Field(None, ge=0, le=20)
    limit: int | None = Field(None, ge=1, le=50)
    max_render: int | None = None
    allow_audio: bool = Field(False, description="queue audio-only enclosures (rendering them needs a video track)")

    @field_validator("url")
    @classmethod
    def _http(cls, v):
        if v is not None and not ingest.is_url(v):
            raise ValueError("url must start with http:// or https://")
        return v

    @model_validator(mode="after")
    def _has_url(self):
        if self.type == "x_spaces":
            if self.url:
                self.urls = [self.url, *self.urls]
                self.url = None
            if not self.urls or not all(ingest.is_url(u) for u in self.urls):
                raise ValueError("x_spaces needs `urls` (or `url`) with http(s) Space links")
        elif not self.url:
            raise ValueError(f"{self.type} source needs `url`")
        return self

    def get(self, key: str, defaults: WatchDefaults):
        v = getattr(self, key)
        return getattr(defaults, key) if v is None else v


class Watchlist(BaseModel):
    model_config = ConfigDict(extra="forbid")
    defaults: WatchDefaults = Field(default_factory=WatchDefaults)
    watch: list[WatchSource] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self):
        names = [s.name for s in self.watch]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"duplicate source names: {sorted(dup)}")
        return self


def load_watchlist(path: str | Path) -> Watchlist:
    data = yaml.safe_load(Path(path).read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping with `defaults` and `watch`")
    return Watchlist.model_validate(data)


# --------------------------------------------------------------------------- items
@dataclass
class Item:
    source: str
    id: str
    url: str
    title: str = ""
    published: datetime | None = None
    live: bool = False          # live now or scheduled: not clippable as a replay yet
    extra: dict = field(default_factory=dict)


def _ts(v) -> datetime | None:
    """RFC 822 (RSS), ISO 8601 (Atom), a unix timestamp or yt-dlp's YYYYMMDD, as an aware UTC datetime."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), tz=timezone.utc)
        s = str(v).strip()
        if re.fullmatch(r"\d{8}", s):
            return datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc)
        if re.fullmatch(r"\d{9,11}(\.\d+)?", s):
            return datetime.fromtimestamp(float(s), tz=timezone.utc)
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            d = parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def is_audio_url(url: str) -> bool:
    return Path(urlparse(url).path or "").suffix.lower() in ingest.AUDIO_EXT


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child(el, name: str):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _children(el, name: str):
    return [c for c in el if _local(c.tag) == name]


def _text(el, name: str) -> str:
    c = _child(el, name)
    return (c.text or "").strip() if c is not None and c.text else ""


def _pick_url(links: list[str], enclosures: list[str]) -> str | None:
    """A YouTube/Twitch/Kick/X link wins (best quality and a clean id), then the media enclosure, then the page."""
    links = [u for u in links if ingest.is_url(u)]
    enclosures = [u for u in enclosures if ingest.is_url(u)]
    for u in links + enclosures:
        if ingest.classify(u) != "url":
            return u
    return (enclosures or links or [None])[0]


def parse_feed(xml_text: str | bytes, source: str) -> list[Item]:
    """RSS 2.0 `<item>`s and Atom `<entry>`s (YouTube channel feeds included), newest first when dated."""
    root = ET.fromstring(xml_text)
    out: list[Item] = []
    if _local(root.tag) == "feed":
        entries, atom = _children(root, "entry"), True
    else:
        chan = _child(root, "channel")
        entries, atom = _children(chan if chan is not None else root, "item"), False
    for e in entries:
        title = _text(e, "title")
        links, encl = [], []
        if atom:
            for ln in _children(e, "link"):
                href = ln.get("href")
                if href and ln.get("rel", "alternate") in ("alternate", "enclosure"):
                    (encl if ln.get("rel") == "enclosure" else links).append(href)
            vid = _text(e, "videoId")
            if vid and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
                links.insert(0, f"https://www.youtube.com/watch?v={vid}")
            ident = _text(e, "id") or vid
            published = _ts(_text(e, "published") or _text(e, "updated"))
        else:
            if _text(e, "link"):
                links.append(_text(e, "link"))
            for en in _children(e, "enclosure"):
                if en.get("url"):
                    encl.append(en.get("url"))
            for mc in _children(e, "content"):     # media:content
                if mc.get("url"):
                    encl.append(mc.get("url"))
            ident = _text(e, "guid")
            published = _ts(_text(e, "pubDate") or _text(e, "date"))
        url = _pick_url(links, encl)
        if not url:
            continue
        out.append(Item(source=source, id=(ident or url)[:300], url=url, title=title[:300], published=published))
    return _newest_first(out)


def _newest_first(items: list[Item]) -> list[Item]:
    """Dated items newest first; undated ones keep the order the source listed them in (usually newest first)."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(items, key=lambda i: i.published or epoch, reverse=True) if all(i.published for i in items) else items


def listing_url(kind: str, url: str) -> str:
    """The page that lists a channel's replays: YouTube /videos, Twitch archives, Kick /videos."""
    p = urlparse(url)
    path = [s for s in (p.path or "").split("/") if s]
    if kind == "youtube":
        if "list" in (p.query or "") or (path and path[-1] in ("videos", "streams", "shorts", "podcasts")) \
                or (path and path[0] in ("watch", "playlist")):
            return url
        return url.rstrip("/") + "/videos"
    if kind == "twitch" and len(path) == 1:
        return f"https://www.twitch.tv/{path[0]}/videos?filter=archives&sort=time"
    if kind == "kick" and len(path) == 1:
        return f"https://kick.com/{path[0]}/videos"
    return url


def _entry_url(kind: str, e: dict) -> str | None:
    u = e.get("webpage_url") or e.get("url")
    if u and ingest.is_url(u):
        return u
    vid = e.get("id")
    if kind == "youtube" and vid:
        return f"https://www.youtube.com/watch?v={vid}"
    if kind == "twitch" and vid:
        return f"https://www.twitch.tv/videos/{str(vid).lstrip('v')}"
    return None


def parse_listing(data: dict, kind: str, source: str) -> list[Item]:
    """`yt-dlp --flat-playlist -J` output; nested playlists (a channel's tabs) are flattened."""
    out: list[Item] = []

    def walk(entries):
        for e in entries or []:
            if not isinstance(e, dict):
                continue
            if e.get("_type") == "playlist" and e.get("entries") is not None:
                walk(e["entries"])
                continue
            url = _entry_url(kind, e)
            if not url:
                continue
            status = e.get("live_status") or ""
            out.append(Item(source=source, id=str(e.get("id") or url)[:300], url=url, title=(e.get("title") or "")[:300],
                            published=_ts(e.get("timestamp") or e.get("release_timestamp") or e.get("upload_date")),
                            live=bool(e.get("is_live")) or status in ("is_live", "is_upcoming"),
                            extra={"duration": e.get("duration")}))

    walk(data.get("entries"))
    return _newest_first(out)


# --------------------------------------------------------------------------- fetchers (injectable for tests)
def http_get(url: str, timeout: float = 20.0) -> bytes:
    import httpx
    with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > MAX_FEED_BYTES:
                    raise ValueError(f"feed larger than {MAX_FEED_BYTES // 1024 // 1024} MB: {url}")
            return bytes(buf)


def ytdlp_json(cmd: list[str], timeout: float = 180) -> dict:
    return json.loads(ingest.run(cmd, timeout=timeout).stdout or "{}")


@dataclass
class Fetchers:
    get: Callable[[str], bytes] = http_get
    ytdlp: Callable[[list[str]], dict] = ytdlp_json


def fetch_items(src: WatchSource, limit: int, settings: Settings, f: Fetchers) -> list[Item]:
    if src.type == "rss":
        return parse_feed(f.get(src.url), src.name)[:limit]
    if src.type in ("youtube", "twitch", "kick"):
        cmd = fc.ytdlp_list_cmd(listing_url(src.type, src.url), kind=src.type, limit=limit,
                                impersonate=settings.impersonate, user_agent=settings.kick_user_agent,
                                ytdlp=ingest.tool("yt-dlp") if f.ytdlp is ytdlp_json else "yt-dlp")
        return parse_listing(f.ytdlp(cmd), src.type, src.name)[:limit]
    items = []
    for u in src.urls:                      # x_spaces: one probe per Space
        kind = ingest.classify(u)
        cmd = fc.ytdlp_probe_cmd(u, kind=kind, impersonate=settings.impersonate, user_agent=settings.kick_user_agent,
                                 ytdlp=ingest.tool("yt-dlp") if f.ytdlp is ytdlp_json else "yt-dlp")
        try:
            info = f.ytdlp(cmd)
        except Exception as e:  # a Space that is not up yet or was deleted
            log.event(f"alpha: {src.name}: {u}: not available yet ({type(e).__name__})")
            continue
        status = info.get("live_status") or ""
        items.append(Item(source=src.name, id=str(info.get("id") or u), url=info.get("webpage_url") or u,
                          title=(info.get("title") or "")[:300],
                          published=_ts(info.get("timestamp") or info.get("release_timestamp") or info.get("upload_date")),
                          live=bool(info.get("is_live")) or status in ("is_live", "is_upcoming")))
    return items


# --------------------------------------------------------------------------- state
class State:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text()) if path.exists() else {}
        except (OSError, json.JSONDecodeError):
            log.warn(f"alpha: {path} unreadable, starting a new state")
            self.data = {}

    def src(self, name: str) -> dict:
        return self.data.setdefault(name, {"seen": [], "baselined": False, "last_poll": None, "last_error": None})

    def seen(self, name: str, item_id: str) -> bool:
        return item_id in self.src(name)["seen"]

    def mark(self, name: str, item_id: str) -> None:
        s = self.src(name)
        if item_id not in s["seen"]:
            s["seen"].append(item_id)
            del s["seen"][:-MAX_SEEN]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, default=str))
        os.replace(tmp, self.path)


def state_path(settings: Settings) -> Path:
    return settings.queue_dir / "alpha" / "state.json"


# --------------------------------------------------------------------------- poll
@dataclass
class PollResult:
    queued: list[dict] = field(default_factory=list)       # {source, ref, title, job_id}
    skipped: list[dict] = field(default_factory=list)      # {source, ref, reason}
    errors: list[str] = field(default_factory=list)


def _brief_for(src: WatchSource, wl: Watchlist):
    from ..schemas import CampaignBrief
    path = src.get("brief", wl.defaults)
    return CampaignBrief.load(path, campaign_id=src.get("campaign", wl.defaults) or f"alpha_{src.name}",
                              niche=src.get("niche", wl.defaults))


def poll(wl: Watchlist, settings: Settings, *, queue=None, fetchers: Fetchers | None = None, dry_run: bool = False,
         now: datetime | None = None, only: list[str] | None = None, mock: bool | None = None) -> PollResult:
    """One pass over the watchlist. New items are submitted to `queue` (a JobQueue); in dry-run nothing is queued
    and the state is not saved."""
    f = fetchers or Fetchers()
    now = now or datetime.now(timezone.utc)
    st = State(state_path(settings))
    res = PollResult()
    if queue is None and not dry_run:
        from ..app.queue import JobQueue
        queue = JobQueue(settings)
    for src in wl.watch:
        if not src.enabled or (only and src.name not in only):
            continue
        s = st.src(src.name)
        limit = src.get("limit", wl.defaults)
        try:
            items = fetch_items(src, limit, settings, f)
        except Exception as e:
            msg = f"{src.name}: {type(e).__name__}: {str(e)[:300]}"
            log.warn(f"alpha: {msg}")
            res.errors.append(msg)
            s["last_error"] = msg
            continue
        s["last_error"] = None
        s["last_poll"] = now.isoformat(timespec="seconds")
        max_age = timedelta(hours=src.get("max_age_hours", wl.defaults))
        first = not s["baselined"]
        backfill = src.get("backfill", wl.defaults)
        fresh = [i for i in items if not st.seen(src.name, i.id)]
        to_queue: list[Item] = []
        for n, it in enumerate(fresh):
            if it.live:
                res.skipped.append({"source": src.name, "ref": it.url, "reason": "live or upcoming"})
                continue                                         # not marked: queued once the replay is up
            if it.published and now - it.published > max_age:
                reason = "older than max_age_hours"
            elif is_audio_url(it.url) and not src.allow_audio:
                reason = "audio-only enclosure (no video to clip)"
            elif first and len(to_queue) >= backfill:
                reason = "baseline (first poll)"
            else:
                to_queue.append(it)
                continue
            res.skipped.append({"source": src.name, "ref": it.url, "reason": reason})
            if not dry_run:
                st.mark(src.name, it.id)
        for it in to_queue:
            entry = {"source": src.name, "ref": it.url, "title": it.title,
                     "published": it.published.isoformat() if it.published else None, "job_id": None}
            if not dry_run:
                try:
                    job = queue.submit(it.url, _brief_for(src, wl), mock=mock, max_render=src.get("max_render", wl.defaults),
                                       options={k: src.get(k, wl.defaults) for k in ("brand", "translate_to", "source_lang")},
                                       origin=f"alpha:{src.name}")
                except Exception as e:
                    res.errors.append(f"{src.name}: could not queue {it.url}: {type(e).__name__}: {e}")
                    continue
                entry["job_id"] = job["id"]
                st.mark(src.name, it.id)
            res.queued.append(entry)
        if not dry_run:
            s["baselined"] = True
    if not dry_run:
        st.save()
    return res


def watch(path: str | Path, settings: Settings, *, interval: float = 900, once: bool = False, run_jobs: bool = False,
          dry_run: bool = False, mock: bool | None = None, max_polls: int | None = None) -> list[PollResult]:
    from ..app.queue import JobQueue
    q = None if dry_run else JobQueue(settings)
    results, n = [], 0
    while True:
        wl = load_watchlist(path)                               # re-read: edits apply on the next poll
        r = poll(wl, settings, queue=q, dry_run=dry_run, mock=mock)
        results.append(r)
        _print(r, dry_run)
        if run_jobs and q and r.queued:
            for j in q.drain():
                print(f"  {j['status']:<7} {j['ref'][:70]}" + (f"  {j['error']}" if j.get("error") else ""))
        n += 1
        if once or (max_polls and n >= max_polls):
            return results
        time.sleep(max(60.0, interval))


def _print(r: PollResult, dry_run: bool) -> None:
    verb = "would queue" if dry_run else "queued"
    print(f"alpha: {verb} {len(r.queued)}, skipped {len(r.skipped)}, errors {len(r.errors)}")
    for q in r.queued:
        print(f"  + {q['source']:<20} {q['ref'][:80]}  {q['title'][:60]}")
    for e in r.errors:
        print(f"  ! {e}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.sourcing.alpha_monitor", description=__doc__.split("\n\n")[0])
    p.add_argument("--watchlist", default="sources.yaml")
    p.add_argument("--once", action="store_true", help="poll once and exit")
    p.add_argument("--interval", type=float, default=900, help="seconds between polls (minimum 60)")
    p.add_argument("--dry-run", action="store_true", help="list what would be queued; change nothing")
    p.add_argument("--run", action="store_true", help="run the queued jobs in this process")
    p.add_argument("--mock", action="store_true", help="queue jobs with the mocked scorer")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    log.setup(logging.DEBUG if a.verbose else logging.INFO)
    if not Path(a.watchlist).exists():
        raise SystemExit(f"{a.watchlist} not found (start from v2/sourcing/sources.example.yaml)")
    res = watch(a.watchlist, get(), interval=a.interval, once=a.once, run_jobs=a.run, dry_run=a.dry_run,
                mock=True if a.mock else None)
    return 1 if res and res[-1].errors and not res[-1].queued else 0


if __name__ == "__main__":
    sys.exit(main())
