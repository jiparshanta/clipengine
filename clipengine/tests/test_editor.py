"""Video editor: project model, validation, timeline maths, ffmpeg graph, render/export, HTTP endpoints, fonts."""
import base64
import json
import shutil
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest

from clipengine import editor as E, fontlib

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _words(n=40, t=1.0):
    txt = "this is the craziest thing I have ever seen in my entire life and nobody believes me at all".split()
    out = []
    for i in range(n):
        out.append({"word": " " + txt[i % len(txt)], "start": round(t, 2), "end": round(t + 0.35, 2)})
        t += 0.5
    return out


def _make_run(tmp_path, with_video=False):
    run = tmp_path / "out" / "r1"
    (run / "clips").mkdir(parents=True)
    src = tmp_path / "src.mp4"
    if with_video:
        import subprocess
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=s=640x360:r=30:d=26", "-f", "lavfi", "-i", "sine=f=300:d=26", "-c:v", "libx264",
                        "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(src)], check=True)
    else:
        src.write_bytes(b"x")
    tr = tmp_path / "tr.json"
    tr.write_text(json.dumps({"segments": [{"words": _words()}]}))
    rows = []
    for i, (a, b) in enumerate([(4.0, 12.0), (14.0, 20.0)], 1):
        p = run / "clips" / f"clip_0{i}.mp4"
        p.write_bytes(b"x")
        rows.append({"rank": i, "name": f"clip_0{i}", "path": str(p), "start": a, "end": b, "title": "He did WHAT",
                     "caption": "x", "transcript_path": str(tr), "part_path": str(src),
                     "layout": [{"t0": 0, "t1": (b - a) / 2, "layout": "track", "cx": 0.62},
                                {"t0": (b - a) / 2, "t1": b - a, "layout": "fit"}]})
    (run / "scores.json").write_text(json.dumps({"clips": rows, "brief": {}, "src_width": 640, "src_height": 360,
                                                 "render_opts": {"punch_ins": False, "caption_preset": "hormozi"}}))
    return run


def test_fontlib_reads_names_and_licences():
    cat = fontlib.catalog()
    names = {r["name"] for r in cat}
    assert {"Anton", "Montserrat ExtraBold", "Bebas Neue", "Poppins Black", "Mukta ExtraBold"} <= names
    for r in cat:  # every new font ships with its licence
        if r["name"] not in ("Anton", "Noto Serif Bold"):
            assert r["license"], r["name"]


def test_presets_use_bundled_fonts():
    ok = fontlib.names()
    for name, st in E.caption_presets().items():
        assert st["font_name"] in ok, (name, st["font_name"])


def test_from_clip_reproduces_current_state(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    s = p["segments"][0]
    assert (s["in"], s["out"]) == (4.0, 12.0) and p["sources"]["s1"]["window"][0] == 0.0
    assert p["captions"]["preset"] == "hormozi" and p["captions"]["style"]["font_name"] == "Montserrat ExtraBold"
    assert p["captions"]["words"] and all(w["src"] == "s1" for w in p["captions"]["words"])
    lay = p["sources"]["s1"]["layout"]
    assert lay[0]["t0"] == 4.0 and lay[1]["t1"] == 12.0          # layout moved to source time


def test_clean_rejects_paths_and_clamps(tmp_path):
    run = _make_run(tmp_path)
    server = E.from_clip(run, "clip_01")
    evil = json.loads(json.dumps(server))
    evil["sources"]["s1"]["path"] = "/etc/passwd"
    evil["sources"]["x"] = {"path": "/etc/shadow"}
    evil["clip"] = "../../other"
    evil["segments"][0].update({"speed": 99, "in": -50, "frame": {"mode": "rm -rf", "zoom": 50}})
    evil["segments"].append({"src": "x", "in": 0, "out": 5})
    evil["captions"]["style"].update({"font_name": "Comic Sans", "font_color": "red", "effect": "<script>"})
    evil["images"] = [{"asset": "../../secret.png"}, {"asset": "ok.png", "w": 9}]
    evil["audio"]["music"]["asset"] = "/tmp/x.mp3"
    evil["canvas"]["aspect"] = "21:9"
    evil["texts"] = [{"text": "x" * 1000, "font": "Nope", "size": 9999}]
    p = E.clean(evil, server)
    assert p["sources"] == server["sources"] and p["clip"] == "clip_01"
    assert len(p["segments"]) == 1 and p["segments"][0]["speed"] == 4.0 and p["segments"][0]["in"] == 0.0
    assert p["segments"][0]["frame"]["mode"] == "auto" and p["segments"][0]["frame"]["zoom"] == 4.0
    st = p["captions"]["style"]
    assert st["font_name"] == "Anton" and st["font_color"] == "#FFFFFF" and st["effect"] in E.EFFECTS
    assert [i["asset"] for i in p["images"]] == ["ok.png"] and p["images"][0]["w"] == 1.5
    assert p["audio"]["music"]["asset"] is None and p["canvas"]["aspect"] == "9:16"
    assert len(p["texts"][0]["text"]) == 300 and p["texts"][0]["size"] == 400
    with pytest.raises(ValueError):
        E.clean(dict(server, segments=[]), server)


def _proj(segs, words=None):
    return {"segments": [{"id": f"g{i}", "src": "s1", "in": a, "out": b, "speed": sp,
                          "transition": {"type": tr, "dur": d}} for i, (a, b, sp, tr, d) in enumerate(segs)],
            "captions": {"words": words or []}}


def test_timeline_with_speed_and_transition():
    p = _proj([(0, 10, 1, "fade", 1.0), (20, 26, 2, "none", 0.4), (30, 31, 1, "fade", 2.0)])
    rows, total = E.timeline(p)
    assert [r["start"] for r in rows] == [0, 9, 12]
    assert [r["dur"] for r in rows] == [10, 3, 1]
    assert rows[0]["tr"] == 1.0 and rows[1]["tr"] == 0 and rows[2]["tr"] == 0   # the last cut has no next piece
    assert total == 13


def test_caption_words_follow_cuts_and_never_overlap():
    words = [{"id": "a", "src": "s1", "t0": 2.0, "t1": 2.4, "text": "one", "hidden": False},
             {"id": "b", "src": "s1", "t0": 9.7, "t1": 9.95, "text": "late", "hidden": False},   # inside the fade
             {"id": "c", "src": "s1", "t0": 21.2, "t1": 21.6, "text": "two", "hidden": False},
             {"id": "f", "src": "s1", "t0": 20.1, "t1": 20.5, "text": "early", "hidden": False},  # first half: hidden
             {"id": "d", "src": "s1", "t0": 22.0, "t1": 22.4, "text": "gone", "hidden": True},
             {"id": "e", "src": "s1", "t0": 15.0, "t1": 15.4, "text": "cut", "hidden": False}]   # trimmed away
    p = _proj([(0, 10, 1, "fade", 1.0), (20, 26, 2, "none", 0.4)], words)
    out = E.caption_words(p)
    # the 1 s fade runs 9.0-10.0 on the output; piece 1 owns 9.0-9.5, piece 2 from 9.5
    assert [w["word"] for w in out] == ["one", "two"]
    assert out[1]["start"] == pytest.approx(9.6) and out[1]["end"] == pytest.approx(9.8)   # 9 + 1.2/2, speed 2


def test_build_graph_has_every_feature(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    p, gid = E.add_source(run, p, "clip_02")
    assert len(p["sources"]) == 2 and p["segments"][1]["id"] == gid  # each clip brings its own window, layout and words
    p["segments"][0]["transition"] = {"type": "slideleft", "dur": 0.5}
    p["segments"][1].update(speed=1.5, frame={"mode": "fill", "cx": 0.3, "cy": 0.5, "zoom": 1.5, "flip": True})
    p["texts"] = [{"text": "Wait", "start": 0.5, "end": 3, "anim": "typewriter"}]
    p["look"] = {"preset": "warm", "brightness": 0.1, "contrast": 1.1, "saturation": 1.2, "vignette": 0.4, "sharpen": 0.5}
    p["video"] = {"fade_in": 0.3, "fade_out": 0.5}
    adir = E.edits_dir(run) / "assets"
    adir.mkdir()
    (adir / "music.mp3").write_bytes(b"ID3x")
    p["audio"]["music"]["asset"] = "music.mp3"
    p = E.clean(p, p)
    b = E.build(p, tmp_path / "o.mp4", preview=False, run_dir=run)
    f = b["filter"]
    for needle in ("xfade=transition=slideleft", "acrossfade", "hflip", "atempo=1.50000", "colorbalance", "vignette",
                   "sidechaincompress", "loudnorm", "fade=t=in", "subtitles=", "split=2"):
        assert needle in f, needle
    assert Path(b["overlays"]).read_text(encoding="utf-8-sig").count("\\alpha&HFF&") == 4
    assert "Bangers" not in Path(b["ass"]).read_text(encoding="utf-8-sig")


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_render_and_export_new_version(tmp_path):
    run = _make_run(tmp_path, with_video=True)
    p = E.from_clip(run, "clip_01")
    p, _ = E.add_source(run, p, "clip_02")
    p["segments"][0]["transition"] = {"type": "fade", "dur": 0.5}
    p["canvas"]["aspect"] = "1:1"
    p["texts"] = [{"text": "Hi", "start": 0, "end": 2}]
    p = E.clean(p, p)
    from clipengine.util import ffprobe
    prog = []
    E.render(p, tmp_path / "prev.mp4", preview=True, run_dir=run, progress=prog.append)
    info = ffprobe(tmp_path / "prev.mp4")
    assert (info["width"], info["height"]) == (540, 540) and abs(info["duration"] - E.timeline(p)[1]) < 0.15
    assert prog and prog[-1] == 1.0
    res = E.export(run, p)
    assert res["version"] == 2 and Path(res["path"]).name == "clip_01.v2.mp4" and Path(res["path"]).exists()
    d = json.loads((run / "scores.json").read_text())
    row = d["clips"][0]
    assert row["version"] == 2 and row["versions"][0]["path"].endswith("clip_01.mp4")
    snap = row["versions"][1]["state"]["editor_project"]
    assert (run / snap).exists()
    # reopening after the draft is gone loads the exported project, not a fresh one
    E.project_path(run, "clip_01").unlink(missing_ok=True)
    assert E.load(run, "clip_01")["canvas"]["aspect"] == "1:1"
    # chat-edit undo still works across editor versions
    from clipengine import clipedit as CE
    assert CE.select(run, "clip_01")["version"] == 1


# ---------------------------------------------------------------- HTTP

@pytest.fixture
def ui(tmp_path):
    from clipengine.webui import STATIC, make_server
    run = _make_run(tmp_path, with_video=HAVE_FFMPEG)
    srv = make_server(port=0, repo=tmp_path, briefs=tmp_path, out=tmp_path / "out", launcher=tmp_path / "x", static=STATIC)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1], run
    finally:
        srv.shutdown()
        srv.server_close()


def _req(port, path, body=None):
    c = HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        if body is None:
            c.request("GET", path)
        else:
            c.request("POST", path, body=json.dumps(body), headers={"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        return r.status, r.getheader("Content-Type"), raw
    finally:
        c.close()


def test_editor_page_and_fonts_served(ui):
    port, _ = ui
    s, ct, raw = _req(port, "/editor?run=r1&clip=clip_01")
    assert s == 200 and "text/html" in ct and b"editor.js" in raw
    assert _req(port, "/editor.js")[0] == 200 and _req(port, "/editor.css")[0] == 200
    s, ct, raw = _req(port, "/editor-fx.js")
    assert s == 200 and "javascript" in ct and b"registerProcessor('ce-fx'" in raw
    s, ct, raw = _req(port, "/fonts/BebasNeue-Regular.ttf")
    assert s == 200 and ct == "font/ttf" and len(raw) > 10000
    assert _req(port, "/fonts/../scores.json")[0] == 404
    assert _req(port, "/fonts/Bebas-OFL.txt")[0] == 404


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_editor_api_flow(ui):
    port, run = ui
    s, _, raw = _req(port, "/api/editor/project?run=r1&clip=clip_01")
    d = json.loads(raw)
    assert s == 200 and d["ok"] and d["proxies"]["s1"]["url"].startswith("/runs/r1/edits/proxy_")
    assert _req(port, d["proxies"]["s1"]["url"])[0] == 200
    assert any(f["name"] == "Bebas Neue" for f in d["fonts"]) and "beast" in d["presets"]
    p = d["project"]
    p["captions"]["style"]["font_name"] = "Bebas Neue"
    p["sources"]["s1"]["path"] = "/etc/passwd"
    s, _, raw = _req(port, "/api/editor/save", {"run": "r1", "clip": "clip_01", "project": p})
    saved = json.loads(raw)["project"]
    assert s == 200 and saved["captions"]["style"]["font_name"] == "Bebas Neue"
    assert saved["sources"]["s1"]["path"] != "/etc/passwd"
    s, _, raw = _req(port, "/api/editor/add_clip", {"run": "r1", "clip": "clip_01", "project": saved, "other": "clip_02"})
    d2 = json.loads(raw)
    assert s == 200 and len(d2["project"]["segments"]) == 2 and d2["new_segment"]
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 100).decode()
    s, _, raw = _req(port, "/api/editor/upload", {"run": "r1", "name": "my sticker!.png", "data": png})
    a = json.loads(raw)["asset"]
    assert s == 200 and a["name"] == "my-sticker.png" and a["kind"] == "image"
    bad = base64.b64encode(b"#!/bin/sh\n").decode()
    assert _req(port, "/api/editor/upload", {"run": "r1", "name": "x.png", "data": bad})[0] == 400
    assert _req(port, "/api/editor/upload", {"run": "r1", "name": "x.sh", "data": bad})[0] == 400
    pj = d2["project"]
    pj["hook"].update(enabled=True, text="He did WHAT")
    s, _, raw = _req(port, "/api/editor/hook", {"run": "r1", "clip": "clip_01", "project": pj})
    h = json.loads(raw)
    assert s == 200 and h["url"].startswith("/runs/r1/edits/") and h["w"] > 100
    s, _, raw = _req(port, "/api/editor/render", {"run": "r1", "clip": "clip_01", "project": pj, "mode": "preview"})
    assert s == 200
    for _ in range(240):
        j = json.loads(_req(port, "/api/editor/job?run=r1&clip=clip_01")[2])["job"]
        if j["state"] != "running":
            break
        time.sleep(0.5)
    assert j["state"] == "done", j
    assert _req(port, j["url"].split("?")[0])[0] == 200
    assert _req(port, "/api/editor/project?run=../../etc&clip=clip_01")[0] == 400
    assert _req(port, "/api/editor/project?run=r1&clip=..%2Fx")[0] == 400


# ---------------------------------------------------------------- v2 features

def test_speed_ramp_expands_and_maps_captions():
    p = _proj([(0, 12, 1, "fade", 0.5), (20, 26, 1, "none", 0.4)],
              [{"id": "a", "src": "s1", "t0": 6.0, "t1": 6.3, "text": "mid", "hidden": False}])
    p["segments"][0]["ramp"] = {"on": True, "a": 1, "m": 0.25, "b": 1}
    pieces = E.expand(p)
    assert len(pieces) == E.RAMP_STEPS + 1 and pieces[0]["pid"] == "g0" and pieces[-2]["transition"]["type"] == "fade"
    assert pieces[0]["speed"] > pieces[E.RAMP_STEPS // 2]["speed"]       # slow in the middle
    rows, total = E.timeline(p)
    assert total > 12 + 6 - 0.5                                         # slow motion makes it longer
    w = E.caption_words(p)[0]
    assert w["end"] - w["start"] > 0.3 * 2                               # the word plays slowly too


def test_keyframed_text_and_picture():
    p = {"texts": [{"text": "Hi", "start": 1, "end": 4, "x": 0.5, "y": 0.5, "font": "Anton", "size": 80, "color": "#FFFFFF",
                    "outline_color": "#000000", "outline": 2, "bg_color": "#000000", "bg_opacity": 0, "shadow": 0, "rotate": 0,
                    "uppercase": False, "anim": "fade",
                    "keys": [{"t": 0, "x": 0.1, "y": 0.2, "scale": 0.5, "rot": 0, "opacity": 0},
                             {"t": 2, "x": 0.9, "y": 0.2, "scale": 1, "rot": 30, "opacity": 1}]}]}
    import tempfile
    out = Path(tempfile.mkdtemp()) / "t.ass"
    E.overlays_ass(p, out, 1080, 1920)
    txt = out.read_text(encoding="utf-8-sig")
    assert "\\move(108,384,972,384,0,2000)" in txt and "\\t(0,2000,\\fscx100\\fscy100\\frz30" in txt
    assert txt.count("Dialogue:") == 2                                   # moving part + held end
    expr = E._piecewise(p["texts"][0]["keys"], "x", 1.0, 1080)
    assert expr.startswith("if(lt(t,1.0000),108") and "972" in expr


def test_emoji_over_captions(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    p["captions"]["emoji"] = {"auto": True, "size": 1.0, "position": "above"}
    for w in p["captions"]["words"]:
        if w["t0"] == 11.0:            # 'thing', far from 'believes' (8.5, auto emoji)
            w["emoji"] = "🚀"
        if w["t0"] == 6.0:             # 'never' would get no emoji anyway; 'none' must not break anything
            w["emoji"] = "none"
    p = E.clean(p, p)
    ems = E.caption_emojis(p, 1080, 1920)
    assert "🚀" in [e["emoji"] for e in ems] and "😳" in [e["emoji"] for e in ems]   # set by hand / auto
    assert all(e["y"] < 1920 - 43 * 1920 / 288 for e in ems)                       # above the caption line
    from clipengine import emoji
    assert emoji.png("🚀", tmp_path / "e") is not None and emoji.is_emoji("🔥") and not emoji.is_emoji("abc")
    b = E.build(p, tmp_path / "o.mp4", run_dir=run)
    assert "[em0]" in b["filter"]


def test_pip_voice_and_clean(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    p, sid = E.add_source(run, p, "clip_02", append=False)
    assert len(p["segments"]) == 1 and sid in p["sources"]
    adir = E.edits_dir(run) / "assets"
    adir.mkdir()
    (adir / "broll.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    p["pips"] = [{"src": sid, "in": 14, "out": 17, "start": 1, "mute": False}, {"asset": "broll.mp4", "in": 0, "out": 2, "start": 3, "cover": True},
                 {"asset": "../../x.mp4"}, {"src": "nope"}]
    p["audio"].update(voice="robot", denoise=True, enhance=True)
    p = E.clean(p, p)
    assert len(p["pips"]) == 2 and p["pips"][1]["cover"]
    b = E.build(p, tmp_path / "o.mp4", run_dir=run)
    f = b["filter"]
    for needle in ("[pip0]", "adelay=1000|1000", "afftfilt", "afftdn", "acompressor", "crop=1080:1920"):
        assert needle in f, needle


def test_apply_chat_on_editor_project(tmp_path):
    run = _make_run(tmp_path)
    p = E.clean(E.from_clip(run, "clip_01"), E.from_clip(run, "clip_01"))
    p["segments"][0]["ramp"] = {"on": True, "a": 1, "m": 0.5, "b": 1}
    t0 = E.timeline(p)[1]
    q = E.apply_chat(p, {"trim_start": 2.0})
    assert abs(E.timeline(q)[1] - (t0 - 2.0)) < 0.02
    q = E.apply_chat(p, {"caption_preset": "pill", "caption_position": "top", "hook_text": "New", "layout": "fit"})
    assert q["captions"]["preset"] == "pill" and q["captions"]["style"]["alignment"] == "top"
    assert q["hook"]["text"] == "New" and q["segments"][0]["frame"]["mode"] == "fit"
    with pytest.raises(ValueError):
        E.apply_chat(p, {"trim_end": 100.0})


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_chat_edit_after_editor_export_keeps_editor_work(tmp_path):
    from clipengine import clipedit as CE
    run = _make_run(tmp_path, with_video=True)
    p = E.from_clip(run, "clip_01")
    p["texts"] = [{"text": "Keep me", "start": 0, "end": 2}]
    p["canvas"]["aspect"] = "1:1"
    p = E.clean(p, p)
    E.export(run, p)
    res = CE.apply(run, "clip_01", "cut the first 2 seconds")
    assert res["ok"] and res["version"] == 3
    q = E.load(run, "clip_01")
    assert q["texts"][0]["text"] == "Keep me" and q["canvas"]["aspect"] == "1:1"
    from clipengine.util import ffprobe
    info = ffprobe(res["path"])
    assert (info["width"], info["height"]) == (1080, 1080) and abs(info["duration"] - 6.0) < 0.2


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_full_feature_render(tmp_path):
    run = _make_run(tmp_path, with_video=True)
    p = E.from_clip(run, "clip_01")
    p, sid = E.add_source(run, p, "clip_02", append=False)
    p["segments"][0]["ramp"] = {"on": True, "a": 1, "m": 0.5, "b": 1.5}
    p["captions"]["emoji"] = {"auto": True}
    p["texts"] = [{"text": "Go", "start": 0, "end": 3, "keys": [{"t": 0, "x": 0.2, "y": 0.2}, {"t": 2, "x": 0.8, "y": 0.4, "rot": 20}]}]
    p["pips"] = [{"src": sid, "in": 14, "out": 16, "start": 1}]
    p["audio"].update(voice="deep", enhance=True)
    p = E.clean(p, p)
    E.render(p, tmp_path / "all.mp4", preview=True, run_dir=run)
    from clipengine.util import ffprobe
    assert abs(ffprobe(tmp_path / "all.mp4")["duration"] - E.timeline(p)[1]) < 0.2


def _gs_assets(run):
    """A red square on green: a short video and a picture, for green screen tests."""
    import subprocess
    adir = E.edits_dir(run) / "assets"
    adir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=0x00FF00:s=320x240:r=30:d=4", "-vf", "drawbox=x=110:y=70:w=100:h=100:color=red:t=fill",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv444p", str(adir / "gs.mp4")], check=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0x00FF00:s=200x200",
                    "-frames:v", "1", "-vf", "drawbox=x=50:y=50:w=100:h=100:color=yellow:t=fill", str(adir / "gs.png")], check=True)


def _rgb(path, t, x, y):
    """The RGB pixel at (x, y) of the frame at t seconds."""
    import subprocess
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{t}", "-i", str(path), "-frames:v", "1",
                          "-vf", f"crop=2:2:{x // 2 * 2}:{y // 2 * 2},format=rgb24", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True,
                         check=True).stdout
    return tuple(raw[:3])


def test_camera_keyframes_model_and_graph(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    p["segments"][0]["frame"] = {"mode": "auto", "keys": [
        {"t": 9, "cx": 0.9, "cy": 0.4, "zoom": 2}, {"t": 5, "cx": 0.1, "cy": 0.5, "zoom": 1}, {"t": 5.0001, "cx": 0.2},
        {"t": 999, "cx": 0.5}, {"t": "x"}, "junk"]}
    p = E.clean(p, p)
    fr = p["segments"][0]["frame"]
    assert fr["mode"] == "fill"                                    # keys replace auto framing
    assert [k["t"] for k in fr["keys"]] == [5.0, 9.0] and fr["keys"][0]["cx"] == 0.2   # sorted, de-duplicated
    assert E.frame_key_at(fr["keys"], 7.0)["zoom"] == pytest.approx(1.5)
    assert E.frame_key_at(fr["keys"], 2.0)["cx"] == 0.2 and E.frame_key_at(fr["keys"], 11.0)["cx"] == 0.9
    b = E.build(p, tmp_path / "o.mp4", run_dir=run)
    f = b["filter"]
    assert "perspective=" in f and "eval=frame" in f and "(4.0000+in/30)" in f
    assert f.count("-i") == 0 and b["cmd"].count(str(Path(p["sources"]["s1"]["path"]))) == 1   # one piece, no layout split
    # a trim keeps the keys on the same moments of the source
    q = E.apply_chat(p, {"trim_start": 2.0})
    assert q["segments"][0]["in"] == 6.0 and [k["t"] for k in q["segments"][0]["frame"]["keys"]] == [5.0, 9.0]


def test_green_screen_model_and_graph(tmp_path):
    run = _make_run(tmp_path)
    p = E.from_clip(run, "clip_01")
    adir = E.edits_dir(run) / "assets"
    adir.mkdir(parents=True)
    (adir / "gs.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    (adir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    p["pips"] = [{"asset": "gs.mp4", "in": 0, "out": 2, "start": 0, "border": 8,
                  "key": {"on": True, "color": "#0047BB", "similarity": 5, "blend": -1, "despill": True}}]
    p["images"] = [{"asset": "logo.png", "start": 0, "end": 2, "key": {"on": True, "color": "red"}},
                   {"asset": "logo.png", "start": 0, "end": 2}]
    p = E.clean(p, p)
    k = p["pips"][0]["key"]
    assert k == {"on": True, "color": "#0047BB", "similarity": 0.6, "blend": 0.0, "despill": True}
    assert p["images"][0]["key"]["color"] == "#00FF00" and not p["images"][1]["key"]["on"]
    f = E.build(p, tmp_path / "o.mp4", run_dir=run)["filter"]
    assert "chromakey=color=0x0047BB:similarity=0.6:blend=0" in f and "despill=type=blue" in f
    assert "pad=" not in f                                        # a keyed cut-out gets no border box
    assert f.count("chromakey") == 2                              # the second picture is not keyed
    assert E.chroma_filter({"on": False}) == "" and "despill" not in E.chroma_filter(p["images"][0]["key"])


@pytest.mark.skipif(not HAVE_FFMPEG, reason="needs ffmpeg")
def test_camera_keyframes_and_green_screen_render(tmp_path):
    run = _make_run(tmp_path, with_video=True)
    _gs_assets(run)
    base = E.from_clip(run, "clip_01")
    p = E.clean(dict(base, segments=[dict(base["segments"][0], frame={"mode": "fill", "keys": [
        {"t": 5, "cx": 0.1, "cy": 0.5, "zoom": 1}, {"t": 9, "cx": 0.9, "cy": 0.5, "zoom": 2.5}]})],
        pips=[{"asset": "gs.mp4", "in": 0, "out": 3, "start": 0, "x": 0.5, "y": 0.5, "w": 0.5, "key": {"on": True}}],
        images=[{"asset": "gs.png", "start": 0, "end": 8, "x": 0.5, "y": 0.85, "w": 0.3, "key": {"on": True}}],
        captions=dict(base["captions"], enabled=False)), base)
    out = tmp_path / "k.mp4"
    E.render(p, out, run_dir=run)
    from clipengine.util import ffprobe
    assert abs(ffprobe(out)["duration"] - 8.0) < 0.2
    # green is gone around the red square of the overlay video and around the yellow square of the picture
    assert _rgb(out, 1.0, 540, 960)[0] > 180 and _rgb(out, 1.0, 540, 960)[1] < 80        # the red square stays
    for t, x, y in ((1.0, 540 - 230, 960), (1.0, 540 - 140, 1632)):
        r, g, b = _rgb(out, t, x, y)
        assert not (g > 200 and r < 60 and b < 60), (t, x, y, (r, g, b))
    r, g, b = _rgb(out, 1.0, 540, 1632)
    assert r > 200 and g > 200 and b < 80                                                 # the yellow square stays
    # the camera follows the keys: the same frame as a static fill at the keyed framing
    for t, k in ((0.5, {"cx": 0.1, "zoom": 1}), (6.0, E.frame_key_at(p["segments"][0]["frame"]["keys"], 10.0))):
        ref = E.clean(dict(p, pips=[], images=[], segments=[dict(p["segments"][0], frame={
            "mode": "fill", "cx": k["cx"], "cy": 0.5, "zoom": k["zoom"]})]), base)
        E.render(ref, tmp_path / "ref.mp4", run_dir=run)
        for x, y in ((100, 300), (900, 1200)):                   # spots no overlay covers
            a, want = _rgb(out, t, x, y), _rgb(tmp_path / "ref.mp4", t, x, y)
            assert max(abs(i - j) for i, j in zip(a, want)) < 40, (t, x, y, a, want)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_live_voice_effects_dsp():
    """The preview's AudioWorklet maths, run in Node: pitch shifts land on the right note, robot buzzes at the
    export's 375 Hz frame rate, the noise gate pulls quiet noise down and leaves speech alone."""
    import subprocess
    fx = Path(__file__).resolve().parents[1] / "webui_static" / "editor-fx.js"
    js = r"""
const fx = require(process.argv[1]); const sr = 48000, n = sr;
const x = new Float32Array(n); for (let i = 0; i < n; i++) x[i] = 0.5 * Math.sin(2 * Math.PI * 220 * i / sr);
const run = (f, inp) => { const y = new Float32Array(n); for (let o = 0; o < n; o += 128) f.process(inp.subarray(o, o + 128), y.subarray(o, o + 128)); return y; };
const freq = y => { let c = 0; for (let i = n / 2 + 1; i < n; i++) if (y[i - 1] < 0 && y[i] >= 0) c++; return c * 2; };
const out = {};
for (const r of [0.8, 1.45, 1.8]) out[r] = freq(run(fx.makeFx('pitch', r, sr), x));
out.robot = freq(run(fx.makeFx('robot', 1, sr), x));
const nz = new Float32Array(n); for (let i = 0; i < n; i++) nz[i] = (i < n / 2 ? 0.003 : 0.3) * Math.sin(i * 0.1);
const g = run(fx.makeFx('gate', 1, sr), nz); out.quiet = Math.abs(g[n / 2 - 7]) / Math.abs(nz[n / 2 - 7]); out.loud = Math.abs(g[n - 7]) / Math.abs(nz[n - 7]);
console.log(JSON.stringify(out));
"""
    r = subprocess.run(["node", "-e", js, str(fx)], capture_output=True, text=True, check=True)
    o = json.loads(r.stdout)
    assert abs(o["0.8"] - 176) <= 4 and abs(o["1.45"] - 319) <= 4 and abs(o["1.8"] - 396) <= 4
    assert abs(o["robot"] - 375) <= 4
    assert o["quiet"] < 0.3 and o["loud"] > 0.95
