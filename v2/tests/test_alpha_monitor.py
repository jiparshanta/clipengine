"""alpha_monitor.py: the watchlist, feed/listing parsing and the poll that queues new items (no network: fakes)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from v2.sourcing import alpha_monitor as am

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def rfc822(d: datetime) -> str:
    return d.strftime("%a, %d %b %Y %H:%M:%S +0000")


def rss(items) -> bytes:
    body = "".join(
        f"<item><title>{t}</title><guid>{g}</guid><link>{link}</link>"
        + (f'<enclosure url="{enc}" type="audio/mpeg"/>' if enc else "")
        + f"<pubDate>{rfc822(d)}</pubDate></item>" for t, g, link, enc, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


ATOM = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
 <entry><id>yt:video:AAAAAAAAAAA</id><yt:videoId>AAAAAAAAAAA</yt:videoId><title>Older</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=AAAAAAAAAAA"/><published>2026-12-08T10:00:00+00:00</published></entry>
 <entry><id>yt:video:BBBBBBBBBBB</id><yt:videoId>BBBBBBBBBBB</yt:videoId><title>Newer</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=BBBBBBBBBBB"/><published>2026-12-10T09:00:00Z</published></entry>
</feed>"""


class FakeQueue:
    def __init__(self, fail_on: str | None = None):
        self.jobs = []
        self.fail_on = fail_on

    def submit(self, ref, brief, mock=None, max_render=None, options=None, origin=None):
        if self.fail_on and self.fail_on in ref:
            raise ValueError("queue is full")
        self.jobs.append({"ref": ref, "brief": brief, "max_render": max_render, "options": options, "origin": origin})
        return {"id": f"j{len(self.jobs)}"}


def wl(**src):
    base = {"name": "pod", "type": "rss", "url": "https://example.com/feed.xml"}
    base.update(src)
    return am.Watchlist.model_validate({"defaults": {"brand": "founder_war_stories", "max_render": 3}, "watch": [base]})


def test_example_watchlist_loads():
    w = am.load_watchlist(REPO / "v2" / "sourcing" / "sources.example.yaml")
    assert {s.type for s in w.watch} == {"rss", "youtube", "twitch", "kick", "x_spaces"}
    x = next(s for s in w.watch if s.type == "x_spaces")
    assert x.urls and x.url is None


@pytest.mark.parametrize("bad", [
    {"watch": [{"name": "a", "type": "rss"}]},                                      # no url
    {"watch": [{"name": "a", "type": "rss", "url": "ftp://x"}]},
    {"watch": [{"name": "a b", "type": "rss", "url": "https://example.com"}]},
    {"watch": [{"name": "a", "type": "x_spaces"}]},
    {"watch": [{"name": "a", "type": "rss", "url": "https://example.com"}] * 2},  # duplicate name
    {"watch": [], "extra": 1},
])
def test_bad_watchlists_are_rejected(bad):
    with pytest.raises(Exception):
        am.Watchlist.model_validate(bad)


def test_parse_rss_prefers_platform_links_then_enclosures():
    xml = rss([("Ep 2", "g2", "https://example.com/ep2", "https://cdn.example.com/ep2.mp4", NOW),
               ("Ep 1", "g1", "https://www.youtube.com/watch?v=CCCCCCCCCCC", None, NOW - timedelta(days=1))])
    items = am.parse_feed(xml, "pod")
    assert [i.id for i in items] == ["g2", "g1"]
    assert items[0].url == "https://cdn.example.com/ep2.mp4"
    assert items[1].url.startswith("https://www.youtube.com/watch")
    assert items[0].published == NOW


def test_parse_atom_youtube_feed_newest_first():
    items = am.parse_feed(ATOM, "yt")
    assert [i.title for i in items] == ["Newer", "Older"]
    assert items[0].url == "https://www.youtube.com/watch?v=BBBBBBBBBBB"


@pytest.mark.parametrize("v,ok", [("20261210", True), (1765360800, True), ("2026-12-10T09:00:00Z", True),
                                  ("Wed, 10 Dec 2026 09:00:00 GMT", True), ("garbage", False), (None, False)])
def test_timestamps(v, ok):
    assert (am._ts(v) is not None) == ok


def test_listing_urls():
    assert am.listing_url("youtube", "https://www.youtube.com/@x") == "https://www.youtube.com/@x/videos"
    assert am.listing_url("youtube", "https://www.youtube.com/@x/streams") == "https://www.youtube.com/@x/streams"
    assert am.listing_url("twitch", "https://www.twitch.tv/someone") == \
        "https://www.twitch.tv/someone/videos?filter=archives&sort=time"
    assert am.listing_url("kick", "https://kick.com/someone") == "https://kick.com/someone/videos"


def test_parse_listing_flattens_tabs_and_flags_live():
    data = {"entries": [
        {"_type": "playlist", "entries": [
            {"id": "v1", "title": "Replay", "upload_date": "20261209"},
            {"id": "v2", "title": "Now live", "live_status": "is_live", "upload_date": "20261210"}]},
        {"id": "v3", "title": "Upcoming", "live_status": "is_upcoming", "timestamp": 1765400000}]}
    items = am.parse_listing(data, "youtube", "ch")
    by = {i.id: i for i in items}
    assert by["v1"].url == "https://www.youtube.com/watch?v=v1" and not by["v1"].live
    assert by["v2"].live and by["v3"].live
    tw = am.parse_listing({"entries": [{"id": "v123", "title": "x"}]}, "twitch", "t")
    assert tw[0].url == "https://www.twitch.tv/videos/123"


def test_first_poll_backfills_then_only_new_items(settings):
    feed = [("New", "g3", "https://www.youtube.com/watch?v=DDDDDDDDDDD", None, NOW - timedelta(hours=1)),
            ("Mid", "g2", "https://www.youtube.com/watch?v=EEEEEEEEEEE", None, NOW - timedelta(hours=5))]
    f = am.Fetchers(get=lambda url: rss(feed), ytdlp=lambda cmd: {})
    q = FakeQueue()
    r = am.poll(wl(backfill=1), settings, queue=q, fetchers=f, now=NOW)
    assert [e["ref"] for e in r.queued] == [feed[0][2]]
    assert r.skipped[0]["reason"].startswith("baseline")
    job = q.jobs[0]
    assert job["origin"] == "alpha:pod" and job["max_render"] == 3
    assert job["options"]["brand"] == "founder_war_stories" and job["brief"].campaign_id == "alpha_pod"
    # second poll: nothing new
    assert not am.poll(wl(backfill=1), settings, queue=q, fetchers=f, now=NOW).queued
    feed.insert(0, ("Newest", "g4", "https://www.youtube.com/watch?v=FFFFFFFFFFF", None, NOW))
    r3 = am.poll(wl(backfill=1), settings, queue=q, fetchers=f, now=NOW)
    assert [e["title"] for e in r3.queued] == ["Newest"] and len(q.jobs) == 2


def test_old_audio_and_live_items_are_skipped(settings):
    feed = [("Audio", "a", "https://example.com/p", "https://cdn.example.com/a.mp3", NOW),
            ("Old", "o", "https://www.youtube.com/watch?v=GGGGGGGGGGG", None, NOW - timedelta(days=10))]
    f = am.Fetchers(get=lambda url: rss(feed))
    r = am.poll(wl(backfill=5), settings, queue=FakeQueue(), fetchers=f, now=NOW)
    reasons = {s["ref"]: s["reason"] for s in r.skipped}
    assert "audio-only" in reasons["https://cdn.example.com/a.mp3"]
    assert "older" in reasons["https://www.youtube.com/watch?v=GGGGGGGGGGG"]
    assert not r.queued
    r2 = am.poll(wl(backfill=5, allow_audio=True, name="pod2"), settings, queue=FakeQueue(), fetchers=f, now=NOW)
    assert [e["ref"] for e in r2.queued] == ["https://cdn.example.com/a.mp3"]

    listing = {"entries": [{"id": "L", "title": "live", "is_live": True, "upload_date": "20261210"}]}
    yt = am.Watchlist.model_validate({"watch": [{"name": "ch", "type": "youtube", "url": "https://www.youtube.com/@x"}]})
    fl = am.Fetchers(ytdlp=lambda cmd: listing)
    for _ in range(2):        # a live item is never marked seen, so it is reported again until the replay is up
        r3 = am.poll(yt, settings, queue=FakeQueue(), fetchers=fl, now=NOW)
        assert r3.skipped[0]["reason"] == "live or upcoming"


def test_dry_run_queues_nothing_and_saves_no_state(settings):
    feed = [("New", "g1", "https://www.youtube.com/watch?v=HHHHHHHHHHH", None, NOW)]
    f = am.Fetchers(get=lambda url: rss(feed))
    r = am.poll(wl(backfill=1), settings, fetchers=f, dry_run=True, now=NOW)
    assert r.queued and r.queued[0]["job_id"] is None
    assert not am.state_path(settings).exists()


def test_fetch_and_queue_errors_are_reported(settings):
    def boom(url):
        raise ConnectionError("down")
    r = am.poll(wl(), settings, queue=FakeQueue(), fetchers=am.Fetchers(get=boom), now=NOW)
    assert r.errors and "ConnectionError" in r.errors[0]
    feed = [("New", "g1", "https://www.youtube.com/watch?v=IIIIIIIIIII", None, NOW)]
    r2 = am.poll(wl(backfill=1, name="p2"), settings, queue=FakeQueue(fail_on="IIII"),
                 fetchers=am.Fetchers(get=lambda u: rss(feed)), now=NOW)
    assert "could not queue" in r2.errors[0] and not r2.queued


def test_x_spaces_probe_each_space(settings):
    w = am.Watchlist.model_validate({"defaults": {"backfill": 5}, "watch": [{"name": "sp", "type": "x_spaces",
                                     "urls": ["https://x.com/i/spaces/1A", "https://x.com/i/spaces/1B"]}]})
    cmds = []

    def ytdlp(cmd):
        cmds.append(cmd)
        if cmd[-1].endswith("1B"):
            raise RuntimeError("not up yet")
        return {"id": "1A", "title": "Space", "webpage_url": "https://x.com/i/spaces/1A", "timestamp": NOW.timestamp(),
                "live_status": "was_live"}
    q = FakeQueue()
    r = am.poll(w, settings, queue=q, fetchers=am.Fetchers(ytdlp=ytdlp), now=NOW)
    assert len(cmds) == 2 and [j["ref"] for j in q.jobs] == ["https://x.com/i/spaces/1A"] and not r.errors
