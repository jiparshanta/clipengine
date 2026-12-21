"""Trojan Horse pitch pack: clip a founder's latest episode for free, then offer a retainer with the proof attached.

    python -m v2.monetization.trojan_horse --url "<founder_podcast_url>" --target-name "<Name>"
    python -m v2.run pitch --url "<channel, feed or episode URL>" --target-name "<Name>" --sender "Your Name"

1. If the URL is a channel, playlist or RSS feed, its newest episode is used.
2. The normal pipeline runs on it and the 3 highest-scoring clips are rendered (one hook variant each, default
   B_headline), with no watermark and no brand, so the clips are theirs to use.
3. Everything lands in <pitch_dir>/<target_slug>/ (V2_PITCH_DIR, default ./pitch_packs, git-ignored):
     01_<clip>.mp4 .. 03_<clip>.mp4   the clips, with their thumbnails and post kits
     pitch_dm.txt                     a short DM and an email version that cite the exact timestamps, say why
                                      each moment works, and offer a monthly clipping retainer
     pitch_pack.json                  what was used, for your records

Nothing is sent to anyone: this only writes files. Read the DM, put your name in it and send it yourself.
The DM never invents numbers (views, revenue, prices); if you want to quote a price, add it yourself.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError

from .. import log
from ..config import Settings, get
from ..schemas import VARIANT_KINDS, CampaignBrief

TOP_N = 3
DM_MAX_CHARS = 900
EMAIL_MAX_CHARS = 2200
SENDER_PLACEHOLDER = "[Your name]"
PITCH_VERSION = "p1"
# words that make a cold DM read like an ad or promise results it cannot back
SALESY = ("guarantee", "guaranteed", "skyrocket", "explode your", "10x", "viral overnight", "limited time",
          "act now", "don't miss", "best in the industry", "#1 ", "risk-free", "dm me now")


# --------------------------------------------------------------------------- source
def slug(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()   # "Ö" -> "O"
    s = re.sub(r"[^a-z0-9]+", "_", ascii_name.lower()).strip("_")[:50]
    if not s:
        raise ValueError("target name needs at least one letter or digit")
    return s


def is_episode_url(url: str) -> bool:
    from ..pipeline import ingest
    kind = ingest.classify(url)
    p = urlparse(url)
    path = [x for x in (p.path or "").split("/") if x]
    if kind == "youtube":
        return (path[:1] == ["watch"] and "v=" in (p.query or "")) or (path[:1] in (["shorts"], ["live"]) and len(path) > 1) \
            or (p.hostname or "").endswith("youtu.be")
    if kind == "twitch":
        return path[:1] == ["videos"] or "clip" in path
    if kind == "kick":
        return "videos" in path or "video" in path
    if kind == "x":
        return "status" in path or "spaces" in path
    if kind == "url":
        return not looks_like_feed(url)
    return True


def looks_like_feed(url: str) -> bool:
    p = (urlparse(url).path or "").lower()
    return p.endswith((".xml", ".rss", ".atom")) or "/feed" in p or p.endswith("/rss") or "feeds/videos.xml" in url


def latest_episode(url: str, settings: Settings, fetchers=None) -> tuple[str, str]:
    """(episode_url, title) for a channel/playlist/feed URL; an episode URL is returned as is."""
    if is_episode_url(url):
        return url, ""
    from ..pipeline import ingest
    from ..sourcing import alpha_monitor as am
    kind = ingest.classify(url)
    typ = "rss" if (kind == "url" or looks_like_feed(url)) else kind
    src = am.WatchSource(name="pitch", type=typ if typ in ("rss", "youtube", "twitch", "kick") else "rss", url=url)
    items = [i for i in am.fetch_items(src, 5, settings, fetchers or am.Fetchers()) if not i.live
             and not am.is_audio_url(i.url)]
    if not items:
        raise ValueError(f"no finished video episode found at {url}")
    return items[0].url, items[0].title


# --------------------------------------------------------------------------- copy
class PitchCopy(BaseModel):
    dm: str = Field(..., description="short cold DM")
    email_subject: str
    email_body: str


def hms(t: float) -> str:
    t = max(0, int(round(t)))
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def clip_facts(clips: list[dict]) -> list[dict]:
    """What the DM may say about each clip: timestamps, headline, the scorer's reason. No numbers of our own."""
    return [{"n": i + 1, "file": c["file"], "start": hms(c["setup_start"]), "climax": hms(c["climax_start"]),
             "end": hms(c["payoff_end"]), "headline": c["hook_headline"], "why": (c.get("reasoning") or "").strip()[:300]}
            for i, c in enumerate(clips)]


def build_prompt(target: str, title: str, facts: list[dict], sender: str) -> str:
    lines = "\n".join(f"{f['n']}. {f['start']}-{f['end']} (peak at {f['climax']}): \"{f['headline']}\". Why it works: {f['why']}"
                      for f in facts)
    return f"""Write a cold outreach message from a short-form video editor to {target}, who hosts a podcast/show.
The editor already cut {len(facts)} vertical clip(s) from the latest episode{f' ("{title}")' if title else ''} for free and attaches them.

The clips (timestamps are in the episode):
{lines}

Write:
- dm: under {DM_MAX_CHARS} characters. Friendly, plain, peer to peer, not salesy. Open with one specific line about the
  episode. Name every timestamp exactly as given and say in a few words why each moment would hold a viewer
  (a reversal, a strong claim, a clear payoff...). Say the clips are attached and theirs to post either way. End by
  offering to do this every week on a monthly retainer, as a low-pressure question.
- email_subject: under 70 characters, no clickbait.
- email_body: the same pitch as an email, under {EMAIL_MAX_CHARS} characters, one line per clip with its timestamp.
Rules: never invent numbers (views, followers, revenue, growth, prices or results); no guarantees; no links; no
emoji; no hype words. Sign off as "{sender}". Return JSON only."""


def _problems(c: PitchCopy, facts: list[dict]) -> list[str]:
    out = []
    if len(c.dm) > DM_MAX_CHARS:
        out.append(f"dm is {len(c.dm)} characters (max {DM_MAX_CHARS})")
    if len(c.email_body) > EMAIL_MAX_CHARS:
        out.append(f"email_body is {len(c.email_body)} characters (max {EMAIL_MAX_CHARS})")
    for f in facts:
        if f["start"] not in c.dm:
            out.append(f"dm does not cite clip {f['n']}'s timestamp {f['start']}")
        if f["start"] not in c.email_body:
            out.append(f"email does not cite clip {f['n']}'s timestamp {f['start']}")
    low = (c.dm + " " + c.email_body).lower()
    out += [f"salesy wording: {w.strip()!r}" for w in SALESY if w in low]
    if re.search(r"https?://|www\.", low):
        out.append("contains a link")
    return out


def template_copy(target: str, title: str, facts: list[dict], sender: str) -> PitchCopy:
    """Offline / fallback copy. Plain on purpose: it states only the timestamps and the scorer's reasons."""
    first = target.split()[0] if target.split() else target
    ep = f' "{title}"' if title else ""
    bullets = "\n".join(f"- {f['start']}: {f['headline']}" + (f" ({_short(f['why'])})" if f["why"] else "")
                        for f in facts)
    stamps = ", ".join(f["start"] for f in facts)
    n = len(facts)
    what = {1: "a vertical clip", 2: "two vertical clips", 3: "three vertical clips"}.get(n, f"{n} vertical clips")
    it, each = ("It's", "It starts") if n == 1 else ("They're", "Each one starts")
    dm = (f"Hi {first}, I watched your latest episode{ep} and cut {what} from it ({stamps}). "
          f"{each} on the moment and stands on its own. {it} attached and yours to post either way. "
          f"If it's useful, I'd be glad to do this every week on a monthly retainer. Open to it?\n{sender}")
    body = (f"Hi {first},\n\nI watched your latest episode{ep} and cut {what} from it. {it} attached, "
            f"and you're welcome to post {'it' if n == 1 else 'them'} whether or not we work together.\n\n{bullets}\n\n"
            f"{each} on the strongest line and ends on its payoff, so it works for someone who has never heard the "
            f"show. If this is helpful, I'd be glad to clip every episode on a monthly retainer. "
            f"Would that be worth a short call?\n\n{sender}")
    subject = f"{'A clip' if n == 1 else f'{n} clips'} from your latest episode"
    return PitchCopy(dm=dm[:DM_MAX_CHARS], email_subject=subject, email_body=body)


def _short(why: str, n: int = 14) -> str:
    words = re.sub(r"\s+", " ", why).strip().rstrip(".").split()
    return " ".join(words[:n]) + ("..." if len(words) > n else "")


def write_copy(target: str, title: str, facts: list[dict], settings: Settings, sender: str | None,
               client=None) -> tuple[PitchCopy, str, list[str]]:
    from ..pipeline import llm
    sender = (sender or "").strip() or SENDER_PLACEHOLDER
    c = client or llm.make(settings)
    if c is None:
        return template_copy(target, title, facts, sender), "template", []
    try:
        model, raw = c.json(build_prompt(target, title, facts, sender), PitchCopy, models=c.scorer_models(),
                            temperature=0.6, purpose="v2 pitch copy")
        copy = PitchCopy.model_validate(raw)
    except (ValidationError, ValueError, RuntimeError) as e:
        log.warn(f"pitch copy failed ({type(e).__name__}: {str(e)[:200]}); using the template")
        return template_copy(target, title, facts, sender), "template", [f"Gemini copy failed: {type(e).__name__}"]
    probs = _problems(copy, facts)
    if probs:
        log.warn(f"pitch copy has problems ({'; '.join(probs)[:300]}); using the template")
        return template_copy(target, title, facts, sender), "template", [f"Gemini copy rejected: {p}" for p in probs]
    return copy, model, []


def pitch_text(copy: PitchCopy, target: str, src_ref: str, title: str, facts: list[dict]) -> str:
    files = "\n".join(f"  {f['file']}  ({f['start']}-{f['end']})" for f in facts)
    return (f"PITCH PACK for {target}\nEpisode: {title or src_ref}\n{src_ref}\n\nAttach:\n{files}\n\n"
            f"Nothing has been sent. Read both versions, check the clips, then send one yourself.\n\n"
            f"==================== DM ====================\n{copy.dm.strip()}\n\n"
            f"=================== EMAIL ===================\nSubject: {copy.email_subject.strip()}\n\n"
            f"{copy.email_body.strip()}\n")


# --------------------------------------------------------------------------- pack
def pick_clips(clips: list[dict], n: int = TOP_N) -> list[dict]:
    rendered = [c for c in clips if c.get("rendered") and c.get("variants")]
    return sorted(rendered, key=lambda c: -c["tension_score"])[:n]


def build_pack(url: str, target_name: str, settings: Settings, *, sender: str | None = None,
               variant: str = "B_headline", mock: bool | None = None, start=None, end=None,
               transcript_fixture: str | None = None, niche: str = "podcast", on_stage=None, client=None,
               fetchers=None) -> dict:
    """Run the pipeline on the newest episode and write the pitch pack. Returns the pack summary (pitch_pack.json)."""
    if variant not in VARIANT_KINDS:
        raise ValueError(f"variant must be one of {', '.join(VARIANT_KINDS)}")
    if mock is not None:
        settings.mock_gemini = bool(mock)
    stage = on_stage or (lambda s: None)
    target_slug = slug(target_name)
    stage("find episode")
    ep_url, ep_title = latest_episode(url, settings, fetchers)
    from ..pipeline import orchestrate
    brief = CampaignBrief(campaign_id=f"pitch_{target_slug}"[:40], niche=niche, watermark_text=None,
                          talent=[target_name])
    run_id = orchestrate.new_run_id(brief.campaign_id, ep_url)
    res = orchestrate.run(orchestrate.RunOptions(ref=ep_url, brief=brief, run_id=run_id, start=start, end=end,
                                                 transcript_fixture=transcript_fixture, render_top=TOP_N,
                                                 max_render=TOP_N, kinds=(variant,), brand=None),
                          settings, on_stage=stage)
    stage("pitch pack")
    best = pick_clips(res.clips)
    if not best:
        raise RuntimeError("no clip rendered: " + "; ".join(res.errors[:3]) if res.errors else "no clip rendered")
    pack = settings.pitch_dir / target_slug
    pack.mkdir(parents=True, exist_ok=True)
    clips = []
    for i, c in enumerate(best, 1):
        v = next(x for x in c["variants"] if x["kind"] == variant)
        mp4 = Path(v["path"])
        dst = pack / f"{i:02d}_{c['clip_id']}.mp4"
        shutil.copyfile(mp4, dst)
        if v.get("thumb") and Path(v["thumb"]).exists():
            shutil.copyfile(v["thumb"], dst.with_suffix(".jpg"))
        if v.get("post_kit") and Path(v["post_kit"]).exists():
            shutil.copyfile(v["post_kit"], dst.with_name(dst.stem + ".post_kit.json"))
        clips.append({**{k: c[k] for k in ("clip_id", "tension_score", "setup_start", "climax_start", "payoff_end",
                                           "hook_headline", "reasoning", "pinned_comment_bait")},
                      "file": dst.name, "duration": v["duration"]})
    title = ep_title or (res.source.title if res.source else "")
    facts = clip_facts(clips)
    copy, model, copy_problems = write_copy(target_name, title, facts, settings, sender, client)
    (pack / "pitch_dm.txt").write_text(pitch_text(copy, target_name, ep_url, title, facts))
    summary = {"version": PITCH_VERSION, "target": target_name, "slug": target_slug, "source_url": url,
               "episode_url": ep_url, "episode_title": title, "run_id": res.run_id, "run_dir": str(res.run_dir),
               "pack_dir": str(pack), "variant": variant, "clips": clips, "copy_model": model,
               "copy_problems": copy_problems, "errors": res.errors, "sent": False,
               "note": "Nothing was sent. Review the clips and pitch_dm.txt, then send it yourself."}
    (pack / "pitch_pack.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    log.event(f"pitch pack for {target_name}: {len(clips)} clips -> {pack}")
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.monetization.trojan_horse",
                                description="clip a target's latest episode and write a pitch pack (nothing is sent)")
    p.add_argument("--url", required=True, help="episode, channel, playlist or RSS feed URL (or a local file)")
    p.add_argument("--target-name", required=True, help="the host or show you are pitching")
    p.add_argument("--sender", help="your name for the sign-off (default: a [Your name] placeholder)")
    p.add_argument("--variant", default="B_headline", choices=list(VARIANT_KINDS))
    p.add_argument("--start")
    p.add_argument("--end")
    p.add_argument("--niche", default="podcast")
    p.add_argument("--transcript", help="transcript fixture JSON instead of Whisper")
    p.add_argument("--mock", action="store_true", help="mocked Gemini (scores and the template DM)")
    p.add_argument("--queue", action="store_true", help="queue it for the dashboard worker instead of running now")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args(argv)
    log.setup(logging.DEBUG if a.verbose else logging.INFO)
    settings = get()
    if a.queue:
        from ..app.queue import JobQueue
        job = JobQueue(settings).submit(a.url, CampaignBrief(campaign_id=f"pitch_{slug(a.target_name)}"[:40]),
                                        kind="pitch", start=a.start, end=a.end, mock=True if a.mock else None,
                                        transcript_fixture=a.transcript, origin="cli",
                                        options={"target_name": a.target_name, "sender": a.sender, "variant": a.variant})
        print(f"queued pitch job {job['id']}")
        return 0
    s = build_pack(a.url, a.target_name, settings, sender=a.sender, variant=a.variant, start=a.start, end=a.end,
                   transcript_fixture=a.transcript, niche=a.niche, mock=True if a.mock else None)
    print(f"pitch pack: {s['pack_dir']}")
    for c in s["clips"]:
        print(f"  {c['file']}  {hms(c['setup_start'])}-{hms(c['payoff_end'])}  {c['tension_score']:.1f}  {c['hook_headline']}")
    print("Nothing was sent. Read pitch_dm.txt, add your name, and send it yourself.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
