"""Campaign sniper: source detection, polite fetching (robots.txt, pacing, conditional GET, blocked hosts, login
walls), feed/page/Doc/Drive/YouTube reading against the built-in pretend campaign, new-video detection, filters,
rule-change holds, the runner, the /sniper routes and the CLI. Nothing here touches a real site."""
import json
import os
import stat
import sys
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest

from clipengine.sniper import api as A, mock as M, sources as S, store as T, watch as W
from clipengine.sniper.fetch import Fetcher, Resp, SourceError, UA, check_url


@pytest.fixture(autouse=True)
def sniperdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_SNIPER_DIR", str(tmp_path / "sniper"))
    monkeypatch.setenv("CLIPENGINE_SNIPER_WORKER", "0")
    monkeypatch.setenv("CLIPENGINE_HUB_WORKER", "0")
    monkeypatch.delenv("CLIPENGINE_GOOGLE_API_KEY", raising=False)
    yield tmp_path / "sniper"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def offline(url, headers):
    raise AssertionError(f"tried the real internet: {url}")


@pytest.fixture
def world(tmp_path):
    w = M.World(path=M.world_path())
    w.save()
    return w


@pytest.fixture
def fetcher(world):
    return Fetcher(transport=M.routing_transport(real=offline), sleep=lambda s: None, host_gap=0)


@pytest.fixture
def con():
    c = T.connect()
    yield c
    c.close()


def _due_all(con):
    for s in T.sources_of(con):
        T.update_source(con, s["id"], next_check=0)


def _tick(con, f):
    _due_all(con)
    return W.tick(con, f, start_runs=False)


# ------------------------------------------------------------------ classify / links
@pytest.mark.parametrize("url,kind,ref", [
    ("https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv", "youtube", {"channel": "UCabcdefghijklmnopqrstuv"}),
    ("youtube.com/@SomeCreator/videos", "youtube", {"handle": "@SomeCreator"}),
    ("https://www.youtube.com/playlist?list=PL123abc", "youtube", {"playlist": "PL123abc"}),
    ("https://youtube.com/user/oldname", "youtube", {"username": "oldname"}),
    ("https://drive.google.com/drive/folders/1AbCdEfGhIjKlMn?resourcekey=0-xyz", "drive",
     {"folder": "1AbCdEfGhIjKlMn", "resourcekey": "0-xyz"}),
    ("https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMn", "drive", {"folder": "1AbCdEfGhIjKlMn"}),
    ("https://docs.google.com/document/d/1DocIdDocIdDocId/edit?usp=sharing", "gdoc", {"doc": "1DocIdDocIdDocId"}),
    ("https://agency.example.org/drops.xml", "web", {"url": "https://agency.example.org/drops.xml"}),
])
def test_classify(url, kind, ref):
    assert S.classify(url) == (kind, ref)


@pytest.mark.parametrize("url,why", [
    ("https://whop.com/some-campaign/", "Whop's terms"),
    ("https://www.tiktok.com/@creator", "TikTok"),
    ("https://discord.gg/abc", "Discord"),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "single YouTube video"),
    ("https://drive.google.com/file/d/1FileFileFile/view", "single Drive file"),
    ("http://localhost:8080/feed", "local and private"),
    ("http://192.168.1.10/feed", "local and private"),
    ("ftp://example.org/x", "only http"),
    ("https://user:pw@example.org/x", "user name or password"),
])
def test_classify_refuses(url, why):
    with pytest.raises(SourceError) as e:
        S.classify(url)
    assert why in str(e.value) and e.value.permanent


def test_check_url_routes_google_hosts_to_their_api():
    with pytest.raises(SourceError, match="Drive API"):
        check_url("https://drive.google.com/drive/folders/x")
    check_url("https://drive.google.com/drive/folders/x", api=True)  # fine through the API path


@pytest.mark.parametrize("url,key", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", "yt:dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ", "yt:dQw4w9WgXcQ"),
    ("https://www.youtube.com/live/dQw4w9WgXcQ", "yt:dQw4w9WgXcQ"),
    ("https://drive.google.com/file/d/1FileFileFile/view?usp=drive_link", "drive:1FileFileFile"),
    ("https://drive.google.com/open?id=1FileFileFile", "drive:1FileFileFile"),
    ("https://cdn.example.org/ep12.mp4", "url:https://cdn.example.org/ep12.mp4"),
    ("https://example.org/about", None),
])
def test_video_key(url, key):
    got = S.video_key(url)
    assert (got[0] if got else None) == key


def test_links_in_html_and_text():
    html = ('<a href="/ep/1.mp4">one</a> see https://youtu.be/dQw4w9WgXcQ. and '
            '<a href="https://drive.google.com/drive/folders/1FolderFolder">raw</a>')
    items, sugg = S.items_and_suggestions(html, "https://site.example/x/", "the page")
    assert {i.key for i in items} == {"url:https://site.example/ep/1.mp4", "yt:dQw4w9WgXcQ"}
    assert sugg == [("https://drive.google.com/drive/folders/1FolderFolder", "linked in the page")]


# ------------------------------------------------------------------ fetching manners
def test_fetch_sends_honest_ua_no_cookies_and_conditional_headers():
    seen = []

    def t(url, h):
        seen.append((url, h))
        if url.endswith("/robots.txt"):
            return Resp(404, {}, b"", url)
        return Resp(304, {}, b"", url)
    f = Fetcher(transport=t, sleep=lambda s: None, host_gap=0)
    r = f.get("https://agency.example.org/feed", etag='"abc"', last_modified="Mon, 01 Dec 2026 10:00:00 GMT")
    assert r.status == 304
    url, h = seen[-1]
    assert h["User-Agent"] == UA and "Cookie" not in h
    assert h["If-None-Match"] == '"abc"' and h["If-Modified-Since"].startswith("Mon")


def test_robots_txt_is_obeyed(world, fetcher):
    with pytest.raises(SourceError, match="robots.txt") as e:
        fetcher.get("https://campaign.example/private/drops")
    assert e.value.permanent
    assert fetcher.get("https://campaign.example/rules").status == 200


@pytest.mark.parametrize("status,allowed", [(404, True), (410, True), (500, False), (503, False)])
def test_robots_status_rules(status, allowed):
    def t(url, h):
        return Resp(status if url.endswith("robots.txt") else 200, {}, b"ok", url)
    f = Fetcher(transport=t, sleep=lambda s: None, host_gap=0)
    assert f.robots_allows("https://a.example.org/feed") is allowed


def test_one_gap_per_host_across_sources():
    clock = Clock()
    f = Fetcher(transport=lambda u, h: Resp(200 if not u.endswith("robots.txt") else 404, {}, b"x", u),
                clock=clock, sleep=clock.sleep, host_gap=20)
    f.get("https://a.example.org/one")       # robots + page
    f.get("https://a.example.org/two")
    f.get("https://b.example.org/one")       # another host: no wait for a's turn
    assert clock.slept == [20, 20, 20]      # a: robots then page, a again; b: robots free, page waits only for b


def test_slow_down_and_login_wall(world, fetcher):
    with pytest.raises(SourceError) as e:
        fetcher.get("https://campaign.example/slow")
    assert e.value.retry_after == 120 and not e.value.permanent
    with pytest.raises(SourceError, match="sign-in page") as e:
        fetcher.get("https://campaign.example/members")
    assert e.value.permanent


def test_api_key_never_logged(world, fetcher):
    S.poll_gdoc(fetcher, {"doc": M.DOC}, {}, "AIzaSECRETSECRETSECRETSECRET")
    assert fetcher.log and all("SECRET" not in x["url"] for x in fetcher.log)


# ------------------------------------------------------------------ parsing
def test_parse_rss_and_atom():
    rss = (b'<?xml version="1.0"?><rss version="2.0"><channel><item><title>Ep 9</title>'
           b'<link>https://www.youtube.com/watch?v=abcdefghijk</link><pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>'
           b'</item><item><title>Raw</title><link>https://agency.example.org/post/2</link>'
           b'<enclosure url="https://cdn.example.org/raw2.mp4" type="video/mp4"/></item>'
           b'<item><title>Blog post</title><link>https://agency.example.org/post/3</link></item></channel></rss>')
    items = S.parse_feed(rss, "https://agency.example.org/feed")
    assert [(i.key, i.title) for i in items] == [("yt:abcdefghijk", "Ep 9"), ("url:https://cdn.example.org/raw2.mp4", "Raw")]
    assert items[0].published == pytest.approx(1796119200.0)
    atom = (b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
            b'<entry><title>New</title><yt:videoId>zyxwvutsrqp</yt:videoId><link rel="alternate" href="https://x.example/v"/>'
            b'<published>2026-12-01T10:00:00+00:00</published></entry></feed>')
    assert [i.key for i in S.parse_feed(atom, "https://x.example/")] == ["yt:zyxwvutsrqp"]
    assert S.parse_feed(b"<html><body>hi</body></html>", "https://x.example/") is None


def test_feed_with_entities_is_refused():
    bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel><item><title>&a;</title></item></channel></rss>'
    with pytest.raises(SourceError, match="entities"):
        S.parse_feed(bomb, "https://x.example/")


def test_page_text_drops_scripts_and_keeps_lines():
    t = S.page_text("<html><script>var secret=1</script><h1>Rules</h1><ul><li>No  clips &amp; no reuploads</li>"
                    "<li>Use #tag</li></ul></html>")
    assert "secret" not in t and "No clips & no reuploads" in t and "Use #tag" in t.splitlines()[-1]


def test_iso_duration():
    assert S.iso_duration("PT1H2M3S") == 3723 and S.iso_duration("P0D") is None and S.iso_duration("PT45S") == 45


# ------------------------------------------------------------------ the watcher on the pretend campaign
def test_demo_campaign_baseline_then_new_video(con, world, fetcher):
    c = M.add_demo(con)
    r = _tick(con, fetcher)
    assert all(p["error"] is None for p in r["polled"])
    runs = T.runs(con)
    assert len(runs) == 1 and runs[0]["status"] == "queued"          # backfill 1 for the whole campaign
    assert runs[0]["title"].endswith("ep2-raw.mp4")
    assert {s["kind"]: s["status"] for s in T.sources_of(con)} == {"youtube": "ok", "gdoc": "ok", "drive": "ok"}
    # nothing new: nothing queued
    _tick(con, fetcher)
    assert len(T.runs(con)) == 1
    M.world().advance()                                              # new episode on YouTube + new Drive file
    _tick(con, fetcher)
    new = [x for x in T.runs(con) if not x["title"].endswith("ep2-raw.mp4")]
    assert sorted(x["title"] for x in new) == ["Demo Podcast #3 — new episode", "ep3-raw.mp4"]
    assert all(x["status"] == "queued" for x in new)
    yt = next(x for x in new if x["item_key"].startswith("yt:"))
    assert yt["found_after_s"] is not None and yt["found_after_s"] < 120
    assert T.campaign(con, c["id"])["rules_pending"] == 0
    assert any("new video" in e["text"] for e in T.events(con))


def test_rule_change_holds_runs_until_looked_at(con, world, fetcher):
    c = M.add_demo(con)
    _tick(con, fetcher)
    w = M.world()
    w.advance()
    w.advance()                                                      # 2nd drop edits the rules doc
    _tick(con, fetcher)
    c = T.campaign(con, c["id"])
    assert c["rules_pending"] == 1
    held = [x for x in T.runs(con) if x["status"] == "waiting_rules"]
    assert len(held) == 3            # 2 YouTube episodes + 1 Drive file found in the same tick as the change
    ch = T.rule_changes(con, c["id"])
    assert len(ch) == 1 and "-No clips over 60 seconds." in ch[0]["diff"] and "+No clips over 45" in ch[0]["diff"]
    assert W.ack_rules(con, c["id"]) == 3
    assert T.campaign(con, c["id"])["rules_pending"] == 0
    assert all(x["status"] == "queued" for x in T.runs(con) if x["id"] in {h["id"] for h in held})


def test_rule_change_without_hold(con, world, fetcher):
    c = M.add_demo(con)
    T.update_campaign(con, c["id"], {"hold_on_rules": False})
    _tick(con, fetcher)
    w = M.world()
    w.advance()
    w.advance()
    _tick(con, fetcher)
    assert T.campaign(con, c["id"])["rules_pending"] == 0
    assert not [x for x in T.runs(con) if x["status"] == "waiting_rules"]
    assert T.rule_changes(con, c["id"])


def test_ask_mode_and_actions(con, world, fetcher):
    c = M.add_demo(con)
    T.update_campaign(con, c["id"], {"mode": "ask", "backfill": 0})
    _tick(con, fetcher)
    assert T.runs(con) == []
    M.world().advance()
    _tick(con, fetcher)
    rs = T.runs(con)
    assert {x["status"] for x in rs} == {"needs_ok"}
    assert W.act(con, rs[0]["id"], "approve")["status"] == "queued"
    assert W.act(con, rs[1]["id"], "skip")["status"] == "skipped"
    assert W.act(con, rs[1]["id"], "retry")["status"] == "queued"
    with pytest.raises(ValueError):
        W.act(con, rs[0]["id"], "approve")


def test_filters_skip_with_reason(con, world, fetcher):
    c = M.add_demo(con)
    T.update_campaign(con, c["id"], {"exclude": "#3", "backfill": 0})
    _tick(con, fetcher)
    M.world().advance()
    _tick(con, fetcher)
    by = {x["title"]: x for x in T.runs(con)}
    assert by["Demo Podcast #3 — new episode"]["status"] == "skipped"
    assert "matches '#3'" in by["Demo Podcast #3 — new episode"]["reason"]
    assert by["ep3-raw.mp4"]["status"] == "queued"
    T.update_campaign(con, c["id"], {"exclude": "", "max_minutes": 30})
    w = M.world()
    w.advance()
    _tick(con, fetcher)
    r4 = next(x for x in T.runs(con) if x["title"] == "Demo Podcast #4 — new episode")
    assert r4["status"] == "skipped" and "longer than 30" in r4["reason"]


def test_passes_age_and_include():
    now = 1_800_000_000
    c = {"max_age_h": 24, "include": "episode", "exclude": "", "min_minutes": 5}
    assert W._passes(c, S.Item("k", "u", "Episode 1", now - 3600, 600), now) is None
    assert "older than 24" in W._passes(c, S.Item("k", "u", "Episode 1", now - 30 * 3600), now)
    assert "doesn't match" in W._passes(c, S.Item("k", "u", "Trailer", now), now)
    assert "shorter than 5" in W._passes(c, S.Item("k", "u", "Episode", now, 120), now)


def test_live_video_waits_until_it_ends(con, world, fetcher):
    M.add_demo(con)
    _tick(con, fetcher)
    w = M.world()
    w.live_next = True
    w.save()
    w.advance()
    _tick(con, fetcher)
    assert not [x for x in T.runs(con) if "#3" in x["title"]]
    M.world().end_live()
    _tick(con, fetcher)
    assert [x["status"] for x in T.runs(con) if "#3" in x["title"]] == ["queued"]


def test_same_video_from_two_sources_runs_once(con, world, fetcher):
    c = T.add_campaign(con, {"name": "x", "backfill": 0, "demo": 1})
    T.add_source(con, c["id"], "https://www.youtube.com/@clipenginedemo")
    T.add_source(con, c["id"], "https://campaign.example/rules")     # the page links the newest episode too
    _tick(con, fetcher)
    M.world().advance()
    _tick(con, fetcher)
    keys = [x["item_key"] for x in T.runs(con)]
    assert keys.count("yt:demoEp00003") == 1


def test_web_feed_source_and_not_modified(con, world, fetcher):
    c = T.add_campaign(con, {"name": "feed", "backfill": 0})
    s = T.add_source(con, c["id"], "https://campaign.example/drops.xml")
    _tick(con, fetcher)
    assert T.source(con, s["id"])["meta"]["type"] == "feed"
    assert T.source(con, s["id"])["last_modified"]
    _tick(con, fetcher)                      # 304: nothing changes
    assert T.runs(con) == []
    M.world().advance()
    _tick(con, fetcher)
    assert [x["item_key"] for x in T.runs(con)] == ["yt:demoEp00003"]


def test_youtube_etag_304_and_quota(con, world, fetcher):
    c = T.add_campaign(con, {"name": "yt", "backfill": 0, "demo": 1})
    T.add_source(con, c["id"], "https://www.youtube.com/@clipenginedemo")
    _tick(con, fetcher)
    used = T.quota_used(con)
    assert used >= 2                               # handle lookup + playlist (+ details)
    _tick(con, fetcher)
    assert T.quota_used(con) == used + 1           # one cheap call, answered 304
    T.add_quota(con, T.YT_DAILY)
    r = _tick(con, fetcher)
    assert "allowance" in r["polled"][0]["error"]
    assert T.source(con, T.sources_of(con)[0]["id"])["status"] == "error"


def test_google_sources_need_a_key_and_resume_when_it_is_set(con, world, fetcher):
    c = T.add_campaign(con, {"name": "real"})
    s = T.add_source(con, c["id"], f"https://docs.google.com/document/d/{M.DOC}/edit")
    _tick(con, fetcher)
    s = T.source(con, s["id"])
    assert s["status"] == "paused" and "API key" in s["last_error"]
    T.set_google_key("AIzaSyTESTKEY_0123456789abcdef")
    assert stat.S_IMODE(os.stat(T.home() / "google_api_key").st_mode) == 0o600
    W.check_now(con, s["id"])
    _tick(con, fetcher)
    assert T.source(con, s["id"])["status"] == "ok"
    with pytest.raises(ValueError):
        T.set_google_key("not a key")


def test_suggestions_from_rules_doc(con, world, fetcher):
    c = M.add_demo(con)
    _tick(con, fetcher)
    sg = T.suggestions(con, c["id"])
    assert [x["url"] for x in sg] == [f"https://drive.google.com/drive/folders/{M.BONUS}"]
    T.add_source(con, c["id"], sg[0]["url"])
    assert T.suggestions(con, c["id"]) == []


def test_transient_errors_back_off_and_permanent_ones_pause(con):
    calls = {"n": 0}

    def flaky(url, h):
        calls["n"] += 1
        if url.endswith("robots.txt"):
            return Resp(404, {}, b"", url)
        return Resp(502, {}, b"", url)
    f = Fetcher(transport=flaky, sleep=lambda s: None, host_gap=0)
    c = T.add_campaign(con, {"name": "x"})
    s = T.add_source(con, c["id"], "https://agency.example.org/drops")
    now = time.time()
    W.poll_source(con, f, T.source(con, s["id"]), now)
    s1 = T.source(con, s["id"])
    assert s1["status"] == "error" and s1["fails"] == 1 and s1["next_check"] >= now + 2 * s1["interval_s"] - 1
    W.poll_source(con, f, s1, now)
    assert T.source(con, s["id"])["next_check"] >= now + 4 * s1["interval_s"] - 1
    f2 = Fetcher(transport=lambda u, h: Resp(403 if not u.endswith("robots.txt") else 404, {}, b"", u),
                 sleep=lambda s: None, host_gap=0)
    W.poll_source(con, f2, T.source(con, s["id"]), now)
    assert T.source(con, s["id"])["status"] == "paused"
    assert not W.due_sources(con, now + 10 ** 7)


def test_interval_floor_and_duplicate_source(con):
    c = T.add_campaign(con, {"name": "x"})
    s = T.add_source(con, c["id"], "https://agency.example.org/drops", interval_min=1)
    assert s["interval_s"] == S.INTERVALS["web"][1]
    with pytest.raises(ValueError, match="already watches"):
        T.add_source(con, c["id"], "https://agency.example.org/drops")


def test_bad_campaign_settings(con, tmp_path):
    with pytest.raises(ValueError, match="valid pattern"):
        T.add_campaign(con, {"name": "x", "include": "(("})
    with pytest.raises(ValueError, match="no brief"):
        T.add_campaign(con, {"name": "x", "brief": "missing.yaml"}, tmp_path)


def test_clip_once(con):
    c = T.add_campaign(con, {"name": "x"})
    r = W.clip_once(con, c["id"], "https://youtu.be/dQw4w9WgXcQ")
    assert r["status"] == "queued" and r["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    with pytest.raises(ValueError):
        W.clip_once(con, c["id"], "https://example.org/about")


# ------------------------------------------------------------------ the runner
def _launcher(tmp_path, code=0, out_dir=None):
    p = tmp_path / "fake-clipengine"
    log = tmp_path / "argv.json"
    p.write_text(f"#!{sys.executable}\nimport json, sys\njson.dump(sys.argv[1:], open({str(log)!r}, 'w'))\n"
                 f"print('working...')\n"
                 + (f"print('review page: {out_dir}/review.html')\n" if out_dir else "")
                 + f"sys.exit({code})\n")
    p.chmod(0o755)
    return p, log


def test_runner_runs_one_at_a_time_and_records_the_result(con, tmp_path):
    brief = tmp_path / "b.yaml"
    brief.write_text("name: b\n")
    c = T.add_campaign(con, {"name": "x", "brief": str(brief), "n": 4, "flags": ["--punch-ins", "--rm-rf"],
                             "caption": "pill"})
    W.clip_once(con, c["id"], "https://youtu.be/dQw4w9WgXcQ")
    W.clip_once(con, c["id"], "https://youtu.be/aaaaaaaaaaa")
    launcher, argv = _launcher(tmp_path, 0, tmp_path / "out" / "run1")
    R = W.Runner()
    assert R.start_next(con, launcher, tmp_path, other_busy=lambda: True) is None   # a manual run is going
    rid = R.start_next(con, launcher, tmp_path, wait=True)
    r = T.run(con, rid)
    assert r["status"] == "done" and r["run_dir"] == str(tmp_path / "out" / "run1") and "working" in r["log_tail"]
    assert json.loads(argv.read_text()) == ["run", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "--no-chat",
                                            "--brief", str(brief), "-n", "4", "--punch-ins", "--caption-preset", "pill"]
    assert [x["status"] for x in T.runs(con)].count("queued") == 1


def test_runner_failure_and_drive_download(con, tmp_path):
    c = T.add_campaign(con, {"name": "x"})
    W.clip_once(con, c["id"], "https://drive.google.com/file/d/1FileFileFile/view")
    launcher, argv = _launcher(tmp_path, 3)
    got = []
    rid = W.Runner().start_next(con, launcher, tmp_path, downloader=lambda con, fid: got.append(fid) or "/tmp/x.mp4",
                                wait=True)
    assert got == ["1FileFileFile"] and json.loads(argv.read_text())[1] == "/tmp/x.mp4"
    r = T.run(con, rid)
    assert r["status"] == "failed" and r["exit_code"] == 3


def test_runner_drive_download_error(con, tmp_path):
    c = T.add_campaign(con, {"name": "x"})
    W.clip_once(con, c["id"], "https://drive.google.com/file/d/1FileFileFile/view")

    def boom(con, fid):
        raise RuntimeError("needs the Google API key")
    rid = W.Runner().start_next(con, tmp_path / "nope", tmp_path, downloader=boom)
    assert T.run(con, rid)["status"] == "failed" and "Google API key" in T.run(con, rid)["reason"]


def test_demo_runs_never_execute(con, world, fetcher, tmp_path):
    M.add_demo(con)
    _tick(con, fetcher)
    rid = W.Runner().start_next(con, tmp_path / "does-not-exist", tmp_path)
    r = T.run(con, rid)
    assert r["status"] == "dry_run" and r["cmd"][1] == "run"
    M.world().advance()
    _due_all(con)
    W.tick(con, fetcher, launcher=tmp_path / "does-not-exist", repo=tmp_path)   # every demo run, in one tick
    assert {x["status"] for x in T.runs(con)} == {"dry_run"}


# ------------------------------------------------------------------ routes, page and CLI
def test_api_post_flow(con, world, tmp_path):
    briefs = tmp_path / "briefs"
    briefs.mkdir()
    (briefs / "camp.yaml").write_text("name: camp\n")
    st, d = A.post(con, "/api/sniper/campaign/add", {"name": "Pod", "brief": "camp.yaml", "mode": "ask",
                                                      "sources": ["https://agency.example.org/drops", ""]},
                   briefs, background=False)
    assert st == 200
    cid = d["campaign"]
    assert T.campaign(con, cid)["brief"] == str(briefs / "camp.yaml")
    st, d = A.post(con, "/api/sniper/source/add", {"campaign": cid, "url": "https://whop.com/x"}, briefs, background=False)
    assert st == 400 and "Whop" in d["error"]
    st, d = A.post(con, "/api/sniper/campaign/add", {"name": "Bad", "sources": ["https://whop.com/x"]}, briefs,
                   background=False)
    assert st == 400 and [c["name"] for c in T.campaigns(con)] == ["Pod"]     # nothing half-saved
    st, d = A.post(con, "/api/sniper/demo/add", {}, briefs, background=False)
    assert st == 200
    st, d = A.post(con, "/api/sniper/demo/drop", {}, briefs, background=False)
    assert st == 200 and d["dropped"]
    st, d = A.post(con, "/api/sniper/key", {"key": "AIzaSyTESTKEY_0123456789abcdef"}, briefs, background=False)
    assert d["key_set"]
    st, s = A.get(con, "/api/sniper/state", tmp_path, lambda n: None, briefs)
    assert st == 200 and s["key_set"] and s["briefs"] == ["camp.yaml"] and len(s["campaigns"]) == 2
    assert "AIzaSyTESTKEY" not in json.dumps(s)
    assert A.post(con, "/api/sniper/nope", {}, briefs)[0] == 404


@pytest.fixture
def server(tmp_path):
    import threading
    from clipengine.webui import make_server
    (tmp_path / "briefs").mkdir()
    srv = make_server(0, briefs=tmp_path / "briefs", out=tmp_path / "out")
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _req(port, method, path, body=None, headers=None):
    c = HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    return r.status, r.read()


def test_routes_in_the_local_app(server):
    st, page = _req(server, "GET", "/sniper")
    assert st == 200 and b"Campaign sniper" in page
    assert _req(server, "GET", "/sniper.js")[0] == 200 and _req(server, "GET", "/sniper.css")[0] == 200
    assert _req(server, "GET", "/api/sniper/state", headers={"Host": "evil.example:80"})[0] == 403
    assert _req(server, "POST", "/api/sniper/demo/add", {})[0] == 403                  # no header
    assert _req(server, "POST", "/api/sniper/demo/add", {}, {"X-ClipEngine-Sniper": "1",
                                                            "Origin": "https://evil.example"})[0] == 403
    st, d = _req(server, "POST", "/api/sniper/demo/add", {}, {"X-ClipEngine-Sniper": "1"})
    assert st == 200 and json.loads(d)["ok"]
    st, d = _req(server, "GET", "/api/sniper/state")
    assert st == 200 and json.loads(d)["campaigns"][0]["demo"] == 1
    st, idx = _req(server, "GET", "/")
    assert b'href="/sniper"' in idx


def test_cli(capsys, world):
    from clipengine.cli import main
    assert main(["sniper", "demo"]) == 0
    assert main(["sniper", "list"]) == 0
    out = capsys.readouterr().out
    assert "Demo Podcast" in out and "YouTube" in out
    assert main(["sniper", "key"]) == 0 and "not set" in capsys.readouterr().out
