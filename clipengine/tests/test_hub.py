"""Posting hub: storage, sign-in exchanges, every platform's publish flow against the mock APIs, pacing,
originality rules, retries, dry run, and the /hub routes in the local app. Nothing here touches a real service."""
import json
import shutil
import subprocess
import threading
import time
import urllib.parse
from http.client import HTTPConnection
from pathlib import Path

import pytest

from clipengine.hub import mock as M, platforms as P, queue as Q, store
from clipengine.hub.transport import MockTransport, Transport

HAS_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")


@pytest.fixture(autouse=True)
def hubdir(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_HUB_DIR", str(tmp_path / "hub"))
    monkeypatch.setenv("CLIPENGINE_HUB_WORKER", "0")
    monkeypatch.delenv("CLIPENGINE_HUB_API_BASE", raising=False)
    monkeypatch.setattr(M, "_shared", None)
    yield tmp_path / "hub"


def _video(path: Path, seconds: float = 4, w: int = 360, h: int = 640, color: str = "blue") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:r=30:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=f=440:d={seconds}", "-shortest", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    return path


@pytest.fixture
def run_dir(tmp_path):
    if not HAS_FFMPEG:
        pytest.skip("needs ffmpeg")
    out = tmp_path / "out"
    run = out / "run-1"
    clips = run / "clips"
    a = _video(clips / "clip_01.mp4", color="blue")
    b = _video(clips / "clip_01_v2.mp4", color="red")
    c = _video(clips / "clip_02.mp4", color="green")
    wide = _video(clips / "clip_03.mp4", w=640, h=360, color="white")
    (run / "scores.json").write_text(json.dumps({
        "title": "Episode", "campaign": "Demo campaign",
        "brief": {"campaign": {"name": "Demo campaign", "hashtags": ["sponsor", "ad"]}},
        "clips": [
            {"rank": 1, "path": str(a), "title": "Big moment", "caption": "He said what?",
             "compliance": {"status": "PASS"}, "version": 2,
             "versions": [{"v": 1, "path": str(a), "message": "original"}, {"v": 2, "path": str(b), "message": "edit"}]},
            {"rank": 2, "path": str(c), "title": "Second", "caption": "Part two", "compliance": {"status": "PASS"}},
            {"rank": 3, "path": str(wide), "title": "Wide", "compliance": {"status": "PASS"}},
        ]}))
    return run


def _acct(platform, rid, brand="main", demo=True, **settings):
    store.set_global_dry_run(False)
    a = store.upsert_account(platform, rid, f"{platform} {rid}", {"access_token": f"tok-{platform}", "expires_at": None},
                             brand=brand, demo=demo)
    s = {"dry_run": False, **settings}
    if platform == "youtube" and "made_for_kids" not in settings:
        s["made_for_kids"] = False
    return store.update_settings(a["id"], s)


# ------------------------------------------------------------------ store
def test_secrets_are_encrypted_and_never_public(hubdir):
    store.set_app("meta", "123", "super-secret-value")
    a = store.upsert_account("facebook", "1001", "Page", {"access_token": "EAA-very-secret"})
    raw = (hubdir / "secrets.json").read_bytes()
    assert b"super-secret-value" not in raw and b"EAA-very-secret" not in raw
    assert (hubdir / "secrets.json").stat().st_mode & 0o077 == 0
    assert store.get_app("meta")["client_secret"] == "super-secret-value"
    pub = json.dumps(store.public_account(store.get_account(a["id"])))
    assert "EAA-very-secret" not in pub and "connected" in pub


def test_pace_is_capped_below_platform_limits():
    a = _acct("tiktok", "x")
    with pytest.raises(ValueError, match="capped at 6"):
        store.update_settings(a["id"], {"per_day": 15})
    assert store.update_settings(a["id"], {"per_day": 5})["settings"]["per_day"] == 5
    assert all(v["ceiling"] < v["official"] for v in store.LIMITS.values())
    with pytest.raises(ValueError):
        store.update_settings(a["id"], {"tiktok_mode": "phone-farm"})


def test_reconnect_keeps_settings():
    a = _acct("youtube", "UC1", per_day=2)
    b = store.upsert_account("youtube", "UC1", "renamed", {"access_token": "new"})
    assert b["id"] == a["id"] and b["settings"]["per_day"] == 2 and len(store.accounts()) == 1


# ------------------------------------------------------------------ sign-in
def test_pkce_and_authorize_urls():
    v, c = P.pkce_pair(hex_challenge=True)
    import hashlib
    assert c == hashlib.sha256(v.encode()).hexdigest() and 43 <= len(v) <= 128
    v, c = P.pkce_pair()
    assert "=" not in c and len(c) == 43
    url, ver = P.authorize_url("tiktok", "ck", "http://localhost:8765/hub/callback/tiktok/", "st")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert q["code_challenge_method"] == "S256" and "video.publish" in q["scope"] and ver
    url, ver = P.authorize_url("google", "cid", "http://localhost:8765/hub/callback/google/", "st")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert q["access_type"] == "offline" and "youtube.upload" in q["scope"]
    url, ver = P.authorize_url("meta", "1", "http://localhost:8765/hub/callback/meta/", "st")
    assert "instagram_content_publish" in url and ver is None


def test_exchange_lists_accounts_for_each_app():
    t = MockTransport(M.Mock())
    creds = {"client_id": "id", "client_secret": "secret"}
    meta = P.exchange("meta", creds, "c", "http://localhost/cb", None, t)
    assert {x["platform"] for x in meta} == {"facebook", "instagram"}
    ig = next(x for x in meta if x["platform"] == "instagram")
    assert ig["extra"]["page_id"] == "1001" and ig["token"]["expires_at"] is None
    tt = P.exchange("tiktok", creds, "c", "http://localhost/cb", "verifier", t)[0]
    assert tt["token"]["refresh_token"] and tt["extra"]["username"] == "democlips"
    yt = P.exchange("google", creds, "c", "http://localhost/cb", "verifier", t)[0]
    assert yt["remote_id"].startswith("UC") and yt["token"]["refresh_token"]
    # secrets never land in the call log
    assert "secret" not in json.dumps(t.calls).replace("client_secret=%2A%2A%2A", "")


def test_expired_tokens_refresh_or_ask_to_reconnect():
    t = MockTransport(M.Mock())
    creds = {"client_id": "id", "client_secret": "s"}
    new = P.refresh("youtube", creds, {"access_token": "a", "refresh_token": "r", "expires_at": time.time() - 5}, t)
    assert new["access_token"].startswith("ya29") and new["refresh_token"] == "r"
    assert P.refresh("youtube", creds, {"access_token": "a", "expires_at": time.time() + 3600}, t) is None
    with pytest.raises(P.PostError) as e:
        P.refresh("instagram", creds, {"access_token": "a", "expires_at": time.time() - 5}, t)
    assert e.value.reconnect


# ------------------------------------------------------------------ publishing flows
@pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("platform,rid,opts", [
    ("instagram", "17841400000000001", {"share_to_feed": True}),
    ("facebook", "1001", {"title": "Hi"}),
    ("tiktok", "mock-open-id", {"tiktok_mode": "draft"}),
    ("tiktok", "mock-open-id", {"tiktok_mode": "direct", "privacy_level": "SELF_ONLY", "allow_comment": True}),
    ("youtube", "UC1", {"made_for_kids": False, "title": "A <short>", "youtube_privacy": "unlisted"}),
])
def test_publish_each_platform(tmp_path, platform, rid, opts):
    v = _video(tmp_path / "v.mp4")
    mk = M.Mock()
    t = MockTransport(mk)
    acct = {"remote_id": rid, "extra": {"username": "democlips"}}
    res = P.PUBLISHERS[platform](t, acct, {"access_token": "tok"}, v, "caption #tag", opts, sleep=lambda s: None)
    if opts.get("tiktok_mode") == "draft":
        assert res["state"] == "sent_to_inbox" and not mk.posts
    else:
        assert res["state"] == "posted" and len(mk.posts) == 1
        assert mk.posts[0]["bytes"] == v.stat().st_size
        assert res["url"] and res["url"].startswith("https://")
    if platform == "youtube":
        assert mk.posts[0]["title"] == "A short" and mk.posts[0]["privacy"] == "unlisted"


@pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
def test_tiktok_direct_respects_creator_privacy_options(tmp_path):
    v = _video(tmp_path / "v.mp4")
    t = MockTransport(M.Mock(tiktok_privacy=("SELF_ONLY",)))   # an unaudited app: private only
    with pytest.raises(P.PostError, match="SELF_ONLY"):
        P.publish_tiktok(t, {"remote_id": "x"}, {"access_token": "t"}, v, "c",
                         {"tiktok_mode": "direct", "privacy_level": "PUBLIC_TO_EVERYONE"}, sleep=lambda s: None)


def test_tiktok_chunking_follows_media_transfer_rules():
    MB = 1024 * 1024
    for size in (1000, 5 * MB - 1, 64 * MB, 64 * MB + 1, 200 * MB + 123, 900 * MB):
        chunk, count = P.tiktok_chunks(size)
        assert M.check_chunks(size, chunk, count) is None, size
    assert M.check_chunks(100 * MB, 3 * MB, 33)   # chunks under 5 MB are refused


def test_youtube_needs_made_for_kids_choice(tmp_path):
    v = tmp_path / "v.mp4"
    v.write_bytes(b"x" * 100)
    with pytest.raises(P.PostError) as e:
        P.publish_youtube(MockTransport(M.Mock()), {}, {"access_token": "t"}, v, "c", {"made_for_kids": None})
    assert e.value.code == "needs_choice"


def test_check_video():
    assert P.check_video("facebook", {"duration": 120, "width": 1080, "height": 1920})
    assert P.check_video("youtube", {"duration": 200, "width": 1080, "height": 1920})
    assert P.check_video("instagram", {"duration": 30, "width": 1920, "height": 1080})
    assert not P.check_video("tiktok", {"duration": 30, "width": 1080, "height": 1920, "fps": 30})


# ------------------------------------------------------------------ queue
def test_captions_and_hashtags():
    a = _acct("instagram", "1", hashtags="#clips, podcast #Clips",
              caption_template="{caption}\n\n{hashtags}\n{nope}{caption.__class__}")
    cap, title = Q.build_text(a, {"caption": "Wow", "title": "T", "hashtags": "sponsor"})
    assert cap.startswith("Wow\n\n#sponsor #clips #podcast") and "<class" not in cap and "{nope}" not in cap
    assert title == "T"


def test_auto_schedule_keeps_pace(run_dir):
    a = _acct("instagram", "17841400000000001", per_day=2, gap_h=3)
    con = Q.connect()
    times = []
    for clip in ("clip_01", "clip_02"):
        r = Q.schedule(con, Q.clip_info(run_dir, clip), [a["id"]])
        times += [j["post_at"] for j in r["jobs"]]
    other = _video(run_dir / "clips" / "clip_04.mp4", color="yellow")
    d = json.loads((run_dir / "scores.json").read_text())
    d["clips"].append({"rank": 4, "path": str(other), "title": "Four", "compliance": {"status": "PASS"}})
    (run_dir / "scores.json").write_text(json.dumps(d))
    times += [j["post_at"] for j in Q.schedule(con, Q.clip_info(run_dir, "clip_04"), [a["id"]])["jobs"]]
    times.sort()
    assert len(times) == 3
    assert all(b - x >= 3 * 3600 for x, b in zip(times, times[1:]))
    assert times[2] - times[0] >= 86400 - 1     # a third post can't fit in the same 24 hours at 2 a day
    # an explicit time that breaks the gap is refused with the next free time
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_01", 1), [a["id"]], times[0] + 600)
    assert not r["jobs"] and "within 3 h" in r["skipped"][0]["why"] and "next free time" in r["skipped"][0]["why"]


def test_one_file_one_brand(run_dir):
    ig = _acct("instagram", "1", brand="main")
    yt = _acct("youtube", "UC1", brand="main")
    alt = _acct("tiktok", "t", brand="alt")
    con = Q.connect()
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [ig["id"], yt["id"], alt["id"]])
    assert len(r["jobs"]) == 2                              # same brand may cross-post its own file
    assert "another brand" in r["skipped"][0]["why"]       # a second brand needs its own cut
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [ig["id"]])
    assert "already queued" in r["skipped"][0]["why"]


def test_wrong_shape_and_failed_compliance_are_refused(run_dir):
    a = _acct("instagram", "1")
    con = Q.connect()
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_03"), [a["id"]])
    assert not r["jobs"] and "vertical" in r["skipped"][0]["why"]
    d = json.loads((run_dir / "scores.json").read_text())
    d["clips"][1]["compliance"]["status"] = "FAIL"
    (run_dir / "scores.json").write_text(json.dumps(d))
    with pytest.raises(ValueError, match="compliance"):
        Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]])


def test_tiktok_direct_needs_the_posters_choices(run_dir):
    a = _acct("tiktok", "mock-open-id", tiktok_mode="direct")
    con = Q.connect()
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")
    assert "who can see" in r["skipped"][0]["why"]
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now", {"privacy_level": "SELF_ONLY"})
    assert "Music Usage" in r["skipped"][0]["why"]
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now",
                   {"privacy_level": "SELF_ONLY", "consent": True, "brand_content": True})
    assert "branded content" in r["skipped"][0]["why"]
    r = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now", {"privacy_level": "SELF_ONLY", "consent": True})
    assert r["jobs"]
    done = Q.tick(con, sleep=lambda s: None, poll={"poll_every": 0})
    assert done[0]["status"] == "posted" and M.shared().posts[0]["platform"] == "tiktok"


def test_dry_run_checks_everything_and_posts_nothing(run_dir):
    a = _acct("instagram", "17841400000000001", demo=False)
    store.set_app("meta", "id", "secret")
    store.set_token(a["id"], {"access_token": "REAL-TOKEN-NEVER-USED"})
    store.update_settings(a["id"], {"dry_run": True})
    con = Q.connect()
    j = Q.schedule(con, Q.clip_info(run_dir, "clip_01"), [a["id"]], "now")["jobs"][0]
    assert j["dry_run"] == 1 and j["version"] == 2 and j["file_name"] == "clip_01_v2.mp4"
    calls = []
    real = Transport.request
    Transport.request = lambda *x, **k: calls.append(x) or real(*x, **k)
    try:
        done = Q.tick(con, sleep=lambda s: None)
    finally:
        Transport.request = real
    assert not calls                                   # not a single real HTTP request
    assert done[0]["status"] == "dry_run_ok" and done[0]["url"] is None
    assert any("media_publish" in c["url"] for c in done[0]["log"])
    assert "REAL-TOKEN" not in json.dumps(done[0])


def test_retry_then_success(run_dir):
    a = _acct("facebook", "1001")
    con = Q.connect()
    Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")
    M.shared().fail_next.append((r"/video_reels$", 503, {"error": {"message": "Service unavailable"}}))
    j = Q.tick(con, sleep=lambda s: None)[0]
    assert j["status"] == "queued" and j["attempts"] == 1 and "503" in j["last_error"]
    assert j["post_at"] > time.time() + 200
    j = Q.tick(con, now=j["post_at"] + 1, sleep=lambda s: None)[0]
    assert j["status"] == "posted" and j["remote_id"]


def test_expired_sign_in_fails_with_reconnect(run_dir):
    a = _acct("youtube", "UC1")
    store.set_token(a["id"], {"access_token": "expired"})
    con = Q.connect()
    Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")
    j = Q.tick(con, sleep=lambda s: None)[0]
    assert j["status"] == "failed" and "reconnect" in j["last_error"]


def test_youtube_without_kids_choice_is_blocked_until_set(run_dir):
    a = _acct("youtube", "UC1", made_for_kids=None)
    con = Q.connect()
    j = Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")["jobs"][0]
    assert j["status"] == "blocked"
    with pytest.raises(ValueError, match="made for kids"):
        Q.act(con, j["id"], "retry")
    store.update_settings(a["id"], {"made_for_kids": False})
    assert Q.act(con, j["id"], "retry")["status"] == "queued"
    assert Q.tick(con, sleep=lambda s: None)[0]["status"] == "posted"


def test_changed_file_is_not_posted(run_dir):
    a = _acct("instagram", "1")
    con = Q.connect()
    Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")
    with (run_dir / "clips" / "clip_02.mp4").open("ab") as f:
        f.write(b"\0")
    j = Q.tick(con, sleep=lambda s: None)[0]
    assert j["status"] == "failed" and "changed" in j["last_error"]


def test_import_payout_plan(run_dir):
    a = _acct("instagram", "1", brand="main")
    plan = {"posts": [{"post_at": "2030-01-02T12:00", "account": "main", "platform": "instagram", "clip": "clip_02",
                       "file": str(run_dir / "clips" / "clip_02.mp4"), "caption": "from plan"},
                      {"post_at": "2030-01-02T12:00", "account": "ghost", "platform": "tiktok", "clip": "clip_01",
                       "file": str(run_dir / "clips" / "clip_01.mp4")}]}
    (run_dir / "post_plan.json").write_text(json.dumps(plan))
    r = Q.import_plan(Q.connect(), run_dir / "post_plan.json")
    assert len(r["jobs"]) == 1 and r["jobs"][0]["account_id"] == a["id"] and r["jobs"][0]["caption"].startswith("from plan")
    assert "no connected account" in r["skipped"][0]["why"]


# ------------------------------------------------------------------ the real HTTP path, against the mock server
@pytest.mark.skipif(not HAS_FFMPEG, reason="needs ffmpeg")
def test_real_http_transport_against_mock_server(tmp_path, monkeypatch):
    srv, mk = M.serve(0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setenv("CLIPENGINE_HUB_API_BASE", mk.base)
        v = _video(tmp_path / "v.mp4")
        t = Transport(timeout=10)
        for plat, rid, opts in (("instagram", "17841400000000001", {}), ("facebook", "1001", {}),
                                ("tiktok", "x", {"tiktok_mode": "draft"}), ("youtube", "UC1", {"made_for_kids": False})):
            res = P.PUBLISHERS[plat](t, {"remote_id": rid}, {"access_token": "tok"}, v, "cap", opts, sleep=lambda s: None)
            assert res["state"] in ("posted", "sent_to_inbox"), plat
        assert len(mk.posts) == 3
    finally:
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------ the /hub routes in the local app
@pytest.fixture
def ui(run_dir):
    from clipengine.webui import STATIC, make_server
    out = run_dir.parent
    stub = run_dir.parent.parent / "stub"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    srv = make_server(port=0, repo=run_dir.parent.parent, briefs=run_dir.parent.parent, out=out, launcher=stub,
                      static=STATIC)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


def _req(port, method, path, body=None, headers=None, host=None):
    c = HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    if body is not None:
        h["Content-Type"] = "application/json"
        c.request(method, path, body=json.dumps(body), headers=h)
    else:
        c.request(method, path, headers=h)
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, r.getheader("Location"), raw


H = {"X-ClipEngine-Hub": "1"}


def test_hub_page_and_request_guards(ui):
    st, _, raw = _req(ui, "GET", "/hub")
    assert st == 200 and b"Posting hub" in raw
    assert _req(ui, "GET", "/hub.js")[0] == 200
    assert _req(ui, "POST", "/api/hub/demo", {})[0] == 403                                   # no hub header
    assert _req(ui, "POST", "/api/hub/demo", {}, {**H, "Origin": "https://evil.example"})[0] == 403
    assert _req(ui, "GET", "/api/hub/state", host="evil.example:80")[0] == 403              # DNS rebinding
    assert _req(ui, "POST", "/api/hub/demo", {}, H)[0] == 200


def test_hub_end_to_end_with_demo_accounts(ui, run_dir):
    _req(ui, "POST", "/api/hub/demo", {}, H)
    _req(ui, "POST", "/api/hub/dry_run", {"on": False}, H)
    state = json.loads(_req(ui, "GET", "/api/hub/state")[2])
    ids = [a["id"] for a in state["accounts"] if a["platform"] in ("instagram", "youtube", "facebook")]
    for a in state["accounts"]:
        _req(ui, "POST", "/api/hub/account", {"id": a["id"], "settings": {"dry_run": False}}, H)
    runs = json.loads(_req(ui, "GET", "/api/hub/runs")[2])["runs"]
    assert runs[0]["clips"][0]["current"] == 2
    st, _, raw = _req(ui, "POST", "/api/hub/schedule", {"run": "run-1", "clip": "clip_02", "accounts": ids,
                                                         "when": "now"}, H)
    r = json.loads(raw)
    assert st == 200 and len(r["jobs"]) == 3, r
    Q.tick(Q.connect(), sleep=lambda s: None, poll={"poll_every": 0})
    state = json.loads(_req(ui, "GET", "/api/hub/state")[2])
    assert {j["status"] for j in state["jobs"]} == {"posted"}
    assert all(j["url"] is None and j["note"].startswith("Demo:") for j in state["jobs"])   # no fake links
    assert state["jobs"][0]["preview"].startswith("/runs/run-1/clips/")
    blob = json.dumps(state)
    assert "demo-instagram" not in blob and "tok-" not in blob


def test_oauth_connect_flow_through_mock_sign_in(ui, monkeypatch):
    srv, mk = M.serve(0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setenv("CLIPENGINE_HUB_API_BASE", mk.base)
        assert _req(ui, "POST", "/api/hub/app", {"app": "google", "client_id": "cid", "client_secret": "cs"}, H)[0] == 200
        r = json.loads(_req(ui, "GET", "/api/hub/connect?app=google")[2])
        assert r["url"].startswith(mk.base) and r["redirect_uri"].startswith("http://localhost:")
        # the browser visits the (mock) Google sign-in page, which sends it back to our callback
        u = urllib.parse.urlsplit(r["url"])
        c = HTTPConnection(u.hostname, u.port, timeout=10)
        c.request("GET", u.path + "?" + u.query)
        loc = c.getresponse().getheader("Location")
        c.close()
        cb = urllib.parse.urlsplit(loc)
        st, _, raw = _req(ui, "GET", cb.path + "?" + cb.query, host=f"localhost:{ui}")
        assert st == 200 and b"Connected" in raw and b"Demo Shorts" in raw
        # the same state can't be used twice
        st, _, raw = _req(ui, "GET", cb.path + "?" + cb.query, host=f"localhost:{ui}")
        assert b"Not connected" in raw
        accts = json.loads(_req(ui, "GET", "/api/hub/state")[2])["accounts"]
        assert accts[0]["platform"] == "youtube" and accts[0]["connected"] and accts[0]["settings"]["dry_run"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_real_account_post_goes_over_https_path_and_keeps_link(run_dir, monkeypatch):
    srv, mk = M.serve(0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        monkeypatch.setenv("CLIPENGINE_HUB_API_BASE", mk.base)
        a = _acct("facebook", "1001", demo=False)
        con = Q.connect()
        Q.schedule(con, Q.clip_info(run_dir, "clip_02"), [a["id"]], "now")
        j = Q.tick(con, sleep=lambda s: None)[0]
        assert j["status"] == "posted" and j["url"].startswith("https://www.facebook.com/reel/")
        assert mk.posts and mk.posts[0]["caption"].startswith("Part two")
    finally:
        srv.shutdown()
        srv.server_close()
