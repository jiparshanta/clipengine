"""Franken-Clip: one 40-55 s narrative built from 2-4 sources and an on-screen "receipt".

    python -m v2.run franken --request storyboard_request.json
    python -m v2.run franken --topic "He called the crash in 2022" \
        --source "a=https://www.youtube.com/watch?v=XXXXXXXXXXX@12:30-15:00|2022 prediction" \
        --source "b=https://www.youtube.com/watch?v=YYYYYYYYYYY@3:10-6:40|the breakdown" \
        --receipt "Exchange halts withdrawals|2025-03-02|Example News"

Steps:
 1. ingest + transcribe each source range (the same ingest and Whisper as a normal run);
 2. the scorer model (default gemini-3.5-flash-lite) writes a storyboard: `setup_clip` (source A, the claim),
    `receipt_overlay` (the dated headline that proves or breaks it), optional `bridge_clips`, `payoff_clip`
    (source B, the explanation), `transition_type` (cut | whoosh), plus the hook headline, the comment bait and the
    captions. Bad answers get one repair pass through the formatter model; offline it is a deterministic mock;
 3. every beat is rendered 1080x1920 with v1's reframe and captions (headline card on the first beat); the receipt
    is a card on a blurred still of the moment before it, on silence;
 4. the beats are joined with clean cuts or a whoosh at each seam, the brand watermark is added once, and the
    result is normalised to -14 LUFS (a measured second pass when the first lands more than 1 LU off).

Output in <output>/franken/<run_id>/: franken.mp4, franken.jpg, franken.post_kit.json, storyboard.json, beats in _work.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from PIL import ImageDraw
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .. import log
from ..config import Settings, get
from ..schemas import CAPTION_LIMITS, MAX_BAIT_WORDS, CampaignBrief, CaptionCopy, Piece, SourceInfo
from . import ffmpeg_cmd as fc
from . import inject_context as ic
from . import sfx as sfx_mod
from .transcribe import timed_text, words_between

MIN_BEAT = 3.0
RECEIPT_MIN, RECEIPT_MAX = 2.5, 6.0
STORYBOARD_VERSION = "f1"


# --------------------------------------------------------------------------- request
class FrankenSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,20}$")
    ref: str = Field(..., min_length=1, description="URL or local file")
    start: float | str | None = None
    end: float | str | None = None
    label: str = Field("", max_length=120, description="what this source is, e.g. '2022 bold prediction'")
    transcript: str | None = Field(None, description="transcript fixture JSON (tests, or a transcript you have)")

    @model_validator(mode="after")
    def _range(self):
        a, b = fc.parse_hms(self.start), fc.parse_hms(self.end)
        if a is not None and b is not None and b - a < MIN_BEAT:
            raise ValueError(f"source {self.id}: end must be at least {MIN_BEAT:.0f} s after start")
        self.start, self.end = a, b
        return self


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,20}$")
    text: str = Field(..., min_length=3, max_length=160, description="the headline or quote, as published")
    date: str = Field("", max_length=40)
    source_name: str = Field("", max_length=60)
    image: str | None = Field(None, description="screenshot of the headline (png/jpg), optional")
    kind: Literal["headline", "stat", "tweet", "image"] = "headline"


class FrankenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(..., min_length=5, max_length=400)
    sources: list[FrankenSource] = Field(..., min_length=2, max_length=4)
    receipts: list[Receipt] = Field(default_factory=list, max_length=3)
    min_seconds: float = Field(40.0, ge=15, le=120)
    max_seconds: float = Field(55.0, ge=15, le=180)
    transition: Literal["cut", "whoosh"] | None = Field(None, description="force a transition (default: storyboard's)")
    brand: str | None = None
    watermark: str | None = None
    campaign: str = "franken"
    niche: str = "general"
    required_tags: list[str] = Field(default_factory=list)
    run_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_.-]{1,80}$")

    @model_validator(mode="after")
    def _check(self):
        if self.max_seconds - self.min_seconds < 5:
            raise ValueError("max_seconds must be at least 5 s above min_seconds")
        ids = [s.id for s in self.sources] + [r.id for r in self.receipts]
        if len(set(ids)) != len(ids):
            raise ValueError("source and receipt ids must be unique")
        return self

    @property
    def target(self) -> float:
        return (self.min_seconds + self.max_seconds) / 2


# --------------------------------------------------------------------------- storyboard
class ClipRef(BaseModel):
    source_id: str
    start: float = Field(..., description="seconds from the start of that source's excerpt")
    end: float
    why: str = ""


class ReceiptRef(BaseModel):
    receipt_id: str
    seconds: float = 4.0


class GeminiStoryboard(BaseModel):
    hook_headline: str
    setup_clip: ClipRef
    receipt_overlay: ReceiptRef | None = None
    bridge_clips: list[ClipRef] = Field(default_factory=list)
    payoff_clip: ClipRef
    transition_type: Literal["cut", "whoosh"] = "cut"
    pinned_comment_bait: str
    caption_copy: CaptionCopy
    reasoning: str = ""


class Storyboard(GeminiStoryboard):
    """Validated storyboard; clip times are absolute source times after `resolve()`."""
    model: str = ""
    problems: list[str] = Field(default_factory=list)

    @field_validator("pinned_comment_bait")
    @classmethod
    def _bait(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", (v or "").strip().strip('"'))
        if not v:
            raise ValueError("pinned_comment_bait is empty")
        if len(v.split()) > MAX_BAIT_WORDS:
            raise ValueError(f"pinned_comment_bait has {len(v.split())} words (max {MAX_BAIT_WORDS})")
        return v if v.endswith("?") else v.rstrip(".!") + "?"

    @field_validator("caption_copy")
    @classmethod
    def _caps(cls, v: CaptionCopy) -> CaptionCopy:
        for k, lim in CAPTION_LIMITS.items():
            t = re.sub(r"[ \t]+", " ", getattr(v, k) or "").strip()
            if not t:
                raise ValueError(f"caption_copy.{k} is empty")
            if len(t) > lim:
                raise ValueError(f"caption_copy.{k} is {len(t)} characters (max {lim})")
            setattr(v, k, t)
        return v

    @field_validator("hook_headline")
    @classmethod
    def _hl(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", (v or "").strip())
        if not v or len(v.split()) > 12:
            raise ValueError("hook_headline must have 1-12 words")
        return v

    def beats(self) -> list[tuple[str, ClipRef | ReceiptRef]]:
        out: list[tuple[str, ClipRef | ReceiptRef]] = [("setup", self.setup_clip)]
        if self.receipt_overlay:
            out.append(("receipt", self.receipt_overlay))
        out += [("bridge", c) for c in self.bridge_clips]
        out.append(("payoff", self.payoff_clip))
        return out

    def total(self) -> float:
        return sum((r.seconds if k == "receipt" else r.end - r.start) for k, r in self.beats())


@dataclass
class Excerpt:
    """A source range ready to cut from: its SourceInfo, transcript (source timeline) and [a, b]."""
    req: FrankenSource
    src: SourceInfo
    transcript: dict
    a: float
    b: float

    @property
    def length(self) -> float:
        return self.b - self.a


def _snap(t: float, words: list[dict], edge: str, lo: float, hi: float) -> float:
    """Move a cut to the nearest word boundary within 0.6 s, so no beat starts or ends mid-word."""
    if not words:
        return min(max(t, lo), hi)
    if edge == "start":
        cands = [w["start"] for w in words if abs(w["start"] - t) <= 0.6]
        t = min(cands, key=lambda x: abs(x - t)) - 0.05 if cands else t
    else:
        cands = [w["end"] for w in words if abs(w["end"] - t) <= 0.6]
        t = min(cands, key=lambda x: abs(x - t)) + 0.12 if cands else t
    return round(min(max(t, lo), hi), 3)


def resolve(raw: dict, req: FrankenRequest, ex: dict[str, Excerpt], model: str = "") -> Storyboard:
    """Validate a Gemini storyboard and turn excerpt-relative times into source times. Raises ValueError for
    anything a repair pass should fix; small length misses are fixed here by moving the payoff's end."""
    sb = Storyboard.model_validate({**raw, "model": model})
    probs: list[str] = []
    clips = [sb.setup_clip, *sb.bridge_clips, sb.payoff_clip]
    for c in clips:
        if c.source_id not in ex:
            raise ValueError(f"unknown source_id {c.source_id!r} (have {', '.join(ex)})")
        e = ex[c.source_id]
        if not (-0.5 <= c.start < c.end <= e.length + 0.5):
            raise ValueError(f"{c.source_id}: {c.start:.1f}-{c.end:.1f} is outside its excerpt (0-{e.length:.1f} s)")
        words = words_between(e.transcript, e.a, e.b)
        c.start = _snap(e.a + max(0.0, c.start), words, "start", e.a, e.b)
        c.end = _snap(e.a + min(e.length, c.end), words, "end", e.a, e.b)
        if c.end - c.start < MIN_BEAT:
            raise ValueError(f"{c.source_id}: beat is {c.end - c.start:.1f} s (min {MIN_BEAT:.0f})")
    if len(sb.bridge_clips) > 2:
        raise ValueError("at most 2 bridge_clips")
    if sb.receipt_overlay:
        ids = {r.id for r in req.receipts}
        if sb.receipt_overlay.receipt_id not in ids:
            raise ValueError(f"unknown receipt_id {sb.receipt_overlay.receipt_id!r} (have {', '.join(ids) or 'none'})")
        sb.receipt_overlay.seconds = round(min(RECEIPT_MAX, max(RECEIPT_MIN, sb.receipt_overlay.seconds)), 2)
    elif req.receipts:
        probs.append("the storyboard uses no receipt")
    if sb.setup_clip.source_id == sb.payoff_clip.source_id:
        probs.append("setup and payoff come from the same source")
    total = sb.total()
    if total < req.min_seconds or total > req.max_seconds:
        e = ex[sb.payoff_clip.source_id]
        want = (req.min_seconds if total < req.min_seconds else req.max_seconds) - total
        new_end = sb.payoff_clip.end + want + (0.5 if want > 0 else -0.5)
        if abs(want) <= 6 and e.a + 0.0 <= new_end <= e.b and new_end - sb.payoff_clip.start >= MIN_BEAT:
            sb.payoff_clip.end = round(new_end, 3)
            probs.append(f"payoff end moved {want:+.1f} s to fit {req.min_seconds:.0f}-{req.max_seconds:.0f} s")
        else:
            raise ValueError(f"storyboard is {total:.1f} s; it must be {req.min_seconds:.0f}-{req.max_seconds:.0f} s")
    sb.problems = probs
    return sb


def build_prompt(req: FrankenRequest, ex: dict[str, Excerpt], brief: CampaignBrief) -> str:
    parts = [f"You are a short-form video editor building ONE vertical clip of {req.min_seconds:.0f}-{req.max_seconds:.0f} "
             f"seconds that tells a story across several sources.\n\nTOPIC BRIEF: {req.topic}\n"]
    for sid, e in ex.items():
        parts.append(f"\nSOURCE {sid} ({e.req.label or e.src.title or 'untitled'}; excerpt length {e.length:.1f} s; "
                     f"times below are seconds from the start of this excerpt):\n"
                     + (_timed(e) or "(no transcript)"))
    if req.receipts:
        parts.append("\nRECEIPTS (dated proof shown full-screen between clips):")
        for r in req.receipts:
            parts.append(f"- {r.id}: \"{r.text}\" ({r.source_name or 'unknown outlet'}, {r.date or 'undated'})")
    tags = " ".join(brief.required_tags)
    parts.append(f"""
Build the storyboard:
- setup_clip: the claim or prediction (usually the oldest source). Start on a complete sentence.
- receipt_overlay: the receipt that proves or breaks the claim (null if none fits), shown {RECEIPT_MIN:.1f}-{RECEIPT_MAX:.0f} s.
- bridge_clips: 0-2 short beats only if they are needed to make the story land.
- payoff_clip: the explanation or reaction (usually another source). End on a complete thought.
- Every clip is at least {MIN_BEAT:.0f} s and lies inside its excerpt. Clips plus receipt total {req.min_seconds:.0f}-{req.max_seconds:.0f} s.
- transition_type: "whoosh" for a time jump or reveal, "cut" otherwise.
- hook_headline: at most 12 words, true to what is said and shown, no invented numbers.
- pinned_comment_bait: one short open question (max {MAX_BAIT_WORDS} words) that splits viewers into camps, about this
  story only, insulting no group and stating nothing the sources do not support.
- caption_copy: tiktok (under 300 characters, 3-5 hashtags), reels (under 500), shorts (title under 90, ends with #shorts),
  x (under 250).{(' Every caption must include: ' + tags) if tags else ''}
- reasoning: one or two sentences on why this order holds attention.
Return JSON only.""")
    return "\n".join(parts)


def _timed(e: Excerpt) -> str:
    return timed_text(e.transcript, e.a, e.b, origin=e.a).strip()


def mock_storyboard(req: FrankenRequest, ex: dict[str, Excerpt], brief: CampaignBrief) -> dict:
    """Deterministic storyboard: first source sets up, the receipt lands, middle sources bridge, the last pays off."""
    ids = list(ex)
    rec = req.receipts[0] if req.receipts else None
    rsec = 4.0 if rec else 0.0
    bridges = ids[1:-1][:2]
    bsec = 6.0
    budget = req.target - rsec - bsec * len(bridges)
    setup_len = min(ex[ids[0]].length, max(MIN_BEAT, budget * 0.45))
    pay_len = min(ex[ids[-1]].length, max(MIN_BEAT, budget - setup_len))
    setup_len = min(ex[ids[0]].length, max(MIN_BEAT, budget - pay_len))
    headline = " ".join(req.topic.split()[:10]).rstrip(".!?")
    from .score_multimodal import mock_captions
    return {"hook_headline": headline,
            "setup_clip": {"source_id": ids[0], "start": 0.0, "end": round(setup_len, 2), "why": "the claim"},
            "receipt_overlay": {"receipt_id": rec.id, "seconds": rsec} if rec else None,
            "bridge_clips": [{"source_id": b, "start": 0.0, "end": min(bsec, ex[b].length), "why": "context"} for b in bridges],
            "payoff_clip": {"source_id": ids[-1], "start": 0.0, "end": round(pay_len, 2), "why": "the explanation"},
            "transition_type": "whoosh" if rec else "cut", "pinned_comment_bait": "Who called it right?",
            "caption_copy": mock_captions(headline, brief), "reasoning": "mock storyboard"}


def make_storyboard(req: FrankenRequest, ex: dict[str, Excerpt], brief: CampaignBrief, settings: Settings,
                    run_dir: Path, client=None) -> Storyboard:
    from . import llm
    cache = run_dir / "storyboard.raw.json"
    prompt = build_prompt(req, ex, brief)
    c = client or llm.make(settings)
    if c is None:
        raw, model = mock_storyboard(req, ex, brief), "mock"
    elif cache.exists() and json.loads(cache.read_text()).get("prompt") == prompt:
        d = json.loads(cache.read_text())
        raw, model = d["raw"], d["model"]
    else:
        try:
            model, raw = c.json(prompt, GeminiStoryboard, models=c.scorer_models(), temperature=0.5,
                                purpose="v2 storyboard")
        except llm.BudgetExceeded:          # spending cap: the free storyboard, nothing cached
            c, raw, model = None, mock_storyboard(req, ex, brief), "mock"
    try:
        sb = resolve(raw, req, ex, model)
    except (ValidationError, ValueError) as e:
        if c is None:
            raise
        log.warn(f"storyboard did not validate ({str(e)[:200]}); asking {settings.formatter_model} to repair it")
        lens = ", ".join(f"{k}: 0-{v.length:.1f} s" for k, v in ex.items())
        fix = (f"This storyboard JSON failed validation. Fix it and return only valid JSON in the same schema.\n"
               f"Rules: clip times are seconds from the start of that source's excerpt ({lens}); every clip is at least "
               f"{MIN_BEAT:.0f} s; clips plus receipt seconds total {req.min_seconds:.0f}-{req.max_seconds:.0f} s; "
               f"receipt_id is one of {[r.id for r in req.receipts]} or receipt_overlay is null; hook_headline has at "
               f"most 12 words; pinned_comment_bait is a question of at most {MAX_BAIT_WORDS} words; caption_copy has "
               f"non-empty tiktok, reels, shorts (max 100 characters) and x (max 280).\n"
               f"Validation error: {str(e)[:600]}\n\nJSON:\n{json.dumps(raw, ensure_ascii=False)}")
        try:
            model, raw = c.json(fix, GeminiStoryboard, models=c.formatter_models(), temperature=0.0,
                                purpose="v2 storyboard repair")
            model += "+repair"
        except llm.BudgetExceeded:
            c, raw, model = None, mock_storyboard(req, ex, brief), "mock"
        sb = resolve(raw, req, ex, model)
    if c is not None:
        cache.write_text(json.dumps({"prompt": prompt, "raw": raw, "model": model}, ensure_ascii=False, indent=1))
    return sb


# --------------------------------------------------------------------------- receipt card
def receipt_card(r: Receipt, out: Path, width: int = 900) -> tuple[Path, int, int]:
    """The dated proof: outlet and date in small caps, the headline big, an accent rule. Uses the brand style."""
    if r.image and Path(r.image).exists():
        return ic.image_card(r.text, Path(r.image), out)
    pad = ic.PAD
    meta = " · ".join(x for x in (r.source_name.upper(), r.date) if x)
    fm = ic.font("bold", 34)
    f, lines = ic._fit(r.text, "black", width - 2 * pad, sizes=(70, 62, 56, 50, 44), max_lines=4)
    lh = int(f.size * 1.2)
    h = pad * 2 + (58 if meta else 0) + lh * len(lines) + 30
    im = ic._card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    y = m + pad
    if meta:
        d.text((m + pad, y), meta, font=fm, fill=ic._st().accent)
        y += 58
    for ln in lines:
        d.text((m + pad, y), ln, font=f, fill=ic._st().text)
        y += lh
    d.rounded_rectangle((m + pad, y + 12, m + pad + 140, y + 20), 4, fill=ic._st().accent)
    return ic._save(im, out)


# --------------------------------------------------------------------------- render
def last_frame_cmd(video: str, out: str) -> list[str]:
    return fc.FFMPEG + ["-sseof", "-0.25", "-i", video, "-frames:v", "1", "-q:v", "3", "-update", "1", out]


def receipt_beat_cmd(bg: str, card: str, card_wh: tuple[int, int], seconds: float, out: str, *, preset="veryfast",
                     crf=20) -> list[str]:
    """Blurred, darkened still with the receipt card sliding in (slow 3% push-in), on silence."""
    s = fc._t(seconds)
    cw, ch = card_wh
    x, y = (fc.OUT_W - cw) // 2, max(200, (fc.OUT_H - ch) // 2 - 80)
    fg = (f"[0:v]scale={fc.OUT_W}:{fc.OUT_H}:force_original_aspect_ratio=increase,crop={fc.OUT_W}:{fc.OUT_H},"
          f"setsar=1,gblur=sigma=28,eq=brightness=-0.14:saturation=0.7,fps={fc.OUT_FPS}[bg];"
          f"[1:v]format=rgba,fade=t=in:st=0:d=0.18:alpha=1,fade=t=out:st={fc._t(max(0.0, seconds - 0.2))}:d=0.2:alpha=1[c];"
          f"[bg][c]overlay=x={x}:y='{y}+max(0\\,40-160*t)':eof_action=pass,format=yuv420p[v]")
    return fc.FFMPEG + ["-loop", "1", "-t", s, "-i", bg, "-loop", "1", "-t", s, "-i", card,
                        "-f", "lavfi", "-t", s, "-i", "anullsrc=r=48000:cl=stereo",
                        "-filter_complex", fg, "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-preset", preset,
                        "-crf", str(int(crf)), "-r", str(fc.OUT_FPS), "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                        "-t", s, out]


def stitch_cmd(beats: list[str], durations: list[float], out: str, *, whoosh: str | None = None,
               watermark: str | None = None, watermark_xy: tuple[int, int] = (40, 1800), preset="veryfast",
               crf=20) -> list[str]:
    """Concatenate finished beats (all 1080x1920, 30 fps, 48 kHz stereo), add a whoosh at every seam, the watermark
    once, and loudnorm to -14 LUFS."""
    n = len(beats)
    inputs: list[str] = []
    for b in beats:
        inputs += ["-i", b]
    fg = ["".join(f"[{i}:v][{i}:a]" for i in range(n)) + f"concat=n={n}:v=1:a=1[vc][ac]"]
    last_v, last_a, n_in = "vc", "ac", n
    if watermark:
        inputs += ["-i", watermark]
        fg.append(f"[{last_v}][{n_in}:v]overlay=x={int(watermark_xy[0])}:y={int(watermark_xy[1])}[vw]")
        last_v, n_in = "vw", n_in + 1
    seams, acc = [], 0.0
    for d in durations[:-1]:
        acc += d
        seams.append(acc)
    if whoosh and seams:
        inputs += ["-i", whoosh]
        fg.append(f"[{n_in}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=0.7,asplit={len(seams)}"
                  + "".join(f"[w{k}]" for k in range(len(seams))))
        for k, t in enumerate(seams):
            ms = max(0, int(round((t - 0.22) * 1000)))
            fg.append(f"[w{k}]adelay={ms}|{ms}[wd{k}]")
        fg.append(f"[{last_a}]" + "".join(f"[wd{k}]" for k in range(len(seams)))
                  + f"amix=inputs={len(seams) + 1}:duration=first:normalize=0[am]")
        last_a = "am"
    fg.append(f"[{last_v}]format=yuv420p[vout]")
    fg.append(f"[{last_a}]{fc.LOUDNORM},aresample=48000[aout]")
    total = sum(durations)
    return fc.FFMPEG + inputs + ["-filter_complex", ";".join(fg), "-map", "[vout]", "-map", "[aout]",
                                 "-c:v", "libx264", "-preset", preset, "-crf", str(int(crf)), "-profile:v", "high",
                                 "-r", str(fc.OUT_FPS), "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
                                 "-movflags", "+faststart", "-t", fc._t(total), out]


def _run(cmd: list[str], what: str) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg failed on {what}: {(r.stderr or '')[-800:]}")


def render_clip_beat(e: Excerpt, c: ClipRef, out: Path, work: Path, settings: Settings, *, headline: str | None,
                     cap_style: dict | None) -> float:
    from .split_hooks import _captions, _plan, out_words
    a, b = c.start, c.end
    part = None if e.src.audio_only else e.src.part_for(a, b)
    if not e.src.audio_only and part is None:
        raise RuntimeError(f"source {e.req.id}: no downloaded video covers {a:.1f}-{b:.1f} s")
    media = part.path if part else e.src.wav
    off = part.offset if part else e.src.wav_offset
    plan = _plan(e.src, part, a, b, settings)
    segs = plan.get("segments") or [{"t0": 0.0, "t1": b - a, "layout": "fit"}]
    piece = Piece(src_start=a, src_end=b, role="body")
    ass = _captions(out_words([piece], e.transcript), b - a, work / f"{out.stem}.ass", cap_style)
    hl_png, hl_y = None, 210
    if headline:
        hl_png, hl_w, hl_h = ic.headline_card(headline, work / "headline.png")
        try:
            from clipengine import render
            hl_y, _ = render.choose_hook_y(segs, hl_w, hl_h)
        except Exception:
            pass
    spec = fc.VariantSpec(src=media, src_w=e.src.width or 1080, src_h=e.src.height or 1920, input_start=a - off,
                          input_duration=b - a, pieces=[(0.0, b - a, "body")], segments=segs, out=str(out),
                          audio_only=e.src.audio_only, ass=str(ass) if ass else None, fonts_dir=str(ic.fonts_dir()),
                          headline_png=str(hl_png) if hl_png else None, headline_seconds=settings.headline_seconds,
                          headline_y=hl_y, zoom_to=settings.zoom_to if headline else None,
                          zoom_seconds=settings.headline_seconds, preset=settings.x264_preset, crf=settings.crf)
    cmd = fc.variant_cmd(spec)
    (work / f"{out.stem}.cmd.json").write_text(json.dumps(cmd))
    _run(cmd, out.name)
    return round(b - a, 3)


# --------------------------------------------------------------------------- run
@dataclass
class FrankenResult:
    run_id: str
    run_dir: Path
    video: str | None = None
    duration: float = 0.0
    loudness: float | None = None
    storyboard: dict | None = None
    post_kit: str | None = None
    errors: list[str] = field(default_factory=list)


def _brief(req: FrankenRequest) -> CampaignBrief:
    return CampaignBrief(campaign_id=req.campaign, niche=req.niche, watermark_text=req.watermark,
                         required_tags=list(req.required_tags))


def load_excerpts(req: FrankenRequest, settings: Settings, brief: CampaignBrief, stage=None) -> dict[str, Excerpt]:
    from . import ingest, transcribe
    out: dict[str, Excerpt] = {}
    for s in req.sources:
        if stage:
            stage(f"ingest {s.id}")
        src = ingest.ingest(s.ref, settings, s.start, s.end)
        a = s.start if s.start is not None else (src.range[0] if src.range else 0.0)
        b = s.end if s.end is not None else (src.range[1] if src.range else src.duration)
        if src.duration:
            b = min(b, src.duration)
        if b - a < MIN_BEAT:
            raise ValueError(f"source {s.id}: usable range is only {b - a:.1f} s")
        if src.deferred_video:
            src = ingest.fetch_sections(src, [(a, b)], settings)
        if stage:
            stage(f"transcribe {s.id}")
        tr = transcribe.make(settings.transcriber, settings.whisper_model,
                             vocab=" ".join(brief.talent + ([src.uploader] if src.uploader else [])), fixture=s.transcript)
        t = tr.window(src.wav, src.wav_offset, a, b, Path(src.workdir) / "transcripts") if src.wav or s.transcript \
            else {"segments": []}
        out[s.id] = Excerpt(req=s, src=src, transcript=t, a=float(a), b=float(b))
    return out


def run(req: FrankenRequest, settings: Settings, *, on_stage=None, mock: bool | None = None, client=None,
        excerpts: dict[str, Excerpt] | None = None) -> FrankenResult:
    if mock is not None:
        settings.mock_gemini = bool(mock)
    stage = on_stage or (lambda s: None)
    run_id = req.run_id or f"{datetime.now().strftime('%Y%m%d-%H%M%S')}_{re.sub(r'[^a-z0-9]+', '_', req.topic.lower())[:30].strip('_')}"
    run_dir = settings.output_dir / "franken" / run_id
    work = run_dir / "_work"
    work.mkdir(parents=True, exist_ok=True)
    handler = log.to_file(run_dir / "run.log.jsonl")
    res = FrankenResult(run_id=run_id, run_dir=run_dir)
    t0 = time.time()
    try:
        (run_dir / "request.json").write_text(req.model_dump_json(indent=2))
        from ..monetization import brands
        prof = brands.get_profile(req.brand)
        brief = brands.apply_to_brief(_brief(req), prof)
        ex = excerpts if excerpts is not None else load_excerpts(req, settings, brief, stage)
        stage("storyboard")
        sb = make_storyboard(req, ex, brief, settings, run_dir, client=client)
        if req.transition:
            sb.transition_type = req.transition
        res.storyboard = sb.model_dump()
        (run_dir / "storyboard.json").write_text(json.dumps({"version": STORYBOARD_VERSION, **res.storyboard,
                                                              "total_seconds": round(sb.total(), 2)},
                                                             indent=2, ensure_ascii=False))
        stage("render")
        rec = {r.id: r for r in req.receipts}
        beats, durs = [], []
        with ic.use_style(prof.card_style() if prof else None):
            cap_style = prof.caption_style() if prof else None
            for k, (kind, ref) in enumerate(sb.beats()):
                out = work / f"beat{k}_{kind}.mp4"
                with log.stage(f"render beat {k} {kind}"):
                    if kind == "receipt":
                        card, cw, ch = receipt_card(rec[ref.receipt_id], work / f"receipt_{ref.receipt_id}.png")
                        bg = work / f"beat{k}_bg.jpg"
                        _run(last_frame_cmd(beats[-1], str(bg)), bg.name)
                        _run(receipt_beat_cmd(str(bg), str(card), (cw, ch), ref.seconds, str(out),
                                              preset=settings.x264_preset, crf=settings.crf), out.name)
                        d = ref.seconds
                    else:
                        d = render_clip_beat(ex[ref.source_id], ref, out, work, settings,
                                             headline=sb.hook_headline if k == 0 else None, cap_style=cap_style)
                beats.append(str(out))
                durs.append(d)
            wm, wm_xy = None, (40, 1800)
            if brief.watermark_text:
                wm, ww, wh = ic.watermark(brief.watermark_text, work / "watermark.png")
                if prof:
                    wm_xy = prof.watermark_xy(ww, wh)
        stage("stitch")
        final = run_dir / "franken.mp4"
        whoosh = str(sfx_mod.whoosh(work)) if sb.transition_type == "whoosh" else None
        cmd = stitch_cmd(beats, durs, str(final), whoosh=whoosh, watermark=str(wm) if wm else None, watermark_xy=wm_xy,
                         preset=settings.x264_preset, crf=settings.crf)
        (work / "stitch.cmd.json").write_text(json.dumps(cmd))
        _run(cmd, final.name)
        from .split_hooks import _fix_loudness
        res.loudness = _fix_loudness(final)
        res.video, res.duration = str(final), round(sum(durs), 3)
        thumb = final.with_suffix(".jpg")
        subprocess.run(fc.thumb_cmd(str(final), str(thumb), 1.0), capture_output=True)
        res.post_kit = str(write_post_kit(sb, req, brief, res, ex, prof.name if prof else None, thumb))
    except Exception as e:
        log.warn(f"franken {run_id} failed: {type(e).__name__}: {e}")
        res.errors.append(f"{type(e).__name__}: {e}"[:800])
    finally:
        (run_dir / "result.json").write_text(json.dumps(
            {"run_id": res.run_id, "video": res.video, "duration": res.duration, "loudness": res.loudness,
             "post_kit": res.post_kit, "errors": res.errors, "seconds": round(time.time() - t0, 1)}, indent=2))
        log.remove(handler)
    return res


def write_post_kit(sb: Storyboard, req: FrankenRequest, brief: CampaignBrief, res: FrankenResult,
                   ex: dict[str, Excerpt], brand: str | None, thumb: Path) -> Path:
    from .split_hooks import hms, with_tags
    caps, problems = {}, list(sb.problems)
    for k, lim in CAPTION_LIMITS.items():
        caps[k], miss = with_tags(getattr(sb.caption_copy, k), brief.required_tags, lim)
        if miss:
            problems.append(f"{k}: required tags did not fit ({', '.join(miss)})")
    beats = []
    for kind, ref in sb.beats():
        if kind == "receipt":
            r = next(x for x in req.receipts if x.id == ref.receipt_id)
            beats.append({"beat": kind, "receipt": r.text, "date": r.date, "outlet": r.source_name,
                          "seconds": ref.seconds})
        else:
            e = ex[ref.source_id]
            beats.append({"beat": kind, "source_id": ref.source_id, "ref": e.src.ref, "title": e.src.title,
                          "start": round(ref.start, 2), "end": round(ref.end, 2), "start_hms": hms(ref.start),
                          "end_hms": hms(ref.end)})
    kit = {"clip_id": res.run_id, "variant": "franken", "video": Path(res.video).name,
           "thumbnail": thumb.name if thumb.exists() else None, "duration": res.duration,
           "hook_headline": sb.hook_headline, "pinned_comment_bait": sb.pinned_comment_bait, "captions": caps,
           "required_tags": brief.required_tags, "campaign_id": brief.campaign_id, "brand_profile": brand,
           "topic": req.topic, "transition": sb.transition_type, "beats": beats, "loudness_lufs": res.loudness,
           "problems": problems}
    p = Path(res.video).with_name(Path(res.video).stem + ".post_kit.json")
    p.write_text(json.dumps(kit, indent=2, ensure_ascii=False))
    return p


# --------------------------------------------------------------------------- CLI
def parse_source_arg(s: str) -> dict:
    """`id=REF@START-END|label` (START/END in seconds or H:MM:SS; the @range and |label are optional)."""
    m = re.match(r"^(?P<id>[A-Za-z0-9_-]{1,20})=(?P<rest>.+)$", s.strip())
    if not m:
        raise ValueError(f"--source {s!r}: expected id=REF[@START-END][|label]")
    rest, label = (m.group("rest").split("|", 1) + [""])[:2]
    ref, start, end = rest, None, None
    rm = re.match(r"^(?P<ref>.+)@(?P<a>[\d:.]+)-(?P<b>[\d:.]+)$", rest)
    if rm:
        ref, start, end = rm.group("ref"), rm.group("a"), rm.group("b")
    return {"id": m.group("id"), "ref": ref.strip(), "start": start, "end": end, "label": label.strip()}


def parse_receipt_arg(s: str, n: int) -> dict:
    """`text|date|outlet` (date and outlet optional)."""
    text, date, outlet = (s.split("|") + ["", ""])[:3]
    return {"id": f"r{n}", "text": text.strip(), "date": date.strip(), "source_name": outlet.strip()}


def load_request(path: str | Path) -> FrankenRequest:
    p = Path(path)
    if p.suffix.lower() in (".yaml", ".yml"):
        import yaml
        return FrankenRequest.model_validate(yaml.safe_load(p.read_text()))
    return FrankenRequest.model_validate_json(p.read_text())


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.run franken", description="multi-source narrative clip")
    p.add_argument("--request", help="request JSON/YAML (topic, sources, receipts, brand ...)")
    p.add_argument("--topic")
    p.add_argument("--source", action="append", default=[], help="id=REF[@START-END][|label]; 2-4 times")
    p.add_argument("--receipt", action="append", default=[], help="text|date|outlet; up to 3 times")
    p.add_argument("--brand")
    p.add_argument("--watermark")
    p.add_argument("--transition", choices=["cut", "whoosh"])
    p.add_argument("--min-seconds", type=float)
    p.add_argument("--max-seconds", type=float)
    p.add_argument("--mock", action="store_true", help="offline storyboard (no Gemini calls)")
    p.add_argument("--queue", action="store_true", help="queue it for the dashboard worker instead of running now")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    log.setup(logging.DEBUG if a.verbose else logging.INFO)
    if a.request:
        data = json.loads(load_request(a.request).model_dump_json())
    else:
        if not a.topic or len(a.source) < 2:
            raise SystemExit("give --request FILE, or --topic and at least two --source")
        data = {"topic": a.topic, "sources": [parse_source_arg(s) for s in a.source],
                "receipts": [parse_receipt_arg(r, i + 1) for i, r in enumerate(a.receipt)]}
    for k in ("brand", "watermark", "transition"):
        if getattr(a, k):
            data[k] = getattr(a, k)
    if a.min_seconds:
        data["min_seconds"] = a.min_seconds
    if a.max_seconds:
        data["max_seconds"] = a.max_seconds
    req = FrankenRequest.model_validate(data)
    settings = get()
    if a.queue:
        from ..app.queue import JobQueue
        job = JobQueue(settings).submit(req.sources[0].ref, _brief(req), kind="franken", mock=True if a.mock else None,
                                        options=json.loads(req.model_dump_json()), origin="cli")
        print(f"queued franken job {job['id']}")
        return 0
    res = run(req, settings, mock=True if a.mock else None)
    if res.errors:
        print("\n".join(f"! {e}" for e in res.errors))
        return 1
    print(f"{res.video}  {res.duration:.1f} s  loudness {res.loudness} LUFS\npost kit: {res.post_kit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
