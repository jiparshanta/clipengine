"""`python -m v2.run`: one CLI for single runs, batches, live mode, the dashboard, metrics and the feedback report.

    python -m v2.run --url URL --niche tech_ai --campaign whop_01
    python -m v2.run --url URL --start 2:10:00 --end 2:40:00 --brief briefs/x.json
    python -m v2.run --file ep12.mp4 --mock
    python -m v2.run --folder ~/Drive/Clips          # every video in a (synced) folder
    python -m v2.run --batch queue.txt               # one URL or path per line, optional flags after it
    python -m v2.run --live --url https://www.twitch.tv/<channel>
    python -m v2.run --url URL --brand ai_cyber_alpha --translate-to en --source-lang de
    python -m v2.run monitor --watchlist sources.yaml --once     # Hidden Alpha Radar
    python -m v2.run franken --request storyboard.json           # multi-source narrative clip
    python -m v2.run pitch --url URL --target-name "Name"        # pitch pack (files only)
    python -m v2.run dashboard | report | post | metrics | jobs | brands
"""
from __future__ import annotations

import argparse
import logging
import json
import shlex
import sys
from pathlib import Path

from .. import log
from ..config import Settings, get
from ..schemas import CampaignBrief

SUBCOMMANDS = ("dashboard", "report", "post", "metrics", "jobs", "monitor", "franken", "pitch", "brands")


def load_brief(args) -> CampaignBrief:
    path = args.brief
    campaign = args.campaign
    if campaign and Path(campaign).suffix.lower() in (".json", ".yaml", ".yml") and Path(campaign).exists():
        path, campaign = campaign, None
    return CampaignBrief.load(path, campaign_id=campaign, niche=args.niche, watermark_text=args.watermark)


def run_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m v2.run", description="ClipEngine v2: quant clipping pipeline",
                                epilog=f"other commands: {', '.join(SUBCOMMANDS)} (run `python -m v2.run <cmd> -h`)")
    src = p.add_argument_group("source (one of)")
    src.add_argument("--url", action="append", default=[], help="YouTube, Twitch, Kick, X or any yt-dlp URL; repeatable")
    src.add_argument("--file", action="append", default=[], help="local video file; repeatable")
    src.add_argument("--folder", help="every video in a folder (a synced Google Drive folder works)")
    src.add_argument("--batch", help="text file: one URL or path per line, optional --start/--end/--chat after it")
    p.add_argument("--live", action="store_true", help="record a live channel in 15-minute chunks and score each")
    p.add_argument("--start", help="start of the range to scan (seconds or H:MM:SS)")
    p.add_argument("--end", help="end of the range to scan")
    p.add_argument("--niche", help="niche label, e.g. tech_ai, gaming, finance")
    p.add_argument("--campaign", help="campaign id, or a path to campaign_brief.json")
    p.add_argument("--brief", help="campaign_brief.json (or a v1 brief YAML)")
    p.add_argument("--watermark", help="watermark text, overrides the brief")
    p.add_argument("--brand", help="brand profile from v2/monetization/brand_profiles.yaml (`python -m v2.run brands`)")
    p.add_argument("--translate-to", help="language code for translated subtitles and copy, e.g. en, es, hi")
    p.add_argument("--source-lang", help="spoken language of the source (default: Whisper detects it)")
    p.add_argument("--chat", help="chat log file (JSON/JSONL), or 'auto' to fetch the Twitch/YouTube replay")
    p.add_argument("--mock", action="store_true", help="mocked Gemini scorer (no API calls)")
    p.add_argument("--transcript", help="transcript fixture JSON instead of Whisper")
    p.add_argument("--max-render", type=int, help="render at most N clips (best first)")
    p.add_argument("--no-render", action="store_true", help="scout and score only")
    p.add_argument("--no-resume", action="store_true", help="redo every stage even if its output exists")
    p.add_argument("--quality", default="best", help="live: stream quality for streamlink")
    p.add_argument("--max-hours", type=float, help="live: stop recording after N hours")
    p.add_argument("--json", action="store_true", help="print the run manifest as JSON")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def _print_result(res, as_json: bool) -> None:
    if as_json:
        print(json.dumps(res.manifest(), indent=2, default=str))
        return
    kept = [c for c in res.clips]
    print(f"\nrun {res.run_id}: {len(res.candidates)} windows scouted, {len(kept)} kept, "
          f"{sum(1 for c in kept if c['rendered'])} rendered in {res.seconds:.0f} s -> {res.run_dir}")
    for c in kept:
        mark = "rendered" if c["rendered"] else "kept"
        print(f"  {c['tension_score']:4.1f}  {c['clip_id']:<28} {mark:<8}  \"{c['hook_headline']}\"")
        for v in c["variants"]:
            comp = (v.get("compliance") or {}).get("status", "")
            print(f"        {v['kind']:<15} {v['duration']:5.1f}s  {comp:<7} {Path(v['path']).name}")
    for e in res.errors:
        print(f"  ! {e}")


def _batch_lines(path: str) -> list[dict]:
    """Each line: `<url or path> [--start X] [--end Y] [--chat F]`; blank lines and #comments ignored."""
    lp = argparse.ArgumentParser(add_help=False)
    lp.add_argument("ref")
    lp.add_argument("--start")
    lp.add_argument("--end")
    lp.add_argument("--chat")
    out = []
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(vars(lp.parse_args(shlex.split(line))))
        except SystemExit:
            raise SystemExit(f"{path}:{n}: cannot parse line: {line}")
    return out


def cmd_run(argv: list[str]) -> int:
    args = run_parser().parse_args(argv)
    log.setup(logging.DEBUG if args.verbose else logging.INFO)
    settings = get()
    brief = load_brief(args)
    mock = True if args.mock else None
    refs = list(args.url) + list(args.file)
    if args.live:
        if len(args.url) != 1:
            raise SystemExit("--live needs exactly one --url (the channel)")
        from ..pipeline import live
        done = live.run_live(args.url[0], brief, settings, quality=args.quality, max_hours=args.max_hours)
        print(json.dumps(done, indent=2, default=str))
        return 0
    if args.batch or args.folder or len(refs) > 1:
        from ..pipeline.ingest import list_folder
        from .queue import JobQueue
        q = JobQueue(settings)
        items = [{"ref": r, "start": args.start, "end": args.end, "chat": args.chat} for r in refs]
        if args.folder:
            items += [{"ref": str(p), "start": None, "end": None, "chat": args.chat} for p in list_folder(args.folder)]
        if args.batch:
            items += _batch_lines(args.batch)
        if not items:
            raise SystemExit("nothing to run")
        opts = {"brand": args.brand, "translate_to": args.translate_to, "source_lang": args.source_lang}
        for it in items:
            q.submit(it["ref"], brief, start=it.get("start"), end=it.get("end"), chat=it.get("chat"), mock=mock,
                     transcript_fixture=args.transcript, max_render=args.max_render, options=opts, origin="cli")
        print(f"queued {len(items)} jobs in {q.dir}; running them one by one")
        jobs = q.drain()
        failed = 0
        for j in jobs:
            s = j.get("summary") or {}
            failed += j["status"] != "done"
            print(f"  {j['status']:<7} {j['ref'][:60]:<60} kept {s.get('kept', 0)} rendered {s.get('rendered', 0)}"
                  + (f"  {j['error']}" if j.get("error") else ""))
        return 1 if failed else 0
    if not refs:
        run_parser().print_help()
        return 2
    from ..pipeline import orchestrate
    res = orchestrate.run(orchestrate.RunOptions(
        ref=refs[0], brief=brief, start=args.start, end=args.end, chat=args.chat, mock=mock,
        transcript_fixture=args.transcript, render=not args.no_render, max_render=args.max_render,
        resume=not args.no_resume, brand=args.brand, translate_to=args.translate_to,
        source_lang=args.source_lang), settings)
    _print_result(res, args.json)
    return 1 if res.errors and not res.clips else 0


def cmd_dashboard(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.run dashboard")
    p.add_argument("--port", type=int)
    p.add_argument("--no-worker", action="store_true", help="do not run queued jobs from this process")
    a = p.parse_args(argv)
    log.setup()
    from . import dashboard
    settings = get()
    dashboard.serve(settings, port=a.port or settings.dashboard_port, worker=not a.no_worker)
    return 0


def cmd_report(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.run report")
    p.add_argument("--campaign")
    p.add_argument("--out", help="default: <output>/retention_report.md (what the scorer reads)")
    p.add_argument("--min-posts", type=int, default=3)
    a = p.parse_args(argv)
    from . import feedback
    s = get()
    out = feedback.export(s.analytics_db, a.out or s.output_dir / "retention_report.md", a.campaign, a.min_posts)
    print(f"wrote {out}")
    return 0


def cmd_post(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.run post", description="record that a variant was posted")
    p.add_argument("variant_id", help="<run_id>/<clip_id>/<A_result_first|B_headline|C_cold_open>")
    p.add_argument("--platform", required=True)
    p.add_argument("--url", default="")
    a = p.parse_args(argv)
    from . import analytics
    print(analytics.add_post(get().analytics_db, a.variant_id, a.platform, a.url))
    return 0


def cmd_metrics(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m v2.run metrics", description="log retention metrics for a post")
    p.add_argument("post_id", type=int)
    p.add_argument("--views", type=int)
    p.add_argument("--hold", type=float, help="3-second hold, percent")
    p.add_argument("--viewed", type=float, help="average percent viewed")
    p.add_argument("--likes", type=int)
    p.add_argument("--shares", type=int)
    p.add_argument("--payout", type=float, help="payout in USD")
    a = p.parse_args(argv)
    from . import analytics
    print(analytics.add_metric(get().analytics_db, a.post_id, views=a.views, hold_3s_pct=a.hold,
                               avg_pct_viewed=a.viewed, likes=a.likes, shares=a.shares, payout_usd=a.payout))
    return 0


def cmd_jobs(argv: list[str]) -> int:
    from .queue import JobQueue
    for j in JobQueue(get()).list(30):
        print(f"{j['id']}  {j['status']:<9} {j.get('stage', ''):<18} {j['ref'][:70]}")
    return 0


def cmd_monitor(argv: list[str]) -> int:
    from ..sourcing import alpha_monitor
    return alpha_monitor.main(argv)


def cmd_franken(argv: list[str]) -> int:
    from ..pipeline import franken_clip
    return franken_clip.main(argv)


def cmd_pitch(argv: list[str]) -> int:
    from ..monetization import trojan_horse
    return trojan_horse.main(argv)


def cmd_brands(argv: list[str]) -> int:
    from ..monetization import brands
    for name, prof in brands.load_profiles().items():
        from ..pipeline.inject_context import fonts_dir
        missing = prof.missing_fonts(fonts_dir())
        print(f"{name:<22} {prof.font:<14} {prof.accent}  watermark {prof.watermark_position:<13} "
              f"captions {prof.caption_preset}" + (f"  (missing fonts: {', '.join(missing)})" if missing else ""))
        if prof.description:
            print(f"{'':<22} {prof.description}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in SUBCOMMANDS:
        return globals()[f"cmd_{argv[0]}"](argv[1:])
    if argv and argv[0] == "run":
        argv = argv[1:]
    return cmd_run(argv)
