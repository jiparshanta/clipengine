"""Comment engineering: pinned_comment_bait and caption_copy from the scorer, and the post_kit.json beside each mp4."""
import json
from pathlib import Path

import pytest

from v2.pipeline import split_hooks
from v2.pipeline.score_multimodal import copy_problems, mock_captions
from v2.schemas import CampaignBrief, Candidate, ClipScore, SourceInfo, VariantResult

CAND = Candidate(id="c01", start=100.0, end=160.0, scout_score=1.0)


def raw(**kw):
    d = {"tension_score": 8.5, "setup_start": 1.0, "climax_start": 10.0, "payoff_end": 40.0,
         "hook_headline": "He walked away from the company", "visual_proof_cues": [], "loop_possible": False,
         "loop_bridge_note": "", "reasoning": "r", "pinned_comment_bait": "Was he right to walk away",
         "caption_copy": {"tiktok": "He walked away #startup", "reels": "He walked away.", "shorts": "He walked away #shorts",
                          "x": "He walked away."}}
    d.update(kw)
    return d


def test_bait_gets_a_question_mark_and_times_shift():
    sc = ClipScore.from_gemini(raw(), CAND, "m")
    assert sc.pinned_comment_bait == "Was he right to walk away?"
    assert sc.caption_copy.tiktok.startswith("He walked away")
    assert sc.setup_start == 101.0


@pytest.mark.parametrize("bad", [
    {"pinned_comment_bait": ""},
    {"pinned_comment_bait": " ".join(["word"] * 30)},
    {"caption_copy": {"tiktok": "a", "reels": "b", "shorts": "", "x": "d"}},
    {"caption_copy": {"tiktok": "a", "reels": "b", "shorts": "c", "x": "x" * 300}},
])
def test_bad_copy_raises_for_a_repair(bad):
    with pytest.raises(Exception):
        ClipScore.from_gemini(raw(**bad), CAND, "m")


def test_banned_words_in_copy_are_reported():
    sc = ClipScore.from_gemini(raw(pinned_comment_bait="Is crypto a scam?"), CAND, "m")
    probs = copy_problems(sc, CampaignBrief(campaign_id="c", banned_words=["scam"]))
    assert probs and "scam" in probs[0]


def test_with_tags_adds_missing_tags_within_the_limit():
    out, missing = split_hooks.with_tags("Great clip #ad", ["#ad", "@brand", "#sponsored"], 100)
    assert out == "Great clip #ad @brand #sponsored" and missing == []
    out, missing = split_hooks.with_tags("x" * 95, ["#ad", "#longtag"], 100)
    assert out.endswith("#ad") and missing == ["#longtag"]


def test_post_kit_has_headline_captions_bait_and_tags(tmp_path):
    sc = ClipScore.from_gemini(raw(), CAND, "m")
    brief = CampaignBrief(campaign_id="whop_01", required_tags=["@creator", "#ad"])
    mp4 = tmp_path / "clip_B_headline.mp4"
    res = VariantResult(kind="B_headline", path=str(mp4), duration=39.0)
    src = SourceInfo(ref="https://example.com/v", kind="url", workdir=str(tmp_path), title="Ep 1", uploader="Host")
    kit = split_hooks.post_kit(sc, brief, res, clip_id="ep1_c01", src=src, brand="founder_war_stories")
    p = split_hooks.write_post_kit(kit, mp4)
    assert p.name == "clip_B_headline.post_kit.json"
    d = json.loads(p.read_text())
    assert d["hook_headline"] == sc.hook_headline
    assert d["pinned_comment_bait"].endswith("?")
    for k in ("tiktok", "reels", "shorts", "x"):
        assert "@creator" in d["captions"][k] and "#ad" in d["captions"][k]
    assert d["source"]["start_hms"] == "1:41" and d["brand_profile"] == "founder_war_stories"


def test_mock_captions_fit_platform_limits():
    caps = mock_captions("A " * 60, CampaignBrief(campaign_id="c", niche="tech_ai"))
    assert len(caps["shorts"]) <= 100 and caps["shorts"]
