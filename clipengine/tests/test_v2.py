import numpy as np

from clipengine.ingest import restrict_windows
from clipengine.rank import bradley_terry, hook_pattern_score, hook_problems, unsupported_words
from clipengine.render import choose_hook_y


def test_bradley_terry_orders_by_wins():
    comps = [(0, 1, 1.0), (0, 2, 1.0), (1, 2, 1.0), (2, 3, 0.5), (1, 3, 1.0)]
    s = bradley_terry(4, comps)
    assert s[0] > s[1] > max(s[2], s[3])


def test_time_and_claim_words_must_be_in_clip():
    t = "We had six months of cash and everyone stayed. A year later we hit 150 million."
    assert unsupported_words("He built it in 2 days", t) == ["days"]
    assert unsupported_words("His team stayed for six months", t) == []
    assert "fired" in unsupported_words("He fired the whole team", t)


def test_hook_fragments_rejected_and_pattern_preferred():
    t = "Amjad said we reached 160 apps and 50,000 people are coding on Replit every day."
    names = ["Amjad Masad", "Replit"]
    assert any("fragment" in p for p in hook_problems("Amjad Masad 160", t, names=names))
    assert hook_problems("50,000 people are coding on Replit", t, names=names) == []
    good = hook_pattern_score("Amjad Masad reached 160 apps", names, t)
    vague = hook_pattern_score("Amjad Masad reveals his secret journey", names, t)
    assert good > vague


def test_hook_avoids_heads_and_captions():
    # a close-up whose head covers y 150-700: the hook must leave the top and stay above the captions
    segs = [{"t0": 0, "t1": 10, "layout": "track", "heads": [[300, 150, 800, 700]] * 3}]
    y, costs = choose_hook_y(segs, 900, 180)
    assert y >= 700 and y + 180 <= 1400
    # nothing on screen: default top slot
    y2, _ = choose_hook_y([{"t0": 0, "t1": 10, "layout": "fit", "heads": []}], 900, 180)
    assert y2 == 210
    assert choose_hook_y(segs, 900, 180, "top")[0] == 210


def test_hot_windows_clipped_to_allowed_ranges():
    wins = [{"start": 100, "end": 400}, {"start": 7000, "end": 7400}, {"start": 17900, "end": 18300}]
    kept, dropped = restrict_windows(wins, [(7200.0, 18000.0)], 19774)
    assert [(w["start"], w["end"]) for w in kept] == [(7200.0, 7400), (17900, 18000.0)]
    assert dropped == [wins[0]]


def test_profane_and_vague_hooks():
    from clipengine.rank import hook_problems, hook_pattern_score
    tx = "kai might have a big ass baseball man and he looked for something"
    assert any("profanity" in p for p in hook_problems("Kai might have a big ass baseball", tx, names=["Kai"]))
    assert hook_pattern_score("Kai Cenat looked for something", ["Kai Cenat"], tx) < hook_pattern_score("Kai Cenat looked for his gun", ["Kai Cenat"], tx + " his gun")
