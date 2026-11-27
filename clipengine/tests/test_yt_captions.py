"""YouTube json3 captions: track pick, word parse, part slicing. No network."""
import json

from clipengine import yt_captions as Y


def _fmt(url="http://example.test/c.json3"):
    return [{"ext": "json3", "url": url}, {"ext": "vtt", "url": "http://example.test/c.vtt"}]


def test_pick_track_prefers_manual_in_spoken_language():
    info = {
        "language": "en",
        "subtitles": {"en": _fmt("http://m/en"), "live_chat": _fmt("http://m/chat")},
        "automatic_captions": {"en-orig": _fmt("http://a/en"), "es": _fmt("http://a/es")},
    }
    t = Y.pick_track(info)
    assert t["kind"] == "manual" and t["url"] == "http://m/en" and t["language"] == "en"


def test_pick_track_uses_auto_orig_when_no_manual():
    info = {"language": "hi", "subtitles": {"live_chat": _fmt()}, "automatic_captions": {
        "hi-orig": _fmt("http://a/hi"), "en": _fmt("http://a/en-translated")}}
    t = Y.pick_track(info)
    assert t["kind"] == "auto" and t["url"] == "http://a/hi" and t["language"] == "hi"


def test_pick_track_skips_translated_auto_and_empty():
    assert Y.pick_track({"automatic_captions": {"fr": _fmt(), "de": _fmt()}}) is None
    assert Y.pick_track({"subtitles": {"live_chat": _fmt()}}) is None
    assert Y.pick_track({}) is None


def test_parse_words_uses_offsets_and_drops_music_and_repeats():
    data = {"events": [
        {"tStartMs": 1000, "dDurationMs": 2000, "segs": [
            {"utf8": "Hello", "tOffsetMs": 0},
            {"utf8": " world", "tOffsetMs": 400},
            {"utf8": " [Music]", "tOffsetMs": 900},
        ]},
        # rolling auto-caption repeats the same words a moment later
        {"tStartMs": 1050, "dDurationMs": 2000, "segs": [
            {"utf8": "Hello", "tOffsetMs": 0},
            {"utf8": " world", "tOffsetMs": 400},
        ]},
        {"tStartMs": 2500, "dDurationMs": 800, "segs": [{"utf8": "there", "tOffsetMs": 0}]},
        {"segs": []},  # window marker, ignored
        {"tStartMs": 4000, "dDurationMs": 0, "segs": [{"utf8": "\n"}]},
    ]}
    words = Y.parse_words(data)
    texts = [w["word"] for w in words]
    assert texts == ["Hello", "world", "there"]
    assert words[0]["start"] == 1.0
    assert words[1]["start"] == 1.4
    assert words[2]["start"] == 2.5
    assert words[0]["end"] <= words[1]["start"]
    assert words[1]["end"] <= words[2]["start"]


def test_parse_words_interpolates_untimed_cues():
    data = {"events": [{"tStartMs": 5000, "dDurationMs": 3000, "segs": [{"utf8": "one two three"}]}]}
    words = Y.parse_words(data)
    assert [w["word"] for w in words] == ["one", "two", "three"]
    assert words[0]["start"] == 5.0
    assert words[1]["start"] == 6.0
    assert words[2]["start"] == 7.0


def test_part_transcript_shifts_times_and_rejects_thin_windows():
    words = [
        {"word": "alpha", "start": 10.0, "end": 10.3},
        {"word": "beta", "start": 10.4, "end": 10.7},
        {"word": "gamma", "start": 12.0, "end": 12.4},
        {"word": "later", "start": 80.0, "end": 80.3},
    ]
    tr = Y.part_transcript(words, offset=10.0, duration=5.0, meta={"kind": "manual", "language": "en"})
    flat = [w["word"] for s in tr["segments"] for w in s["words"]]
    assert flat == ["alpha", "beta", "gamma"]
    assert tr["segments"][0]["words"][0]["start"] == 0.0
    assert tr["model"] == "youtube-json3-manual"
    assert tr["source"] == "youtube-captions"
    assert tr["segments"][0]["words"][0]["probability"] == 1.0
    assert Y.part_transcript(words, offset=40.0, duration=5.0, meta={"kind": "auto"}) is None


def test_load_uses_cache_and_enabled_flag(tmp_path, monkeypatch):
    cache = tmp_path / "youtube-captions.json"
    payload = {"kind": "auto", "language": "en", "key": "en-orig",
               "words": [{"word": "hi", "start": 0.0, "end": 0.2}]}
    cache.write_text(json.dumps(payload))
    words, meta = Y.load({"language": "en"}, cache)
    assert [w["word"] for w in words] == ["hi"] and meta["kind"] == "auto"
    monkeypatch.setenv("CLIPENGINE_YT_CAPTIONS", "0")
    assert Y.enabled() is False
    monkeypatch.setenv("CLIPENGINE_YT_CAPTIONS", "1")
    assert Y.enabled() is True
