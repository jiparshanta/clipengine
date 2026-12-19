"""HTTP for the posting hub: a real transport (urllib, no extra packages) and an in-process mock transport.

Platform clients only ever talk through `Transport.request`, so a dry run and the tests run exactly the same code
as a real post, minus the network.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

GRAPH_VERSION = os.environ.get("CLIPENGINE_GRAPH_VERSION") or "v24.0"

REAL_HOSTS = {
    "graph": "https://graph.facebook.com",
    "rupload": "https://rupload.facebook.com",
    "fb_dialog": "https://www.facebook.com",
    "tiktok": "https://open.tiktokapis.com",
    "tiktok_auth": "https://www.tiktok.com",
    "google_auth": "https://accounts.google.com",
    "google_token": "https://oauth2.googleapis.com",
    "youtube": "https://www.googleapis.com",
}


def host(name: str) -> str:
    """Base URL for one API host. CLIPENGINE_HUB_API_BASE points every host at one mock server (tests, demos)."""
    base = os.environ.get("CLIPENGINE_HUB_API_BASE")
    return base.rstrip("/") if base else REAL_HOSTS[name]


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> dict:
        try:
            d = json.loads(self.body or b"{}")
        except ValueError:
            return {"_raw": self.body[:300].decode("utf-8", "replace")}
        return d if isinstance(d, dict) else {"data": d}

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


class Transport:
    """Real HTTPS. Never raises on 4xx/5xx: callers read `status`."""
    name = "https"

    def __init__(self, timeout: float = 120):
        self.timeout = timeout
        self.calls: list[dict] = []

    def request(self, method: str, url: str, *, params: dict | None = None, data: dict | None = None,
                json_body: dict | None = None, body: bytes | None = None, headers: dict | None = None) -> Response:
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        h = dict(headers or {})
        payload = None
        if json_body is not None:
            payload = json.dumps(json_body).encode()
            h.setdefault("Content-Type", "application/json; charset=UTF-8")
        elif data is not None:
            payload = urllib.parse.urlencode(data).encode()
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body is not None:
            payload = body
        self.calls.append(_redact(method, url, h, len(payload or b"")))
        req = urllib.request.Request(url, data=payload, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return Response(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read())
        except urllib.error.HTTPError as e:
            return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return Response(599, {}, json.dumps({"error": {"message": f"network error: {e}"}}).encode())


class MockTransport(Transport):
    """Answers like the four platforms' APIs, in process, with no network. Used by dry runs, demo accounts and
    tests. See mock.py for what it simulates."""
    name = "mock"

    def __init__(self, mock=None):
        super().__init__()
        from .mock import shared
        self.mock = mock or shared()

    def request(self, method, url, *, params=None, data=None, json_body=None, body=None, headers=None):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        h = {k.lower(): str(v) for k, v in (headers or {}).items()}
        if json_body is not None:
            raw = json.dumps(json_body).encode()
            h.setdefault("content-type", "application/json")
        elif data is not None:
            raw = urllib.parse.urlencode(data).encode()
            h.setdefault("content-type", "application/x-www-form-urlencoded")
        else:
            raw = body or b""
        self.calls.append(_redact(method, url, h, len(raw)))
        status, rh, rb = self.mock.handle(method, url, h, raw)
        return Response(status, {k.lower(): v for k, v in rh.items()}, rb)


_SECRET_KEYS = ("access_token", "client_secret", "code", "refresh_token", "fb_exchange_token", "code_verifier",
                "input_token")


def _redact(method: str, url: str, headers: dict, size: int) -> dict:
    """A log line for one call, with every token and secret removed."""
    u = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    q = [(k, "***" if k in _SECRET_KEYS else v[:80]) for k, v in q]
    path = u.path
    clean = urllib.parse.urlunsplit((u.scheme, u.netloc, path, urllib.parse.urlencode(q), ""))
    return {"method": method, "url": clean, "bytes": size}
