"""trojan_horse.py: the pitch pack is files on disk only (clips + pitch_dm.txt); nothing is ever sent."""
import json
from pathlib import Path

import pytest

from v2.monetization import trojan_horse as th
from v2.pipeline.ingest import ffprobe
from v2.sourcing import alpha_monitor as am

from ._synth import podcast, words_fixture, write_video, write_wav
from .conftest import needs

FACTS = th.clip_facts([
    {"file": "01_a.mp4", "setup_start": 754.2, "climax_start": 770.0, "payoff_end": 790.0,
     "hook_headline": "We almost ran out of money", "reasoning": "A reversal the whole episode builds to."},
    {"file": "02_b.mp4", "setup_start": 3725.0, "climax_start": 3740.0, "payoff_end": 3760.0,
     "hook_headline": "The customer who changed it", "reasoning": ""}])


class FakeLLM:
    def __init__(self, answer):
        self.answer = answer

    def scorer_models(self):
        return ["scorer"]

    def json(self, prompt, schema, models=None, temperature=0.0, **kw):
        if isinstance(self.answer, Exception):
            raise self.answer
        return models[0], self.answer


@pytest.mark.parametrize("name,want", [("Jane Example", "jane_example"), ("  Dr. Ö'Neil & Co ", "dr_o_neil_co"),
                                       ("../../etc", "etc")])
def test_slug_is_a_safe_folder_name(name, want):
    s = th.slug(name)
    assert s == want and "/" not in s and ".." not in s


def test_slug_rejects_empty():
    with pytest.raises(ValueError):
        th.slug("!!!")


@pytest.mark.parametrize("url,ep", [
    ("https://www.youtube.com/watch?v=AAAAAAAAAAA", True),
    ("https://youtu.be/AAAAAAAAAAA", True),
    ("https://www.youtube.com/@example-channel", False),
    ("https://www.twitch.tv/videos/123", True),
    ("https://www.twitch.tv/example", False),
    ("https://example.com/podcast/feed.xml", False),
    ("https://example.com/episode-12", True),
])
def test_episode_urls(url, ep):
    assert th.is_episode_url(url) is ep


def test_latest_episode_from_a_channel_skips_live(settings):
    listing = {"entries": [{"id": "LIVE", "title": "live now", "is_live": True},
                           {"id": "EP2", "title": "Episode 2", "upload_date": "20261209"}]}
    url, title = th.latest_episode("https://www.youtube.com/@example-channel", settings,
                                   am.Fetchers(ytdlp=lambda cmd: listing))
    assert url == "https://www.youtube.com/watch?v=EP2" and title == "Episode 2"
    with pytest.raises(ValueError, match="no finished video"):
        th.latest_episode("https://www.youtube.com/@x", settings, am.Fetchers(ytdlp=lambda cmd: {"entries": []}))


def test_template_cites_every_timestamp_and_is_not_salesy():
    c = th.template_copy("Jane Example", "Ep 12", FACTS, "Prashant")
    assert th._problems(c, FACTS) == []
    assert "12:34" in c.dm and "1:02:05" in c.email_body and "two vertical clips" in c.dm
    assert "retainer" in c.dm and c.dm.rstrip().endswith("Prashant") and "Hi Jane," in c.email_body
    one = th.template_copy("Jane", "", FACTS[:1], "P")
    assert "a vertical clip" in one.dm and "It's attached" in one.dm and one.email_subject.startswith("A clip")


def test_problems_flag_missing_timestamps_links_and_hype():
    bad = th.PitchCopy(dm="Hi! These will skyrocket your views: https://example.com", email_subject="x",
                       email_body="12:34 only")
    probs = th._problems(bad, FACTS)
    assert any("does not cite clip 1" in p for p in probs) and any("1:02:05" in p for p in probs)
    assert any("skyrocket" in p for p in probs) and "contains a link" in probs


def test_write_copy_uses_good_model_copy_and_falls_back_otherwise(settings):
    good = th.template_copy("Jane", "Ep", FACTS, "P").model_dump()
    copy, model, probs = th.write_copy("Jane", "Ep", FACTS, settings, "P", client=FakeLLM(good))
    assert model == "scorer" and not probs
    hype = {**good, "dm": good["dm"] + " Guaranteed results."}
    copy, model, probs = th.write_copy("Jane", "Ep", FACTS, settings, "P", client=FakeLLM(hype))
    assert model == "template" and any("guaranteed" in p for p in probs)
    copy, model, probs = th.write_copy("Jane", "Ep", FACTS, settings, None, client=FakeLLM(RuntimeError("quota")))
    assert model == "template" and th.SENDER_PLACEHOLDER in copy.dm and probs


def test_pitch_text_says_nothing_was_sent():
    c = th.template_copy("Jane", "Ep", FACTS, "P")
    t = th.pitch_text(c, "Jane", "https://example.com/ep", "Ep", FACTS)
    assert "Nothing has been sent" in t and "01_a.mp4" in t and "Subject:" in t


@needs("ffmpeg")
@needs("ffprobe")
def test_mock_pitch_pack_writes_files_only(settings, tmp_path):
    wav = write_wav(tmp_path / "ep.wav", podcast(calm_before=8, calm_after=4, dead_air=4))
    mp4 = write_video(tmp_path / "ep.mp4", wav, 640, 360)
    fx = tmp_path / "words.json"
    fx.write_text(json.dumps(words_fixture(ffprobe(mp4)["duration"])))
    pack = th.build_pack(str(mp4), "Jane Example", settings, sender="Prashant", mock=True, transcript_fixture=str(fx))
    d = Path(pack["pack_dir"])
    assert d == settings.pitch_dir / "jane_example"
    assert pack["sent"] is False and 1 <= len(pack["clips"]) <= 3
    for c in pack["clips"]:
        assert (d / c["file"]).exists() and (d / c["file"]).with_suffix(".jpg").exists()
    txt = (d / "pitch_dm.txt").read_text()
    assert "Nothing has been sent" in txt and "Prashant" in txt
    assert json.loads((d / "pitch_pack.json").read_text())["sent"] is False
    assert not pack["copy_problems"]
