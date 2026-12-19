import base64
import json
import shutil
import subprocess

import pytest

from clipengine import ledger as LG
from clipengine import originality as OR
from clipengine import take as TK

HAVE_FFMPEG = shutil.which("ffmpeg") is not None


def _row(**kw):
    r = {"name": "clip_01", "path": "/x/clip_01.mp4", "title": "He turned down $10 million", "start": 100.0,
         "end": 130.0, "source_start": 100.0, "source_end": 130.0, "ass": "x.ass", "hook": None, "card": None,
         "layout": [{"t0": 0, "t1": 30, "layout": "track"}], "crowd": {"lane": "deep"}}
    r.update(kw)
    return r


def test_iou():
    assert OR.iou(0, 10, 0, 10) == 1.0
    assert OR.iou(0, 10, 5, 15) == 5 / 15
    assert OR.iou(0, 10, 20, 30) == 0.0


def test_check_scores_and_says_what_to_add():
    o = OR.check(_row())
    assert o["level"] == "thin" and 45 <= o["score"] < 70
    missing = {i["id"] for i in o["items"] if i["ok"] is False}
    assert missing == {"own_voice", "context"}
    assert all(i["fix"] for i in o["items"] if i["ok"] is False)
    o = OR.check(_row(take={"mode": "pre"}))
    assert o["level"] == "original" and o["score"] == 100
    # letterboxed, no captions, crowded: a re-upload risk
    o = OR.check(_row(ass=None, layout=[{"layout": "fit"}], crowd={"lane": "sprint"}))
    assert o["level"] == "re-upload risk"


def test_unknown_crowd_counts_half():
    a = OR.check(_row(crowd=None))["score"]
    assert OR.check(_row(crowd={"lane": "sprint"}))["score"] < a < OR.check(_row())["score"]


def test_ledger_catches_reused_cut_and_hook(tmp_path):
    con = LG.connect(tmp_path / "l.db")
    LG.add_clip(con, path="/old/clip.mp4", run_dir="/old", source="yt:abc", moment_id="m", start_s=100.5,
                end_s=130.0, duration=29.5, hook_text="He turned down $10 million!", campaign="Brand A")
    LG.add_clip(con, path="/far/clip.mp4", run_dir="/far", source="yt:abc", moment_id="m2", start_s=500,
                end_s=530, duration=30, hook_text="x", campaign="Brand A")
    prior = OR.prior_renders(con, "yt:abc", 100.0, 130.0, exclude_run="/now")
    assert len(prior) == 1 and prior[0]["iou"] > 0.9
    o = OR.check(_row(), prior, campaign="Brand B")
    assert o["prior_same_cut"] == 1
    bad = {i["id"] for i in o["items"] if i["ok"] is False}
    assert {"fresh_trim", "fresh_hook"} <= bad
    assert "Brand A" in o["warnings"][0] and "reused" in o["warnings"][0]
    # same campaign: still warned, differently
    assert "same cut" in OR.check(_row(), prior, campaign="Brand A")["warnings"][0]
    assert OR.prior_renders(con, "yt:abc", 100.0, 130.0, exclude_run="/old") == []
    assert OR.prior_renders(None, "yt:abc", 0, 1) == []


def _words(n=40, dt=0.75):
    ws, t = [], 100.0
    for i in range(n):
        ws.append({"word": f"w{i}" + ("." if i % 5 == 4 else ""), "start": t, "end": t + 0.5})
        t += dt
    return ws


def test_plan_cuts_are_distinct_and_long_enough():
    cuts = OR.plan_cuts(_words(), 100.0, 130.0, 4, min_len=15)
    assert cuts[0] == (0.0, 30.0) and len(cuts) == 4
    for i, a in enumerate(cuts):
        assert a[1] - a[0] >= 15
        for b in cuts[:i]:
            assert abs(a[0] - b[0]) >= 1.0 or abs(a[1] - b[1]) >= 1.0


def test_plan_cuts_without_sentences_falls_back_to_word_shaves():
    ws = [{"word": f"w{i}", "start": 100 + i * 0.5, "end": 100.3 + i * 0.5} for i in range(60)]
    cuts = OR.plan_cuts(ws, 100.0, 130.0, 3, min_len=20)
    assert len(cuts) == 3 and all(c[1] - c[0] >= 20 for c in cuts)


def test_account_edits_give_each_account_its_own_look():
    row = _row(hook_options=[{"text": "He turned down $10 million"}, {"text": "Why he said no to $10M"}],
               caption_overrides={"_preset": "hormozi"})
    plans = OR.account_edits(row, _words(), ["main", "alt", "third"], min_len=15)
    assert plans[0]["edits"] == {}
    looks = {(p["edits"].get("caption_preset"), p["edits"].get("caption_position")) for p in plans[1:]}
    assert len(looks) == 2 and all(p["edits"]["caption_preset"] != "hormozi" for p in plans[1:])
    assert plans[1]["edits"]["hook_text"] == "Why he said no to $10M"
    assert plans == OR.account_edits(row, _words(), ["main", "alt", "third"], min_len=15)  # deterministic


def test_take_filter_graphs():
    fg, total = TK.filter_graph("pre", 20.0, 6.0, "my point", "MY TAKE")
    assert "tpad=start_mode=clone:start_duration=6.0" in fg and total == 26.0 and "drawtext" in fg
    fg, total = TK.filter_graph("post", 20.0, 30.0)
    assert "stop_duration=20.0" in fg and total == 40.0  # takes are capped at 20 s
    fg, total = TK.filter_graph("over", 20.0, 5.0, label="")
    assert "amix" in fg and total == 20.0 and "drawtext" not in fg
    with pytest.raises(ValueError):
        TK.filter_graph("sideways", 1, 1)
    assert TK._escape("it's 50%: done") == "it’s 50\\%\\: done"


def _ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _fake_run(tmp_path, seconds=4):
    run = tmp_path / "run"
    (run / "clips").mkdir(parents=True)
    clip = run / "clips" / "clip_01.mp4"
    _ff("-f", "lavfi", "-i", "testsrc=size=180x320:rate=30", "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=48000",
        "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip))
    take = tmp_path / "take.wav"
    _ff("-f", "lavfi", "-i", "sine=frequency=700:sample_rate=44100", "-t", "2", str(take))
    row = _row(path=str(clip), start=0.0, end=float(seconds))
    (run / "scores.json").write_text(json.dumps({"title": "T", "campaign": "C", "clips": [row],
                                                 "brief": {"clip": {"max_seconds": 5}}}))
    return run, take


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_take_apply_to_run_adds_version_and_originality(tmp_path):
    run, take = _fake_run(tmp_path)
    info = TK.apply_to_run(run, "clip_01", take, "pre", "this is the part that matters")
    assert info["take_seconds"] == 2.0 and abs(info["duration"] - 6.0) < 0.05
    assert "over the brief" in info["warning"]
    d = json.loads((run / "scores.json").read_text())
    row = d["clips"][0]
    assert row["version"] == 2 and row["versions"][1]["path"].endswith("clip_01.v2.mp4")
    assert row["originality"]["score"] == 100 and (run / "takes" / "clip_01.v2.wav").exists()
    from clipengine.util import ffprobe
    assert abs(ffprobe(row["versions"][1]["path"])["duration"] - 6.0) < 0.2


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_second_take_replaces_the_first_and_undo_drops_it(tmp_path):
    from clipengine import clipedit as CE
    from clipengine.util import ffprobe
    run, take = _fake_run(tmp_path)
    TK.apply_to_run(run, "clip_01", take, "pre")
    info = TK.apply_to_run(run, "clip_01", take, "post")  # recorded again: replaces, never stacks
    assert abs(info["duration"] - 6.0) < 0.05 and abs(ffprobe(info["path"])["duration"] - 6.0) < 0.2
    d = json.loads((run / "scores.json").read_text())
    assert d["clips"][0]["version"] == 3 and d["clips"][0]["take"]["mode"] == "post"
    CE.select(run, "clip_01", 1)  # back to the original: no take, so no own-voice credit
    row = json.loads((run / "scores.json").read_text())["clips"][0]
    assert "take" not in row and row["originality"]["items"][0]["ok"] is False
    CE.select(run, "clip_01", 3)
    row = json.loads((run / "scores.json").read_text())["clips"][0]
    assert row["take"]["mode"] == "post" and row["originality"]["items"][0]["ok"] is True


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_webui_take_upload(tmp_path):
    import threading
    from clipengine.tests.test_webui import _get
    from clipengine.webui import STATIC, make_server
    out = tmp_path / "out"
    out.mkdir()
    run, take = _fake_run(out)
    stub = tmp_path / "stub"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    srv = make_server(port=0, repo=tmp_path, briefs=tmp_path, out=out, launcher=stub, static=STATIC)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = {"run": run.name, "clip": "clip_01", "mode": "post", "ext": "wav",
                "audio": base64.b64encode(take.read_bytes()).decode()}
        st, _, raw = _get(srv.server_address[1], "/api/clip/take", "POST", json.dumps(body))
        j = json.loads(raw)
        assert st == 200 and j["ok"], j
        assert j["url"].endswith("clip_01.v2.mp4") and len(j["versions"]) == 2
        body["clip"] = "../etc"
        st, _, _ = _get(srv.server_address[1], "/api/clip/take", "POST", json.dumps(body))
        assert st == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_export_accounts_plan_and_review_page(tmp_path):
    run = tmp_path / "run"
    (run / "clips").mkdir(parents=True)
    tr = run / "t.json"
    tr.write_text(json.dumps({"segments": [{"words": [{"word": w["word"], "start": w["start"], "end": w["end"]}
                                                        for w in _words()]}]}))
    row = _row(path=str(run / "clips" / "clip_01.mp4"), transcript_path=str(tr), rank=1, score=0.7, duration=30,
               heuristic=0.4, caption="c", text="t", source_ts="1:40", compliance={"status": "PASS", "checks": []},
               features={}, hook_options=[{"text": "A"}, {"text": "B"}])
    (run / "scores.json").write_text(json.dumps({"title": "T", "clips": [row], "brief": {"clip": {"min_seconds": 15}}}))
    plans = OR.export_accounts(run, "clip_01", ["main", "alt one"], render=False)
    assert plans[1]["path"].endswith("accounts/alt_one/clip_01.mp4") and plans[1]["edits"]
    OR.annotate_run(run)
    from clipengine import review
    page = review.build(run).read_text()
    assert "Originality" in page and "Your own voice take" in page and "Record" in page


def test_cli_registers_new_commands():
    from clipengine.cli import main
    with pytest.raises(SystemExit):
        main(["take", "--help"])
    with pytest.raises(SystemExit):
        main(["accounts", "--help"])
