"""Word-level transcription with faster-whisper (CPU int8), cached per part.

Output follows the OpenShorts transcript shape so its caption renderer
(subtitles.generate_ass) can be reused unchanged:
  {"language", "duration", "segments": [{"start","end","text","words":[{"word","start","end","probability"}]}]}
Times are local to the part file.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import numpy as np

from .util import log, write_json

PROMPT = "Hello, and welcome to the show. Today, we're talking about something important! Are you ready? Let's begin."


def load_audio(path: str, sr: int = 16000) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.float32)


def transcribe(path: str, cache: Path, model_name: str = "small.en", language: str | None = "en",
               audio: np.ndarray | None = None, vocab: str = "") -> dict:
    """vocab: names/brands (video title, brief brand) appended to the prompt so whisper spells them right.

    English only: language is always forced to "en" (a multilingual model would otherwise auto-detect
    and could caption in Arabic, Hindi...). A cached transcript whose language is not English is redone.
    """
    if (language or "").split("-")[0].lower() != "en":
        log(f"transcribe: language {language or 'auto'!r} overridden, captions are English only")
        language = "en"
    cache = Path(cache)
    prompt = PROMPT + (f" Names: {vocab.strip()}." if vocab.strip() else "")
    if cache.exists():
        d = json.loads(cache.read_text())
        if d.get("model") == model_name and d.get("prompt", PROMPT) == prompt:
            if (d.get("language") or "").split("-")[0].lower() == "en":
                log(f"transcript cache hit ({cache.name})")
                return d
            log(f"transcript cache ignored ({cache.name}): language {d.get('language') or '?'} is not English")
    from faster_whisper import WhisperModel
    import ctranslate2
    ctranslate2.set_random_seed(42)  # temperature fallback samples: keep runs reproducible

    threads = int(os.environ.get("WHISPER_THREADS", str(os.cpu_count() or 4)))
    model = WhisperModel(model_name, device="cpu", compute_type="int8", cpu_threads=threads)
    if audio is None:
        audio = load_audio(path)
    total = len(audio) / 16000.0
    segs_iter, info = model.transcribe(audio, word_timestamps=True, vad_filter=True, beam_size=1,
                                       language=language, initial_prompt=prompt, hotwords=(vocab.strip() or None),
                                       condition_on_previous_text=False)
    segments = []
    last_pct = -10
    for s in segs_iter:
        words = [{"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3),
                  "probability": round(w.probability, 3)} for w in (s.words or []) if w.word.strip()]
        segments.append({"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip(), "words": words})
        pct = int(100 * s.end / max(total, 1))
        if pct >= last_pct + 10:
            log(f"  transcribe {pct}%")
            last_pct = pct
    d = {"model": model_name, "prompt": prompt, "language": info.language, "duration": total, "segments": segments}
    write_json(cache, d)
    return d


def flat_words(transcript: dict) -> list[dict]:
    out = []
    for s in transcript.get("segments", []):
        for w in s.get("words", []):
            t = w["word"].strip()
            if t:
                out.append({"word": t, "raw": w["word"], "start": float(w["start"]), "end": float(w["end"]), "p": w.get("probability", 1.0)})
    return out
