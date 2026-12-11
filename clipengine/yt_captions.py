"""Use a YouTube caption track as the transcript when the source already has one.

yt-dlp's info.json lists official subtitles and YouTube's automatic captions.
A json3 track already carries word (or cue) times, so a long YouTube podcast
can skip a CPU Whisper pass. Missing tracks, a failed fetch, or a part with
almost no overlapping words fall back to Whisper. Off with CLIPENGINE_YT_CAPTIONS=0.

English only: only English tracks are ever picked (human en*, then en-orig, then the
plain English auto track of an English video). No English track means Whisper, which is
forced to English. A cached track in any other language is ignored and refetched.

This is original ClipEngine code. It uses the public json3 event/seg layout
that yt-dlp already exposes; no third-party caption module is copied in.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path

from .util import log, write_json

MAX_BYTES = 20_000_000
FETCH_TIMEOUT = 30
# Words closer than this, with the same text, are the rolling auto-caption
# window repeating itself; keep the first.
DEDUP_S = 0.15
SKIP_RE = re.compile(
    r"^(?:>>|__+|♪+|\[(?:music|instrumental|singing|♪+)\]|\((?:music|instrumental|singing)\))$",
    re.I,
)


def enabled() -> bool:
    return os.environ.get("CLIPENGINE_YT_CAPTIONS", "1").strip().lower() not in {"0", "false", "no", "off"}


def _base_lang(code: str) -> str:
    return (code or "").split("-")[0].lower()


def _json3_url(formats) -> str | None:
    for f in formats or []:
        if f.get("ext") == "json3" and f.get("url"):
            return f["url"]
    return None


def is_english(code: str) -> bool:
    """True for en, en-US, en-GB, en-orig, en-US-orig, eng. False for anything else, including empty."""
    return _base_lang(code) in {"en", "eng"}


def looks_english(words: list[dict], sample: int = 400) -> bool:
    """Cheap script check on caption words: reject text that is mostly non-Latin letters (Arabic, Devanagari, CJK...).

    Catches a mislabeled track or an old cache that lacks a language field. It cannot tell
    English from Spanish; the track language check does that.
    """
    letters = latin = 0
    for w in (words or [])[:sample]:
        for ch in str(w.get("word", "")):
            if ch.isalpha():
                letters += 1
                if ord(ch) < 0x250:  # Basic Latin through Latin Extended-B
                    latin += 1
    return letters == 0 or latin / letters >= 0.9


def pick_track(info: dict) -> dict | None:
    """English captions only. Never returns a non-English track, even when it is the only one.

    Order: human English subtitles (the video's own English variant first, then en, then other
    regional English), then the English auto original (`en-orig`), then, only when the video's
    spoken language is English, the plain/regional English auto key. Machine-translated auto
    tracks into English from another language are skipped: they are not a transcript.
    Returns None when there is no English track, so the caller falls back to Whisper.
    """
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat" and v}
    auto = info.get("automatic_captions") or {}
    video_lang = info.get("language") or ""

    def ranked(keys):
        # video's own variant first, then plain "en", then the rest (sorted, so the pick is stable)
        return sorted(keys, key=lambda k: (k != video_lang, k.removesuffix("-orig") != "en", k))

    def first_url(pool, keys, kind):
        for k in keys:
            url = _json3_url(pool.get(k))
            if url:
                return {"kind": kind, "key": k, "url": url, "language": "en"}
        return None

    hit = first_url(manual, ranked([k for k in manual if is_english(k)]), "manual")
    if hit:
        return hit
    hit = first_url(auto, ranked([k for k in auto if k.endswith("-orig") and is_english(k)]), "auto")
    if hit:
        return hit
    if is_english(video_lang):
        hit = first_url(auto, ranked([k for k in auto if not k.endswith("-orig") and is_english(k)]), "auto")
        if hit:
            return hit
    return None


def parse_words(data) -> list[dict]:
    """json3 events -> [{word, start, end}] in absolute seconds, first occurrence only."""
    if isinstance(data, (bytes, str)):
        data = json.loads(data)
    raw: list[dict] = []
    for ev in data.get("events") or []:
        segs = ev.get("segs") or []
        if not segs:
            continue
        t0 = (ev.get("tStartMs") or 0) / 1000.0
        dur = (ev.get("dDurationMs") or 0) / 1000.0
        timed = any("tOffsetMs" in s for s in segs)
        pieces: list[tuple[str, float]] = []
        untimed: list[str] = []
        for s in segs:
            text = (s.get("utf8") or "").replace("\n", " ")
            tokens = text.split()
            if not tokens:
                continue
            if timed:
                at = t0 + (s.get("tOffsetMs") or 0) / 1000.0
                if len(tokens) == 1:
                    pieces.append((tokens[0], at))
                else:
                    # One seg, several words: spread them across a short span.
                    span = 0.4 if dur <= 0 else min(0.8, max(0.16, dur / max(len(tokens), 1)))
                    for i, tok in enumerate(tokens):
                        pieces.append((tok, at + i * span / max(len(tokens), 1)))
            else:
                untimed.extend(tokens)
        if untimed:
            n = len(untimed)
            for i, tok in enumerate(untimed):
                pieces.append((tok, t0 + (dur * i / n if n and dur > 0 else 0.0)))
        for tok, at in pieces:
            if SKIP_RE.match(tok):
                continue
            raw.append({"word": tok, "start": round(at, 3)})
    raw.sort(key=lambda w: w["start"])
    words: list[dict] = []
    for w in raw:
        if words and w["word"].casefold() == words[-1]["word"].casefold() and w["start"] - words[-1]["start"] < DEDUP_S:
            continue
        words.append(w)
    for i, w in enumerate(words):
        nxt = words[i + 1]["start"] if i + 1 < len(words) else w["start"] + 0.45
        w["end"] = round(max(w["start"] + 0.06, min(nxt, w["start"] + 0.8)), 3)
    return words


def fetch_json3(url: str) -> dict | None:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ClipEngine; +https://github.com/jiparshanta/clipengine)"})
    try:
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            blob = r.read(MAX_BYTES + 1)
    except Exception as e:
        log(f"youtube captions: fetch failed ({e})")
        return None
    if len(blob) > MAX_BYTES:
        log("youtube captions: track larger than 20 MB, ignored")
        return None
    try:
        return json.loads(blob)
    except Exception as e:
        log(f"youtube captions: not valid json ({e})")
        return None


def load(info: dict, cache: Path) -> tuple[list[dict] | None, dict]:
    """Return (absolute words, meta). meta always has 'kind' and 'language'. Words may be None."""
    cache = Path(cache)
    if cache.exists():
        try:
            d = json.loads(cache.read_text())
            lang = d.get("language") or ""
            key = d.get("key") or ""
            # English only: a cache with a non-English (or missing) language, a non-English
            # track key, or non-Latin text is ignored and refetched.
            if (d.get("words") and d.get("kind") in {"manual", "auto"} and is_english(lang)
                    and (not key or is_english(key)) and looks_english(d["words"])):
                return d["words"], {"kind": d["kind"], "language": "en", "key": d.get("key")}
            log(f"youtube captions: ignoring cached {lang or '?'} captions ({key or 'no key'}), English only")
        except Exception:
            pass
    track = pick_track(info)
    if not track:
        return None, {"kind": "", "language": ""}
    data = fetch_json3(track["url"])
    if not data:
        return None, track
    words = parse_words(data)
    if not words:
        return None, track
    if not looks_english(words):
        log(f"youtube captions: track {track['key']} is not English text, ignored")
        return None, {"kind": "", "language": ""}
    write_json(cache, {"kind": track["kind"], "language": track["language"], "key": track["key"], "words": words})
    return words, track


def part_transcript(words: list[dict], offset: float, duration: float, meta: dict | None = None,
                    min_words: int = 3) -> dict | None:
    """Whisper-shaped transcript for one part; times are local to the part file. None if too thin."""
    meta = meta or {}
    if not is_english(meta.get("language") or ""):
        return None  # English only: never turn a non-English (or unlabeled) track into captions
    lo, hi = offset - 0.05, offset + duration
    local = []
    for w in words:
        if w["start"] < lo or w["start"] >= hi:
            continue
        start = max(0.0, w["start"] - offset)
        end = min(duration, max(start + 0.06, w.get("end", w["start"] + 0.3) - offset))
        local.append({"word": w["word"], "start": round(start, 3), "end": round(end, 3),
                      "probability": 1.0 if meta.get("kind") == "manual" else 0.9})
    if len(local) < min_words:
        return None
    segs, cur = [], []
    for w in local:
        if cur and (w["start"] - cur[-1]["end"]) > 0.8:
            segs.append(cur)
            cur = []
        cur.append(w)
    if cur:
        segs.append(cur)
    kind = meta.get("kind") or "auto"
    lang = "en"
    model = f"youtube-json3-{kind}"
    segments = []
    for s in segs:
        text = " ".join(x["word"] for x in s)
        segments.append({"start": s[0]["start"], "end": s[-1]["end"], "text": text,
                         "words": [{"word": x["word"], "start": x["start"], "end": x["end"],
                                    "probability": x["probability"]} for x in s]})
    return {"model": model, "prompt": "", "language": lang, "duration": duration,
            "segments": segments, "source": "youtube-captions"}
