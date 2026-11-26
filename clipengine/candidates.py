"""Candidate clip windows snapped to sentence boundaries.

Every candidate starts at a sentence start and ends at a sentence end, so clips
never begin or end mid-word. Lengths are drawn from the brief's min/max.
"""
from __future__ import annotations

import re

END_RE = re.compile(r"[.!?…]['\")\]]*$")


def sentences(words: list[dict], max_gap: float = 1.6) -> list[dict]:
    """Group words into sentences on terminal punctuation or long pauses."""
    out, cur = [], []
    for i, w in enumerate(words):
        if cur and (w["start"] - cur[-1]["end"]) > max_gap:
            out.append(cur)
            cur = []
        cur.append(w)
        if END_RE.search(w["word"]) and len(cur) >= 3:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return [{"start": s[0]["start"], "end": s[-1]["end"], "i0": None, "words": s,
             "text": "".join(x.get("raw") or (" " + x["word"]) for x in s).strip()} for s in out]


def windows(sents: list[dict], min_len: float, max_len: float, targets=None, lead: float = 0.12,
            tail: float = 0.35, part_duration: float | None = None) -> list[dict]:
    """All sentence-aligned windows whose length is near one of the targets."""
    if targets is None:
        span = max_len - min_len
        targets = sorted({round(min_len + f * span) for f in (0.15, 0.45, 0.75, 1.0)})
    out = []
    n = len(sents)
    for i in range(n):
        start = max(0.0, sents[i]["start"] - lead)
        j = i
        used = set()
        while j < n:
            end = sents[j]["end"] + tail
            if part_duration:
                end = min(end, part_duration)
            L = end - start
            if L > max_len:
                break
            if L >= min_len:
                # keep the first window that reaches each target length
                for t in targets:
                    if t not in used and L >= t * 0.9:
                        used.add(t)
                        out.append({"start": round(start, 3), "end": round(end, 3), "s0": i, "s1": j})
                        break
            j += 1
    return out


def text_of(sents: list[dict], c: dict) -> str:
    return " ".join(s["text"] for s in sents[c["s0"]:c["s1"] + 1])


def iou(a: dict, b: dict) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    union = max(a["end"], b["end"]) - min(a["start"], b["start"])
    return inter / union if union > 0 else 0.0


def overlap_frac(a: dict, b: dict) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    return inter / max(1e-6, min(a["end"] - a["start"], b["end"] - b["start"]))


def nms(cands: list[dict], key: str, max_overlap: float = 0.3, limit: int | None = None) -> list[dict]:
    picked = []
    for c in sorted(cands, key=lambda c: -c[key]):
        if all(c.get("part", 0) != p.get("part", 0) or overlap_frac(c, p) <= max_overlap for p in picked):
            picked.append(c)
            if limit and len(picked) >= limit:
                break
    return picked
