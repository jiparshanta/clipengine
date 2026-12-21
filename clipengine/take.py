"""Your own voice take on a clip: the one addition every 2026 platform counts as original work.

A take is 3 to 20 seconds of *you* (not an AI voice) saying why the moment matters, what happens next, or what
you think of it. Modes:

    pre    freeze the first frame, play your take, then the clip (default: nothing of the moment is covered)
    post   the clip, then freeze the last frame and play your take (a reaction / verdict)
    over   your take over the opening, with the original audio ducked under it

The take's words (when given with --text, or transcribed) are burned in as captions during the take, so muted
viewers get your point of view too. The result is a new version file next to the clip (clip_01.take.mp4) and
row['take'] in scores.json, which the originality check reads.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from .util import FONTS, ffprobe, run

MODES = ("pre", "post", "over")
MAX_TAKE = 20.0


def _drawtext_ok() -> bool:
    try:
        r = run(["ffmpeg", "-hide_banner", "-filters"], check=False)
        return " drawtext " in r.stdout
    except Exception:
        return False


def _escape(t: str) -> str:
    return t.replace("\\", "\\\\").replace(":", "\\:").replace("'", "’").replace("%", "\\%")


def _wrap(text: str, width: int = 18, max_lines: int = 3) -> str:
    lines, cur = [], ""
    for w in text.split():
        if len(cur) + len(w) + 1 > width and cur:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,") + "..."
    return "\n".join(lines)


def filter_graph(mode: str, clip_dur: float, take_dur: float, text: str | None = None,
                 label: str = "MY TAKE", duck: float = 0.22, fontfile: str | None = None) -> tuple[str, float]:
    """(ffmpeg filter_complex, output duration) for input 0 = clip (video+audio) and input 1 = take audio."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    td = round(min(take_dur, MAX_TAKE), 3)
    norm = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    g = [f"[1:a]{norm},atrim=0:{td},asetpts=PTS-STARTPTS[take]", f"[0:a]{norm}[orig]"]
    if mode == "pre":
        g.append(f"[0:v]tpad=start_mode=clone:start_duration={td}[v0]")
        g.append("[take][orig]concat=n=2:v=0:a=1[a]")
        t0, t1, total = 0.0, td, clip_dur + td
    elif mode == "post":
        g.append(f"[0:v]tpad=stop_mode=clone:stop_duration={td}[v0]")
        g.append("[orig][take]concat=n=2:v=0:a=1[a]")
        t0, t1, total = clip_dur, clip_dur + td, clip_dur + td
    else:  # over: duck the original while you talk, then bring it back
        d = 0.25
        g.append("[0:v]null[v0]")
        g.append(f"[orig]volume='if(lt(t,{td}),{duck},1)':eval=frame[ducked]")
        g.append(f"[take]adelay={int(d * 1000)}:all=1[tk]")
        g.append("[ducked][tk]amix=inputs=2:duration=first:normalize=0[a]")
        t0, t1, total = d, min(clip_dur, td + d), clip_dur
    font = f"fontfile='{_escape(fontfile)}':" if fontfile else ""
    enable = f"enable='between(t,{t0:.2f},{t1:.2f})'"
    vtxt = "[v0]"
    if label:
        g.append(f"{vtxt}drawtext={font}text='{_escape(label)}':fontsize='w*0.05':fontcolor=white:box=1:boxcolor=0xFF5C2F@0.95:"
                 f"boxborderw=18:x=(w-text_w)/2:y=h*0.53:{enable}[v1]")
        vtxt = "[v1]"
    if text:
        g.append(f"{vtxt}drawtext={font}text='{_escape(_wrap(text))}':fontsize='w*0.068':fontcolor=white:borderw=5:"
                 f"bordercolor=black:line_spacing=12:x=(w-text_w)/2:y=h*0.62:{enable}[v2]")
        vtxt = "[v2]"
    g.append(f"{vtxt}format=yuv420p[v]")
    return ";".join(g), round(total, 3)


def mix(clip: str | Path, take_audio: str | Path, out: str | Path, mode: str = "pre", text: str | None = None,
        label: str = "MY TAKE") -> dict:
    clip, take_audio, out = Path(clip), Path(take_audio), Path(out)
    ci, ti = ffprobe(clip), ffprobe(take_audio)
    if not ti["has_audio"] or ti["duration"] < 1.0:
        raise ValueError("the take needs at least 1 second of audio")
    if not ci["has_audio"]:
        raise ValueError("the clip has no audio track")
    draw = _drawtext_ok()
    font = FONTS / "Montserrat-ExtraBold.ttf"
    fg, total = filter_graph(mode, ci["duration"], ti["duration"], text if draw else None, label if draw else "",
                             fontfile=str(font) if font.exists() else None)
    tmp = out.with_suffix(".tmp.mp4")
    run(["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", str(clip), "-i", str(take_audio),
         "-filter_complex", fg, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-r", str(round(ci["fps"]) or 30), "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp)])
    shutil.move(str(tmp), out)
    return {"mode": mode, "take_seconds": round(min(ti["duration"], MAX_TAKE), 2), "duration": total,
            "path": str(out), "text": text, "captioned": bool(draw and text)}


def apply_to_run(run_dir: Path, clip: str, take_audio: str | Path, mode: str = "pre", text: str | None = None) -> dict:
    """Mix a take into a run's clip, keep it as a new version (so undo works) and record row['take']."""
    from . import clipedit as CE
    with CE._lock:  # same lock as chat edits: both rewrite scores.json
        return _apply(run_dir, clip, take_audio, mode, text)


def _apply(run_dir: Path, clip: str, take_audio: str | Path, mode: str, text: str | None) -> dict:
    from . import clipedit as CE
    from .util import write_json
    run_dir = Path(run_dir)
    d = json.loads((run_dir / "scores.json").read_text())
    row = CE._find(d, clip)
    vs = row.setdefault("versions", [])
    if not vs:
        vs.append({"v": 1, "path": row["path"], "message": "original", "edits": {},
                   "state": dict(CE._state(row, d.get("render_opts") or {}), path=row["path"])})
    cur_i = row.get("version", len(vs)) - 1
    cur = vs[cur_i]
    src = Path(cur["path"])
    n = len(vs) + 1
    out = Path(row["path"]).with_name(f"{Path(row['path']).stem}.v{n}.mp4")
    tmp_base = None
    if (cur.get("state") or {}).get("take"):
        # A new take replaces the old one instead of stacking a second take on top of it.
        j = cur_i
        while j > 0 and "take" in (vs[j].get("edits") or {}):
            j -= 1
        if not (vs[j].get("state") or {}).get("take"):
            src = Path(vs[j]["path"])
        else:  # chat edits came after the old take: re-render this version without it
            from .edit import _brief
            tmp_base = out.with_suffix(".base.mp4")
            st = {k: v for k, v in cur["state"].items() if k != "take"}
            CE.render_state(d, row, st, tmp_base, _brief(d), d.get("render_opts") or {})
            src = tmp_base
    # one file per take (versions keep pointing at their own audio, so undo and later edits stay right)
    keep = run_dir / "takes" / f"{Path(row['path']).stem}.v{n}{Path(take_audio).suffix or '.wav'}"
    keep.parent.mkdir(parents=True, exist_ok=True)
    if Path(take_audio).resolve() != keep.resolve():
        shutil.copyfile(take_audio, keep)
    try:
        info = mix(src, keep, out, mode, text)
    finally:
        if tmp_base is not None:
            tmp_base.unlink(missing_ok=True)
    info["audio"] = str(keep)
    max_s = ((d.get("brief") or {}).get("clip") or {}).get("max_seconds")
    if max_s and info["duration"] > float(max_s):
        info["warning"] = (f"With your take the clip runs {info['duration']:.0f}s, over the brief's {max_s}s limit: "
                           "use a shorter take, mode 'over', or trim the clip.")
    state = dict(cur.get("state") or {}, path=str(out), take=info)
    vs.append({"v": n, "path": str(out), "message": f"added my take ({mode})", "edits": {"take": mode},
               "reply": "Added your take.", "state": state})
    row["version"] = n
    row["take"] = info
    from . import originality as OR
    OR.recheck(row, d, run_dir)
    write_json(run_dir / "scores.json", d)
    _ledger_version(row["path"], out, mode, info["duration"])
    return info


def _ledger_version(parent: str, out: Path, mode: str, duration: float) -> None:
    """Record the take version in the results ledger (when there is one) so the smarter mix can learn which take
    style earns the most. Posting the .vN file then credits its results to this take."""
    try:
        from . import ledger as L
        if not L.db_path().exists():
            return
        con = L.connect()
        try:
            L.add_version(con, str(parent), str(out), take_mode=mode, duration=round(float(duration), 2))
        finally:
            con.close()
    except Exception:
        pass   # learning never blocks an edit
