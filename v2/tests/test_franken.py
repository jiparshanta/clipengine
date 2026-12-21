"""franken_clip.py: request validation, storyboard resolution, the stitch graph and a mock end-to-end render."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from v2.pipeline import franken_clip as fk
from v2.pipeline.ingest import ffprobe

from ._synth import podcast, words_fixture, write_video, write_wav
from .conftest import needs

CAPS = {"tiktok": "Who called it #ai", "reels": "Who called it?", "shorts": "Who called it", "x": "Who called it?"}


def words(dur, t0=0.0):
    return [{**w, "start": w["start"] + t0, "end": w["end"] + t0} for w in words_fixture(dur)]


def req(**kw):
    d = {"topic": "The 2022 prediction that came true", "sources": [
            {"id": "a", "ref": "https://example.com/a", "start": "1:00", "end": "1:40", "label": "2022 claim"},
            {"id": "b", "ref": "https://example.com/b", "start": 0, "end": 40}],
         "receipts": [{"id": "r1", "text": "Company X triples revenue", "date": "Dec 2026", "source_name": "Example News"}]}
    d.update(kw)
    return fk.FrankenRequest.model_validate(d)


def excerpts(r):
    ex = {}
    for s in r.sources:
        a, b = float(s.start), float(s.end)
        tr = {"segments": [{"start": a, "end": b, "words": words(b - a, a)}]}
        ex[s.id] = fk.Excerpt(req=s, src=SimpleNamespace(title="", uploader=""), transcript=tr, a=a, b=b)
    return ex


def board(**kw):
    d = {"hook_headline": "He called it in 2022", "setup_clip": {"source_id": "a", "start": 0.4, "end": 20.0},
         "receipt_overlay": {"receipt_id": "r1", "seconds": 4.0},
         "payoff_clip": {"source_id": "b", "start": 1.0, "end": 24.0}, "transition_type": "whoosh",
         "pinned_comment_bait": "Who saw this coming", "caption_copy": CAPS}
    d.update(kw)
    return d


def test_request_parses_times_and_checks_ids():
    r = req()
    assert r.sources[0].start == 60.0 and r.target == 47.5
    with pytest.raises(Exception):
        req(sources=[{"id": "a", "ref": "x"}])                                       # fewer than 2
    with pytest.raises(Exception):
        req(sources=[{"id": "a", "ref": "x", "start": 10, "end": 11}, {"id": "b", "ref": "y"}])  # < 3 s
    with pytest.raises(Exception):
        req(receipts=[{"id": "a", "text": "same id as a source"}])
    with pytest.raises(Exception):
        req(min_seconds=50, max_seconds=52)


def test_resolve_snaps_to_words_and_makes_times_absolute():
    r = req()
    sb = fk.resolve(board(), r, excerpts(r), "m")
    assert sb.setup_clip.start >= 60.0 and sb.payoff_clip.start >= 0.0
    starts = {round(w["start"] - 0.05, 3) for w in words(40, 60)}      # a word start, minus a short lead-in
    ends = {round(w["end"] + 0.12, 3) for w in words(40, 60)}
    assert round(sb.setup_clip.start, 3) in starts and round(sb.setup_clip.end, 3) in ends
    assert sb.pinned_comment_bait.endswith("?")
    assert 40 <= sb.total() <= 55 and not sb.problems


def test_resolve_fixes_a_small_length_miss_by_moving_the_payoff():
    r = req()
    sb = fk.resolve(board(payoff_clip={"source_id": "b", "start": 1.0, "end": 14.0}), r, excerpts(r))
    assert 40 <= sb.total() and any("payoff end moved" in p for p in sb.problems)


@pytest.mark.parametrize("change,msg", [
    ({"setup_clip": {"source_id": "zz", "start": 0, "end": 20}}, "unknown source_id"),
    ({"setup_clip": {"source_id": "a", "start": 0, "end": 90}}, "outside its excerpt"),
    ({"setup_clip": {"source_id": "a", "start": 5, "end": 6}}, "beat is"),
    ({"receipt_overlay": {"receipt_id": "nope", "seconds": 4}}, "unknown receipt_id"),
    ({"payoff_clip": {"source_id": "b", "start": 1, "end": 4}}, "must be 40-55"),
])
def test_resolve_errors_go_to_a_repair(change, msg):
    r = req()
    with pytest.raises(ValueError, match=msg):
        fk.resolve(board(**change), r, excerpts(r))


def test_storyboard_copy_rules():
    r = req()
    with pytest.raises(Exception):
        fk.resolve(board(hook_headline=" ".join(["w"] * 13)), r, excerpts(r))
    with pytest.raises(Exception):
        fk.resolve(board(caption_copy={**CAPS, "shorts": "x" * 101}), r, excerpts(r))
    sb = fk.resolve(board(receipt_overlay={"receipt_id": "r1", "seconds": 30}), r, excerpts(r))
    assert sb.receipt_overlay.seconds == fk.RECEIPT_MAX


def test_repair_pass_uses_the_formatter(settings, tmp_path):
    r = req()

    class Fake:
        def __init__(self):
            self.calls = []

        def scorer_models(self):
            return ["scorer"]

        def formatter_models(self):
            return ["formatter"]

        def json(self, prompt, schema, models=None, temperature=0.0, **kw):
            self.calls.append(models[0])
            bad = len(self.calls) == 1
            return models[0], board(setup_clip={"source_id": "zz", "start": 0, "end": 20}) if bad else board()
    f = Fake()
    from v2.schemas import CampaignBrief
    sb = fk.make_storyboard(r, excerpts(r), CampaignBrief(campaign_id="c"), settings, tmp_path, client=f)
    assert f.calls == ["scorer", "formatter"] and sb.model == "formatter+repair"
    assert (tmp_path / "storyboard.raw.json").exists()


def test_stitch_graph_has_whoosh_at_each_seam_and_one_watermark():
    cmd = fk.stitch_cmd(["b0.mp4", "b1.mp4", "b2.mp4"], [20.0, 4.0, 23.0], "out.mp4", whoosh="w.wav",
                        watermark="wm.png", watermark_xy=(740, 120))
    g = cmd[cmd.index("-filter_complex") + 1]
    assert "concat=n=3:v=1:a=1" in g and g.count("overlay=") == 1 and "x=740:y=120" in g
    assert "adelay=19780|19780" in g and "adelay=23780|23780" in g and "normalize=0" in g
    assert "loudnorm=I=-14" in g and cmd[-3:] == ["-t", cmd[-2], "out.mp4"]
    plain = fk.stitch_cmd(["b0.mp4", "b1.mp4"], [20.0, 25.0], "o.mp4")
    pg = plain[plain.index("-filter_complex") + 1]
    assert "adelay" not in pg and "overlay" not in pg


def test_receipt_card(tmp_path):
    from PIL import Image
    png, w, h = fk.receipt_card(fk.Receipt(id="r", text="Company X triples revenue in a year", date="Dec 2026",
                                           source_name="Example News"), tmp_path / "r.png")
    assert 900 <= w <= 1000 and 150 < h < 900 and Image.open(png).size == (w, h)


@needs("ffmpeg")
@needs("ffprobe")
def test_mock_franken_renders_40_to_55_s_at_minus_14_lufs(settings, tmp_path):
    srcs = []
    for i, seed in enumerate((1, 2)):
        wav = write_wav(tmp_path / f"s{i}.wav", podcast(calm_before=5, calm_after=2, dead_air=2, seed=seed))
        mp4 = write_video(tmp_path / f"s{i}.mp4", wav, 640, 360)
        dur = ffprobe(mp4)["duration"]
        fx = tmp_path / f"s{i}.words.json"
        fx.write_text(json.dumps(words_fixture(dur)))
        srcs.append({"id": "ab"[i], "ref": str(mp4), "start": 0, "end": min(dur, 60), "transcript": str(fx)})
    r = fk.FrankenRequest.model_validate({
        "topic": "The bet that paid off", "sources": srcs, "brand": "ai_cyber_alpha", "run_id": "t1",
        "receipts": [{"id": "r1", "text": "Startup raises a big round", "date": "Dec 2026", "source_name": "Example"}]})
    res = fk.run(r, settings, mock=True)
    assert not res.errors, res.errors
    assert 40 <= res.duration <= 55
    assert res.loudness is not None and abs(res.loudness + 14) <= 1.0
    out = Path(res.video)
    assert out.exists() and ffprobe(out)["width"] == 1080
    kit = json.loads(Path(res.post_kit).read_text())
    assert kit["pinned_comment_bait"].endswith("?") and kit["brand_profile"] == "ai_cyber_alpha"
    assert json.loads((res.run_dir / "storyboard.json").read_text())["total_seconds"] == pytest.approx(res.duration, abs=1.5)
