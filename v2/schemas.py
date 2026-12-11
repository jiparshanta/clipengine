"""Pydantic data contracts shared by every v2 stage.

Times are seconds on the ORIGINAL source timeline unless a field says otherwise. Gemini answers in seconds
relative to the clip it was shown (`GeminiClipScore`); `score_multimodal` converts that to `ClipScore`.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_HEADLINE_WORDS = 7
MAX_BAIT_WORDS = 25
CAPTION_LIMITS = {"tiktok": 2200, "reels": 2200, "shorts": 100, "x": 280}   # characters, platform hard limits
OverlayType = Literal["stat_card", "headline_card", "logo_card", "image", "tweet_card", "chart_card"]
VariantKind = Literal["A_result_first", "B_headline", "C_cold_open"]
VARIANT_KINDS: tuple[str, ...] = ("A_result_first", "B_headline", "C_cold_open")


# --------------------------------------------------------------------------- campaign brief
class CampaignBrief(BaseModel):
    """campaign_brief.json. A v1 brief YAML (briefs/*.yaml) is converted with `from_v1`."""
    model_config = ConfigDict(extra="ignore")

    campaign_id: str = "default"
    niche: str = "general"
    watermark_text: str | None = None
    required_tags: list[str] = Field(default_factory=list)       # @mentions and #hashtags for the post caption
    min_clip_seconds: float = 20.0
    max_clip_seconds: float = 90.0
    aspect_ratio: Literal["9:16", "1:1", "4:5", "16:9"] = "9:16"
    allowed_ranges: list[str] = Field(default_factory=list)       # "2:46:29-end", v1 syntax
    banned_words: list[str] = Field(default_factory=list)
    platforms: list[str] = Field(default_factory=lambda: ["tiktok", "instagram", "youtube"])
    talent: list[str] = Field(default_factory=list)               # names the hooks may use
    brand_profile: str | None = None                              # v2/monetization/brand_profiles.yaml key
    caption_language: str | None = None                           # language of captions/post copy, e.g. "en"
    notes: str = ""
    v1: dict[str, Any] | None = None                              # full v1 brief dict when converted from YAML

    @model_validator(mode="after")
    def _lengths(self):
        if self.min_clip_seconds <= 0 or self.max_clip_seconds <= self.min_clip_seconds:
            raise ValueError("need 0 < min_clip_seconds < max_clip_seconds")
        return self

    @classmethod
    def load(cls, path: str | Path | None, **overrides) -> "CampaignBrief":
        if not path:
            return cls(**{k: v for k, v in overrides.items() if v is not None})
        p = Path(path)
        if p.suffix.lower() in (".yaml", ".yml"):
            b = cls.from_v1(p)
        else:
            b = cls.model_validate(json.loads(p.read_text()))
        if overrides:
            b = b.model_copy(update={k: v for k, v in overrides.items() if v is not None})
        return b

    @classmethod
    def from_v1(cls, path: str | Path) -> "CampaignBrief":
        from clipengine import compliance
        d = compliance.load_brief(str(path))
        c, camp, post = d["clip"], d["campaign"], d["post"]
        return cls(campaign_id=re.sub(r"[^a-z0-9]+", "_", camp.get("name", "campaign").lower()).strip("_")[:40] or "campaign",
                   niche=camp.get("niche") or "general", min_clip_seconds=float(c["min_seconds"]),
                   max_clip_seconds=float(c["max_seconds"]), aspect_ratio=str(c.get("aspect", "9:16")),
                   allowed_ranges=[str(r) for r in d["source"].get("allowed_ranges") or []],
                   banned_words=list(d["content"].get("banned_words") or []),
                   required_tags=list(post.get("required_mentions") or []) + list(post.get("required_hashtags") or []),
                   platforms=list(camp.get("platforms") or []), talent=list(camp.get("talent") or []),
                   notes=camp.get("notes") or "", v1=d)

    def to_v1(self) -> dict:
        """The v1 compliance brief dict (v1 defaults filled in) for `clipengine.compliance.check_clip`."""
        from clipengine import compliance
        if self.v1:
            return self.v1
        d = compliance._merge({}, compliance.DEFAULTS)
        d["campaign"].update({"name": self.campaign_id, "platforms": self.platforms, "talent": self.talent})
        d["clip"].update({"min_seconds": self.min_clip_seconds, "max_seconds": self.max_clip_seconds,
                          "aspect": self.aspect_ratio, "max_hook_words": MAX_HEADLINE_WORDS})
        d["source"]["allowed_ranges"] = self.allowed_ranges
        d["content"]["banned_words"] = self.banned_words
        d["post"]["required_mentions"] = [t for t in self.required_tags if t.startswith("@")]
        d["post"]["required_hashtags"] = [t for t in self.required_tags if t.startswith("#")]
        d["post"]["disclosure_any"] = []
        return d


# --------------------------------------------------------------------------- ingest
class SourcePart(BaseModel):
    path: str                    # video file (or audio file when audio_only)
    offset: float                # where this part starts on the source timeline
    duration: float
    wav: str | None = None       # 16 kHz mono PCM WAV of this part


class SourceInfo(BaseModel):
    ref: str
    kind: Literal["youtube", "twitch", "kick", "x", "url", "file"]
    workdir: str
    title: str = ""
    uploader: str = ""
    duration: float = 0.0
    width: int = 0
    height: int = 0
    audio_only: bool = False
    parts: list[SourcePart] = Field(default_factory=list)
    wav: str | None = None       # whole-source (or whole-range) 16 kHz mono WAV used by the scout
    wav_offset: float = 0.0      # source time of sample 0 of `wav`
    range: tuple[float, float] | None = None   # --start/--end on the source timeline
    deferred_video: bool = False  # long URL: video sections are fetched after scouting
    meta: dict[str, Any] = Field(default_factory=dict)

    def part_for(self, start: float, end: float) -> SourcePart | None:
        for p in self.parts:
            if p.offset - 0.05 <= start and end <= p.offset + p.duration + 0.05:
                return p
        return None


# --------------------------------------------------------------------------- scout
class Candidate(BaseModel):
    id: str
    start: float
    end: float
    scout_score: float
    features: dict[str, float] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.end - self.start


# --------------------------------------------------------------------------- scoring
class GeminiCue(BaseModel):
    """Visual-proof cue as Gemini returns it (seconds relative to the clip it watched)."""
    timestamp: float
    query: str
    overlay_type: OverlayType


class CaptionCopy(BaseModel):
    """Platform-ready post captions (hashtags included). `shorts` is the YouTube Shorts title."""
    tiktok: str = ""
    reels: str = ""
    shorts: str = ""
    x: str = ""


class GeminiClipScore(BaseModel):
    """The exact JSON shape requested from Gemini (response_schema). No validators here on purpose:
    the API's schema subset is small; validation happens in ClipScore."""
    tension_score: float
    setup_start: float
    climax_start: float
    payoff_end: float
    hook_headline: str
    visual_proof_cues: list[GeminiCue]
    loop_possible: bool
    loop_bridge_note: str
    reasoning: str
    pinned_comment_bait: str
    caption_copy: CaptionCopy


class VisualProofCue(BaseModel):
    timestamp: float             # source timeline
    query: str
    overlay_type: OverlayType


class ClipScore(BaseModel):
    candidate_id: str
    window_start: float
    window_end: float
    tension_score: float = Field(ge=1, le=10)
    setup_start: float
    climax_start: float
    payoff_end: float
    hook_headline: str
    visual_proof_cues: list[VisualProofCue] = Field(default_factory=list)
    loop_possible: bool = False
    loop_bridge_note: str = ""
    reasoning: str = ""
    model: str = ""
    headline_problems: list[str] = Field(default_factory=list)   # grounding guard notes (headline was replaced)
    pinned_comment_bait: str = ""                                # open question to pin under the post
    caption_copy: CaptionCopy = Field(default_factory=CaptionCopy)
    copy_problems: list[str] = Field(default_factory=list)       # banned words etc. found in bait/captions

    @field_validator("pinned_comment_bait")
    @classmethod
    def _bait(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", (v or "").strip().strip('"').strip())
        if not v:
            return v
        if len(v.split()) > MAX_BAIT_WORDS:
            raise ValueError(f"pinned_comment_bait has {len(v.split())} words (max {MAX_BAIT_WORDS})")
        if not v.endswith("?"):
            v = v.rstrip(".!") + "?"
        return v

    @field_validator("caption_copy")
    @classmethod
    def _captions(cls, v: CaptionCopy) -> CaptionCopy:
        for k, lim in CAPTION_LIMITS.items():
            t = re.sub(r"[ \t]+", " ", (getattr(v, k) or "")).strip()
            if len(t) > lim:
                raise ValueError(f"caption_copy.{k} is {len(t)} characters (max {lim})")
            setattr(v, k, t)
        return v

    @field_validator("hook_headline")
    @classmethod
    def _headline(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", (v or "").strip().strip('"').strip())
        if not v:
            raise ValueError("hook_headline is empty")
        if len(v.split()) > MAX_HEADLINE_WORDS:
            raise ValueError(f"hook_headline has {len(v.split())} words (max {MAX_HEADLINE_WORDS})")
        return v

    @model_validator(mode="after")
    def _times(self):
        tol = 0.5
        if not (self.window_start - tol <= self.setup_start < self.climax_start < self.payoff_end <= self.window_end + tol):
            raise ValueError(
                f"need window_start <= setup_start < climax_start < payoff_end <= window_end, got "
                f"{self.window_start:.2f} / {self.setup_start:.2f} / {self.climax_start:.2f} / {self.payoff_end:.2f} / {self.window_end:.2f}")
        if self.payoff_end - self.setup_start < 5:
            raise ValueError("clip shorter than 5 s")
        self.setup_start = max(self.setup_start, self.window_start)
        self.payoff_end = min(self.payoff_end, self.window_end)
        for c in self.visual_proof_cues:
            if not (self.setup_start - tol <= c.timestamp <= self.payoff_end + tol):
                raise ValueError(f"visual_proof_cue at {c.timestamp:.2f} is outside the clip")
        return self

    @property
    def duration(self) -> float:
        return self.payoff_end - self.setup_start

    @classmethod
    def from_gemini(cls, raw: GeminiClipScore | dict, cand: Candidate, model: str = "") -> "ClipScore":
        g = raw if isinstance(raw, GeminiClipScore) else GeminiClipScore.model_validate(raw)
        if not g.pinned_comment_bait.strip():
            raise ValueError("pinned_comment_bait is empty")
        empty = [k for k in CAPTION_LIMITS if not getattr(g.caption_copy, k).strip()]
        if empty:
            raise ValueError(f"caption_copy is missing {', '.join(empty)}")
        o = cand.start
        return cls(candidate_id=cand.id, window_start=cand.start, window_end=cand.end,
                   tension_score=round(float(g.tension_score), 2), setup_start=o + g.setup_start,
                   climax_start=o + g.climax_start, payoff_end=o + g.payoff_end, hook_headline=g.hook_headline,
                   visual_proof_cues=[VisualProofCue(timestamp=o + c.timestamp, query=c.query, overlay_type=c.overlay_type)
                                      for c in g.visual_proof_cues],
                   loop_possible=g.loop_possible, loop_bridge_note=g.loop_bridge_note, reasoning=g.reasoning, model=model,
                   pinned_comment_bait=g.pinned_comment_bait, caption_copy=g.caption_copy.model_copy())


# --------------------------------------------------------------------------- overlays + render
class OverlayItem(BaseModel):
    cue_index: int
    png: str
    t_source: float              # source time the cue is about
    seconds: float = 2.5
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    anim: Literal["pop", "slide", "none"] = "pop"
    overlay_type: OverlayType = "stat_card"
    text: str = ""


class ClipOverlays(BaseModel):
    candidate_id: str
    items: list[OverlayItem] = Field(default_factory=list)


class Piece(BaseModel):
    """One stretch of source footage on the output timeline."""
    src_start: float             # source timeline
    src_end: float
    role: Literal["climax", "rewind", "body"] = "body"

    @property
    def duration(self) -> float:
        return self.src_end - self.src_start


class VariantResult(BaseModel):
    kind: VariantKind
    path: str
    duration: float
    thumb: str | None = None
    pieces: list[Piece] = Field(default_factory=list)
    compliance: dict[str, Any] | None = None
    ffmpeg_ok: bool = True
    error: str | None = None
    loudness: float | None = None                                   # integrated LUFS of the delivered file
    post_kit: str | None = None                                     # <clip>_<kind>.post_kit.json next to the mp4
    subtitles: dict[str, str] = Field(default_factory=dict)          # {"srt": path, "ass": path} (translated runs)
