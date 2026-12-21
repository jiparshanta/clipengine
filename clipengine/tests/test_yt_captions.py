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
    info = {"language": "en-US", "subtitles": {"live_chat": _fmt()}, "automatic_captions": {
        "en-orig": _fmt("http://a/en-orig"), "en": _fmt("http://a/en"), "hi": _fmt("http://a/hi")}}
    t = Y.pick_track(info)
    assert t["kind"] == "auto" and t["url"] == "http://a/en-orig" and t["language"] == "en"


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


# ---- English only (Dec 8 2026: ar-orig was picked for an English video) ----

ORIG_LANGS = ["ar", "bn", "nl", "en", "fr", "hi"]


def _many_orig(first="ar"):
    langs = [first] + [x for x in ORIG_LANGS if x != first]
    return {f"{x}-orig": _fmt(f"http://a/{x}-orig") for x in langs}


def test_pick_track_ignores_ar_orig_listed_first_and_takes_en_orig():
    auto = _many_orig("ar")
    assert next(k for k in auto if k.endswith("-orig")) == "ar-orig"
    auto.update({"en": _fmt("http://a/en"), "ar": _fmt("http://a/ar")})
    t = Y.pick_track({"language": "en-US", "subtitles": {}, "automatic_captions": auto})
    assert t["key"] == "en-orig" and t["url"] == "http://a/en-orig" and t["language"] == "en" and t["kind"] == "auto"
    # same when yt-dlp gives no language at all
    assert Y.pick_track({"automatic_captions": auto})["key"] == "en-orig"


def test_pick_track_human_english_beats_auto_and_accepts_regional():
    info = {"language": "en-US", "subtitles": {"ar": _fmt("http://m/ar"), "en-GB": _fmt("http://m/gb"), "en": _fmt("http://m/en")},
            "automatic_captions": _many_orig("ar")}
    assert Y.pick_track(info)["url"] == "http://m/en"
    info["subtitles"].pop("en")
    t = Y.pick_track(info)
    assert t["kind"] == "manual" and t["key"] == "en-GB" and t["language"] == "en"


def test_pick_track_english_auto_key_only_for_english_video():
    en_video = {"language": "en-GB", "automatic_captions": {"en": _fmt("http://a/en"), "ar": _fmt("http://a/ar")}}
    assert Y.pick_track(en_video)["url"] == "http://a/en"
    # plain "en" on a non-English video is machine translation, not a transcript
    assert Y.pick_track({"language": "ar", "automatic_captions": {"ar-orig": _fmt(), "en": _fmt()}}) is None
    # unknown spoken language and no en-orig: do not guess
    assert Y.pick_track({"automatic_captions": {"en": _fmt(), "fr-orig": _fmt()}}) is None


def test_pick_track_only_non_english_tracks_returns_none():
    info = {"language": "ar", "subtitles": {"ar": _fmt(), "fr": _fmt(), "live_chat": _fmt()},
            "automatic_captions": _many_orig("ar") | {"ar": _fmt()}}
    del info["automatic_captions"]["en-orig"]
    assert Y.pick_track(info) is None
    assert Y.pick_track({"language": "hi", "automatic_captions": {"hi-orig": _fmt()}}) is None


def test_load_falls_back_to_whisper_when_no_english_track(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(Y, "fetch_json3", lambda url: called.append(url))
    info = {"language": "ar", "automatic_captions": {"ar-orig": _fmt("http://a/ar")}}
    words, meta = Y.load(info, tmp_path / "youtube-captions.json")
    assert words is None and not meta.get("kind") and not called  # nothing fetched, caller uses whisper
    assert not (tmp_path / "youtube-captions.json").exists()


def test_load_ignores_cached_non_english_and_refetches(tmp_path, monkeypatch):
    cache = tmp_path / "youtube-captions.json"
    cache.write_text(json.dumps({"kind": "auto", "language": "ar", "key": "ar-orig",
                                 "words": [{"word": "مرحبا", "start": 0.0, "end": 0.2}]}))
    data = {"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "hello", "tOffsetMs": 0}, {"utf8": " there", "tOffsetMs": 400}]}]}
    fetched = []
    monkeypatch.setattr(Y, "fetch_json3", lambda url: fetched.append(url) or data)
    info = {"language": "en-US", "automatic_captions": _many_orig("ar")}
    words, meta = Y.load(info, cache)
    assert fetched == ["http://a/en-orig"]
    assert [w["word"] for w in words] == ["hello", "there"] and meta["language"] == "en" and meta["key"] == "en-orig"
    rewritten = json.loads(cache.read_text())
    assert rewritten["language"] == "en" and rewritten["key"] == "en-orig"
    # now the cache is English and is reused without a fetch
    fetched.clear()
    words2, _ = Y.load(info, cache)
    assert fetched == [] and [w["word"] for w in words2] == ["hello", "there"]


def test_load_ignores_cache_without_language_or_with_foreign_key_or_script(tmp_path, monkeypatch):
    monkeypatch.setattr(Y, "fetch_json3", lambda url: None)
    cache = tmp_path / "c.json"
    ok = [{"word": "hello", "start": 0.0, "end": 0.2}]
    for payload in (
        {"kind": "auto", "key": "ar-orig", "words": ok},                       # no language field
        {"kind": "auto", "language": "en", "key": "ar-orig", "words": ok},     # mislabeled key
        {"kind": "auto", "language": "en", "key": "en-orig",
         "words": [{"word": "مرحبا", "start": 0.0, "end": 0.2}] * 5},          # Arabic text under an en label
    ):
        cache.write_text(json.dumps(payload))
        assert Y.load({"language": "ar"}, cache)[0] is None


def test_part_transcript_refuses_non_english_meta():
    words = [{"word": "w%d" % i, "start": float(i), "end": i + 0.5} for i in range(6)]
    assert Y.part_transcript(words, 0.0, 10.0, {"kind": "auto", "language": "ar"}) is None
    assert Y.part_transcript(words, 0.0, 10.0, {"kind": "auto"}) is None
    assert Y.part_transcript(words, 0.0, 10.0, {"kind": "auto", "language": "en"})["language"] == "en"


def test_whisper_is_forced_to_english_and_foreign_cache_redone(tmp_path, monkeypatch):
    import sys
    import types

    import numpy as np

    from clipengine import transcribe as T

    seen = {}

    class Seg:
        start, end, text, words = 0.0, 1.0, " hello", [types.SimpleNamespace(word=" hello", start=0.0, end=0.5, probability=0.9)]

    class FakeModel:
        def __init__(self, *a, **k):
            pass

        def transcribe(self, audio, **kw):
            seen.update(kw)
            return iter([Seg()]), types.SimpleNamespace(language=kw.get("language"))

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel))
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(set_random_seed=lambda n: None))
    cache = tmp_path / "transcript-0-small.json"
    cache.write_text(json.dumps({"model": "small", "prompt": T.PROMPT, "language": "ar", "duration": 1.0,
                                 "segments": [{"start": 0, "end": 1, "text": "x", "words": []}]}))
    audio = np.zeros(16000, np.float32)
    out = T.transcribe("unused", cache, "small", language=None, audio=audio)
    assert seen["language"] == "en" and out["language"] == "en"  # auto-detect off; foreign cache not reused
    seen.clear()
    T.transcribe("unused", cache, "small", language="ar", audio=audio)  # cache is English now -> hit, no model call
    assert seen == {}
    out = T.transcribe("unused", tmp_path / "other.json", "small", language="ar", audio=audio)
    assert seen["language"] == "en"
