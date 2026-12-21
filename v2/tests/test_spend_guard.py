"""Every v2 Gemini call goes through the spending cap in clipengine/llm.py (fake client, nothing sent anywhere)."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from clipengine import llm as L
from v2.monetization import trojan_horse as th
from v2.pipeline import llm as textllm
from v2.pipeline import score_multimodal as sm
from v2.schemas import CampaignBrief, Candidate, SourceInfo

from .test_score_multimodal import CAND, TRANSCRIPT, good


class Models:
    """Fake generate_content: answers `good()` with optional usage metadata, can be slow, counts calls in flight."""

    def __init__(self, usage=None, delay=0.0):
        self.calls, self.usage, self.delay = [], usage, delay
        self.in_flight = self.max_in_flight = 0
        self.lock = threading.Lock()

    def generate_content(self, model, contents, config):
        with self.lock:
            self.calls.append((model, config))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        time.sleep(self.delay)
        with self.lock:
            self.in_flight -= 1
        return SimpleNamespace(parsed=None, text=json.dumps(good()), usage_metadata=self.usage)


def usage(prompt, out, thoughts=0, audio=0):
    details = [SimpleNamespace(modality="MediaModality.AUDIO", token_count=audio),
               SimpleNamespace(modality="MediaModality.TEXT", token_count=prompt - audio)]
    return SimpleNamespace(prompt_token_count=prompt, candidates_token_count=out, thoughts_token_count=thoughts,
                           prompt_tokens_details=details)


@pytest.fixture()
def ctx(tmp_path):
    src = SourceInfo(ref="pod.mp4", kind="file", workdir=str(tmp_path), wav=str(tmp_path / "pod.wav"),
                     audio_only=True, title="Founder story")
    return sm.ScoringContext(src=src, brief=CampaignBrief(campaign_id="c1", niche="startups"),
                             transcripts={CAND.id: TRANSCRIPT})


def gemini(settings, monkeypatch, models, budget="5", fallbacks=None):
    monkeypatch.setattr(sm.time, "sleep", lambda s: None)
    if budget is None:
        monkeypatch.delenv("CLIPENGINE_BUDGET_USD", raising=False)
    else:
        monkeypatch.setenv("CLIPENGINE_BUDGET_USD", budget)
    settings.gemini_api_key = "test-key"
    if fallbacks is not None:
        settings.scorer_fallbacks = fallbacks
    s = sm.GeminiScorer(settings)
    s.client = SimpleNamespace(models=models, files=None)
    return s


def proxies(tmp_path, *cands):
    d = tmp_path / "scores"
    (d / "proxies").mkdir(parents=True, exist_ok=True)
    for c in cands:
        (d / "proxies" / f"{c.id}.wav").write_bytes(b"RIFF0000WAVE")
    return d


def test_flash_lite_is_the_default_and_answers_are_capped_in_length(settings):
    assert settings.scorer_model == "gemini-3.5-flash-lite" and settings.scorer_fallbacks == ["gemini-3.1-flash-lite"]
    assert settings.formatter_model == "gemini-3.5-flash-lite"
    assert all("flash-lite" in m for m in [settings.scorer_model, *settings.scorer_fallbacks,
                                           settings.formatter_model, *settings.formatter_fallbacks])
    assert settings.max_output_tokens == 8192


def test_a_key_without_a_budget_makes_no_paid_calls(settings, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    from v2.config import Settings
    s = Settings()
    assert s.use_mock and "CLIPENGINE_BUDGET_USD" in s.mock_reason
    assert isinstance(sm.make_scorer(s), sm.MockScorer) and textllm.make(s) is None
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "10")
    assert not Settings().use_mock


def test_a_call_over_the_cap_is_refused_and_nothing_is_sent(settings, monkeypatch, ctx, tmp_path):
    m = Models()
    s = gemini(settings, monkeypatch, m, budget="0.001")       # far less than one worst-case call
    with pytest.raises(L.BudgetExceeded, match="cap"):
        s.score(CAND, ctx, proxies(tmp_path, CAND))
    assert m.calls == [] and not (tmp_path / "spend.json").exists()


def test_no_budget_refuses_without_trying_every_fallback(settings, monkeypatch, ctx, tmp_path):
    m = Models()
    s = gemini(settings, monkeypatch, m, budget=None)
    with pytest.raises(L.BudgetExceeded, match="CLIPENGINE_BUDGET_USD"):
        s.score(CAND, ctx, proxies(tmp_path, CAND))
    assert m.calls == []


def test_the_cap_moves_a_dear_model_to_a_cheaper_fallback(settings, monkeypatch, ctx, tmp_path):
    m = Models()
    settings.scorer_model = "gemini-4-hydrogen"                 # opt-in dear model: ~$0.07 worst case here
    s = gemini(settings, monkeypatch, m, budget="0.03", fallbacks=["gemini-3.1-flash-lite"])
    r = s.score(CAND, ctx, proxies(tmp_path, CAND))
    assert [c[0] for c in m.calls] == ["gemini-3.1-flash-lite"] and r.model == "gemini-3.1-flash-lite"
    assert m.calls[0][1].max_output_tokens == 8192


def test_real_cost_is_recorded_from_usage_metadata(settings, monkeypatch, ctx, tmp_path):
    m = Models(usage=usage(prompt=3_000, out=400, thoughts=100, audio=2_400))
    s = gemini(settings, monkeypatch, m)
    s.score(CAND, ctx, proxies(tmp_path, CAND))
    want = L.cost("gemini-3.5-flash-lite", 3_000, 500, audio_in=2_400)
    assert L.spent() == pytest.approx(want)
    call = L.load_spend()["calls"][-1]
    assert call["audio_in"] == 2_400 and call["purpose"].startswith("v2 score")


def test_no_usage_metadata_records_the_estimate(settings, monkeypatch, ctx, tmp_path):
    s = gemini(settings, monkeypatch, Models(usage=None))
    s.score(CAND, ctx, proxies(tmp_path, CAND))
    rec = L.load_spend()["calls"][-1]
    media, audio = s.media_tokens(CAND.duration, "audio/wav")
    assert rec["audio_in"] == audio == media and rec["in"] > media and L.spent() > 0


def test_score_all_falls_back_to_the_free_scorer_when_the_cap_is_hit(settings, monkeypatch, ctx, tmp_path, caplog):
    second = Candidate(id="c02_200", start=200, end=270, scout_score=0.8)
    ctx.transcripts[second.id] = {"segments": []}
    # the first answer reports a big prompt, which uses most of the cap; the second call can no longer fit
    m = Models(usage=usage(prompt=130_000, out=200))
    s = gemini(settings, monkeypatch, m, budget="0.06", fallbacks=[])
    settings.gemini_concurrency = 1
    proxies(tmp_path, CAND, second)
    res = sm.score_all([CAND, second], ctx, settings, tmp_path, scorer=s)
    assert [r.model for r in res] == ["gemini-3.5-flash-lite", "mock"] and len(m.calls) == 1
    assert res[1].score is not None and L.spent() <= 0.06
    assert any("spending cap" in r.message and "free offline scorer" in r.message for r in caplog.records)


def test_parallel_windows_cannot_pass_the_cap_together(settings, monkeypatch, ctx, tmp_path):
    cands = [Candidate(id=f"c{i:02d}_{i * 100}", start=i * 100, end=i * 100 + 70, scout_score=1.0) for i in range(1, 7)]
    for c in cands:
        ctx.transcripts[c.id] = TRANSCRIPT
    m = Models(usage=usage(prompt=1_000, out=8192), delay=0.05)   # each call really costs its worst case
    s = gemini(settings, monkeypatch, m, budget="0.05", fallbacks=[])
    settings.gemini_concurrency = 4
    proxies(tmp_path, *cands)
    res = sm.score_all(cands, ctx, settings, tmp_path, scorer=s)
    assert m.max_in_flight <= 2 and L.spent() <= 0.05
    assert len(res) == 6 and all(r.score is not None for r in res)    # the rest went to the free scorer


def test_text_stages_go_through_the_cap_and_fall_back(settings, monkeypatch):
    m = Models()
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.0001")
    settings.gemini_api_key = "test-key"
    t = textllm.TextLLM(settings, client=SimpleNamespace(models=m, files=None))
    with pytest.raises(textllm.BudgetExceeded):
        t.json("translate this", dict, models=t.scorer_models())
    assert m.calls == []
    copy, model, probs = th.write_copy("Jane", "Ep", [], settings, "P", client=t)   # pitch DM: the template
    assert model == "template" and probs and "BudgetExceeded" in probs[0]


def test_storyboard_falls_back_to_the_free_one(settings, tmp_path):
    from .test_franken import excerpts, req
    from v2.pipeline import franken_clip as fk

    class Capped:
        def scorer_models(self):
            return ["gemini-3.5-flash-lite"]

        def json(self, *a, **kw):
            raise textllm.BudgetExceeded("budget cap $1.00 reached")
    r = req()
    sb = fk.make_storyboard(r, excerpts(r), CampaignBrief(campaign_id="c"), settings, tmp_path, client=Capped())
    assert sb.model == "mock" and not (tmp_path / "storyboard.raw.json").exists()
