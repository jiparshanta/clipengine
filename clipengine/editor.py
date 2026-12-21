"""Timeline editor for one rendered clip: the data model (an edit project) and its ffmpeg render.

A project is plain JSON kept next to the run (``<run>/edits/<clip>.json``). It describes the finished video as:

* ``segments``  pieces of source video, in order: source range (``in``/``out`` in source seconds), speed,
  volume, mute, framing (auto layout from the pipeline, fill with pan/zoom, or fit with a blurred / solid
  backdrop), mirror and the transition into the next segment. Trim, split, delete, reorder and adding pieces
  of other clips from the same run are all edits of this list.
* ``captions``  word-level captions: each word keeps its source time, so trimming or reordering moves its
  caption with it; text, timing and visibility of every word can be edited. ``style`` is the full caption
  look (font from fonts/, size, colours, outline, shadow, box, effect, words per line, position...).
* ``texts`` / ``images``  free text and picture overlays with their own times, position and animation.
* ``hook``, ``punch_ins``, ``look`` (colour presets and adjustments), ``audio`` (master volume, fades,
  background music with ducking, loudness), ``canvas`` (9:16, 1:1, 4:5, 16:9).

The browser previews edits live on a small proxy of each source; ``render()`` turns the project into one
ffmpeg command for an exact preview or the final export, which is saved as a new version of the clip
(the same version list the chat edits use, so undo / version picking keep working).

Nothing here calls a model or the network.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import subprocess
import threading
import uuid
from pathlib import Path

from .util import FONTS, ffprobe, run, write_json

SCHEMA = 1
HANDLE = float(os.environ.get("CLIPENGINE_EDITOR_HANDLE") or 20)  # seconds of extra source around a clip
ASPECTS = {"9:16": (1080, 1920), "1:1": (1080, 1080), "4:5": (1080, 1350), "16:9": (1920, 1080)}
FPS = 30
TRANSITIONS = ("none", "fade", "fadeblack", "fadewhite", "dissolve", "wipeleft", "wiperight", "wipeup", "wipedown",
               "slideleft", "slideright", "slideup", "slidedown", "smoothleft", "smoothright", "circleopen",
               "circleclose", "radial", "pixelize", "zoomin", "hblur", "squeezeh", "coverleft", "revealright")
LOOKS = {
    "none": "",
    "warm": "colorbalance=rs=0.07:gs=0.02:bs=-0.07:rm=0.05:bm=-0.04",
    "cool": "colorbalance=rs=-0.06:bs=0.07:bm=0.05",
    "vivid": "eq=saturation=1.35:contrast=1.06",
    "punchy": "eq=contrast=1.15:saturation=1.2,unsharp=5:5:0.5",
    "cinematic": "curves=preset=medium_contrast,colorbalance=rs=-0.05:bs=0.06:rh=0.06:bh=-0.06",
    "vintage": "curves=preset=vintage",
    "faded": "curves=all='0/0.08 1/0.92',eq=saturation=0.85",
    "bw": "hue=s=0",
    "noir": "hue=s=0,eq=contrast=1.3",
}
EFFECTS = ("none", "pop", "glow", "box", "highlight")
ANIMS = ("none", "fade", "pop", "slide", "typewriter")
HOOK_STYLES = ("pill", "classic", "dark", "yellow", "red", "outline", "outline_yellow")
FRAME_MODES = ("auto", "fill", "fit")
BG_MODES = ("blur", "color")
ASSET_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}\.(png|jpg|jpeg|webp|mp3|m4a|wav|ogg|aac|opus|mp4|mov|webm|m4v)$")
COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
IMAGE_EXT = ("png", "jpg", "jpeg", "webp")
AUDIO_EXT = ("mp3", "m4a", "wav", "ogg", "aac", "opus")
VIDEO_EXT = ("mp4", "mov", "webm", "m4v")
# voice effects on the clip's own sound (ffmpeg audio filters)
VOICES = {
    "none": "",
    "deep": "rubberband=pitch=0.8:formant=preserved",
    "high": "rubberband=pitch=1.45:formant=preserved",
    "chipmunk": "rubberband=pitch=1.8",
    "robot": "afftfilt=real='hypot(re,im)*sin(0)':imag='hypot(re,im)*cos(0)':win_size=512:overlap=0.75",
    "radio": "highpass=f=300,lowpass=f=3400,acompressor=threshold=0.1:ratio=6:makeup=2",
    "phone": "highpass=f=500,lowpass=f=2800,acrusher=bits=10:mode=log:aa=1,volume=1.4",
    "megaphone": "highpass=f=700,lowpass=f=3200,acompressor=threshold=0.05:ratio=10:makeup=3,volume=0.8",
    "echo": "aecho=0.8:0.85:140|280:0.35|0.18",
    "hall": "aecho=0.8:0.9:50|90|130|170|210:0.35|0.28|0.21|0.14|0.08",
}
DENOISE = "afftdn=nf=-25:tn=1"
ENHANCE = ("highpass=f=80,acompressor=threshold=0.125:ratio=3:attack=10:release=150:makeup=1.6,"
           "equalizer=f=3200:t=q:w=1.4:g=3,equalizer=f=200:t=q:w=1:g=-2")
MAX_KEYS = 20
# green screen: key colour presets and the despill type for each dominant channel
KEY_PRESETS = {"green": "#00FF00", "blue": "#0047BB"}
_lock = threading.Lock()


# ---------------------------------------------------------------- caption presets (editor names)

def caption_presets() -> dict:
    """Preset name -> full caption style. The pipeline's looks plus a few more short-form ones."""
    from subtitles import CAPTION_PRESETS
    base = default_caption_style()
    out = {}
    for name, p in CAPTION_PRESETS.items():
        st = dict(base)
        st.update({k: p[k] for k in p if k in base})
        if "font_size" in p:
            st["font_size"] = p["font_size"]
        out[name] = st
    more = {
        "beast": {"font_name": "Luckiest Guy", "font_size": 50, "highlight_color": "#FFE500", "border_width": 4,
                  "shadow": 2, "effect": "pop", "uppercase": True, "max_chars": 12},
        "neon": {"font_name": "Poppins Black", "font_size": 42, "font_color": "#FFFFFF", "highlight_color": "#39FF14",
                 "border_width": 2, "effect": "glow", "uppercase": True, "max_chars": 12},
        "boxed": {"font_name": "Poppins ExtraBold", "font_size": 38, "font_color": "#FFFFFF",
                  "highlight_color": "#FFE500", "border_width": 0, "bg_color": "#000000", "bg_opacity": 0.7,
                  "effect": "none", "uppercase": False, "max_chars": 18},
        "comic": {"font_name": "Bangers", "font_size": 52, "highlight_color": "#FF3B30", "border_width": 4,
                  "effect": "pop", "uppercase": True, "max_chars": 14},
        "bebas": {"font_name": "Bebas Neue", "font_size": 60, "highlight_color": "#00E5FF", "border_width": 3,
                  "effect": "pop", "uppercase": True, "max_chars": 16},
        "marker": {"font_name": "Permanent Marker", "font_size": 40, "highlight_color": "#FF7A00",
                   "border_width": 3, "effect": "none", "uppercase": False, "max_chars": 14},
        "minimal": {"font_name": "Poppins ExtraBold", "font_size": 30, "highlight_color": "#FFFFFF",
                    "border_width": 0, "shadow": 1, "effect": "none", "uppercase": False, "base_opacity": 1.0,
                    "max_chars": 22},
    }
    for name, p in more.items():
        st = dict(base)
        st.update(p)
        out[name] = st
    return out


def default_caption_style() -> dict:
    from .render import caption_style
    st = caption_style()
    return {"font_name": st["font_name"], "font_size": st["font_size"], "font_color": st["font_color"],
            "highlight_color": st["highlight_color"], "border_color": st["border_color"],
            "border_width": st["border_width"], "shadow": 0, "effect": st["effect"], "uppercase": st["uppercase"],
            "max_chars": st["max_chars"], "max_duration": st["max_duration"], "base_opacity": st["base_opacity"],
            "reveal": False, "bg_color": "#000000", "bg_opacity": 0.0, "alignment": st["alignment"],
            "margin_v": 43}


# ---------------------------------------------------------------- helpers

def _id(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


def _num(v, lo, hi, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(x) or math.isinf(x):
        return default
    return max(lo, min(hi, x))


def _color(v, default):
    return v if isinstance(v, str) and COLOR_RE.match(v) else default


def _choice(v, allowed, default):
    return v if v in allowed else default


def _text(v, n=300):
    return str(v if v is not None else "")[:n]


def edits_dir(run_dir: Path) -> Path:
    d = Path(run_dir) / "edits"
    d.mkdir(exist_ok=True)
    return d


def _stem(clip: str) -> str:
    return Path(str(clip)).stem.split(".v")[0]


def project_path(run_dir: Path, clip: str) -> Path:
    return edits_dir(run_dir) / f"{_stem(clip)}.json"


# ---------------------------------------------------------------- building a project from a clip

def _scores(run_dir: Path) -> dict:
    return json.loads((Path(run_dir) / "scores.json").read_text())


def _probe(path: str) -> dict:
    try:
        return ffprobe(path)
    except Exception:
        return {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "has_audio": True}


def _source_from_row(d: dict, row: dict, sid: str) -> dict:
    lay = []
    for sg in row.get("layout") or []:
        x = {k: v for k, v in sg.items() if k not in ("t0", "t1")}
        x["t0"], x["t1"] = round(row["start"] + sg["t0"], 3), round(row["start"] + sg["t1"], 3)
        lay.append(x)
    info = _probe(row["part_path"])
    return {"id": sid, "clip": _stem(row["path"]), "path": row["part_path"], "transcript": row.get("transcript_path"),
            "w": int(d.get("src_width") or info["width"] or 1920), "h": int(d.get("src_height") or info["height"] or 1080),
            "duration": round(info["duration"] or (row["end"] + HANDLE), 3), "has_audio": bool(info["has_audio"]),
            "layout": lay}


def _words_for(src: dict, a: float, b: float) -> list:
    try:
        from .transcribe import flat_words
        ws = flat_words(json.loads(Path(src["transcript"]).read_text()))
    except Exception:
        return []
    return [{"id": _id("w"), "src": src["id"], "t0": round(w["start"], 3), "t1": round(w["end"], 3), "text": w["word"],
             "hidden": False} for w in ws if w["end"] > a and w["start"] < b]


def from_clip(run_dir: Path, clip: str, original: bool = False) -> dict:
    """A fresh project that reproduces the clip's current version (or the original render)."""
    from .clipedit import _find, _state
    from .edit import _brief
    run_dir = Path(run_dir)
    d = _scores(run_dir)
    row = _find(d, clip)
    opts = d.get("render_opts") or {}
    if original:
        row = dict(row, version=1 if row.get("versions") else 0)
    st = _state(row, opts)
    brief = _brief(d)
    cl = brief["clip"]
    src = _source_from_row(d, row, "s1")
    src["window"] = [round(max(0.0, st["start"] - HANDLE), 3), round(min(src["duration"], st["end"] + HANDLE), 3)]
    co = dict(st.get("caption_overrides") or {})
    preset = co.pop("_preset", None) or opts.get("caption_preset") or "default"
    style = default_caption_style()
    presets = caption_presets()
    if preset in presets:
        style.update(presets[preset])
    scale = co.pop("font_size_scale", None)
    style.update({k: v for k, v in co.items() if k in style})
    if scale:
        style["font_size"] = int(round(style["font_size"] * scale))
    frame = {"mode": "fit" if st.get("layout") == "fit" else "auto", "cx": 0.5, "cy": 0.5, "zoom": 1.0, "flip": False}
    take = st.get("take") if isinstance(st.get("take"), dict) else None
    p = {
        "schema": SCHEMA, "clip": _stem(row["path"]), "title": row.get("title") or "",
        "canvas": {"aspect": "9:16", "bg": "blur", "bg_color": "#000000"},
        "sources": {"s1": src},
        "segments": [{"id": _id("g"), "src": "s1", "in": round(st["start"], 3), "out": round(st["end"], 3),
                      "speed": float(st.get("speed") or 1.0), "volume": 1.0, "mute": False, "frame": frame,
                      "transition": {"type": "none", "dur": 0.4}}],
        "captions": {"enabled": bool(cl.get("captions_required", True)), "preset": preset, "style": style,
                     "words": _words_for(src, *src["window"])},
        "texts": [], "images": [],
        "hook": {"enabled": bool(st.get("hook_overlay")), "text": st.get("title") or row.get("title") or "",
                 "style": cl.get("hook_style") if cl.get("hook_style") in HOOK_STYLES else "pill",
                 "seconds": float(cl.get("hook_seconds") or 0), "position": str(cl.get("hook_position") or "auto"),
                 "scale": 1.35},
        "punch_ins": bool(st.get("punch_ins")),
        "look": {"preset": "none", "brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "vignette": 0.0,
                 "sharpen": 0.0},
        "audio": {"master": 1.0, "loudnorm": True, "fade_in": 0.0, "fade_out": 0.0,
                  "music": {"asset": None, "volume": 0.25, "duck": True, "offset": 0.0, "fade_in": 1.0, "fade_out": 1.5}},
        "video": {"fade_in": 0.0, "fade_out": 0.0},
        "extras": {"card": bool(row.get("card")), "take": take},
        "export": {"quality": "high"},
    }
    return p


def add_source(run_dir: Path, project: dict, clip: str, append: bool = True) -> tuple[dict, str]:
    """Bring another clip of the same run onto the timeline (appended). Returns (project, new segment id).
    append=False only registers the clip as a source (for picture-in-picture) and returns its source id."""
    from .clipedit import _find
    d = _scores(run_dir)
    row = _find(d, clip)
    p = copy.deepcopy(project)
    sid = None
    for k, s in p["sources"].items():
        if s.get("clip") == _stem(row["path"]):
            sid = k
    if sid is None:
        sid = f"s{len(p['sources']) + 1}"
        while sid in p["sources"]:
            sid = _id("s")
        src = _source_from_row(d, row, sid)
        src["window"] = [round(max(0.0, row["start"] - HANDLE), 3), round(min(src["duration"], row["end"] + HANDLE), 3)]
        p["sources"][sid] = src
        p["captions"]["words"] += _words_for(src, *src["window"])
    if not append:
        return p, sid
    gid = _id("g")
    p["segments"].append({"id": gid, "src": sid, "in": round(row["start"], 3), "out": round(row["end"], 3), "speed": 1.0,
                          "volume": 1.0, "mute": False,
                          "frame": {"mode": "auto", "cx": 0.5, "cy": 0.5, "zoom": 1.0, "flip": False},
                          "transition": {"type": "none", "dur": 0.4}})
    return p, gid


# ---------------------------------------------------------------- validation (everything from the browser)

def clean(p: dict, server: dict) -> dict:
    """Sanitise a project sent by the browser against the server's copy: sources, paths and the clip name
    always come from `server`; every other field is whitelisted and clamped."""
    if not isinstance(p, dict):
        raise ValueError("project must be an object")
    srcs = server["sources"]
    out = {"schema": SCHEMA, "clip": server["clip"], "title": _text(p.get("title", server.get("title")), 200),
           "sources": copy.deepcopy(srcs)}
    cv = p.get("canvas") or {}
    out["canvas"] = {"aspect": _choice(cv.get("aspect"), ASPECTS, "9:16"), "bg": _choice(cv.get("bg"), BG_MODES, "blur"),
                     "bg_color": _color(cv.get("bg_color"), "#000000")}
    segs = []
    for s in (p.get("segments") or [])[:60]:
        if not isinstance(s, dict) or s.get("src") not in srcs:
            continue
        src = srcs[s["src"]]
        lo, hi = src.get("window") or [0.0, src["duration"]]
        a = _num(s.get("in"), lo, hi, lo)
        b = _num(s.get("out"), lo, hi, hi)
        if b - a < 0.2:
            continue
        fr = s.get("frame") or {}
        tr = s.get("transition") or {}
        segs.append({"id": _text(s.get("id") or _id("g"), 24), "src": s["src"], "in": round(a, 3), "out": round(b, 3),
                     "speed": round(_num(s.get("speed"), 0.25, 4.0, 1.0), 3),
                     "volume": round(_num(s.get("volume"), 0.0, 3.0, 1.0), 3), "mute": bool(s.get("mute")),
                     "frame": {"mode": _choice(fr.get("mode"), FRAME_MODES, "auto"),
                               "cx": round(_num(fr.get("cx"), 0.0, 1.0, 0.5), 4),
                               "cy": round(_num(fr.get("cy"), 0.0, 1.0, 0.5), 4),
                               "zoom": round(_num(fr.get("zoom"), 1.0, 4.0, 1.0), 3), "flip": bool(fr.get("flip")),
                               "keys": _frame_keys(fr.get("keys"), lo, hi)},
                     "transition": {"type": _choice(tr.get("type"), TRANSITIONS, "none"),
                                    "dur": round(_num(tr.get("dur"), 0.1, 2.0, 0.4), 3)},
                     "ramp": _ramp(s.get("ramp"))})
    for sg in segs:  # camera keyframes move a fill crop, so a keyed piece in auto framing becomes fill
        if sg["frame"]["keys"] and sg["frame"]["mode"] == "auto":
            sg["frame"]["mode"] = "fill"
    if not segs:
        raise ValueError("the timeline needs at least one piece of video")
    out["segments"] = segs
    c = p.get("captions") or {}
    st_in = c.get("style") or {}
    base = default_caption_style()
    from . import fontlib
    st = {
        "font_name": st_in.get("font_name") if st_in.get("font_name") in fontlib.names() else base["font_name"],
        "font_size": int(_num(st_in.get("font_size"), 12, 160, base["font_size"])),
        "font_color": _color(st_in.get("font_color"), base["font_color"]),
        "highlight_color": _color(st_in.get("highlight_color"), base["highlight_color"]),
        "border_color": _color(st_in.get("border_color"), base["border_color"]),
        "border_width": round(_num(st_in.get("border_width"), 0, 10, base["border_width"]), 1),
        "shadow": int(_num(st_in.get("shadow"), 0, 6, 0)),
        "effect": _choice(st_in.get("effect"), EFFECTS, base["effect"]),
        "uppercase": bool(st_in.get("uppercase", base["uppercase"])),
        "max_chars": int(_num(st_in.get("max_chars"), 1, 60, base["max_chars"])),
        "max_duration": round(_num(st_in.get("max_duration"), 0.3, 6.0, base["max_duration"]), 2),
        "base_opacity": round(_num(st_in.get("base_opacity"), 0.05, 1.0, 1.0), 2),
        "reveal": bool(st_in.get("reveal")),
        "bg_color": _color(st_in.get("bg_color"), "#000000"),
        "bg_opacity": round(_num(st_in.get("bg_opacity"), 0.0, 1.0, 0.0), 2),
        "alignment": _choice(st_in.get("alignment"), ("bottom", "middle", "top"), "bottom"),
        "margin_v": int(_num(st_in.get("margin_v"), 0, 140, 43)),
    }
    words = []
    for w in (c.get("words") or [])[:20000]:
        if not isinstance(w, dict) or w.get("src") not in srcs:
            continue
        t0 = _num(w.get("t0"), 0, 1e6, None)
        t1 = _num(w.get("t1"), 0, 1e6, None)
        if t0 is None or t1 is None or t1 <= t0:
            continue
        words.append({"id": _text(w.get("id") or _id("w"), 24), "src": w["src"], "t0": round(t0, 3), "t1": round(t1, 3),
                      "text": _text(w.get("text"), 60).replace("\n", " "), "hidden": bool(w.get("hidden")),
                      "emoji": w["emoji"] if E_is_emoji(w.get("emoji")) else ("none" if w.get("emoji") == "none" else "")})
    words.sort(key=lambda w: (w["src"], w["t0"]))
    em = c.get("emoji") or {}
    out["captions"] = {"enabled": bool(c.get("enabled", True)), "preset": _text(c.get("preset") or "custom", 30),
                       "style": st, "words": words,
                       "emoji": {"auto": bool(em.get("auto")), "size": round(_num(em.get("size"), 0.4, 3.0, 1.0), 2),
                                 "position": _choice(em.get("position"), ("above", "below"), "above")}}
    texts = []
    for t in (p.get("texts") or [])[:40]:
        if not isinstance(t, dict) or not str(t.get("text") or "").strip():
            continue
        a = _num(t.get("start"), 0, 3600, 0.0)
        texts.append({"id": _text(t.get("id") or _id("t"), 24), "text": _text(t.get("text"), 300),
                      "start": round(a, 3), "end": round(max(a + 0.1, _num(t.get("end"), 0, 3600, a + 3)), 3),
                      "x": round(_num(t.get("x"), 0, 1, 0.5), 4), "y": round(_num(t.get("y"), 0, 1, 0.3), 4),
                      "font": t.get("font") if t.get("font") in fontlib.names() else "Montserrat ExtraBold",
                      "size": int(_num(t.get("size"), 16, 400, 80)), "color": _color(t.get("color"), "#FFFFFF"),
                      "outline_color": _color(t.get("outline_color"), "#000000"),
                      "outline": round(_num(t.get("outline"), 0, 20, 4), 1),
                      "bg_color": _color(t.get("bg_color"), "#000000"),
                      "bg_opacity": round(_num(t.get("bg_opacity"), 0, 1, 0), 2),
                      "shadow": int(_num(t.get("shadow"), 0, 10, 0)), "rotate": round(_num(t.get("rotate"), -180, 180, 0), 1),
                      "uppercase": bool(t.get("uppercase")), "anim": _choice(t.get("anim"), ANIMS, "fade")})
        texts[-1]["keys"] = _keys(t.get("keys"), texts[-1]["end"] - texts[-1]["start"])
    out["texts"] = texts
    images = []
    for im in (p.get("images") or [])[:20]:
        if not isinstance(im, dict) or not _asset_ok(im.get("asset"), IMAGE_EXT):
            continue
        a = _num(im.get("start"), 0, 3600, 0.0)
        images.append({"id": _text(im.get("id") or _id("i"), 24), "asset": im["asset"], "start": round(a, 3),
                       "end": round(max(a + 0.1, _num(im.get("end"), 0, 3600, a + 3)), 3),
                       "x": round(_num(im.get("x"), 0, 1, 0.5), 4), "y": round(_num(im.get("y"), 0, 1, 0.5), 4),
                       "w": round(_num(im.get("w"), 0.02, 1.5, 0.4), 4),
                       "opacity": round(_num(im.get("opacity"), 0, 1, 1), 2), "fade": bool(im.get("fade", True)),
                       "key": _chroma(im.get("key"))})
        images[-1]["keys"] = _keys(im.get("keys"), images[-1]["end"] - images[-1]["start"])
    out["images"] = images
    pips = []
    for v in (p.get("pips") or [])[:10]:
        if not isinstance(v, dict):
            continue
        kind = "asset" if v.get("asset") else "src"
        if kind == "asset" and not _asset_ok(v.get("asset"), VIDEO_EXT):
            continue
        if kind == "src" and v.get("src") not in srcs:
            continue
        if kind == "src":
            lo, hi = srcs[v["src"]].get("window") or [0.0, srcs[v["src"]]["duration"]]
        else:
            lo, hi = 0.0, 3600.0
        a = _num(v.get("in"), lo, hi, lo)
        b = _num(v.get("out"), lo, hi, min(hi, a + 5))
        if b - a < 0.2:
            continue
        pips.append({"id": _text(v.get("id") or _id("v"), 24), "src": v.get("src") if kind == "src" else None,
                     "asset": v.get("asset") if kind == "asset" else None, "in": round(a, 3), "out": round(b, 3),
                     "start": round(_num(v.get("start"), 0, 3600, 0), 3),
                     "x": round(_num(v.get("x"), 0, 1, 0.75), 4), "y": round(_num(v.get("y"), 0, 1, 0.25), 4),
                     "w": round(_num(v.get("w"), 0.1, 1.0, 0.4), 4), "volume": round(_num(v.get("volume"), 0, 3, 1), 3),
                     "mute": bool(v.get("mute", True)), "border": int(_num(v.get("border"), 0, 30, 6)),
                     "border_color": _color(v.get("border_color"), "#FFFFFF"), "cover": bool(v.get("cover")),
                     "key": _chroma(v.get("key"))})
    out["pips"] = pips
    h = p.get("hook") or {}
    pos = str(h.get("position") or "auto")
    if pos not in ("auto", "top", "high", "upper-third", "middle", "low") and not pos.isdigit():
        pos = "auto"
    out["hook"] = {"enabled": bool(h.get("enabled")), "text": _text(h.get("text"), 90),
                   "style": _choice(h.get("style"), HOOK_STYLES, "pill"),
                   "seconds": round(_num(h.get("seconds"), 0, 600, 0), 2), "position": pos,
                   "scale": round(_num(h.get("scale"), 0.6, 2.2, 1.35), 2)}
    out["punch_ins"] = bool(p.get("punch_ins"))
    lk = p.get("look") or {}
    out["look"] = {"preset": _choice(lk.get("preset"), LOOKS, "none"),
                   "brightness": round(_num(lk.get("brightness"), -0.5, 0.5, 0), 3),
                   "contrast": round(_num(lk.get("contrast"), 0.5, 2.0, 1), 3),
                   "saturation": round(_num(lk.get("saturation"), 0, 3, 1), 3),
                   "vignette": round(_num(lk.get("vignette"), 0, 1, 0), 3),
                   "sharpen": round(_num(lk.get("sharpen"), 0, 2, 0), 3)}
    au = p.get("audio") or {}
    mu = au.get("music") or {}
    out["audio"] = {"master": round(_num(au.get("master"), 0, 3, 1), 3), "loudnorm": bool(au.get("loudnorm", True)),
                    "voice": _choice(au.get("voice"), VOICES, "none"), "denoise": bool(au.get("denoise")),
                    "enhance": bool(au.get("enhance")),
                    "fade_in": round(_num(au.get("fade_in"), 0, 10, 0), 2),
                    "fade_out": round(_num(au.get("fade_out"), 0, 10, 0), 2),
                    "music": {"asset": mu.get("asset") if _asset_ok(mu.get("asset"), AUDIO_EXT) else None,
                              "volume": round(_num(mu.get("volume"), 0, 2, 0.25), 3), "duck": bool(mu.get("duck", True)),
                              "offset": round(_num(mu.get("offset"), 0, 3600, 0), 2),
                              "fade_in": round(_num(mu.get("fade_in"), 0, 10, 1), 2),
                              "fade_out": round(_num(mu.get("fade_out"), 0, 10, 1.5), 2)}}
    vd = p.get("video") or {}
    out["video"] = {"fade_in": round(_num(vd.get("fade_in"), 0, 5, 0), 2), "fade_out": round(_num(vd.get("fade_out"), 0, 5, 0), 2)}
    ex = p.get("extras") or {}
    sx = server.get("extras") or {}
    out["extras"] = {"card": bool(ex.get("card")) and bool(sx.get("card") is not False),
                     "take": sx.get("take") if ex.get("take") else None}
    out["export"] = {"quality": _choice((p.get("export") or {}).get("quality"), ("high", "medium"), "high")}
    return out


def E_is_emoji(v) -> bool:
    from .emoji import is_emoji
    return isinstance(v, str) and is_emoji(v)


def _ramp(r) -> dict:
    r = r if isinstance(r, dict) else {}
    return {"on": bool(r.get("on")), "a": round(_num(r.get("a"), 0.25, 4, 1), 3),
            "m": round(_num(r.get("m"), 0.25, 4, 1), 3), "b": round(_num(r.get("b"), 0.25, 4, 1), 3)}


def _keys(ks, dur: float) -> list:
    """Keyframes of a text / picture: t in seconds from its start, x / y canvas fractions, scale, rotation, opacity."""
    out = []
    for k in (ks if isinstance(ks, list) else [])[:MAX_KEYS]:
        if not isinstance(k, dict):
            continue
        out.append({"t": round(_num(k.get("t"), 0, dur, 0), 3), "x": round(_num(k.get("x"), -0.5, 1.5, 0.5), 4),
                    "y": round(_num(k.get("y"), -0.5, 1.5, 0.5), 4), "scale": round(_num(k.get("scale"), 0.05, 6, 1), 3),
                    "rot": round(_num(k.get("rot"), -720, 720, 0), 1), "opacity": round(_num(k.get("opacity"), 0, 1, 1), 3)})
    out.sort(key=lambda k: k["t"])
    dedup = []
    for k in out:
        if dedup and abs(dedup[-1]["t"] - k["t"]) < 1e-3:
            dedup[-1] = k
        else:
            dedup.append(k)
    return dedup


def _frame_keys(ks, lo: float, hi: float) -> list:
    """Camera keyframes of a piece: t in SOURCE seconds (so trims and splits carry them), crop centre cx / cy as
    fractions of the source frame, zoom. Between keys the crop glides in a straight line."""
    out = []
    for k in (ks if isinstance(ks, list) else [])[:MAX_KEYS]:
        if not isinstance(k, dict):
            continue
        t = _num(k.get("t"), -1e9, 1e9, None)
        if t is None or not lo - 1e-6 <= t <= hi + 1e-6:   # a key outside the source window is dropped, not moved
            continue
        out.append({"t": round(t, 3), "cx": round(_num(k.get("cx"), 0, 1, 0.5), 4),
                    "cy": round(_num(k.get("cy"), 0, 1, 0.5), 4), "zoom": round(_num(k.get("zoom"), 1, 4, 1), 3)})
    out.sort(key=lambda k: k["t"])
    dedup = []
    for k in out:
        if dedup and abs(dedup[-1]["t"] - k["t"]) < 1e-3:
            dedup[-1] = k
        else:
            dedup.append(k)
    return dedup


def _chroma(c) -> dict:
    """Green screen settings of an overlay: key colour, similarity (how far from the colour still goes clear),
    blend (soft edge) and spill removal."""
    c = c if isinstance(c, dict) else {}
    return {"on": bool(c.get("on")), "color": _color(c.get("color"), KEY_PRESETS["green"]),
            "similarity": round(_num(c.get("similarity"), 0.01, 0.6, 0.15), 3),
            "blend": round(_num(c.get("blend"), 0.0, 0.5, 0.08), 3), "despill": bool(c.get("despill"))}


def chroma_filter(key: dict, out_fmt: str = "yuva420p") -> str:
    """ffmpeg chain that turns the key colour clear (chromakey works on YUV, like the preview's maths) and, if
    asked, pulls the leftover colour cast off the edges (despill). Empty when the key is off."""
    if not key or not key.get("on"):
        return ""
    col = key["color"]
    r, g, b = (int(col[i:i + 2], 16) for i in (1, 3, 5))
    chain = (f"format=yuva444p,chromakey=color=0x{col[1:]}:similarity={key['similarity']:g}"
             f":blend={key['blend']:g}")
    if key.get("despill") and (g > max(r, b) or b > max(r, g)):
        chain += f",format=gbrap,despill=type={'green' if g >= b else 'blue'}:mix=0.5:expand=0"
    return chain + f",format={out_fmt}"


def _asset_ok(name, exts) -> bool:
    return isinstance(name, str) and bool(ASSET_RE.match(name)) and name.rsplit(".", 1)[-1].lower() in exts


# ---------------------------------------------------------------- loading / saving

def load(run_dir: Path, clip: str) -> dict:
    """The working project for a clip: the autosaved draft, else the editor snapshot of the current version,
    else a fresh one from the clip."""
    pp = project_path(run_dir, clip)
    if pp.exists():
        try:
            return json.loads(pp.read_text())
        except json.JSONDecodeError:
            pass
    try:
        from .clipedit import _find
        row = _find(_scores(run_dir), clip)
        vs = row.get("versions") or []
        cur = row.get("version", len(vs))
        snap = vs[cur - 1]["state"].get("editor_project") if vs and cur >= 1 else None
        if snap and (Path(run_dir) / snap).exists():
            return json.loads((Path(run_dir) / snap).read_text())
    except (KeyError, IndexError, json.JSONDecodeError):
        pass
    p = from_clip(run_dir, clip)
    save(run_dir, p)
    return p


def save(run_dir: Path, p: dict) -> Path:
    pp = project_path(run_dir, p["clip"])
    write_json(pp, p)
    return pp


# ---------------------------------------------------------------- proxies for the browser preview

def proxy(run_dir: Path, src: dict) -> Path:
    """A small, fast-seeking H.264 copy of the source window (540 px high, keyframe every 0.5 s)."""
    a, b = src["window"]
    key = re.sub(r"[^A-Za-z0-9_-]", "", src["id"])
    out = edits_dir(run_dir) / f"proxy_{src['clip']}_{key}_{int(a * 1000)}_{int(b * 1000)}.mp4"
    if out.exists() and out.stat().st_size > 1000:
        return out
    tmp = out.with_suffix(".tmp.mp4")
    vf = "scale=-2:'min(540,ih)'"
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
         "-i", src["path"], "-vf", vf + ",fps=30", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-g", "15",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", str(tmp)],
        timeout=1800)
    tmp.replace(out)
    return out


# ---------------------------------------------------------------- timeline maths

RAMP_STEPS = 12


def ramp_speed(r: dict, f: float) -> float:
    """Speed at fraction f (0..1) of a ramped segment: straight lines through start, middle and end."""
    if f <= 0.5:
        return r["a"] + (r["m"] - r["a"]) * f / 0.5
    return r["m"] + (r["b"] - r["m"]) * (f - 0.5) / 0.5


def expand(p: dict) -> list[dict]:
    """The segments as played: a speed-ramped segment becomes RAMP_STEPS short pieces of stepped speed (the last
    one carries the transition). Each piece keeps `parent` (index in p['segments']) and `pid` (its id)."""
    out = []
    for i, s in enumerate(p["segments"]):
        r = s.get("ramp") or {}
        if not r.get("on"):
            out.append(dict(s, parent=i, pid=s["id"]))
            continue
        n = RAMP_STEPS
        L = (s["out"] - s["in"]) / n
        for k in range(n):
            sp = max(0.25, min(4.0, ramp_speed(r, (k + 0.5) / n)))
            out.append(dict(s, id=f"{s['id']}~{k}", parent=i, pid=s["id"], speed=round(sp, 4),
                            **{"in": round(s["in"] + k * L, 4), "out": round(s["in"] + (k + 1) * L, 4)},
                            transition=s["transition"] if k == n - 1 else {"type": "none", "dur": 0.4}))
    return out


def timeline(p: dict) -> tuple[list[dict], float]:
    """Each played segment's place in the output: [{seg, start, dur, tr}], total length. `tr` is the overlap with
    the next segment (its transition), never more than half of either neighbour."""
    segs = expand(p)
    durs = [(s["out"] - s["in"]) / s["speed"] for s in segs]
    rows, t = [], 0.0
    for i, s in enumerate(segs):
        tr = 0.0
        if i + 1 < len(segs) and s["transition"]["type"] != "none":
            tr = min(s["transition"]["dur"], durs[i] / 2, durs[i + 1] / 2)
        rows.append({"seg": s, "start": round(t, 4), "dur": round(durs[i], 4), "tr": round(tr, 4)})
        t += durs[i] - tr
    return rows, round(t, 4)


def caption_words(p: dict) -> list[dict]:
    """Visible caption words in output time: [{word, start, end}] (a word plays where its middle lands)."""
    rows, _ = timeline(p)
    out = []
    # where two segments overlap in a transition, each keeps its captions up to the middle of the overlap,
    # so two caption lines are never on screen at once
    win = []
    for i, r in enumerate(rows):
        lo = r["start"] + (rows[i - 1]["tr"] / 2 if i else 0.0)
        hi = r["start"] + r["dur"] - r["tr"] / 2
        win.append((lo, hi))
    for w in p["captions"]["words"]:
        if w.get("hidden") or not w["text"].strip():
            continue
        mid = (w["t0"] + w["t1"]) / 2
        for r, (lo, hi) in zip(rows, win):
            s = r["seg"]
            if s["src"] != w["src"] or not (s["in"] <= mid < s["out"]):
                continue
            a = max(lo, r["start"] + (max(w["t0"], s["in"]) - s["in"]) / s["speed"])
            b = min(hi, r["start"] + (min(w["t1"], s["out"]) - s["in"]) / s["speed"])
            if b - a > 0.02 and lo <= r["start"] + (mid - s["in"]) / s["speed"] < hi:
                out.append({"word": w["text"].strip(), "start": round(a, 3), "end": round(b, 3),
                            "emoji": w.get("emoji") or None})
    out.sort(key=lambda x: x["start"])
    return out


# ---------------------------------------------------------------- ASS files

def captions_ass(p: dict, out: Path, W: int, H: int) -> Path | None:
    from subtitles import generate_ass
    from . import fontlib
    fontlib.register_with_subtitles()
    words = caption_words(p)
    if not words or not p["captions"]["enabled"]:
        return None
    st = p["captions"]["style"]
    _, total = timeline(p)
    transcript = {"segments": [{"words": [{"word": " " + w["word"], "start": w["start"], "end": w["end"]} for w in words]}]}
    ok = generate_ass(transcript, 0.0, total + 1, str(out), max_chars=st["max_chars"], max_duration=st["max_duration"],
                      alignment=st["alignment"], fontsize=st["font_size"], font_name=st["font_name"],
                      font_color=st["font_color"], border_color=st["border_color"], border_width=st["border_width"],
                      highlight_color=st["highlight_color"], bg_color=st["bg_color"], bg_opacity=st["bg_opacity"],
                      effect=st["effect"], base_opacity=st["base_opacity"], uppercase=st["uppercase"],
                      margin_v=st["margin_v"], reveal=st["reveal"], shadow=st["shadow"])
    if not ok:
        return None
    if (W, H) != (1080, 1920):  # the fitter assumes a 9:16 line; on wider frames libass wraps on its own
        txt = out.read_text(encoding="utf-8-sig").replace("WrapStyle: 2", "WrapStyle: 0")
        out.write_text(txt, encoding="utf-8-sig")
    return out


def caption_blocks(p: dict) -> list[list[dict]]:
    """The caption lines exactly as generate_ass groups them: [[{word, start, end, emoji}]]."""
    from subtitles import _collect_word_blocks, line_fitter
    from . import fontlib
    fontlib.register_with_subtitles()
    words = caption_words(p)
    if not words:
        return []
    st = p["captions"]["style"]
    final = max(10, int(max(10, min(200, st["font_size"])) * 0.85))
    edge = {"glow": max(3, int(st["border_width"]) + 2), "box": max(4, int(st["border_width"]) + 3),
            "highlight": max(2, round(final * 0.12))}.get(st["effect"], int(st["border_width"]))
    fits = None if st["max_chars"] == 1 else line_fitter(st["font_name"], final, uppercase=st["uppercase"],
                                                          grow=0.08 if st["effect"] == "pop" else 0.0,
                                                          padding=edge + st["shadow"])
    _, total = timeline(p)
    tr = {"segments": [{"words": [{"word": " " + w["word"], "start": w["start"], "end": w["end"]} for w in words]}]}
    blocks = _collect_word_blocks(tr, 0.0, total + 1, st["max_chars"], st["max_duration"], fits=fits)
    by_start = {}
    for w in words:
        by_start.setdefault(round(w["start"], 3), w)
    for b in blocks:
        for x in b:
            src = by_start.get(round(x["start"], 3))
            x["emoji"] = src.get("emoji") if src else None
    return blocks


def caption_emojis(p: dict, W: int, H: int) -> list[dict]:
    """Emoji pictures to lay over the captions: [{emoji, start, end, x, y, size}] in canvas pixels. An emoji pops
    in when its word is spoken and stays while that caption line is on screen, centred above (or below) the line."""
    cap = p["captions"]
    em = cap.get("emoji") or {}
    if not cap["enabled"]:
        return []
    from .emoji import auto_for
    st = cap["style"]
    u = H / 288
    final = max(10, int(st["font_size"] * 0.85))
    line_h = final * u * 1.2
    size = final * u * 0.75 * em.get("size", 1.0)
    mv = st["margin_v"] * u
    if st["alignment"] == "top":
        cy = mv + line_h / 2
    elif st["alignment"] == "middle":
        cy = H / 2
    else:
        cy = H - mv - line_h / 2
    below = em.get("position") == "below" or (st["alignment"] == "top" and em.get("position") != "above")
    y = cy + (line_h / 2 + size * 0.6) * (1 if below else -1)
    out = []
    for b in caption_blocks(p):
        for x in b:
            e = x.get("emoji")
            if e == "none":
                continue
            if not e and em.get("auto"):
                e = auto_for(x["word"])
            if e:
                out.append({"emoji": e, "start": round(x["start"], 3), "end": round(max(b[-1]["end"], x["start"] + 0.9), 3),
                            "x": W / 2, "y": round(y, 1), "size": round(size, 1)})
                break  # one emoji per caption line
    return out


def _ass_color(hex_color: str, opacity: float = 1.0) -> str:
    h = hex_color.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    a = int(round((1 - max(0.0, min(1.0, opacity))) * 255))
    return f"&H{a:02X}{b}{g}{r}".upper()


def _ass_time(s: float) -> str:
    s = max(0.0, s)
    cs = int(round(s * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_escape(t: str) -> str:
    return t.replace("\\", "\u29f5").replace("{", "(").replace("}", ")").replace("\r", "").replace("\n", "\\N")


def _lerp_key(keys: list, lt: float) -> dict:
    if lt <= keys[0]["t"]:
        return keys[0]
    for a, b in zip(keys, keys[1:]):
        if lt <= b["t"]:
            f = (lt - a["t"]) / max(1e-6, b["t"] - a["t"])
            return {k: a[k] + (b[k] - a[k]) * f for k in ("x", "y", "scale", "rot", "opacity")} | {"t": lt}
    return keys[-1]


def _keyed_text_events(t: dict, name: str, text: str, W: int, H: int) -> list[str]:
    """A text that moves / scales / turns / fades between keyframes: one ASS event per keyframe interval, each
    a \\move plus a \\t transform, so libass animates it frame by frame."""
    keys = t["keys"]
    dur = t["end"] - t["start"]
    marks = sorted({0.0, dur, *[k["t"] for k in keys if 0 < k["t"] < dur]})
    ev = []
    for i, (a, b) in enumerate(zip(marks, marks[1:])):
        if b - a < 0.01:
            continue
        ka, kb = _lerp_key(keys, a), _lerp_key(keys, b)
        ms = int((b - a) * 1000)
        def alpha(o):
            return f"&H{int(round((1 - o) * 255)):02X}&"
        tags = (f"\\an5\\move({ka['x'] * W:.0f},{ka['y'] * H:.0f},{kb['x'] * W:.0f},{kb['y'] * H:.0f},0,{ms})"
                f"\\fscx{ka['scale'] * 100:.0f}\\fscy{ka['scale'] * 100:.0f}\\frz{t['rotate'] + ka['rot']:g}"
                f"\\alpha{alpha(ka['opacity'])}"
                f"\\t(0,{ms},\\fscx{kb['scale'] * 100:.0f}\\fscy{kb['scale'] * 100:.0f}\\frz{t['rotate'] + kb['rot']:g}"
                f"\\alpha{alpha(kb['opacity'])})")
        if t["anim"] in ("fade", "pop", "slide"):
            fin = min(200, ms // 2) if i == 0 else 0
            fout = min(200, ms // 2) if b >= dur - 1e-6 else 0
            if fin or fout:
                tags += f"\\fad({fin},{fout})"
        ev.append(f"Dialogue: 0,{_ass_time(t['start'] + a)},{_ass_time(t['start'] + b)},{name},,0,0,0,,{{{tags}}}{text}")
    return ev


def _piecewise(keys: list, field: str, t0: float, scale: float = 1.0, var: str = "t") -> str:
    """ffmpeg expression in `var` (output seconds) through the keyframes' values (linear, held at the ends)."""
    ks = keys
    expr = f"{ks[-1][field] * scale:.5g}"
    for a, b in reversed(list(zip(ks, ks[1:]))):
        ta, tb = t0 + a["t"], t0 + b["t"]
        va, vb = a[field] * scale, b[field] * scale
        seg = f"({va:.5g}+({vb - va:.5g})*({var}-{ta:.4f})/{max(1e-4, tb - ta):.4f})"
        expr = f"if(lt({var},{tb:.4f}),{seg},{expr})"
    return f"if(lt({var},{t0 + ks[0]['t']:.4f}),{ks[0][field] * scale:.5g},{expr})"


def overlays_ass(p: dict, out: Path, W: int, H: int) -> Path | None:
    """Free text overlays, one style each, positioned in canvas pixels."""
    texts = p.get("texts") or []
    if not texts:
        return None
    styles, events = [], []
    for i, t in enumerate(texts):
        box = t["bg_opacity"] > 0
        name = f"T{i}"
        styles.append(
            f"Style: {name},{t['font']},{t['size']},{_ass_color(t['color'])},{_ass_color(t['color'])},"
            f"{_ass_color(t['bg_color'], t['bg_opacity']) if box else _ass_color(t['outline_color'])},"
            f"{_ass_color('#000000', 0.6 if t['shadow'] else 0)},0,0,0,0,100,100,0,{t['rotate']:g},"
            f"{3 if box else 1},{max(6, round(t['size'] * 0.18)) if box else t['outline']:g},{t['shadow']},5,20,20,20,1")
        x, y = round(t["x"] * W), round(t["y"] * H)
        dur_ms = int((t["end"] - t["start"]) * 1000)
        text = _ass_escape(t["text"].upper() if t["uppercase"] else t["text"])
        tags = f"\\an5\\pos({x},{y})"
        if t["anim"] == "fade":
            tags += f"\\fad({min(250, dur_ms // 3)},{min(250, dur_ms // 3)})"
        elif t["anim"] == "pop":
            tags += "\\fscx40\\fscy40\\t(0,180,\\fscx112\\fscy112)\\t(180,260,\\fscx100\\fscy100)" \
                    f"\\fad(60,{min(150, dur_ms // 4)})"
        elif t["anim"] == "slide":
            tags = f"\\an5\\move({x},{y + round(H * 0.04)},{x},{y},0,220)\\fad(150,{min(200, dur_ms // 4)})"
        if len(t.get("keys") or []) >= 1 and t["anim"] != "typewriter":
            events += _keyed_text_events(t, name, text, W, H)
            continue
        if t["anim"] == "typewriter":
            chars = list(text.replace("\\N", "\n"))
            step = max(20, min(80, int(dur_ms * 0.6 / max(1, len(chars)))))
            body = ""
            for k, ch in enumerate(chars):
                piece = "\\N" if ch == "\n" else ch
                body += f"{{\\alpha&HFF&\\t({k * step},{k * step + 1},\\alpha&H00&)}}{piece}"
            events.append(f"Dialogue: 0,{_ass_time(t['start'])},{_ass_time(t['end'])},{name},,0,0,0,,{{{tags}}}{body}")
        else:
            events.append(f"Dialogue: 0,{_ass_time(t['start'])},{_ass_time(t['end'])},{name},,0,0,0,,{{{tags}}}{text}")
    out.write_text(
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding\n" + "\n".join(styles) +
        "\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n" +
        "\n".join(events) + "\n", encoding="utf-8-sig")
    return out


# ---------------------------------------------------------------- ffmpeg graph

def _esc(path: str) -> str:
    return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def _atempo(speed: float) -> str:
    parts, s = [], speed
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    parts.append(f"atempo={s:.5f}")
    return ",".join(parts)


def _pieces(p: dict, seg: dict, W: int, H: int) -> list[dict]:
    """Split a segment into runs of one framing each: [{a, b, layout_seg|None}] in source time."""
    src = p["sources"][seg["src"]]
    a, b = seg["in"], seg["out"]
    lay = src.get("layout") or []
    if seg["frame"]["mode"] != "auto" or seg["frame"].get("keys") or (W, H) != (1080, 1920) or not lay:
        return [{"a": a, "b": b, "lay": None}]
    out = []
    lay = sorted(lay, key=lambda x: x["t0"])
    for k, L in enumerate(lay):
        lo = L["t0"] if k else -1e9          # the first and last layout runs stretch over the handles
        hi = L["t1"] if k < len(lay) - 1 else 1e9
        x0, x1 = max(a, lo), min(b, hi)
        if x1 - x0 > 0.02:
            out.append({"a": x0, "b": x1, "lay": L})
    return out or [{"a": a, "b": b, "lay": None}]


def _frame_filter(p: dict, seg: dict, piece: dict, W: int, H: int, lin: str, lout: str, k: str) -> str:
    """Video filter from one source piece (label lin) to a WxH frame (label lout)."""
    from ffmpeg_utils import blurred_backdrop
    src = p["sources"][seg["src"]]
    sw, sh = int(src.get("w") or 1920), int(src.get("h") or 1080)
    fr = seg["frame"]
    flip = ",hflip" if fr.get("flip") else ""
    if piece["lay"] is not None:
        from .reframe import segment_filter
        f = segment_filter(piece["lay"], sw, sh, lin, lout, k)
        return f[:-len(f"[{lout}]")] + f"{flip}[{lout}]" if flip else f
    mode = fr["mode"]
    if fr.get("keys") and mode in ("fill", "auto"):
        return _keyed_fill(fr, piece["a"], sw, sh, W, H, lin, lout, flip)
    if mode == "auto":  # no layout to follow (or another aspect): a centred fill, tracking the face if we know it
        cx = next((L.get("cx") for L in src.get("layout") or [] if L.get("layout") == "track" and L.get("cx")), None)
        fr = dict(fr, cx=cx if cx else 0.5)
        mode = "fill"
    if mode == "fill":
        z = fr["zoom"]
        cw = min(sw, sh * W / H) / z
        ch = cw * H / W
        x = max(0.0, min(sw - cw, fr["cx"] * sw - cw / 2))
        y = max(0.0, min(sh - ch, fr["cy"] * sh - ch / 2))
        cw, ch = int(cw) // 2 * 2, int(ch) // 2 * 2
        return f"[{lin}]crop={cw}:{ch}:{int(x)}:{int(y)},scale={W}:{H}:flags=lanczos{flip},setsar=1[{lout}]"
    # fit: whole frame on a blurred copy of itself or a solid colour, nudged by zoom / cy
    z = fr["zoom"]
    fw = int(W * z) // 2 * 2
    fh = int(H * z) // 2 * 2
    dy = int((fr["cy"] - 0.5) * H)
    dx = int((fr["cx"] - 0.5) * W)
    fg = f"scale={fw}:{fh}:force_original_aspect_ratio=decrease:flags=lanczos{flip}"
    if p["canvas"]["bg"] == "color":
        col = p["canvas"]["bg_color"].replace("#", "0x")
        return (f"[{lin}]{fg}[{k}f];color=c={col}:s={W}x{H}:r={FPS}[{k}c];"
                f"[{k}c][{k}f]overlay=x=(W-w)/2+{dx}:y=(H-h)/2+{dy}:shortest=1,setsar=1[{lout}]")
    return (f"[{lin}]split=2[{k}a][{k}b];[{k}a]{blurred_backdrop(W, H, 40)}{flip}[{k}g];[{k}b]{fg}[{k}f];"
            f"[{k}g][{k}f]overlay=x=(W-w)/2+{dx}:y=(H-h)/2+{dy},setsar=1[{lout}]")


def frame_key_at(keys: list, st: float) -> dict:
    """Camera framing (cx, cy, zoom) at source time st: linear between keyframes, held before the first and
    after the last. Same maths as the preview and as the ffmpeg expressions below."""
    if st <= keys[0]["t"]:
        return keys[0]
    for a, b in zip(keys, keys[1:]):
        if st <= b["t"]:
            f = (st - a["t"]) / max(1e-6, b["t"] - a["t"])
            return {k: a[k] + (b[k] - a[k]) * f for k in ("cx", "cy", "zoom")} | {"t": st}
    return keys[-1]


def _keyed_fill(fr: dict, t0: float, sw: int, sh: int, W: int, H: int, lin: str, lout: str, flip: str) -> str:
    """A fill crop that moves and zooms between camera keyframes. The `perspective` filter maps the crop window,
    re-evaluated every frame, onto the whole frame; a plain scale then fixes the aspect. Unlike scale+overlay this
    never upscales the full source, so a 4x zoom costs the same as no zoom. `in` counts frames from the piece
    start (30 fps), so source time is t0 + in/30."""
    keys = fr["keys"]
    var = f"({t0:.4f}+in/{FPS})"
    zx = _piecewise(keys, "zoom", 0.0, var=var)
    cx = _piecewise(keys, "cx", 0.0, sw, var=var)
    cy = _piecewise(keys, "cy", 0.0, sh, var=var)
    base = min(sw, sh * W / H)
    cw = f"({base:.4f}/({zx}))"
    ch = f"({cw}*{H / W:.6f})"
    # ffmpeg's clip() gives NaN when max < min, and sh - ch can be a hair below 0 at zoom 1
    x0 = f"clip({cx}-{cw}/2,0,max(0,{sw}-{cw}))"
    y0 = f"clip({cy}-{ch}/2,0,max(0,{sh}-{ch}))"
    x1, y1 = f"({x0}+{cw})", f"({y0}+{ch})"
    q = lambda e: "'" + e + "'"
    return (f"[{lin}]perspective=x0={q(x0)}:y0={q(y0)}:x1={q(x1)}:y1={q(y0)}:x2={q(x0)}:y2={q(y1)}"
            f":x3={q(x1)}:y3={q(y1)}:interpolation=linear:eval=frame,scale={W}:{H}:flags=lanczos{flip},setsar=1[{lout}]")


def _look_filter(lk: dict) -> str:
    parts = []
    if LOOKS.get(lk["preset"]):
        parts.append(LOOKS[lk["preset"]])
    if abs(lk["brightness"]) > 1e-3 or abs(lk["contrast"] - 1) > 1e-3 or abs(lk["saturation"] - 1) > 1e-3:
        parts.append(f"eq=brightness={lk['brightness']:g}:contrast={lk['contrast']:g}:saturation={lk['saturation']:g}")
    if lk["sharpen"] > 0:
        parts.append(f"unsharp=5:5:{lk['sharpen']:g}")
    if lk["vignette"] > 0:
        parts.append(f"vignette=angle={0.2 + 0.6 * lk['vignette']:.3f}")
    return ",".join(parts)


def hook_image(p: dict, png: Path) -> tuple[Path, int, int, int]:
    """Render the hook title PNG (1080-wide design) and pick its y on the canvas: (png, w, h, y)."""
    from .render import HOOK_SLOTS, choose_hook_y, make_hook
    W, H = ASPECTS[p["canvas"]["aspect"]]
    hk = p["hook"]
    longest = max((len(w) for w in hk["text"].split()), default=0)
    scale = hk["scale"] if longest <= 13 else max(0.95, hk["scale"] * 13 / longest)
    png, bw, bh = make_hook(hk["text"], Path(png), hk["style"], scale)
    if hk["position"] == "auto":
        if (W, H) == (1080, 1920):
            seg0 = p["segments"][0]
            lay = [dict(L, t0=0, t1=1) for L in p["sources"][seg0["src"]].get("layout") or []]
            y, _ = choose_hook_y(lay or [{"t0": 0, "t1": 1, "layout": "track"}], bw, bh, "auto")
        else:
            y = int(HOOK_SLOTS["top"] * H / 1920)
    elif hk["position"].isdigit():
        y = int(hk["position"])
    else:
        y = int((1370 - bh if hk["position"] == "low" else HOOK_SLOTS[hk["position"]]) * H / 1920)
    return png, bw, bh, min(max(0, y), H - 10)


def build(p: dict, out: Path, preview: bool = False, run_dir: Path | None = None) -> dict:
    """The ffmpeg command for a project. Returns {cmd, total, ass, overlays, punches}."""
    from .render import punch_filter, punch_times
    out = Path(out)
    W, H = ASPECTS[p["canvas"]["aspect"]]
    rows, total = timeline(p)
    inputs: list[str] = []
    fg: list[str] = []
    n_in = 0
    seg_labels = []
    for si, r in enumerate(rows):
        seg = r["seg"]
        src = p["sources"][seg["src"]]
        pcs = _pieces(p, seg, W, H)
        vl, al = [], []
        for pi, pc in enumerate(pcs):
            d = pc["b"] - pc["a"]
            inputs += ["-ss", f"{pc['a']:.3f}", "-t", f"{d + 0.05:.3f}", "-i", src["path"]]
            ix = n_in
            n_in += 1
            k = f"g{si}p{pi}"
            fg.append(f"[{ix}:v]setpts=PTS-STARTPTS,fps={FPS},trim=duration={d:.3f}[{k}i]")
            fg.append(_frame_filter(p, seg, pc, W, H, f"{k}i", f"{k}v", k))
            vl.append(f"[{k}v]")
            if src.get("has_audio", True) and not seg["mute"]:
                fg.append(f"[{ix}:a]asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                          f"apad,atrim=duration={d:.3f}[{k}a]")
            else:
                fg.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={d:.3f},aformat=sample_fmts=fltp[{k}a]")
            al.append(f"[{k}a]")
        sp = seg["speed"]
        vjoin = f"{''.join(vl)}concat=n={len(vl)}:v=1:a=0," if len(vl) > 1 else vl[0]
        fg.append(f"{vjoin}setpts=(PTS-STARTPTS)/{sp:.5f},fps={FPS},format=yuv420p,settb=AVTB[s{si}v]")
        ajoin = f"{''.join(al)}concat=n={len(al)}:v=0:a=1," if len(al) > 1 else f"{al[0]}"
        tempo = _atempo(sp) + "," if abs(sp - 1) > 1e-3 else ""
        fg.append(f"{ajoin}{tempo}volume={seg['volume']:g},atrim=duration={r['dur']:.3f}[s{si}a]")
        seg_labels.append((f"s{si}v", f"s{si}a"))
    # join segments: xfade / acrossfade where a transition is set, concat otherwise
    cv, ca = seg_labels[0]
    acc = rows[0]["dur"]
    for si in range(1, len(rows)):
        prev = rows[si - 1]
        nv, na = seg_labels[si]
        if prev["tr"] > 0:
            off = acc - prev["tr"]
            fg.append(f"[{cv}][{nv}]xfade=transition={prev['seg']['transition']['type']}:duration={prev['tr']:.3f}"
                      f":offset={off:.3f}[j{si}v]")
            fg.append(f"[{ca}][{na}]acrossfade=d={prev['tr']:.3f}[j{si}a]")
            acc += rows[si]["dur"] - prev["tr"]
        else:
            fg.append(f"[{cv}][{ca}][{nv}][{na}]concat=n=2:v=1:a=1[j{si}v][j{si}a]")
            acc += rows[si]["dur"]
        cv, ca = f"j{si}v", f"j{si}a"
    last = cv
    look = _look_filter(p["look"])
    if look:
        fg.append(f"[{last}]{look}[lk]")
        last = "lk"
    words = caption_words(p)
    punches = []
    if p["punch_ins"] and words:
        punches = punch_times(words, 0.0, total, [{"t0": 0, "t1": total, "layout": "track"}],
                              p["hook"]["text"] if p["hook"]["enabled"] else None)
        pf = punch_filter(punches, W=W, H=H)
        if pf:
            fg.append(f"[{last}]{pf}[pz]")
            last = "pz"
    # picture overlays
    for i, im in enumerate(p["images"]):
        path = edits_dir(run_dir) / "assets" / im["asset"] if run_dir else None
        if not path or not path.exists():
            continue
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{total:.3f}", "-i", str(path)]
        ix = n_in
        n_in += 1
        tw = max(2, int(W * im["w"]) // 2 * 2)
        fades = ""
        if im["fade"]:
            fd = min(0.25, (im["end"] - im["start"]) / 3)
            fades = (f",fade=t=in:st={im['start']:.3f}:d={fd:.3f}:alpha=1,"
                     f"fade=t=out:st={im['end'] - fd:.3f}:d={fd:.3f}:alpha=1")
        keys = im.get("keys") or []
        ck = chroma_filter(im.get("key"), "rgba")
        src_v = f"[{ix}:v]"
        if ck:
            fg.append(f"[{ix}:v]{ck}[imk{i}]")
            src_v = f"[imk{i}]"
        if keys:
            sc = _piecewise(keys, "scale", im["start"])
            rot = _piecewise(keys, "rot", im["start"], math.pi / 180)
            chain = (f"{src_v}format=rgba,scale=w='trunc({tw}*({sc})/2)*2':h=-2:eval=frame,"
                     f"rotate=a='{rot}':c=none:ow='hypot(iw,ih)':oh=ow")
            if any(k["opacity"] < 0.999 for k in keys):
                op = _piecewise(keys, "opacity", im["start"], var="T")
                chain += f",geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='alpha(X,Y)*({op})'"
            fg.append(f"{chain},colorchannelmixer=aa={im['opacity']:g}{fades}[im{i}]")
            xs = _piecewise(keys, "x", im["start"], W)
            ys = _piecewise(keys, "y", im["start"], H)
            fg.append(f"[{last}][im{i}]overlay=x='{xs}-w/2':y='{ys}-h/2':eval=frame"
                      f":enable='between(t,{im['start']:.3f},{im['end']:.3f})':eof_action=pass[ov{i}]")
        else:
            fg.append(f"{src_v}scale={tw}:-2,format=rgba,colorchannelmixer=aa={im['opacity']:g}{fades}[im{i}]")
            fg.append(f"[{last}][im{i}]overlay=x={im['x'] * W:.0f}-w/2:y={im['y'] * H:.0f}-h/2"
                      f":enable='between(t,{im['start']:.3f},{im['end']:.3f})':eof_action=pass[ov{i}]")
        last = f"ov{i}"
    # picture-in-picture videos (another clip of the run, or an uploaded video)
    pip_audio = []
    for i, v in enumerate(p.get("pips") or []):
        if v.get("asset"):
            path = edits_dir(run_dir) / "assets" / v["asset"] if run_dir else None
            has_a = True
            if not path or not path.exists():
                continue
            has_a = _probe(str(path))["has_audio"]
        else:
            src = p["sources"].get(v["src"])
            if not src:
                continue
            path, has_a = Path(src["path"]), src.get("has_audio", True)
        d = v["out"] - v["in"]
        if v["start"] >= total:
            continue
        d = min(d, total - v["start"])
        inputs += ["-ss", f"{v['in']:.3f}", "-t", f"{d:.3f}", "-i", str(path)]
        ix = n_in
        n_in += 1
        tw = max(2, int(W * v["w"]) // 2 * 2)
        ck = chroma_filter(v.get("key"))
        b = 0 if ck else v["border"]           # a keyed cut-out has no rectangle to frame
        bc = v["border_color"].replace("#", "0x")
        pad = f",pad=iw+{2 * b}:ih+{2 * b}:{b}:{b}:color={bc}" if b else ""
        if v.get("cover"):  # full-frame B-roll: fill the canvas, crop the rest
            fg.append(f"[{ix}:v]setpts=PTS-STARTPTS+{v['start']:.3f}/TB,fps={FPS},"
                      f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},"
                      f"{(ck + ',') if ck else ''}format=yuva420p[pip{i}]")
            pos = "x=0:y=0"
        else:
            fg.append(f"[{ix}:v]setpts=PTS-STARTPTS+{v['start']:.3f}/TB,fps={FPS},scale={tw}:-2:flags=lanczos{pad},"
                      f"{(ck + ',') if ck else ''}format=yuva420p[pip{i}]")
            pos = f"x={v['x'] * W:.0f}-w/2:y={v['y'] * H:.0f}-h/2"
        fg.append(f"[{last}][pip{i}]overlay={pos}"
                  f":enable='between(t,{v['start']:.3f},{v['start'] + d:.3f})':eof_action=pass[pv{i}]")
        last = f"pv{i}"
        if has_a and not v["mute"] and v["volume"] > 0:
            ms = int(v["start"] * 1000)
            fg.append(f"[{ix}:a]asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                      f"atrim=duration={d:.3f},volume={v['volume']:g},adelay={ms}|{ms}[pa{i}]")
            pip_audio.append(f"[pa{i}]")
    # hook title card
    hook_info = None
    hk = p["hook"]
    if hk["enabled"] and hk["text"].strip():
        png, bw, bh, y = hook_image(p, out.with_suffix(".hook.png"))
        f = W / 1080
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{total:.3f}", "-i", str(png)]
        ix = n_in
        n_in += 1
        en = f":enable='lte(t,{hk['seconds']:.3f})'" if hk["seconds"] else ""
        fg.append(f"[{ix}:v]scale={max(2, int(bw * f)) // 2 * 2}:-2[hk]")
        fg.append(f"[{last}][hk]overlay=x=(W-w)/2:y={y}{en}:eof_action=pass[vh]")
        last = "vh"
        hook_info = {"y": y, "w": bw, "h": bh}
    ass = captions_ass(p, out.with_suffix(".captions.ass"), W, H)
    if ass:
        fg.append(f"[{last}]subtitles='{_esc(str(ass))}':fontsdir='{_esc(str(FONTS))}'[cap]")
        last = "cap"
    emojis = caption_emojis(p, W, H) if ass else []
    for i, e in enumerate(emojis[:60]):
        from .emoji import png as emoji_png
        pth = emoji_png(e["emoji"], edits_dir(run_dir) / "emoji" if run_dir else out.parent / "emoji")
        if not pth:
            continue
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{total:.3f}", "-i", str(pth)]
        ix = n_in
        n_in += 1
        sz = max(8, int(e["size"]) // 2 * 2)
        pop = min(0.12, (e["end"] - e["start"]) / 3)
        fg.append(f"[{ix}:v]format=rgba,scale={sz}:-2,fade=t=in:st={e['start']:.3f}:d={pop:.3f}:alpha=1[em{i}]")
        fg.append(f"[{last}][em{i}]overlay=x={e['x']:.0f}-w/2:y={e['y']:.0f}-h/2"
                  f":enable='between(t,{e['start']:.3f},{e['end']:.3f})':eof_action=pass[emo{i}]")
        last = f"emo{i}"
    ovl = overlays_ass(p, out.with_suffix(".texts.ass"), W, H)
    if ovl:
        fg.append(f"[{last}]subtitles='{_esc(str(ovl))}':fontsdir='{_esc(str(FONTS))}'[txt]")
        last = "txt"
    vd = p["video"]
    vf = []
    if vd["fade_in"] > 0:
        vf.append(f"fade=t=in:st=0:d={vd['fade_in']:g}")
    if vd["fade_out"] > 0:
        vf.append(f"fade=t=out:st={max(0, total - vd['fade_out']):.3f}:d={vd['fade_out']:g}")
    if preview:
        vf.append(f"scale={W // 2 // 2 * 2}:{H // 2 // 2 * 2}")
    vf.append("format=yuv420p")
    fg.append(f"[{last}]{','.join(vf)}[vout]")
    # audio: master, fades, music with ducking, loudness
    au = p["audio"]
    af = []
    if au.get("denoise"):
        af.append(DENOISE)
    if au.get("enhance"):
        af.append(ENHANCE)
    if VOICES.get(au.get("voice") or "none"):
        af.append(VOICES[au["voice"]])
    af.append(f"volume={au['master']:g}")
    if au["fade_in"] > 0:
        af.append(f"afade=t=in:st=0:d={au['fade_in']:g}")
    if au["fade_out"] > 0:
        af.append(f"afade=t=out:st={max(0, total - au['fade_out']):.3f}:d={au['fade_out']:g}")
    fg.append(f"[{ca}]{','.join(af)}[am0]")
    if pip_audio:
        fg.append(f"[am0]{''.join(pip_audio)}amix=inputs={len(pip_audio) + 1}:duration=first:normalize=0[am]")
    else:
        fg.append("[am0]anull[am]")
    alast = "am"
    mu = au["music"]
    mpath = edits_dir(run_dir) / "assets" / mu["asset"] if (run_dir and mu.get("asset")) else None
    if mpath and mpath.exists():
        inputs += ["-stream_loop", "-1", "-ss", f"{mu['offset']:.3f}", "-i", str(mpath)]
        ix = n_in
        n_in += 1
        mf = [f"atrim=0:{total:.3f}", "asetpts=PTS-STARTPTS", "aresample=48000",
              "aformat=sample_fmts=fltp:channel_layouts=stereo", f"volume={mu['volume']:g}"]
        if mu["fade_in"] > 0:
            mf.append(f"afade=t=in:st=0:d={mu['fade_in']:g}")
        if mu["fade_out"] > 0:
            mf.append(f"afade=t=out:st={max(0, total - mu['fade_out']):.3f}:d={mu['fade_out']:g}")
        fg.append(f"[{ix}:a]{','.join(mf)}[mus]")
        if mu["duck"]:
            fg.append("[am]asplit=2[am1][am2]")
            fg.append("[mus][am2]sidechaincompress=threshold=0.02:ratio=9:attack=20:release=400[mduck]")
            fg.append("[am1][mduck]amix=inputs=2:duration=first:normalize=0[amx]")
        else:
            fg.append("[am][mus]amix=inputs=2:duration=first:normalize=0[amx]")
        alast = "amx"
    tail = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" if au["loudnorm"] and not preview else "aresample=48000"
    fg.append(f"[{alast}]{tail}[aout]")
    q = {"high": ("veryfast", "20"), "medium": ("veryfast", "23")}[p["export"]["quality"]]
    if preview:
        q = ("ultrafast", "30")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
           *inputs, "-filter_complex", ";".join(fg), "-map", "[vout]", "-map", "[aout]",
           "-c:v", "libx264", "-preset", q[0], "-crf", q[1], "-r", str(FPS), "-c:a", "aac", "-b:a", "160k",
           "-movflags", "+faststart", "-t", f"{total:.3f}", str(out)]
    return {"cmd": cmd, "total": total, "ass": str(ass) if ass else None, "overlays": str(ovl) if ovl else None,
            "punch_ins": punches, "hook": hook_info, "filter": ";".join(fg), "emojis": emojis}


def render(p: dict, out: Path, preview: bool = False, run_dir: Path | None = None, progress=None,
           cancel: threading.Event | None = None) -> dict:
    """Run the ffmpeg command; progress(fraction) is called as it goes."""
    b = build(p, out, preview, run_dir)
    tmp = Path(out).with_suffix(".part.mp4")
    cmd = b["cmd"][:-1] + [str(tmp)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    err_chunks: list[str] = []
    t = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    t.start()
    for line in proc.stdout:
        if cancel is not None and cancel.is_set():
            proc.kill()
            break
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                us = int(line.split("=", 1)[1])
                if progress and b["total"]:
                    progress(min(0.99, us / 1e6 / b["total"]))
            except ValueError:
                pass
    code = proc.wait()
    t.join(timeout=5)
    if cancel is not None and cancel.is_set():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("cancelled")
    if code != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg failed ({code}): {''.join(err_chunks)[-1200:]}")
    tmp.replace(out)
    if progress:
        progress(1.0)
    return b


# ---------------------------------------------------------------- export as a new clip version

def _seg_dur(s: dict) -> float:
    """Played length of one segment (speed ramps included)."""
    return timeline({"segments": [dict(s, transition={"type": "none", "dur": 0.4})]})[1]


def _cut(s: dict, secs: float, front: bool) -> None:
    """Move a segment's in (front) or out point so it plays `secs` seconds shorter (bisection, ramps included)."""
    full = _seg_dur(s)
    lo, hi = 0.0, s["out"] - s["in"] - 0.2
    key = "in" if front else "out"
    base = s[key]
    for _ in range(40):
        mid = (lo + hi) / 2
        s[key] = base + mid if front else base - mid
        if full - _seg_dur(s) < secs:
            lo = mid
        else:
            hi = mid
    s[key] = round(base + hi if front else base - hi, 3)


def _trim_front(p: dict, secs: float) -> None:
    """Cut `secs` seconds of finished video from the start (walking over whole pieces)."""
    segs = p["segments"]
    while secs > 1e-3 and segs:
        s = segs[0]
        dur = _seg_dur(s)
        if dur - secs > 0.2:
            _cut(s, secs, True)
            return
        if len(segs) == 1:
            raise ValueError("that would leave less than a moment of video")
        secs -= dur - (s["transition"]["dur"] if s["transition"]["type"] != "none" else 0)
        segs.pop(0)


def _trim_back(p: dict, secs: float) -> None:
    segs = p["segments"]
    while secs > 1e-3 and segs:
        s = segs[-1]
        dur = _seg_dur(s)
        if dur - secs > 0.2:
            _cut(s, secs, False)
            return
        if len(segs) == 1:
            raise ValueError("that would leave less than a moment of video")
        prev = segs[-2]
        secs -= dur - (min(prev["transition"]["dur"], dur / 2) if prev["transition"]["type"] != "none" else 0)
        prev["transition"] = {"type": "none", "dur": 0.4}
        segs.pop()


def apply_chat(p: dict, e: dict) -> dict:
    """Apply a chat edit (clipedit's whitelisted keys) to an editor project, so chat edits made after an editor
    export keep everything the editor did. Times are relative to the finished clip as it is now."""
    p = copy.deepcopy(p)
    _, total = timeline(p)
    if "start_at" in e:
        _trim_front(p, e["start_at"])
    if "trim_start" in e:
        _trim_front(p, e["trim_start"])
    if "shift_start" in e:
        d = e["shift_start"]
        if d > 0:
            _trim_front(p, d)
        else:
            s = p["segments"][0]
            lo = p["sources"][s["src"]]["window"][0]
            s["in"] = round(max(lo, s["in"] + d * s["speed"]), 3)
    if "end_at" in e:
        _trim_back(p, max(0.0, total - e["end_at"]))
    if "trim_end" in e:
        _trim_back(p, e["trim_end"])
    if timeline(p)[1] < 3:
        raise ValueError("that would leave less than 3 seconds")
    st = p["captions"]["style"]
    if "caption_preset" in e and e["caption_preset"] in caption_presets():
        keep = {"alignment": st["alignment"], "margin_v": st["margin_v"]}
        p["captions"]["style"] = dict(caption_presets()[e["caption_preset"]], **keep)
        p["captions"]["preset"] = e["caption_preset"]
        st = p["captions"]["style"]
    if "caption_scale" in e:
        st["font_size"] = int(max(12, min(160, round(st["font_size"] * e["caption_scale"]))))
        st["max_chars"] = max(1, int(round(st["max_chars"] / e["caption_scale"]))) if st["max_chars"] > 1 else 1
    if "caption_position" in e:
        st["alignment"] = e["caption_position"]
    if "punch_ins" in e:
        p["punch_ins"] = bool(e["punch_ins"])
    if "hook_text" in e:
        p["hook"]["text"] = e["hook_text"]
    if "hook_overlay" in e:
        p["hook"]["enabled"] = bool(e["hook_overlay"])
    if "layout" in e:
        for s in p["segments"]:
            s["frame"]["mode"] = "fit" if e["layout"] == "fit" else "auto"
    if "speed" in e:
        for s in p["segments"]:
            s["speed"] = e["speed"]
            s.setdefault("ramp", {})["on"] = False
    return p


def export(run_dir: Path, p: dict, progress=None, cancel=None, message: str = "editor", edits: dict | None = None,
           reply: str | None = None) -> dict:
    """Render the project at full quality as clips/<clip>.v<n>.mp4 and make it the clip's current version."""
    from .clipedit import _find, _lock as ce_lock, _public, _state
    run_dir = Path(run_dir)
    row = _find(_scores(run_dir), p["clip"])
    out = Path(row["path"]).with_name(f"{Path(row['path']).stem}.editing.mp4")
    info = render(p, out, preview=False, run_dir=run_dir, progress=progress, cancel=cancel)
    for suf in (".captions.ass", ".texts.ass", ".hook.png"):  # render's helper files, not wanted next to the clips
        out.with_suffix(suf).unlink(missing_ok=True)
    ex = p.get("extras") or {}
    if ex.get("card") and row.get("card") and Path(row["card"]).exists() and p["canvas"]["aspect"] == "9:16":
        from .variants import prepend
        body = out.with_suffix(".body.mp4")
        out.rename(body)
        prepend(Path(row["card"]), body, out)
        body.unlink(missing_ok=True)
    tk = ex.get("take")
    if tk and tk.get("audio") and Path(tk["audio"]).exists():
        from .take import mix
        body = out.with_suffix(".notake.mp4")
        out.rename(body)
        mix(body, tk["audio"], out, tk.get("mode", "pre"), tk.get("text"))
        body.unlink(missing_ok=True)
    with ce_lock:
        d = _scores(run_dir)
        row = _find(d, p["clip"])
        opts = d.get("render_opts") or {}
        vs = row.setdefault("versions", [])
        base = _state(row, opts)
        if not vs:
            vs.append({"v": 1, "path": row["path"], "message": "original", "edits": {}, "state": dict(base, path=row["path"])})
        n = len(vs) + 1
        final = Path(row["path"]).with_name(f"{Path(row['path']).stem}.v{n}.mp4")
        out.replace(final)
        out = final
        snap = edits_dir(run_dir) / f"{p['clip']}.v{n}.json"
        write_json(snap, p)
        rows, total = timeline(p)
        state = dict(base)
        state.update({"path": str(out), "editor_project": str(snap.relative_to(run_dir)),
                      "start": rows[0]["seg"]["in"], "end": rows[0]["seg"]["in"] + total,
                      "title": p["hook"]["text"] or base.get("title"), "hook_overlay": p["hook"]["enabled"],
                      "punch_ins": p["punch_ins"], "take": tk})
        summary = reply or f"Edited in the editor: {len(p['segments'])} piece(s), {total:.1f}s, {p['canvas']['aspect']}"
        vs.append({"v": n, "path": str(out), "message": message[:300], "edits": dict(edits or {}, editor=True),
                   "how": "editor", "reply": summary, "state": state})
        row["version"] = n
        if tk:  # keep row['take'] in step with the current version, as clipedit.select does
            row["take"] = tk
        else:
            row.pop("take", None)
        if row.get("originality") or tk:
            try:
                from . import originality as OR
                OR.recheck(row, d, run_dir)
            except Exception:
                pass
        write_json(run_dir / "scores.json", d)
    return {"ok": True, "version": n, "path": str(out), "seconds": total, "versions": _public(vs, n),
            "reply": f"{summary.rstrip('.')}. Saved as version {n}."}
