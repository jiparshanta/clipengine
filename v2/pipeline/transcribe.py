"""Word-level transcripts for the candidate windows only (never the whole 6 h source).

Output is v1's transcript shape (`{"segments": [{"start","end","text","words":[...]}]}`) with times on the
SOURCE timeline, so v1's caption builder, hook grounding and compliance checks work unchanged.

* `WhisperTranscriber`: faster-whisper on CPU (int8), model loaded once and reused, cached per window.
* `NullTranscriber`: no captions (`V2_TRANSCRIBER=none`); hooks still come from Gemini.
* `FixtureTranscriber`: a JSON word list, used by the end-to-end dry-run test.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Protocol

import numpy as np

from .. import log

PROMPT = "Hello, and welcome to the show. Today, we're talking about something important! Are you ready? Let's begin."
_MODELS: dict[str, object] = {}


class Transcriber(Protocol):
    name: str

    def window(self, wav: str, wav_offset: float, start: float, end: float, cache_dir: Path) -> dict: ...


def read_wav_slice(wav: str, wav_offset: float, start: float, end: float, sr: int = 16000) -> np.ndarray:
    import soundfile as sf
    a = max(0, int(round((start - wav_offset) * sr)))
    b = max(a, int(round((end - wav_offset) * sr)))
    x, got_sr = sf.read(wav, start=a, stop=b, dtype="float32", always_2d=False)
    if got_sr != sr:
        raise ValueError(f"{wav}: expected {sr} Hz")
    return x


def shift(transcript: dict, dt: float) -> dict:
    segs = []
    for s in transcript.get("segments", []):
        segs.append({**s, "start": round(s["start"] + dt, 3), "end": round(s["end"] + dt, 3),
                     "words": [{**w, "start": round(w["start"] + dt, 3), "end": round(w["end"] + dt, 3)}
                               for w in s.get("words", [])]})
    return {**transcript, "segments": segs}


def words_between(transcript: dict, a: float, b: float) -> list[dict]:
    out = []
    for s in transcript.get("segments", []):
        for w in s.get("words", []):
            if w["end"] > a and w["start"] < b and w["word"].strip():
                out.append(w)
    return out


def text_between(transcript: dict, a: float, b: float) -> str:
    return " ".join(w["word"].strip() for w in words_between(transcript, a, b))


def timed_text(transcript: dict, a: float, b: float, origin: float | None = None) -> str:
    """Transcript lines with [mm:ss] stamps relative to `origin` (default a), for the Gemini prompt."""
    o = a if origin is None else origin
    lines = []
    for s in transcript.get("segments", []):
        if s["end"] > a and s["start"] < b:
            t = max(0.0, s["start"] - o)
            lines.append(f"[{int(t // 60):02d}:{t % 60:04.1f}] {s.get('text', '').strip()}")
    return "\n".join(lines)


class NullTranscriber:
    name = "none"

    def window(self, wav: str, wav_offset: float, start: float, end: float, cache_dir: Path) -> dict:
        return {"model": "none", "segments": []}


class FixtureTranscriber:
    """Words on the source timeline from a JSON file: [{"word","start","end"}] or a v1 transcript dict."""
    name = "fixture"

    def __init__(self, path: str | Path):
        d = json.loads(Path(path).read_text())
        if isinstance(d, list):
            d = {"segments": _segments_from_words(d)}
        self.t = d

    def window(self, wav: str, wav_offset: float, start: float, end: float, cache_dir: Path) -> dict:
        segs = [s for s in self.t.get("segments", []) if s["end"] > start and s["start"] < end]
        return {"model": "fixture", "segments": segs}


def _segments_from_words(words: list[dict], max_gap: float = 0.8, max_words: int = 14) -> list[dict]:
    segs: list[dict] = []
    for w in sorted(words, key=lambda w: w["start"]):
        w = {"word": (" " + w["word"].strip()), "start": float(w["start"]), "end": float(w["end"]),
             "probability": float(w.get("probability", 1.0))}
        if segs and w["start"] - segs[-1]["end"] <= max_gap and len(segs[-1]["words"]) < max_words:
            segs[-1]["words"].append(w)
            segs[-1]["end"] = w["end"]
        else:
            segs.append({"start": w["start"], "end": w["end"], "words": [w]})
    for s in segs:
        s["text"] = "".join(x["word"] for x in s["words"]).strip()
    return segs


class WhisperTranscriber:
    name = "whisper"

    def __init__(self, model_name: str = "small.en", vocab: str = "", language: str | None = None):
        self.model_name = model_name
        self.vocab = vocab.strip()
        self.language = language          # None = autodetect (multilingual models)

    def _model(self):
        if self.model_name not in _MODELS:
            from faster_whisper import WhisperModel
            import ctranslate2
            ctranslate2.set_random_seed(42)
            threads = int(os.environ.get("WHISPER_THREADS", str(os.cpu_count() or 4)))
            log.event(f"loading whisper {self.model_name}")
            _MODELS[self.model_name] = WhisperModel(self.model_name, device="cpu", compute_type="int8", cpu_threads=threads)
        return _MODELS[self.model_name]

    def window(self, wav: str, wav_offset: float, start: float, end: float, cache_dir: Path) -> dict:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tag = self.model_name.replace('/', '_') + (f"_{self.language}" if self.language else "")
        cache = cache_dir / f"words_{start:.1f}-{end:.1f}_{tag}.json"
        if cache.exists():
            return json.loads(cache.read_text())
        audio = read_wav_slice(wav, wav_offset, start, end)
        if len(audio) < 16000:
            return {"model": self.model_name, "segments": []}
        english = self.model_name.endswith(".en") or (self.language or "").startswith("en")
        if english:
            prompt = PROMPT + (f" Names: {self.vocab}." if self.vocab else "")
        else:   # an English priming sentence would pull a multilingual model towards English
            prompt = self.vocab or None
        segs_iter, info = self._model().transcribe(audio, word_timestamps=True, vad_filter=True, beam_size=1,
                                                   initial_prompt=prompt, hotwords=self.vocab or None,
                                                   language=self.language, condition_on_previous_text=False)
        segments = []
        for s in segs_iter:
            words = [{"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3),
                      "probability": round(w.probability, 3)} for w in (s.words or []) if w.word.strip()]
            segments.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip(), "words": words})
        d = shift({"model": self.model_name, "language": info.language, "segments": segments}, start)
        cache.write_text(json.dumps(d))
        return d


def multilingual(model_name: str) -> str:
    """The multilingual sibling of an English-only whisper model (small.en -> small)."""
    return model_name[:-3] if model_name.endswith(".en") else model_name


def make(kind: str, model_name: str = "small.en", vocab: str = "", fixture: str | None = None,
         language: str | None = None) -> Transcriber:
    if fixture:
        return FixtureTranscriber(fixture)
    if kind == "none":
        return NullTranscriber()
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        log.warn("faster-whisper is not installed: captions and hook grounding are off (pip install faster-whisper)")
        return NullTranscriber()
    return WhisperTranscriber(model_name, vocab, language)
