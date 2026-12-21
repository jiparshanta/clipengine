"""Official-API clients: sign-in (OAuth) and video publishing for Instagram, Facebook Pages, TikTok and YouTube.

Sign-in always happens on the platform's own page; ClipEngine only ever sees the authorization code that the
platform sends back to the local callback, and swaps it for a token. No passwords, no app automation.

Each `publish_*` function takes a Transport (real or mock) and returns {"remote_id", "url", "state", "note"}.
They raise PostError with `retryable` set when trying again later could help.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
import urllib.parse
from pathlib import Path

from .transport import GRAPH_VERSION, Response, host

MB = 1024 * 1024

META_SCOPES = ["pages_show_list", "pages_read_engagement", "pages_manage_posts", "instagram_basic",
               "instagram_content_publish", "business_management"]
TIKTOK_SCOPES = ["user.info.basic", "video.publish", "video.upload"]
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
                 "https://www.googleapis.com/auth/youtube.readonly"]


class PostError(Exception):
    def __init__(self, message: str, retryable: bool = False, retry_after: float | None = None,
                 reconnect: bool = False, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.reconnect = reconnect
        self.code = code


def _err_from(r: Response, what: str) -> PostError:
    d = r.json()
    e = d.get("error")
    if isinstance(e, dict):
        msg = e.get("message") or e.get("code") or str(e)
        code = str(e.get("code") or "")
    else:
        msg = d.get("error_description") or e or d.get("_raw") or ""
        code = str(e or "")
    msg = f"{what}: HTTP {r.status} {msg}".strip()[:400]
    if r.status == 401 or code in ("190", "access_token_invalid", "invalid_grant"):
        return PostError(msg, reconnect=True, code=code or "auth")
    if code in ("spam_risk_too_many_posts", "4", "368") or "limit" in msg.lower():
        return PostError(msg, retryable=True, retry_after=6 * 3600, code=code or "limit")
    if r.status == 429 or code == "rate_limit_exceeded":
        return PostError(msg, retryable=True, retry_after=float(r.header("retry-after") or 600), code="rate_limit")
    if r.status >= 500:
        return PostError(msg, retryable=True, code="server")
    return PostError(msg, code=code or str(r.status))


def _ok(r: Response, what: str) -> dict:
    if r.status >= 400:
        raise _err_from(r, what)
    d = r.json()
    e = d.get("error")
    if isinstance(e, dict) and e.get("code") not in (None, "ok", 0):
        raise _err_from(Response(400, r.headers, r.body), what)
    return d


# ================================================================== PKCE
def pkce_pair(hex_challenge: bool = False) -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)[:64]
    digest = hashlib.sha256(verifier.encode()).digest()
    # TikTok's desktop flow wants the hex digest; Google wants base64url (RFC 7636)
    challenge = digest.hex() if hex_challenge else base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


# ================================================================== sign-in URLs
def authorize_url(app: str, client_id: str, redirect_uri: str, state: str) -> tuple[str, str | None]:
    """(url to open in the browser, PKCE verifier to keep until the callback)."""
    if app == "meta":
        q = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "response_type": "code",
             "scope": ",".join(META_SCOPES)}
        return f"{host('fb_dialog')}/{GRAPH_VERSION}/dialog/oauth?{urllib.parse.urlencode(q)}", None
    if app == "tiktok":
        verifier, challenge = pkce_pair(hex_challenge=True)
        q = {"client_key": client_id, "scope": ",".join(TIKTOK_SCOPES), "redirect_uri": redirect_uri,
             "state": state, "response_type": "code", "code_challenge": challenge, "code_challenge_method": "S256"}
        return f"{host('tiktok_auth')}/v2/auth/authorize/?{urllib.parse.urlencode(q)}", verifier
    if app == "google":
        verifier, challenge = pkce_pair()
        q = {"client_id": client_id, "redirect_uri": redirect_uri, "state": state, "response_type": "code",
             "scope": " ".join(GOOGLE_SCOPES), "access_type": "offline", "prompt": "consent select_account",
             "include_granted_scopes": "true", "code_challenge": challenge, "code_challenge_method": "S256"}
        return f"{host('google_auth')}/o/oauth2/v2/auth?{urllib.parse.urlencode(q)}", verifier
    raise ValueError(f"unknown app {app!r}")


# ================================================================== code -> accounts
def exchange(app: str, creds: dict, code: str, redirect_uri: str, verifier: str | None, t) -> list[dict]:
    """Swap the authorization code for tokens and list the accounts it unlocks:
    [{"platform", "remote_id", "name", "token": {...}, "extra": {...}}]."""
    now = time.time()
    if app == "meta":
        v = GRAPH_VERSION
        r = t.request("GET", f"{host('graph')}/{v}/oauth/access_token",
                      params={"client_id": creds["client_id"], "client_secret": creds["client_secret"],
                              "redirect_uri": redirect_uri, "code": code})
        short = _ok(r, "Meta code exchange")["access_token"]
        r = t.request("GET", f"{host('graph')}/{v}/oauth/access_token",
                      params={"grant_type": "fb_exchange_token", "client_id": creds["client_id"],
                              "client_secret": creds["client_secret"], "fb_exchange_token": short})
        user = _ok(r, "Meta long-lived token")["access_token"]
        r = t.request("GET", f"{host('graph')}/{v}/me/accounts",
                      params={"fields": "id,name,access_token,instagram_business_account{id,username}",
                              "limit": 100, "access_token": user})
        out = []
        for pg in _ok(r, "Meta page list").get("data", []):
            # a Page token made from a long-lived user token does not expire
            tok = {"access_token": pg["access_token"], "expires_at": None}
            out.append({"platform": "facebook", "remote_id": pg["id"], "name": pg["name"], "token": tok,
                        "extra": {"kind": "page"}})
            ig = pg.get("instagram_business_account")
            if ig:
                out.append({"platform": "instagram", "remote_id": ig["id"],
                            "name": "@" + (ig.get("username") or ig["id"]), "token": dict(tok),
                            "extra": {"page_id": pg["id"], "page_name": pg["name"]}})
        if not out:
            raise PostError("This Facebook login has no Pages. Instagram and Facebook posting need a Page "
                            "(and, for Instagram, a professional account linked to it).")
        return out
    if app == "tiktok":
        r = t.request("POST", f"{host('tiktok')}/v2/oauth/token/",
                      data={"client_key": creds["client_id"], "client_secret": creds["client_secret"], "code": code,
                            "grant_type": "authorization_code", "redirect_uri": redirect_uri,
                            "code_verifier": verifier or ""})
        d = _ok(r, "TikTok code exchange")
        tok = _tiktok_token(d, now)
        missing = [s for s in ("video.publish", "video.upload") if s not in (d.get("scope") or "")]
        r = t.request("GET", f"{host('tiktok')}/v2/user/info/", params={"fields": "open_id,display_name,username"},
                      headers={"Authorization": f"Bearer {tok['access_token']}"})
        u = (_ok(r, "TikTok profile").get("data") or {}).get("user") or {}
        return [{"platform": "tiktok", "remote_id": d.get("open_id") or u.get("open_id"),
                 "name": u.get("display_name") or "TikTok account", "token": tok,
                 "extra": {"username": u.get("username"), "missing_scopes": missing}}]
    if app == "google":
        r = t.request("POST", f"{host('google_token')}/token",
                      data={"client_id": creds["client_id"], "client_secret": creds["client_secret"], "code": code,
                            "grant_type": "authorization_code", "redirect_uri": redirect_uri,
                            "code_verifier": verifier or ""})
        d = _ok(r, "Google code exchange")
        tok = {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
               "expires_at": now + float(d.get("expires_in") or 3600)}
        r = t.request("GET", f"{host('youtube')}/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                      headers={"Authorization": f"Bearer {tok['access_token']}"})
        items = _ok(r, "YouTube channel lookup").get("items") or []
        if not items:
            raise PostError("This Google account has no YouTube channel yet. Create one on YouTube first.")
        return [{"platform": "youtube", "remote_id": c["id"], "name": c["snippet"]["title"], "token": dict(tok),
                 "extra": {}} for c in items]
    raise ValueError(f"unknown app {app!r}")


def _tiktok_token(d: dict, now: float) -> dict:
    return {"access_token": d["access_token"], "refresh_token": d.get("refresh_token"),
            "expires_at": now + float(d.get("expires_in") or 86400),
            "refresh_expires_at": now + float(d.get("refresh_expires_in") or 0) if d.get("refresh_expires_in") else None}


def refresh(platform: str, creds: dict | None, token: dict, t) -> dict | None:
    """A fresh token if this one is about to expire and can be refreshed; None if nothing needed doing."""
    exp = token.get("expires_at")
    if not exp or exp > time.time() + 120:
        return None
    if not token.get("refresh_token") or not creds:
        raise PostError(f"The {platform} sign-in has expired. Reconnect the account.", reconnect=True)
    if platform == "tiktok":
        r = t.request("POST", f"{host('tiktok')}/v2/oauth/token/",
                      data={"client_key": creds["client_id"], "client_secret": creds["client_secret"],
                            "grant_type": "refresh_token", "refresh_token": token["refresh_token"]})
        return _tiktok_token(_ok(r, "TikTok token refresh"), time.time())
    if platform == "youtube":
        r = t.request("POST", f"{host('google_token')}/token",
                      data={"client_id": creds["client_id"], "client_secret": creds["client_secret"],
                            "grant_type": "refresh_token", "refresh_token": token["refresh_token"]})
        d = _ok(r, "Google token refresh")
        return {**token, "access_token": d["access_token"], "expires_at": time.time() + float(d.get("expires_in") or 3600)}
    raise PostError(f"The {platform} sign-in has expired. Reconnect the account.", reconnect=True)


# ================================================================== publishing
def _poll(fn, sleep, every: float, max_wait: float, what: str):
    waited = 0.0
    while True:
        done = fn()
        if done is not None:
            return done
        if waited >= max_wait:
            raise PostError(f"{what} was still processing after {int(max_wait)}s; it will be checked again",
                            retryable=True, retry_after=600, code="processing")
        sleep(every)
        waited += every


def publish_instagram(t, account: dict, token: dict, video: Path, caption: str, opts: dict, sleep=time.sleep,
                      poll_every: float = 30, max_wait: float = 900) -> dict:
    """Reels via the Instagram Graph API (Facebook Login): container with a resumable upload, upload the file to
    rupload.facebook.com, wait for FINISHED, then media_publish."""
    v, ig, tok = GRAPH_VERSION, account["remote_id"], token["access_token"]
    r = t.request("GET", f"{host('graph')}/{v}/{ig}/content_publishing_limit",
                  params={"fields": "quota_usage,config", "access_token": tok})
    lim = (_ok(r, "Instagram publishing limit").get("data") or [{}])[0]
    used, total = int(lim.get("quota_usage") or 0), int((lim.get("config") or {}).get("quota_total") or 50)
    if used >= min(total, opts.get("ceiling") or total):
        raise PostError(f"Instagram says this account has published {used} of {total} posts allowed in 24 hours",
                        retryable=True, retry_after=6 * 3600, code="limit")
    data = {"media_type": "REELS", "upload_type": "resumable", "caption": caption[:2200],
            "share_to_feed": "true" if opts.get("share_to_feed", True) else "false", "access_token": tok}
    c = _ok(t.request("POST", f"{host('graph')}/{v}/{ig}/media", data=data), "Instagram container")
    cid, uri = c["id"], c.get("uri") or f"{host('rupload')}/ig-api-upload/{v}/{c['id']}"
    raw = video.read_bytes()
    _ok(t.request("POST", uri, body=raw, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                                   "file_size": str(len(raw)),
                                                   "Content-Type": "application/octet-stream"}), "Instagram upload")

    def status():
        d = _ok(t.request("GET", f"{host('graph')}/{v}/{cid}", params={"fields": "status_code,status",
                                                                       "access_token": tok}), "Instagram status")
        code = d.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return code
        if code in ("ERROR", "EXPIRED"):
            raise PostError(f"Instagram could not process the video: {d.get('status') or code}")
        return None

    _poll(status, sleep, poll_every, max_wait, "Instagram")
    mid = _ok(t.request("POST", f"{host('graph')}/{v}/{ig}/media_publish",
                        data={"creation_id": cid, "access_token": tok}), "Instagram publish")["id"]
    url = None
    r = t.request("GET", f"{host('graph')}/{v}/{mid}", params={"fields": "permalink", "access_token": tok})
    if r.status < 400:
        url = r.json().get("permalink")
    return {"remote_id": mid, "url": url, "state": "posted", "note": "Posted as a Reel"}


def publish_facebook(t, account: dict, token: dict, video: Path, caption: str, opts: dict, sleep=time.sleep,
                     poll_every: float = 20, max_wait: float = 900) -> dict:
    """Page Reels: start an upload session, upload to rupload.facebook.com, finish with video_state=PUBLISHED."""
    v, page, tok = GRAPH_VERSION, account["remote_id"], token["access_token"]
    s = _ok(t.request("POST", f"{host('graph')}/{v}/{page}/video_reels",
                      data={"upload_phase": "start", "access_token": tok}), "Facebook upload session")
    vid = s["video_id"]
    raw = video.read_bytes()
    _ok(t.request("POST", s.get("upload_url") or f"{host('rupload')}/video-upload/{v}/{vid}", body=raw,
                  headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(len(raw)),
                           "Content-Type": "application/octet-stream"}),
        "Facebook upload")
    data = {"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED", "description": caption[:5000],
            "access_token": tok}
    if opts.get("title"):
        data["title"] = opts["title"][:255]
    _ok(t.request("POST", f"{host('graph')}/{v}/{page}/video_reels", data=data), "Facebook publish")

    def status():
        d = _ok(t.request("GET", f"{host('graph')}/{v}/{vid}", params={"fields": "status", "access_token": tok}),
                "Facebook status")
        st = d.get("status") or {}
        if st.get("video_status") == "error" or any((st.get(k) or {}).get("status") == "error"
                                                     for k in ("uploading_phase", "processing_phase",
                                                               "publishing_phase")):
            raise PostError(f"Facebook could not process the video: {st}"[:300])
        if (st.get("publishing_phase") or {}).get("status") == "complete" or st.get("video_status") == "ready":
            return True
        return None

    _poll(status, sleep, poll_every, max_wait, "Facebook")
    return {"remote_id": vid, "url": f"https://www.facebook.com/reel/{vid}", "state": "posted",
            "note": "Posted as a Page Reel"}


def tiktok_chunks(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) by TikTok's Media Transfer Guide."""
    if size <= 64 * MB:
        return size, 1
    chunk = 10 * MB
    return chunk, size // chunk


def tiktok_creator_info(t, token: dict) -> dict:
    r = t.request("POST", f"{host('tiktok')}/v2/post/publish/creator_info/query/", json_body={},
                  headers={"Authorization": f"Bearer {token['access_token']}"})
    return _ok(r, "TikTok creator info").get("data") or {}


def publish_tiktok(t, account: dict, token: dict, video: Path, caption: str, opts: dict, sleep=time.sleep,
                   poll_every: float = 15, max_wait: float = 900) -> dict:
    """Direct Post (video.publish) or upload to the creator's TikTok inbox as a draft (video.upload).
    Direct Post needs the options TikTok's guidelines ask the poster to choose: privacy (no default), comment /
    duet / stitch, and the commercial-content disclosure."""
    auth = {"Authorization": f"Bearer {token['access_token']}"}
    size = video.stat().st_size
    chunk, count = tiktok_chunks(size)
    src = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}
    direct = opts.get("tiktok_mode") == "direct"
    if direct:
        info = tiktok_creator_info(t, token)
        privacy = opts.get("privacy_level")
        if privacy not in (info.get("privacy_level_options") or []):
            raise PostError(f"TikTok does not allow privacy {privacy!r} for this account right now "
                            f"(allowed: {', '.join(info.get('privacy_level_options') or [])}). Unaudited apps can "
                            "only post as SELF_ONLY; use draft mode or get the app audited.", code="privacy")
        maxd = info.get("max_video_post_duration_sec")
        if maxd and opts.get("duration") and opts["duration"] > maxd:
            raise PostError(f"This clip is {opts['duration']:.0f}s; this TikTok account allows {maxd}s")
        pi = {"title": caption[:2200], "privacy_level": privacy,
              "disable_comment": not opts.get("allow_comment") or bool(info.get("comment_disabled")),
              "disable_duet": not opts.get("allow_duet") or bool(info.get("duet_disabled")),
              "disable_stitch": not opts.get("allow_stitch") or bool(info.get("stitch_disabled")),
              "brand_content_toggle": bool(opts.get("brand_content")),
              "brand_organic_toggle": bool(opts.get("brand_organic")),
              "is_aigc": bool(opts.get("is_aigc"))}
        body = {"post_info": pi, "source_info": src}
        path = "/v2/post/publish/video/init/"
    else:
        body = {"source_info": src}
        path = "/v2/post/publish/inbox/video/init/"
    d = _ok(t.request("POST", f"{host('tiktok')}{path}", json_body=body, headers=auth), "TikTok init")["data"]
    pid, upload_url = d["publish_id"], d["upload_url"]
    with video.open("rb") as f:
        for i in range(count):
            start = i * chunk
            n = (size - start) if i == count - 1 else chunk
            f.seek(start)
            part = f.read(n)
            r = t.request("PUT", upload_url, body=part,
                          headers={"Content-Type": "video/mp4", "Content-Length": str(len(part)),
                                   "Content-Range": f"bytes {start}-{start + len(part) - 1}/{size}"})
            if r.status >= 400:
                raise _err_from(r, f"TikTok upload chunk {i + 1}/{count}")

    def status():
        r = t.request("POST", f"{host('tiktok')}/v2/post/publish/status/fetch/", json_body={"publish_id": pid},
                      headers=auth)
        dd = _ok(r, "TikTok status").get("data") or {}
        st = dd.get("status")
        if st == "FAILED":
            reason = dd.get("fail_reason") or "unknown"
            retry = reason in ("internal",)
            raise PostError(f"TikTok rejected the post: {reason}", retryable=retry,
                            retry_after=(6 * 3600 if reason == "spam_risk_too_many_posts" else None), code=reason)
        if st == "SEND_TO_USER_INBOX":
            return {"state": "sent_to_inbox"}
        if st == "PUBLISH_COMPLETE":
            ids = dd.get("publicaly_available_post_id") or []
            return {"state": "posted", "post_id": str(ids[0]) if ids else None}
        return None

    res = _poll(status, sleep, poll_every, max_wait, "TikTok")
    user = (account.get("extra") or {}).get("username")
    post_id = res.get("post_id")
    url = f"https://www.tiktok.com/@{user}/video/{post_id}" if (user and post_id) else None
    if res["state"] == "sent_to_inbox":
        return {"remote_id": pid, "url": None, "state": "sent_to_inbox",
                "note": "In the TikTok app's inbox: open the notification to finish and post it"}
    note = "Posted" if post_id else "Posted; TikTok shows the link once moderation passes"
    return {"remote_id": post_id or pid, "url": url, "state": "posted", "note": note}


def publish_youtube(t, account: dict, token: dict, video: Path, caption: str, opts: dict, sleep=time.sleep,
                    **_) -> dict:
    """videos.insert with a resumable upload. Vertical clips of 3 minutes or less show up as Shorts."""
    if opts.get("made_for_kids") is None:
        raise PostError("Set 'made for kids' for this YouTube channel first (YouTube requires the channel owner to "
                        "declare it on every upload)", code="needs_choice")
    title = (opts.get("title") or "").replace("<", "").replace(">", "").strip()[:100] or video.stem[:100]
    meta = {"snippet": {"title": title, "description": caption.replace("<", "").replace(">", "")[:5000],
                        "categoryId": opts.get("category_id") or "22"},
            "status": {"privacyStatus": opts.get("youtube_privacy") or "public",
                       "selfDeclaredMadeForKids": bool(opts["made_for_kids"]),
                       "containsSyntheticMedia": bool(opts.get("synthetic_media"))}}
    size = video.stat().st_size
    auth = {"Authorization": f"Bearer {token['access_token']}"}
    r = t.request("POST", f"{host('youtube')}/upload/youtube/v3/videos",
                  params={"uploadType": "resumable", "part": "snippet,status"}, json_body=meta,
                  headers={**auth, "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    if r.status >= 400:
        raise _yt_err(r)
    loc = r.header("location")
    if not loc:
        raise PostError("YouTube did not return an upload address", retryable=True)
    r = t.request("PUT", loc, body=video.read_bytes(), headers={**auth, "Content-Type": "video/mp4"})
    if r.status >= 400:
        raise _yt_err(r)
    vid = r.json()["id"]
    return {"remote_id": vid, "url": f"https://youtube.com/shorts/{vid}", "state": "posted",
            "note": f"Uploaded ({meta['status']['privacyStatus']})"}


def _yt_err(r: Response) -> PostError:
    reasons = [e.get("reason") for e in ((r.json().get("error") or {}).get("errors") or []) if isinstance(e, dict)]
    if "uploadLimitExceeded" in reasons or "quotaExceeded" in reasons:
        return PostError(f"YouTube upload limit reached ({', '.join(reasons)})", retryable=True,
                         retry_after=12 * 3600, code="limit")
    return _err_from(r, "YouTube upload")


PUBLISHERS = {"instagram": publish_instagram, "facebook": publish_facebook, "tiktok": publish_tiktok,
              "youtube": publish_youtube}

# What each platform accepts for a short vertical video (checked before upload when ffprobe is available)
DURATION = {"instagram": (3, 900), "facebook": (3, 90), "tiktok": (3, 600), "youtube": (1, 180)}


def check_video(platform: str, info: dict) -> list[str]:
    """Problems that would make the platform reject (or mis-file) this clip."""
    probs = []
    lo, hi = DURATION[platform]
    dur = info.get("duration") or 0
    if dur and not lo <= dur <= hi:
        extra = " (longer than 3 minutes is not a Short)" if platform == "youtube" else ""
        probs.append(f"{platform} takes {lo}-{hi}s here; this clip is {dur:.0f}s{extra}")
    w, h = info.get("width") or 0, info.get("height") or 0
    if w and h and w >= h:
        probs.append("not vertical (9:16 expected)")
    if platform == "facebook" and info.get("fps") and not 23 <= info["fps"] <= 60:
        probs.append(f"Facebook Reels need 24-60 fps; this clip is {info['fps']}")
    return probs


