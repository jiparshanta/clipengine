"""HTTP side of the video editor, used by webui.py (127.0.0.1 only).

GET  /api/editor/project?run=&clip=   project + everything the page needs (fonts, presets, proxies, run clips)
GET  /api/editor/job?run=&clip=       render progress
POST /api/editor/save                 {run, clip, project} -> cleaned project
POST /api/editor/add_clip             {run, clip, project, other} -> project with the other clip appended
POST /api/editor/reset                {run, clip, original} -> a fresh project from the clip
POST /api/editor/render               {run, clip, project, mode: preview|export} -> starts a render job
POST /api/editor/cancel               {run, clip}
POST /api/editor/upload               {run, name, data (base64)} -> picture / music asset for the run
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from pathlib import Path

from . import editor as E

MAX_UPLOAD = 25_000_000  # decoded bytes (pictures, music)
MAX_VIDEO_UPLOAD = 60_000_000
_jobs: dict[tuple[str, str], dict] = {}
_jobs_lock = threading.Lock()
MAGIC = {"png": [b"\x89PNG"], "jpg": [b"\xff\xd8\xff"], "jpeg": [b"\xff\xd8\xff"], "webp": [b"RIFF"],
         "mp3": [b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"], "wav": [b"RIFF"], "ogg": [b"OggS"], "opus": [b"OggS"],
         "m4a": [], "aac": [], "webm": [b"\x1aE\xdf\xa3"], "mp4": [], "mov": [], "m4v": []}


def _kind(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower()
    return "image" if ext in E.IMAGE_EXT else "video" if ext in E.VIDEO_EXT else "audio"


def _url(run: Path, path: Path | str) -> str:
    return f"/runs/{run.name}/{Path(path).resolve().relative_to(run.resolve()).as_posix()}"


def _page_data(run: Path, p: dict) -> dict:
    from . import fontlib
    proxies = {}
    for sid, src in p["sources"].items():
        try:
            proxies[sid] = {"url": _url(run, E.proxy(run, src)), "offset": src["window"][0]}
        except Exception as e:  # the editor still opens; the preview shows a notice for this source
            proxies[sid] = {"url": None, "offset": src["window"][0], "error": str(e)[-300:]}
    d = json.loads((run / "scores.json").read_text())
    clips = [{"name": Path(r["path"]).stem, "title": r.get("title") or "", "start": r.get("start"),
              "end": r.get("end"), "thumb": _url(run, r["thumb"]) if r.get("thumb") and Path(r["thumb"]).exists() else None}
             for r in d.get("clips") or []]
    assets = []
    adir = E.edits_dir(run) / "assets"
    if adir.is_dir():
        for f in sorted(adir.iterdir()):
            if E.ASSET_RE.match(f.name):
                assets.append({"name": f.name, "kind": _kind(f.name), "url": _url(run, f)})
    W, H = E.ASPECTS[p["canvas"]["aspect"]]
    return {"ok": True, "project": p, "proxies": proxies, "clips": clips, "assets": assets,
            "fonts": [{"name": r["name"], "url": f"/fonts/{r['file']}", "category": r["category"]} for r in fontlib.catalog()],
            "presets": E.caption_presets(), "transitions": list(E.TRANSITIONS), "looks": list(E.LOOKS),
            "aspects": {k: list(v) for k, v in E.ASPECTS.items()}, "effects": list(E.EFFECTS), "anims": list(E.ANIMS),
            "hook_styles": list(E.HOOK_STYLES), "size": [W, H], "timeline_total": E.timeline(p)[1],
            "versions": _versions(run, p["clip"]), "voices": list(E.VOICES), "auto_emoji": _auto_emoji()}


def _auto_emoji() -> dict:
    from .emoji import AUTO
    return AUTO


def _versions(run: Path, clip: str) -> list:
    try:
        from .clipedit import versions
        return versions(run, clip)["versions"]
    except Exception:
        return []


def _server_copy(run: Path, clip: str) -> dict:
    return E.load(run, clip)


def get(path: str, q: dict, run: Path | None) -> tuple[int, dict]:
    if run is None:
        return 400, {"ok": False, "error": "unknown run"}
    clip = (q.get("clip") or [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", clip or ""):
        return 400, {"ok": False, "error": "bad clip name"}
    if path == "/api/editor/project":
        try:
            p = E.load(run, clip)
        except KeyError as e:
            return 404, {"ok": False, "error": str(e).strip("'\"")}
        return 200, _page_data(run, p)
    if path == "/api/editor/job":
        with _jobs_lock:
            j = _jobs.get((run.name, E._stem(clip)))
            snap = {k: v for k, v in (j or {}).items() if k != "cancel"}
        return 200, {"ok": True, "job": snap or {"state": "idle"}}
    return 404, {"ok": False, "error": "not found"}


def post(path: str, body: dict, run: Path | None) -> tuple[int, dict]:
    if run is None:
        return 400, {"ok": False, "error": "open a run first"}
    if path == "/api/editor/upload":
        return _upload(run, body)
    clip = str(body.get("clip") or "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", clip):
        return 400, {"ok": False, "error": "bad clip name"}
    try:
        server = _server_copy(run, clip)
    except KeyError as e:
        return 404, {"ok": False, "error": str(e).strip("'\"")}
    try:
        if path == "/api/editor/reset":
            p = E.from_clip(run, clip, original=bool(body.get("original")))
            E.save(run, p)
            return 200, _page_data(run, p)
        if path == "/api/editor/cancel":
            with _jobs_lock:
                j = _jobs.get((run.name, server["clip"]))
            if j and j.get("cancel"):
                j["cancel"].set()
            return 200, {"ok": True}
        p = E.clean(body.get("project") or {}, server)
        if path == "/api/editor/save":
            E.save(run, p)
            return 200, {"ok": True, "project": p, "timeline_total": E.timeline(p)[1]}
        if path == "/api/editor/add_clip":
            other = str(body.get("other") or "")
            p, gid = E.add_source(run, p, other)
            E.save(run, p)
            data = _page_data(run, p)
            data["new_segment"] = gid
            return 200, data
        if path == "/api/editor/add_pip":
            other = str(body.get("other") or "")
            p, sid = E.add_source(run, p, other, append=False)
            from .clipedit import _find
            row = _find(json.loads((run / "scores.json").read_text()), other)
            T = float(body.get("at") or 0)
            vid = E._id("v")
            p.setdefault("pips", []).append({"id": vid, "src": sid, "asset": None, "in": round(row["start"], 3),
                                             "out": round(min(row["end"], row["start"] + 6), 3), "start": round(T, 3),
                                             "x": 0.72, "y": 0.2, "w": 0.42, "volume": 1.0, "mute": True, "border": 6,
                                             "border_color": "#FFFFFF"})
            p = E.clean(p, p)
            E.save(run, p)
            data = _page_data(run, p)
            data["new_pip"] = vid
            return 200, data
        if path == "/api/editor/hook":
            if not p["hook"]["text"].strip():
                return 200, {"ok": True, "url": None}
            png, w, h, y = E.hook_image(p, E.edits_dir(run) / f"{p['clip']}.hookpreview.png")
            return 200, {"ok": True, "url": _url(run, png) + f"?t={time.time():.3f}", "w": w, "h": h, "y": y}
        if path == "/api/editor/render":
            mode = "export" if body.get("mode") == "export" else "preview"
            E.save(run, p)
            return _start(run, p, mode)
    except (KeyError, ValueError) as e:
        return 400, {"ok": False, "error": str(e).strip("'\"")}
    return 404, {"ok": False, "error": "not found"}


def _start(run: Path, p: dict, mode: str) -> tuple[int, dict]:
    key = (run.name, p["clip"])
    with _jobs_lock:
        j = _jobs.get(key)
        if j and j.get("state") == "running":
            return 409, {"ok": False, "error": "a render for this clip is already running"}
        cancel = threading.Event()
        job = {"state": "running", "mode": mode, "progress": 0.0, "started": time.time(), "error": None,
               "url": None, "reply": None, "versions": None, "cancel": cancel}
        _jobs[key] = job

    def prog(f):
        with _jobs_lock:
            job["progress"] = round(f, 3)

    def work():
        try:
            if mode == "export":
                res = E.export(run, p, progress=prog, cancel=cancel)
                upd = {"url": _url(run, res["path"]) + f"?v={res['version']}", "reply": res["reply"],
                       "versions": res["versions"]}
            else:
                out = E.edits_dir(run) / f"{p['clip']}.preview.mp4"
                E.render(p, out, preview=True, run_dir=run, progress=prog, cancel=cancel)
                upd = {"url": _url(run, out) + f"?t={int(time.time())}", "reply": "Preview ready."}
            with _jobs_lock:
                job.update(upd, state="done", progress=1.0, seconds=round(time.time() - job["started"], 1))
        except Exception as e:
            with _jobs_lock:
                job.update(state="cancelled" if str(e) == "cancelled" else "error", error=str(e)[-600:])

    threading.Thread(target=work, daemon=True).start()
    return 200, {"ok": True, "job": {k: v for k, v in job.items() if k != "cancel"}}


def _upload(run: Path, body: dict) -> tuple[int, dict]:
    name = str(body.get("name") or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in E.IMAGE_EXT + E.AUDIO_EXT + E.VIDEO_EXT:
        return 400, {"ok": False, "error": "use a PNG, JPG or WEBP picture, an MP3, M4A, WAV, OGG, AAC or OPUS sound, "
                                           "or an MP4, MOV or WEBM video"}
    try:
        data = base64.b64decode(str(body.get("data") or ""), validate=True)
    except Exception:
        return 400, {"ok": False, "error": "data must be base64"}
    limit = MAX_VIDEO_UPLOAD if ext in E.VIDEO_EXT else MAX_UPLOAD
    if not data or len(data) > limit:
        return 400, {"ok": False, "error": f"the file is empty or larger than {limit // 1_000_000} MB"}
    sigs = MAGIC.get(ext) or []
    if sigs and not any(data.startswith(s) for s in sigs):
        return 400, {"ok": False, "error": f"that file does not look like a .{ext}"}
    if ext in ("mp4", "mov", "m4v", "m4a") and data[4:8] != b"ftyp":
        return 400, {"ok": False, "error": f"that file does not look like a .{ext}"}
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(name).stem).strip("-")[:40] or "asset"
    adir = E.edits_dir(run) / "assets"
    adir.mkdir(exist_ok=True)
    target = adir / f"{stem}.{ext}"
    k = 2
    while target.exists():
        target = adir / f"{stem}-{k}.{ext}"
        k += 1
    target.write_bytes(data)
    return 200, {"ok": True, "asset": {"name": target.name, "kind": _kind(target.name), "url": _url(run, target)}}
