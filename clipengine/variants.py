"""Turn a bandit spec into a concrete clip variant, and the 'context card' originality intro.

spec dims (see bandit.ARMS): hook_style, start_mode, length_mode, caption_style, context_card.
"""
from __future__ import annotations

import re
from pathlib import Path

from .util import FONTS, run

CONTRARIAN = re.compile(r"^(why|stop|never|don'?t|nobody|no one|everyone|forget|the truth|you'?re wrong|it'?s not)\b", re.I)


def hook_style(text: str) -> str:
    t = (text or "").strip()
    if t.endswith("?"):
        return "question"
    if CONTRARIAN.search(t):
        return "contrarian"
    has_num = bool(re.search(r"\d|\b(million|billion|thousand|hundred)\b", t, re.I))
    if has_num:  # names alone are common; the number is what the playbook pattern hinges on
        return "name+number"
    return "statement"


def pick_hook(options: list[dict], fallback: str, want: str, want_format: str | None = None) -> tuple[str, str]:
    """(hook text, its actual style). Prefer a wanted hook format, then a wanted style; else the top option."""
    from . import hook_formats as HF
    if want_format and want_format != HF.NONE:
        hit = HF.pick_option(options, fallback, want_format)
        if hit:
            return hit, hook_style(hit)
    for o in options or []:
        if hook_style(o["text"]) == want:
            return o["text"], want
    top = (options or [{"text": fallback}])[0]["text"] or fallback
    return top, hook_style(top)


def window(c: dict, sents: list[dict], spec: dict, min_len: float, trim_to: float = 30.0,
           lead: float = 0.12, tail: float = 0.35) -> tuple[float, float, str, str]:
    """(start, end, start_mode_used, length_mode_used) inside the part. Modes fall back to the original
    when they would make the clip shorter than the brief's minimum."""
    start, end = c["start"], c["end"]
    s0, s1 = c.get("s0"), c.get("s1")
    sm, lm = "picked", "full"
    if spec.get("start_mode") == "late" and s0 is not None and s1 is not None and s1 > s0:
        ns = sents[s0 + 1]["start"] - lead
        if end - ns >= min_len:
            start, s0, sm = ns, s0 + 1, "late"
    if spec.get("length_mode") == "trim" and s0 is not None and s1 is not None and end - start > trim_to:
        for j in range(s1, s0, -1):
            ne = sents[j - 1]["end"] + tail
            if ne - start <= trim_to and ne - start >= min_len:
                end, lm = ne, "trim"
                break
    return round(start, 3), round(end, 3), sm, lm


def caption_overrides(style: str) -> dict:
    """OpenShorts CAPTION_PRESETS mapped to render.make_ass fields (default = ClipEngine's own look)."""
    if style in (None, "", "default"):
        return {}
    from subtitles import CAPTION_PRESETS
    p = CAPTION_PRESETS[style]
    keys = ("font_name", "font_size", "highlight_color", "border_width", "effect", "uppercase", "max_chars",
            "reveal", "shadow", "base_opacity")
    return {k: p[k] for k in keys if k in p}


def series_label(campaign: str | None, title: str | None, talent: list | None = None) -> str:
    who = (talent or [None])[0] or (title or "").split("|")[0].split(":")[0].strip()
    who = re.sub(r"\s+", " ", who)[:40]
    return f"{who} · daily breakdown" if who else f"{campaign or 'Clip'} · daily breakdown"


def context_card(text: str, sub: str, out: Path, seconds: float = 1.2) -> Path:
    """A 1080x1920 card video (text + subline, silent stereo audio) to prepend: makes the post an
    edited, labelled piece instead of a pure re-upload."""
    from PIL import Image, ImageDraw, ImageFont
    out = Path(out)
    png = out.with_suffix(".png")
    im = Image.new("RGB", (1080, 1920), (14, 16, 20))
    d = ImageDraw.Draw(im)
    big = ImageFont.truetype(str(FONTS / "Anton-Regular.ttf"), 96)
    small = ImageFont.truetype(str(FONTS / "Montserrat-ExtraBold.ttf"), 44)
    lines, cur = [], ""
    for w in text.upper().split():
        t = (cur + " " + w).strip()
        if d.textlength(t, font=big) > 920 and cur:
            lines.append(cur)
            cur = w
        else:
            cur = t
    lines.append(cur)
    y = 860 - 60 * len(lines)
    d.rectangle([80, y - 40, 92, y + 120 * len(lines) - 30], fill=(255, 92, 47))
    for ln in lines:
        d.text((120, y), ln, font=big, fill=(240, 240, 232))
        y += 120
    d.text((120, y + 20), sub, font=small, fill=(255, 122, 84))
    im.save(png)
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-loop", "1", "-t", f"{seconds}", "-i", str(png),
         "-f", "lavfi", "-t", f"{seconds}", "-i", "anullsrc=r=48000:cl=stereo",
         "-vf", "fps=30,format=yuv420p,fade=t=out:st=%.2f:d=0.25" % (seconds - 0.25),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-shortest", str(out)])
    return out


def prepend(card: Path, clip: Path, out: Path) -> Path:
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(card), "-i", str(clip),
         "-filter_complex", "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[v][a]", "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", "30", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", str(out)])
    return out
