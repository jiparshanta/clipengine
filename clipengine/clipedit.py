"""Chat edits for one clip: "cut the first 3 seconds", "bigger captions", "no zooms", "change hook to X".

parse(message) -> edit dict (whitelisted keys only). Common commands are matched by regex; anything else
goes to the local Ollama model, whose JSON is validated against the same whitelist.
apply(run_dir, clip, edits) re-renders the clip as a NEW version file (clip_01.v2.mp4 ...), keeping every
earlier version; undo() moves back one version. Versions live in scores.json under the clip's "versions".
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

PRESETS = ("default", "hormozi", "pill", "lime", "oneword", "cine", "clean")
LAYOUTS = ("auto", "track", "split", "fit", "facecam")
POSITIONS = ("bottom", "middle", "top")
KEYS = {"trim_start": float, "trim_end": float, "start_at": float, "end_at": float, "shift_start": float,
        "caption_preset": str, "caption_scale": float, "caption_position": str, "punch_ins": bool,
        "hook_text": str, "hook_overlay": bool, "layout": str, "speed": float}
_lock = threading.Lock()


def _ts(s: str) -> float:
    """'25', '0:25', '1:02.5', '3s' -> seconds."""
    s = s.strip().rstrip("s").strip()
    parts = s.split(":")
    v = 0.0
    for p in parts:
        v = v * 60 + float(p)
    return v


NUM = r"(\d+:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?)"


def regex_parse(msg: str) -> dict:
    m = msg.strip()
    lo = m.lower()
    e: dict = {}
    if r := re.search(r"(?:hook|title)\s*(?:to|:|=)\s*[\"“']?(.+?)[\"”']?\s*$", m, re.I):
        e["hook_text"] = r.group(1).strip()
        return e
    if r := re.search(rf"(?:cut|trim|remove|drop|skip)\s+(?:the\s+)?first\s+{NUM}\s*(?:s|sec|secs|seconds)?", lo):
        e["trim_start"] = _ts(r.group(1))
    if r := re.search(rf"(?:cut|trim|remove|drop)\s+(?:the\s+)?last\s+{NUM}\s*(?:s|sec|secs|seconds)?", lo):
        e["trim_end"] = _ts(r.group(1))
    if r := re.search(rf"(?:end|stop|finish)\s+(?:it\s+)?(?:at|by)\s+{NUM}", lo):
        e["end_at"] = _ts(r.group(1))
    if r := re.search(rf"(?:start|begin)\s+(?:it\s+)?at\s+{NUM}", lo):
        e["start_at"] = _ts(r.group(1))
    if r := re.search(rf"start\s+{NUM}\s*(?:s|sec|secs|seconds)?\s+(earlier|later|sooner)", lo):
        v = _ts(r.group(1))
        e["shift_start"] = -v if r.group(2) in ("earlier", "sooner") else v
    for p in PRESETS:
        if re.search(rf"\b{p}\b", lo) and re.search(r"caption|subtitle|style|font|look", lo):
            e["caption_preset"] = p
    if re.search(r"(bigger|larger|increase|bump up)\b.*(caption|subtitle|text|font)|(caption|subtitle|text|font)s?\b.*\b(bigger|larger)", lo):
        e["caption_scale"] = 1.25
    if re.search(r"(smaller|shrink|decrease)\b.*(caption|subtitle|text|font)|(caption|subtitle|text|font)s?\b.*\bsmaller", lo):
        e["caption_scale"] = 0.8
    for pos, pat in (("middle", r"middle|center|centre"), ("top", r"\btop\b"), ("bottom", r"bottom|lower")):
        if re.search(rf"(caption|subtitle)s?.*\b({pat})\b|\b({pat})\b.*(caption|subtitle)", lo) and "caption_scale" not in e:
            e["caption_position"] = pos
            break
    if re.search(r"\bno\s+(zoom|punch)|(remove|turn off|disable|without)\s+(the\s+)?(zoom|punch)", lo):
        e["punch_ins"] = False
    elif re.search(r"(add|turn on|enable|more|with)\s+(the\s+)?(zoom|punch)", lo):
        e["punch_ins"] = True
    if re.search(r"(hide|remove|no|turn off|without)\s+(the\s+)?(hook|title)", lo):
        e["hook_overlay"] = False
    elif re.search(r"(show|add|turn on|put)\s+(the\s+)?(hook|title)", lo):
        e["hook_overlay"] = True
    if re.search(r"split\s*screen|split\s+layout|show both", lo):
        e["layout"] = "split"
    elif re.search(r"(fit|whole frame|full frame|don'?t crop|no crop)", lo):
        e["layout"] = "fit"
    elif re.search(r"(follow|track)\s+(the\s+)?(speaker|face)", lo):
        e["layout"] = "track"
    if r := re.search(r"(\d(?:\.\d+)?)\s*x\s*(?:speed)?|speed\s*(?:it\s*)?(?:up\s*)?(?:to\s*)?(\d(?:\.\d+)?)", lo):
        e["speed"] = float(r.group(1) or r.group(2))
    elif re.search(r"speed (it )?up|faster", lo):
        e["speed"] = 1.15
    elif re.search(r"slow (it )?down|slower", lo):
        e["speed"] = 0.9
    return e


LLM_PROMPT = """You turn a video editor's request about ONE short vertical clip into JSON edits.
Clip: {dur:.1f} s long. Transcript (with times in seconds from the clip start):
{words}
Request: "{msg}"
Allowed keys (omit what the request does not ask for):
 trim_start (seconds to cut from the start), trim_end (seconds to cut from the end),
 start_at / end_at (new start / end, seconds from the clip's current start), shift_start (move start: negative = earlier),
 caption_preset (default|hormozi|pill|lime|oneword|cine|clean), caption_scale (0.6-1.8), caption_position (bottom|middle|top),
 punch_ins (true/false), hook_text (string), hook_overlay (true/false), layout (auto|track|split|fit|facecam), speed (0.5-2.0).
For "start on his reaction" or similar, use start_at = the time of that moment from the transcript.
Return JSON: {{"edits": {{...}}, "reply": "short confirmation of what you changed"}}"""


def validate(e: dict, dur: float | None = None) -> dict:
    out = {}
    for k, typ in KEYS.items():
        if k not in e or e[k] is None or e[k] == "":
            continue
        v = e[k]
        try:
            if typ is bool:
                v = v if isinstance(v, bool) else str(v).lower() in ("true", "1", "yes", "on")
            elif typ is float:
                v = float(v)
            else:
                v = str(v).strip()
        except (TypeError, ValueError):
            continue
        if k in ("trim_start", "trim_end") and not 0 < v < (dur or 600):
            continue
        if k in ("start_at", "end_at") and not 0 <= v <= (dur or 600) + 30:
            continue
        if k == "shift_start" and not -30 <= v <= 30:
            continue
        if k == "caption_preset" and v not in PRESETS:
            continue
        if k == "caption_position" and v not in POSITIONS:
            continue
        if k == "layout" and v not in LAYOUTS:
            continue
        if k == "caption_scale":
            v = max(0.6, min(1.8, v))
        if k == "speed":
            if not 0.5 <= v <= 2.0:
                continue
        if k == "hook_text":
            v = v[:90]
        out[k] = v
    return out


def parse(msg: str, dur: float = 60.0, words: list | None = None, model: str | None = None) -> tuple[dict, str]:
    """(edits, how): how = 'rules' | model name | 'none'."""
    e = validate(regex_parse(msg), dur)
    if e:
        return e, "rules"
    if model:
        try:
            from .rank import OLLAMA, no_think
            import httpx
            ws = " ".join(f"[{w['t']:.1f}]{w['word']}" for w in (words or [])[:220])
            r = httpx.post(f"{OLLAMA}/api/chat", timeout=90, json={
                "model": model, "stream": False, "format": "json", **no_think(model),
                "options": {"temperature": 0, "seed": 42, "top_k": 1, "num_predict": 200, "num_ctx": 4096},
                "messages": [{"role": "user", "content": LLM_PROMPT.format(dur=dur, words=ws, msg=msg[:300])}]})
            r.raise_for_status()
            d = json.loads(r.json()["message"]["content"])
            e = validate(d.get("edits") or {}, dur)
            if e:
                return e, model
        except Exception:
            pass
    return {}, "none"


def describe(e: dict) -> str:
    bits = []
    if "trim_start" in e: bits.append(f"trimmed {e['trim_start']:g}s from the start")
    if "trim_end" in e: bits.append(f"trimmed {e['trim_end']:g}s from the end")
    if "start_at" in e: bits.append(f"now starts at {e['start_at']:g}s")
    if "end_at" in e: bits.append(f"now ends at {e['end_at']:g}s")
    if "shift_start" in e: bits.append(f"start moved {abs(e['shift_start']):g}s {'earlier' if e['shift_start'] < 0 else 'later'}")
    if "caption_preset" in e: bits.append(f"{e['caption_preset']} captions")
    if "caption_scale" in e: bits.append(f"captions {'bigger' if e['caption_scale'] > 1 else 'smaller'}")
    if "caption_position" in e: bits.append(f"captions at the {e['caption_position']}")
    if "punch_ins" in e: bits.append("zooms on" if e["punch_ins"] else "zooms off")
    if "hook_text" in e: bits.append(f"hook set to \"{e['hook_text']}\"")
    if "hook_overlay" in e: bits.append("hook title shown on screen" if e["hook_overlay"] else "hook title hidden")
    if "layout" in e: bits.append(f"{e['layout']} layout")
    if "speed" in e: bits.append(f"speed {e['speed']:g}x")
    s = ", ".join(bits)
    return (s[:1].upper() + s[1:] + ".") if s else ""


# ---------- applying ----------

def _state(row: dict, opts: dict) -> dict:
    """Current editable settings of a clip (from its newest version, else from the original render)."""
    vs = row.get("versions") or []
    cur = vs[row.get("version", len(vs)) - 1]["state"] if vs and row.get("version", len(vs)) > 0 else None
    if cur:
        return dict(cur)
    return {"start": row["start"], "end": row["end"], "caption_overrides": row.get("caption_overrides") or {},
            "punch_ins": bool(opts.get("punch_ins")), "title": row["title"], "hook_overlay": bool(opts.get("hook_overlay")),
            "layout": "auto", "speed": 1.0, "path": row["path"]}


def new_state(st: dict, e: dict, sents_end: float | None = None) -> dict:
    st = dict(st)
    st["caption_overrides"] = dict(st.get("caption_overrides") or {})
    base = st["start"]  # times in an edit are relative to the clip as it is now
    if "start_at" in e:
        st["start"] = base + e["start_at"]
    if "shift_start" in e:
        st["start"] = max(0.0, st["start"] + e["shift_start"])
    if "trim_start" in e:
        st["start"] += e["trim_start"]
    if "end_at" in e:
        st["end"] = base + e["end_at"]
    if "trim_end" in e:
        st["end"] -= e["trim_end"]
    if st["end"] - st["start"] < 3:
        raise ValueError("that would leave less than 3 seconds")
    co = st["caption_overrides"]
    if "caption_preset" in e:
        from .variants import caption_overrides
        size = co.get("font_size_scale")
        pos = co.get("alignment")
        co = dict(caption_overrides(e["caption_preset"]))
        co["_preset"] = e["caption_preset"]
        if size:
            co["font_size_scale"] = size
        if pos:
            co["alignment"] = pos
    if "caption_scale" in e:
        co["font_size_scale"] = round(co.get("font_size_scale", 1.0) * e["caption_scale"], 3)
    if "caption_position" in e:
        co["alignment"] = e["caption_position"]
    st["caption_overrides"] = co
    for k_e, k_s in (("punch_ins", "punch_ins"), ("hook_overlay", "hook_overlay"), ("layout", "layout"), ("speed", "speed")):
        if k_e in e:
            st[k_s] = e[k_e]
    if "hook_text" in e:
        st["title"] = e["hook_text"]
        st.setdefault("hook_overlay", False)
    return st


def render_state(d: dict, row: dict, st: dict, out: Path, brief: dict, opts: dict) -> dict:
    from . import reframe as F, render as V
    from .transcribe import flat_words
    words = flat_words(json.loads(Path(row["transcript_path"]).read_text()))
    cl = brief["clip"]
    if abs(st["start"] - row["start"]) < 0.01 and abs(st["end"] - row["end"]) < 0.01 and st.get("layout", "auto") == "auto":
        segs = row["layout"]
    else:
        segs = F.plan(row["part_path"], st["start"], st["end"], d["src_width"], d["src_height"], st.get("layout", "auto"))["segments"]
    co = {k: v for k, v in (st.get("caption_overrides") or {}).items() if not k.startswith("_")}
    scale = co.pop("font_size_scale", None)
    if scale:
        from .render import caption_style
        co["font_size"] = int(round(caption_style(co)["font_size"] * scale))
        co["max_chars"] = max(1, int(round(caption_style(co)["max_chars"] / scale)))
    rr = V.render(row["part_path"], st["start"], st["end"], segs, d["src_width"], d["src_height"], words, out,
                  st["title"] if st.get("hook_overlay") else None, cl["hook_style"], cl.get("hook_seconds"),
                  caption_overrides=co, punch_ins=bool(st.get("punch_ins")), captions=cl["captions_required"],
                  hook_y=cl.get("hook_position", "auto"))
    if opts.get("silence_cut"):
        V.silence_cut(out)
    sp = float(st.get("speed") or 1.0)
    if abs(sp - 1.0) > 0.01:
        from .util import run
        tmp = out.with_suffix(".speed.mp4")
        run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(out),
             "-filter_complex", f"[0:v]setpts=PTS/{sp}[v];[0:a]atempo={sp}[a]", "-map", "[v]", "-map", "[a]",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", str(tmp)])
        tmp.replace(out)
    if row.get("card") and Path(row["card"]).exists():
        from .variants import prepend
        body = out.with_suffix(".body.mp4")
        out.rename(body)
        prepend(Path(row["card"]), body, out)
        body.unlink(missing_ok=True)
    tk = st.get("take")
    if tk and tk.get("audio") and Path(tk["audio"]).exists():  # keep your voice take through later edits
        from .take import mix
        body = out.with_suffix(".notake.mp4")
        out.rename(body)
        mix(body, tk["audio"], out, tk.get("mode", "pre"), tk.get("text"))
        body.unlink(missing_ok=True)
    return rr


def _find(d: dict, clip: str) -> dict:
    stem = Path(str(clip)).stem.split(".v")[0]
    for r in d["clips"]:
        if Path(r["path"]).stem == stem or r.get("name") == stem:
            return r
    raise KeyError(f"no clip named {clip}")


def apply(run_dir: Path, clip: str, message: str, model: str | None = None, render=True) -> dict:
    from .edit import _brief
    from .util import write_json
    run_dir = Path(run_dir)
    with _lock:
        d = json.loads((run_dir / "scores.json").read_text())
        row = _find(d, clip)
        opts = d.get("render_opts") or {}
        st = _state(row, opts)
        words = [{"t": round(w["start"] - st["start"], 1), "word": w["word"]}
                 for w in _clip_words(row, st)]
        ed_proj = st.get("editor_project")
        if ed_proj and (run_dir / ed_proj).exists():
            from . import editor as ED
            proj = json.loads((run_dir / ed_proj).read_text())
            words = [{"t": round(w["start"], 1), "word": w["word"]} for w in ED.caption_words(proj)]
            edits, how = parse(message, ED.timeline(proj)[1], words, model)
        else:
            proj = None
            edits, how = parse(message, st["end"] - st["start"], words, model)
        if not edits:
            return {"ok": False, "reply": "I couldn't turn that into an edit. Try: 'cut the first 3 seconds', 'end at 0:25', "
                                          "'bigger captions', 'use pill captions', 'no zooms', 'change hook to ...'.", "how": how}
        if proj is not None:  # the current version came from the video editor: edit its project, not the old state
            from . import editor as ED
            p2 = ED.apply_chat(proj, edits)
            if not render:
                return {"ok": True, "reply": describe(edits), "edits": edits, "how": how, "project": p2}
    if proj is not None:
        res = ED.export(run_dir, p2, message=message, edits=edits, reply=describe(edits))
        ED.save(run_dir, p2)
        if "hook_text" in edits:
            with _lock:
                from .compliance import post_caption
                from .edit import _brief
                from .util import write_json
                d = json.loads((run_dir / "scores.json").read_text())
                row = _find(d, clip)
                row["caption"] = post_caption(_brief(d), edits["hook_text"])
                row["title"] = edits["hook_text"]
                write_json(run_dir / "scores.json", d)
        return dict(res, edits=edits, how=how)
    with _lock:
        d = json.loads((run_dir / "scores.json").read_text())
        row = _find(d, clip)
        opts = d.get("render_opts") or {}
        st = _state(row, opts)
        new = new_state(st, edits)
        vs = row.setdefault("versions", [])
        if not vs:  # version 1 = the original render, kept as is
            vs.append({"v": 1, "path": row["path"], "message": "original", "edits": {}, "state": dict(st, path=row["path"])})
        n = len(vs) + 1
        out = Path(row["path"]).with_name(f"{Path(row['path']).stem}.v{n}.mp4")
        if render:
            brief = _brief(d)
            render_state(d, row, new, out, brief, opts)
        new["path"] = str(out)
        reply = describe(edits)
        vs.append({"v": n, "path": str(out), "message": message[:300], "edits": edits, "how": how, "reply": reply, "state": new})
        row["version"] = n
        if "hook_text" in edits:
            from .compliance import post_caption
            row["caption"] = post_caption(_brief(d), edits["hook_text"])
            row["title"] = edits["hook_text"]
        write_json(run_dir / "scores.json", d)
        return {"ok": True, "reply": f"{reply} Saved as version {n}.", "edits": edits, "how": how, "version": n,
                "path": str(out), "versions": _public(vs, n)}


def _clip_words(row: dict, st: dict) -> list:
    try:
        from .transcribe import flat_words
        ws = flat_words(json.loads(Path(row["transcript_path"]).read_text()))
        return [w for w in ws if st["start"] <= w["start"] <= st["end"]]
    except Exception:
        return []


def _public(vs: list, cur: int) -> list:
    return [{"v": x["v"], "file": Path(x["path"]).name, "message": x["message"], "reply": x.get("reply", ""),
             "current": x["v"] == cur} for x in vs]


def versions(run_dir: Path, clip: str) -> dict:
    d = json.loads((Path(run_dir) / "scores.json").read_text())
    row = _find(d, clip)
    vs = row.get("versions") or [{"v": 1, "path": row["path"], "message": "original"}]
    cur = row.get("version", len(vs))
    return {"ok": True, "versions": _public(vs, cur), "current": cur}


def select(run_dir: Path, clip: str, v: int | None = None) -> dict:
    """Make version v current (default: one back = undo). Files are never deleted."""
    from .util import write_json
    run_dir = Path(run_dir)
    with _lock:
        d = json.loads((run_dir / "scores.json").read_text())
        row = _find(d, clip)
        vs = row.get("versions") or []
        if not vs:
            return {"ok": False, "reply": "This clip has no edits yet."}
        cur = row.get("version", len(vs))
        target = (cur - 1) if v is None else int(v)
        if not 1 <= target <= len(vs):
            return {"ok": False, "reply": "Nothing to undo." if v is None else "No such version."}
        row["version"] = target
        tk = (vs[target - 1].get("state") or {}).get("take")
        if bool(tk) != bool(row.get("take")) or (tk and tk != row.get("take")):
            # the take belongs to the versions that have it: undo past it and the clip has no take again
            if tk:
                row["take"] = tk
            else:
                row.pop("take", None)
            if row.get("originality"):
                from . import originality as OR
                OR.recheck(row, d, run_dir)
        write_json(run_dir / "scores.json", d)
        return {"ok": True, "reply": f"Now showing version {target}.", "version": target,
                "path": vs[target - 1]["path"], "versions": _public(vs, target)}
