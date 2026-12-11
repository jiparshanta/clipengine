import pytest
from pydantic import ValidationError

from v2.schemas import (MAX_HEADLINE_WORDS, CampaignBrief, Candidate, ClipScore, GeminiClipScore, SourceInfo,
                        SourcePart)

CAND = Candidate(id="c01_100", start=100.0, end=175.0, scout_score=1.4)


def raw(**kw):
    d = {"tension_score": 8.4, "setup_start": 3.0, "climax_start": 31.5, "payoff_end": 58.0,
         "hook_headline": "He sold the company for nothing",
         "visual_proof_cues": [{"timestamp": 33.0, "query": "$40M exit", "overlay_type": "stat_card"}],
         "loop_possible": True, "loop_bridge_note": "last line sets up the first", "reasoning": "big reveal", "pinned_comment_bait": "Was he right to walk away?", "caption_copy": {"tiktok": "He walked away #startup #founder", "reels": "He walked away. #startup", "shorts": "He walked away #shorts", "x": "He walked away."}}
    d.update(kw)
    return d


def test_from_gemini_moves_times_to_source_timeline():
    s = ClipScore.from_gemini(raw(), CAND, "gemini-4-hydrogen")
    assert (s.setup_start, s.climax_start, s.payoff_end) == (103.0, 131.5, 158.0)
    assert s.visual_proof_cues[0].timestamp == 133.0
    assert s.duration == pytest.approx(55.0)
    assert s.model == "gemini-4-hydrogen" and s.loop_possible


@pytest.mark.parametrize("kw", [
    {"tension_score": 11},
    {"tension_score": 0.5},
    {"setup_start": 40.0},                                   # setup after climax
    {"payoff_end": 30.0},                                    # payoff before climax
    {"payoff_end": 90.0},                                    # past the window end
    {"setup_start": 30.0, "climax_start": 31.0, "payoff_end": 33.0},   # shorter than 5 s
    {"hook_headline": "   "},
    {"hook_headline": "one two three four five six seven eight"},
    {"visual_proof_cues": [{"timestamp": 70.0, "query": "x", "overlay_type": "stat_card"}]},
    {"visual_proof_cues": [{"timestamp": 33.0, "query": "x", "overlay_type": "gif"}]},
])
def test_invalid_scores_are_rejected(kw):
    with pytest.raises((ValidationError, ValueError)):
        ClipScore.from_gemini(raw(**kw), CAND)


def test_headline_word_limit_and_cleanup():
    assert MAX_HEADLINE_WORDS == 7
    s = ClipScore.from_gemini(raw(hook_headline='  "One   two three four five six seven"  '), CAND)
    assert s.hook_headline == "One two three four five six seven"


def test_small_edge_overshoot_is_clamped():
    s = ClipScore.from_gemini(raw(setup_start=-0.3, payoff_end=75.4), CAND)
    assert s.setup_start == CAND.start and s.payoff_end == CAND.end


def test_gemini_schema_converts_for_the_api():
    from google.genai import _transformers
    schema = _transformers.t_schema(None, GeminiClipScore)
    d = schema.model_dump(exclude_none=True) if hasattr(schema, "model_dump") else dict(schema)
    props = d["properties"]
    assert {"tension_score", "setup_start", "climax_start", "payoff_end", "hook_headline", "visual_proof_cues",
            "loop_bridge_note"} <= set(props)
    assert set(d["required"]) >= {"tension_score", "hook_headline", "visual_proof_cues"}


def test_campaign_brief_load_and_overrides(tmp_path):
    p = tmp_path / "campaign_brief.json"
    p.write_text('{"campaign_id": "whop_01", "niche": "tech_ai", "max_clip_seconds": 60, "unknown_field": 1}')
    b = CampaignBrief.load(p, niche="finance", campaign_id=None)
    assert (b.campaign_id, b.niche, b.max_clip_seconds) == ("whop_01", "finance", 60)
    assert CampaignBrief.load(None, campaign_id="x").campaign_id == "x"
    with pytest.raises(ValidationError):
        CampaignBrief(min_clip_seconds=60, max_clip_seconds=30)


def test_source_part_lookup():
    src = SourceInfo(ref="x", kind="file", workdir="/tmp", parts=[SourcePart(path="a.mp4", offset=0, duration=100),
                                                                  SourcePart(path="b.mp4", offset=500, duration=90)])
    assert src.part_for(10, 80).path == "a.mp4"
    assert src.part_for(510, 589).path == "b.mp4"
    assert src.part_for(90, 520) is None
