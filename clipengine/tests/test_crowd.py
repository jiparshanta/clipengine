import numpy as np

from clipengine import crowd as CR
from clipengine.candidates import sentences, windows
from clipengine.rank import score_all


def _c(i, heuristic=0.5, score=None, **f):
    return {"part": 0, "start": 100.0 * i, "end": 100.0 * i + 30, "text": f"line {i}", "heuristic": heuristic,
            "score": heuristic if score is None else score, "features": f}


def test_title_overlap_counts_content_words():
    assert CR.title_overlap("Elon Musk on Mars rockets", "we talked about rockets and mars") == 2 / 4
    assert CR.title_overlap("", "anything") == 0.0
    assert CR.title_overlap("the podcast episode", "anything") == 0.0  # only stop words


def test_herd_prefers_heatmap_loud_and_early_windows():
    quiet_late = CR.herd_score({"heatmap": 0.1, "energy": 0.1}, 0.8, 0.0)
    peak_early = CR.herd_score({"heatmap": 1.0, "energy": 0.9, "chat": 0.8}, 0.05, 1.0)
    assert peak_early > quiet_late
    # position decays from 1 at 12 % of the source to 0 by 37 %
    assert CR.herd_score({}, 0.10, 0) == 0.10 and CR.herd_score({}, 0.5, 0) == 0.0


def test_annotate_sets_percentiles_and_strips_herd_from_craft():
    cands = [_c(0, 0.7, heatmap=1.0, energy=1.0), _c(1, 0.6), _c(2, 0.5, heatmap=0.2)]
    meta = CR.annotate(cands, "title", source_duration=400)
    assert meta == {"coverage": 1.0, "n": 3}
    assert cands[0]["crowd_p"] == 1.0 and min(c["crowd_p"] for c in cands) == 0.0
    # craft = heuristic minus the herd-weighted parts (0.15 heatmap + 0.08 energy)
    assert abs(cands[0]["craft"] - (0.7 - 0.15 - 0.08)) < 1e-6
    assert cands[1]["craft"] == 0.6


def test_percentile_ties_share_rank():
    assert CR._pct_rank([1, 1, 2]) == [0.25, 0.25, 1.0]
    assert CR._pct_rank([5]) == [0.5]


def test_coverage_without_heatmap_or_chat_is_scaled_down():
    assert CR.signal_coverage([{"chat": 0.4}]) == 0.75
    assert CR.signal_coverage([{"energy": 1.0}]) == 0.45


def test_penalty_grows_with_clippers_and_is_capped(monkeypatch):
    monkeypatch.delenv("CLIPENGINE_CROWD_LAMBDA", raising=False)
    assert CR.penalty(None) == 0.25
    assert CR.penalty(5) < CR.penalty(50) < CR.penalty(500) <= 0.6
    monkeypatch.setenv("CLIPENGINE_CROWD_LAMBDA", "0.4")
    assert CR.penalty(None) == 0.4


def test_deep_pool_prefers_craft_the_herd_ignores():
    a = dict(_c(0), craft=0.6, crowd_p=1.0)
    b = dict(_c(1), craft=0.5, crowd_p=0.0)
    assert CR.deep_pool([a, b], 1) == [b]


def test_portfolio_caps_sprint_moments_and_backfills():
    ranked = []
    for i in range(6):  # six crowded, strong moments
        c = _c(i, score=0.9 - i * 0.01)
        c["crowd_p"] = 0.9
        ranked.append(c)
    for i in range(6, 9):  # three quieter deep cuts
        c = _c(i, score=0.6)
        c["crowd_p"] = 0.2
        ranked.append(c)
    CR.adjust(ranked, 0.25, 1.0)
    out = CR.portfolio(ranked, 4, clippers=80)  # many clippers: only one sprint pick
    assert [c["lane"] for c in out[:4]] == ["sprint", "deep", "deep", "deep"]
    assert out[0]["score"] == 0.9 and len(out) == len(ranked)
    # not enough deep cuts: fill the rest with the next crowded moments
    out = CR.portfolio(ranked, 6, clippers=80)
    assert sum(c["lane"] == "sprint" for c in out[:6]) == 3
    # few clippers: up to half the picks may be sprint moments
    out = CR.portfolio(ranked, 4, clippers=3)
    assert sum(c["lane"] == "sprint" for c in out[:4]) == 2
    assert CR.portfolio([], 3) == []


def test_weak_crowded_moment_never_outranks_strong_clips():
    # numbers from a real run: one crowded but weak window, three stronger quiet ones
    ranked = []
    for i, (score, cp) in enumerate([(1.0, 0.38), (0.94, 0.38), (0.40, 0.82), (0.37, 0.38), (0.13, 0.1), (0.0, 0.1)]):
        c = _c(i, score=score)
        c["crowd_p"] = cp
        ranked.append(c)
    CR.adjust(ranked, 0.5, 0.45)
    out = CR.portfolio(ranked, 2, clippers=40)
    assert [c["score"] for c in out[:2]] == [1.0, 0.94]  # the 0.40 sprint is below the top-2 bar: no slot
    out = CR.portfolio(ranked, 4, clippers=40)
    assert [c["score"] for c in out[:2]] == [1.0, 0.94]  # it makes the top 4, but not at #1
    assert {c["score"] for c in out[:4]} == {1.0, 0.94, 0.40, 0.37}


def test_adjust_keeps_score_and_adds_blue_score():
    c = _c(0, score=0.8)
    c["crowd_p"] = 1.0
    CR.adjust([c], 0.3, 0.5)
    assert c["score"] == 0.8 and c["blue_score"] == 0.65


def _source(n_sent=220):
    words, t = [], 0.0
    for i in range(n_sent * 6):
        w = f"thing{i}" + ("." if i % 6 == 5 else "")
        words.append({"word": w, "start": t, "end": t + 0.3})
        t += 0.4
    return words, t


def test_score_all_reserves_deep_slots_and_reports_crowd(monkeypatch):
    monkeypatch.delenv("CLIPENGINE_CROWD", raising=False)
    words, dur = _source()
    sents = sentences(words)
    cands = windows(sents, 15, 30)
    for c in cands:
        c["part"] = 0
    n = int(dur) + 2
    sig = {"energy_z": np.zeros(n), "heatmap": np.zeros(n), "chat_z": np.zeros(n), "reaction": np.zeros(n)}
    sig["heatmap"][0:30] = 1.0      # everyone's "most replayed" spike at the start
    sig["energy_z"][0:30] = 3.0
    short, meta = score_all(cands, {0: sents}, {0: sig}, {0: words}, "thing0 thing1", shortlist=9, use_llm=False,
                            hm_max=1.0, crowd_ctx={"duration": dur, "offsets": {0: 0.0}, "clippers": 40})
    assert meta["crowd"]["coverage"] == 1.0 and meta["crowd"]["deep_slots_added"] >= 1
    assert any(c.get("deep_slot") for c in short)
    assert all("blue_score" in c and "crowd_p" in c for c in short)
    picks = CR.portfolio(short, 4, clippers=40)
    assert picks[0]["lane"] == "sprint" and picks[0]["start"] < 30
    assert sum(c["lane"] == "sprint" for c in picks[:4]) <= 1


def test_score_all_without_crowd_is_unchanged(monkeypatch):
    words, dur = _source(20)
    sents = sentences(words)
    cands = windows(sents, 15, 30)
    for c in cands:
        c["part"] = 0
    n = int(dur) + 2
    sig = {"energy_z": np.zeros(n), "heatmap": np.zeros(n), "chat_z": np.zeros(n), "reaction": np.zeros(n)}
    short, meta = score_all(cands, {0: sents}, {0: sig}, {0: words}, "t", shortlist=5, use_llm=False)
    assert "crowd" not in meta and not any("blue_score" in c for c in short)
    monkeypatch.setenv("CLIPENGINE_CROWD", "0")
    short, meta = score_all(cands, {0: sents}, {0: sig}, {0: words}, "t", shortlist=5, use_llm=False,
                            crowd_ctx={"duration": dur})
    assert "crowd" not in meta


def test_review_page_shows_lane_badge(tmp_path):
    import json
    from clipengine import review
    clip = {"path": str(tmp_path / "clip_01.mp4"), "rank": 1, "title": "Hook", "score": 0.8, "duration": 30,
            "heuristic": 0.5, "caption": "cap", "text": "t", "source_ts": "1:00", "source_start": 60,
            "compliance": {"status": "PASS", "checks": []}, "features": {},
            "crowd": {"lane": "deep", "crowd_p": 0.2, "herd": 0.1, "craft": 0.5, "blue_score": 0.75, "deep_slot": True}}
    (tmp_path / "scores.json").write_text(json.dumps({"title": "T", "clips": [clip], "brief": {"campaign": {}}}))
    page = review.build(tmp_path).read_text()
    assert "DEEP CUT" in page and "crowd 20%" in page
