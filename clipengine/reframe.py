"""16:9 -> 9:16 layout planning with mediapipe (Apache-2.0; no Ultralytics/AGPL).

One ffmpeg decode per clip feeds both the scene-cut detector (scdet on every
frame) and a 4 fps RGB sample stream. Per shot:
  * faces (BlazeFace short-range) are tracked by horizontal position;
  * the active speaker is the face whose mouth region moves most (frame diff of
    the lower half of the face box, normalised by global frame motion), with
    hysteresis so the crop does not ping-pong;
  * two talking faces that trade turns quickly -> SPLIT (stacked 1080x960 panels);
  * no face -> EfficientDet-Lite0 "person" boxes (wide shots); still nothing ->
    FIT (whole frame on a blurred backdrop).
The camera stays still inside each segment (no jitter), and moves only on cuts or
speaker changes. Output is a list of segments in clip-local seconds.
"""
from __future__ import annotations

import re
import subprocess
import threading
from dataclasses import dataclass, field

import numpy as np

from .util import MODELS, log

SAMPLE_FPS = 4
SAMPLE_W = 960

_face_det = None
_obj_det = None
_yunet = None
STATS = {"frames": 0, "blaze": 0, "yunet": 0}


def _yunet_det(w, h):
    """OpenCV YuNet (MIT model): finds the small faces of wide shots that BlazeFace short-range misses."""
    global _yunet
    path = MODELS / "face_detection_yunet_2023mar.onnx"
    if not path.exists():
        return None
    import cv2
    if _yunet is None:
        _yunet = cv2.FaceDetectorYN.create(str(path), "", (w, h), 0.6, 0.3, 50)
    _yunet.setInputSize((w, h))
    return _yunet


def _detectors():
    global _face_det, _obj_det
    if _face_det is None:
        import mediapipe as mp
        from mediapipe.tasks import python as mpp
        from mediapipe.tasks.python import vision
        _face_det = vision.FaceDetector.create_from_options(vision.FaceDetectorOptions(
            base_options=mpp.BaseOptions(model_asset_path=str(MODELS / "blaze_face_short_range.tflite")),
            min_detection_confidence=0.45))
        obj_path = MODELS / "efficientdet_lite0.tflite"
        if obj_path.exists():
            _obj_det = vision.ObjectDetector.create_from_options(vision.ObjectDetectorOptions(
                base_options=mpp.BaseOptions(model_asset_path=str(obj_path)),
                score_threshold=0.35, category_allowlist=["person"], max_results=4))
    return _face_det, _obj_det


def _mp_image(rgb):
    import mediapipe as mp
    return mp.Image(image_format=mp.ImageFormat.SRGB, data=np.ascontiguousarray(rgb))


@dataclass
class Frame:
    t: float
    faces: list = field(default_factory=list)  # dicts: cx, cy, w, h (0..1), score, mouth
    motion: float = 0.0


def decode(path: str, start: float, dur: float, src_w: int, src_h: int):
    """Yield (t, rgb) at SAMPLE_FPS and return scene-cut times (clip-local)."""
    h = int(round(SAMPLE_W * src_h / src_w / 2) * 2)
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
           "-i", path, "-an", "-sn", "-vf", f"scale={SAMPLE_W}:{h},scdet=threshold=11,fps={SAMPLE_FPS}",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    cuts: list[float] = []
    err_lines: list[str] = []

    def _err():
        for line in p.stderr:
            s = line.decode("utf-8", "ignore")
            m = re.search(r"lavfi\.scd\.time:\s*([\d.]+)", s)
            if m:
                cuts.append(float(m.group(1)))
            err_lines.append(s)
            if len(err_lines) > 50:
                err_lines.pop(0)
    th = threading.Thread(target=_err, daemon=True)
    th.start()
    n = SAMPLE_W * h * 3
    frames = []
    i = 0
    while True:
        buf = p.stdout.read(n)
        if len(buf) < n:
            break
        frames.append(((i + 0.5) / SAMPLE_FPS, np.frombuffer(buf, np.uint8).reshape(h, SAMPLE_W, 3)))
        i += 1
    p.wait()
    th.join(timeout=5)
    if not frames:
        raise RuntimeError("reframe decode produced no frames: " + "".join(err_lines[-5:]))
    return frames, sorted(c for c in cuts if 0.3 < c < dur - 0.3)


def analyse(frames) -> list[Frame]:
    face_det, _ = _detectors()
    out = []
    prev_gray = None
    for t, rgb in frames:
        gray = rgb.mean(axis=2).astype(np.float32)
        H, W = gray.shape
        fr = Frame(t=t)
        if prev_gray is not None:
            fr.motion = float(np.mean(np.abs(gray - prev_gray)))
        res = face_det.detect(_mp_image(rgb))
        boxes = [(d.bounding_box.origin_x, d.bounding_box.origin_y, d.bounding_box.width, d.bounding_box.height,
                  float(d.categories[0].score)) for d in res.detections]
        STATS["frames"] += 1
        if boxes:
            STATS["blaze"] += 1
        else:
            yn = _yunet_det(W, H)
            if yn is not None:
                import cv2
                _, found = yn.detect(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
                if found is not None:
                    boxes = [(int(f[0]), int(f[1]), int(f[2]), int(f[3]), float(f[-1])) for f in found if f[3] >= 14]
                    if boxes:
                        STATS["yunet"] += 1
        for bx, by, bw, bh, score in boxes:
            x0, y0 = max(0, bx), max(0, by)
            x1, y1 = min(W, bx + bw), min(H, by + bh)
            if x1 - x0 < 8 or y1 - y0 < 8:
                continue
            mouth = 0.0
            if prev_gray is not None:
                my0 = int(y0 + (y1 - y0) * 0.55)
                a, b = gray[my0:y1, x0:x1], prev_gray[my0:y1, x0:x1]
                if a.size:
                    mouth = float(np.mean(np.abs(a - b)))
            fr.faces.append({"cx": (x0 + x1) / 2 / W, "cy": (y0 + y1) / 2 / H, "w": (x1 - x0) / W,
                             "h": (y1 - y0) / H, "score": score, "mouth": mouth})
        prev_gray = gray
        out.append(fr)
    return out


def _persons(rgb):
    _, obj = _detectors()
    if obj is None:
        return []
    H, W = rgb.shape[:2]
    res = obj.detect(_mp_image(rgb))
    ps = []
    for d in res.detections:
        bb = d.bounding_box
        ps.append({"cx": (bb.origin_x + bb.width / 2) / W, "cy": (bb.origin_y + bb.height * 0.15) / H,
                   "w": bb.width / W, "h": bb.height / H, "score": float(d.categories[0].score)})
    return [p for p in ps if p["h"] > 0.2]


def _tracks(frs: list[Frame]) -> list[dict]:
    tracks: list[dict] = []
    for fi, fr in enumerate(frs):
        for f in fr.faces:
            best, bd = None, 0.12
            for tr in tracks:
                d = abs(np.mean(tr["cx"][-8:]) - f["cx"])
                if d < bd:
                    best, bd = tr, d
            if best is None:
                best = {"cx": [], "cy": [], "h": [], "w": [], "frames": {}, "mouth": {}}
                tracks.append(best)
            if fi in best["frames"]:
                continue
            best["cx"].append(f["cx"]); best["cy"].append(f["cy"]); best["h"].append(f["h"]); best["w"].append(f["w"])
            best["frames"][fi] = f
            gm = fr.motion or 1e-3
            best["mouth"][fi] = f["mouth"] / (gm + 1.0)
    n = max(1, len(frs))
    for tr in tracks:
        tr["presence"] = len(tr["frames"]) / n
        tr["mcx"], tr["mcy"] = float(np.median(tr["cx"])), float(np.median(tr["cy"]))
        tr["mh"], tr["mw"] = float(np.median(tr["h"])), float(np.median(tr["w"]))
    tracks = [t for t in tracks if t["presence"] >= 0.3]
    tracks.sort(key=lambda t: -(t["presence"] * t["mh"]))
    return tracks


def _speaker_runs(trs: list[dict], frs_idx: list[int], bin_frames: int = SAMPLE_FPS):
    """Active-speaker index per bin with hysteresis -> list of (bin_start_idx, bin_end_idx, track)."""
    bins = [frs_idx[i:i + bin_frames] for i in range(0, len(frs_idx), bin_frames)]
    act = np.array([[np.mean([tr["mouth"].get(fi, 0.0) for fi in b]) for tr in trs] for b in bins])
    if len(act) >= 3:  # light temporal smoothing
        k = np.array([0.25, 0.5, 0.25])
        act = np.stack([np.convolve(np.pad(act[:, j], 1, mode="edge"), k, "valid") for j in range(act.shape[1])], 1)
    cur = int(np.argmax(act[:min(2, len(act))].sum(0)))
    seq, pend = [], 0
    for row in act:
        other = 1 - cur
        if row[other] > row[cur] * 1.35 + 0.02:
            pend += 1
            if pend >= 2:
                cur, pend = other, 0
                if len(seq) >= 1:
                    seq[-1] = cur  # the switch actually began one bin earlier
        else:
            pend = 0
        seq.append(cur)
    runs, s = [], 0
    for i in range(1, len(seq) + 1):
        if i == len(seq) or seq[i] != seq[s]:
            runs.append((s, i, seq[s]))
            s = i
    return runs, len(bins)


def plan(path: str, start: float, end: float, src_w: int, src_h: int, layout_pref: str = "auto") -> dict:
    dur = end - start
    if src_w / src_h < 0.7:
        return {"segments": [{"t0": 0.0, "t1": dur, "layout": "native"}], "cuts": [], "first": {"face": 1.0}}
    frames, cuts = decode(path, start, dur, src_w, src_h)
    frs = analyse(frames)
    bounds = [0.0] + cuts + [dur]
    segs = []
    for si in range(len(bounds) - 1):
        a, b = bounds[si], bounds[si + 1]
        idx = [i for i, f in enumerate(frs) if a <= f.t < b]
        if not idx:
            # very short shot between samples: inherit previous layout
            if segs:
                segs[-1]["t1"] = b
            continue
        shot = [frs[i] for i in idx]
        trs = _tracks(shot)
        if layout_pref == "fit":
            trs = []
        if not trs:
            mid = frames[idx[len(idx) // 2]][1]
            ps = sorted(_persons(mid), key=lambda p: -p["h"])
            if len(ps) == 1 or (ps and (len(ps) < 2 or ps[1]["h"] < 0.6 * ps[0]["h"])):
                segs.append({"t0": a, "t1": b, "layout": "track", "cx": ps[0]["cx"], "src": "person"})
            elif len(ps) >= 2 and min(ps[0]["h"], ps[1]["h"]) > 0.45 and layout_pref != "track":
                l, r = sorted(ps[:2], key=lambda p: p["cx"])
                segs.append({"t0": a, "t1": b, "layout": "split", "faces": [_box(l, True), _box(r, True)], "src": "person"})
            else:
                segs.append({"t0": a, "t1": b, "layout": "fit", "src": "none"})
            continue
        if is_facecam(trs[0], layout_pref) and not _real_person(trs, frames[idx[len(idx) // 2]][1], layout_pref):
            # streamer layout: a small, still webcam overlay in a corner over gameplay -> cam on top, game below
            segs.append({"t0": a, "t1": b, "layout": "facecam", "cam": _box(trs[0]), "src": "facecam"})
            continue
        if len(trs) == 1 or trs[1]["mh"] < 0.55 * trs[0]["mh"] or layout_pref == "single":
            segs.append({"t0": a, "t1": b, "layout": "track", "cx": trs[0]["mcx"], "src": "face"})
            continue
        two = sorted(trs[:2], key=lambda t: t["mcx"])
        runs, nb = _speaker_runs(two, list(range(len(shot))))
        short_turns = sum(1 for r in runs if (r[1] - r[0]) < 3)
        both_talk = len({r[2] for r in runs}) == 2
        if layout_pref == "split" or (layout_pref == "auto" and both_talk and short_turns >= 2):
            segs.append({"t0": a, "t1": b, "layout": "split", "faces": [_box(t) for t in two], "src": "face"})
            continue
        for r0, r1, k in runs:
            t0 = a + r0 * (b - a) / nb
            t1 = a + r1 * (b - a) / nb
            segs.append({"t0": t0, "t1": t1, "layout": "track", "cx": two[k]["mcx"], "src": "speaker"})
    segs = _merge(segs, src_w, src_h)
    for sg in segs:
        sg["heads"] = _heads_out(sg, [f for f in frs if sg["t0"] <= f.t < sg["t1"]], src_w, src_h)
    # first-1.5 s attention check data for compliance
    first = [f for f in frs if f.t <= 1.5]
    face_first = sum(1 for f in first if f.faces) / max(1, len(first))
    motion_first = float(np.mean([f.motion for f in first[1:]])) if len(first) > 1 else 0.0
    cut_first = any(c <= 1.5 for c in cuts)
    lay_first = segs[0]["layout"] if segs else "fit"
    return {"segments": segs, "cuts": [round(c, 3) for c in cuts],
            "first": {"face": round(face_first, 2), "motion": round(motion_first, 2), "cut": cut_first,
                      "layout": lay_first},
            "face_frames": round(sum(1 for f in frs if f.faces) / max(1, len(frs)), 3)}


def is_facecam(t, layout_pref="auto") -> bool:
    if layout_pref == "facecam":
        return True
    if layout_pref != "auto":
        return False
    still = float(np.std(t["cx"])) < 0.02 and float(np.std(t["cy"])) < 0.03
    return t["mh"] < 0.16 and (t["mcx"] < 0.3 or t["mcx"] > 0.7) and still and t["presence"] >= 0.6


def _real_person(trs: list, mid_frame, layout_pref="auto") -> bool:
    """Veto for the facecam guess: a webcam overlay is ONE small face with no full body around it. A wide
    podcast/interview shot has a second face, or a person box much taller than the face that contains it
    (measured: Replit interview wide shot, faces 0.096 / 0.063 tall, bodies 0.66 / 0.50 tall)."""
    if layout_pref == "facecam":
        return False
    t = trs[0]
    if any(o["presence"] >= 0.5 and o["mh"] >= 0.4 * t["mh"] for o in trs[1:]):
        return True
    for p in _persons(mid_frame):
        if p["h"] >= 0.35 and p["h"] >= 3.0 * t["mh"] and abs(p["cx"] - t["mcx"]) < p["w"] / 2:
            return True
    return False


CAM_H = 720  # facecam layout: webcam panel 1080x720 on top, gameplay 1080x1200 below


def cam_box(face, W, H):
    ch = float(np.clip(face["h"] * H * 3.0, H * 0.16, H * 0.5))
    cw = ch * 1080 / CAM_H
    cw, ch = _even(min(cw, W)), _even(min(ch, H))
    x = int(np.clip(face["cx"] * W - cw / 2, 0, W - cw))
    y = int(np.clip(face["cy"] * H - ch * 0.45, 0, H - ch))
    return x, y, cw, ch


def game_box(face, W, H):
    cw = _even(H * 1080 / (1920 - CAM_H))
    return int((W - cw) / 2), 0, cw, H


def _box(t, person=False):
    if person:
        return {"cx": t["cx"], "cy": t["cy"], "h": t["h"] * 0.25}
    return {"cx": t["mcx"], "cy": t["mcy"], "h": t["mh"]}


def _merge(segs, W, H):
    out = []
    for s in segs:
        if s["t1"] - s["t0"] < 0.05:
            continue
        if out:
            p = out[-1]
            same = p["layout"] == s["layout"] and (
                (s["layout"] == "track" and abs(p["cx"] - s["cx"]) * W < 40) or s["layout"] == "fit")
            if same or (s["t1"] - s["t0"]) < 0.5:
                p["t1"] = s["t1"]
                continue
        out.append(dict(s))
    return out


# ------------------------------------------------------------ geometry + ffmpeg filters
def _even(x):
    return int(round(x / 2) * 2)


def track_box(cx, W, H):
    cw = _even(H * 9 / 16)
    return int(np.clip(cx * W - cw / 2, 0, W - cw)), 0, cw, H


def panel_box(face, W, H):
    ch = float(np.clip(face["h"] * H * 3.2, H * 0.42, H))
    cw = ch * 9 / 8
    if cw > W:
        cw, ch = W, W * 8 / 9
    cw, ch = _even(cw), _even(ch)
    x = int(np.clip(face["cx"] * W - cw / 2, 0, W - cw))
    y = int(np.clip(face["cy"] * H - ch * 0.42, 0, H - ch))
    return x, y, cw, ch


def crop_track(cx, W, H):
    x, y, cw, ch = track_box(cx, W, H)
    return f"crop={cw}:{ch}:{x}:{y},scale=1080:1920:flags=lanczos"


def crop_panel(face, W, H):
    x, y, cw, ch = panel_box(face, W, H)
    return f"crop={cw}:{ch}:{x}:{y},scale=1080:960:flags=lanczos"


def _heads_out(seg, frs, W, H, max_n=6):
    """Head rectangles (x0, y0, x1, y1) in 1080x1920 output pixels for one segment: the face box grown
    up for hair and down for the chin. Used to keep the hook title off people's heads."""
    rects = []
    lay = seg["layout"]
    views = []  # (crop x, y, w, h, out scale, out x offset, out y offset)
    if lay == "track":
        x, y, cw, ch = track_box(seg["cx"], W, H)
        views.append((x, y, cw, ch, 1920 / ch, 0, 0))
    elif lay == "split":
        for k, f in enumerate(seg["faces"]):
            x, y, cw, ch = panel_box(f, W, H)
            views.append((x, y, cw, ch, 1080 / cw, 0, k * 960))
    elif lay == "facecam":
        x, y, cw, ch = cam_box(seg["cam"], W, H)
        views.append((x, y, cw, ch, 1080 / cw, 0, 0))
        x, y, cw, ch = game_box(seg["cam"], W, H)
        views.append((x, y, cw, ch, 1080 / cw, 0, CAM_H))
    elif lay == "fit":
        sc = 1080 / W
        views.append((0, 0, W, H, sc, 0, (1920 - H * sc) / 2 - 120))
    else:
        return rects
    step = max(1, len(frs) // max_n)
    for fr in frs[::step]:
        for f in fr.faces:
            fx, fy, fw, fh = f["cx"] * W, f["cy"] * H, f["w"] * W, f["h"] * H
            for x, y, cw, ch, sc, ox, oy in views:
                if not (x <= fx <= x + cw and y <= fy <= y + ch):
                    continue
                x0 = ox + (fx - fw * 0.7 - x) * sc
                x1 = ox + (fx + fw * 0.7 - x) * sc
                y0 = oy + (fy - fh * 1.0 - y) * sc
                y1 = oy + (fy + fh * 0.65 - y) * sc
                rects.append([round(max(0, x0)), round(max(0, y0)), round(min(1080, x1)), round(min(1920, y1))])
    return rects


def segment_filter(seg, W, H, label_in, label_out, k):
    from ffmpeg_utils import blurred_backdrop  # OpenShorts helper (repo root on sys.path)
    lay = seg["layout"]
    if lay == "track":
        return f"[{label_in}]{crop_track(seg['cx'], W, H)},setsar=1[{label_out}]"
    if lay == "split":
        f1, f2 = seg["faces"]
        return (f"[{label_in}]split=2[s{k}a][s{k}b];[s{k}a]{crop_panel(f1, W, H)}[s{k}t];"
                f"[s{k}b]{crop_panel(f2, W, H)}[s{k}m];[s{k}t][s{k}m]vstack,setsar=1[{label_out}]")
    if lay == "facecam":
        x, y, cw, ch = cam_box(seg["cam"], W, H)
        gx, gy, gw, gh = game_box(seg["cam"], W, H)
        return (f"[{label_in}]split=2[c{k}a][c{k}b];[c{k}a]crop={cw}:{ch}:{x}:{y},scale=1080:{CAM_H}:flags=lanczos[c{k}t];"
                f"[c{k}b]crop={gw}:{gh}:{gx}:{gy},scale=1080:{1920 - CAM_H}:flags=lanczos[c{k}m];"
                f"[c{k}t][c{k}m]vstack,setsar=1[{label_out}]")
    if lay == "native":
        return (f"[{label_in}]scale=1080:1920:force_original_aspect_ratio=decrease,"
                f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1[{label_out}]")
    return (f"[{label_in}]split=2[f{k}a][f{k}b];[f{k}a]{blurred_backdrop(1080, 1920, 40)}[f{k}g];"
            f"[f{k}b]scale=1080:-2:flags=lanczos[f{k}f];[f{k}g][f{k}f]overlay=(W-w)/2:(H-h)/2-120,setsar=1[{label_out}]")
