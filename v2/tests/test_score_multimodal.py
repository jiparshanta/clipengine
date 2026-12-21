import json
from types import SimpleNamespace

import pytest
from google.genai import errors

from v2.pipeline import score_multimodal as sm
from v2.pipeline.transcribe import _segments_from_words
from v2.schemas import CampaignBrief, Candidate, SourceInfo

CAND = Candidate(id="c01_100", start=100, end=170, scout_score=1.2, reasons=["fast back-and-forth"])
WORDS = [{"word": w, "start": 101 + i * 0.5, "end": 101.4 + i * 0.5}
         for i, w in enumerate("we raised money then they fired me from my own company and I bought it back".split())]
TRANSCRIPT = {"segments": _segments_from_words(WORDS)}


def good(**kw):
    d = {"tension_score": 8.7, "setup_start": 0.5, "climax_start": 4.5, "payoff_end": 40.0,
         "hook_headline": "They fired me from my company",
         "visual_proof_cues": [{"timestamp": 5.0, "query": "fired by the board", "overlay_type": "headline_card"}],
         "loop_possible": False, "loop_bridge_note": "", "reasoning": "betrayal then comeback", "pinned_comment_bait": "Was he right to walk away?", "caption_copy": {"tiktok": "He walked away #startup #founder", "reels": "He walked away. #startup", "shorts": "He walked away #shorts", "x": "He walked away."}}
    d.update(kw)
    return d


class FakeModels:
    def __init__(self, script):
        self.script = list(script)     # items: dict -> JSON answer, Exception -> raised
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append((model, contents, config))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(parsed=None, text="```json\n" + json.dumps(item) + "\n```")


def api_error(code, msg="x"):
    return errors.APIError(code, {"error": {"code": code, "message": msg, "status": "X"}})


@pytest.fixture()
def ctx(tmp_path):
    src = SourceInfo(ref="pod.mp4", kind="file", workdir=str(tmp_path), wav=str(tmp_path / "pod.wav"),
                     audio_only=True, title="Founder story")
    brief = CampaignBrief(campaign_id="whop_01", niche="startups", banned_words=["crypto"], talent=["Dana"])
    return sm.ScoringContext(src=src, brief=brief, transcripts={CAND.id: TRANSCRIPT},
                             retention_notes="- A result-first beat B headline on 3-second hold (70% vs 55%).")


def scorer(settings, monkeypatch, script, budget_usd="5"):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", budget_usd)
    settings.gemini_api_key = "test-key"
    s = sm.GeminiScorer(settings)
    s.client = SimpleNamespace(models=FakeModels(script), files=None)
    return s


def cache_dir(tmp_path):
    d = tmp_path / "scores"
    (d / "proxies").mkdir(parents=True)
    (d / "proxies" / f"{CAND.id}.wav").write_bytes(b"RIFF0000WAVE")   # proxy already cut
    return d


def test_prompt_carries_brief_scout_reasons_transcript_and_retention(ctx):
    p = sm.build_prompt(CAND, ctx)
    for needle in ("whop_01", "startups", "fast back-and-forth", "crypto", "Dana", "70% vs 55%", "fired me",
                   "tension_score", "visual_proof_cues", "loop_bridge_note"):
        assert needle in p


def test_scores_validate_to_the_source_timeline_and_are_cached(settings, monkeypatch, ctx, tmp_path):
    s = scorer(settings, monkeypatch, [good()])
    d = cache_dir(tmp_path)
    r = s.score(CAND, ctx, d)
    assert r.kept and r.model == "gemini-3.5-flash-lite"
    assert (r.score.setup_start, r.score.climax_start, r.score.payoff_end) == (100.5, 104.5, 140.0)
    call_model, contents, cfg = s.client.models.calls[0]
    assert cfg.response_schema is sm.GeminiClipScore and cfg.response_mime_type == "application/json"
    assert contents[0].inline_data.mime_type == "audio/wav"           # media first, then the prompt
    r2 = s.score(CAND, ctx, d)                                         # second call: from the cache, no API call
    assert len(s.client.models.calls) == 1 and r2.score == r.score


def test_missing_model_falls_back_and_rate_limits_retry(settings, monkeypatch, ctx, tmp_path):
    s = scorer(settings, monkeypatch, [api_error(404, "models/gemini-3.5-flash-lite is not found"), api_error(429),
                                       good()])
    r = s.score(CAND, ctx, cache_dir(tmp_path))
    models = [c[0] for c in s.client.models.calls]
    assert models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.1-flash-lite"]
    assert r.model == "gemini-3.1-flash-lite" and "gemini-3.5-flash-lite" in s._dead_models


def test_invalid_answer_is_repaired_by_the_formatter_model(settings, monkeypatch, ctx, tmp_path):
    bad = good(hook_headline="this headline is far too long to be used here", payoff_end=99.0)
    s = scorer(settings, monkeypatch, [bad, good()])
    r = s.score(CAND, ctx, cache_dir(tmp_path))
    assert r.score is not None and r.model.endswith("+repair")
    assert s.client.models.calls[1][0] == "gemini-3.5-flash-lite"


def test_unrepairable_answer_is_dropped_not_raised(settings, monkeypatch, ctx, tmp_path):
    s = scorer(settings, monkeypatch, [good(climax_start=50, setup_start=60), good(climax_start=50, setup_start=60)])
    r = s.score(CAND, ctx, cache_dir(tmp_path))
    assert r.score is None and not r.kept and "repair" in r.error


def test_below_threshold_is_not_kept(settings, monkeypatch, ctx, tmp_path):
    r = scorer(settings, monkeypatch, [good(tension_score=7.4)]).score(CAND, ctx, cache_dir(tmp_path))
    assert r.score.tension_score == 7.4 and not r.kept


@pytest.mark.parametrize("headline", ["He made $40 million overnight", "Crypto saved the company"])
def test_invented_numbers_and_banned_words_are_replaced(settings, monkeypatch, ctx, tmp_path, headline):
    r = scorer(settings, monkeypatch, [good(hook_headline=headline)]).score(CAND, ctx, cache_dir(tmp_path))
    assert r.score.hook_headline != headline and r.score.headline_problems
    assert len(r.score.hook_headline.split()) <= 7


def test_score_all_survives_a_failing_window(settings, ctx, tmp_path):
    class Boom:
        name = "boom"

        def score(self, cand, ctx, cache_dir):
            raise RuntimeError("network down")

    res = sm.score_all([CAND], ctx, settings, tmp_path, scorer=Boom())
    assert res[0].score is None and "network down" in res[0].error
    assert json.loads((tmp_path / "scores.json").read_text())[0]["kept"] is False


def test_mock_scorer_is_valid_and_deterministic(settings, ctx, tmp_path):
    a = sm.MockScorer(settings).score(CAND, ctx, tmp_path)
    b = sm.MockScorer(settings).score(CAND, ctx, tmp_path)
    assert a.score == b.score and 1 <= a.score.tension_score <= 10
    assert a.score.duration <= ctx.brief.max_clip_seconds + 0.01


def test_retention_notes_read_only_the_guidance_section(tmp_path):
    p = tmp_path / "retention_report.md"
    p.write_text("# Retention report\n\n## Breakdown\n| a |\n\n## Scorer guidance\n\n- A beats B.\n\n## Appendix\nx\n")
    assert sm.load_retention_notes(p) == "- A beats B."
    assert sm.load_retention_notes(tmp_path / "missing.md") == ""


def test_repaired_answer_is_cached(settings, monkeypatch, ctx, tmp_path):
    bad = good(payoff_end=99.0)
    s = scorer(settings, monkeypatch, [bad, good()])
    d = cache_dir(tmp_path)
    s.score(CAND, ctx, d)
    r = s.score(CAND, ctx, d)
    assert len(s.client.models.calls) == 2 and r.model.endswith("+repair")
