"""Look before you post: a vision check on the top picks.

Ranking so far only *reads* (transcript, loudness, chat). A clip can read great and look like nothing: a static
slide, a black screen, a webcam in a corner, two people off camera. Shorts are watched with the sound off at first,
so the opening has to look like something.

For the top K picks only, this makes one 2x2 contact sheet (4 frames across the window, ~768 px) and asks a vision
model, with the transcript, for:

    visual       0-10  is there something worth watching (faces, action, reaction, a visible object)?
    mute_hook    0-10  would the first seconds stop a thumb with the sound off?
    why          one short sentence

The score is blended in as a small nudge (CLIPENGINE_VISION_WEIGHT, default 0.15) so it breaks ties and sinks
visually dead clips; it never overrides the text ranking outright. Providers, in order:

    local   an Ollama vision model (qwen3-vl:4b, gemma4:e4b, qwen2.5vl:3b, ...)  free, ~20-60 s per sheet on CPU
    gemini  Gemini Flash-Lite under the hard budget cap (llm.py)                 ~$0.001 per sheet at list price

Off with CLIPENGINE_VISION=0. Fails open: any error leaves the ranking as it was.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from . import llm as L
from .util import log, run

VISION_PREFS = ["qwen3-vl:4b", "gemma4:e4b", "qwen2.5vl:3b", "qwen2.5vl:7b", "qwen3-vl:8b", "llava:7b"]
PROMPT = """You see 4 frames (left to right, top to bottom) from a {dur:.0f}-second vertical short clip, and its transcript.
Transcript: \"\"\"{text}\"\"\"
Score 0-10:
- visual: is there something worth watching (a clear face with expression, action, a reaction, a visible object
  or place)? A static slide, black or frozen screen, or empty room scores low.
- mute_hook: would the FIRST frame make someone stop scrolling with the sound off?
Return JSON: {{"visual": int, "mute_hook": int, "why": "one short sentence"}}"""


def mode() -> str:
    m = os.environ.get("CLIPENGINE_VISION", "auto").strip().lower()
    return "off" if m in {"0", "off", "false", "no"} else m


def contact_sheet(video: str, start: float, end: float, out: Path | None = None, tile: int = 384) -> bytes:
    """2x2 JPEG of 4 frames at 8 %, 33 %, 58 % and 83 % of the window."""
    with tempfile.TemporaryDirectory(prefix="ce_sheet_") as td:
        tmp = Path(td)
        frames = []
        for i, f in enumerate((0.08, 0.33, 0.58, 0.83)):
            t = start + (end - start) * f
            p = tmp / f"f{i}.jpg"
            run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                 "-frames:v", "1", "-vf", f"scale={tile}:{tile}:force_original_aspect_ratio=decrease,"
                 f"pad={tile}:{tile}:(ow-iw)/2:(oh-ih)/2", str(p)])
            frames.append(p)
        sheet = out or (tmp / "sheet.jpg")
        run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *sum((["-i", str(p)] for p in frames), []),
             "-filter_complex", "[0][1]hstack[t];[2][3]hstack[b];[t][b]vstack", "-q:v", "4", str(sheet)])
        return Path(sheet).read_bytes()


def pick_provider(models: list[str] | None = None) -> tuple[str, str] | None:
    """('local', model) | ('gemini', model) | None."""
    m = mode()
    if m == "off":
        return None
    if m in ("auto", "local"):
        from .rank import ollama_models
        have = ollama_models() if models is None else models
        names = set(have or []) | {x.split(":")[0] for x in (have or [])}
        want = os.environ.get("CLIPENGINE_VISION_MODEL")
        for v in ([want] if want else []) + VISION_PREFS:
            if v in names:
                return "local", v
        if m == "local":
            return None
    if m in ("auto", "gemini") and L.gemini_key() and L.remaining() > 0:
        return "gemini", L.DEFAULT_CLOUD
    return None


def _clamp(v) -> float:
    try:
        return max(0.0, min(10.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def judge(sheet: bytes, text: str, dur: float, provider: tuple[str, str]) -> dict:
    prompt = PROMPT.format(dur=dur, text=(text or "")[:1200])
    kind, model = provider
    if kind == "local":
        d = L.ollama_json(model, prompt, [sheet], num_predict=120)
    else:
        d = L.gemini_json(prompt, [sheet], model=model, max_out=120, purpose="vision check")
    v, mh = _clamp(d.get("visual")), _clamp(d.get("mute_hook"))
    return {"visual": v, "mute_hook": mh, "v": round((0.6 * v + 0.4 * mh) / 10, 3), "why": str(d.get("why", ""))[:160],
            "by": f"{kind}:{model}"}


def rerank(ranked: list[dict], part_paths: dict, k: int = 8, provider: tuple[str, str] | None = None,
           weight: float | None = None, sheet_fn=contact_sheet, resort: bool = True) -> dict:
    """Adds c['vision'] to the top k and nudges their score (and blue_score) by weight * (v - 0.5). Re-sorts the
    top k by the new score. Returns a summary for the run's meta."""
    provider = provider or pick_provider()
    if not provider or not ranked:
        return {"used": False}
    try:
        w = float(os.environ.get("CLIPENGINE_VISION_WEIGHT", weight if weight is not None else 0.15))
    except ValueError:
        log("vision check: CLIPENGINE_VISION_WEIGHT is not a number, using 0.15")
        w = 0.15
    top = ranked[:k]
    done, errors = 0, []
    for c in top:
        try:
            sheet = sheet_fn(part_paths[c["part"]], c["start"], c["end"])
            vj = judge(sheet, c.get("text", ""), c["end"] - c["start"], provider)
        except L.BudgetExceeded as e:   # cap reached: the rest of the top picks keep their free scores
            errors.append(str(e))
            log(f"vision check: spending cap reached ({e}); the remaining picks keep their free scores")
            break
        except Exception as e:  # fail open, per clip
            errors.append(f"{type(e).__name__}: {e}"[:120])
            continue
        c["vision"] = vj
        delta = w * (vj["v"] - 0.5)
        c["score"] = round(c.get("score", 0.0) + delta, 4)
        if "blue_score" in c:
            c["blue_score"] = round(c["blue_score"] + delta, 4)
        done += 1
    if resort:
        top.sort(key=lambda c: -c.get("score", 0.0))
        ranked[:k] = top
    if errors:
        log(f"vision check: {len(errors)} problem(s), first: {errors[0]}")
    return {"used": done > 0, "provider": ":".join(provider), "clips": done, "weight": w, "errors": errors[:3]}
