"""Campaign-brief compliance: YAML brief -> checklist -> PASS/FAIL per clip.

Maps to the Content Rewards rejection reasons (terms of Nov 17 2026 and the
campaign pages): wrong length/format, missed brief detail (hook, tag, brand
mention), missing FTC disclosure, banned content, footage outside the allowed
range, edits reused across campaigns, >30 min between posting and submitting.
Statuses: PASS, FAIL (fix before posting), WARN (judgement call), MANUAL (only
you can check: account, geo, analytics proof, platform choice).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from pathlib import Path

import numpy as np
import yaml

from .util import WORK, ffprobe, log, write_json

DEFAULTS = {
    "campaign": {"name": "Untitled campaign", "brand": "", "cpm_usd": None, "min_payout_views": None,
                 "max_payout_usd": None, "clippers": None, "platforms": ["tiktok", "instagram", "youtube"], "notes": ""},
    "clip": {"count": 5, "min_seconds": 15, "max_seconds": 60, "aspect": "9:16", "min_height": 1920, "fps_min": 24,
             "captions_required": True, "hook_overlay": True, "hook_style": "pill", "hook_seconds": None,
             "max_hook_words": 10, "hook_position": "auto", "face_or_action_first_seconds": 1.5, "loudness_lufs": [-18, -8],
             "layout": "auto"},
    "source": {"allowed_ranges": [], "max_clips_per_source": None},
    "post": {"required_mentions": [], "required_hashtags": [], "disclosure_any": ["#ad"],
             "caption_template": "{title}\n\n{mentions} {hashtags}", "max_caption_chars": 2200},
    "content": {"banned_words": [], "banned_topics": [], "profanity": "warn", "require_spoken_any": [],
                "spoken_mention_severity": "warn"},
    "submission": {"window_minutes": 30, "one_campaign_per_post": True},
    "manual_checks": [],
}

PROFANITY = ["fuck", "fucking", "shit", "bitch", "asshole", "cunt", "motherfucker", "dick", "pussy", "nigga", "faggot",
             "retard"]
TOPIC_WORDS = {
    "gambling": ["casino", "gamble", "gambling", "bet365", "stake.com", "roobet", "slots", "sportsbook", "parlay",
                 "betting odds", "poker site", "crypto casino"],
    "politics": ["democrat", "republican", "trump", "biden", "election", "maga", "liberal", "conservative"],
    "drugs": ["cocaine", "weed", "marijuana", "meth", "fentanyl", "molly", "shrooms"],
    "violence": ["kill you", "shoot", "stab", "murder"],
    "competitors": [],
}


def _merge(d, base):
    out = {}
    for k, v in base.items():
        if isinstance(v, dict):
            out[k] = _merge(d.get(k) or {}, v)
        else:
            out[k] = d.get(k, v)
    for k, v in d.items():
        if k not in out:
            out[k] = v
    return out


def load_brief(path: str | None) -> dict:
    raw = yaml.safe_load(Path(path).read_text()) if path else {}
    b = _merge(raw or {}, DEFAULTS)
    b["_path"] = str(path) if path else None
    return b


def parse_ts(s) -> float | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().lower()
    if s in ("end", "", "inf"):
        return None
    if s in ("start", "0"):
        return 0.0
    parts = [float(p) for p in s.split(":")]
    v = 0.0
    for p in parts:
        v = v * 60 + p
    return v


def ranges(brief) -> list[tuple[float, float | None]]:
    out = []
    for r in brief["source"].get("allowed_ranges") or []:
        a, _, b = str(r).partition("-")
        out.append((parse_ts(a) or 0.0, parse_ts(b)))
    return out


def post_caption(brief: dict, title: str) -> str:
    p = brief["post"]
    tags = list(dict.fromkeys(list(p["required_hashtags"]) + ([p["disclosure_any"][0]] if p["disclosure_any"] else [])))
    cap = p["caption_template"].format(title=title.strip(), mentions=" ".join(p["required_mentions"]),
                                       hashtags=" ".join(tags), brand=brief["campaign"].get("brand", ""))
    return re.sub(r"[ \t]+", " ", cap).strip()


def _find_terms(text: str, terms) -> list[str]:
    low = " " + re.sub(r"\s+", " ", text.lower()) + " "
    hits = []
    for t in terms:
        t = str(t).lower().strip()
        if not t:
            continue
        pat = r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])"
        if re.search(pat, low):
            hits.append(t)
    return hits


def loudness(path: str) -> float | None:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", path, "-vn", "-af", "ebur128=framelog=quiet",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", p.stderr)
    return float(m[-1]) if m else None


def dhash_frames(path: str, dur: float, n: int = 4) -> list[int]:
    hs = []
    for k in range(n):
        t = dur * (k + 1) / (n + 1)
        p = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", path,
                            "-frames:v", "1", "-vf", "scale=9:8,format=gray", "-f", "rawvideo", "-"],
                           capture_output=True)
        a = np.frombuffer(p.stdout, np.uint8)
        if a.size != 72:
            continue
        a = a.reshape(8, 9).astype(int)
        bits = (a[:, 1:] > a[:, :-1]).flatten()
        hs.append(int("".join("1" if b else "0" for b in bits), 2))
    return hs


def _hd(a, b):
    return bin(a ^ b).count("1")


LEDGER = WORK / "ledger.json"


def ledger_load() -> list:
    try:
        return json.loads(LEDGER.read_text())
    except Exception:
        return []


def ledger_add(entry: dict):
    led = ledger_load()
    led = [e for e in led if e.get("path") != entry.get("path")]
    led.append(entry)
    write_json(LEDGER, led)


def duplicate_of(hashes: list[int], campaign: str, path: str, source: str | None = None,
                 s0: float | None = None, s1: float | None = None) -> dict | None:
    """Same footage already cut for ANOTHER campaign? Source-range overlap >50% (exact, for clips made
    here) or near-identical frame hashes (for any clip)."""
    for e in ledger_load():
        if e.get("path") == path or e.get("campaign") == campaign:
            continue
        if source and e.get("source") == source and s0 is not None and e.get("s0") is not None:
            inter = min(s1, e["s1"]) - max(s0, e["s0"])
            if inter > 0.5 * min(s1 - s0, e["s1"] - e["s0"]):
                return e
        if not hashes:
            continue
        hb = e.get("dhash") or []
        if len(hb) == len(hashes) and np.mean([_hd(a, b) for a, b in zip(hashes, hb)]) <= 8:
            return e
    return None


def check_clip(brief: dict, clip: dict) -> dict:
    """clip keys: path, title, caption, transcript, source_start, source_end, ass, plan_first, hook (dict|None)."""
    c, cl = brief["clip"], brief
    res = []

    def add(cid, label, status, detail=""):
        res.append({"id": cid, "label": label, "status": status, "detail": detail})

    info = ffprobe(clip["path"])
    dur, w, h = info["duration"], info["width"], info["height"]
    lo, hi = c["min_seconds"], c["max_seconds"]
    add("length", f"Length {lo}-{hi}s", "PASS" if lo - 0.25 <= dur <= hi + 0.25 else "FAIL", f"{dur:.1f}s")
    aw, ah = [float(x) for x in str(c["aspect"]).split(":")]
    ok_ar = abs(w / h - aw / ah) < 0.01
    add("aspect", f"Aspect {c['aspect']}", "PASS" if ok_ar else "FAIL", f"{w}x{h}")
    add("resolution", f"Height >= {c['min_height']}px", "PASS" if h >= c["min_height"] else "FAIL", f"{h}px")
    add("fps", f"Frame rate >= {c['fps_min']}", "PASS" if info["fps"] >= c["fps_min"] else "FAIL", f"{info['fps']:.2f} fps")
    if not info["has_audio"]:
        add("audio", "Audio track present", "FAIL", "no audio stream")
    else:
        L = loudness(clip["path"])
        lo_l, hi_l = c["loudness_lufs"]
        st = "PASS" if (L is not None and lo_l <= L <= hi_l) else "WARN"
        add("loudness", f"Loudness {lo_l}..{hi_l} LUFS", st, f"{L} LUFS" if L is not None else "unmeasured")

    # captions
    if c["captions_required"]:
        n_ev, first_ev = 0, None
        if clip.get("ass") and Path(clip["ass"]).exists():
            for line in Path(clip["ass"]).read_text().splitlines():
                m = re.match(r"Dialogue: \d+,(\d+):(\d+):([\d.]+),", line)
                if m:
                    n_ev += 1
                    t = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                    first_ev = t if first_ev is None else min(first_ev, t)
        if not clip.get("ass"):
            add("captions", "Burned-in captions from the first 2s", "MANUAL",
                "no caption track given (pass --ass) - check by eye")
        elif n_ev == 0:
            add("captions", "Burned-in captions", "FAIL", "no caption events (could not verify burned captions)")
        else:
            st = "PASS" if first_ev is not None and first_ev <= 2.0 else "WARN"
            add("captions", "Burned-in captions from the first 2s", st, f"{n_ev} caption events, first at {first_ev:.2f}s")
    # hook overlay
    if c["hook_overlay"]:
        hk = clip.get("hook")
        words = len((clip.get("title") or "").split())
        if not hk:
            add("hook", "Hook text on screen in first 3s", "FAIL", "no hook overlay")
        else:
            st = "PASS" if words <= c["max_hook_words"] else "WARN"
            add("hook", "Hook text on screen in first 3s", st, f"\"{clip.get('title')}\" ({words} words, 0-{hk.get('seconds')}s)")
    # first seconds attention
    fs = c["face_or_action_first_seconds"]
    if fs:
        pf = clip.get("plan_first") or {}
        face, motion, cut = pf.get("face", 0), pf.get("motion", 0), pf.get("cut", False)
        ok = face >= 0.5 or motion >= 3.0 or cut
        add("first_seconds", f"Face or action in first {fs}s", "PASS" if ok else "WARN",
            f"face in {face*100:.0f}% of frames, motion {motion:.1f}, cut={cut}")
    # content
    text_all = " ".join([clip.get("transcript", ""), clip.get("title", ""), clip.get("caption", "")])
    bw = _find_terms(text_all, brief["content"]["banned_words"])
    add("banned_words", "No banned words (audio, hook, caption)", "FAIL" if bw else "PASS", ", ".join(bw) or "none found")
    topic_hits = {}
    for tpc in brief["content"]["banned_topics"]:
        hits = _find_terms(text_all, TOPIC_WORDS.get(str(tpc).lower(), [str(tpc)]))
        if hits:
            topic_hits[tpc] = hits
    add("banned_topics", "No banned topics: " + (", ".join(brief["content"]["banned_topics"]) or "none listed"),
        "FAIL" if topic_hits else "PASS", json.dumps(topic_hits) if topic_hits else "none found")
    prof_mode = str(brief["content"]["profanity"]).lower()
    if prof_mode != "allow":
        ph = _find_terms(text_all, PROFANITY)
        add("profanity", "Profanity", ("FAIL" if prof_mode in ("fail", "disallow", "ban") else "WARN") if ph else "PASS",
            ", ".join(ph) or "none found")
    from .rank import AD_RE
    ads = AD_RE.findall(clip.get("transcript", ""))
    if ads:
        add("ad_read", "Not someone else's sponsor read", "WARN",
            "sponsor-read phrases: " + ", ".join(sorted(set(a.lower() for a in ads))[:4]))
    sp = brief["content"]["require_spoken_any"]
    if sp:
        hits = _find_terms(clip.get("transcript", "") + " " + clip.get("title", ""), sp)
        sev = "FAIL" if str(brief["content"]["spoken_mention_severity"]).lower() == "fail" else "WARN"
        add("brand_mention", "Brand/topic mentioned in clip: " + " / ".join(sp), "PASS" if hits else sev,
            ", ".join(hits) or "not mentioned in audio or hook")
    # post caption
    cap = clip.get("caption", "")
    miss = [m for m in brief["post"]["required_mentions"] if m.lower() not in cap.lower()]
    add("mentions", "Caption tags: " + (" ".join(brief["post"]["required_mentions"]) or "none required"),
        "FAIL" if miss else "PASS", ("missing " + " ".join(miss)) if miss else "ok")
    missh = [t for t in brief["post"]["required_hashtags"] if t.lower() not in cap.lower()]
    add("hashtags", "Caption hashtags: " + (" ".join(brief["post"]["required_hashtags"]) or "none required"),
        "FAIL" if missh else "PASS", ("missing " + " ".join(missh)) if missh else "ok")
    disc = brief["post"]["disclosure_any"]
    if disc:
        has = [d for d in disc if d.lower() in cap.lower()]
        add("disclosure", "FTC disclosure (" + " or ".join(disc) + ", plus platform paid-partnership toggle)",
            "PASS" if has else "FAIL", ", ".join(has) or "missing")
    if len(cap) > brief["post"]["max_caption_chars"]:
        add("caption_len", "Caption length", "FAIL", f"{len(cap)} chars")
    # source range
    rr = ranges(brief)
    if rr and clip.get("source_start") is not None:
        s0, s1 = clip["source_start"], clip["source_end"]
        inside = any(s0 >= a - 0.5 and (b is None or s1 <= b + 0.5) for a, b in rr)
        add("source_range", "Footage inside allowed range(s): " + ", ".join(brief["source"]["allowed_ranges"]),
            "PASS" if inside else "FAIL", f"clip covers source {s0:.1f}-{s1:.1f}s")
    # uniqueness across campaigns
    hashes = dhash_frames(clip["path"], dur)
    dup = duplicate_of(hashes, brief["campaign"]["name"], clip["path"], clip.get("source_id"),
                       clip.get("source_start"), clip.get("source_end"))
    add("unique_edit", "Edit not reused in another campaign", "FAIL" if dup else "PASS",
        f"same footage as {Path(dup['path']).name} ({dup.get('range','')}) made for '{dup['campaign']}'" if dup else "no match in local ledger")
    clip["_dhash"] = hashes
    # manual / reminders
    plats = brief["campaign"]["platforms"]
    add("platforms", "Post only on: " + ", ".join(plats), "MANUAL",
        "views on other platforms are not paid" + ("; X/Twitter NOT counted" if "x" not in [p.lower() for p in plats] else ""))
    win = brief["submission"]["window_minutes"]
    add("submit_window", f"Submit within {win} min of publishing", "MANUAL",
        f"run `clipengine posted {Path(clip['path']).name} --run <dir>` right after publishing to log the deadline")
    if brief["submission"]["one_campaign_per_post"]:
        add("one_campaign", "Submit this post to one campaign only", "MANUAL", "")
    for m in brief.get("manual_checks") or []:
        add("manual", str(m), "MANUAL", "")
    fails = [r for r in res if r["status"] == "FAIL"]
    warns = [r for r in res if r["status"] == "WARN"]
    return {"status": "FAIL" if fails else "PASS", "fails": len(fails), "warns": len(warns), "checks": res,
            "duration": round(dur, 2)}


def report_md(brief: dict, rows: list[dict]) -> str:
    b = brief["campaign"]
    lines = [f"# Compliance report: {b['name']}", ""]
    meta = []
    if b.get("cpm_usd"):
        meta.append(f"CPM ${b['cpm_usd']}/1k")
    if b.get("min_payout_views"):
        meta.append(f"payout from {b['min_payout_views']:,} views")
    if b.get("max_payout_usd"):
        meta.append(f"cap ${b['max_payout_usd']}/clip")
    if meta:
        lines += ["- " + ", ".join(meta)]
    lines += [f"- Brief: `{brief.get('_path')}`", ""]
    lines += ["| # | Clip | Score | Result | Fails | Warns |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['rank']} | {Path(r['path']).name} | {r.get('score', '')} | {r['compliance']['status']} | "
                     f"{r['compliance']['fails']} | {r['compliance']['warns']} |")
    for r in rows:
        lines += ["", f"## #{r['rank']} {Path(r['path']).name}: {r['compliance']['status']}", f"Hook: {r.get('title','')}", ""]
        for ch in r["compliance"]["checks"]:
            lines.append(f"- **{ch['status']}** {ch['label']}" + (f": {ch['detail']}" if ch["detail"] else ""))
    lines += ["", "Content Rewards: posts older than 30 min can't be submitted, rejected posts can't be resubmitted, and"
              " too many rejected submissions pause your account. Fix every FAIL before posting."]
    return "\n".join(lines) + "\n"


def posted(run_dir: Path, clip_name: str, platform: str | None = None, url: str | None = None) -> dict:
    """Log that a clip was published and print the submit-by deadline (local time)."""
    scores = json.loads((run_dir / "scores.json").read_text())
    win = scores.get("brief", {}).get("submission", {}).get("window_minutes", 30)
    now = dt.datetime.now().astimezone()
    dl = now + dt.timedelta(minutes=win)
    entry = {"clip": clip_name, "platform": platform, "url": url, "posted_at": now.isoformat(timespec="seconds"),
             "submit_by": dl.isoformat(timespec="seconds"), "campaign": scores.get("campaign")}
    log_path = run_dir / "posted.json"
    try:
        rows = json.loads(log_path.read_text())
    except Exception:
        rows = []
    rows.append(entry)
    write_json(log_path, rows)
    return entry
