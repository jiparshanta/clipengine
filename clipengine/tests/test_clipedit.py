"""Chat edits on one clip + LLM model resolution + brief mismatch warning + caption default."""
import json
import threading
from http.client import HTTPConnection

import pytest

from clipengine import clipedit as CE


@pytest.mark.parametrize("msg,want", [
    ("cut the first 3 seconds", {"trim_start": 3.0}),
    ("end at 0:25", {"end_at": 25.0}),
    ("bigger captions", {"caption_scale": 1.25}),
    ("use pill captions", {"caption_preset": "pill"}),
    ("no zooms", {"punch_ins": False}),
    ("change hook to He finally did it", {"hook_text": "He finally did it"}),
    ("captions in the middle", {"caption_position": "middle"}),
    ("speed it up to 1.2", {"speed": 1.2}),
    ("hide the hook", {"hook_overlay": False}),
    ("trim the last 2s", {"trim_end": 2.0}),
    ("start 2 seconds earlier", {"shift_start": -2.0}),
])
def test_regex_commands(msg, want):
    assert CE.validate(CE.regex_parse(msg), 30) == want


def test_validate_whitelist():
    e = CE.validate({"trim_start": 99, "caption_preset": "comic-sans", "layout": "split", "speed": 5, "rm -rf": 1,
                     "punch_ins": "false", "caption_scale": 9}, dur=30)
    assert e == {"layout": "split", "punch_ins": False, "caption_scale": 1.8}


def test_llm_fallback_used_only_when_rules_fail(monkeypatch):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": json.dumps({"edits": {"start_at": 4.2, "evil": 1}, "reply": "ok"})}}
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp())
    e, how = CE.parse("start on his reaction", 30, [{"t": 4.2, "word": "WHAT"}], "qwen2.5:3b")
    assert e == {"start_at": 4.2} and how == "qwen2.5:3b"
    assert CE.parse("start on his reaction", 30, [], None) == ({}, "none")


def test_new_state_times_are_relative_to_current_clip():
    st = {"start": 100.0, "end": 130.0, "caption_overrides": {}, "punch_ins": True, "title": "t", "hook_overlay": False}
    n = CE.new_state(st, {"trim_start": 3.0, "end_at": 25.0})
    assert (n["start"], n["end"]) == (103.0, 125.0)
    n = CE.new_state(st, {"caption_preset": "pill", "caption_scale": 1.25, "caption_position": "top", "punch_ins": False})
    co = n["caption_overrides"]
    assert co["_preset"] == "pill" and co["font_size_scale"] == 1.25 and co["alignment"] == "top" and n["punch_ins"] is False
    with pytest.raises(ValueError):
        CE.new_state(st, {"end_at": 1.0})


def _run(tmp_path):
    run = tmp_path / "out" / "r1"
    (run / "clips").mkdir(parents=True)
    (run / "clips" / "clip_01.mp4").write_bytes(b"x")
    row = {"rank": 1, "name": "clip_01", "path": str(run / "clips" / "clip_01.mp4"), "start": 10.0, "end": 40.0,
           "title": "Old hook", "caption": "Old hook", "transcript_path": str(tmp_path / "none.json"), "layout": []}
    (run / "scores.json").write_text(json.dumps({"clips": [row], "brief": {}, "render_opts": {"punch_ins": True}}))
    return run


def test_apply_keeps_original_and_undo(tmp_path):
    run = _run(tmp_path)
    r = CE.apply(run, "clip_01", "cut the first 3 seconds", render=False)
    assert r["ok"] and r["version"] == 2 and r["reply"].startswith("Trimmed 3s from the start")
    r = CE.apply(run, "clip_01.mp4", "use pill captions", render=False)
    assert r["version"] == 3 and [v["v"] for v in r["versions"]] == [1, 2, 3]
    d = json.loads((run / "scores.json").read_text())
    vs = d["clips"][0]["versions"]
    assert vs[0]["path"].endswith("clip_01.mp4") and vs[2]["path"].endswith("clip_01.v3.mp4")
    assert vs[2]["state"]["start"] == 13.0                       # edits stack
    assert CE.select(run, "clip_01")["version"] == 2             # undo
    assert CE.select(run, "clip_01", 1)["version"] == 1
    assert CE.select(run, "clip_01")["ok"] is False              # nothing before v1
    assert CE.apply(run, "clip_01", "make it pop somehow", render=False)["ok"] is False


def test_edit_endpoint(tmp_path, monkeypatch):
    from clipengine.webui import STATIC, make_server
    from clipengine import rank as R
    run = _run(tmp_path)
    monkeypatch.setattr(CE, "render_state", lambda *a, **k: {})
    monkeypatch.setattr(R, "ollama_models", lambda: None)
    srv = make_server(port=0, repo=tmp_path, briefs=tmp_path, out=tmp_path / "out", launcher=tmp_path / "x", static=STATIC,
                      ledger_db=tmp_path / "l.db")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]

    def req(method, path, body=None):
        h = HTTPConnection("127.0.0.1", port, timeout=5)
        h.request(method, path, body=json.dumps(body) if body is not None else None,
                  headers={"Content-Type": "application/json"} if body is not None else {})
        r = h.getresponse()
        return r.status, json.loads(r.read())
    try:
        st, j = req("POST", "/api/clip/edit", {"run": "r1", "clip": "clip_01", "message": "no zooms"})
        assert st == 200 and j["ok"] and j["url"] == "/runs/r1/clips/clip_01.v2.mp4" and "Zooms off" in j["reply"]
        st, j = req("GET", "/api/clip/versions?run=r1&clip=clip_01")
        assert [v["v"] for v in j["versions"]] == [1, 2] and j["current"] == 2
        st, j = req("POST", "/api/clip/undo", {"run": "r1", "clip": "clip_01"})
        assert j["ok"] and j["url"].endswith("clip_01.mp4")
        assert req("POST", "/api/clip/edit", {"run": "../etc", "clip": "x", "message": "no zooms"})[0] == 400
        st, j = req("GET", "/api/llm")
        assert j["warning"] and "not reachable" in j["warning"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_resolve_model():
    from clipengine.rank import HOOK_PREFS, RANK_PREFS, resolve_model
    assert resolve_model(None, RANK_PREFS, ["qwen2.5:7b"]) == ("qwen2.5:7b", None)
    assert resolve_model("clipengine-qwen2.5-3b", RANK_PREFS, ["qwen2.5:3b", "qwen2.5:7b"])[0] == "qwen2.5:3b"
    assert resolve_model(None, HOOK_PREFS, ["qwen2.5:3b", "qwen2.5:7b"])[0] == "qwen2.5:7b"
    m, w = resolve_model(None, RANK_PREFS, [])
    assert m is None and "ollama pull" in w


def test_brief_mismatch_and_generic_brief():
    from clipengine.cli import brief_mismatch
    from clipengine.compliance import load_brief
    from clipengine.util import REPO
    rep = load_brief(str(REPO / "briefs" / "demo-replit-podcast.yaml"))
    w = brief_mismatch(rep, "Playing GTA 6 for the first time", "bro look at this car")
    assert w and "Generic streamer" in w
    assert brief_mismatch(rep, "Amjad Masad on Replit", "") is None
    gen = load_brief(str(REPO / "briefs" / "generic-streamer-gaming.yaml"))
    assert brief_mismatch(gen, "anything", "") is None


def test_caption_default_is_hormozi(capsys):
    from clipengine import cli
    with pytest.raises(SystemExit):
        cli.main(["run", "--help"])
    assert "default hormozi" in capsys.readouterr().out


def test_review_page_js_parses(tmp_path):
    """The review page's inline JS must be valid (a raw newline inside a regex broke it before)."""
    import shutil
    import subprocess
    from clipengine.review import JS
    if not shutil.which("node"):
        assert "/^[^\\n]*/" in JS
        return
    f = tmp_path / "r.js"
    f.write_text(JS)
    assert subprocess.run(["node", "--check", str(f)], capture_output=True).returncode == 0
