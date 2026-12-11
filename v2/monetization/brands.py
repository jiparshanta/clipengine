"""Brand profiles (Tier 2: owned-media theme pages).

`brand_profiles.yaml` holds one preset per channel: fonts, accent colour, card colours, watermark text and
position, and caption look. `split_hooks` applies the chosen profile to the proof cards, the variant B headline,
the watermark and the burned captions, so one engine can feed several niche accounts that each look distinct.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import log

HERE = Path(__file__).resolve().parent
DEFAULT_FILE = HERE / "brand_profiles.yaml"
HEX = re.compile(r"^#?[0-9a-fA-F]{6}$")
WatermarkPosition = Literal["top_left", "top_right", "top_center", "bottom_left", "bottom_right", "bottom_center"]

FRAME_W, FRAME_H = 1080, 1920
MARGIN_X = 40
TOP_Y = 120          # below the platform's status/top bar
BOTTOM_Y = 1800      # above the caption-free bottom strip used by v1


def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


class BrandProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    niche: str | None = None
    font: str = "ArchivoBlack-Regular.ttf"          # headlines and big numbers
    body_font: str = "Montserrat-ExtraBold.ttf"
    accent: str = "#FFC400"
    card_bg: str = "#0E0F12"
    card_opacity: int = Field(235, ge=0, le=255)
    text: str = "#F5F5F5"
    muted: str = "#A5AAB4"
    watermark_text: str | None = None
    watermark_position: WatermarkPosition = "bottom_left"
    watermark_opacity: int = Field(150, ge=0, le=255)
    caption_preset: str = "default"
    caption_overrides: dict = Field(default_factory=dict)
    required_tags: list[str] = Field(default_factory=list)

    @field_validator("accent", "card_bg", "text", "muted")
    @classmethod
    def _hex(cls, v: str) -> str:
        if not HEX.match(v or ""):
            raise ValueError(f"{v!r} is not a #RRGGBB colour")
        return "#" + v.lstrip("#").upper()

    @field_validator("caption_preset")
    @classmethod
    def _preset(cls, v: str) -> str:
        from subtitles import CAPTION_PRESETS
        if v not in CAPTION_PRESETS:
            raise ValueError(f"unknown caption_preset {v!r} (one of {', '.join(CAPTION_PRESETS)})")
        return v

    @field_validator("caption_overrides")
    @classmethod
    def _overrides(cls, v: dict) -> dict:
        allowed = {"font_name", "font_size", "font_color", "highlight_color", "border_color", "border_width",
                   "effect", "base_opacity", "uppercase", "max_chars", "max_duration", "alignment", "reveal", "shadow"}
        bad = set(v) - allowed
        if bad:
            raise ValueError(f"unknown caption_overrides: {', '.join(sorted(bad))}")
        for k in ("font_color", "highlight_color", "border_color"):
            if k in v and not HEX.match(str(v[k])):
                raise ValueError(f"caption_overrides.{k} {v[k]!r} is not a #RRGGBB colour")
        return v

    # -- what the renderer uses
    def card_style(self):
        from ..pipeline.inject_context import Style
        a = 255
        return Style(accent=(*_rgb(self.accent), a), bg=(*_rgb(self.card_bg), self.card_opacity),
                     text=(*_rgb(self.text), a), muted=(*_rgb(self.muted), a),
                     fonts={"black": [self.font], "display": [self.font], "bold": [self.body_font]},
                     watermark_alpha=self.watermark_opacity)

    def caption_style(self) -> dict:
        from subtitles import CAPTION_PRESETS
        from clipengine import render
        st = render.caption_style({**CAPTION_PRESETS[self.caption_preset], **self.caption_overrides})
        st.setdefault("alignment", "bottom")
        return st

    def watermark_xy(self, w: int, h: int) -> tuple[int, int]:
        pos = self.watermark_position
        x = {"left": MARGIN_X, "right": FRAME_W - w - MARGIN_X, "center": (FRAME_W - w) // 2}[pos.split("_")[1]]
        y = TOP_Y if pos.startswith("top") else BOTTOM_Y - max(0, h - 56)
        return max(0, x), max(0, y)

    def missing_fonts(self, fonts_dir: Path) -> list[str]:
        return [f for f in (self.font, self.body_font) if not (Path(f) if Path(f).is_absolute() else fonts_dir / f).exists()]


def profiles_file() -> Path:
    return Path(os.environ.get("V2_BRAND_PROFILES") or DEFAULT_FILE)


def load_profiles(path: str | Path | None = None) -> dict[str, BrandProfile]:
    import yaml
    p = Path(path) if path else profiles_file()
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{p}: expected a mapping of profile name -> settings")
    out = {}
    for name, d in data.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", str(name)):
            raise ValueError(f"{p}: bad profile name {name!r} (letters, digits, _ and - only)")
        out[str(name)] = BrandProfile(name=str(name), **(d or {}))
    return out


def get_profile(name: str | None, path: str | Path | None = None) -> BrandProfile | None:
    if not name:
        return None
    profs = load_profiles(path)
    if name not in profs:
        raise KeyError(f"no brand profile {name!r} in {Path(path) if path else profiles_file()} "
                       f"(have: {', '.join(profs) or 'none'})")
    prof = profs[name]
    from ..pipeline.inject_context import fonts_dir
    miss = prof.missing_fonts(fonts_dir())
    if miss:
        log.warn(f"brand {name}: font file(s) not found, using the defaults: {', '.join(miss)}")
    return prof


def apply_to_brief(brief, prof: BrandProfile | None):
    """The brief a branded run uses: the profile's watermark and tags fill in what the brief leaves empty."""
    if prof is None:
        return brief
    upd = {"brand_profile": prof.name}
    if not brief.watermark_text and prof.watermark_text:
        upd["watermark_text"] = prof.watermark_text
    if prof.required_tags:
        upd["required_tags"] = list(dict.fromkeys(list(brief.required_tags) + prof.required_tags))
    if prof.niche and brief.niche in ("", "general"):
        upd["niche"] = prof.niche
    return brief.model_copy(update=upd)
