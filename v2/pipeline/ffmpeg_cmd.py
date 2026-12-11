"""Pure builders for every external command v2 runs (ffmpeg, yt-dlp, streamlink).

Nothing here touches the disk or the network: each function returns an argv list (never a shell string), so the
unit tests can check the exact commands and the runner can execute them without quoting bugs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Sequence

OUT_W, OUT_H, OUT_FPS = 1080, 1920, 30
LOUDNORM = "loudnorm=I=-14:TP=-1.5:LRA=11"
FFMPEG = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]


def _t(x: float) -> str:
    return f"{float(x):.3f}"


def _esc_filter_path(p: str) -> str:
    """Escape a path for use inside a filtergraph option value (subtitles=..., fontsdir=...)."""
    return str(p).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


# --------------------------------------------------------------------------- source tools
def ytdlp_cmd(url: str, out_tmpl: str, *, kind: str = "url", section: tuple[float, float] | None = None,
              audio_only: bool = False, max_height: int = 1080, impersonate: str | None = "chrome",
              user_agent: str | None = None, ytdlp: str = "yt-dlp", info_json: bool = True) -> list[str]:
    """yt-dlp download command. Kick needs browser impersonation (curl_cffi) + Referer/Origin to pass Cloudflare."""
    if audio_only:
        fmt = "ba[ext=m4a]/ba/b"
    else:
        h = int(max_height)
        fmt = f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/b[height<={h}][ext=mp4]/bv*[height<={h}]+ba/b"
    cmd = [ytdlp, "--no-playlist", "--no-progress", "--newline", "-f", fmt, "-o", out_tmpl]
    if not audio_only:
        cmd += ["--merge-output-format", "mp4"]
    if info_json:
        cmd += ["--write-info-json"]
    if section:
        a, b = section
        cmd += ["--download-sections", f"*{_t(a)}-{_t(b)}"]
    if kind == "kick":
        if impersonate:
            cmd += ["--impersonate", impersonate]
        cmd += ["--add-header", "Referer:https://kick.com/", "--add-header", "Origin:https://kick.com"]
        if user_agent:
            cmd += ["--user-agent", user_agent]
    cmd.append(url)
    return cmd


def ytdlp_probe_cmd(url: str, *, kind: str = "url", impersonate: str | None = "chrome", user_agent: str | None = None,
                    ytdlp: str = "yt-dlp") -> list[str]:
    cmd = [ytdlp, "--no-playlist", "-J", "--no-warnings"]
    if kind == "kick":
        if impersonate:
            cmd += ["--impersonate", impersonate]
        cmd += ["--add-header", "Referer:https://kick.com/", "--add-header", "Origin:https://kick.com"]
        if user_agent:
            cmd += ["--user-agent", user_agent]
    return cmd + [url]


def ytdlp_list_cmd(url: str, *, kind: str = "url", limit: int = 10, impersonate: str | None = "chrome",
                   user_agent: str | None = None, ytdlp: str = "yt-dlp") -> list[str]:
    """Newest entries of a channel/playlist page as one JSON document (no downloads, no per-video requests)."""
    cmd = [ytdlp, "--flat-playlist", "-J", "--no-warnings", "--playlist-end", str(int(limit))]
    if kind == "kick":
        if impersonate:
            cmd += ["--impersonate", impersonate]
        cmd += ["--add-header", "Referer:https://kick.com/", "--add-header", "Origin:https://kick.com"]
        if user_agent:
            cmd += ["--user-agent", user_agent]
    return cmd + [url]


def wav_cmd(src: str, out: str, start: float | None = None, end: float | None = None) -> list[str]:
    """Clean 16 kHz mono 16-bit PCM WAV (what webrtcvad and whisper want)."""
    cmd = list(FFMPEG)
    if start is not None:
        cmd += ["-ss", _t(start)]
    if end is not None:
        cmd += ["-to", _t(end)] if start is None else ["-t", _t(end - start)]
    return cmd + ["-i", src, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out]


def trim_copy_cmd(src: str, out: str, start: float, end: float) -> list[str]:
    """Fast stream-copy trim of a local file (starts on the keyframe at/before `start`)."""
    return FFMPEG + ["-ss", _t(start), "-i", src, "-t", _t(end - start), "-map", "0", "-c", "copy",
                     "-avoid_negative_ts", "make_zero", out]


def proxy_clip_cmd(src: str, out: str, start: float, end: float, height: int = 480, audio_only: bool = False) -> list[str]:
    """Small upload proxy for Gemini: ~480p, 24 fps, mono 64k AAC. A 90 s window is a few MB."""
    cmd = FFMPEG + ["-ss", _t(start), "-i", src, "-t", _t(end - start)]
    if audio_only:
        return cmd + ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "aac", "-b:a", "64k", out]
    return cmd + ["-vf", f"scale=-2:{int(height)},fps=24", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                  "-ac", "1", "-ar", "32000", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", out]


def thumb_cmd(src: str, out: str, t: float = 1.0) -> list[str]:
    return FFMPEG + ["-ss", _t(t), "-i", src, "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", out]


def sfx_whoosh_cmd(out: str, seconds: float = 0.45) -> list[str]:
    """Procedural whoosh/rewind: pink noise through a falling band-pass sweep with a fast fade in/out."""
    d = float(seconds)
    flt = (f"bandpass=f=1800:width_type=o:w=2,"
           f"volume='0.9*sin(PI*t/{d:.3f})':eval=frame,"
           f"afade=t=in:d={d * 0.25:.3f},afade=t=out:st={d * 0.55:.3f}:d={d * 0.45:.3f},"
           f"aecho=0.6:0.4:30:0.25,aresample=48000")
    return FFMPEG + ["-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude=0.6:d={d:.3f}:r=48000",
                     "-af", flt, "-ac", "2", "-c:a", "pcm_s16le", out]


def streamlink_cmd(url: str, quality: str = "best", *, kind: str = "twitch", streamlink: str = "streamlink",
                   user_agent: str | None = None) -> list[str]:
    cmd = [streamlink, "--stdout", "--retry-streams", "5", "--retry-max", "20", "--stream-timeout", "60"]
    if kind == "twitch":
        cmd += ["--twitch-disable-ads"]
    if user_agent:
        cmd += ["--http-header", f"User-Agent={user_agent}"]
    return cmd + [url, quality]


def ytdlp_live_stdout_cmd(url: str, *, kind: str, impersonate: str | None = "chrome", user_agent: str | None = None,
                          ytdlp: str = "yt-dlp") -> list[str]:
    """Fallback for live mode when a streamlink plugin breaks: yt-dlp writes the live stream to stdout."""
    cmd = [ytdlp, "--no-part", "-f", "best", "-o", "-"]
    if kind == "kick":
        if impersonate:
            cmd += ["--impersonate", impersonate]
        cmd += ["--add-header", "Referer:https://kick.com/"]
        if user_agent:
            cmd += ["--user-agent", user_agent]
    return cmd + [url]


def segmenter_cmd(out_pattern: str, segment_s: int = 900) -> list[str]:
    """Read an MPEG-TS/FLV stream on stdin and write rolling MP4 chunks (stream copy, strftime names)."""
    return FFMPEG + ["-i", "pipe:0", "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-f", "segment",
                     "-segment_time", str(int(segment_s)), "-segment_format", "mp4",
                     "-segment_format_options", "movflags=+faststart", "-reset_timestamps", "1", "-strftime", "1",
                     out_pattern]


# --------------------------------------------------------------------------- variant render graph
@dataclass
class Shot:
    """A run of output frames: source time [t0, t1) (relative to the render input) with one layout segment."""
    t0: float
    t1: float
    seg: dict
    role: str = "body"          # climax | rewind | body

    @property
    def out_duration(self) -> float:
        d = self.t1 - self.t0
        return d / 2.0 if self.role == "rewind" else d


def shots_for_pieces(pieces: Sequence[tuple[float, float, str]], segments: Sequence[dict]) -> list[Shot]:
    """Cut every piece (t0, t1, role) at the layout segment boundaries it crosses. Times are relative to the
    render input. Segments come from v1 `reframe.plan` (t0/t1 relative to the same origin)."""
    segs = sorted(segments, key=lambda s: s["t0"]) or [{"t0": 0.0, "t1": 1e9, "layout": "fit"}]
    out: list[Shot] = []
    for a, b, role in pieces:
        if b - a <= 1e-3:
            continue
        cover = [s for s in segs if s["t1"] > a + 1e-6 and s["t0"] < b - 1e-6]
        if not cover:  # piece outside the analysed span: nearest segment
            cover = [min(segs, key=lambda s: min(abs(s["t0"] - a), abs(s["t1"] - b)))]
        ps = [Shot(max(a, s["t0"]), min(b, s["t1"]), s, role) for s in cover]
        ps = [x for x in ps if x.t1 - x.t0 > 1e-3] or [Shot(a, b, cover[0], role)]
        ps[0].t0, ps[-1].t1 = a, b  # gaps at the edges inherit the nearest segment
        if role == "rewind":        # played backwards: last shot first
            ps.reverse()
        out.extend(ps)
    return out


def output_duration(pieces: Sequence[tuple[float, float, str]]) -> float:
    return sum(((b - a) / 2.0 if r == "rewind" else (b - a)) for a, b, r in pieces)


def map_time(t: float, pieces: Sequence[tuple[float, float, str]]) -> float | None:
    """Output time where source time t (relative to the render input) first appears, or None if it is cut.
    Rewind pieces play backwards at 2x and never carry captions or overlays, so they are skipped."""
    acc = 0.0
    for a, b, r in pieces:
        if r != "rewind" and a - 1e-6 <= t <= b + 1e-6:
            return acc + (t - a)
        acc += (b - a) / 2.0 if r == "rewind" else (b - a)
    return None


@dataclass
class TimedOverlay:
    png: str
    start: float                # output seconds
    seconds: float
    x: int
    y: int
    fade: float = 0.15


@dataclass
class VariantSpec:
    src: str
    src_w: int
    src_h: int
    input_start: float          # -ss into `src`
    input_duration: float       # -t
    pieces: list[tuple[float, float, str]]          # relative to input_start
    segments: list[dict]                            # v1 reframe segments relative to input_start
    out: str
    audio_only: bool = False
    has_audio: bool = True
    ass: str | None = None
    fonts_dir: str | None = None
    overlays: list[TimedOverlay] = field(default_factory=list)
    headline_png: str | None = None
    headline_seconds: float = 3.0
    headline_y: int = 300
    zoom_to: float | None = None
    zoom_seconds: float = 3.0
    sfx: str | None = None                          # whoosh played over rewind pieces
    watermark_png: str | None = None
    watermark_xy: tuple[int, int] = (40, 1700)
    loop_fade: bool = False
    loudnorm: bool = True
    preset: str = "veryfast"
    crf: int = 20


def _segment_filter(seg: dict, W: int, H: int, lin: str, lout: str, k: int) -> str:
    from clipengine.reframe import segment_filter  # v1, reused unchanged
    return segment_filter(seg, W, H, lin, lout, k)


def variant_cmd(spec: VariantSpec, segment_filter=_segment_filter) -> list[str]:
    """One ffmpeg pass for one hook variant: layout crops per shot -> concat -> optional slow zoom -> captions ->
    headline card -> proof overlays -> watermark; audio pieces (+ whoosh over rewinds) -> concat -> loudnorm."""
    W, H = spec.src_w, spec.src_h
    total = output_duration(spec.pieces)
    if total <= 0:
        raise ValueError("variant has no footage")
    inputs = ["-ss", _t(spec.input_start), "-t", _t(spec.input_duration), "-i", spec.src]
    n_in = 1
    fg: list[str] = []

    # ---- audio
    a_pieces = list(spec.pieces)
    sfx_idx = None
    if spec.sfx and any(r == "rewind" for _, _, r in a_pieces):
        inputs += ["-i", spec.sfx]
        sfx_idx = n_in
        n_in += 1
    src_audio = [p for p in a_pieces if p[2] != "rewind"]
    if spec.has_audio:
        if len(src_audio) > 1:
            fg.append("[0:a]asplit=%d" % len(src_audio) + "".join(f"[as{i}]" for i in range(len(src_audio))))
        else:
            fg.append("[0:a]anull[as0]")
    a_labels, si = [], 0
    for i, (a, b, r) in enumerate(a_pieces):
        lab = f"ap{i}"
        if r == "rewind":
            d = (b - a) / 2.0
            if sfx_idx is not None:
                fg.append(f"[{sfx_idx}:a]atrim=0:{_t(d)},asetpts=PTS-STARTPTS,"
                          f"aformat=sample_rates=48000:channel_layouts=stereo,apad=whole_dur={_t(d)}[{lab}]")
            else:
                fg.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{_t(d)}[{lab}]")
        elif spec.has_audio:
            fg.append(f"[as{si}]atrim={_t(a)}:{_t(b)},asetpts=PTS-STARTPTS,"
                      f"aformat=sample_rates=48000:channel_layouts=stereo[{lab}]")
            si += 1
        else:
            fg.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{_t(b - a)}[{lab}]")
        a_labels.append(lab)
    if len(a_labels) > 1:
        fg.append("".join(f"[{l}]" for l in a_labels) + f"concat=n={len(a_labels)}:v=0:a=1[acat]")
    else:
        fg.append(f"[{a_labels[0]}]anull[acat]")
    achain = []
    if spec.loop_fade:
        achain += ["afade=t=in:d=0.08", f"afade=t=out:st={_t(max(0.0, total - 0.15))}:d=0.15"]
    achain += [LOUDNORM] if spec.loudnorm else []
    achain += ["aresample=48000"]
    a_for_video = None
    if spec.audio_only:
        fg.append("[acat]asplit=2[aout_pre][awave]")
        a_for_video = "awave"
        fg.append("[aout_pre]" + ",".join(achain) + "[aout]")
    else:
        fg.append("[acat]" + ",".join(achain) + "[aout]")

    # ---- video
    if spec.audio_only:
        fg.append(f"color=c=0x0E0F12:s={OUT_W}x{OUT_H}:r={OUT_FPS}:d={_t(total)}[bg]")
        fg.append(f"[{a_for_video}]showwaves=s={OUT_W}x560:mode=cline:rate={OUT_FPS}:colors=0xF5F5F5,format=yuva420p[wave]")
        fg.append("[bg][wave]overlay=0:680:shortest=1[vc]")
    else:
        shots = shots_for_pieces(spec.pieces, spec.segments)
        n = len(shots)
        if n > 1:
            fg.append(f"[0:v]fps={OUT_FPS},split={n}" + "".join(f"[i{k}]" for k in range(n)))
        else:
            fg.append(f"[0:v]fps={OUT_FPS}[i0]")
        for k, s in enumerate(shots):
            fg.append(f"[i{k}]trim=start={_t(s.t0)}:end={_t(s.t1)},setpts=PTS-STARTPTS[t{k}]")
            fg.append(segment_filter(s.seg, W, H, f"t{k}", f"c{k}", k))
            if s.role == "rewind":
                fg.append(f"[c{k}]reverse,setpts=0.5*PTS,gblur=sigma=6,eq=brightness=0.04,fps={OUT_FPS}[v{k}]")
            else:
                fg.append(f"[c{k}]setsar=1[v{k}]")
        if n > 1:
            fg.append("".join(f"[v{k}]" for k in range(n)) + f"concat=n={n}:v=1:a=0[vc]")
        else:
            fg.append("[v0]null[vc]")
    last = "vc"

    if spec.zoom_to and spec.zoom_to > 1.0:
        z, zs = float(spec.zoom_to) - 1.0, max(0.1, float(spec.zoom_seconds))
        fac = f"(1+{z:.4f}*min(t\\,{zs:.3f})/{zs:.3f})"
        fg.append(f"[{last}]scale=w='trunc({OUT_W}*{fac}/2)*2':h='trunc({OUT_H}*{fac}/2)*2':eval=frame:flags=bicubic,"
                  f"crop={OUT_W}:{OUT_H},setsar=1[vz]")
        last = "vz"
    if spec.ass:
        opt = f"subtitles='{_esc_filter_path(spec.ass)}'"
        if spec.fonts_dir:
            opt += f":fontsdir='{_esc_filter_path(spec.fonts_dir)}'"
        fg.append(f"[{last}]{opt}[vs]")
        last = "vs"
    if spec.headline_png:
        inputs += ["-loop", "1", "-t", _t(spec.headline_seconds), "-i", spec.headline_png]
        hs = float(spec.headline_seconds)
        fg.append(f"[{n_in}:v]format=rgba,fade=t=in:st=0:d=0.12:alpha=1,"
                  f"fade=t=out:st={_t(max(0.0, hs - 0.25))}:d=0.25:alpha=1[hl]")
        fg.append(f"[{last}][hl]overlay=x=(W-w)/2:y={int(spec.headline_y)}:eof_action=pass[vh]")
        last = "vh"
        n_in += 1
    for j, ov in enumerate(spec.overlays):
        inputs += ["-loop", "1", "-t", _t(ov.seconds), "-i", ov.png]
        fg.append(f"[{n_in}:v]format=rgba,fade=t=in:st=0:d={ov.fade:.2f}:alpha=1,"
                  f"fade=t=out:st={_t(max(0.0, ov.seconds - 0.2))}:d=0.2:alpha=1,"
                  f"setpts=PTS-STARTPTS+{_t(ov.start)}/TB[ov{j}]")
        fg.append(f"[{last}][ov{j}]overlay=x={int(ov.x)}:y={int(ov.y)}:eof_action=pass[vo{j}]")
        last = f"vo{j}"
        n_in += 1
    if spec.watermark_png:
        inputs += ["-i", spec.watermark_png]
        x, y = spec.watermark_xy
        fg.append(f"[{last}][{n_in}:v]overlay=x={int(x)}:y={int(y)}[vw]")
        last = "vw"
        n_in += 1
    fg.append(f"[{last}]format=yuv420p[vout]")

    return FFMPEG + inputs + [
        "-filter_complex", ";".join(fg), "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", spec.preset, "-crf", str(int(spec.crf)), "-profile:v", "high", "-r", str(OUT_FPS),
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", "-t", _t(total), spec.out]


def loudness_measure_cmd(path: str) -> list[str]:
    """First loudnorm pass on a finished file: prints integrated loudness etc. as JSON on stderr (info level)."""
    return ["ffmpeg", "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-i", path, "-vn",
            "-af", LOUDNORM + ":print_format=json", "-f", "null", "-"]


def parse_loudnorm_json(stderr: str) -> dict | None:
    """The JSON block loudnorm prints at the end of a measuring pass."""
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr or "", re.S)
    if not m:
        return None
    import json
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def loudnorm_fix_cmd(src: str, out: str, measured: dict) -> list[str]:
    """Second pass: linear gain to exactly -14 LUFS using the measured values; video is stream-copied."""
    flt = (f"{LOUDNORM}:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
           f"measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}:"
           f"offset={measured.get('target_offset', 0)}:linear=true,aresample=48000")
    return FFMPEG + ["-i", src, "-map", "0:v?", "-map", "0:a", "-c:v", "copy", "-af", flt, "-c:a", "aac",
                     "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", out]


def filter_graph(cmd: Iterable[str]) -> str:
    """The -filter_complex value of a built command (for tests and logs)."""
    cmd = list(cmd)
    return cmd[cmd.index("-filter_complex") + 1]


def parse_hms(s: str | float | int | None) -> float | None:
    """'1:02:03.5' | '62:03' | '3723' | 3723 -> seconds. None/'' -> None."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = s.strip().lower()
    if s in ("end", "start"):
        return None
    if not re.match(r"^\d+(:\d{1,2}){0,2}(\.\d+)?$", s):
        raise ValueError(f"bad time: {s!r} (use H:MM:SS, MM:SS or seconds)")
    t = 0.0
    for part in s.split(":"):
        t = t * 60 + float(part)
    return t
