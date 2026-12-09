import pytest
"""Volume hook-format library: matching, scoring bonus, prompts, variants, ledger."""

from clipengine import bandit as B, hook_formats as HF, ledger as L, rank as R, variants as V


def test_library_has_ten_formats_and_examples():
    pats = HF.patterns()
    assert [p["id"] for p in pats] == list(HF.ORDER)
    assert len(pats) == 10
    for p in pats:
        assert p["template"] and p["reach_x"] >= 8.4 and len(p["examples"]) == 3


def test_match_hits_format_examples_and_ignores_plain_speech():
    assert HF.match("POV: Just rented my first NYC apartment")["id"] == "pov_you"
    assert HF.match("our home before & after moving in")["id"] == "before_after"
    assert HF.match("Day 16 of trading $100 with Claude")["id"] == "day_n"
    assert HF.match("If you're afraid to have a baby listen up!!")["id"] == "if_you"
    assert HF.match("Ranking Sleep Positions Tier List")["id"] == "ranking"
    assert HF.match("Every Deadlock hero ranked by pick rate")["id"] == "ranking"
    assert HF.match("I tried a $10 blowout and it wrecked my hair")["id"] == "i_did_this"
    assert HF.match("Why do people wash their hair every day?")["id"] == "why_do_people"
    assert HF.match("Why are we spraying mud on the Mercedes?")["id"] == "why_do_people"
    assert HF.match("did you know you can just skip the line")["id"] == "nobody_tells_you"
    assert HF.match("Car buying hack No one talks about")["id"] == "nobody_tells_you"
    assert HF.match("How to make a VIDEO with one photo")["id"] == "how_to"
    assert HF.match("Gift Ideas For Her Under $200,000")["id"] == "for_under"
    assert HF.match("Cheap dinner under $5 as a mom")["id"] == "for_under"
    # mid-sentence "how to" after a start should still count at a sentence boundary
    assert HF.match("Look. How to play Speed")["id"] == "how_to"
    # ordinary speech should not match
    assert HF.match("So I went to the store and then I came back") is None
    assert HF.match("Amjad Masad explains how the team stayed") is None
    # more specific format wins over a later, broader one
    assert HF.match("POV: how to survive a first NYC apartment")["id"] == "pov_you"


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("CLIPENGINE_HOOK_PATTERNS", "0")
    assert HF.enabled() is False
    assert HF.match("POV: Just rented my first apartment") is None
    assert HF.format_id("How to play Speed") == HF.NONE
    assert HF.fewshot_block() == ""
    assert HF.bonus("POV: a test") == (0.0, None)
    monkeypatch.delenv("CLIPENGINE_HOOK_PATTERNS", raising=False)
    assert HF.enabled() is True


def test_opening_bonus_raises_heuristic(monkeypatch):
    sents = [{"start": 0.0, "end": 2.0, "text": "How to play Speed with one deck."},
             {"start": 2.2, "end": 6.0, "text": "You deal the cards and go."}]
    words = [{"word": w, "start": i * 0.3, "end": i * 0.3 + 0.25}
             for i, w in enumerate("How to play Speed with one deck You deal the cards and go".split())]
    c = {"start": 0.0, "end": 6.0, "s0": 0, "s1": 1}
    sig = {k: __import__("numpy").zeros(8) for k in
           ("energy_z", "heatmap", "chat_z", "reaction", "laugh", "crowd")}
    monkeypatch.delenv("CLIPENGINE_HOOK_PATTERNS", raising=False)
    hit = R.heuristic(c, sents, sig, words, 0.0)
    monkeypatch.setenv("CLIPENGINE_HOOK_PATTERNS", "0")
    miss = R.heuristic(c, sents, sig, words, 0.0)
    assert hit["opening_format"] == "how_to" and hit["features"]["format_hit"] == 1.0
    assert "opening_format" not in miss and miss["features"]["format_hit"] == 0.0
    assert hit["heuristic"] - miss["heuristic"] == pytest.approx(HF.DEFAULT_BONUS)


def test_fewshot_prompt_lists_formats_and_examples():
    block = HF.fewshot_block()
    assert "POV: You [Relatable Situation]" in block
    assert "How To [Get the Result]" in block
    assert "Gift Ideas For Her Under $200,000" in block
    prompt = R.HOOK_PROMPT.format(names="Amjad", text="we had six months of cash", formats=block)
    assert "Prefer one of these high-performing hook formats" in prompt
    assert "{formats}" not in prompt


def test_variant_prefers_wanted_format():
    opts = [{"text": "Amjad sold 3 companies"}, {"text": "How to keep a team for six months"}]
    text, style = V.pick_hook(opts, "x", "statement", want_format="how_to")
    assert text.startswith("How to keep") and style == V.hook_style(text)
    # unknown format falls back to the style pick
    text2, style2 = V.pick_hook(opts, "x", "name+number")
    assert "Amjad sold" in text2 and style2 == "name+number"


def test_bandit_and_ledger_record_hook_format(tmp_path):
    assert "hook_format" in B.ARMS and B.DEFAULT["hook_format"] == "none"
    assert "how_to" in B.ARMS["hook_format"] and B.ARMS["hook_format"][0] == "none"
    con = L.connect(tmp_path / "l.db")
    cid = L.add_clip(con, path="/r/clips/clip_01_A.mp4", source="src", campaign="c", moment_id="m1",
                     duration=40, hook_style="question", hook_format="how_to", start_mode="picked",
                     length_mode="full", caption_style="default", context_card="none", variant_id="A")
    row = con.execute("SELECT hook_format FROM clips WHERE id=?", (cid,)).fetchone()
    assert row["hook_format"] == "how_to"
    a, b = B.suggest(con, seed=5)
    assert "hook_format" in a and a["hook_format"] in B.ARMS["hook_format"]
    assert b["hook_format"] in B.ARMS["hook_format"]


def test_existing_ledger_gains_hook_format_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE clips (id TEXT PRIMARY KEY, path TEXT, hook_style TEXT)")
    con.execute("INSERT INTO clips VALUES ('x', '/r/a.mp4', 'question')")
    con.commit()
    con.close()
    con = L.connect(path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(clips)")}
    assert "hook_format" in cols
    assert con.execute("SELECT hook_format FROM clips WHERE id='x'").fetchone()["hook_format"] is None
