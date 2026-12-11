"""Optional chat-velocity signal.

Reads a VOD chat log and finds the moments where chat speeds up to more than `CHAT_SPIKE_FACTOR` (default 3x)
its rolling average. `scout_audio` adds `CHAT_BOOST` to every window that contains a spike.

Accepted chat logs (auto-detected):

* a plain list: `[{"t": 123.4, "text": "LOL"}, ...]` (also `time_in_seconds` / `message`, chat-downloader output)
* TwitchDownloaderCLI JSON: `{"comments": [{"content_offset_seconds": 12, "message": {"body": "..."}}]}`
* yt-dlp YouTube `live_chat.json` (one JSON object per line, `replayChatItemAction`)
* JSON lines of any of the dict shapes above

`fetch_chat()` can also pull a public Twitch/YouTube replay with v1's chat-downloader helper (best effort).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from .. import log

Message = tuple[float, str]


# --------------------------------------------------------------------------- parsing
def _from_dict(d: dict) -> Message | None:
    if "replayChatItemAction" in d:  # yt-dlp live_chat.json line
        a = d["replayChatItemAction"]
        try:
            t = float(a.get("videoOffsetTimeMsec", 0)) / 1000.0
        except (TypeError, ValueError):
            return None
        text = ""
        for act in a.get("actions", []):
            r = (act.get("addChatItemAction") or {}).get("item", {}).get("liveChatTextMessageRenderer")
            if r:
                text = "".join(run.get("text", "") for run in r.get("message", {}).get("runs", []))
        return (t, text)
    for tk in ("t", "time_in_seconds", "content_offset_seconds", "offset", "timestamp_s"):
        if tk in d and d[tk] is not None:
            try:
                t = float(d[tk])
            except (TypeError, ValueError):
                return None
            msg = d.get("text", d.get("message", d.get("body", "")))
            if isinstance(msg, dict):
                msg = msg.get("body") or "".join(f.get("text", "") for f in msg.get("fragments") or [])
            return (t, str(msg or ""))
    return None


def parse_chat(obj) -> list[Message]:
    """Normalise any supported chat log (already-decoded JSON) to [(seconds, text)] sorted by time."""
    if isinstance(obj, dict):
        for key in ("comments", "messages", "chat"):
            if isinstance(obj.get(key), list):
                obj = obj[key]
                break
        else:
            obj = [obj]
    out = [m for m in (_from_dict(d) for d in obj if isinstance(d, dict)) if m is not None and m[0] >= 0]
    return sorted(out)


def load_chat(path: str | Path) -> list[Message]:
    p = Path(path)
    raw = p.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return []
    try:
        return parse_chat(json.loads(raw))
    except json.JSONDecodeError:  # JSON lines
        rows = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return parse_chat(rows)


def fetch_chat(url: str, out: Path) -> list[Message]:
    """Best-effort public chat replay (Twitch/YouTube) via v1's chat-downloader helper; cached to `out`."""
    if out.exists():
        return load_chat(out)
    from clipengine.hotwindows import fetch_chat_messages
    msgs, err = fetch_chat_messages(url)
    if err:
        log.warn(f"chat replay unavailable: {err}")
        return []
    out.write_text(json.dumps(msgs))
    return parse_chat(msgs)


# --------------------------------------------------------------------------- spikes
def bucket_counts(messages: Iterable[Message], duration: float, bucket_s: float = 10.0, offset: float = 0.0) -> list[int]:
    """Messages per bucket over [offset, offset + duration)."""
    n = max(1, int(duration // bucket_s) + (1 if duration % bucket_s else 0))
    counts = [0] * n
    for t, _ in messages:
        i = int((t - offset) // bucket_s)
        if 0 <= i < n:
            counts[i] += 1
    return counts


def find_spikes(counts: list[int], factor: float = 3.0, bucket_s: float = 10.0, window_s: float = 300.0,
                min_msgs: int = 5, offset: float = 0.0) -> list[dict]:
    """A bucket is a spike when its count > `factor` x the mean of the preceding `window_s` seconds
    (floored at 1 message/bucket so a silent chat waking up still needs `min_msgs`). Adjacent spike buckets merge.
    The first minute has no baseline and is never a spike."""
    roll = max(1, int(round(window_s / bucket_s)))
    warm = max(1, int(round(60 / bucket_s)))
    hits: list[dict] = []
    for i, c in enumerate(counts):
        if i < warm or c < min_msgs:
            continue
        past = counts[max(0, i - roll):i]
        base = max(1.0, sum(past) / len(past))
        ratio = c / base
        if ratio > factor:
            a, b = offset + i * bucket_s, offset + (i + 1) * bucket_s
            if hits and abs(hits[-1]["end"] - a) < 1e-6:
                hits[-1]["end"] = b
                hits[-1]["peak_ratio"] = max(hits[-1]["peak_ratio"], round(ratio, 2))
                hits[-1]["messages"] += c
            else:
                hits.append({"start": a, "end": b, "peak_ratio": round(ratio, 2), "messages": c})
    return hits


def spikes_from_log(messages: list[Message], duration: float, factor: float = 3.0, offset: float = 0.0,
                    bucket_s: float = 10.0) -> list[dict]:
    return find_spikes(bucket_counts(messages, duration, bucket_s, offset), factor=factor, bucket_s=bucket_s, offset=offset)


def window_boost(start: float, end: float, spikes: list[dict], boost: float = 0.5,
                 react_lag_s: float = 8.0) -> tuple[float, float]:
    """(boost, peak_ratio) for a window. Chat reacts a few seconds after the moment, so a spike counts when it
    overlaps [start, end + react_lag_s]. The boost grows with the strongest spike (x3 -> boost, x6+ -> 2*boost)."""
    peak = 0.0
    for s in spikes:
        if s["end"] > start and s["start"] < end + react_lag_s:
            peak = max(peak, float(s["peak_ratio"]))
    if peak <= 0:
        return 0.0, 0.0
    return round(boost * min(2.0, peak / 3.0), 3), peak
