"""Three hook variants per clip, each a finished 1080x1920 MP4.

Only clips scored `V2_TENSION_RENDER` (8.0) or higher are rendered. For each one:

* `<clip>_A_result_first.mp4`: the first 2.5 s of the climax, then a 2x "rewind" of that moment with a whoosh,
  then the clip from setup to payoff.
* `<clip>_B_headline.mp4`: the clip from setup to payoff with the dark headline card and a slow 1.00 -> 1.05 zoom
  over the first 3 s.
* `<clip>_C_cold_open.mp4`: intros stripped: starts at the start of the sentence leading into the climax (or at
  the first non-filler word), keeping the brief's minimum length.

All three share: v1's active-speaker 9:16 reframe (`clipengine.reframe`), v1 karaoke captions, the proof cards
from `inject_context`, an optional watermark, loudness normalised to -14 LUFS, and an optional loop trim (ends on
the last full word with short audio fades) when the scorer says the clip can loop.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from .. import log
from ..config import Settings
from ..schemas import CampaignBrief, ClipOverlays, ClipScore, Piece, SourceInfo, VariantResult
from . import ffmpeg_cmd as fc
from . import inject_context as ic
from . import sfx as sfx_mod
from .transcribe import text_between, words_between

FILLER = {"so", "um", "uh", "uhm", "okay", "ok", "alright", "anyway", "anyways", "like", "yeah", "well", "hey",
          "guys", "hi", "hello", "welcome", "and", "but", "right", "now", "basically", "actually", "listen"}


# --------------------------------------------------------------------------- timing helpers (pure)
def cold_open_start(score: ClipScore, transcript: dict, min_len: float) -> float:
    """Latest sentence start that is >= 4 s before the climax and still leaves `min_len` seconds; else the first
    non-filler word after setup; else setup."""
    S, C, P = score.setup_start, score.climax_start, score.payoff_end
    starts = [s["start"] for s in transcript.get("segments", []) if S <= s["start"] <= C - 4.0 and P - s["start"] >= min_len]
    if starts:
        return max(starts)
    for w in words_between(transcript, S, C):
        tok = re.sub(r"[^a-z']", "", w["word"].lower())
        if tok and tok not in FILLER:
            return max(S, w["start"] - 0.15) if P - w["start"] >= min_len else S
    return S


def loop_end(score: ClipScore, transcript: dict) -> float:
    """End on the end of the last full word before payoff_end (so the loop restarts on a clean cut)."""
    ws = [w for w in words_between(transcript, score.setup_start, score.payoff_end) if w["end"] <= score.payoff_end + 0.05]
    if not ws:
        return score.payoff_end
    return min(score.payoff_end, ws[-1]["end"] + 0.12)


def variant_pieces(kind: str, score: ClipScore, transcript: dict, *, hook_s: float = 2.5, min_len: float = 20.0,
                   loop: bool = False, max_len: float | None = None) -> list[Piece]:
    S, C = score.setup_start, score.climax_start
    P = loop_end(score, transcript) if loop else score.payoff_end
    if kind == "A_result_first":
        h = min(hook_s, max(0.5, P - C))
        extra = h * 1.5                       # climax hook + 2x rewind
        if max_len and (P - S) + extra > max_len:
            # keep the brief's max length: start the body later (never past 3 s before the climax)
            S = min(max(S, P + extra - max_len), max(S, C - 3.0))
        return [Piece(src_start=C, src_end=C + h, role="climax"), Piece(src_start=C, src_end=C + h, role="rewind"),
                Piece(src_start=S, src_end=P, role="body")]
    if kind == "B_headline":
        return [Piece(src_start=S, src_end=P, role="body")]
    if kind == "C_cold_open":
        return [Piece(src_start=cold_open_start(score, transcript, min(min_len, P - S)), src_end=P, role="body")]
    raise ValueError(kind)


def out_words(pieces: list[Piece], transcript: dict) -> list[dict]:
    """Words on the OUTPUT timeline (rewind pieces carry no captions)."""
    out, acc = [], 0.0
    for p in pieces:
        if p.role == "rewind":
            acc += p.duration / 2.0
            continue
        for w in words_between(transcript, p.src_start, p.src_end):
            a, b = max(w["start"], p.src_start), min(w["end"], p.src_end)
            if b - a < 0.04:
                continue
            out.append({"word": w["word"].strip(), "raw": w["word"] if w["word"].startswith(" ") else " " + w["word"],
                        "start": round(acc + a - p.src_start, 3), "end": round(acc + b - p.src_start, 3)})
        acc += p.duration
    return out


def hms(t: float) -> str:
    t = max(0.0, float(t))
    h, rem = divmod(int(round(t)), 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def with_tags(text: str, tags: list[str], limit: int) -> tuple[str, list[str]]:
    """Append the brief's required @mentions/#hashtags that the caption lacks, within the platform limit.
    Returns (caption, tags that did not fit)."""
    out, missing = text.strip(), []
    for t in tags:
        if not t or re.search(rf"(?<![\w#@]){re.escape(t)}(?!\w)", out, re.I):
            continue
        cand = f"{out} {t}".strip()
        if len(cand) <= limit:
            out = cand
        else:
            missing.append(t)
    return out, missing


def post_kit(score: ClipScore, brief: CampaignBrief, res: VariantResult, *, clip_id: str, src: SourceInfo,
             brand: str | None = None, language: str | None = None) -> dict:
    """Everything a poster needs next to the video: headline, captions per platform, the comment to pin."""
    from ..schemas import CAPTION_LIMITS
    caps, missing = {}, {}
    for k, lim in CAPTION_LIMITS.items():
        caps[k], miss = with_tags(getattr(score.caption_copy, k), brief.required_tags, lim)
        if miss:
            missing[k] = miss
    problems = list(score.headline_problems) + list(score.copy_problems)
    problems += [f"{k}: required tags did not fit ({', '.join(v)})" for k, v in missing.items()]
    return {"clip_id": clip_id, "variant": res.kind, "video": Path(res.path).name,
            "thumbnail": Path(res.thumb).name if res.thumb else None, "duration": res.duration,
            "hook_headline": score.hook_headline, "pinned_comment_bait": score.pinned_comment_bait,
            "captions": caps, "required_tags": brief.required_tags, "tension_score": score.tension_score,
            "campaign_id": brief.campaign_id, "brand_profile": brand, "language": language or brief.caption_language,
            "source": {"ref": src.ref, "title": src.title, "uploader": src.uploader,
                       "start": round(score.setup_start, 2), "end": round(score.payoff_end, 2),
                       "start_hms": hms(score.setup_start), "climax_hms": hms(score.climax_start),
                       "end_hms": hms(score.payoff_end)},
            "problems": problems}


def write_post_kit(kit: dict, mp4: Path) -> Path:
    p = mp4.with_name(mp4.stem + ".post_kit.json")
    p.write_text(json.dumps(kit, indent=2, ensure_ascii=False))
    return p


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s).strip("_")[:60] or "clip"


# --------------------------------------------------------------------------- render
def _plan(src: SourceInfo, part, a: float, b: float, settings: Settings) -> dict:
    """v1 reframe plan for [a, b] (source timeline); times in the result are relative to a."""
    dur = b - a
    if src.audio_only:
        return {"segments": [{"t0": 0.0, "t1": dur, "layout": "fit"}], "first": {}}
    if not settings.reframe:
        lay = "native" if src.width / max(1, src.height) < 0.7 else "fit"
        return {"segments": [{"t0": 0.0, "t1": dur, "layout": lay}], "first": {}}
    try:
        from clipengine import reframe
        return reframe.plan(part.path, a - part.offset, b - part.offset, src.width, src.height)
    except Exception as e:  # missing models / libs: fall back to a blurred-backdrop fit
        log.warn(f"reframe unavailable ({type(e).__name__}: {e}); using a centred fit layout")
        lay = "native" if src.width / max(1, src.height) < 0.7 else "fit"
        return {"segments": [{"t0": 0.0, "t1": dur, "layout": lay}], "first": {}}


def _captions(words: list[dict], total: float, out: Path, style: dict | None = None) -> Path | None:
    if not words:
        return None
    from clipengine import render
    return render.make_ass(words, 0.0, total, out, style or render.caption_style())


def render_clip(score: ClipScore, src: SourceInfo, overlays: ClipOverlays, transcript: dict, brief: CampaignBrief,
                settings: Settings, out_dir: Path, *, name: str, kinds: tuple[str, ...] | None = None,
                loop: bool | None = None, compliance: bool = True, brand=None,
                captions_override=None) -> list[VariantResult]:
    """Render the variants. `brand` is a monetization.brands.BrandProfile (cards, headline, watermark, captions);
    `captions_override(pieces, total, work, kind) -> (ass_path, extra)` replaces the karaoke captions (used by
    localize for translated subtitles)."""
    with ic.use_style(brand.card_style() if brand else None):
        return _render_clip(score, src, overlays, transcript, brief, settings, out_dir, name=name, kinds=kinds,
                            loop=loop, compliance=compliance, brand=brand, captions_override=captions_override)


def _render_clip(score: ClipScore, src: SourceInfo, overlays: ClipOverlays, transcript: dict, brief: CampaignBrief,
                 settings: Settings, out_dir: Path, *, name: str, kinds, loop, compliance, brand,
                 captions_override) -> list[VariantResult]:
    from ..schemas import VARIANT_KINDS
    kinds = kinds or VARIANT_KINDS
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "_work" / name
    work.mkdir(parents=True, exist_ok=True)
    loop = score.loop_possible if loop is None else loop
    a = min(score.setup_start, score.climax_start)
    b = score.payoff_end
    part = None
    if not src.audio_only:
        part = src.part_for(a, b)
        if part is None:
            raise RuntimeError(f"no downloaded video covers {a:.1f}-{b:.1f}s")
    media = part.path if part else src.wav
    media_off = part.offset if part else src.wav_offset
    plan = _plan(src, part, a, b, settings)
    segs = plan.get("segments") or [{"t0": 0.0, "t1": b - a, "layout": "fit"}]
    (work / "reframe.json").write_text(json.dumps(plan, default=float))

    # headline card (variant B) and watermark
    hl_png, hl_w, hl_h = ic.headline_card(score.hook_headline, work / "headline.png")
    try:
        from clipengine import render
        hl_y, _ = render.choose_hook_y(segs, hl_w, hl_h)
    except Exception:
        hl_y = 210
    wm, wm_xy = None, (40, 1800)
    if brief.watermark_text:
        wm, wm_w, wm_h = ic.watermark(brief.watermark_text, work / "watermark.png")
        if brand:
            wm_xy = brand.watermark_xy(wm_w, wm_h)
    cap_style = brand.caption_style() if brand else None
    sfx = sfx_mod.whoosh(work.parent)

    results: list[VariantResult] = []
    for kind in kinds:
        pieces = variant_pieces(kind, score, transcript, hook_s=settings.hook_a_seconds,
                                min_len=brief.min_clip_seconds, loop=loop, max_len=brief.max_clip_seconds)
        rel = [(p.src_start - a, p.src_end - a, p.role) for p in pieces]
        total = fc.output_duration(rel)
        words = out_words(pieces, transcript)
        subs: dict[str, str] = {}
        if captions_override is not None:
            ass, subs = captions_override(pieces, total, work, kind)
        else:
            ass = _captions(words, total, work / f"{kind}.ass", cap_style)
        timed: list[fc.TimedOverlay] = []
        busy_until = settings.headline_seconds + 0.1 if kind == "B_headline" else 0.0
        hook_end = pieces[0].duration if kind == "A_result_first" else 0.0
        for it in overlays.items:
            t = fc.map_time(it.t_source - a, rel)
            if t is None:
                continue
            secs = it.seconds
            if t < hook_end:  # in A's climax hook: never let a card run over the rewind
                secs = hook_end - t
                if secs < 1.0:  # too short there: show it when the moment plays again in the body
                    t = fc.map_time(it.t_source - a, rel[2:])
                    if t is None:
                        continue
                    t += hook_end * 1.5
                    secs = it.seconds
            t = max(t, busy_until)
            if t + 0.5 > total:
                continue
            timed.append(fc.TimedOverlay(png=it.png, start=round(t, 3), seconds=min(secs, total - t),
                                         x=it.x, y=hl_y if kind != "B_headline" else max(hl_y, it.y)))
            busy_until = t + secs + 0.1
        out = out_dir / f"{name}_{kind}.mp4"
        spec = fc.VariantSpec(
            src=media, src_w=src.width or 1080, src_h=src.height or 1920, input_start=a - media_off,
            input_duration=b - a, pieces=rel, segments=segs, out=str(out), audio_only=src.audio_only,
            ass=str(ass) if ass else None, fonts_dir=str(ic.fonts_dir()), overlays=timed,
            headline_png=str(hl_png) if kind == "B_headline" else None, headline_seconds=settings.headline_seconds,
            headline_y=hl_y, zoom_to=settings.zoom_to if kind == "B_headline" else None,
            zoom_seconds=settings.headline_seconds, sfx=str(sfx), watermark_png=str(wm) if wm else None,
            watermark_xy=wm_xy, loop_fade=loop, preset=settings.x264_preset, crf=settings.crf)
        cmd = fc.variant_cmd(spec)
        (work / f"{kind}.cmd.json").write_text(json.dumps(cmd))
        with log.stage(f"render {kind}", clip=name):
            r = subprocess.run(cmd, capture_output=True, text=True)
        err = (r.stderr or "").strip()
        ok = r.returncode == 0 and out.exists() and out.stat().st_size > 1000
        res = VariantResult(kind=kind, path=str(out), duration=round(total, 3), pieces=pieces,
                            ffmpeg_ok=ok and not err, error=err[-2000:] or None)
        if ok and subs:   # sidecar subtitle tracks next to the mp4: <clip>_<kind>.<lang>.srt / .ass
            lang = subs.get("lang") or "sub"
            for ext in ("srt", "ass"):
                if subs.get(ext):
                    dst = out.with_name(f"{out.stem}.{lang}.{ext}")
                    shutil.copyfile(subs[ext], dst)
                    res.subtitles[ext] = str(dst)
        if ok and not src.audio_only:
            res.loudness = _fix_loudness(out)
        if ok:
            thumb = out.with_suffix(".jpg")
            subprocess.run(fc.thumb_cmd(str(out), str(thumb), min(1.0, total / 2)), capture_output=True)
            res.thumb = str(thumb) if thumb.exists() else None
            if compliance:
                res.compliance = _compliance(res, score, transcript, brief, plan, ass, kind, src)
            res.post_kit = str(write_post_kit(post_kit(score, brief, res, clip_id=name, src=src,
                                                       brand=brand.name if brand else brief.brand_profile,
                                                       language=subs.get("lang")), out))
        else:
            log.warn(f"{name} {kind}: ffmpeg failed: {err[-600:]}")
        results.append(res)
    return results


def _fix_loudness(path: Path, target: float = -14.0, tol: float = 1.0) -> float | None:
    """Single-pass loudnorm is dynamic and can land a couple of LU off on short, punchy clips. Measure the delivered
    file and, when it is more than `tol` LU off, apply a linear second pass (audio only, video stream-copied)."""
    r = subprocess.run(fc.loudness_measure_cmd(str(path)), capture_output=True, text=True)
    m = fc.parse_loudnorm_json(r.stderr)
    if not m:
        return None
    try:
        level = float(m["input_i"])
    except (KeyError, ValueError):
        return None
    if abs(level - target) <= tol:
        return round(level, 2)
    tmp = path.with_name(path.stem + ".ln.mp4")
    r2 = subprocess.run(fc.loudnorm_fix_cmd(str(path), str(tmp), m), capture_output=True, text=True)
    if r2.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1000:
        tmp.replace(path)
        log.event(f"{path.name}: loudness {level:.1f} -> {target:.0f} LUFS (second pass)")
        return target
    tmp.unlink(missing_ok=True)
    log.warn(f"{path.name}: loudness second pass failed: {(r2.stderr or '')[-300:]}")
    return round(level, 2)


def _compliance(res: VariantResult, score: ClipScore, transcript: dict, brief: CampaignBrief, plan: dict,
                ass: Path | None, kind: str, src: SourceInfo) -> dict | None:
    try:
        from clipengine import compliance
        b1 = brief.to_v1()
        tags = " ".join(brief.required_tags)
        clip = {"path": res.path, "title": score.hook_headline, "caption": f"{score.hook_headline} {tags}".strip(),
                "transcript": text_between(transcript, score.setup_start, score.payoff_end),
                "source_start": score.setup_start, "source_end": score.payoff_end, "ass": str(ass) if ass else None,
                "plan_first": plan.get("first") or {}, "source_id": src.ref,
                "hook": {"seconds": 3.0} if kind == "B_headline" else ({"seconds": 2.5} if kind == "A_result_first" else None)}
        rep = compliance.check_clip(b1, clip)
        rep.pop("_dhash", None)
        if kind == "C_cold_open":  # the cold open IS the hook: no headline card by design
            for c in rep.get("checks", []):
                if c.get("id") == "hook" and c.get("status") == "FAIL":
                    c["status"], c["detail"] = "MANUAL", "cold open: no headline card by design, check the first 3 s by eye"
            fails = sum(1 for c in rep.get("checks", []) if c.get("status") == "FAIL")
            rep["fails"], rep["status"] = fails, ("FAIL" if fails else "PASS")
        return {"status": rep.get("status"), "fails": rep.get("fails"), "warns": rep.get("warns"), "checks": [{k: c.get(k) for k in ("id", "status", "detail")}
                                                         for c in rep.get("checks", [])]}
    except Exception as e:
        log.warn(f"compliance check failed: {type(e).__name__}: {e}")
        return {"status": "ERROR", "error": str(e)[:300]}
