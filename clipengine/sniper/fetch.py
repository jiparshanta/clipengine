"""Polite HTTP for the sniper.

Every request:
* names itself honestly (`UA`), sends no cookies and never signs in;
* goes through robots.txt first when it reads a web page or feed (RFC 9309: a missing robots.txt allows, a server
  error disallows for now). Official APIs (googleapis.com with your own API key) are not crawled pages, so they skip it;
* asks with If-None-Match / If-Modified-Since, so an unchanged feed costs the site almost nothing;
* waits `host_gap` seconds between two requests to the same host, whatever the number of sources on it;
* refuses hosts whose terms forbid automated access, or that need a login, and pages that bounce to a sign-in page.

The transport is injectable (`transport(url, headers) -> Resp`), so tests and the demo run the same code offline.
"""
from __future__ import annotations

import ipaddress
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

UA = "ClipEngine-sniper/1.0 (+https://github.com/jiparshanta/clipengine; checks a campaign's public sources a few times an hour)"
ROBOTS_TTL = 24 * 3600
HOST_GAP = 20.0                  # seconds between two requests to one website
API_GAP = 1.0                    # ... and to Google's APIs, which meter you by quota instead
MAX_BYTES = 5_000_000            # a feed or a page; anything bigger is cut

# host suffix -> why it is never fetched
BLOCKED = {
    "whop.com": "Whop's terms forbid automated access. Add the campaign's source Doc, Drive folder or YouTube channel "
                "(the links in its 'Available content') instead.",
    "tiktok.com": "TikTok profiles can't be watched without breaking its terms; watch the creator's YouTube or Drive drops.",
    "instagram.com": "Instagram can't be watched without breaking its terms; watch the creator's YouTube or Drive drops.",
    "facebook.com": "Facebook pages can't be watched without breaking its terms.",
    "x.com": "X can't be read without its paid API; watch the creator's YouTube or Drive drops.",
    "twitter.com": "X can't be read without its paid API; watch the creator's YouTube or Drive drops.",
    "discord.com": "Discord channels need a bot added by the server owner; reading them as you would break its terms.",
    "discord.gg": "Discord channels need a bot added by the server owner; reading them as you would break its terms.",
}
# these hosts are read through their official API by the matching source kind, never as pages
API_ONLY = {
    "youtube.com": "YouTube is read through the YouTube Data API (add it as a YouTube source).",
    "youtu.be": "YouTube is read through the YouTube Data API (add it as a YouTube source).",
    "docs.google.com": "Google Docs are read through the Drive API (add it as a Google Doc source).",
    "drive.google.com": "Google Drive is read through the Drive API (add it as a Drive folder source).",
}
LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|signin|auth/|oauth|accounts/servicelogin|sso)\b", re.I)


class SourceError(Exception):
    """A source could not be read. `permanent` pauses the source until you change it; `retry_after` (s) asks for
    a longer wait than the usual back-off."""

    def __init__(self, msg: str, *, permanent: bool = False, retry_after: float | None = None, status: int = 0):
        super().__init__(msg)
        self.permanent, self.retry_after, self.status = permanent, retry_after, status


@dataclass
class Resp:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    url: str = ""

    @property
    def text(self) -> str:
        ctype = self.headers.get("content-type", "")
        m = re.search(r"charset=([\w-]+)", ctype)
        try:
            return self.body.decode(m.group(1) if m else "utf-8", "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")

    def json(self):
        import json
        return json.loads(self.body or b"null")


class _NoCookies(urllib.request.HTTPRedirectHandler):
    pass


def urllib_transport(url: str, headers: dict, timeout: float = 30) -> Resp:
    """Real HTTPS with no cookie jar. Redirects are followed; the final URL is returned so a login bounce shows."""
    opener = urllib.request.build_opener(_NoCookies())
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as r:
            body = r.read(MAX_BYTES + 1)[:MAX_BYTES]
            return Resp(r.status, {k.lower(): v for k, v in r.headers.items()}, body, r.geturl())
    except urllib.error.HTTPError as e:
        return Resp(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, (e.read() or b"")[:MAX_BYTES], url)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SourceError(f"network: {getattr(e, 'reason', e)}") from e


def host_of(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _suffix_match(host: str, table: dict) -> str | None:
    for h, why in table.items():
        if host == h or host.endswith("." + h):
            return why
    return None


def check_url(url: str, *, api: bool = False) -> None:
    """Raise SourceError(permanent) for a URL the sniper must never request."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("https", "http", "mock"):
        raise SourceError(f"only http(s) addresses can be watched, not {u.scheme or 'this'}", permanent=True)
    if u.scheme == "mock":
        return
    host = (u.hostname or "").lower()
    if not host:
        raise SourceError("that address has no host", permanent=True)
    if u.username or u.password:
        raise SourceError("addresses with a user name or password in them are refused", permanent=True)
    why = _suffix_match(host, BLOCKED)
    if why:
        raise SourceError(why, permanent=True)
    if not api:
        why = _suffix_match(host, API_ONLY)
        if why:
            raise SourceError(why, permanent=True)
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise SourceError("local and private addresses can't be watched", permanent=True)
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise SourceError("local and private addresses can't be watched", permanent=True)
    except ValueError:
        pass


class Fetcher:
    def __init__(self, transport=None, clock=time.time, sleep=time.sleep, host_gap: float = HOST_GAP,
                 robots_ttl: float = ROBOTS_TTL):
        self.transport = transport or urllib_transport
        self.clock, self.sleep = clock, sleep
        self.host_gap, self.robots_ttl = host_gap, robots_ttl
        self._last: dict[str, float] = {}
        self._robots: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()
        self.log: list[dict] = []          # every request made (url without key, status), newest last

    # ---- pacing
    def _wait_turn(self, host: str, gap: float) -> None:
        with self._lock:
            last = self._last.get(host)
            now = self.clock()
            wait = 0.0 if last is None else max(0.0, last + gap - now)
            self._last[host] = now + wait
        if wait > 0:
            self.sleep(wait)

    def _raw(self, url: str, headers: dict, api: bool = False) -> Resp:
        local = getattr(self.transport, "is_local", None)
        if not (local and local(url)):   # the built-in demo world is not a site: no need to wait for it
            self._wait_turn(host_of(url) or url, API_GAP if api else self.host_gap)
        h = {"User-Agent": UA, "Accept-Encoding": "identity", **headers}
        r = self.transport(url, h)
        self.log.append({"url": re.sub(r"([?&]key=)[^&]+", r"\1***", url), "status": r.status, "at": self.clock()})
        del self.log[:-200]
        return r

    # ---- robots.txt
    def robots_allows(self, url: str) -> bool:
        from urllib.robotparser import RobotFileParser
        u = urllib.parse.urlsplit(url)
        origin = f"{u.scheme}://{u.netloc}"
        hit = self._robots.get(origin)
        if hit and self.clock() - hit[0] < self.robots_ttl:
            rp = hit[1]
        else:
            try:
                r = self._raw(origin + "/robots.txt", {"Accept": "text/plain"})
            except SourceError:
                return False                      # unreachable: treat as disallowed for now (RFC 9309 2.3.1.4)
            rp = RobotFileParser()
            if r.status >= 500:
                rp.disallow_all = True
            elif r.status >= 400:
                rp.allow_all = True               # no robots.txt: everything allowed
            else:
                rp.parse(r.text.splitlines())
            self._robots[origin] = (self.clock(), rp)
        return rp.can_fetch(UA, url)

    # ---- the one way in
    def get(self, url: str, *, etag: str | None = None, last_modified: str | None = None, api: bool = False,
            accept: str = "*/*", headers: dict | None = None) -> Resp:
        check_url(url, api=api)
        if not api and not url.startswith("mock:") and not self.robots_allows(url):
            raise SourceError("the site's robots.txt asks bots not to read this address, so ClipEngine won't",
                              permanent=True)
        h = {"Accept": accept, **(headers or {})}
        if etag:
            h["If-None-Match"] = etag
        if last_modified:
            h["If-Modified-Since"] = last_modified
        r = self._raw(url, h, api=api)
        if r.status in (429, 503):
            ra = r.headers.get("retry-after", "")
            raise SourceError(f"the site asked to slow down ({r.status})", status=r.status,
                              retry_after=float(ra) if ra.isdigit() else 3600.0)
        if r.status in (401, 403):
            raise SourceError("this address needs a login or a key it doesn't have; ClipEngine only reads public "
                              "sources", permanent=True, status=r.status)
        if r.status == 404 or r.status == 410:
            raise SourceError("the address doesn't exist (any more)", permanent=True, status=r.status)
        if r.status >= 400:
            raise SourceError(f"HTTP {r.status}", status=r.status)
        final = r.url or url
        if not api and host_of(final) and final != url and LOGIN_PATH.search(urllib.parse.urlsplit(final).path) \
                and not LOGIN_PATH.search(urllib.parse.urlsplit(url).path):
            raise SourceError("the page sends visitors to a sign-in page; ClipEngine never signs in to read a "
                              "campaign", permanent=True)
        if final != url:
            check_url(final, api=api)
        return r
