"""localize.py: translated subtitle tracks timed to the speaker's cadence."""
from types import SimpleNamespace

import pytest

from v2.sourcing import localize as lz


class FakeLLM:
    """Stands in for llm.TextLLM: returns queued answers and records the prompts."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def scorer_models(self):
        return ["scorer"]

    def formatter_models(self):
        return ["formatter"]

    def json(self, prompt, schema, models=None, temperature=0.0, **kw):
        self.prompts.append((prompt, models))
        return models[0], self.answers.pop(0)


def transcript():
    def words(t0, text, step=0.4):
        return [{"word": w, "start": round(t0 + i * step, 2), "end": round(t0 + i * step + 0.35, 2)}
                for i, w in enumerate(text.split())]
    s1 = words(10.0, "so we almost ran out of money in month three")
    s2 = words(15.0, "and then one customer changed everything")
    return {"segments": [{"start": 10.0, "end": s1[-1]["end"], "text": "", "words": s1},
                         {"start": 15.0, "end": s2[-1]["end"], "text": "", "words": s2}]}


@pytest.mark.parametrize("code", ["en", "es", "pt-BR", "hi", "ne"])
def test_check_lang_accepts_codes(code):
    assert lz.check_lang(code) == code


@pytest.mark.parametrize("code", ["", "English", "e", "en_US!", "../x"])
def test_check_lang_rejects_junk(code):
    with pytest.raises(ValueError):
        lz.check_lang(code)


def test_split_text_keeps_chunks_short_and_avoids_a_lonely_word():
    parts = lz.split_text("one two three four five six seven eight nine ten eleven", 20)
    assert all(len(p) <= 28 for p in parts)
    assert len(parts[-1].split()) > 1
    assert lz.split_text("short") == ["short"]
    assert lz.split_text("") == []
    assert all(len(p) <= 8 for p in lz.split_text("这是一个非常长的中文句子没有空格需要被切开", 16))


def test_source_lines_and_cues_follow_the_speech_without_overlap():
    lines = lz.source_lines(transcript(), 9.0, 20.0)
    assert [l["id"] for l in lines] == [0, 1] and lines[0]["start"] == 10.0
    tr = {0: "casi nos quedamos sin dinero en el tercer mes", 1: "y entonces un cliente lo cambió todo"}
    cues = lz.cues_for(lines, tr, max_chars=20)
    assert len(cues) >= 4
    assert cues[0].start == pytest.approx(10.0, abs=0.01)
    assert cues[-1].end <= lines[1]["end"] + 0.6
    for a, b in zip(cues, cues[1:]):
        assert a.end <= b.start + 1e-9


def test_cues_on_output_skip_rewind_and_shift_time():
    cues = [lz.Cue(10.0, 12.0, "a"), lz.Cue(20.0, 21.0, "b")]
    pieces = [(19.0, 22.0, "setup"), (19.0, 22.0, "rewind"), (10.0, 13.0, "payoff")]
    out = lz.cues_on_output(cues, pieces)
    assert [(c.text, c.start) for c in out] == [("b", 1.0), ("a", 4.5)]
    obj = SimpleNamespace(src_start=10.0, src_end=13.0, role="body")
    assert lz.cues_on_output(cues, [obj])[0].start == 0.0


def test_srt_and_ass_writers(tmp_path):
    cues = [lz.Cue(0.0, 1.25, "Hola {mundo}"), lz.Cue(3661.5, 3662.0, "fin")]
    srt = lz.write_srt(cues, tmp_path / "a.srt").read_text()
    assert "00:00:00,000 --> 00:00:01,250" in srt and "01:01:01,500" in srt
    ass = lz.write_ass(cues, tmp_path / "a.ass", {"font_color": "#FF8800", "uppercase": True}).read_text()
    assert "PlayResY: 1920" in ass and "&H000088FF" in ass
    assert "HOLA (MUNDO)" in ass and "1:01:01.50" in ass


def test_translate_uses_the_model_and_caches(settings, tmp_path):
    lines = lz.source_lines(transcript(), 9.0, 20.0)
    fake = FakeLLM({"lines": [{"id": 0, "text": "  casi   sin dinero "}, {"id": 1, "text": "un cliente lo cambió"}]})
    cache = tmp_path / "c.json"
    got = lz.translate_lines(lines, "es", settings, cache=cache, client=fake, topic="startup story")
    assert got == {0: "casi sin dinero", 1: "un cliente lo cambió"}
    assert "max_chars" in fake.prompts[0][0] and "startup story" in fake.prompts[0][0]
    again = lz.translate_lines(lines, "es", settings, cache=cache, client=FakeLLM())
    assert again == got


def test_translate_repairs_missing_ids_with_the_formatter(settings):
    lines = lz.source_lines(transcript(), 9.0, 20.0)
    fake = FakeLLM({"lines": [{"id": 0, "text": "uno"}]},
                   {"lines": [{"id": 0, "text": "uno"}, {"id": 1, "text": "dos"}]})
    assert lz.translate_lines(lines, "es", settings, client=fake) == {0: "uno", 1: "dos"}
    assert fake.prompts[1][1] == ["formatter"]


def test_translate_gives_up_when_the_repair_also_fails(settings):
    lines = lz.source_lines(transcript(), 9.0, 20.0)
    fake = FakeLLM({"lines": []}, {"lines": [{"id": 0, "text": ""}, {"id": 1, "text": "x"}]})
    with pytest.raises(ValueError):
        lz.translate_lines(lines, "es", settings, client=fake)


def test_localizer_mock_writes_both_tracks(settings, tmp_path):
    loc = lz.Localizer("de", settings, tmp_path)          # no API key: offline mock translation
    override = loc.for_clip("c01", transcript(), 9.0, 20.0, {"font_name": "Inter", "karaoke": True})
    work = tmp_path / "w"
    work.mkdir()
    ass, extra = override([(9.0, 20.0, "body")], 11.0, work, "A_raw")
    assert extra["lang"] == "de" and (work / "A_raw.de.srt").exists()
    text = (work / "A_raw.de.ass").read_text()
    assert "[de]" in text and ",Inter," in text
    assert override([(30.0, 40.0, "body")], 10.0, work, "B")[0] is None
