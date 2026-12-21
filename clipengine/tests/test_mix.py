"""Smarter mix: learning which clip length, lane and take style earn the most (per account and campaign)."""
import datetime as dt
import json
import random
import sqlite3
import threading
from http.client import HTTPConnection

import pytest

from clipengine import ledger as L, mix as M, mix_sim as MS


@pytest.fixture
def con(tmp_path):
    return L.connect(tmp_path / "l.db")


def _row(i, **kw):
    r = dict(id=f"c{i}", campaign="camp", platform="tiktok", moment_id=f"m{i}", duration=40, lane="deep",
             take_mode="none", account="main", views=1000 * (i + 1), payout=None)
    r.update(kw)
    return r


# ---------------------------------------------------------------- scoring
def test_payout_is_the_yardstick_when_most_clips_have_one():
    rows = [_row(i, payout=p) for i, p in enumerate([0, 0, 0, 3.0, 9.0, 12.0])]
    data = M.rewards(rows)
    assert {r["basis"] for r, _ in data} == {"payout"}
    by = {r["id"]: ys["lane"] for r, ys in data}
    assert by["c0"] == by["c1"] == by["c2"] < by["c3"] < by["c4"] < by["c5"] == 1.0   # $0 clips tie at the bottom


def test_views_stand_in_without_payouts():
    data = M.rewards([_row(i) for i in range(5)])
    assert {r["basis"] for r, _ in data} == {"views"}
    assert [ys["length_bucket"] for _, ys in data] == [0.0, 0.25, 0.5, 0.75, 1.0]


def test_take_version_is_a_clean_comparison_against_its_original():
    rows = [_row(i) for i in range(4)] + [
        _row(9, moment_id="mx", take_mode="none", views=5000, payout=2.0),
        _row(10, moment_id="mx", take_mode="post", views=4000, payout=6.0)]   # fewer views, more money
    data = {r["id"]: ys for r, ys in M.rewards(rows)}
    assert data["c10"]["take_mode"] == 1 and data["c9"]["take_mode"] == 0
    assert 0 < data["c10"]["lane"] < 1   # the dims both share still use the rank


def test_lane_unknown_is_left_out():
    data = M.rewards([_row(i, lane=None) for i in range(4)])
    assert all("lane" not in ys for _, ys in data)


# ---------------------------------------------------------------- pooling
def _world(n_global=40, acct_rows=()):
    rng = random.Random(1)
    rows = []
    for i in range(n_global):   # everywhere: mid clips do better
        b = ["short", "mid", "long"][i % 3]
        rows.append(_row(i, account=f"a{i % 4}", duration={"short": 25, "mid": 40, "long": 60}[b],
                         views=int(5000 * (1.6 if b == "mid" else 1.0) * rng.lognormvariate(0, .3))))
    return rows + list(acct_rows)


def test_one_lucky_clip_does_not_flip_an_account():
    rows = _world(acct_rows=[_row(100, account="new", duration=25, views=90000)])
    post = M.posterior(M.rewards(rows), "length_bucket", M.chain(None, "new"))
    m = {a: p["alpha"] / (p["alpha"] + p["beta"]) for a, p in post.items()}
    assert m["mid"] > m["short"]


def test_an_account_with_enough_results_gets_its_own_answer():
    extra = [_row(200 + i, account="shorty", duration=25 if i % 2 else 45, views=40000 if i % 2 else 3000)
             for i in range(30)]
    data = M.rewards(_world(acct_rows=extra))
    post = M.posterior(data, "length_bucket", M.chain(None, "shorty"))
    m = {a: p["alpha"] / (p["alpha"] + p["beta"]) for a, p in post.items()}
    assert m["short"] > m["mid"]
    assert post["short"]["lift"] > 1.3 and post["mid"]["lift"] < 1.0
    glob = M.posterior(data, "length_bucket", M.chain())
    assert glob["short"]["lift"] < post["short"]["lift"]   # the account's own answer is sharper than everyone's


# ---------------------------------------------------------------- steering a run
def test_mix_stays_out_of_the_way_until_enough_results(monkeypatch):
    p = M.plan_run([_row(i) for i in range(M.MIN_SCORED - 1)], 6)
    assert not p["active"] and "needs results" in p["reason"]
    p = M.plan_run([_row(i) for i in range(M.MIN_SCORED)], 6, seed=1)
    assert p["active"] and len(p["lengths"]) == 6 and p["sprint_max"] is not None
    monkeypatch.setenv("CLIPENGINE_MIX", "0")
    assert not M.plan_run([_row(i) for i in range(20)], 6)["active"]


def test_sprint_quota_follows_what_earns_and_is_capped():
    rows = [_row(i, lane="sprint" if i % 2 else "deep", views=50000 if i % 2 else 2000) for i in range(40)]
    quotas = [M.plan_run(rows, 6, seed=s)["sprint_max"] for s in range(20)]
    assert max(quotas) <= 4 and sum(quotas) / len(quotas) >= 3       # cap: ceil(0.6 * 6)
    rows = [_row(i, lane="sprint" if i % 2 else "deep", views=2000 if i % 2 else 50000) for i in range(40)]
    assert sum(M.plan_run(rows, 6, seed=s)["sprint_max"] for s in range(20)) / 20 <= 1


def test_take_mode_auto():
    assert M.take_mode([_row(i) for i in range(3)])[0] == "pre"            # too little data: the default
    rows = [_row(i, take_mode="post" if i % 2 else "pre", views=30000 if i % 2 else 3000) for i in range(30)]
    picks = [M.take_mode(rows, seed=s)[0] for s in range(40)]
    assert picks.count("post") >= 24 and picks.count("pre") <= 4   # 'over' was never tried: it still gets a look


def test_apply_length_trims_at_a_sentence_end_and_never_below_the_minimum():
    sents = [{"start": i * 10.0, "end": i * 10.0 + 9.5} for i in range(7)]
    c = {"start": 0.0, "end": 65.0, "s0": 0, "s1": 6}
    st, en, used = M.apply_length(c, sents, "short", 15)
    assert st == 0.0 and en <= 30 and en == pytest.approx(29.85) and used == "short"
    st, en, used = M.apply_length(c, sents, "mid", 15)
    assert 30 < en <= 50 and used == "mid"
    assert M.apply_length(c, sents, "long", 15)[:2] == (0.0, 65.0)           # never stretched or cut
    st, en, used = M.apply_length(c, sents, "short", 45)                      # trimming would go under the minimum
    assert (st, en) == (0.0, 65.0)


# ---------------------------------------------------------------- the fake world
def test_simulation_learns_per_account_and_earns_more(tmp_path):
    res = MS.run(str(tmp_path / "m.db"), str(tmp_path / "f.db"), rounds=12, seed=5)
    assert res["total_mix"] > res["total_fixed"] * 1.08
    acc = {p["account"]: p for p in res["report"]["per_account"]}
    assert acc["main"]["length_bucket"]["arm"] == "short"
    assert res["report"]["dims"]["take_mode"]["arms"][0]["arm"] == "post"
    assert res["report"]["dims"]["lane"]["arms"][0]["arm"] == "deep"
    late = res["history"][-3:]
    assert sum(r["main_short_%"] for r in late) / 3 >= 60


def test_report_text_and_json(tmp_path):
    res = MS.run(str(tmp_path / "m.db"), str(tmp_path / "f.db"), rounds=4, seed=2)
    txt = M.format_report(res["report"])
    assert "Clip length" in txt and "By account" in txt and "Next run:" in txt
    json.dumps(res["report"])


# ---------------------------------------------------------------- ledger + where results come from
def test_old_ledgers_get_the_new_columns(tmp_path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE clips (id TEXT PRIMARY KEY, path TEXT, duration REAL, url TEXT, created_at TEXT)")
    c.execute("INSERT INTO clips VALUES ('x', '/a.mp4', 20, 'https://youtu.be/x', '2026-01-01')")
    c.commit()
    c.close()
    con = L.connect(p)
    cols = {r[1] for r in con.execute("PRAGMA table_info(clips)")}
    assert {"lane", "take_mode", "account", "parent_id", "hook_format"} <= cols
    assert L.latest(con)[0]["path"] == "/a.mp4"


def test_versions_and_accounts_are_recorded(con):
    cid = L.add_clip(con, path="/run/clips/clip_01.mp4", moment_id="m1", duration=40, lane="deep", take_mode="none",
                     campaign="camp", hook_style="question")
    tid = L.add_version(con, "/run/clips/clip_01.mp4", "/run/clips/clip_01.v2.mp4", take_mode="post", duration=52)
    t = L.find_clip(con, tid)
    assert t["parent_id"] == cid and t["moment_id"] == "m1" and t["lane"] == "deep" and t["take_mode"] == "post"
    assert t["length_bucket"] == "long" and t["hook_style"] == "question"
    assert L.add_version(con, "/run/clips/clip_01.mp4", "/run/clips/clip_01.v2.mp4", take_mode="pre") == tid  # same file
    assert L.add_version(con, "/nope.mp4", "/x.mp4") is None
    L.log_post(con, "clip_01.v2.mp4", "https://www.tiktok.com/@me/video/1", account="main")
    assert L.find_clip(con, tid)["account"] == "main" and L.find_clip(con, tid)["platform"] == "tiktok"


def test_hub_credits_the_account_and_the_right_file(tmp_path):
    from clipengine.hub import queue as Q
    db = tmp_path / "l.db"
    con = L.connect(db)
    orig = L.add_clip(con, path="/run/clips/clip_01.mp4", moment_id="m1", duration=40)
    cut = L.add_version(con, "/run/clips/clip_01.mp4", "/run/clips/accounts/alt/clip_01.mp4", account="alt")
    con.close()
    Q._ledger({"file": "/run/clips/clip_01.mp4"}, "https://youtube.com/shorts/aaaaaaaaaaa", "youtube", db, "main")
    con = L.connect(db)
    assert L.find_clip(con, orig)["account"] == "main" and L.find_clip(con, orig)["url"]
    assert L.find_clip(con, cut)["url"] is None


def test_csv_import_takes_an_account(con):
    L.add_clip(con, path="/r/clip_02.mp4", duration=25)
    L.import_csv(con, "clip,url,views,payout,account\nclip_02.mp4,https://youtu.be/abcdefghijk,9000,4.5,alt\n")
    r = L.latest(con)[0]
    assert r["account"] == "alt" and r["payout"] == 4.5


# ---------------------------------------------------------------- payout planner
def test_planner_sends_a_clip_where_its_kind_earns(tmp_path):
    from clipengine import payout as P
    con = L.connect(tmp_path / "l.db")
    rng = random.Random(4)
    for i in range(40):
        acct = "tt" if i % 2 else "yt"
        short = i % 4 < 2
        good = (acct == "tt") == short           # tt loves short clips, yt loves long ones
        cid = L.add_clip(con, path=f"/x/{i}.mp4", duration=25 if short else 60, account=acct, campaign="c",
                         platform="tiktok", moment_id=f"m{i}", lane="deep",
                         url=f"https://www.tiktok.com/@a/video/{i}")
        L.add_result(con, cid, views=int((30000 if good else 4000) * rng.uniform(.8, 1.2)))
    data = M.rewards(L.latest(con))
    assert M.fit(data, "tt", "short", "deep") > 1.2 > 1.0 > M.fit(data, "yt", "short", "deep")
    cands = [{"name": "clip_01", "path": "/r/clip_01.mp4", "platforms": [], "cpm": 1.0, "floor": None, "cap": None,
              "window": 30, "moment": "s@1", "lane": "deep", "length_bucket": "short", "originality": 80,
              "reach": 1.0, "p_ok": 1.0, "exports": {}, "campaign": "c", "title": "t", "caption": "c"}]
    plan = P.plan(cands, [P.Account("yt", "tiktok"), P.Account("tt", "tiktok")],
                  dt.datetime(2026, 12, 22, 8, 0, tzinfo=dt.timezone.utc), con=con)
    assert plan["posts"][0]["account"] == "tt" and plan["posts"][0]["fit"] > 1
    assert "Fit" in P.to_markdown(plan)


# ---------------------------------------------------------------- UI
@pytest.fixture
def ui(tmp_path):
    from clipengine.webui import STATIC, make_server
    db = tmp_path / "l.db"
    MS.run(str(db), str(tmp_path / "f.db"), rounds=3, seed=2)
    srv = make_server(port=0, repo=tmp_path, briefs=tmp_path, out=tmp_path, launcher=tmp_path / "x",
                      static=STATIC, ledger_db=db)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _get(port, path):
    h = HTTPConnection("127.0.0.1", port, timeout=10)
    h.request("GET", path)
    r = h.getresponse()
    return r.status, r.read()


def test_api_mix_and_page(ui):
    st, raw = _get(ui, "/api/mix")
    d = json.loads(raw)
    assert st == 200 and d["ok"] and d["n_scored"] == 36 and set(d["dims"]) == set(M.DIMS)
    assert d["accounts"] == ["alt", "main", "reels"] and d["active"] and d["next"]["active"]
    st, raw = _get(ui, "/api/mix?account=main&campaign=demo")
    d = json.loads(raw)
    assert d["scope"] == {"campaign": "demo", "account": "main"}
    st, raw = _get(ui, "/mix.js")
    assert st == 200 and b"/api/mix" in raw
    st, raw = _get(ui, "/")
    assert b'<script src="/mix.js"></script>' in raw and b'id="mix"' in raw


def _run(tmp_path, take=None):
    run = tmp_path / "out" / "r1"
    (run / "clips").mkdir(parents=True)
    (run / "clips" / "clip_01.mp4").write_bytes(b"x")
    row = {"rank": 1, "name": "clip_01", "path": str(run / "clips" / "clip_01.mp4"), "thumb": "", "start": 10.0,
           "end": 40.0, "duration": 30.0, "title": "Hook", "caption": "Hook", "score": 0.7, "heuristic": 0.6,
           "source_start": 10.0, "source_ts": "0:10-0:40", "text": "words", "variant": {}, "features": {},
           "compliance": {"status": "PASS", "checks": []}}
    (run / "scores.json").write_text(json.dumps({"clips": [row], "brief": {}, "campaign": "camp", "title": "T",
                                                 "mix": {"active": True, "take_mode": take}}))
    return run


def test_review_page_preselects_the_learned_take(tmp_path):
    from clipengine.review import build
    page = build(_run(tmp_path, "post")).read_text()
    assert "<option value=post selected>after the clip (earns most so far)</option>" in page
    page = build(_run(tmp_path / "b", None)).read_text()
    assert " selected" not in page.split("id=takemode>")[1].split("</select>")[0]


def test_take_auto_uses_the_ledger(tmp_path, monkeypatch):
    from clipengine import standout_cli as SC, take as TK
    db = tmp_path / "l.db"
    monkeypatch.setenv("CLIPENGINE_LEDGER_DB", str(db))
    run = _run(tmp_path)
    assert SC._learned_take(run, None)[0] == "pre"                        # no ledger yet: the default
    con = L.connect(db)
    for i in range(30):
        cid = L.add_clip(con, path=f"/x/{i}.mp4", campaign="camp", take_mode="post" if i % 2 else "over",
                         duration=30, moment_id=f"m{i}", url=f"https://youtu.be/{i:011d}", platform="youtube")
        L.add_result(con, cid, views=30000 if i % 2 else 2000)
    L.add_clip(con, path=str(run / "clips" / "clip_01.mp4"), campaign="camp", duration=30, take_mode="none")
    con.close()
    modes = [SC._learned_take(run, None)[0] for _ in range(8)]
    assert modes.count("post") >= 6
    TK._ledger_version(str(run / "clips" / "clip_01.mp4"), run / "clips" / "clip_01.v2.mp4", "post", 41.0)
    con = L.connect(db)
    r = L.find_clip(con, str(run / "clips" / "clip_01.v2.mp4"))
    assert r["take_mode"] == "post" and r["length_bucket"] == "mid" and r["campaign"] == "camp"


def test_simulation_holds_up_across_seeds(tmp_path):
    ups = []
    for s in range(1, 6):
        r = MS.run(str(tmp_path / f"m{s}.db"), str(tmp_path / f"f{s}.db"), rounds=12, seed=s)
        ups.append(r["total_mix"] / r["total_fixed"] - 1)
        assert {p["account"]: p for p in r["report"]["per_account"]}["main"]["length_bucket"]["arm"] == "short"
    assert sum(u > 0 for u in ups) >= 4 and sum(ups) / len(ups) > 0.05
