"""Visual context injection: dark-mode cards rendered with Pillow, plus an overlay manifest.

For every visual-proof cue from the scorer this stage renders one transparent PNG (1080 px wide canvas, card
centred) and records when and where it goes. Cards stay on screen for `V2_PROOF_SECONDS` (2.5 s).

Card kinds (from `overlay_type`):
* `stat_card` / `chart_card`: the first number in the query big, the rest as the label. A chart card with two or
  more numbers draws simple bars.
* `headline_card`: the query as a bold line.
* `logo_card` / `image`: a picture from `assets/proof/` whose file name matches words in the query (for example
  `assets/proof/openai.png` for "OpenAI revenue"). No web scraping: put approved logos/screens there yourself.
  Without a match it falls back to a text card.
* `tweet_card`: the query as a quote, styled like a post.

The same module draws the variant B headline card and the campaign watermark.
"""
from __future__ import annotations

import contextvars
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .. import log
from ..schemas import ClipOverlays, ClipScore, OverlayItem

W = 1080
BG = (14, 15, 18, 235)          # near-black, slightly see-through
BORDER = (255, 255, 255, 28)
TEXT = (245, 245, 245, 255)
MUTED = (165, 170, 180, 255)
ACCENT = (255, 196, 0, 255)     # amber
RADIUS = 34
PAD = 44
IMG_EXT = (".png", ".jpg", ".jpeg", ".webp")
NUM_RE = re.compile(r"[$€£]?\d[\d,]*(?:\.\d+)?\s*(?:%|[kKmMbB]\b|x\b|million|billion|thousand)?")


FONT_FILES = {"black": ["ArchivoBlack-Regular.ttf", "Montserrat-ExtraBold.ttf"],
              "bold": ["Montserrat-ExtraBold.ttf", "ArchivoBlack-Regular.ttf"],
              "display": ["Anton-Regular.ttf", "ArchivoBlack-Regular.ttf"]}


@dataclass(frozen=True)
class Style:
    """Look of every card, headline and watermark. A brand profile (v2/monetization/brands.py) builds one;
    `use_style()` applies it to everything rendered inside the block (a context variable, so concurrent renders
    with different brands do not mix)."""
    accent: tuple = ACCENT
    bg: tuple = BG
    border: tuple = BORDER
    text: tuple = TEXT
    muted: tuple = MUTED
    fonts: dict = field(default_factory=dict)        # kind -> [font file, ...] tried before the defaults
    watermark_alpha: int = 150


DEFAULT_STYLE = Style()
_STYLE: contextvars.ContextVar[Style] = contextvars.ContextVar("v2_card_style", default=DEFAULT_STYLE)


def _st() -> Style:
    return _STYLE.get()


@contextmanager
def use_style(style: Style | None):
    tok = _STYLE.set(style or DEFAULT_STYLE)
    try:
        yield
    finally:
        _STYLE.reset(tok)


def fonts_dir() -> Path:
    from clipengine.util import FONTS
    return Path(FONTS)


def font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    names = list(_st().fonts.get(kind) or []) + FONT_FILES[kind]
    for n in names:
        p = Path(n) if Path(n).is_absolute() else fonts_dir() / n
        if p.exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default(size)


def wrap(text: str, fnt: ImageFont.FreeTypeFont, max_w: int, max_lines: int = 3) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if fnt.getlength(t) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,") + "…"
    return lines


def _fit(text: str, kind: str, max_w: int, sizes=(76, 68, 60, 54, 48, 42), max_lines: int = 3):
    for s in sizes:
        f = font(kind, s)
        lines = wrap(text, f, max_w, max_lines + 1)
        if len(lines) <= max_lines:
            return f, lines
    f = font(kind, sizes[-1])
    return f, wrap(text, f, max_w, max_lines)


def _card(w: int, h: int) -> Image.Image:
    """Rounded dark card with a soft shadow on a transparent canvas (w x h is the card; canvas adds margin)."""
    m = 24
    im = Image.new("RGBA", (w + 2 * m, h + 2 * m), (0, 0, 0, 0))
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((m, m + 8, m + w, m + h + 8), RADIUS, fill=(0, 0, 0, 140))
    im = Image.alpha_composite(im, sh.filter(ImageFilter.GaussianBlur(14)))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((m, m, m + w, m + h), RADIUS, fill=_st().bg, outline=_st().border, width=2)
    return im


def _save(im: Image.Image, out: Path) -> tuple[Path, int, int]:
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)
    return out, im.width, im.height


# --------------------------------------------------------------------------- card renderers
def headline_card(text: str, out: Path, width: int = 960) -> tuple[Path, int, int]:
    inner = width - 2 * PAD
    f, lines = _fit(text, "black", inner, sizes=(84, 76, 68, 60, 54), max_lines=3)
    lh = int(f.size * 1.18)
    h = PAD * 2 + lh * len(lines) + 10
    im = _card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    d.rounded_rectangle((m + PAD, m + 26, m + PAD + 90, m + 34), 4, fill=_st().accent)
    y = m + PAD + 10
    for ln in lines:
        d.text((m + width / 2, y), ln, font=f, fill=_st().text, anchor="ma")
        y += lh
    return _save(im, out)


def split_number(query: str) -> tuple[str | None, str]:
    m = NUM_RE.search(query or "")
    if not m or not any(ch.isdigit() for ch in m.group(0)):
        return None, (query or "").strip()
    num = m.group(0).strip()
    label = (query[: m.start()] + " " + query[m.end():]).strip(" -:,")
    return num, re.sub(r"\s+", " ", label)


def stat_card(query: str, out: Path, width: int = 820) -> tuple[Path, int, int]:
    num, label = split_number(query)
    if num is None:
        return text_card(query, out, width)
    inner = width - 2 * PAD
    fn = font("display", 150)
    while fn.size > 80 and fn.getlength(num) > inner:
        fn = font("display", fn.size - 10)
    fl, lines = _fit(label or " ", "bold", inner, sizes=(46, 42, 38, 34), max_lines=2)
    lh = int(fl.size * 1.2)
    num_h = fn.getbbox(num, anchor="ma")[3]
    h = PAD * 2 + num_h + (lh * len(lines) + 18 if label else 0)
    im = _card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    d.text((m + width / 2, m + PAD), num, font=fn, fill=_st().accent, anchor="ma")
    y = m + PAD + num_h + 18
    for ln in lines if label else []:
        d.text((m + width / 2, y), ln, font=fl, fill=_st().text, anchor="ma")
        y += lh
    return _save(im, out)


def chart_card(query: str, out: Path, width: int = 820) -> tuple[Path, int, int]:
    nums = [n.strip() for n in NUM_RE.findall(query or "") if any(c.isdigit() for c in n)]
    vals = []
    for n in nums[:4]:
        try:
            vals.append(float(re.sub(r"[^\d.]", "", n)))
        except ValueError:
            pass
    if len(vals) < 2 or max(vals) <= 0:
        return stat_card(query, out, width)
    label = re.sub(r"\s+", " ", NUM_RE.sub("", query)).strip(" -:,") or "Comparison"
    fl, lines = _fit(label, "bold", width - 2 * PAD, sizes=(40, 36, 32), max_lines=2)
    bar_h, gap = 54, 22
    h = PAD * 2 + int(fl.size * 1.2) * len(lines) + 20 + len(vals) * (bar_h + gap)
    im = _card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    y = m + PAD
    for ln in lines:
        d.text((m + PAD, y), ln, font=fl, fill=_st().text)
        y += int(fl.size * 1.2)
    y += 20
    fv = font("bold", 36)
    full = width - 2 * PAD - 200
    for v, n in zip(vals, nums):
        bw = max(12, int(full * v / max(vals)))
        d.rounded_rectangle((m + PAD, y, m + PAD + bw, y + bar_h), 12, fill=_st().accent if v == max(vals) else _st().muted)
        d.text((m + PAD + bw + 18, y + bar_h / 2), n, font=fv, fill=_st().text, anchor="lm")
        y += bar_h + gap
    return _save(im, out)


def text_card(query: str, out: Path, width: int = 860) -> tuple[Path, int, int]:
    f, lines = _fit(query, "bold", width - 2 * PAD, sizes=(58, 52, 46, 40), max_lines=3)
    lh = int(f.size * 1.2)
    h = PAD * 2 + lh * len(lines)
    im = _card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    d.rectangle((m + 18, m + PAD, m + 24, m + h - PAD), fill=_st().accent)
    y = m + PAD
    for ln in lines:
        d.text((m + width / 2, y), ln, font=f, fill=_st().text, anchor="ma")
        y += lh
    return _save(im, out)


def tweet_card(query: str, out: Path, width: int = 880, handle: str = "") -> tuple[Path, int, int]:
    f, lines = _fit(f"“{query.strip(chr(34))}”", "bold", width - 2 * PAD, sizes=(50, 46, 42, 38), max_lines=4)
    lh = int(f.size * 1.25)
    fh = font("bold", 30)
    h = PAD * 2 + lh * len(lines) + (50 if handle else 0)
    im = _card(width, h)
    d = ImageDraw.Draw(im)
    m = 24
    y = m + PAD
    if handle:
        d.ellipse((m + PAD, y, m + PAD + 36, y + 36), fill=_st().accent)
        d.text((m + PAD + 50, y + 18), handle, font=fh, fill=_st().muted, anchor="lm")
        y += 50
    for ln in lines:
        d.text((m + PAD, y), ln, font=f, fill=_st().text)
        y += lh
    return _save(im, out)


def find_asset(query: str, assets: Path) -> Path | None:
    """A file in assets/proof whose name shares a word (>= 3 letters) with the query; longest match wins."""
    if not assets or not Path(assets).exists():
        return None
    words = {w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(w) >= 3}
    best, best_n = None, 0
    for p in sorted(Path(assets).iterdir()):
        if p.suffix.lower() not in IMG_EXT:
            continue
        stem = set(re.findall(r"[a-z0-9]+", p.stem.lower()))
        n = sum(len(w) for w in words & stem)
        if n > best_n:
            best, best_n = p, n
    return best


def image_card(query: str, img_path: Path, out: Path, width: int = 760) -> tuple[Path, int, int]:
    src = Image.open(img_path).convert("RGBA")
    inner = width - 2 * PAD
    scale = min(inner / src.width, 520 / src.height, 1.0 if src.width >= inner / 2 else inner / src.width)
    src = src.resize((max(1, int(src.width * scale)), max(1, int(src.height * scale))), Image.LANCZOS)
    fl, lines = _fit(query, "bold", inner, sizes=(40, 36, 32), max_lines=2)
    lh = int(fl.size * 1.2)
    h = PAD * 2 + src.height + 18 + lh * len(lines)
    im = _card(width, h)
    m = 24
    im.alpha_composite(src, (m + (width - src.width) // 2, m + PAD))
    d = ImageDraw.Draw(im)
    y = m + PAD + src.height + 18
    for ln in lines:
        d.text((m + width / 2, y), ln, font=fl, fill=_st().text, anchor="ma")
        y += lh
    return _save(im, out)


def watermark(text: str, out: Path) -> tuple[Path, int, int]:
    f = font("bold", 36)
    w = int(f.getlength(text)) + 36
    im = Image.new("RGBA", (w, 56), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.text((18 + 2, 28 + 2), text, font=f, fill=(0, 0, 0, 120), anchor="lm")
    d.text((18, 28), text, font=f, fill=(255, 255, 255, _st().watermark_alpha), anchor="lm")
    return _save(im, out)


def render_cue(overlay_type: str, query: str, out: Path, assets: Path | None = None) -> tuple[Path, int, int]:
    if overlay_type in ("logo_card", "image"):
        p = find_asset(query, assets) if assets else None
        if p:
            return image_card(query, p, out)
        return text_card(query, out)
    if overlay_type == "chart_card":
        return chart_card(query, out)
    if overlay_type == "stat_card":
        return stat_card(query, out)
    if overlay_type == "tweet_card":
        return tweet_card(query, out)
    return text_card(query, out)


# --------------------------------------------------------------------------- stage
def build_overlays(score: ClipScore, out_dir: Path, *, assets: Path | None = None, seconds: float = 2.5,
                   y: int = 230) -> ClipOverlays:
    """Render one PNG per visual-proof cue and write `<clip>/overlays.json`. Positions are for the 1080x1920
    frame; split_hooks may move a card so it does not collide with the variant B headline."""
    out_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for i, cue in enumerate(score.visual_proof_cues):
        q = re.sub(r"\s+", " ", cue.query or "").strip()
        if not q:
            continue
        try:
            png, w, h = render_cue(cue.overlay_type, q, out_dir / f"proof_{i:02d}_{cue.overlay_type}.png", assets)
        except Exception as e:  # a bad font/asset never blocks the render
            log.warn(f"{score.candidate_id}: card {i} failed: {e}")
            continue
        items.append(OverlayItem(cue_index=i, png=str(png), t_source=cue.timestamp, seconds=seconds,
                                 x=(W - w) // 2, y=y, w=w, h=h, overlay_type=cue.overlay_type, text=q))
    ov = ClipOverlays(candidate_id=score.candidate_id, items=items)
    (out_dir / "overlays.json").write_text(json.dumps(ov.model_dump(), indent=2))
    return ov
