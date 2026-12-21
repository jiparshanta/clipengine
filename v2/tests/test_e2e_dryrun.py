"""Dry run of the whole pipeline on synthetic footage with a mocked Gemini client.

ingest (local mp4 -> 16 kHz WAV) -> audio scout -> transcripts (fixture) -> GeminiScorer (fake client, real parsing
and validation) -> proof cards -> 3 hook variants (real ffmpeg) -> compliance -> run.json + analytics.db.
Asserts every variant renders with zero ffmpeg errors."""
import json
import re
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from v2.app import analytics
from v2.pipeline import orchestrate, score_multimodal
from v2.pipeline.ingest import ffprobe
from v2.schemas import CampaignBrief

from ._synth import podcast, words_fixture, write_video, write_wav
from .conftest import needs

pytestmark = [needs("ffmpeg"), needs("ffprobe")]


class FakeGeminiModels:
    """Answers like the scorer model would: a strict JSON score for the clip it was shown."""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def generate_content(self, model, contents, config):
        prompt = contents[-1]
        dur = float(re.search(r"This clip is ([\d.]+) s long", prompt).group(1))
        with self.lock:
            self.calls.append(model)
            first = len(self.calls) == 1
        payoff = min(dur - 1.0, 29.0)
        climax = payoff - 9.0
        ans = {"tension_score": 8.9 if first else 7.6, "setup_start": 1.0, "climax_start": climax,
               "payoff_end": payoff, "hook_headline": "One customer changed everything",
               "visual_proof_cues": [{"timestamp": climax + 1.0, "query": "40 to 400 users", "overlay_type": "chart_card"},
                                     {"timestamp": 4.0, "query": "3 months building", "overlay_type": "stat_card"}],
               "loop_possible": True, "loop_bridge_note": "ends on the question the start answers",
               "reasoning": "setup, reversal, payoff", "pinned_comment_bait": "Was he right to walk away?", "caption_copy": {"tiktok": "He walked away #startup #founder", "reels": "He walked away. #startup", "shorts": "He walked away #shorts", "x": "He walked away."}}
        return SimpleNamespace(parsed=None, text=json.dumps(ans))


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("e2e")
    wav = write_wav(d / "pod.wav", podcast(calm_before=10, calm_after=6, dead_air=8))
    mp4 = write_video(d / "pod.mp4", wav)
    words = d / "words.json"
    words.write_text(json.dumps(words_fixture(ffprobe(mp4)["duration"])))
    return mp4, words


def test_dry_run_renders_three_variants_without_ffmpeg_errors(media, settings, monkeypatch):
    mp4, words = media
    settings.gemini_api_key = "test-key"
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "5")
    settings.gemini_concurrency = 1
    settings.scout_top_k = 2
    settings.x264_preset = "ultrafast"
    settings.transcriber = "none"
    fake = FakeGeminiModels()

    def make_scorer(s):
        sc = score_multimodal.GeminiScorer(s)
        sc.client = SimpleNamespace(models=fake, files=None)
        return sc

    monkeypatch.setattr(score_multimodal, "make_scorer", make_scorer)
    brief = CampaignBrief(campaign_id="e2e", niche="startups", watermark_text="@clips", min_clip_seconds=15,
                          max_clip_seconds=30)
    res = orchestrate.run(orchestrate.RunOptions(ref=str(mp4), brief=brief, run_id="e2e_run",
                                                 transcript_fixture=str(words)), settings)

    assert res.errors == []
    assert fake.calls and set(fake.calls) == {"gemini-3.5-flash-lite"}
    assert 1 <= len(res.candidates) <= 2
    for c in res.candidates:
        assert 40 <= c.duration <= 55                    # brief max 30 + 15 s headroom, snapped to turns
    rendered = [c for c in res.clips if c["rendered"]]
    assert len(rendered) == 1 and rendered[0]["tension_score"] == 8.9
    assert all(not c["rendered"] for c in res.clips if c["tension_score"] < 8.0)   # 7.5-7.99 kept, not rendered

    clip = rendered[0]
    kinds = [v["kind"] for v in clip["variants"]]
    assert kinds == ["A_result_first", "B_headline", "C_cold_open"]
    for v in clip["variants"]:
        p = Path(v["path"])
        assert p.name.endswith(f"_{v['kind']}.mp4") and p.exists()
        assert v["ffmpeg_ok"] is True and v["error"] is None, v["error"]
        info = ffprobe(p)
        assert (info["width"], info["height"]) == (1080, 1920) and info["has_audio"]
        assert abs(info["duration"] - v["duration"]) < 0.35
        assert v["duration"] <= brief.max_clip_seconds + 0.05
        assert v["compliance"]["status"] != "FAIL", v["compliance"]
        assert Path(v["thumb"]).exists()
    a, b, c = clip["variants"]
    assert a["duration"] > c["duration"] - 0.01            # A = climax hook + rewind + clip
    assert [p["role"] for p in a["pieces"]] == ["climax", "rewind", "body"]
    assert c["pieces"][0]["src_start"] >= b["pieces"][0]["src_start"]   # C starts at or after B (intro stripped)

    # -14 LUFS loudness on the delivered file
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", b["path"], "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True)
    lufs = float(re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)[-1])
    assert -15.0 <= lufs <= -13.0
    assert all(v["loudness"] is not None and abs(v["loudness"] + 14) <= 1.0 for v in clip["variants"])

    run_dir = settings.output_dir / "e2e_run"
    for f in ("source.json", "candidates.json", "scores.json", "overlay_manifest.json", "run.json", "run.log.jsonl",
              "campaign_brief.json"):
        assert (run_dir / f).exists(), f
    ov = json.loads((run_dir / "overlay_manifest.json").read_text())[clip["clip_id"]]
    assert len(ov["items"]) == 2 and all(Path(i["png"]).exists() and i["seconds"] == 2.5 for i in ov["items"])
    cmd_b = json.loads((run_dir / "clips" / "_work" / clip["clip_id"] / "B_headline.cmd.json").read_text())
    graph = cmd_b[cmd_b.index("-filter_complex") + 1]
    assert "loudnorm=I=-14" in graph and "min(t\\,3.000)" in graph      # B: 1.05x slow zoom over the first 3 s

    with analytics.connect(settings.analytics_db) as con:
        n = con.execute("SELECT COUNT(*) FROM variants v JOIN clips c ON c.clip_id = v.clip_id "
                        "WHERE c.run_id = 'e2e_run' AND v.ffmpeg_ok = 1").fetchone()[0]
    assert n == 3

    # resume: a second run reuses every stage output and does not call Gemini again
    before = len(fake.calls)
    res2 = orchestrate.run(orchestrate.RunOptions(ref=str(mp4), brief=brief, run_id="e2e_run", render=False,
                                                  transcript_fixture=str(words)), settings)
    assert len(fake.calls) == before and [c["tension_score"] for c in res2.clips] == [c["tension_score"] for c in res.clips]
