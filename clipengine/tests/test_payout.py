import datetime as dt
import json
from pathlib import Path

import pytest

from clipengine import payout as P


def test_expected_payout_respects_floor_and_cap():
    base = P.expected_payout(5000, cpm=1.0, sigma=1.0, realization=1.0)
    assert base["p_floor"] == 1.0 and base["ev"] > 5.0  # mean of a lognormal is above its median
    floored = P.expected_payout(5000, cpm=1.0, floor_views=20000, sigma=1.0, realization=1.0)
    assert floored["ev"] < base["ev"] and 0.05 < floored["p_floor"] < 0.15
    capped = P.expected_payout(5000, cpm=1.0, cap=5.0, sigma=1.0, realization=1.0)
    assert capped["ev"] < 5.0 and capped["p_cap"] == pytest.approx(0.5, abs=0.01)
    assert P.expected_payout(5000, cpm=0)["ev"] == 0.0


def test_reach_factor_rewards_originality():
    assert P.reach_factor({"originality": {"score": 100}}) == 1.1
    assert P.reach_factor({"originality": {"score": 0}}) == 0.6
    assert P.reach_factor({"originality": {"score": 100}, "crowd": {"lane": "sprint"}}) > 1.1


def test_parse_accounts():
    a = P.parse_accounts("main:tiktok, main:YouTube ,alt", per_day=3)
    assert [(x.name, x.platform, x.per_day) for x in a] == [("main", "tiktok", 3), ("main", "youtube", 3),
                                                             ("alt", "tiktok", 3)]


def _run(tmp, name, clips, platforms=("tiktok", "youtube"), floor=None, cap=25):
    rd = tmp / name
    (rd / "clips").mkdir(parents=True)
    rows = []
    for i, (lane, orig, status) in enumerate(clips, 1):
        f = rd / "clips" / f"clip_{i:02d}.mp4"
        f.write_bytes(b"x")
        rows.append({"path": str(f), "title": f"hook {i}", "caption": f"cap {i}", "source_start": 100.0 * i,
                     "crowd": {"lane": lane}, "originality": {"score": orig}, "compliance": {"status": status}})
    (rd / "scores.json").write_text(json.dumps({"source_id": "yt:x", "campaign": "Camp", "clips": rows, "brief": {
        "campaign": {"name": "Camp", "platforms": list(platforms), "cpm_usd": 1.0, "min_payout_views": floor,
                     "max_payout_usd": cap}}}))
    return rd


START = dt.datetime(2026, 12, 12, 8, 0, tzinfo=dt.timezone(dt.timedelta(hours=-6)))


def test_plan_schedules_sprint_first_and_respects_pace(tmp_path):
    rd = _run(tmp_path, "r1", [("deep", 90, "PASS"), ("sprint", 60, "PASS"), ("deep", 50, "FAIL"),
                               ("deep", 80, "WARN"), ("deep", 70, "PASS")])
    accts = P.parse_accounts("main:tiktok", per_day=2)
    p = P.plan(P.candidates([rd]), accts, START, days=2, min_gap_h=3)
    clips = [x["clip"] for x in p["posts"]]
    assert "clip_03" not in clips                 # failed compliance is never planned
    assert clips[0] == "clip_02"                  # the crowded moment goes out first
    assert len(p["posts"]) == 4                   # 2 per day x 2 days
    days = [x["post_at"][:10] for x in p["posts"]]
    assert days.count("2026-12-12") == 2
    times = sorted(dt.datetime.fromisoformat(x["post_at"]) for x in p["posts"] if x["post_at"].startswith("2026-12-12"))
    assert (times[1] - times[0]).total_seconds() >= 3 * 3600
    first = p["posts"][0]
    assert dt.datetime.fromisoformat(first["submit_by"]) - dt.datetime.fromisoformat(first["post_at"]) == dt.timedelta(minutes=30)
    assert p["total_ev"] > 0


def test_plan_never_sends_one_file_to_two_accounts(tmp_path):
    rd = _run(tmp_path, "r1", [("deep", 90, "PASS")])
    accts = P.parse_accounts("main:tiktok,main:youtube,alt:tiktok")
    p = P.plan(P.candidates([rd]), accts, START)
    assert {(x["account"], x["platform"]) for x in p["posts"]} == {("main", "tiktok"), ("main", "youtube")}
    # with a per-account cut the alt account gets its own file
    d = json.loads((rd / "scores.json").read_text())
    alt = rd / "clips" / "accounts" / "alt" / "clip_01.mp4"
    alt.parent.mkdir(parents=True)
    alt.write_bytes(b"y")
    d["clips"][0]["account_exports"] = [{"account": "main", "path": d["clips"][0]["path"]},
                                        {"account": "alt", "path": str(alt)}]
    (rd / "scores.json").write_text(json.dumps(d))
    p = P.plan(P.candidates([rd]), accts, START)
    by = {(x["account"], x["platform"]): x["file"] for x in p["posts"]}
    assert by[("alt", "tiktok")] == str(alt) and by[("main", "tiktok")] != str(alt)


def test_plan_skips_platforms_the_campaign_does_not_pay_and_zero_ev(tmp_path):
    rd = _run(tmp_path, "r1", [("deep", 90, "PASS")], platforms=("youtube",))
    p = P.plan(P.candidates([rd]), P.parse_accounts("main:tiktok"), START)
    assert p["posts"] == []
    rd2 = _run(tmp_path, "r2", [("deep", 90, "PASS")], floor=10_000_000)
    p = P.plan(P.candidates([rd2]), P.parse_accounts("main:tiktok"), START)
    assert p["posts"] == [] and "floor" in p["skipped"][0]["why"]


def test_write_outputs(tmp_path):
    rd = _run(tmp_path, "r1", [("deep", 90, "PASS"), ("sprint", 70, "PASS")])
    p = P.plan(P.candidates([rd]), P.parse_accounts("main:tiktok"), START)
    files = P.write(p, tmp_path / "out")
    md = Path(files["md"]).read_text()
    ics = Path(files["ics"]).read_bytes().decode()
    assert "Post plan" in md and "clip_02" in md
    assert ics.count("BEGIN:VEVENT") == 2 and "TRIGGER:-PT5M" in ics and ics.endswith("END:VCALENDAR\r\n")
    assert "Submit by 12:30." in ics  # a plain clock time, not 12:30+00:00


def test_plan_command_takes_relative_run_dirs(tmp_path, monkeypatch):
    from clipengine.cli import main
    _run(tmp_path, "r1", [("deep", 90, "PASS")])
    monkeypatch.chdir(tmp_path)  # the CLI changes into the repo before running, so relative paths must resolve first
    assert main(["plan", "r1", "--accounts", "main:tiktok", "--no-ledger", "--start", "2026-12-20T08:00+00:00"]) == 0
    assert (tmp_path / "r1" / "post_plan.md").exists()


def test_ledger_views_needs_enough_clips(tmp_path):
    from clipengine import ledger as LG
    con = LG.connect(tmp_path / "l.db")
    assert P.ledger_views(con, "tiktok") == (P.MEDIAN_VIEWS, P.SIGMA)
    for v in (1000, 2000, 3000, 8000, 40000, 500, 900, 12000):
        cid = LG.add_clip(con, path=f"/c{v}.mp4", source="s", start_s=0, end_s=10, duration=10)
        LG.log_post(con, cid, f"https://www.tiktok.com/@me/video/{v}")
        LG.add_result(con, cid, views=v)
    med, sig = P.ledger_views(con, "tiktok")
    assert med == 2500 and 0.6 <= sig <= 2.0
