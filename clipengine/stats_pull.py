"""Stat pullers for posted clips, written against the OFFICIAL APIs only.

YouTube Data API v3  (videos.list part=statistics)  key: YOUTUBE_API_KEY
    Public counts only (views, likes, comments). Average-view-percentage needs the YouTube Analytics API
    with OAuth on your own channel; that is a later step, so watch_pct stays empty here.
Instagram Graph API  (/{ig-user-id}/media + /{media-id}/insights)  keys: IG_USER_ID + IG_ACCESS_TOKEN
    Needs a Meta developer app and an Instagram professional (Business/Creator) account.

Keys come from the environment or work/learning.env (KEY=value lines, never committed). With no key a
puller returns {"skipped": "..."} instead of failing, so the ledger works on manual / CSV stats alone.
TikTok has no stats API for unaudited apps: use `clipengine ledger import` (CSV) or `ledger stat`.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import ledger as L
from .util import WORK

YT_URL = "https://www.googleapis.com/youtube/v3/videos"
GRAPH = "https://graph.facebook.com/v21.0"


def config(key: str) -> str | None:
    if os.environ.get(key):
        return os.environ[key]
    f = Path(os.environ.get("CLIPENGINE_LEARNING_ENV") or (WORK / "learning.env"))
    if f.is_file():
        for line in f.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == key and v.strip():
                return v.strip().strip('"').strip("'")
    return None


def _http_get(url: str, params: dict) -> dict:
    import httpx
    r = httpx.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def youtube_id(url: str) -> str | None:
    m = re.search(r"(?:youtu\.be/|/shorts/|[?&]v=|/embed/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def instagram_shortcode(url: str) -> str | None:
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def pull_youtube(clips: list[dict], get=_http_get) -> dict:
    key = config("YOUTUBE_API_KEY")
    if not key:
        return {"skipped": "no YOUTUBE_API_KEY (needs a Google Cloud project with YouTube Data API v3 enabled)"}
    ids = {youtube_id(c["url"]): c for c in clips if youtube_id(c["url"])}
    out, todo = [], list(ids)
    for i in range(0, len(todo), 50):  # videos.list takes up to 50 ids, costs 1 quota unit
        data = get(YT_URL, {"part": "statistics", "id": ",".join(todo[i:i + 50]), "key": key})
        for it in data.get("items", []):
            s = it.get("statistics", {})
            out.append({"clip_id": ids[it["id"]]["id"], "views": s.get("viewCount"), "likes": s.get("likeCount"),
                        "comments": s.get("commentCount"), "source": "youtube_api"})
    return {"results": out}


def pull_instagram(clips: list[dict], get=_http_get) -> dict:
    uid, tok = config("IG_USER_ID"), config("IG_ACCESS_TOKEN")
    if not (uid and tok):
        return {"skipped": "no IG_USER_ID / IG_ACCESS_TOKEN (needs a Meta developer app + Instagram professional account)"}
    want = {instagram_shortcode(c["url"]): c for c in clips if instagram_shortcode(c["url"])}
    media, params, url = {}, {"fields": "id,shortcode,permalink,like_count,comments_count", "limit": 50,
                              "access_token": tok}, f"{GRAPH}/{uid}/media"
    for _ in range(10):  # newest 500 posts is plenty for recent clips
        data = get(url, params)
        for m in data.get("data", []):
            sc = m.get("shortcode") or instagram_shortcode(m.get("permalink", ""))
            if sc in want:
                media[sc] = m
        nxt = data.get("paging", {}).get("next")
        if not nxt or len(media) == len(want):
            break
        url, params = nxt, {}
    out = []
    for sc, m in media.items():
        ins = get(f"{GRAPH}/{m['id']}/insights", {"metric": "views,likes,comments,shares", "access_token": tok})
        vals = {d["name"]: (d.get("values") or [{}])[0].get("value", d.get("total_value", {}).get("value"))
                for d in ins.get("data", [])}
        out.append({"clip_id": want[sc]["id"], "views": vals.get("views"), "likes": vals.get("likes", m.get("like_count")),
                    "comments": vals.get("comments", m.get("comments_count")), "shares": vals.get("shares"),
                    "source": "instagram_api"})
    return {"results": out}


def pull_all(con, get=_http_get) -> dict:
    posted = L.latest(con)
    report = {}
    for name, fn, plat in (("youtube", pull_youtube, "youtube"), ("instagram", pull_instagram, "instagram")):
        mine = [c for c in posted if (c.get("platform") or L.guess_platform(c["url"])) == plat]
        if not mine:
            report[name] = {"skipped": "no posted clips on this platform"}
            continue
        try:
            r = fn(mine, get)
        except Exception as e:  # network / quota / token errors must not break the loop
            r = {"error": f"{type(e).__name__}: {e}"}
        for x in r.get("results", []):
            L.add_result(con, x["clip_id"], x.get("views"), None, x.get("likes"), x.get("comments"), x.get("shares"),
                         None, x["source"])
        report[name] = {k: (len(v) if k == "results" else v) for k, v in r.items()}
    return report
