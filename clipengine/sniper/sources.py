"""What a campaign source is, and how to read new videos and rules out of it.

Where campaigns put their source videos (researched Dec 2026):
* Whop Content Rewards has no API for clippers, and its terms forbid automated access. Owners put footage and
  guidelines in a Google Doc or Drive link in the campaign's "Available content" and edit that doc later without
  touching the campaign. So the doc and the folder are what to watch.
* Creators who clip their own streams or podcasts post the long video on YouTube first.
* Some agencies publish a feed or a plain public page of drops.

Kinds
  youtube  channel (/channel/UC.., /@handle, /user/x) or playlist, read with the YouTube Data API v3. YouTube's
           robots.txt disallows /feeds/videos.xml, so the RSS feed is not used. Needs a free Google API key.
  drive    a link-shared Google Drive folder (and up to 2 levels of subfolders), read with the Drive API v3. Videos
           are sources; Google Docs inside are read as campaign rules.
  gdoc     a link-shared Google Doc (rules, "available content"), exported as text with the Drive API. Video links
           in it become sources; folder and channel links become suggestions.
  web      any public RSS/Atom feed or web page, through robots.txt. Feed entries and video links are sources;
           a page's text is tracked as rules.
"""
from __future__ import annotations

import html as htmlmod
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from datetime import datetime

from .fetch import Fetcher, SourceError

GOOGLE = os.environ.get("CLIPENGINE_SNIPER_GOOGLE_BASE") or "https://www.googleapis.com"
INTERVALS = {"youtube": (600, 300), "drive": (600, 300), "gdoc": (1800, 600), "web": (1800, 900)}  # (default, floor) s
KINDS = tuple(INTERVALS)
VIDEO_EXT = re.compile(r"\.(mp4|mov|mkv|webm|m4v)(\?|$)", re.I)


@dataclass
class Item:
    key: str                 # yt:<id> | drive:<id> | url:<url>
    url: str                 # what `clipengine run` gets (a drive item is downloaded through the API first)
    title: str = ""
    published: float | None = None
    duration: float | None = None   # seconds, when the source says
    ready: bool = True       # False while a YouTube video is still live or only scheduled


@dataclass
class Poll:
    items: list = field(default_factory=list)
    rules: str | None = None          # None: unchanged or this kind has no rules text
    rules_label: str = ""
    suggestions: list = field(default_factory=list)   # (url, label)
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False
    meta: dict = field(default_factory=dict)
    units: int = 0                    # YouTube API quota used


# ------------------------------------------------------------------ classify
def classify(url: str) -> tuple[str, dict]:
    """(kind, ref) for a pasted address. Raises SourceError for one that can't be watched."""
    url = (url or "").strip()
    if "://" not in url:
        url = "https://" + url
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    q = urllib.parse.parse_qs(u.query)
    path = u.path.rstrip("/")
    if host in ("youtube.com", "youtu.be", "music.youtube.com"):
        if q.get("list"):
            return "youtube", {"playlist": q["list"][0]}
        m = re.match(r"^/channel/(UC[\w-]{22})", path)
        if m:
            return "youtube", {"channel": m.group(1)}
        m = re.match(r"^/(@[\w.\-]+)", path)
        if m:
            return "youtube", {"handle": m.group(1)}
        m = re.match(r"^/(?:user|c)/([\w.\-]+)", path)
        if m:
            return "youtube", {"username": m.group(1)}
        raise SourceError("that's a single YouTube video; paste it in 'Clip once' or add the channel instead",
                          permanent=True)
    if host == "drive.google.com":
        m = re.search(r"/folders/([\w-]{10,})", path)
        if m:
            ref = {"folder": m.group(1)}
            if q.get("resourcekey"):
                ref["resourcekey"] = q["resourcekey"][0]
            return "drive", ref
        raise SourceError("that's a single Drive file; paste it in 'Clip once' or add its folder instead",
                          permanent=True)
    if host == "docs.google.com":
        m = re.search(r"/document/(?:u/\d+/)?d/([\w-]{10,})", path)
        if m:
            ref = {"doc": m.group(1)}
            if q.get("resourcekey"):
                ref["resourcekey"] = q["resourcekey"][0]
            return "gdoc", ref
        raise SourceError("only Google Docs (document) links can be watched on docs.google.com", permanent=True)
    from .fetch import check_url
    check_url(url)
    return "web", {"url": url}


def video_key(url: str) -> tuple[str, str] | None:
    """(key, canonical url) when `url` points at one video ClipEngine can clip, else None."""
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    q = urllib.parse.parse_qs(u.query)
    vid = None
    if host == "youtube.com" and u.path == "/watch" and q.get("v"):
        vid = q["v"][0]
    elif host == "youtube.com" and re.match(r"^/(shorts|live|embed)/[\w-]{11}", u.path):
        vid = u.path.split("/")[2]
    elif host == "youtu.be" and re.match(r"^/[\w-]{11}", u.path):
        vid = u.path[1:12]
    if vid and re.fullmatch(r"[\w-]{11}", vid):
        return f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}"
    if host == "drive.google.com":
        m = re.search(r"/file/d/([\w-]{10,})", u.path)
        fid = m.group(1) if m else (q["id"][0] if u.path in ("/open", "/uc") and q.get("id") else None)
        if fid and re.fullmatch(r"[\w-]{10,}", fid):
            return f"drive:{fid}", f"https://drive.google.com/file/d/{fid}/view"
    if u.scheme in ("http", "https") and VIDEO_EXT.search(u.path):
        return f"url:{url}", url
    return None


def source_link(url: str) -> bool:
    """A link worth suggesting as a new source (a folder, channel, playlist or doc)."""
    try:
        kind, _ = classify(url)
    except SourceError:
        return False
    return kind in ("youtube", "drive", "gdoc")


LINK = re.compile(r"""https?://[^\s"'<>()\[\]]+""")


def links_in(text: str, base: str | None = None) -> list[str]:
    out = []
    for m in re.finditer(r"""href\s*=\s*["']([^"']+)["']""", text, re.I):
        out.append(urllib.parse.urljoin(base or "", htmlmod.unescape(m.group(1))))
    out += [m.group(0).rstrip(".,;:!") for m in LINK.finditer(htmlmod.unescape(text))]
    seen, res = set(), []
    for x in out:
        if x not in seen and x.startswith(("http://", "https://")):
            seen.add(x)
            res.append(x)
    return res


def items_and_suggestions(text: str, base: str | None, label: str) -> tuple[list[Item], list[tuple[str, str]]]:
    items, sugg, keys = [], [], set()
    for link in links_in(text, base):
        vk = video_key(link)
        if vk and vk[0] not in keys:
            keys.add(vk[0])
            items.append(Item(vk[0], vk[1], title=f"linked in {label}"))
        elif not vk and source_link(link):
            sugg.append((link, f"linked in {label}"))
    return items, sugg


# ------------------------------------------------------------------ helpers
def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(s).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def iso_duration(s: str | None) -> float | None:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m or not s or s == "P0D":
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return float(((d * 24 + h) * 60 + mi) * 60 + se)


def normalize_rules(text: str) -> str:
    text = text.replace("\r", "").replace("\u00a0", " ").replace("\ufeff", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    out, blank = [], False
    for ln in lines:
        if not ln:
            if not blank and out:
                out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def page_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript|svg|template)\b.*?</\1>", " ", html)
    html = re.sub(r"(?is)<!--.*?-->", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article)>", "\n", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    return normalize_rules(htmlmod.unescape(html))


def _google(path: str, key: str, **params) -> str:
    params["key"] = key
    return f"{GOOGLE}{path}?{urllib.parse.urlencode(params)}"


def _need_key(key: str | None, kind: str) -> str:
    if not key:
        raise SourceError(f"{kind} sources are read through Google's official API and need a free Google API key "
                          "(see docs/SNIPER.md, 'Google API key')", permanent=True)
    return key


# ------------------------------------------------------------------ pollers
def poll_youtube(f: Fetcher, ref: dict, meta: dict, key: str | None, etag: str | None) -> Poll:
    key = _need_key(key, "YouTube")
    p = Poll(meta=dict(meta))
    uploads = meta.get("playlist") or ref.get("playlist")
    if not uploads and ref.get("channel"):
        uploads = "UU" + ref["channel"][2:]
    if not uploads:
        params = {"forHandle": ref["handle"]} if ref.get("handle") else {"forUsername": ref.get("username", "")}
        r = f.get(_google("/youtube/v3/channels", key, part="contentDetails,snippet", **params), api=True)
        p.units += 1
        its = (r.json() or {}).get("items") or []
        if not its:
            raise SourceError("YouTube has no channel at that address", permanent=True)
        uploads = its[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        p.meta["channel_title"] = its[0].get("snippet", {}).get("title", "")
    p.meta["playlist"] = uploads
    r = f.get(_google("/youtube/v3/playlistItems", key, part="snippet,contentDetails", playlistId=uploads,
                      maxResults=15), api=True, etag=etag)
    p.units += 1
    if r.status == 304:
        p.not_modified, p.etag = True, etag
        return p
    d = r.json() or {}
    p.etag = d.get("etag") or r.headers.get("etag")
    for it in d.get("items") or []:
        sn, cd = it.get("snippet") or {}, it.get("contentDetails") or {}
        vid = cd.get("videoId") or (sn.get("resourceId") or {}).get("videoId")
        if not vid or sn.get("title") in ("Private video", "Deleted video"):
            continue
        p.items.append(Item(f"yt:{vid}", f"https://www.youtube.com/watch?v={vid}", sn.get("title", ""),
                            _ts(cd.get("videoPublishedAt") or sn.get("publishedAt"))))
    return p


def youtube_details(f: Fetcher, key: str | None, items: list[Item]) -> int:
    """Fill duration and live state for new YouTube items (one call per 50). Returns quota units used."""
    yt = [i for i in items if i.key.startswith("yt:")]
    if not yt or not key:
        return 0
    units = 0
    for k in range(0, len(yt), 50):
        chunk = yt[k:k + 50]
        r = f.get(_google("/youtube/v3/videos", key, part="contentDetails,snippet",
                          id=",".join(i.key[3:] for i in chunk)), api=True)
        units += 1
        by = {v["id"]: v for v in (r.json() or {}).get("items") or []}
        for i in chunk:
            v = by.get(i.key[3:])
            if not v:
                continue
            i.duration = iso_duration((v.get("contentDetails") or {}).get("duration"))
            live = (v.get("snippet") or {}).get("liveBroadcastContent")
            i.ready = live in (None, "none")
            i.title = i.title or (v.get("snippet") or {}).get("title", "")
    return units


def _drive_headers(ref: dict) -> dict:
    if ref.get("resourcekey"):
        fid = ref.get("folder") or ref.get("doc")
        return {"X-Goog-Drive-Resource-Keys": f"{fid}/{ref['resourcekey']}"}
    return {}


def _export_doc(f: Fetcher, key: str, doc_id: str, headers: dict) -> str:
    r = f.get(_google(f"/drive/v3/files/{doc_id}/export", key, mimeType="text/plain"), api=True,
              headers=headers, accept="text/plain")
    return normalize_rules(r.text)


def poll_drive(f: Fetcher, ref: dict, meta: dict, key: str | None, max_depth: int = 2, max_folders: int = 10) -> Poll:
    key = _need_key(key, "Google Drive")
    p = Poll(meta=dict(meta))
    docs_before = dict(meta.get("docs") or {})
    docs_now: dict[str, str] = {}
    texts: list[tuple[str, str, str]] = []           # (doc id, name, text)
    queue, done = [(ref["folder"], 0, "")], 0
    while queue and done < max_folders:
        folder, depth, prefix = queue.pop(0)
        done += 1
        token = None
        for _ in range(5):                            # up to 1000 files per folder
            params = dict(q=f"'{folder}' in parents and trashed=false", pageSize=200, orderBy="createdTime desc",
                          fields="nextPageToken,files(id,name,mimeType,createdTime,modifiedTime,"
                                 "videoMediaMetadata/durationMillis)",
                          supportsAllDrives="true", includeItemsFromAllDrives="true")
            if token:
                params["pageToken"] = token
            r = f.get(_google("/drive/v3/files", key, **params), api=True,
                      headers=_drive_headers(ref) if folder == ref["folder"] else {})
            d = r.json() or {}
            for x in d.get("files") or []:
                mt, name = x.get("mimeType", ""), x.get("name", "")
                if mt.startswith("video/"):
                    dur = (x.get("videoMediaMetadata") or {}).get("durationMillis")
                    p.items.append(Item(f"drive:{x['id']}", f"https://drive.google.com/file/d/{x['id']}/view",
                                        prefix + name, _ts(x.get("createdTime")),
                                        float(dur) / 1000 if dur else None))
                elif mt == "application/vnd.google-apps.folder" and depth < max_depth:
                    queue.append((x["id"], depth + 1, f"{prefix}{name}/"))
                elif mt == "application/vnd.google-apps.document" and x["id"] not in (meta.get("skip_docs") or []):
                    docs_now[x["id"]] = x.get("modifiedTime", "")
                    if docs_before.get(x["id"]) != docs_now[x["id"]] or x["id"] not in (meta.get("doc_text") or {}):
                        texts.append((x["id"], prefix + name, _export_doc(f, key, x["id"], {})))
            token = d.get("nextPageToken")
            if not token:
                break
    p.meta["docs"] = docs_now
    if docs_now != docs_before or texts:
        cache = {k: v for k, v in (meta.get("doc_text") or {}).items() if k in docs_now}
        for did, name, txt in texts:
            cache[did] = f"## {name}\n{txt}"
        p.meta["doc_text"] = cache
        p.rules = "\n\n".join(cache[k] for k in sorted(cache)) if cache else None
        p.rules_label = "docs in the folder"
        for did, name, txt in texts:
            its, sg = items_and_suggestions(txt, None, f"doc '{name}'")
            p.items += its
            p.suggestions += sg
    return p


def poll_gdoc(f: Fetcher, ref: dict, meta: dict, key: str | None) -> Poll:
    key = _need_key(key, "Google Doc")
    p = Poll(meta=dict(meta))
    h = _drive_headers(ref)
    r = f.get(_google(f"/drive/v3/files/{ref['doc']}", key, fields="id,name,mimeType,modifiedTime",
                      supportsAllDrives="true"), api=True, headers=h)
    d = r.json() or {}
    if d.get("mimeType") and d["mimeType"] != "application/vnd.google-apps.document":
        raise SourceError("that link isn't a Google Doc", permanent=True)
    p.meta["title"] = d.get("name", "")
    if meta.get("modified") == d.get("modifiedTime") and meta.get("modified"):
        p.not_modified = True
        return p
    p.meta["modified"] = d.get("modifiedTime")
    text = _export_doc(f, key, ref["doc"], h)
    p.rules, p.rules_label = text, f"doc '{d.get('name', '')}'"
    p.items, p.suggestions = items_and_suggestions(text, None, f"doc '{d.get('name', '')}'")
    return p


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(body: bytes, base: str) -> list[Item] | None:
    """Items of an RSS 2.0 or Atom feed, or None if `body` isn't one."""
    head = body[:500].lstrip().lower()
    if not (head.startswith(b"<?xml") or head.startswith(b"<rss") or head.startswith(b"<feed")):
        return None
    if b"<!doctype" in body[:2000].lower() or b"<!entity" in body.lower():
        raise SourceError("the feed uses XML entities, which ClipEngine refuses to expand", permanent=True)
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None
    if _local(root.tag) not in ("rss", "feed", "rdf"):
        return None
    out = []
    for e in root.iter():
        if _local(e.tag) not in ("item", "entry"):
            continue
        title, link, pub, cands = "", "", None, []
        for c in e:
            t = _local(c.tag)
            if t == "title":
                title = (c.text or "").strip()
            elif t == "link":
                href = c.get("href") or (c.text or "").strip()
                if href:
                    cands.append(urllib.parse.urljoin(base, href))
                    if not link and c.get("rel") in (None, "alternate"):
                        link = cands[-1]
            elif t in ("pubdate", "published", "updated", "date") and pub is None:
                pub = _ts((c.text or "").strip())
            elif t in ("enclosure", "content") and c.get("url"):
                if (c.get("type") or "").startswith("video/") or VIDEO_EXT.search(c.get("url")):
                    cands.insert(0, urllib.parse.urljoin(base, c.get("url")))
            elif t == "group":
                for g in c:
                    if _local(g.tag) == "content" and g.get("url"):
                        cands.insert(0, urllib.parse.urljoin(base, g.get("url")))
            elif t == "videoid" and c.text:
                cands.insert(0, f"https://www.youtube.com/watch?v={c.text.strip()}")
        for cand in cands:
            vk = video_key(cand)
            if vk:
                out.append(Item(vk[0], vk[1], title, pub))
                break
    return out


def poll_web(f: Fetcher, ref: dict, meta: dict, etag: str | None, last_modified: str | None) -> Poll:
    p = Poll(meta=dict(meta))
    r = f.get(ref["url"], etag=etag, last_modified=last_modified,
              accept="application/rss+xml, application/atom+xml, text/html;q=0.9, */*;q=0.5")
    if r.status == 304:
        p.not_modified, p.etag, p.last_modified = True, etag, last_modified
        return p
    p.etag, p.last_modified = r.headers.get("etag"), r.headers.get("last-modified")
    feed = parse_feed(r.body, ref["url"])
    if feed is not None:
        p.items, p.meta["type"] = feed, "feed"
        return p
    html = r.text
    p.meta["type"] = "page"
    t = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    p.meta["title"] = htmlmod.unescape(t.group(1)).strip()[:120] if t else ""
    p.rules, p.rules_label = page_text(html), "the page"
    p.items, p.suggestions = items_and_suggestions(html, ref["url"], "the page")
    return p


def poll(f: Fetcher, kind: str, ref: dict, meta: dict, key: str | None, etag: str | None = None,
         last_modified: str | None = None) -> Poll:
    if kind == "youtube":
        p = poll_youtube(f, ref, meta, key, etag)
    elif kind == "drive":
        p = poll_drive(f, ref, meta, key)
    elif kind == "gdoc":
        p = poll_gdoc(f, ref, meta, key)
    elif kind == "web":
        p = poll_web(f, ref, meta, etag, last_modified)
    else:
        raise SourceError(f"unknown source kind {kind}", permanent=True)
    return p


def drive_download_url(file_id: str, key: str) -> str:
    return _google(f"/drive/v3/files/{file_id}", key, alt="media", supportsAllDrives="true")


def age_h(it: Item, now: float | None = None) -> float | None:
    return None if it.published is None else ((now or time.time()) - it.published) / 3600
