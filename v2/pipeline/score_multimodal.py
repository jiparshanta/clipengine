"""Multimodal tension scoring with Gemini.

For each scout window the scorer cuts a small proxy clip (~480p, 24 fps, a few MB; a WAV slice for audio-only
sources) and sends it to the scorer model (`V2_SCORER_MODEL`, default `gemini-3.5-flash-lite`) with the window's
transcript, the campaign brief and any retention notes from `retention_report.md`. Gemini must answer with the
exact JSON schema in `schemas.GeminiClipScore` (structured output). The answer is validated as a `ClipScore`
(Pydantic: headline <= 7 words, setup < climax < payoff inside the window, cues inside the clip). If it does not
validate, the formatter model (`V2_FORMATTER_MODEL`, default `gemini-3.5-flash-lite`) repairs the JSON once.

Clips under `V2_TENSION_KEEP` (7.5) are discarded. With no `GEMINI_API_KEY`, no spending cap
(`CLIPENGINE_BUDGET_USD`) or `V2_MOCK_GEMINI=1` the `MockScorer` produces deterministic scores from the audio
features, so the whole pipeline runs offline.

Every Gemini call (scoring, repairs and the text stages in `llm.py`) goes through `GeminiScorer._call`, which
reserves the call's worst-case cost under the cap in `clipengine/llm.py` before sending it and records the real
cost from the answer's token counts. A model the cap refuses moves to the next (cheaper) fallback; when none fits,
`score_all` scores the remaining windows with the free `MockScorer` and says so in the log.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from clipengine import llm as budget

from .. import log
from ..config import Settings
from ..schemas import (CAPTION_LIMITS, MAX_BAIT_WORDS, MAX_HEADLINE_WORDS, CampaignBrief, CaptionCopy, Candidate,
                       ClipScore, GeminiClipScore, SourceInfo)
from . import ffmpeg_cmd as fc
from .transcribe import text_between, timed_text, words_between

PROMPT_VERSION = "v2.2"
INLINE_LIMIT = 18 * 1024 * 1024   # above this the proxy goes through the Files API
# Input tokens per second of media, a little above Google's published rates (video: 66 tokens a frame at low
# resolution, 258 otherwise, at 1 frame a second, plus 32 a second of audio). Only used to reserve the worst case
# before a call; the ledger records the real counts from the answer.
VIDEO_TOKENS_PER_S = {"low": 70, "medium": 140, "high": 270}
AUDIO_TOKENS_PER_S = 35
HARD_HEADLINE_PROBLEMS = ("invented quote", "number not in transcript", "unsupported time/claim", "profanity")

SYSTEM = """You are the senior editor of a short-form clipping agency. You watch one window of a long stream or
podcast and decide whether it contains a self-contained vertical clip that makes a viewer stop scrolling, and
exactly where that clip starts, peaks and pays off. You are strict: most windows are NOT good enough."""

RUBRIC = """Score `tension_score` from 1 to 10:
- 9-10: undeniable. A clear conflict, reveal, reversal or huge reaction with a satisfying payoff. Works with no context.
- 8: strong. Clear stakes and a payoff; a stranger would watch to the end.
- 7: decent moment but needs context, or the payoff is weak.
- 5-6: ordinary talk with a mildly interesting line.
- 1-4: filler, setup with no payoff, inside jokes, dead air, reading chat, ads/sponsor reads.
Judge from the video AND the audio: raised voices, laughter, a sudden pause, a face reacting, something shown on
screen. Penalise moments that depend on earlier context the viewer will not have."""

FIELDS = """Return JSON with these fields. ALL times are seconds from the start of THIS clip (0 = first frame you see):
- tension_score: number 1-10 (see rubric).
- setup_start: where the clip should begin: the first moment a stranger needs to follow it. Skip greetings,
  "so anyway", reading chat, dead air.
- climax_start: the peak moment (the reveal, the punchline, the outburst). Must be after setup_start.
- payoff_end: where the clip should end, right after the payoff lands (a reaction or a one-line resolution), never
  mid-sentence. Must be after climax_start. Keep payoff_end - setup_start between {min_s:.0f} and {max_s:.0f} seconds.
- hook_headline: an on-screen headline of AT MOST {max_words} words, plain words, true to what is said and shown.
  No invented quotes, numbers or claims. No clickbait that the clip does not deliver. No emojis or hashtags.
- visual_proof_cues: 0-3 moments where an on-screen card would prove or clarify a claim (a stat, a name, a price,
  a chart). Each has timestamp (seconds in this clip), query (the fact to show, from the clip itself, max 12 words)
  and overlay_type (stat_card | headline_card | logo_card | image | tweet_card | chart_card).
- loop_possible: true if the last line can flow back into the first line so the clip replays seamlessly.
- loop_bridge_note: one sentence on how to cut the loop (or "" if not possible).
- reasoning: one or two sentences on why this score.
- pinned_comment_bait: one short open-ended question (at most {max_bait} words) to pin as the first comment. Make
  it slightly polarizing so viewers take a side and argue in the replies ("Was he right to walk away?"), but it
  must be about what happens in THIS clip, must not insult any group, and must not state a fact the clip does
  not support.
- caption_copy: post captions{lang_note}, each true to the clip, no invented numbers or quotes:
  - tiktok: 1-2 punchy lines + 3-5 relevant hashtags (under 300 characters).
  - reels: 2-3 short lines + up to 5 hashtags (under 500 characters).
  - shorts: the YouTube Shorts title, under 90 characters, ending with #shorts.
  - x: one or two sentences for X, under 250 characters, at most 2 hashtags."""


@dataclass
class ScoreResult:
    candidate: Candidate
    score: ClipScore | None
    kept: bool
    error: str | None = None
    raw: dict | None = None
    model: str = ""
    seconds: float = 0.0

    def to_json(self) -> dict:
        return {"candidate": self.candidate.model_dump(), "score": self.score.model_dump() if self.score else None,
                "kept": self.kept, "error": self.error, "model": self.model, "seconds": round(self.seconds, 2)}


@dataclass
class ScoringContext:
    src: SourceInfo
    brief: CampaignBrief
    transcripts: dict[str, dict] = field(default_factory=dict)    # candidate id -> transcript (source timeline)
    retention_notes: str = ""
    features: object | None = None                               # scout AudioFeatures (MockScorer uses it)


# --------------------------------------------------------------------------- prompt
def build_prompt(cand: Candidate, ctx: ScoringContext) -> str:
    b = ctx.brief
    t = ctx.transcripts.get(cand.id) or {}
    script = timed_text(t, cand.start, cand.end) or "(no transcript: rely on the audio and video)"
    min_s = max(8.0, min(b.min_clip_seconds, cand.duration - 5))
    max_s = min(b.max_clip_seconds, cand.duration)
    parts = [SYSTEM, "",
             f"Campaign: {b.campaign_id}. Niche: {b.niche}. Platforms: {', '.join(b.platforms) or 'short-form'}.",
             f"Source: {ctx.src.title or ctx.src.ref}" + (f" by {ctx.src.uploader}" if ctx.src.uploader else ""),
             f"This clip is {cand.duration:.1f} s long. Our audio scout flagged it for: {'; '.join(cand.reasons)}."]
    if b.talent:
        parts.append("People who may appear (use these exact names if you name someone): " + ", ".join(b.talent))
    if b.banned_words:
        parts.append("Never use these words in the headline: " + ", ".join(b.banned_words))
    if b.notes:
        parts.append("Campaign notes: " + b.notes[:600])
    if ctx.retention_notes:
        parts += ["", "What has worked for this campaign so far (from posted clips' retention data):",
                  ctx.retention_notes[:2000]]
    if b.required_tags:
        parts.append("Every caption must include: " + " ".join(b.required_tags))
    lang = b.caption_language
    lang_note = f" written in {lang_name(lang)}" if lang else ""
    if lang:
        parts.append(f"Write hook_headline, pinned_comment_bait and caption_copy in {lang_name(lang)} (the clip "
                     f"itself may be in another language; it gets {lang_name(lang)} subtitles).")
    parts += ["", RUBRIC, "", FIELDS.format(min_s=min_s, max_s=max_s, max_words=MAX_HEADLINE_WORDS,
                                            max_bait=MAX_BAIT_WORDS, lang_note=lang_note), "",
              "Transcript of this clip (timestamps from the clip start; may contain errors):", script]
    return "\n".join(parts)


def prompt_hash(prompt: str, model: str) -> str:
    return hashlib.sha1(f"{PROMPT_VERSION}|{model}|{prompt}".encode()).hexdigest()[:10]


# --------------------------------------------------------------------------- headline grounding (v1 rules)
def climax_headline(transcript: dict, cand: Candidate, score: ClipScore) -> str:
    """Fallback headline: the climax sentence cut to <= 7 words."""
    ws = words_between(transcript, score.climax_start - 0.5, score.climax_start + 6)
    words = [w["word"].strip().strip('"') for w in ws][:MAX_HEADLINE_WORDS]
    h = " ".join(w for w in words if w)
    return h.rstrip(",.;:") or "Wait for the ending"


LANG_NAMES = {"en": "English", "es": "Spanish", "pt": "Portuguese", "fr": "French", "de": "German", "it": "Italian",
              "hi": "Hindi", "ne": "Nepali", "zh": "Chinese", "ja": "Japanese", "ko": "Korean", "ar": "Arabic",
              "id": "Indonesian", "tr": "Turkish", "ru": "Russian", "vi": "Vietnamese", "th": "Thai"}


def lang_name(code: str | None) -> str:
    if not code:
        return ""
    return LANG_NAMES.get(code.lower().split("-")[0], code)


def copy_problems(score: ClipScore, brief: CampaignBrief) -> list[str]:
    """Banned words in the bait or captions. They are recorded (the dashboard and post_kit.json show them) rather
    than rewritten, because a rewrite could change the meaning."""
    texts = {"pinned_comment_bait": score.pinned_comment_bait,
             **{f"caption_copy.{k}": getattr(score.caption_copy, k) for k in CAPTION_LIMITS}}
    probs = []
    for field_name, t in texts.items():
        hits = [w for w in brief.banned_words if w and re.search(rf"(?<!\w){re.escape(w)}(?!\w)", t, re.I)]
        if hits:
            probs.append(f"banned word in {field_name}: {', '.join(hits)}")
    return probs


def ground_headline(score: ClipScore, transcript: dict, brief: CampaignBrief, cand: Candidate) -> ClipScore:
    """Run v1's hook checks. Invented quotes/numbers/claims or profanity replace the headline with the climax line;
    softer notes are only recorded. With no transcript there is nothing to check against."""
    text = text_between(transcript, score.setup_start, score.payoff_end)
    if not text.strip():
        return score
    from clipengine import rank
    probs = rank.hook_problems(score.hook_headline, text, "", brief.talent)
    hard = [p for p in probs if p.startswith(HARD_HEADLINE_PROBLEMS)]
    banned = [w for w in brief.banned_words if w and w.lower() in score.hook_headline.lower()]
    if banned:
        hard.append("banned word: " + ", ".join(banned))
    if hard:
        new = climax_headline(transcript, cand, score)
        log.warn(f"{cand.id}: headline {score.hook_headline!r} replaced ({'; '.join(hard)})")
        return score.model_copy(update={"hook_headline": new, "headline_problems": probs + banned})
    return score.model_copy(update={"headline_problems": probs})


# --------------------------------------------------------------------------- proxies
def proxy_for(cand: Candidate, src: SourceInfo, out_dir: Path) -> tuple[Path, str]:
    """Small clip of the window for the model. Returns (path, mime)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if src.audio_only or not src.parts:
        out = out_dir / f"{cand.id}.wav"
        if not out.exists():
            subprocess.run(fc.wav_cmd(src.wav, str(out), cand.start - src.wav_offset, cand.end - src.wav_offset),
                           check=True, capture_output=True)
        return out, "audio/wav"
    part = src.part_for(cand.start, cand.end)
    if part is None:
        raise RuntimeError(f"{cand.id}: no downloaded video covers {cand.start:.0f}-{cand.end:.0f}s")
    out = out_dir / f"{cand.id}.mp4"
    if not out.exists():
        subprocess.run(fc.proxy_clip_cmd(part.path, str(out), cand.start - part.offset, cand.end - part.offset),
                       check=True, capture_output=True)
    return out, "video/mp4"


# --------------------------------------------------------------------------- scorers
class GeminiScorer:
    def __init__(self, settings: Settings):
        from google import genai
        from google.genai import types
        self.s = settings
        self.types = types
        self.client = genai.Client(api_key=settings.gemini_api_key,
                                   http_options=types.HttpOptions(timeout=int(settings.gemini_timeout_s * 1000)))
        self._dead_models: set[str] = set()
        self.name = settings.scorer_model

    def _media_res(self):
        m = {"low": "MEDIA_RESOLUTION_LOW", "medium": "MEDIA_RESOLUTION_MEDIUM", "high": "MEDIA_RESOLUTION_HIGH"}
        return getattr(self.types.MediaResolution, m.get(self.s.media_resolution.lower(), "MEDIA_RESOLUTION_LOW"))

    def _media_part(self, path: Path, mime: str):
        t = self.types
        if path.stat().st_size <= INLINE_LIMIT:
            return t.Part.from_bytes(data=path.read_bytes(), mime_type=mime)
        f = self.client.files.upload(file=str(path), config=t.UploadFileConfig(mime_type=mime))
        for _ in range(120):
            if f.state and f.state.name == "ACTIVE":
                break
            if f.state and f.state.name == "FAILED":
                raise RuntimeError(f"Gemini could not process {path.name}")
            time.sleep(2)
            f = self.client.files.get(name=f.name)
        return t.Part.from_uri(file_uri=f.uri, mime_type=mime)

    def media_tokens(self, seconds: float, mime: str) -> tuple[int, int]:
        """(input tokens, of which audio) for `seconds` of media, rounded up."""
        audio = int(seconds * AUDIO_TOKENS_PER_S) + 1
        if mime.startswith("audio/"):
            return audio, audio
        frames = VIDEO_TOKENS_PER_S.get(self.s.media_resolution.lower(), VIDEO_TOKENS_PER_S["high"])
        return int(seconds * frames) + 1 + audio, audio

    def _call(self, models: list[str], contents, schema, temperature: float, *, media_tokens: int = 0,
              audio_tokens: int = 0, purpose: str = ""):
        """generate_content under the spending cap, with model fallbacks and retries.

        Before each model is tried, its worst-case cost (text + media tokens in, max_output_tokens out) is reserved
        with clipengine/llm.py; the cap refusing a model moves on to the next fallback, and if every model is
        refused the BudgetExceeded is raised (nothing was sent). A missing/retired model also moves on."""
        from google.genai import errors
        t = self.types
        max_out = int(self.s.max_output_tokens)
        cfg = t.GenerateContentConfig(response_mime_type="application/json", response_schema=schema,
                                      temperature=temperature, media_resolution=self._media_res(),
                                      max_output_tokens=max_out)
        est_in = sum(len(c) for c in contents if isinstance(c, str)) // 3 + 50 + int(media_tokens)
        refused = None
        for model in [m for m in models if m not in self._dead_models]:
            try:
                with budget.reserve(model, est_in, max_out, audio_tokens):
                    resp = self._attempts(model, contents, cfg, errors)
                    if resp is None:        # model missing: next fallback
                        continue
                    self._record(model, resp, est_in, audio_tokens, purpose)
                    return model, resp
            except budget.BudgetExceeded as e:
                refused = e
                if budget.cap() <= 0:       # paid models are off altogether: no point trying the fallbacks
                    break
                log.warn(f"{model}: {e}; trying the next fallback")
        if refused is not None:
            raise refused
        raise RuntimeError(f"no Gemini model answered ({self._last_error})")

    _last_error = None

    def _fits_any(self, models: list[str], est_in: int, audio: int) -> None:
        """Raise BudgetExceeded if no model could run under the cap, so nothing is uploaded for nothing."""
        err = None
        for m in models:
            try:
                budget.check(m, est_in, int(self.s.max_output_tokens), audio)
                return
            except budget.BudgetExceeded as e:
                err = e
        if err is not None:
            raise err

    def _attempts(self, model: str, contents, cfg, errors):
        """Up to 4 tries of one model. Returns the response, or None when the model is missing/retired."""
        for attempt in range(4):
            try:
                return self.client.models.generate_content(model=model, contents=contents, config=cfg)
            except errors.APIError as e:
                self._last_error = e
                code = getattr(e, "code", 0) or 0
                if code in (404,) or (code == 400 and "model" in str(e).lower() and "not" in str(e).lower()):
                    log.warn(f"model {model} unavailable ({code}); trying the next fallback")
                    self._dead_models.add(model)
                    return None
                if code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(min(60, 4 * 2 ** attempt))
                    continue
                raise
        return None

    @staticmethod
    def _record(model: str, resp, est_in: int, est_audio: int, purpose: str) -> float:
        """Write the real cost to the shared ledger (work/spend.json) from the answer's usage metadata. With no
        usage metadata the estimate is recorded instead, so spend is never under-counted for input."""
        u = getattr(resp, "usage_metadata", None)
        t_in = getattr(u, "prompt_token_count", None) if u is not None else None
        if t_in is None:
            text = getattr(resp, "text", None) or ""
            return budget.record(model, est_in, len(text) // 3 + 1, purpose, audio_in=est_audio)
        t_out = int(getattr(u, "candidates_token_count", 0) or 0) + int(getattr(u, "thoughts_token_count", 0) or 0)
        audio = 0
        for d in getattr(u, "prompt_tokens_details", None) or []:
            if "AUDIO" in str(getattr(d, "modality", "")).upper():
                audio += int(getattr(d, "token_count", 0) or 0)
        return budget.record(model, int(t_in), t_out, purpose, audio_in=audio)

    def score(self, cand: Candidate, ctx: ScoringContext, cache_dir: Path) -> ScoreResult:
        t0 = time.time()
        prompt = build_prompt(cand, ctx)
        models = [self.s.scorer_model] + self.s.scorer_fallbacks
        cache = cache_dir / f"{cand.id}_{prompt_hash(prompt, models[0])}.json"
        if cache.exists():
            d = json.loads(cache.read_text())
            raw, model = d["raw"], d["model"]
        else:
            path, mime = proxy_for(cand, ctx.src, cache_dir / "proxies")
            media, audio = self.media_tokens(cand.duration, mime)
            self._fits_any(models, len(prompt) // 3 + 50 + media, audio)   # before any upload
            model, resp = self._call(models, [self._media_part(path, mime), prompt], GeminiClipScore, 0.3,
                                     media_tokens=media, audio_tokens=audio, purpose=f"v2 score {cand.id}")
            raw = _response_json(resp)
            cache.write_text(json.dumps({"raw": raw, "model": model, "prompt_version": PROMPT_VERSION}))
        res = self._validate(cand, raw, model, ctx, t0)
        if res.score is not None and res.model != model:   # repaired: cache the fixed answer, not the broken one
            cache.write_text(json.dumps({"raw": res.raw, "model": res.model, "prompt_version": PROMPT_VERSION}))
        return res

    def repair(self, raw: dict | str, err: str, cand: Candidate) -> dict:
        models = [self.s.formatter_model] + self.s.formatter_fallbacks
        msg = (f"This JSON failed validation. Fix it and return only valid JSON in the same schema.\n"
               f"Rules: times are seconds from the clip start, 0 <= setup_start < climax_start < payoff_end <= "
               f"{cand.duration:.1f}; hook_headline has at most {MAX_HEADLINE_WORDS} words; every cue timestamp lies "
               f"between setup_start and payoff_end; tension_score between 1 and 10; pinned_comment_bait is a non-empty "
               f"question of at most {MAX_BAIT_WORDS} words; caption_copy has non-empty tiktok, reels, shorts and x "
               f"(x at most 280 characters, shorts at most 100).\n"
               f"Validation error: {err}\n\nJSON:\n{json.dumps(raw) if not isinstance(raw, str) else raw}")
        _, resp = self._call(models, [msg], GeminiClipScore, 0.0, purpose=f"v2 repair {cand.id}")
        return _response_json(resp)

    def _validate(self, cand: Candidate, raw: dict, model: str, ctx: ScoringContext, t0: float) -> ScoreResult:
        try:
            sc = ClipScore.from_gemini(raw, cand, model)
        except (ValidationError, ValueError) as e:
            log.warn(f"{cand.id}: score did not validate, asking {self.s.formatter_model} to repair it")
            try:
                raw = self.repair(raw, str(e)[:800], cand)
                sc = ClipScore.from_gemini(raw, cand, model + "+repair")
            except budget.BudgetExceeded:
                raise                       # score_all falls back to the free scorer for this window
            except Exception as e2:
                return ScoreResult(cand, None, False, f"invalid score after repair: {e2}"[:500], raw, model, time.time() - t0)
        sc = ground_headline(sc, ctx.transcripts.get(cand.id) or {}, ctx.brief, cand)
        sc = sc.model_copy(update={"copy_problems": copy_problems(sc, ctx.brief)})
        return ScoreResult(cand, sc, sc.tension_score >= self.s.tension_keep, None, raw, sc.model or model,
                           time.time() - t0)


def _response_json(resp) -> dict:
    parsed = getattr(resp, "parsed", None)
    if parsed is not None:
        return parsed.model_dump() if hasattr(parsed, "model_dump") else dict(parsed)
    txt = (getattr(resp, "text", None) or "").strip()
    if txt.startswith("```"):
        txt = txt.strip("`").removeprefix("json").strip()
    return json.loads(txt)


class MockScorer:
    """Offline stand-in for Gemini. Deterministic: tension comes from the scout rank, the climax is the loudest
    second of the window, the headline is the climax line. Used when there is no API key, and in tests."""
    name = "mock"

    def __init__(self, settings: Settings):
        self.s = settings

    def score(self, cand: Candidate, ctx: ScoringContext, cache_dir: Path) -> ScoreResult:
        t0 = time.time()
        import numpy as np
        f = ctx.features
        rel = None
        if f is not None:
            a = int(max(0, cand.start - ctx.src.wav_offset + 8))
            b = int(min(f.seconds, cand.end - ctx.src.wav_offset - 8))
            if b > a:
                rel = float(np.argmax(f.excess[a:b]) + a + ctx.src.wav_offset) - cand.start
        if rel is None:
            rel = cand.duration * 0.55
        L = min(ctx.brief.max_clip_seconds, cand.duration - 1.0)
        setup = max(0.5, min(rel - 0.6 * L, cand.duration - L - 0.5))
        payoff = min(cand.duration - 0.5, setup + L)
        climax = min(max(rel, setup + 3.0), payoff - 3.0)
        h = int(hashlib.sha1(cand.id.encode()).hexdigest()[:6], 16) % 100 / 100.0
        tension = round(min(9.6, 6.6 + 2.0 * min(1.0, max(0.0, cand.scout_score / 2.2)) + 0.6 * h), 2)
        transcript = ctx.transcripts.get(cand.id) or {}
        raw = {"tension_score": tension, "setup_start": round(setup, 2), "climax_start": round(climax, 2),
               "payoff_end": round(payoff, 2), "hook_headline": "Wait for the ending",
               "visual_proof_cues": [{"timestamp": round(climax + 1.0, 2), "query": "the key moment",
                                      "overlay_type": "stat_card"}],
               "loop_possible": False, "loop_bridge_note": "", "reasoning": "mock score from audio features",
               "pinned_comment_bait": "Who was right here?", "caption_copy": mock_captions("Wait for the ending", ctx.brief)}
        sc = ClipScore.from_gemini(raw, cand, "mock")
        line = climax_headline(transcript, cand, sc) if transcript.get("segments") else ""
        if line and len(line.split()) >= 3:
            sc = sc.model_copy(update={"hook_headline": line,
                                       "caption_copy": CaptionCopy(**mock_captions(line, ctx.brief))})
            words = text_between(transcript, sc.setup_start, sc.payoff_end).split()
            nums = [w for w in words if any(ch.isdigit() for ch in w)]
            if nums:
                sc.visual_proof_cues[0].query = nums[0].strip(".,")
        return ScoreResult(cand, sc, sc.tension_score >= self.s.tension_keep, None, raw, "mock", time.time() - t0)


def mock_captions(headline: str, brief: CampaignBrief) -> dict:
    tag = "#" + re.sub(r"[^a-z0-9]", "", (brief.niche or "clips").lower())
    h = headline.rstrip(".!?")
    return {"tiktok": f"{h} {tag} #fyp #clips", "reels": f"{h}.\nWatch till the end. {tag} #reels",
            "shorts": f"{h} #shorts"[:100], "x": f"{h}."}


def make_scorer(settings: Settings):
    if settings.use_mock:
        log.warn(f"{settings.mock_reason}: using the free offline scorer (no Gemini calls)")
        return MockScorer(settings)
    return GeminiScorer(settings)


def score_all(cands: list[Candidate], ctx: ScoringContext, settings: Settings, out_dir: Path,
              scorer=None) -> list[ScoreResult]:
    scorer = scorer or make_scorer(settings)
    cache_dir = out_dir / "scores"
    cache_dir.mkdir(parents=True, exist_ok=True)
    free = scorer if isinstance(scorer, MockScorer) else MockScorer(settings)
    capped: list[str] = []          # set once the spending cap refuses a call
    lock = threading.Lock()

    def one(c: Candidate) -> ScoreResult:
        try:
            if capped:
                r = free.score(c, ctx, cache_dir)
            else:
                try:
                    r = scorer.score(c, ctx, cache_dir)
                except budget.BudgetExceeded as e:
                    with lock:
                        first = not capped
                        capped.append(str(e))
                    if first:
                        log.warn(f"spending cap: {e}. Scoring this and the remaining windows with the free offline "
                                 f"scorer (model 'mock'); raise CLIPENGINE_BUDGET_USD to keep using Gemini.")
                    r = free.score(c, ctx, cache_dir)
        except Exception as e:  # one bad window never stops the run
            log.warn(f"{c.id}: scoring failed: {type(e).__name__}: {e}"[:400])
            return ScoreResult(c, None, False, f"{type(e).__name__}: {e}"[:500])
        log.event(f"{c.id}: tension {r.score.tension_score if r.score else '-'}"
                  f"{' kept' if r.kept else ' dropped'} ({r.model})", candidate=c.id,
                  tension=r.score.tension_score if r.score else None, kept=r.kept)
        return r

    workers = 1 if isinstance(scorer, MockScorer) else max(1, settings.gemini_concurrency)
    with log.stage("score_multimodal", n=len(cands), scorer=scorer.name):
        with ThreadPoolExecutor(workers) as ex:
            results = list(ex.map(one, cands))
    (out_dir / "scores.json").write_text(json.dumps([r.to_json() for r in results], indent=2))
    return results


def load_retention_notes(path: Path | None) -> str:
    """The "Scorer guidance" section of retention_report.md (written by the dashboard's Feedback Export)."""
    if not path or not Path(path).exists():
        return ""
    txt = Path(path).read_text()
    marker = "## Scorer guidance"
    if marker in txt:
        txt = txt.split(marker, 1)[1]
        txt = txt.split("\n## ", 1)[0]
    return txt.strip()[:2000]
