"""A built-in pretend campaign for the demo and the tests. Nothing here touches a real site.

It answers, offline, the same requests the sniper makes for real:
* YouTube Data API: channels (handle @clipenginedemo), playlistItems (with ETag / 304), videos (duration, live);
* Drive API: a folder with videos, a subfolder and a "Campaign rules" Doc, file metadata and text export;
* https://campaign.example: robots.txt, an RSS feed of drops, a rules page, and a /private/ area robots.txt forbids.

`World.advance()` drops a new episode on YouTube (and every other time a new file in the Drive folder, and an edit to
the rules), which is what the page's "Drop a new demo video" button calls. State is saved under the sniper folder so
the page and the CLI see the same world.
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse

from .fetch import Resp, urllib_transport

DEMO_KEY = "AIzaDEMO-clipengine-offline-only"
HANDLE = "@clipenginedemo"
UPLOADS = "UUclipengineDemoPodcast0"
FOLDER = "DEMOfolder0clipengine"
SUBFOLDER = "DEMOsubfolder0clipengine"
BONUS = "DEMObonusfolder0clipengine"
DOC = "DEMOrulesdoc0clipengine"
SITE = "https://campaign.example"
GOOGLE_IDS = (UPLOADS, FOLDER, SUBFOLDER, BONUS, DOC, HANDLE, "demoEp", "DEMOfile")

RULES = [
    "Demo Podcast clipping campaign — rules",
    "Pay: $1.50 per 1,000 views, max $300 per clip. Budget $5,000.",
    "Post on TikTok, YouTube Shorts and Instagram Reels.",
    "Every clip needs #demopodcast in the caption and the on-screen credit 'Demo Podcast'.",
    "No clips over 60 seconds. No reuploads of other clippers' edits.",
    f"Source footage: https://drive.google.com/drive/folders/{FOLDER}",
    f"Bonus B-roll: https://drive.google.com/drive/folders/{BONUS}",
    "Full episodes go up on https://www.youtube.com/@clipenginedemo",
]
EDITS = [
    ("No clips over 60 seconds.", "No clips over 45 seconds."),
    ("max $300 per clip", "max $200 per clip"),
    ("Every clip needs #demopodcast", "Every clip needs #demopodcast and #ad"),
]


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class World:
    def __init__(self, now: float | None = None, path=None):
        self.path = path
        now = now or time.time()
        self.youtube = [
            {"id": "demoEp00001", "title": "Demo Podcast #1 — how we started", "at": now - 9 * 86400, "dur": "PT1H12M4S"},
            {"id": "demoEp00002", "title": "Demo Podcast #2 — the money episode", "at": now - 30 * 3600, "dur": "PT58M30S"},
        ]
        self.drive = [{"id": "DEMOfile0001clipengine", "name": "ep1-raw.mp4", "at": now - 9 * 86400, "dur": 4300000,
                       "folder": FOLDER},
                      {"id": "DEMOfile0002clipengine", "name": "ep2-raw.mp4", "at": now - 30 * 3600, "dur": 3510000,
                       "folder": SUBFOLDER}]
        self.rules = list(RULES)
        self.rules_at = now - 9 * 86400
        self.drops = 0
        self.live_next = False

    # ---- persistence (demo page + CLI share one world)
    @classmethod
    def load(cls, path) -> "World":
        w = cls(path=path)
        if path and path.exists():
            w.__dict__.update(json.loads(path.read_text()))
            w.path = path
        return w

    def save(self) -> None:
        if self.path:
            d = {k: v for k, v in self.__dict__.items() if k != "path"}
            self.path.write_text(json.dumps(d))

    # ---- what the demo button does
    def advance(self, now: float | None = None) -> dict:
        now = now or time.time()
        self.drops += 1
        n = len(self.youtube) + 1
        ep = {"id": f"demoEp{n:05d}", "title": f"Demo Podcast #{n} — new episode", "at": now,
              "dur": "PT1H3M10S", "live": self.live_next}
        self.youtube.insert(0, ep)
        self.live_next = False
        did = []
        did.append(f"YouTube: '{ep['title']}'")
        if self.drops % 2 == 1:
            f = {"id": f"DEMOfile{n:04d}clipengine", "name": f"ep{n}-raw.mp4", "at": now, "dur": 3790000,
                 "folder": FOLDER}
            self.drive.insert(0, f)
            did.append(f"Drive: {f['name']}")
        if self.drops % 2 == 0 and self.drops // 2 - 1 < len(EDITS):
            a, b = EDITS[self.drops // 2 - 1]
            self.rules = [ln.replace(a, b) for ln in self.rules]
            self.rules_at = now
            did.append(f"rules: '{a}' -> '{b}'")
        self.save()
        return {"dropped": did}

    def end_live(self) -> None:
        for v in self.youtube:
            v["live"] = False
        self.save()

    # ---- the pretend internet
    def handles(self, url: str) -> bool:
        if url.startswith(SITE) or url.startswith("mock:"):
            return True
        return "googleapis.com" in url and any(x in urllib.parse.unquote(url) for x in GOOGLE_IDS)

    def transport(self, url: str, headers: dict) -> Resp:
        u = urllib.parse.urlsplit(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.netloc == "campaign.example":
            return self._site(u.path, headers, url)
        if "googleapis.com" in u.netloc:
            return self._google(u.path, q, headers, url)
        return Resp(404, {}, b"not found", url)

    def _json(self, obj, url, status=200, etag=None) -> Resp:
        h = {"content-type": "application/json; charset=UTF-8"}
        if etag:
            h["etag"] = etag
        return Resp(status, h, json.dumps(obj).encode(), url)

    def _google(self, path: str, q: dict, headers: dict, url: str) -> Resp:
        if not q.get("key"):
            return self._json({"error": {"code": 403, "message": "API key missing"}}, url, 403)
        if path == "/youtube/v3/channels":
            if q.get("forHandle") == HANDLE:
                return self._json({"items": [{"id": "UCclipengineDemoPodcast0",
                                              "snippet": {"title": "Demo Podcast"},
                                              "contentDetails": {"relatedPlaylists": {"uploads": UPLOADS}}}]}, url)
            return self._json({"items": []}, url)
        if path == "/youtube/v3/playlistItems" and q.get("playlistId") == UPLOADS:
            vids = [v for v in self.youtube][: int(q.get("maxResults", 15))]
            etag = '"' + hashlib.sha1(json.dumps(vids).encode()).hexdigest()[:16] + '"'
            if headers.get("If-None-Match") == etag:
                return Resp(304, {"etag": etag}, b"", url)
            return self._json({"etag": etag, "items": [
                {"snippet": {"title": v["title"], "publishedAt": _iso(v["at"]),
                             "resourceId": {"kind": "youtube#video", "videoId": v["id"]}},
                 "contentDetails": {"videoId": v["id"], "videoPublishedAt": _iso(v["at"])}} for v in vids]},
                url, etag=etag)
        if path == "/youtube/v3/videos":
            ids = set(q.get("id", "").split(","))
            return self._json({"items": [
                {"id": v["id"], "snippet": {"title": v["title"], "liveBroadcastContent": "live" if v.get("live") else "none"},
                 "contentDetails": {"duration": "P0D" if v.get("live") else v["dur"]}}
                for v in self.youtube if v["id"] in ids]}, url)
        if path == "/drive/v3/files":
            folder = q.get("q", "").split("'")[1] if "'" in q.get("q", "") else ""
            files = []
            if folder == FOLDER:
                files.append({"id": SUBFOLDER, "name": "Episode 2", "mimeType": "application/vnd.google-apps.folder"})
                files.append({"id": DOC, "name": "Campaign rules", "mimeType": "application/vnd.google-apps.document",
                              "modifiedTime": _iso(self.rules_at), "createdTime": _iso(self.rules_at)})
            if folder == BONUS:
                files.append({"id": "DEMObroll0001clipengine", "name": "broll.mp4", "mimeType": "video/mp4",
                              "createdTime": _iso(time.time() - 86400)})
            for f in self.drive:
                if f["folder"] == folder:
                    files.append({"id": f["id"], "name": f["name"], "mimeType": "video/mp4",
                                  "createdTime": _iso(f["at"]), "modifiedTime": _iso(f["at"]),
                                  "videoMediaMetadata": {"durationMillis": str(f["dur"])}})
            if folder not in (FOLDER, SUBFOLDER, BONUS):
                return self._json({"error": {"code": 404, "message": "File not found"}}, url, 404)
            return self._json({"files": files}, url)
        if path == f"/drive/v3/files/{DOC}":
            return self._json({"id": DOC, "name": "Campaign rules", "mimeType": "application/vnd.google-apps.document",
                               "modifiedTime": _iso(self.rules_at)}, url)
        if path == f"/drive/v3/files/{DOC}/export":
            return Resp(200, {"content-type": "text/plain; charset=utf-8"},
                        ("\ufeff" + "\r\n".join(self.rules)).encode(), url)
        return self._json({"error": {"code": 404, "message": "not found"}}, url, 404)

    def _site(self, path: str, headers: dict, url: str) -> Resp:
        if path == "/robots.txt":
            return Resp(200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /private/\n", url)
        if path == "/drops.xml":
            items = "".join(
                f"<item><title>{v['title']}</title><link>https://www.youtube.com/watch?v={v['id']}</link>"
                f"<pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S +0000', time.gmtime(v['at']))}</pubDate></item>"
                for v in self.youtube)
            lm = time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime(max(v["at"] for v in self.youtube)))
            if headers.get("If-Modified-Since") == lm:
                return Resp(304, {"last-modified": lm}, b"", url)
            body = f'<?xml version="1.0"?><rss version="2.0"><channel><title>Drops</title>{items}</channel></rss>'
            return Resp(200, {"content-type": "application/rss+xml", "last-modified": lm}, body.encode(), url)
        if path == "/rules":
            lis = "".join(f"<li>{ln}</li>" for ln in self.rules)
            body = (f"<html><head><title>Demo campaign</title><script>var x=1;</script></head><body><h1>Rules</h1>"
                    f"<ul>{lis}</ul><a href='https://www.youtube.com/watch?v={self.youtube[0]['id']}'>latest</a>"
                    f"</body></html>")
            return Resp(200, {"content-type": "text/html; charset=utf-8"}, body.encode(), url)
        if path == "/members":
            return Resp(200, {"content-type": "text/html"}, b"<form>sign in</form>", SITE + "/login?next=/members")
        if path == "/slow":
            return Resp(429, {"retry-after": "120"}, b"", url)
        if path.startswith("/private/"):
            return Resp(200, {"content-type": "text/html"}, b"<p>secret</p>", url)
        return Resp(404, {}, b"", url)


def world_path():
    from .store import home
    return home() / "demo-world.json"


def world() -> World:
    return World.load(world_path())


def routing_transport(real=None):
    """Demo addresses go to the saved pretend world, everything else to the real (polite) transport."""
    real = real or urllib_transport

    def t(url: str, headers: dict) -> Resp:
        w = world()
        if w.handles(url):
            return w.transport(url, headers)
        return real(url, headers)
    t.is_local = lambda url: world().handles(url)
    return t


def add_demo(con) -> dict:
    """Create (or return) the demo campaign: a YouTube channel, a rules Doc and a Drive folder, all pretend."""
    from . import store as T
    for c in T.campaigns(con):
        if c.get("demo"):
            return c
    w = world()
    w.save()
    c = T.add_campaign(con, {"name": "Demo Podcast (pretend)", "demo": 1, "mode": "auto", "max_age_h": 48,
                             "backfill": 1, "hold_on_rules": 1, "n": 6})
    T.add_source(con, c["id"], f"https://www.youtube.com/{HANDLE}", 5)
    T.add_source(con, c["id"], f"https://docs.google.com/document/d/{DOC}/edit", 10)
    T.add_source(con, c["id"], f"https://drive.google.com/drive/folders/{FOLDER}", 5)
    return T.campaign(con, c["id"])
