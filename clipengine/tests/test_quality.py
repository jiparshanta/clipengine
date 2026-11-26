"""Step 4 quality pieces: hook rubric (no LLM needed), silence cut, caption presets in the burn."""
import subprocess

import pytest

from clipengine import rank as R


def test_parse_rubric_salvages_truncated_reply():
    raw = '{"scores": [{"i": 1, "hook": 20, "flow": 10, "value": 15, "trend": 20, "reason": "weak"}, {"i": 2, "hook": 8'
    assert [x["i"] for x in R.parse_rubric(raw)] == [1]
    assert len(R.parse_rubric('{"scores": [{"i": 1}, {"i": 2}]}')) == 2


def test_rubric_reorders_by_llm_scores(monkeypatch):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": '{"scores": [{"i": 1, "hook": 20, "flow": 10, "value": 15, "trend": 20, "reason": "vague"},'
                                           '{"i": 2, "hook": 80, "flow": 70, "value": 85, "trend": 80, "reason": "concrete"}]}'}}
    monkeypatch.setattr(R.httpx, "post", lambda *a, **k: Resp())
    opts = [{"text": "Amjad Masad explains domain knowledge", "pattern": 3.0}, {"text": "How to prompt effectively", "pattern": 1.0}]
    R.rubric_score({"text": "..."}, opts, "m")
    assert opts[0]["text"] == "How to prompt effectively"
    assert opts[0]["rubric"]["total"] == 78.8 and opts[0]["rubric"]["reason"] == "concrete"


def test_rubric_falls_back_without_llm(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(R.httpx, "post", boom)
    opts = [{"text": "a", "pattern": 0.0}, {"text": "b", "pattern": 4.0}]
    R.rubric_score({"text": "x"}, opts, "m")
    assert all(o["rubric"]["by"] == "heuristic" for o in opts) and opts[0]["text"] == "b"
    opts2 = [{"text": "c", "pattern": 1.0}]
    R.rubric_score({"text": "x"}, opts2, None)
    assert 0 <= opts2[0]["rubric"]["total"] <= 99


def test_silence_cut_removes_dead_air(tmp_path):
    from clipengine.render import silence_cut
    src = tmp_path / "s.mp4"
    # 1 s tone, 2 s silence, 1 s tone
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=320x568:r=30:d=4",
                    "-f", "lavfi", "-i", "aevalsrc='if(between(t,1,3),0,0.5*sin(2*PI*440*t))':s=48000:d=4",
                    "-shortest", "-c:v", "libx264", "-c:a", "aac", str(src)], check=True)
    info = silence_cut(src)
    if info.get("skipped"):
        pytest.skip(info["skipped"])
    assert info["cut"] > 1.2 and info["after"] < 2.8


def test_caption_preset_reaches_ass(tmp_path):
    import sys
    from clipengine.util import REPO
    sys.path.insert(0, str(REPO))
    from clipengine.render import caption_style, make_ass
    from clipengine.variants import caption_overrides
    words = [{"word": w, "start": i * 0.4, "end": i * 0.4 + 0.35} for i, w in enumerate("this is a quick caption test".split())]
    out = make_ass(words, 0, 3, tmp_path / "c.ass", caption_style(caption_overrides("hormozi")))
    txt = out.read_text()
    assert "Montserrat ExtraBold" in txt


def test_short_reason():
    r = R.short_reason("This hook is concise and creates a strong curiosity gap by promising to explain how to prompt "
                       "effectively and more. The flow is high.")
    assert len(r.split()) <= 14 and r.endswith("…") and "flow" not in r
    assert R.short_reason("Clear and concrete.") == "Clear and concrete."


def _w(text, t0=0.0, step=0.4):
    return [{"word": w, "start": t0 + i * step, "end": t0 + i * step + 0.3} for i, w in enumerate(text.split())]


def test_punch_times_pick_key_words_and_avoid_split():
    from clipengine.render import punch_filter, punch_times
    words = _w("so we made 3 million dollars and then honestly it was crazy because nobody believed us at all okay so yeah right well")
    segs = [{"t0": 0.0, "t1": 10.0, "layout": "track"}]
    ts = punch_times(words, 0.0, 10.0, segs)
    assert ts and all(b - a < 1.5 for a, b in ts)
    assert any(abs(a - 1.15) < 0.3 for a, _ in ts)        # "3" / "million" near 1.2-1.6 s
    assert all(ts[i + 1][0] - ts[i][0] >= 3.5 for i in range(len(ts) - 1))
    assert punch_times(words, 0.0, 10.0, [{"t0": 0.0, "t1": 10.0, "layout": "split"}]) == []
    f = punch_filter(ts)
    assert f.startswith("scale=") and "eval=frame" in f and f.endswith("(ih-1920)/2")
    assert punch_filter([]) is None


def test_punch_ins_render(tmp_path):
    """Real ffmpeg pass: the zoom filter must be valid and keep 1080x1920."""
    import sys
    from clipengine.util import REPO, ffprobe
    sys.path.insert(0, str(REPO))
    from clipengine.render import render
    src = tmp_path / "s.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1920x1080:r=30:d=5",
                    "-f", "lavfi", "-i", "sine=f=300:d=5", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(src)], check=True)
    words = _w("we sold 5 million copies in one crazy year honestly", 0.5, 0.45)
    r = render(str(src), 0.0, 5.0, [{"t0": 0.0, "t1": 5.0, "layout": "track", "cx": 0.5}], 1920, 1080, words,
               tmp_path / "o.mp4", None, captions=False, loudnorm=False, punch_ins=True)
    assert r["punch_ins"] and r["hook"] is None
    info = ffprobe(r["path"])
    assert info["width"] == 1080 and info["height"] == 1920


def test_rerender_by_name_targets_the_variant(tmp_path, monkeypatch):
    import json
    from clipengine import edit
    run = tmp_path / "run"
    (run / "clips").mkdir(parents=True)
    rows = []
    for v in ("A", "B"):
        rows.append({"rank": 1, "name": f"clip_01_{v}", "path": str(run / "clips" / f"clip_01_{v}.mp4"), "title": "old",
                     "text": "we sold 5 million copies", "source_start": 0, "source_end": 20, "first": {}, "hook": None,
                     "ass": None, "caption": "old", "thumb": str(run / "clips" / f"clip_01_{v}.jpg"), "compliance": {}})
    (run / "scores.json").write_text(json.dumps({"title": "t", "clips": rows, "brief": {}, "render_opts": {"hook_overlay": False}}))
    monkeypatch.setattr("clipengine.review.build", lambda d: d / "review.html")
    monkeypatch.setattr("clipengine.compliance.check_clip", lambda b, c: {"status": "PASS", "checks": []})
    monkeypatch.setattr("clipengine.compliance.report_md", lambda b, rows: "")
    row = edit.rerender(run, None, "They sold 5 million copies", name="clip_01_B.mp4")
    d = json.loads((run / "scores.json").read_text())
    assert row["name"] == "clip_01_B"
    assert [c["title"] for c in d["clips"]] == ["old", "They sold 5 million copies"]
