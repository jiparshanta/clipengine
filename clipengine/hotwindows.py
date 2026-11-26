"""Ported from Clipwright (worker/cw/hotwindows.py), unchanged logic.
Find highlight windows in a long VOD without downloading the video.
Chat spikes, YouTube heatmap/chapters, optional public clip offsets, or even sampling.
No accounts or API keys."""
from __future__ import annotations

import os
import re
import statistics

HYPE = {
    "lul", "kekw", "w", "ww", "www", "omegalul", "pog", "poggers", "pogchamp",
    "clip it", "clipit", "clip that", "copium", "sadge", "kappa", "jebaited",
    "pepehands", "pepega", "monkas", "ez", "lets go", "let's go",
}
HYPE_RE = re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(HYPE, key=len, reverse=True)) + r")\b", re.I)

DEFAULTS = {
    "top_k": int(os.environ.get("LONG_STREAM_TOP_K", "12")),
    "min_len": int(os.environ.get("LONG_STREAM_MIN_WINDOW", "180")),
    "max_len": int(os.environ.get("LONG_STREAM_MAX_WINDOW", "480")),
    "fallback_n": int(os.environ.get("LONG_STREAM_FALLBACK_WINDOWS", "8")),
    "fallback_len": int(os.environ.get("LONG_STREAM_FALLBACK_SECONDS", "300")),
    "bucket": 60,
    "roll": 10,
    "min_score": 1.75,
    "pad": 20,
    "gap": 45,
}


def chat_work_dir() -> str:
    """Writable work dir for chat-downloader under DATA_DIR/tmp (volume is writable by uid 10001)."""
    base = os.environ.get("CLIPENGINE_WORK") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "work")
    d = os.path.join(base, "tmp", "chat")
    os.makedirs(d, exist_ok=True)
    os.makedirs(os.path.join(d, ".cache"), exist_ok=True)
    return d


def prepare_chat_env() -> str:
    """Point HOME and XDG_CACHE_HOME at a writable dir so chat-downloader can write cache."""
    d = chat_work_dir()
    os.environ["HOME"] = d
    os.environ["XDG_CACHE_HOME"] = os.path.join(d, ".cache")
    return d



def parse_timestamp(raw: str) -> float:
    s = (raw or "").strip()
    if not s:
        raise ValueError("empty timestamp")
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    raise ValueError(f"cannot parse timestamp: {raw}")


def parse_range(raw: str) -> tuple[float, float]:
    s = (raw or "").strip().replace("–", "-").replace("—", "-")
    if not s or "-" not in s:
        raise ValueError(f"expected start-end, got {raw!r}")
    a, b = s.split("-", 1)
    start, end = parse_timestamp(a), parse_timestamp(b)
    if end <= start:
        raise ValueError(f"range end must be after start: {raw}")
    return start, end


def parse_ranges(raw) -> list[tuple[float, float]]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw]
    else:
        parts = re.split(r"[\n,;]+", str(raw))
    out = []
    for p in parts:
        p = p.strip()
        if p:
            out.append(parse_range(p))
    return out


def fmt_hms(t: float) -> str:
    t = max(0, int(round(t)))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def section_arg(start: float, end: float) -> str:
    """yt-dlp --download-sections value for a time range."""
    return f"*{fmt_hms(start)}-{fmt_hms(end)}"


def _median(xs: list[float]) -> float:
    return float(statistics.median(xs)) if xs else 0.0


def is_hype(text: str) -> bool:
    return bool(HYPE_RE.search(text or ""))


def bucket_chat(messages, duration: float, bucket: int = 60) -> tuple[list[int], list[int]]:
    """messages: iterable of {t: seconds, text: str} or (t, text). Returns per-minute counts and hype counts."""
    n = max(1, int(duration // bucket) + (1 if duration % bucket else 0))
    counts = [0] * n
    hype = [0] * n
    for m in messages:
        if isinstance(m, dict):
            t, text = float(m.get("t", m.get("time_in_seconds", 0)) or 0), m.get("text", m.get("message", "")) or ""
        else:
            t, text = float(m[0]), m[1] if len(m) > 1 else ""
        if t < 0 or t > duration + 1:
            continue
        i = min(n - 1, int(t // bucket))
        counts[i] += 1
        if is_hype(text):
            hype[i] += 1
    return counts, hype


def score_spikes(counts: list[int], hype: list[int] | None = None, roll: int = 10, min_score: float = 1.75, bucket: int = 60):
    """Score each bucket vs a rolling median baseline, with a boost for hype tokens.
    Returns spike windows {start,end,score,reasons,count,hype}."""
    hype = hype or [0] * len(counts)
    spikes = []
    for i, c in enumerate(counts):
        past = counts[max(0, i - roll):i]
        baseline = _median(past)
        ratio = c / max(baseline, 1.0)
        hype_frac = (hype[i] / c) if c else 0.0
        score = ratio + 1.5 * hype_frac
        if c <= 0 or score < min_score:
            continue
        reasons = ["chat spike"]
        if hype[i] > 0 and hype_frac >= 0.15:
            reasons.append("hype")
        spikes.append({
            "start": float(i * bucket), "end": float((i + 1) * bucket),
            "score": round(score, 3), "reasons": reasons, "count": c, "hype": hype[i],
        })
    return spikes


def heatmap_windows(heatmap, duration: float, min_value_ratio: float = 1.3):
    """yt-dlp/YouTube 'most replayed' points: [{start_time, end_time, value}, ...]."""
    if not heatmap:
        return []
    vals = []
    rows = []
    for p in heatmap:
        if not isinstance(p, dict):
            continue
        a, b = float(p.get("start_time", 0) or 0), float(p.get("end_time", 0) or 0)
        v = float(p.get("value", 0) or 0)
        if b <= a:
            b = a + 1
        rows.append((a, b, v))
        vals.append(v)
    if not rows:
        return []
    mean = sum(vals) / len(vals)
    thresh = max(mean * min_value_ratio, mean + 0.15 * (max(vals) - mean))
    out = []
    for a, b, v in rows:
        if v >= thresh and v > 0:
            out.append({"start": a, "end": min(duration, b), "score": round(1.0 + v * 3, 3), "reasons": ["most replayed"]})
    return out


def chapter_windows(chapters, duration: float, length: float = 300):
    if not chapters:
        return []
    out = []
    for ch in chapters:
        start = float(ch.get("start_time", 0) or 0)
        end = float(ch.get("end_time", start + length) or (start + length))
        end = min(duration, max(end, start + 1))
        # long chapters: take a window at the start (usually the hook)
        if end - start > length:
            end = min(duration, start + length)
        title = (ch.get("title") or "chapter").strip()
        out.append({"start": start, "end": end, "score": 1.2, "reasons": [f"chapter: {title[:40]}"]})
    return out


def clip_offset_windows(offsets, duration: float, length: float = 300, score: float = 1.6):
    """Community clip start offsets in seconds, if we could read them with no key."""
    out = []
    for off in offsets or []:
        try:
            mid = float(off)
        except (TypeError, ValueError):
            continue
        start = max(0.0, mid - length / 3)
        end = min(duration, start + length)
        if end - start >= 60:
            out.append({"start": start, "end": end, "score": score, "reasons": ["community clip"]})
    return out


def even_windows(duration: float, n: int = 8, length: float = 300):
    length = min(length, duration) if duration else length
    if duration <= 0:
        return []
    if duration <= length or n <= 1:
        return [{"start": 0.0, "end": min(duration, length), "score": 0.5, "reasons": ["even sample"]}]
    usable = max(0.0, duration - length)
    out = []
    for i in range(n):
        start = usable * i / (n - 1)
        out.append({"start": start, "end": start + length, "score": 0.5, "reasons": ["even sample"]})
    return out


def merge_and_pad(windows, duration: float, min_len: float = 180, max_len: float = 480,
                  top_k: int = 12, pad: float = 20, gap: float = 45):
    """Merge nearby windows, pad to about min_len–max_len, keep the top K by score."""
    if not windows or duration <= 0:
        return []
    items = []
    for w in windows:
        a, b = float(w["start"]), float(w["end"])
        if b <= a:
            continue
        a, b = max(0.0, a), min(duration, b)
        items.append({**w, "start": a, "end": b, "score": float(w.get("score") or 0),
                      "reasons": list(w.get("reasons") or [])})
    items.sort(key=lambda w: w["start"])

    def _merge(seq):
        merged = []
        for w in seq:
            if merged and w["start"] <= merged[-1]["end"] + gap:
                m = merged[-1]
                m["end"] = max(m["end"], w["end"])
                m["start"] = min(m["start"], w["start"])
                m["score"] = max(m["score"], w["score"])
                for r in w["reasons"]:
                    if r not in m["reasons"]:
                        m["reasons"].append(r)
            else:
                merged.append(dict(w, reasons=list(w["reasons"])))
        return merged

    items = _merge(items)
    padded = []
    for w in items:
        a, b = w["start"] - pad, w["end"] + pad
        length = b - a
        if length < min_len:
            extra = min_len - length
            a -= extra / 2
            b += extra / 2
        a, b = max(0.0, a), min(duration, b)
        if b - a < min_len:
            if a == 0:
                b = min(duration, a + min_len)
            else:
                a = max(0.0, b - min_len)
        if b - a > max_len:
            mid = (a + b) / 2
            a, b = max(0.0, mid - max_len / 2), min(duration, mid + max_len / 2)
            if b - a > max_len:
                b = a + max_len
        w = {**w, "start": round(a, 3), "end": round(b, 3), "score": round(w["score"], 3)}
        padded.append(w)
    padded.sort(key=lambda w: w["start"])
    padded = _merge(padded)
    for w in padded:
        if w["end"] - w["start"] > max_len:
            mid = (w["start"] + w["end"]) / 2
            w["start"] = round(max(0.0, mid - max_len / 2), 3)
            w["end"] = round(min(duration, w["start"] + max_len), 3)
    padded.sort(key=lambda w: (-w["score"], w["start"]))
    picked = padded[: max(1, top_k)]
    picked.sort(key=lambda w: w["start"])
    return picked


def _as_ranges(ranges):
    if not ranges:
        return []
    if isinstance(ranges, (list, tuple)) and ranges and isinstance(ranges[0], (tuple, list)):
        return [(float(a), float(b)) for a, b in ranges]
    return parse_ranges(ranges)


def plan_windows(duration: float, *, signals: dict | None = None, ranges=None, cfg: dict | None = None):
    """Build the final window list. `ranges` skips the scan (manual mode).
    signals may include messages, heatmap, chapters, clip_offsets."""
    cfg = {**DEFAULTS, **(cfg or {})}
    duration = float(duration)
    manual = _as_ranges(ranges)
    if manual:
        raw = [{"start": a, "end": b, "score": 2.0, "reasons": ["manual"]} for a, b in manual]
        return {
            "mode": "manual", "signals": ["manual"],
            "windows": merge_and_pad(raw, duration, cfg["min_len"], cfg["max_len"], cfg["top_k"], cfg["pad"], cfg["gap"]),
        }

    sigs = signals or {}
    found = []
    used = []
    msgs = sigs.get("messages")
    if msgs:
        counts, hype = bucket_chat(msgs, duration, cfg["bucket"])
        spikes = score_spikes(counts, hype, roll=cfg["roll"], min_score=cfg["min_score"], bucket=cfg["bucket"])
        if spikes:
            found.extend(spikes)
            used.append("chat")
    hm = heatmap_windows(sigs.get("heatmap"), duration)
    if hm:
        found.extend(hm)
        used.append("heatmap")
    ch = chapter_windows(sigs.get("chapters"), duration, cfg["fallback_len"])
    if ch:
        found.extend(ch)
        used.append("chapters")
    cl = clip_offset_windows(sigs.get("clip_offsets"), duration, cfg["fallback_len"])
    if cl:
        found.extend(cl)
        used.append("clips")

    mode = "auto"
    if not found:
        found = even_windows(duration, cfg["fallback_n"], cfg["fallback_len"])
        used.append("fallback")
        mode = "fallback"
    windows = merge_and_pad(found, duration, cfg["min_len"], cfg["max_len"], cfg["top_k"], cfg["pad"], cfg["gap"])
    return {"mode": mode, "signals": used, "windows": windows}


def fetch_chat_messages(url: str, timeout: int | None = None):
    """Best-effort chat replay via chat-downloader. Returns (messages, error_or_none). No auth."""
    timeout = timeout or int(os.environ.get("LONG_STREAM_CHAT_TIMEOUT", "600"))
    try:
        from chat_downloader import ChatDownloader
    except ImportError:
        return [], "chat-downloader not installed"
    msgs = []
    try:
        prepare_chat_env()
        chat = ChatDownloader().get_chat(url, inactivity_timeout=30, timeout=timeout)
        for m in chat:
            t = m.get("time_in_seconds")
            if t is None:
                continue
            msgs.append({"t": float(t), "text": m.get("message") or ""})
        return msgs, None
    except Exception as e:  # network, auth, missing replay, etc. — skip gracefully
        return [], f"{type(e).__name__}: {e}"[:300]


def fetch_clip_offsets(url: str):
    """Placeholder: Twitch community clip offsets need a platform client id / key, so we skip."""
    return [], "clips skipped (no key, public endpoint not used)"
