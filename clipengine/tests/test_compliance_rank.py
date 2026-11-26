from clipengine import compliance as K
from clipengine.candidates import nms, sentences, windows
from clipengine.rank import grounding_problems


def test_grounding_numbers_need_matching_unit_or_noun():
    t = "Right now we are like a $3 billion company. It took 14 years. We made 2 million a year."
    assert grounding_problems("This CEO built a $3B company", t) == []
    assert grounding_problems("He refused to quit for 14 years", t) == []
    assert any("50" in p for p in grounding_problems("He built a $50 million company", t))
    assert any("2-day" in p for p in grounding_problems("His 2-day company plan", t))
    # numbers from the video title don't count as grounding
    assert any("2" in p for p in grounding_problems("Built in 2 days", t, "How to build a company in 2 days"))


def test_brief_defaults_and_ranges(tmp_path):
    p = tmp_path / "b.yaml"
    p.write_text("source:\n  allowed_ranges: ['2:46:29-end', '10-20']\nclip:\n  max_seconds: 45\n")
    b = K.load_brief(str(p))
    assert b["clip"]["max_seconds"] == 45 and b["clip"]["min_seconds"] == 15
    assert K.ranges(b) == [(9989.0, None), (10.0, 20.0)]


def test_post_caption_contains_required_tags():
    b = K.load_brief(None)
    b["post"].update(required_mentions=["@brand"], required_hashtags=["#brand"], disclosure_any=["#ad"])
    cap = K.post_caption(b, "Hook")
    assert "@brand" in cap and "#brand" in cap and "#ad" in cap and cap.startswith("Hook")


def test_term_matching_is_word_bounded():
    assert K._find_terms("we discussed the casino floor", ["casino"]) == ["casino"]
    assert K._find_terms("occasionally", ["casino"]) == []


def test_sentence_windows_and_nms():
    words = []
    t = 0.0
    for i in range(60):
        w = f"word{i}" + ("." if i % 8 == 7 else "")
        words.append({"word": w, "start": t, "end": t + 0.3})
        t += 0.4
    s = sentences(words)
    assert all(x["text"].endswith(".") for x in s[:-1])
    ws = windows(s, 6, 15)
    assert ws and all(6 <= c["end"] - c["start"] <= 15 for c in ws)
    for c in ws:
        c["score"] = c["end"] - c["start"]
    picked = nms(ws, "score", 0.2)
    assert len(picked) >= 1
