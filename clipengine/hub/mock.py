"""A stand-in for the Instagram, Facebook Pages, TikTok and YouTube publishing APIs.

It follows each platform's documented request shapes closely enough to catch mistakes (missing fields, bad chunk
sizes, wrong upload headers, publishing before processing finished, daily caps), and it answers with the same
JSON shapes. It is used three ways:

* in process by MockTransport, for dry runs and demo accounts (no network at all);
* as a local HTTP server (`serve()` / `clipengine hub mock`) so the real HTTPS code path can be tested end to end
  with CLIPENGINE_HUB_API_BASE=http://127.0.0.1:PORT;
* by the tests, which also inject failures with `fail_next`.

It never contacts any real service.
"""
from __future__ import annotations

import itertools
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TIKTOK_DAILY = 15
FB_DAILY = 30
IG_DAILY = 50


class Mock:
    def __init__(self, base: str = "https://mock.clipengine.invalid", tiktok_privacy=("SELF_ONLY",)):
        self.base = base.rstrip("/")
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.containers: dict[str, dict] = {}
        self.videos: dict[str, dict] = {}
        self.tt: dict[str, dict] = {}
        self.yt: dict[str, dict] = {}
        self.posts: list[dict] = []           # everything "published", for tests and the demo page
        self.tiktok_privacy = list(tiktok_privacy)
        self.fail_next: list[tuple[str, int, dict]] = []   # (path regex, status, json body), consumed on first match
        self.processing_polls = 1             # status polls that answer "still processing" before "done"

    def _count(self, platform: str, account: str | None = None) -> int:
        """Posts in the last 24 hours (the platforms' caps are rolling windows)."""
        since = time.time() - 86400
        return sum(1 for x in self.posts if x["platform"] == platform and x["at"] > since
                   and (account is None or x["account"] == account))

    # ------------------------------------------------------------ entry point
    def handle(self, method: str, url: str, headers: dict, body: bytes) -> tuple[int, dict, bytes]:
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        h = {k.lower(): v for k, v in headers.items()}
        form = {}
        if "x-www-form-urlencoded" in h.get("content-type", ""):
            form = dict(urllib.parse.parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
        js = {}
        if "json" in h.get("content-type", "") and body:
            try:
                js = json.loads(body)
            except ValueError:
                return _j(400, {"error": {"message": "invalid JSON"}})
        with self.lock:
            for i, (rx, st, payload) in enumerate(self.fail_next):
                if re.search(rx, u.path):
                    self.fail_next.pop(i)
                    return _j(st, payload)
            try:
                return self._route(method, u.path, q, form, js, h, body)
            except _Err as e:
                return _j(e.status, e.payload)

    def _route(self, method, path, q, form, js, h, body):
        p = {**q, **form}
        # ---- sign-in pages (only reached in a demo, through the local mock server)
        if re.fullmatch(r"/v\d+\.\d+/dialog/oauth|/v2/auth/authorize/?|/o/oauth2/v2/auth", path):
            return _redirect(p["redirect_uri"], {"code": "mock-code", "state": p.get("state", "")})
        # ---- Meta
        m = re.fullmatch(r"/(v\d+\.\d+)/(.+)", path)
        if m:
            return self._meta(method, m.group(2), p, h)
        m = re.fullmatch(r"/ig-api-upload/(v\d+\.\d+)/([\w-]+)", path)
        if m:
            return self._rupload(self.containers, m.group(2), h, body)
        m = re.fullmatch(r"/video-upload/(v\d+\.\d+)/([\w-]+)", path)
        if m:
            return self._rupload(self.videos, m.group(2), h, body)
        # ---- TikTok
        if path.startswith("/v2/") or path.startswith("/tiktok-upload/"):
            return self._tiktok(method, path, p, js, h, body)
        # ---- Google
        if path == "/token":
            if p.get("grant_type") not in ("authorization_code", "refresh_token"):
                raise _Err(400, {"error": "unsupported_grant_type"})
            return _j(200, {"access_token": f"ya29.mock{next(self.ids)}", "expires_in": 3599,
                            "refresh_token": "1//mock-refresh", "token_type": "Bearer"})
        if path.startswith("/youtube/v3/") or path.startswith("/upload/youtube/v3/"):
            return self._youtube(method, path, p, js, h, body)
        raise _Err(404, {"error": {"message": f"mock has no route {method} {path}"}})

    # ------------------------------------------------------------ Meta (Graph API)
    def _meta_auth(self, p, h):
        tok = p.get("access_token") or (h.get("authorization", "").split(" ", 1) + [""])[1]
        if not tok:
            raise _Err(400, {"error": {"message": "An access token is required", "type": "OAuthException",
                                       "code": 104}})
        if tok == "expired":
            raise _Err(401, {"error": {"message": "Error validating access token", "type": "OAuthException",
                                       "code": 190}})
        return tok

    def _meta(self, method, rest, p, h):
        if rest == "oauth/access_token":
            if not (p.get("code") or p.get("fb_exchange_token")) or not p.get("client_secret"):
                raise _Err(400, {"error": {"message": "Missing code or secret", "code": 100}})
            long = bool(p.get("fb_exchange_token"))
            return _j(200, {"access_token": f"EAAmock{'L' if long else 'S'}{next(self.ids)}", "token_type": "bearer",
                            "expires_in": 5183944 if long else 3600})
        self._meta_auth(p, h)
        if rest == "me/accounts":
            return _j(200, {"data": [{"id": "1001", "name": "Demo Clips Page", "access_token": "EAAmockPage1001",
                                      "instagram_business_account": {"id": "17841400000000001",
                                                                     "username": "demo.clips"}}]})
        m = re.fullmatch(r"(\d+)/content_publishing_limit", rest)
        if m:
            used = self._count("instagram", m.group(1))
            return _j(200, {"data": [{"quota_usage": used, "config": {"quota_total": IG_DAILY,
                                                                      "quota_duration": 86400}}]})
        m = re.fullmatch(r"(\d+)/media", rest)
        if m and method == "POST":
            if p.get("media_type") != "REELS":
                raise _Err(400, {"error": {"message": "media_type must be REELS for video", "code": 100}})
            if p.get("upload_type") != "resumable" and not p.get("video_url"):
                raise _Err(400, {"error": {"message": "video_url or upload_type=resumable is required", "code": 100}})
            if len(p.get("caption", "")) > 2200:
                raise _Err(400, {"error": {"message": "caption too long", "code": 100}})
            cid = f"{next(self.ids):017d}"
            self.containers[cid] = {"ig": m.group(1), "caption": p.get("caption", ""), "bytes": 0, "size": 0,
                                    "polls": 0, "published": False}
            ver = transport_version()
            return _j(200, {"id": cid, "uri": f"{self.base}/ig-api-upload/{ver}/{cid}"})
        m = re.fullmatch(r"(\d+)/media_publish", rest)
        if m and method == "POST":
            c = self.containers.get(p.get("creation_id", ""))
            if not c:
                raise _Err(400, {"error": {"message": "Invalid creation_id", "code": 100}})
            if c["bytes"] == 0 or c["bytes"] != c["size"]:
                raise _Err(400, {"error": {"message": "Media upload incomplete", "code": 9007}})
            if c["polls"] <= self.processing_polls:
                raise _Err(400, {"error": {"message": "Media ID is not available", "code": 9007,
                                           "error_subcode": 2207027}})
            if c["published"]:
                raise _Err(400, {"error": {"message": "Container already published", "code": 100}})
            used = self._count("instagram", c["ig"])
            if used >= IG_DAILY:
                raise _Err(400, {"error": {"message": "Application request limit reached", "code": 4}})
            c["published"] = True
            mid = f"1800{next(self.ids):013d}"
            self.posts.append({"at": time.time(), "platform": "instagram", "account": c["ig"], "id": mid, "caption": c["caption"],
                               "bytes": c["size"]})
            return _j(200, {"id": mid})
        m = re.fullmatch(r"(\d+)/video_reels", rest)
        if m and method == "POST":
            phase = p.get("upload_phase")
            if phase == "start":
                vid = f"9{next(self.ids):014d}"
                self.videos[vid] = {"page": m.group(1), "bytes": 0, "size": 0, "polls": 0, "published": False}
                return _j(200, {"video_id": vid, "upload_url": f"{self.base}/video-upload/{transport_version()}/{vid}"})
            if phase == "finish":
                v = self.videos.get(p.get("video_id", ""))
                if not v or v["bytes"] == 0 or v["bytes"] != v["size"]:
                    raise _Err(400, {"error": {"message": "Upload not complete", "code": 6000}})
                if p.get("video_state") != "PUBLISHED":
                    raise _Err(400, {"error": {"message": "video_state must be PUBLISHED", "code": 100}})
                used = self._count("facebook", v["page"])
                if used >= FB_DAILY:
                    raise _Err(400, {"error": {"message": "Reels publishing limit reached", "code": 368}})
                v["published"] = True
                self.posts.append({"at": time.time(), "platform": "facebook", "account": v["page"], "id": p["video_id"],
                                   "caption": p.get("description", ""), "bytes": v["size"]})
                return _j(200, {"success": True})
            raise _Err(400, {"error": {"message": "upload_phase must be start or finish", "code": 100}})
        m = re.fullmatch(r"([\w-]+)", rest)
        if m and method == "GET":
            oid = m.group(1)
            fields = p.get("fields", "")
            if oid in self.containers:
                c = self.containers[oid]
                c["polls"] += 1
                code = "FINISHED" if c["polls"] > self.processing_polls and c["bytes"] == c["size"] > 0 \
                    else "IN_PROGRESS"
                if c["published"]:
                    code = "PUBLISHED"
                return _j(200, {"id": oid, "status_code": code})
            if oid in self.videos:
                v = self.videos[oid]
                v["polls"] += 1
                done = v["polls"] > self.processing_polls
                return _j(200, {"id": oid, "status": {
                    "video_status": "ready" if done else "processing",
                    "uploading_phase": {"status": "complete" if v["bytes"] == v["size"] > 0 else "in_progress",
                                        "bytes_transferred": v["bytes"]},
                    "processing_phase": {"status": "complete" if done else "in_progress"},
                    "publishing_phase": {"status": "complete" if (done and v["published"]) else "not_started"}}})
            if "permalink" in fields:
                return _j(200, {"id": oid, "permalink": f"https://www.instagram.com/reel/MOCK{oid[-6:]}/"})
        raise _Err(400, {"error": {"message": f"Unsupported {method} request: {rest}", "code": 100}})

    def _rupload(self, table, oid, h, body):
        if not h.get("authorization", "").startswith("OAuth "):
            raise _Err(401, {"debug_info": {"message": "missing Authorization: OAuth header"}})
        o = table.get(oid)
        if o is None:
            raise _Err(404, {"debug_info": {"message": "unknown upload id"}})
        try:
            offset, size = int(h.get("offset", "")), int(h.get("file_size", ""))
        except ValueError:
            raise _Err(400, {"debug_info": {"message": "offset and file_size headers are required"}})
        if offset != o["bytes"] or offset + len(body) > size:
            raise _Err(400, {"debug_info": {"message": "bad offset"}})
        o["size"] = size
        o["bytes"] = offset + len(body)
        return _j(200, {"success": True})

    # ------------------------------------------------------------ TikTok
    def _tt_auth(self, h):
        a = h.get("authorization", "")
        if not a.startswith("Bearer "):
            raise _Err(401, {"error": {"code": "access_token_invalid", "message": "no token"}})
        if a == "Bearer expired":
            raise _Err(401, {"error": {"code": "access_token_invalid", "message": "token expired"}})
        return a[7:]

    def _tiktok(self, method, path, p, js, h, body):
        ok = {"code": "ok", "message": "", "log_id": "mock"}
        if path == "/v2/oauth/token/":
            if p.get("grant_type") == "authorization_code" and not p.get("code_verifier"):
                raise _Err(400, {"error": "invalid_request", "error_description": "code_verifier is required"})
            return _j(200, {"access_token": f"act.mock{next(self.ids)}", "expires_in": 86400, "open_id": "mock-open-id",
                            "refresh_token": "rft.mock", "refresh_expires_in": 31536000,
                            "scope": "user.info.basic,video.publish,video.upload", "token_type": "Bearer"})
        if path.startswith("/tiktok-upload/"):
            pid = path.rsplit("/", 1)[1]
            t = self.tt.get(pid)
            if not t:
                raise _Err(404, {"error": {"code": "not_found"}})
            m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", h.get("content-range", ""))
            if not m or method != "PUT":
                raise _Err(400, {"error": {"code": "invalid_param", "message": "PUT with Content-Range required"}})
            a, b, total = map(int, m.groups())
            if a != t["bytes"] or b - a + 1 != len(body) or total != t["size"]:
                raise _Err(400, {"error": {"code": "invalid_param", "message": "chunk does not line up"}})
            t["bytes"] = b + 1
            t["chunks"] += 1
            return (201 if t["bytes"] == total else 206), {}, b""
        self._tt_auth(h)
        if path == "/v2/user/info/":
            return _j(200, {"data": {"user": {"open_id": "mock-open-id", "display_name": "Demo TikTok",
                                              "username": "democlips"}}, "error": ok})
        if path == "/v2/post/publish/creator_info/query/":
            return _j(200, {"data": {"creator_nickname": "Demo TikTok", "creator_username": "democlips",
                                     "privacy_level_options": self.tiktok_privacy, "comment_disabled": False,
                                     "duet_disabled": False, "stitch_disabled": True,
                                     "max_video_post_duration_sec": 600}, "error": ok})
        if path in ("/v2/post/publish/video/init/", "/v2/post/publish/inbox/video/init/"):
            direct = "inbox" not in path
            si = js.get("source_info") or {}
            if si.get("source") != "FILE_UPLOAD":
                raise _Err(400, {"error": {"code": "invalid_param", "message": "source must be FILE_UPLOAD here"}})
            size, chunk, count = (int(si.get(k) or 0) for k in ("video_size", "chunk_size", "total_chunk_count"))
            err = check_chunks(size, chunk, count)
            if err:
                raise _Err(400, {"error": {"code": "invalid_param", "message": err}})
            if direct:
                pi = js.get("post_info") or {}
                if pi.get("privacy_level") not in self.tiktok_privacy:
                    raise _Err(400, {"error": {"code": "privacy_level_option_mismatch", "message": "bad privacy"}})
                if pi.get("brand_content_toggle") and pi.get("privacy_level") == "SELF_ONLY":
                    raise _Err(400, {"error": {"code": "invalid_param", "message": "branded content can't be private"}})
                if len(pi.get("title", "")) > 2200:
                    raise _Err(400, {"error": {"code": "invalid_param", "message": "title too long"}})
                if self._count("tiktok") >= TIKTOK_DAILY:
                    raise _Err(403, {"error": {"code": "spam_risk_too_many_posts", "message": "daily cap"}})
            pid = f"v_pub_file~v2-1.{next(self.ids)}"
            self.tt[pid] = {"size": size, "bytes": 0, "chunks": 0, "count": count, "direct": direct, "polls": 0,
                            "title": (js.get("post_info") or {}).get("title", "")}
            return _j(200, {"data": {"publish_id": pid, "upload_url": f"{self.base}/tiktok-upload/{pid}"},
                            "error": ok})
        if path == "/v2/post/publish/status/fetch/":
            t = self.tt.get(js.get("publish_id", ""))
            if not t:
                raise _Err(400, {"error": {"code": "invalid_publish_id", "message": "unknown"}})
            t["polls"] += 1
            if t["bytes"] < t["size"]:
                return _j(200, {"data": {"status": "PROCESSING_UPLOAD", "uploaded_bytes": t["bytes"]}, "error": ok})
            if t["polls"] <= self.processing_polls:
                return _j(200, {"data": {"status": "PROCESSING_UPLOAD", "uploaded_bytes": t["bytes"]}, "error": ok})
            if not t["direct"]:
                return _j(200, {"data": {"status": "SEND_TO_USER_INBOX"}, "error": ok})
            if not t.get("post_id"):
                t["post_id"] = 7400000000000000000 + next(self.ids)
                self.posts.append({"at": time.time(), "platform": "tiktok", "account": "mock-open-id", "id": str(t["post_id"]),
                                   "caption": t["title"], "bytes": t["size"]})
            return _j(200, {"data": {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [t["post_id"]]},
                            "error": ok})
        raise _Err(404, {"error": {"code": "not_found", "message": path}})

    # ------------------------------------------------------------ YouTube
    def _youtube(self, method, path, p, js, h, body):
        if not h.get("authorization", "").startswith("Bearer "):
            raise _Err(401, {"error": {"code": 401, "message": "Login Required"}})
        if h["authorization"] == "Bearer expired":
            raise _Err(401, {"error": {"code": 401, "message": "Invalid Credentials",
                                       "errors": [{"reason": "authError"}]}})
        if path == "/youtube/v3/channels":
            return _j(200, {"items": [{"id": "UCmockchannel00000000001", "snippet": {"title": "Demo Shorts"}}]})
        if path == "/upload/youtube/v3/videos" and method == "POST":
            if p.get("uploadType") != "resumable":
                raise _Err(400, {"error": {"code": 400, "message": "uploadType=resumable expected"}})
            sn, stt = js.get("snippet") or {}, js.get("status") or {}
            if not sn.get("title") or len(sn["title"]) > 100 or "<" in sn["title"] or ">" in sn["title"]:
                raise _Err(400, {"error": {"code": 400, "message": "invalid title", "errors": [{"reason": "invalidTitle"}]}})
            if len(sn.get("description", "")) > 5000:
                raise _Err(400, {"error": {"code": 400, "errors": [{"reason": "invalidDescription"}]}})
            if not isinstance(stt.get("selfDeclaredMadeForKids"), bool):
                raise _Err(400, {"error": {"code": 400, "message": "selfDeclaredMadeForKids must be set"}})
            try:
                size = int(h.get("x-upload-content-length", ""))
            except ValueError:
                raise _Err(400, {"error": {"code": 400, "message": "X-Upload-Content-Length required"}})
            uid = f"mockupload{next(self.ids)}"
            self.yt[uid] = {"size": size, "meta": js}
            return 200, {"Location": f"{self.base}/upload/youtube/v3/videos?uploadType=resumable&upload_id={uid}"}, b""
        if path == "/upload/youtube/v3/videos" and method == "PUT":
            u = self.yt.get(p.get("upload_id", ""))
            if not u:
                raise _Err(404, {"error": {"code": 404, "message": "unknown upload"}})
            if len(body) != u["size"]:
                raise _Err(400, {"error": {"code": 400, "message": "size mismatch"}})
            vid = f"mock{next(self.ids):07d}"
            self.posts.append({"at": time.time(), "platform": "youtube", "account": "UCmockchannel00000000001", "id": vid,
                               "caption": u["meta"]["snippet"].get("description", ""), "bytes": len(body),
                               "title": u["meta"]["snippet"]["title"],
                               "privacy": u["meta"]["status"].get("privacyStatus")})
            return _j(200, {"kind": "youtube#video", "id": vid, "snippet": u["meta"]["snippet"],
                            "status": {"uploadStatus": "uploaded", **u["meta"]["status"]}})
        raise _Err(404, {"error": {"code": 404, "message": path}})


def check_chunks(size: int, chunk: int, count: int) -> str | None:
    """TikTok's FILE_UPLOAD rules (Media Transfer Guide): chunks 5-64 MB except a final chunk of up to 128 MB,
    files under 5 MB (and up to 64 MB) may go as one chunk, count = floor(size / chunk), at most 1000 chunks."""
    MB = 1024 * 1024
    if size <= 0 or chunk <= 0 or count <= 0:
        return "video_size, chunk_size and total_chunk_count are required"
    if count == 1:
        return None if (chunk == size and size <= 64 * MB) else "a single chunk must be the whole file, up to 64 MB"
    if not 5 * MB <= chunk <= 64 * MB:
        return "chunk_size must be between 5 MB and 64 MB"
    if count != size // chunk or count > 1000:
        return "total_chunk_count must be video_size // chunk_size, at most 1000"
    if size - chunk * (count - 1) > 128 * MB:
        return "the last chunk may not exceed 128 MB"
    return None


def transport_version() -> str:
    from .transport import GRAPH_VERSION
    return GRAPH_VERSION


class _Err(Exception):
    def __init__(self, status: int, payload: dict):
        super().__init__(status)
        self.status, self.payload = status, payload


def _j(status: int, obj: dict) -> tuple[int, dict, bytes]:
    return status, {"Content-Type": "application/json"}, json.dumps(obj).encode()


def _redirect(uri: str, params: dict) -> tuple[int, dict, bytes]:
    sep = "&" if "?" in uri else "?"
    return 302, {"Location": uri + sep + urllib.parse.urlencode(params)}, b""


_shared: Mock | None = None


def shared() -> Mock:
    global _shared
    if _shared is None:
        _shared = Mock()
    return _shared


def serve(port: int = 0, mock: Mock | None = None) -> tuple[ThreadingHTTPServer, Mock]:
    """Run the mock as a local HTTP server on 127.0.0.1. Returns (server, mock); call serve_forever yourself."""
    mk = mock or Mock()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            st, rh, rb = mk.handle(self.command, mk.base + self.path, dict(self.headers.items()), raw)
            self.send_response(st)
            for k, v in rh.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(rb)))
            self.end_headers()
            self.wfile.write(rb)

        do_GET = do_POST = do_PUT = _do

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    mk.base = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, mk
