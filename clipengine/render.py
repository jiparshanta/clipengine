"""One ffmpeg pass per clip: layout segments -> 1080x1920 30fps, karaoke captions
(OpenShorts subtitles.generate_ass, Anton/yellow pop look), hook title PNG
(OpenShorts hooks.create_hook_image) and -14 LUFS loudness normalisation."""
from __future__ import annotations

import os
from pathlib import Path

from .reframe import segment_filter
from .util import FONTS, REPO, run


def caption_style(overrides: dict | None = None) -> dict:
    from subtitles import AUTO_CAPTION_STYLE
    st = dict(AUTO_CAPTION_STYLE)
    st.update(overrides or {})
    return st


def make_ass(words: list, start: float, end: float, out: Path, style: dict, split_ranges=None) -> Path:
    from subtitles import generate_ass
    transcript = {"segments": [{"words": [{"word": w.get("raw") or (" " + w["word"].strip()), "start": w["start"], "end": w["end"]}
                                          for w in words if w["end"] > start and w["start"] < end]}]}
    generate_ass(transcript, start, end, str(out), max_chars=style["max_chars"], max_duration=style["max_duration"],
                 alignment=style["alignment"], fontsize=style["font_size"], font_name=style["font_name"],
                 font_color=style["font_color"], border_color=style["border_color"],
                 border_width=style["border_width"], highlight_color=style["highlight_color"],
                 effect=style["effect"], base_opacity=style["base_opacity"], uppercase=style["uppercase"],
                 split_ranges=split_ranges, reveal=bool(style.get("reveal", False)), shadow=style.get("shadow", 0))
    return out


def make_hook(title: str, out: Path, style: str = "pill", scale: float = 1.0):
    from hooks import create_hook_image
    cwd = os.getcwd()
    os.chdir(REPO)  # hooks.py resolves fonts relative to the repo root
    try:
        _, w, h = create_hook_image(title, int(1080 * 0.86), str(out), font_scale=scale, style=style)
    finally:
        os.chdir(cwd)
    return out, w, h


HOOK_SLOTS = {"top": 210, "high": 150, "upper-third": 520, "middle": 860, "low": 1250}


def choose_hook_y(segments: list, box_w: int, box_h: int, position="auto") -> tuple[int, dict]:
    """Pick the hook's y so it covers as little head area as possible (time-weighted).
    position: auto | top | high | upper-third | middle | low | <pixels>."""
    if isinstance(position, (int, float)) or (isinstance(position, str) and position.isdigit()):
        return int(position), {}
    if position in HOOK_SLOTS:
        return (1370 - box_h if position == "low" else HOOK_SLOTS[position]), {}
    x0, x1 = (1080 - box_w) / 2, (1080 + box_w) / 2
    CAPTION_TOP = 1400  # burned captions (PlayResY 288, MarginV 43, Anton 34) occupy ~1430-1640
    slots = dict(HOOK_SLOTS, low=CAPTION_TOP - 30 - box_h)
    costs = {}
    # preference order; lower slots pay a small penalty so "top" wins ties
    for name, pen in (("top", 0.0), ("high", 0.01), ("upper-third", 0.05), ("middle", 0.08), ("low", 0.12)):
        y0 = slots[name]
        y1 = y0 + box_h
        if y1 > CAPTION_TOP - 10:  # never on top of the captions
            continue
        cost, total = 0.0, 0.0
        for sg in segments:
            d = sg["t1"] - sg["t0"]
            total += d
            heads = list(sg.get("heads") or [])
            if sg.get("layout") == "split":  # captions sit on the seam in split shots
                heads.append([0, 860, 1080, 1060])
            elif sg.get("layout") == "facecam":  # keep the hook off the cam/game seam
                heads.append([0, 620, 1080, 820])
            if not heads:
                continue
            ov = []
            for hx0, hy0, hx1, hy1 in heads:
                ix = max(0, min(x1, hx1) - max(x0, hx0))
                iy = max(0, min(y1, hy1) - max(y0, hy0))
                ov.append(ix * iy / max(1, (hx1 - hx0) * (hy1 - hy0)))
            cost += d * (sum(ov) / len(ov))
        costs[name] = round(cost / max(total, 1e-6) + pen, 4)
    best = min(costs, key=costs.get) if costs else "top"
    return int(slots[best]), costs


STRONG = set("""never always first last only biggest best worst million billion thousand hundred percent
dollars free secret wrong right crazy insane fired quit sold lost broke rich money zero huge massive every nobody
everyone everything nothing literally actually seriously important impossible""".split())


def punch_times(words: list, start: float, end: float, segments: list, title: str | None = None,
                every: float = 6.0, gap: float = 3.5, hold: float = 0.55) -> list[tuple[float, float]]:
    """Clip-relative (t0, t1) windows for punch-in zooms on key words: numbers, strong words, words of the
    hook, proper names, long words (best first). At most one per `every` seconds, >= `gap` apart, never in the first 0.6 s,
    and only over single-shot layouts (track / fit / native), never split / facecam seams."""
    hook = {w.strip(".,!?").lower() for w in (title or "").split() if len(w) > 3}
    okseg = [(sg["t0"], sg["t1"]) for sg in segments if sg.get("layout") in ("track", "fit", "native")]
    scored = []
    for i, w in enumerate(words):
        if w["start"] < start + 0.6 or w["end"] > end - 0.3:
            continue
        t = w["word"].strip().strip(".,!?\"'").lower()
        sc = 0.0
        if any(ch.isdigit() for ch in t):
            sc += 3
        if t in STRONG:
            sc += 2
        if t in hook:
            sc += 1.5
        raw = w["word"].strip()
        if raw[:1].isupper() and i > 0 and not words[i - 1]["word"].strip().endswith((".", "?", "!")) and len(t) > 3:
            sc += 1
        if len(t) >= 7:
            sc += 1  # long content words ("comfortable", "everyone's") carry the emphasis when nothing else does
        if sc >= 1:
            scored.append((sc, w["start"] - start, w["end"] - start))
    n_max = max(1, int((end - start) / every))
    picked = []
    for sc, a, b in sorted(scored, key=lambda x: -x[0]):
        if len(picked) >= n_max:
            break
        if all(abs(a - p[0]) >= gap for p in picked) and any(s0 <= a and b + hold <= s1 for s0, s1 in okseg):
            picked.append((round(a - 0.05, 3), round(b + hold, 3)))
    return sorted(picked)


def punch_filter(times: list, zoom: float = 0.10, ease: float = 0.12, W: int = 1080, H: int = 1920) -> str | None:
    """ffmpeg scale(eval=frame)+crop that eases into a centred `zoom` punch-in over each window."""
    if not times:
        return None
    pulses = "+".join(f"max(0,min(1,(t-{a})/{ease}))*max(0,min(1,({b}-t)/{ease}))" for a, b in times)
    z = f"(1+{zoom}*({pulses}))"
    return (f"scale=w='trunc({W}*{z}/2)*2':h='trunc({H}*{z}/2)*2':eval=frame:flags=bicubic,"
            f"crop={W}:{H}:(iw-{W})/2:(ih-{H})/2")


def _esc(p: str) -> str:
    return p.replace("\\", "/").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")


def render(src: str, start: float, end: float, segments: list, W: int, H: int, words: list, out: Path,
           title: str | None, hook_style: str = "pill", hook_seconds: float | None = None,
           caption_overrides: dict | None = None, captions: bool = True, loudnorm: bool = True,
           hook_y="auto", hook_scale: float = 1.35, crf: int = 20, preset: str = "veryfast",
           punch_ins: bool = False) -> dict:
    out = Path(out)
    tmp = out.with_suffix("")
    dur = end - start
    fg = []
    n = len(segments)
    fg.append(f"[0:v]fps=30,split={n}" + "".join(f"[i{k}]" for k in range(n)) if n > 1 else "[0:v]fps=30[i0]")
    for k, s in enumerate(segments):
        fg.append(f"[i{k}]trim=start={s['t0']:.3f}:end={min(s['t1'], dur):.3f},setpts=PTS-STARTPTS[t{k}]")
        fg.append(segment_filter(s, W, H, f"t{k}", f"v{k}", k))
    if n > 1:
        fg.append("".join(f"[v{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=0[vc]")
    else:
        fg.append("[v0]null[vc]")
    last = "vc"
    punches = punch_times(words, start, end, segments, title) if (punch_ins and words) else []
    pf = punch_filter(punches)
    if pf:  # zoom the picture only; captions and hook are drawn after, so they stay put
        fg.append(f"[vc]{pf}[vz]")
        last = "vz"
    ass_path = None
    if captions and words:
        splits = [(s["t0"], s["t1"]) for s in segments if s["layout"] == "split"]
        ass_path = make_ass(words, start, end, tmp.with_suffix(".ass"), caption_style(caption_overrides), splits)
        fg.append(f"[{last}]subtitles='{_esc(str(ass_path))}':fontsdir='{_esc(str(FONTS))}'[vs]")
        last = "vs"
    inputs = ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", src]
    hook_info = None
    if title:
        longest = max((len(w) for w in title.split()), default=0)
        scale = hook_scale if longest <= 13 else max(0.95, hook_scale * 13 / longest)  # long words must not wrap mid-word
        png, bw, bh = make_hook(title, tmp.with_suffix(".hook.png"), hook_style, scale)
        hook_y, hook_costs = choose_hook_y(segments, bw, bh, hook_y)
        inputs += ["-i", str(png)]
        en = f":enable='lte(t,{hook_seconds})'" if hook_seconds else ""
        fg.append(f"[{last}][1:v]overlay=x=(W-w)/2:y={hook_y}{en}[vh]")
        last = "vh"
        hook_info = {"png": str(png), "w": bw, "h": bh, "y": hook_y, "slot_costs": hook_costs,
                     "seconds": hook_seconds or round(dur, 2)}
    fg.append(f"[{last}]format=yuv420p[vout]")
    afilter = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" if loudnorm else "aresample=48000"
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *inputs,
           "-filter_complex", ";".join(fg), "-map", "[vout]", "-map", "0:a:0?", "-af", afilter,
           "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-profile:v", "high", "-r", "30",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-t", f"{dur:.3f}", str(out)]
    run(cmd, timeout=1800)
    return {"path": str(out), "ass": str(ass_path) if ass_path else None, "hook": hook_info,
            "filter": ";".join(fg), "punch_ins": punches}


def thumbnail(clip: Path, out: Path, t: float = 1.0):
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(clip),
         "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", str(out)])
    return out


_AE_SMOOTH: dict = {}


def _ae_has_smooth(exe: str) -> bool:
    """True when this auto-editor takes --smooth MINCUT (and no longer takes mincut= in --edit audio)."""
    if exe not in _AE_SMOOTH:
        try:
            r = run([exe, "--help"], check=False)
            _AE_SMOOTH[exe] = "--smooth" in (r.stdout or "") + (r.stderr or "")
        except Exception:
            _AE_SMOOTH[exe] = False
    return _AE_SMOOTH[exe]


def silence_cut(clip: Path, threshold: float = 0.03, mincut: float = 0.35, margin: float = 0.12) -> dict:
    """Remove dead air with auto-editor (Unlicense) after the burn: captions and hook are already in the
    pixels, so audio and captions stay in sync. Gaps shorter than `mincut` are kept (natural pauses).
    Returns {before, after, cut} seconds; a no-op if auto-editor is missing or nothing was cut."""
    import shutil
    import sys
    from .util import ffprobe
    clip = Path(clip)
    exe = shutil.which("auto-editor") or str(Path(sys.executable).parent / "auto-editor")
    before = ffprobe(clip)["duration"]
    if not Path(exe).exists():
        return {"before": before, "after": before, "cut": 0.0, "skipped": "auto-editor not installed"}
    tmp = clip.with_suffix(".cut.mp4")
    if _ae_has_smooth(exe):  # newer auto-editor (31.x): mincut moved from the audio edit to --smooth
        edit = ["--edit", f"audio:threshold={threshold}", "--smooth", f"{mincut}s"]
    else:
        edit = ["--edit", f"audio:threshold={threshold},mincut={mincut}s"]
    run([exe, str(clip), *edit, "--margin", f"{margin}s", "--progress", "none", "--no-open", "-o", str(tmp)],
        timeout=900)
    after = ffprobe(tmp)["duration"]
    if before - after < 0.3:
        tmp.unlink(missing_ok=True)
        return {"before": before, "after": before, "cut": 0.0}
    tmp.replace(clip)
    return {"before": round(before, 2), "after": round(after, 2), "cut": round(before - after, 2)}
