import pytest

from v2.pipeline import ffmpeg_cmd as fc
from v2.pipeline import split_hooks as sh
from v2.pipeline.transcribe import _segments_from_words
from v2.schemas import Candidate, ClipScore


def transcript(words):
    return {"segments": _segments_from_words(words)}


WORDS = ([{"word": w, "start": 100.2 + i * 0.4, "end": 100.5 + i * 0.4} for i, w in enumerate("so um okay guys".split())]
         + [{"word": w, "start": 104 + i * 0.5, "end": 104.4 + i * 0.5} for i, w in enumerate(
            "we raised money from the wrong people".split())]
         + [{"word": w, "start": 112 + i * 0.5, "end": 112.4 + i * 0.5} for i, w in enumerate(
            "then they fired me from my own company".split())]
         + [{"word": w, "start": 125 + i * 0.5, "end": 125.4 + i * 0.5} for i, w in enumerate(
            "and I bought it back for one dollar".split())])
T = transcript(WORDS)
CAND = Candidate(id="c01_100", start=100, end=170, scout_score=1)


def score(setup=0.0, climax=25.0, payoff=30.0, loop=False):
    return ClipScore.from_gemini({"tension_score": 8.8, "setup_start": setup, "climax_start": climax,
                                  "payoff_end": payoff, "hook_headline": "Fired from his own company",
                                  "visual_proof_cues": [], "loop_possible": loop, "loop_bridge_note": "",
                                  "reasoning": "", "pinned_comment_bait": "Was he right to walk away?", "caption_copy": {"tiktok": "He walked away #startup #founder", "reels": "He walked away. #startup", "shorts": "He walked away #shorts", "x": "He walked away."}}, CAND)


def test_variant_a_is_climax_then_rewind_then_clip():
    sc = score()
    p = sh.variant_pieces("A_result_first", sc, T, hook_s=2.5, min_len=10)
    assert [x.role for x in p] == ["climax", "rewind", "body"]
    assert (p[0].src_start, p[0].src_end) == (125.0, 127.5)
    assert (p[2].src_start, p[2].src_end) == (100.0, 130.0)
    assert fc.output_duration([(x.src_start, x.src_end, x.role) for x in p]) == pytest.approx(2.5 + 1.25 + 30)


def test_variant_a_respects_brief_max_length():
    sc = score(setup=0, climax=50, payoff=62)
    p = sh.variant_pieces("A_result_first", sc, T, hook_s=2.5, min_len=10, max_len=60)
    total = fc.output_duration([(x.src_start, x.src_end, x.role) for x in p])
    assert total <= 60 + 1e-6
    assert p[2].src_start <= sc.climax_start - 3.0          # never starts the body past 3 s before the climax


def test_variant_b_is_the_plain_clip():
    p = sh.variant_pieces("B_headline", score(), T)
    assert [(x.src_start, x.src_end, x.role) for x in p] == [(100.0, 130.0, "body")]


def test_variant_c_strips_the_intro():
    p = sh.variant_pieces("C_cold_open", score(), T, min_len=10)
    assert p[0].src_start >= 103.8                           # "so um okay guys" is gone
    assert p[0].src_end == 130.0
    p2 = sh.variant_pieces("C_cold_open", score(), T, min_len=29)   # cannot cut without going under min length
    assert p2[0].src_start <= 100.3                          # keeps the clip at least min_len long


def test_loop_trim_ends_on_a_word_boundary():
    sc = score(payoff=29.5)
    end = sh.loop_end(sc, T)
    assert end <= sc.payoff_end and end == pytest.approx(125 + 7 * 0.5 + 0.4 + 0.12)
    p = sh.variant_pieces("B_headline", sc, T, loop=True)
    assert p[0].src_end == pytest.approx(end)


def test_out_words_follow_the_output_timeline():
    sc = score()
    p = sh.variant_pieces("A_result_first", sc, T, hook_s=2.5, min_len=10)
    ws = sh.out_words(p, T)
    first = ws[0]
    assert first["word"] == "and" and first["start"] == pytest.approx(0.0)   # climax hook captions first
    body_so = [w for w in ws if w["word"] == "so"][0]
    assert body_so["start"] == pytest.approx(2.5 + 1.25 + 0.2)               # after the 2x rewind
    assert all(b["start"] >= a["start"] for a, b in zip(ws, ws[1:]))


def test_safe_name():
    assert sh.safe_name("Joe Rogan / Ep #12!") == "Joe_Rogan_Ep_12"
    assert sh.safe_name("***") == "clip"
