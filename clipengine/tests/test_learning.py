"""Learning loop: ledger, stat pullers (no network), bandit, variants, scout, UI endpoints."""
import json
import threading
from http.client import HTTPConnection

import pytest

from clipengine import bandit as B, ledger as L, scout as S, stats_pull as P, variants as V


@pytest.fixture
def con(tmp_path):
    return L.connect(tmp_path / "l.db")


def _clip(con, **kw):
    base = dict(path="/r/clips/clip_01_A.mp4", source="src", campaign="c", moment_id="m1", duration=40,
                hook_style="question", start_mode="picked", length_mode="full", caption_style="default",
                context_card="none", variant_id="A")
    base.update(kw)
    return L.add_clip(con, **base)


# ---------- ledger ----------

def test_ledger_post_stat_latest(con):
    cid = _clip(con)
    assert L.latest(con) == []                      # not posted yet
    L.log_post(con, "clip_01_A.mp4", "https://youtube.com/shorts/abcdefghijk")
    L.add_result(con, cid, views="1,200", watch_pct="41%", payout="$0.70", pulled_at="2026-11-25T10:00:00-06:00")
    L.add_result(con, cid, views=3000, pulled_at="2026-11-26T10:00:00-06:00")
    rows = L.latest(con)
    assert len(rows) == 1 and rows[0]["views"] == 3000 and rows[0]["platform"] == "youtube"
    s = L.summary(con)
    assert s["posted"] == 1 and s["with_stats"] == 1 and s["median_views"] == 3000
    assert L.length_bucket(28) == "short" and L.length_bucket(45) == "mid" and L.length_bucket(70) == "long"


def test_ledger_csv_import(con):
    _clip(con)
    _clip(con, path="/r/clips/clip_01_B.mp4", variant_id="B")
    res = L.import_csv(con, "clip,url,views,watch_pct,payout\n"
                            "clip_01_A.mp4,https://www.instagram.com/reel/XYZ123/,5000,38,2.85\n"
                            "clip_01_B.mp4,https://www.tiktok.com/@me/video/1,900,22,\n"
                            "nope.mp4,,1,,\n")
    assert res["imported"] == 2 and res["unmatched"] == ["nope.mp4"]
    by = {r["variant_id"]: r for r in L.latest(con)}
    assert by["A"]["platform"] == "instagram" and by["A"]["payout"] == 2.85 and by["B"]["platform"] == "tiktok"


def test_log_post_unknown_clip(con):
    with pytest.raises(KeyError):
        L.log_post(con, "missing.mp4", "https://x.com/a")


# ---------- stat pullers ----------

def test_pullers_skip_without_keys(con, monkeypatch, tmp_path):
    for k in ("YOUTUBE_API_KEY", "IG_USER_ID", "IG_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLIPENGINE_LEARNING_ENV", str(tmp_path / "none.env"))
    cid = _clip(con)
    L.log_post(con, cid, "https://youtu.be/abcdefghijk")
    rep = P.pull_all(con, get=lambda *a: pytest.fail("no network without keys"))
    assert "skipped" in rep["youtube"] and "skipped" in rep["instagram"]


def test_youtube_puller_official_shape(con, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    cid = _clip(con)
    L.log_post(con, cid, "https://www.youtube.com/shorts/abcdefghijk")
    seen = {}

    def get(url, params):
        seen.update(url=url, **params)
        return {"items": [{"id": "abcdefghijk", "statistics": {"viewCount": "4321", "likeCount": "99", "commentCount": "3"}}]}
    rep = P.pull_all(con, get=get)
    assert rep["youtube"] == {"results": 1}
    assert seen["url"] == P.YT_URL and seen["part"] == "statistics" and seen["id"] == "abcdefghijk"
    assert L.latest(con)[0]["views"] == 4321


def test_instagram_puller_official_shape(con, monkeypatch):
    monkeypatch.setenv("IG_USER_ID", "17841400000000000")
    monkeypatch.setenv("IG_ACCESS_TOKEN", "tok")
    cid = _clip(con)
    L.log_post(con, cid, "https://www.instagram.com/reel/ABC_def1/")

    def get(url, params):
        if url.endswith("/media"):
            return {"data": [{"id": "999", "shortcode": "ABC_def1", "like_count": 5}]}
        assert url.endswith("/999/insights") and "views" in params["metric"]
        return {"data": [{"name": "views", "values": [{"value": 777}]}, {"name": "shares", "values": [{"value": 4}]}]}
    assert P.pull_all(con, get=get)["instagram"] == {"results": 1}
    r = L.latest(con)[0]
    assert r["views"] == 777 and r["shares"] == 4 and r["likes"] == 5


def test_puller_errors_do_not_raise(con, monkeypatch):
    monkeypatch.setenv("YOUTUBE_API_KEY", "k")
    cid = _clip(con)
    L.log_post(con, cid, "https://youtu.be/abcdefghijk")

    def boom(*a):
        raise RuntimeError("quota")
    assert "error" in P.pull_all(con, get=boom)["youtube"]


def test_url_ids():
    assert P.youtube_id("https://youtu.be/abcdefghijk?t=3") == "abcdefghijk"
    assert P.youtube_id("https://www.youtube.com/watch?v=abcdefghijk&x=1") == "abcdefghijk"
    assert P.instagram_shortcode("https://www.instagram.com/someone/reel/Cx_9a/") == "Cx_9a"


# ---------- bandit ----------

def test_paired_reward_credits_only_the_tested_dimension():
    rows = [dict(id="a", moment_id="m", campaign="c", views=900, hook_style="question", caption_style="default",
                 start_mode="picked", length_mode="full", context_card="none"),
            dict(id="b", moment_id="m", campaign="c", views=300, hook_style="question", caption_style="pill",
                 start_mode="picked", length_mode="full", context_card="none")]
    rw = dict((r["id"], ys) for r, ys in B.rewards(rows))
    assert rw["a"]["caption_style"] == 1 and rw["b"]["caption_style"] == 0


def test_suggest_without_data_and_b_differs(con):
    a, b = B.suggest(con, seed=5)
    assert a["variant_id"] == "A" and b["variant_id"] == "B"
    assert b["tests"] in B.ARMS and a[b["tests"]] != b[b["tests"]]
    for dim, arms in B.ARMS.items():
        assert a[dim] in arms


def test_bandit_shifts_toward_winner(tmp_path):
    from clipengine.learn_cli import demo
    out = demo(str(tmp_path / "d.db"), rounds=10, per_round=6, seed=11, quiet=True)
    h = out["history"]
    early = sum(r["pct_trim"] for r in h[:2]) / 2
    late = sum(r["pct_trim"] for r in h[-3:]) / 3
    assert late > early and late >= 70
    dims = out["beliefs"]["dims"]
    assert dims["length_mode"][0]["arm"] == "trim"
    assert dims["context_card"][0]["arm"] == "series"
    assert dims["hook_style"][0]["arm"] == "question"


# ---------- variants ----------

def _sents():
    return [{"start": 0.0, "end": 9.0}, {"start": 9.5, "end": 20.0}, {"start": 20.5, "end": 33.0},
            {"start": 33.5, "end": 44.0}]


def test_variant_window_modes():
    c = {"start": 0.0, "end": 44.35, "s0": 0, "s1": 3}
    assert V.window(c, _sents(), {"start_mode": "picked", "length_mode": "full"}, 15)[2:] == ("picked", "full")
    st, en, sm, lm = V.window(c, _sents(), {"start_mode": "late", "length_mode": "trim"}, 15)
    assert sm == "late" and abs(st - 9.38) < 0.01 and lm == "trim" and en - st <= 30
    # never shorter than the brief minimum
    assert V.window({"start": 0.0, "end": 20.35, "s0": 0, "s1": 1}, _sents(), {"start_mode": "late"}, 15)[2] == "picked"


def test_hook_style_and_pick():
    assert V.hook_style("Why is Elon wrong about AI?") == "question"
    assert V.hook_style("Stop building startups like this") == "contrarian"
    assert V.hook_style("Amjad Masad turned $3M into $3B") == "name+number"
    assert V.hook_style("He finally explains the plan") == "statement"
    opts = [{"text": "Amjad sold 3 companies"}, {"text": "Why did Amjad sell?"}]
    assert V.pick_hook(opts, "x", "question") == ("Why did Amjad sell?", "question")
    assert V.pick_hook(opts, "x", "contrarian") == ("Amjad sold 3 companies", "name+number")


def test_caption_presets_map():
    import sys
    from clipengine.util import REPO
    sys.path.insert(0, str(REPO))
    assert V.caption_overrides("default") == {}
    h = V.caption_overrides("hormozi")
    assert h["reveal"] is True and h["font_name"] == "Montserrat ExtraBold"


def test_context_card_renders(tmp_path):
    from clipengine.util import ffprobe
    p = V.context_card("Kai Cenat · daily breakdown", "Part 1 · source: kaicenat", tmp_path / "card.mp4", 1.0)
    info = ffprobe(p)
    assert info["width"] == 1080 and info["height"] == 1920 and 0.9 < info["duration"] < 1.2


# ---------- scout ----------

def _cr_html(cards):
    flight = json.dumps({"state": {"data": cards}}, separators=(",", ":"))
    return "<html><script>self.__next_f.push([1," + json.dumps(flight) + "])</script></html>"


CARD = {"campaign": {"id": "11111111-1111-1111-1111-111111111111", "title": "$$5K Podcast Clipping", "brand": "Pod",
                     "ratePer1kLabel": "$$2", "availableBudgetRaw": 4000, "budgetSpentRaw": 1000, "budgetTotalRaw": 5000,
                     "creatorCountRaw": 20, "platforms": ["tiktok", "youtube"], "maxPayoutCents": 50000,
                     "requiresApplication": False, "type": "cpm", "launchedAtMs": 1790000000000, "description": "clip it"},
        "metrics": {"creatorCount": 20}}


def test_parse_cr_html():
    camps = S.parse_cr_html(_cr_html([CARD, CARD]))
    assert len(camps) == 1
    c = camps[0]
    assert c.name == "$5K Podcast Clipping" and c.cpm == 2.0 and c.max_payout == 500 and c.budget_left == 4000
    assert c.platforms == ["tiktok", "youtube"]


def test_expected_value_model():
    good = S.Campaign("good", platforms=["youtube"], cpm=2.0, budget_left=10000, creators=10)
    capped = S.Campaign("capped", platforms=["youtube"], cpm=2.0, max_payout=1.0)
    app = S.Campaign("app", platforms=["youtube"], cpm=2.0, requires_application=True)
    thin = S.Campaign("thin", platforms=["youtube"], cpm=2.0, budget_left=20, creators=19)
    wrong = S.Campaign("tiktok-only", platforms=["tiktok"], cpm=9.0)
    e = S.expected(good, "youtube")
    assert e["pay_if_approved"] == round(0.46 * 2 * 5592 / 1000, 2) and e["ev"] == pytest.approx(0.27 * 0.46 * 2 * 5.592, abs=1e-3)
    assert S.expected(capped)["pay_if_approved"] == 1.0
    assert S.expected(app)["ev"] < e["ev"]
    assert S.expected(thin)["budget_factor"] < 1
    assert S.expected(wrong, "youtube")["ev"] == 0
    ranked = [r["name"] for r in S.rank([wrong, thin, capped, app, good], "youtube")]
    assert ranked[0] == "good" and ranked[-1] == "tiktok-only"


def test_scout_csv_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "CACHE", tmp_path)
    camps = S.from_csv("name,platforms,cpm,budget_left,max_payout,creators,requires_application\n"
                       "A,tiktok|youtube,$1.50,\"2,000\",100,12,no\nB,instagram,3,1k,,,yes\n")
    assert camps[1].budget_left == 1000 and camps[1].requires_application and camps[0].platforms == ["tiktok", "youtube"]
    S.save(camps)
    assert [c.name for c in S.load()] == ["A", "B"]


def test_fetch_respects_robots_and_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "CACHE", tmp_path)
    calls = []

    def get_text(url):
        calls.append(url)
        if url.endswith("robots.txt"):
            return "User-Agent: *\nAllow: /\nDisallow: /api/\n"
        return _cr_html([CARD])
    camps, how = S.fetch_cr(get_text=get_text)
    assert len(camps) == 1 and how == "fetched now" and calls[-1] == S.CR_URL
    n = len(calls)
    camps, how = S.fetch_cr(get_text=get_text)
    assert how.startswith("cached") and len(calls) == n           # at most one fetch per hour
    (tmp_path / "cr-discover.html").unlink()
    with pytest.raises(PermissionError):
        S.fetch_cr(get_text=lambda u: "User-Agent: *\nDisallow: /\n" if u.endswith("robots.txt") else "")


# ---------- UI ----------

@pytest.fixture
def ui(tmp_path, monkeypatch):
    from clipengine.webui import STATIC, make_server
    monkeypatch.setattr(S, "CACHE", tmp_path / "scout")
    db = tmp_path / "l.db"
    c = L.connect(db)
    _clip(c)
    c.close()
    srv = make_server(port=0, repo=tmp_path, briefs=tmp_path, out=tmp_path, launcher=tmp_path / "x",
                      static=STATIC, ledger_db=db)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _req(port, path, body=None):
    h = HTTPConnection("127.0.0.1", port, timeout=5)
    if body is None:
        h.request("GET", path)
    else:
        h.request("POST", path, body=json.dumps(body), headers={"Content-Type": "application/json"})
    r = h.getresponse()
    return r.status, json.loads(r.read() or b"{}")


def test_ui_learning_flow(ui):
    st, d = _req(ui, "/api/ledger/post", {"clip": "clip_01_A.mp4", "url": "https://youtu.be/abcdefghijk"})
    assert st == 200
    assert _req(ui, "/api/ledger/stat", {"clip": "clip_01_A.mp4", "views": "1500", "watch_pct": "33"})[0] == 200
    st, d = _req(ui, "/api/learning")
    assert st == 200 and d["summary"]["with_stats"] == 1 and len(d["next"]) == 2 and "hook_style" in d["beliefs"]["dims"]
    assert _req(ui, "/api/ledger/post", {"clip": "clip_01_A.mp4", "url": "javascript:alert(1)"})[0] == 400
    assert _req(ui, "/api/ledger/post", {"clip": "nope", "url": "https://x.com/a"})[0] == 400
    assert _req(ui, "/api/scout/import", {"csv": "name,platforms,cpm\nZ,youtube,2\n"})[1]["imported"] == 1
    st, d = _req(ui, "/api/scout?platform=youtube")
    assert d["campaigns"][0]["name"] == "Z" and d["campaigns"][0]["ev"] > 0


def test_index_has_learning_tab():
    from clipengine.webui import STATIC
    html = (STATIC / "index.html").read_text()
    assert 'id="tabLearn"' in html and "/api/learning" in html
