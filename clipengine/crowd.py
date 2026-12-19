"""Crowd avoidance ("blue ocean" ranking): clip the moments other clippers will not.

Every clipper on a campaign gets the same source, and nearly all of them (and every AI clip tool) reach for the
same moments: the YouTube "most replayed" peaks, the loudest stretches, the chat spikes, the first minutes and
whatever the title promises. When 30 clippers post the same 40 seconds:

* platforms see near-identical fingerprints and hold back reach for the later copies (YouTube's Oct 1 2026
  originality change, TikTok's "unoriginal content is not eligible for For You", Instagram's aggregator rule);
* campaigns compare submissions from the same source and reject look-alikes;
* the brief's budget is spent on whoever posted that moment first.

This module models the herd. For every candidate window it computes:

    herd      what a typical clipper / clip tool would score it (heatmap, loudness, chat, laughter,
              position early in the source, overlap with the title)
    crowd_p   percentile of `herd` among all candidates: 0.9 = 90 % of windows look less obvious
    craft     our own score with the herd signals taken out (hook, standalone start, clean ending, pace...)

and then builds a **portfolio** instead of a top-N list:

    sprint  at most a few crowded but strong moments (only ones that would make the plain top-n on score).
            Worth it only if you post them FAST: the post plan schedules them first and the review page says so.
    deep    strong on craft, low on herd: the moments other clippers will scroll past. These carry the account.

Nothing here calls a model or the network. Off with CLIPENGINE_CROWD=0 (picks stay plain top-N).
Knobs: CLIPENGINE_CROWD_LAMBDA (penalty, default 0.25), CLIPENGINE_DEEP_SLOTS (shortlist slots reserved for deep
cuts, default 4), and `campaign.clippers` in the brief (how many clippers compete; raises the penalty).
"""
from __future__ import annotations

import math
import os
import re

# Signals the herd reacts to, with the weights rank.heuristic gives them (so craft = heuristic - herd part).
HERD_IN_HEURISTIC = {"heatmap": 0.15, "chat": 0.13, "energy": 0.08}
CROWDED = 0.75          # crowd_p at or above this = "everyone will clip this"
STOP = set("""a an the and or but so to of in on at for with from by is are was were be been it its this that these
those i you he she we they me my your his her our their what when where who why how not no yes do does did just
about into over than then there here very really can will would could should have has had get got go going
like know think one two up out all more most some any episode ep podcast full interview part live stream video
""".split())


def enabled() -> bool:
    return os.environ.get("CLIPENGINE_CROWD", "1").strip().lower() not in {"0", "false", "no", "off"}


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def content_words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']+", (s or "").lower()) if len(w) > 2 and w not in STOP}


def title_overlap(title: str, text: str) -> float:
    """Share of the title's content words that the window says (0..1): clippers clip what the title promises."""
    t = content_words(title)
    if not t:
        return 0.0
    return len(t & content_words(text)) / len(t)


def herd_score(features: dict, start_frac: float, overlap: float) -> float:
    """What a typical clipper / AI clip tool would give this window (0..~1)."""
    f = features or {}
    early = 1.0 if start_frac <= 0.12 else max(0.0, 1.0 - (start_frac - 0.12) / 0.25)
    return (0.35 * f.get("heatmap", 0.0) + 0.20 * f.get("energy", 0.0) + 0.20 * f.get("chat", 0.0)
            + 0.10 * max(f.get("laughter", 0.0), f.get("crowd", 0.0)) + 0.10 * early + 0.05 * overlap)


def signal_coverage(features_list: list[dict]) -> float:
    """How well we can see the herd: a heatmap (everyone looks at it) is the strongest tell, chat next.
    A local file with neither still has loudness and position, so the penalty is scaled down, not off."""
    hm = any(f.get("heatmap", 0) > 0 for f in features_list)
    chat = any(f.get("chat", 0) > 0 for f in features_list)
    return 1.0 if hm else (0.75 if chat else 0.45)


def penalty(clippers: int | None = None) -> float:
    """Crowd penalty lambda: default 0.25; with a known clipper count it grows with log(clippers)."""
    lam = _f("CLIPENGINE_CROWD_LAMBDA", 0.25)
    if clippers and clippers > 0:
        lam = min(0.6, 0.12 + 0.12 * math.log10(1 + clippers) * 2)
    return lam


def _pct_rank(vals: list[float]) -> list[float]:
    n = len(vals)
    if n <= 1:
        return [0.5] * n
    order = sorted(range(n), key=lambda i: vals[i])
    out = [0.0] * n
    i = 0
    while i < n:  # ties share the mean rank
        j = i
        while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        r = (i + j) / 2 / (n - 1)
        for k in range(i, j + 1):
            out[order[k]] = r
        i = j + 1
    return out


def annotate(cands: list[dict], title: str, source_duration: float, offsets: dict | None = None) -> dict:
    """Adds herd, crowd_p and craft to every candidate (needs c['features'], c['heuristic'], c['text']).
    `offsets` maps part index -> part offset in the source (long VODs are cut into parts)."""
    offsets = offsets or {}
    dur = max(1.0, float(source_duration or 0))
    herds = []
    for c in cands:
        s0 = offsets.get(c.get("part", 0), 0.0) + c["start"]
        ov = title_overlap(title, c.get("text", ""))
        h = herd_score(c.get("features", {}), s0 / dur, ov)
        c["herd"] = round(h, 4)
        f = c.get("features", {})
        c["craft"] = round(c.get("heuristic", 0.0) - sum(w * f.get(k, 0.0) for k, w in HERD_IN_HEURISTIC.items()), 4)
        herds.append(h)
    for c, p in zip(cands, _pct_rank(herds)):
        c["crowd_p"] = round(p, 3)
    cov = signal_coverage([c.get("features", {}) for c in cands])
    return {"coverage": cov, "n": len(cands)}


def deep_pool(cands: list[dict], k: int) -> list[dict]:
    """Best k windows by craft x (1 - crowd_p): candidates the plain heuristic shortlist would miss."""
    return sorted(cands, key=lambda c: -(c.get("craft", 0.0) * (1.0 - 0.8 * c.get("crowd_p", 0.0))))[: max(0, k)]


def adjust(ranked: list[dict], lam: float, coverage: float) -> None:
    """Blue-ocean score: score - lam * coverage * crowd_p, kept beside the original score."""
    for c in ranked:
        cp = c.get("crowd_p", 0.0)
        c["blue_score"] = round(c.get("score", 0.0) - lam * coverage * cp, 4)


def lane(c: dict) -> str:
    return "sprint" if c.get("crowd_p", 0.0) >= CROWDED else "deep"


def portfolio(ranked: list[dict], n: int, clippers: int | None = None, sprint_max: int | None = None) -> list[dict]:
    """Reorders `ranked` so the first n are the picks: at most `sprint_max` crowded moments that are strong (their
    score would make the plain top n), the rest deep cuts, all ordered by blue_score; then everything else as
    backfill (for windows the frozen-screen check drops). A weak crowded moment never takes a pick slot ahead of
    a deep cut, and never ranks above a much stronger clip.

    sprint_max default: n//2 with few clippers (<10), 1 with many (>=50), else ~30 % of n."""
    if not ranked:
        return []
    if sprint_max is None:
        if clippers is not None and clippers >= 50:
            sprint_max = 1
        elif clippers is not None and clippers < 10:
            sprint_max = max(1, n // 2)
        else:
            sprint_max = max(1, round(n * 0.3))
    key = lambda c: -c.get("blue_score", c.get("score", 0.0))  # noqa: E731
    sprint = sorted([c for c in ranked if lane(c) == "sprint"], key=lambda c: -c.get("score", 0.0))
    deep = sorted([c for c in ranked if lane(c) != "sprint"], key=key)
    scores = sorted((c.get("score", 0.0) for c in ranked), reverse=True)
    bar = scores[min(n, len(scores)) - 1] if n > 0 else float("inf")
    strong = [c for c in sprint if c.get("score", 0.0) >= bar]
    first = (strong[:sprint_max] + deep)[:n]
    if len(first) < n:  # not enough deep cuts: backfill with the next crowded ones
        got = {id(c) for c in first}
        first += [c for c in sprint if id(c) not in got][: n - len(first)]
    picked = {id(c) for c in first}
    rest = [c for c in sorted(ranked, key=key) if id(c) not in picked]
    out = sorted(first, key=key) + rest
    for c in out:
        c["lane"] = lane(c)
    return out


def describe(c: dict) -> str:
    if c.get("lane") == "sprint":
        return "SPRINT: a moment most clippers will cut. Post it first and fast, or skip it."
    return "DEEP CUT: strong on its own words, easy for other clippers to miss."
