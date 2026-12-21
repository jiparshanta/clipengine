import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from v2.app import analytics, cli, feedback
from v2.app.dashboard import create_app
from v2.app.queue import JobQueue
from v2.pipeline import orchestrate
from v2.schemas import CampaignBrief, Candidate, SourceInfo

KINDS = ("A_result_first", "B_headline", "C_cold_open")


def fake_result(settings, run_id="r1", tension=8.6, proof="stat_card", loop=True):
    run_dir = settings.output_dir / run_id
    (run_dir / "clips").mkdir(parents=True, exist_ok=True)
    res = orchestrate.RunResult(run_id=run_id, run_dir=run_dir, source=SourceInfo(ref="pod.mp4", kind="file",
                                                                                  workdir=str(run_dir), title="Pod"))
    res.candidates = [Candidate(id="c01_0", start=0, end=80, scout_score=1.3)]
    variants = []
    for k in KINDS:
        p = run_dir / "clips" / f"pod_c01_0_{k}.mp4"
        p.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        variants.append({"kind": k, "path": str(p), "duration": 41.5, "ffmpeg_ok": True,
                         "compliance": {"status": "PASS", "fails": [], "warns": []}})
    res.clips = [{"clip_id": "pod_c01_0", "candidate_id": "c01_0", "tension_score": tension, "setup_start": 2.0,
                  "climax_start": 20.0, "payoff_end": 44.0, "hook_headline": "It went from 40 to 400",
                  "visual_proof_cues": [{"timestamp": 21, "query": "40 to 400", "overlay_type": proof}],
                  "loop_possible": loop, "scout": res.candidates[0].model_dump(), "rendered": True,
                  "variants": variants, "model": "gemini-4-hydrogen"}]
    (run_dir / "run.json").write_text(json.dumps(res.manifest(), default=str))
    return res


def test_analytics_records_runs_posts_and_metrics(settings):
    db = settings.analytics_db
    analytics.record_run(db, fake_result(settings), CampaignBrief(campaign_id="whop_01", niche="startups"))
    analytics.record_run(db, fake_result(settings), CampaignBrief(campaign_id="whop_01"))   # idempotent upsert
    runs = analytics.runs(db)
    assert len(runs) == 1 and runs[0]["n_clips"] == 1 and runs[0]["n_rendered"] == 1
    pid = analytics.add_post(db, "r1/pod_c01_0/A_result_first", "TikTok", "https://www.tiktok.com/@me/video/1")
    analytics.add_metric(db, pid, views=1000, hold_3s_pct=60, avg_pct_viewed=40, payout_usd=0.8)
    analytics.add_metric(db, pid, views=5000, hold_3s_pct=62, avg_pct_viewed=41, payout_usd=4.0)
    latest = analytics.posts(db, "r1/pod_c01_0/A_result_first")
    assert latest[0]["views"] == 5000 and latest[0]["platform"] == "tiktok"
    with pytest.raises(KeyError):
        analytics.add_post(db, "r1/nope/A_result_first", "tiktok")
    with pytest.raises(ValueError):
        analytics.add_metric(db, pid, hold_3s_pct=130)
    with pytest.raises(KeyError):
        analytics.add_metric(db, 999, views=1)


def _seed_posts(settings, holds):
    db = settings.analytics_db
    analytics.record_run(db, fake_result(settings), CampaignBrief(campaign_id="c1"))
    for kind, values in holds.items():
        for h in values:
            pid = analytics.add_post(db, f"r1/pod_c01_0/{kind}", "tiktok")
            analytics.add_metric(db, pid, views=int(h * 100), hold_3s_pct=h, avg_pct_viewed=h - 15, payout_usd=1)


def test_feedback_report_has_tables_and_guarded_guidance(settings, tmp_path):
    _seed_posts(settings, {"A_result_first": [70, 72, 74], "B_headline": [50, 52, 55], "C_cold_open": [60]})
    md = feedback.build_report(settings.analytics_db, "c1")
    assert "### By hook variant" in md and "| A result-first | 3 | 3 | 72.0%" in md
    guidance = md.split("## Scorer guidance", 1)[1]
    assert "A result-first hook holds viewers best" in guidance
    out = feedback.export(settings.analytics_db, tmp_path / "retention_report.md", "c1")
    from v2.pipeline.score_multimodal import load_retention_notes
    notes = load_retention_notes(out)
    assert notes.startswith("- The A result-first") and len(notes.split()) <= 300


def test_feedback_says_nothing_without_enough_posts(settings):
    _seed_posts(settings, {"A_result_first": [80], "B_headline": [40]})
    md = feedback.build_report(settings.analytics_db)
    assert "Not enough measured posts" in md


def test_feedback_with_empty_db(settings):
    assert "No metrics logged yet" in feedback.build_report(settings.analytics_db)


def test_queue_runs_jobs_in_order_and_records_failures(settings, monkeypatch):
    ran = []

    def fake_run(opts, s, on_stage=None):
        on_stage("score")
        ran.append(opts.ref)
        if opts.ref == "bad.mp4":
            raise RuntimeError("cannot read file")
        return fake_result(s, opts.run_id)

    monkeypatch.setattr(orchestrate, "run", fake_run)
    q = JobQueue(settings)
    brief = CampaignBrief(campaign_id="c1")
    a = q.submit("a.mp4", brief)
    b = q.submit("bad.mp4", brief)
    c = q.submit("c.mp4", brief)
    q.cancel(c["id"])
    jobs = q.drain()
    assert ran == ["a.mp4", "bad.mp4"]
    assert [j["status"] for j in jobs] == ["done", "failed"]
    assert q.get(a["id"])["summary"] == {"candidates": 1, "kept": 1, "rendered": 1, "errors": []}
    assert "cannot read file" in q.get(b["id"])["error"]
    assert q.get(c["id"])["status"] == "cancelled"
    q.update(a["id"], status="running")
    assert q.requeue_stale() == 1 and q.get(a["id"])["status"] == "queued"
    with pytest.raises(ValueError):
        q.get("../../etc/passwd")


def test_dashboard_api(settings):
    fake_result(settings)
    c = TestClient(create_app(settings))
    H = {"X-V2": "1"}
    assert "ClipEngine" in c.get("/").text
    assert c.get("/api/runs").json()[0]["rendered"] == 1
    m = c.get("/api/runs/r1").json()
    v = m["clips"][0]["variants"][0]
    assert v["url"] == "/media/r1/clips/pod_c01_0_A_result_first.mp4" and v["variant_id"] == "r1/pod_c01_0/A_result_first"
    assert c.get(v["url"]).headers["content-type"] == "video/mp4"
    assert c.get("/media/r1/../../analytics.db").status_code == 404
    assert c.get("/api/runs/..").status_code == 404
    assert c.post("/api/jobs", json={"refs": "a.mp4"}).status_code == 403           # no X-V2 header
    assert c.post("/api/jobs", json={"refs": ""}, headers=H).status_code == 400
    assert c.post("/api/jobs", json={"refs": "a.mp4", "brief": "{not json"}, headers=H).status_code == 400
    jobs = c.post("/api/jobs", json={"refs": "a.mp4\n# comment\nhttps://youtu.be/x", "campaign_id": "c9",
                                     "mock": True}, headers=H).json()
    assert [j["ref"] for j in jobs] == ["a.mp4", "https://youtu.be/x"] and jobs[0]["brief"]["campaign_id"] == "c9"
    analytics.record_run(settings.analytics_db, fake_result(settings), CampaignBrief())
    pid = c.post("/api/posts", json={"variant_id": v["variant_id"], "platform": "youtube"}, headers=H).json()["post_id"]
    assert c.post("/api/metrics", json={"post_id": pid, "views": 10, "hold_3s_pct": 101}, headers=H).status_code == 400
    assert c.post("/api/metrics", json={"post_id": pid, "views": 10, "hold_3s_pct": 61}, headers=H).status_code == 200
    rep = c.post("/api/feedback/export", json={}, headers=H).json()
    assert Path(rep["path"]).name == "retention_report.md" and "Retention report" in rep["markdown"]


def test_cli_batch_file_and_brief_loading(tmp_path):
    q = tmp_path / "queue.txt"
    q.write_text("# my list\nhttps://youtu.be/a --start 1:00 --end 2:00\n\n'/videos/my ep.mp4' --chat auto\n")
    assert cli._batch_lines(str(q)) == [
        {"ref": "https://youtu.be/a", "start": "1:00", "end": "2:00", "chat": None},
        {"ref": "/videos/my ep.mp4", "start": None, "end": None, "chat": "auto"}]
    brief = tmp_path / "campaign_brief.json"
    brief.write_text('{"campaign_id": "whop_01", "max_clip_seconds": 45}')
    args = cli.run_parser().parse_args(["--file", "x.mp4", "--campaign", str(brief), "--niche", "finance"])
    b = cli.load_brief(args)
    assert (b.campaign_id, b.niche, b.max_clip_seconds) == ("whop_01", "finance", 45)


def test_cli_report_and_jobs_commands(settings, capsys):
    assert cli.main(["report"]) == 0
    assert (settings.output_dir / "retention_report.md").exists()
    assert cli.main(["jobs"]) == 0
    assert cli.main([]) == 2                                                          # no source: help


def test_queue_dispatches_franken_pitch_and_run_options(settings, monkeypatch):
    from v2.monetization import trojan_horse
    from v2.pipeline import franken_clip
    seen = {}

    def fake_franken(req, s, on_stage=None, mock=None):
        seen["franken"] = (req.topic, mock)
        return franken_clip.FrankenResult(run_id="f1", run_dir=s.output_dir, video="v.mp4", duration=47.0)

    def fake_pack(url, target, s, **kw):
        seen["pitch"] = (url, target, kw["sender"], kw["variant"])
        return {"run_id": "p1", "pack_dir": str(s.pitch_dir / "jane"), "clips": [{}, {}], "errors": []}

    def fake_run(opts, s, on_stage=None):
        seen["run"] = (opts.brand, opts.translate_to)
        return fake_result(s, opts.run_id)

    monkeypatch.setattr(franken_clip, "run", fake_franken)
    monkeypatch.setattr(trojan_horse, "build_pack", fake_pack)
    monkeypatch.setattr(orchestrate, "run", fake_run)
    q = JobQueue(settings)
    with pytest.raises(ValueError):
        q.submit("x", CampaignBrief(), kind="nope")
    req = {"topic": "A bet that paid off", "sources": [{"id": "a", "ref": "a.mp4"}, {"id": "b", "ref": "b.mp4"}]}
    f = q.submit("a.mp4", CampaignBrief(), kind="franken", options=req, mock=True)
    p = q.submit("https://example.com/ep", CampaignBrief(), kind="pitch",
                 options={"target_name": "Jane", "sender": "P", "variant": "A_result_first"})
    r = q.submit("c.mp4", CampaignBrief(), options={"brand": "ai_cyber_alpha", "translate_to": "es", "junk": 1})
    q.drain()
    assert seen["franken"] == ("A bet that paid off", True)
    assert seen["pitch"] == ("https://example.com/ep", "Jane", "P", "A_result_first")
    assert seen["run"] == ("ai_cyber_alpha", "es")
    assert q.get(f["id"])["summary"]["seconds"] == 47.0 and q.get(f["id"])["run_id"] == "f1"
    assert q.get(p["id"])["summary"]["clips"] == 2
    assert q.get(r["id"])["status"] == "done"


def test_dashboard_brands_franken_and_pitch(settings):
    c = TestClient(create_app(settings))
    H = {"X-V2": "1"}
    names = [b["name"] for b in c.get("/api/brands").json()]
    assert {"founder_war_stories", "ai_cyber_alpha", "campaign_burner_1"} <= set(names)
    assert c.post("/api/jobs", json={"refs": "a.mp4", "brand": "nope"}, headers=H).status_code == 400
    assert c.post("/api/jobs", json={"refs": "a.mp4", "translate_to": "English"}, headers=H).status_code == 400
    job = c.post("/api/jobs", json={"refs": "a.mp4", "brand": "ai_cyber_alpha", "translate_to": "es"}, headers=H).json()[0]
    assert job["options"] == {"brand": "ai_cyber_alpha", "translate_to": "es"} and job["origin"] == "dashboard"

    req = {"topic": "A bet that paid off", "sources": [{"id": "a", "ref": "a.mp4"}, {"id": "b", "ref": "b.mp4"}]}
    assert c.post("/api/franken", json=req).status_code == 403
    assert c.post("/api/franken", json={**req, "sources": req["sources"][:1]}, headers=H).status_code == 400
    assert c.post("/api/franken", json={**req, "brand": "nope"}, headers=H).status_code == 400
    fj = c.post("/api/franken", json={**req, "mock": True}, headers=H).json()
    assert fj["kind"] == "franken" and fj["options"]["topic"] == req["topic"] and fj["mock"] is True

    assert c.post("/api/pitch", json={"url": "https://example.com/ep"}, headers=H).status_code == 400
    assert c.post("/api/pitch", json={"url": "u", "target_name": "J", "variant": "Z"}, headers=H).status_code == 400
    pj = c.post("/api/pitch", json={"url": "https://example.com/ep", "target_name": "Jane Example"}, headers=H).json()
    assert pj["kind"] == "pitch" and pj["options"]["target_name"] == "Jane Example"

    # finished outputs are listed and served; nothing outside their folders is
    fd = settings.output_dir / "franken" / "f1"
    fd.mkdir(parents=True)
    (fd / "franken.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (fd / "result.json").write_text(json.dumps({"run_id": "f1", "duration": 47.0}))
    (fd / "request.json").write_text(json.dumps({"topic": "t"}))
    fl = c.get("/api/franken").json()
    assert fl[0]["video_url"] == "/franken-media/f1/franken.mp4" and fl[0]["topic"] == "t"
    assert c.get("/franken-media/f1/franken.mp4").status_code == 200
    assert c.get("/franken-media/f1/../../analytics.db").status_code == 404
    (fd / "notes.py").write_text("x = 1")
    assert c.get("/franken-media/f1/notes.py").status_code == 404              # not a media type
    pd = settings.pitch_dir / "jane_example"
    pd.mkdir(parents=True)
    (pd / "01_c.mp4").write_bytes(b"\x00")
    (pd / "pitch_dm.txt").write_text("PITCH PACK\nNothing has been sent.")
    (pd / "pitch_pack.json").write_text(json.dumps({"target": "Jane Example", "sent": False,
                                                    "clips": [{"file": "01_c.mp4"}]}))
    pl = c.get("/api/pitch").json()
    assert pl[0]["clips"][0]["url"] == "/pitch-media/jane_example/01_c.mp4" and "Nothing has been sent" in pl[0]["pitch_dm"]
    assert c.get("/pitch-media/jane_example/pitch_dm.txt").status_code == 200
    assert c.get("/pitch-media/../output/x.mp4").status_code == 404
