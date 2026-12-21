"""clipengine: long video / VOD -> ranked, captioned, campaign-compliant 9:16 clips.

  clipengine run <youtube-url | file> --brief briefs/x.yaml [-n 6] [--no-llm]
  clipengine lint <clip.mp4> --brief briefs/x.yaml [--caption "..."]
  clipengine review <run-dir>
  clipengine serve <run-dir>            # local page: pick one of 3 hooks per clip, re-renders in place
  clipengine rerender <run-dir> --picks picks.json | --rank 2 --title "..."
  clipengine posted <clip_NN.mp4> --run <run-dir> [--platform tiktok] [--url ...]
  clipengine ledger list|post|stat|import ...   clipengine pull   clipengine bandit [show|suggest]
  clipengine scout [rank|import --csv f|fetch] [--platform youtube]   clipengine learn-demo
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

from .util import OUT, REPO, Timer, fmt_t, log, write_json


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "run"


STOP = set("a an the how to of in on for and or with my your his her our is are was why what when who this that "
           "from at by vs it i you we they episode ep podcast full interview part live stream".split())


def _vocab(title: str, *names: str) -> str:
    """Proper names for whisper's hotwords: brand, channel, @handles and capitalised words of the title."""
    out = [n for n in names if n]
    for t in re.findall(r"@?[A-Za-z][\w'.-]+", title or ""):
        t = t.lstrip("@")
        if t.lower() in STOP or not (t[0].isupper() or "@" in title and t.lower() in title.lower().split("@")[-1]):
            continue
        out.append(t)
    return ", ".join(dict.fromkeys(out))[:200]


def _names(title: str, *extra: str) -> list[str]:
    """People/brand names for hooks: runs of Capitalised words ("Amjad Masad"), CamelCase handles
    ("IShowSpeed"), @handles."""
    out = [e for e in extra if e]
    t = re.sub(r"[|:()\[\]!?,]", " | ", title or "")
    for run in re.findall(r"(?:\b[A-Z][a-z]+(?:\s+|$)){2,3}", t):
        run = run.strip()
        if not any(w.lower() in STOP for w in run.split()):
            out.append(run)
    out += [h.lstrip("@") for h in re.findall(r"@\w+", title or "")]
    out += re.findall(r"\b[A-Z]?[a-z]*[A-Z][a-z]+[A-Z]\w*\b", title or "")
    seen, res = set(), []
    for x in out:  # case-insensitive dedupe: the brief's spelling ("Replit") beats the handle ("replit")
        if len(x) > 2 and x.lower() not in seen:
            seen.add(x.lower()); res.append(x)
    return res


def brief_mismatch(brief: dict, title: str, transcript: str) -> str | None:
    """Warn when a campaign brief's brand / talent never shows up in the source title or what is said
    (e.g. a Replit brief on a GTA stream would put @replit tags on unrelated clips)."""
    camp = brief.get("campaign", {})
    names = [n for n in [camp.get("brand")] + list(camp.get("talent") or []) if n]
    if not names:
        return None
    hay = f"{title} {transcript}".lower()
    if any(n.lower() in hay for n in names):
        return None
    tags = " ".join((brief.get("post", {}).get("required_mentions") or []) + (brief.get("post", {}).get("required_hashtags") or []))
    return (f"Brief '{camp.get('name')}' is about {', '.join(names)}, but the video never mentions them. "
            f"Its tags ({tags or 'none'}) would be wrong here: pick 'Generic streamer / gaming' or the right campaign.")


def _prepare():
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))  # OpenShorts modules: subtitles, hooks, ffmpeg_utils


def cmd_run(a) -> int:
    _prepare()
    from . import candidates as C, compliance as K, rank as R, reframe as F, render as V, review as W
    from .ingest import ingest
    from .signals import build as build_signals
    from .transcribe import flat_words, load_audio, transcribe

    T = Timer()
    llm_warning = None
    if not a.no_llm:
        a.llm, w1 = R.resolve_model(a.llm, R.RANK_PREFS)
        a.hook_llm, w2 = R.resolve_model(a.hook_llm, R.HOOK_PREFS)
        llm_warning = w1 or w2
        if llm_warning:
            log("WARNING: " + llm_warning)
            a.no_llm = a.llm is None
        else:
            log(f"local AI: ranking {a.llm}, hooks {a.hook_llm}")
    brief = K.load_brief(a.brief)
    cl = brief["clip"]
    cl["hook_overlay"] = bool(a.hook_overlay)  # on-screen hook title is opt-in; hooks still pick titles/captions
    n = a.n or cl["count"]
    with T.stage("ingest"):
        src = ingest(a.source, use_chat=not a.no_chat, allowed=K.ranges(brief))
    log(f"source: {src.title} ({fmt_t(src.duration)}, {src.width}x{src.height}, {len(src.parts)} part(s), "
        f"heatmap={len(src.heatmap)} chat={len(src.chat)})")
    wd = Path(src.workdir)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = Path(a.out).resolve() if a.out else OUT / f"{_slug(src.title)}-{ts}"
    (run_dir / "clips").mkdir(parents=True, exist_ok=True)

    src_id = src.webpage_url or src.ref
    from . import yt_captions as YT
    yt_words, yt_meta = None, {}
    if YT.enabled():
        info = {}
        info_path = wd / "info.json"
        if info_path.exists():
            try:
                info = json.loads(info_path.read_text())
            except Exception:
                info = {}
        if info:
            yt_words, yt_meta = YT.load(info, wd / "youtube-captions.json")
            if yt_words:
                log(f"youtube captions: {yt_meta.get('kind') or 'track'} "
                    f"({yt_meta.get('language') or '?'}, {len(yt_words)} words)")
    words_by, sents_by, sig_by, cands = {}, {}, {}, []
    tpath_by = {}  # part -> the transcript file actually used (YouTube json3 or whisper), for re-renders
    allowed = K.ranges(brief)
    for pi, part in enumerate(src.parts):
        with T.stage("audio"):
            audio = load_audio(part.path)
        with T.stage("transcribe"):
            tr = None
            if yt_words:
                tr = YT.part_transcript(yt_words, part.offset, part.duration, yt_meta)
                if tr:
                    tpath_by[pi] = wd / f"transcript-{pi}-youtube-json3.json"
                    write_json(tpath_by[pi], tr)
                    log(f"  part {pi}: youtube captions ({len(tr['segments'])} cues), skipped whisper")
            if tr is None:
                vocab = _vocab(src.title, brief["campaign"].get("brand", ""), src.uploader)
                tpath_by[pi] = wd / f"transcript-{pi}-{a.whisper}.json"
                tr = transcribe(part.path, tpath_by[pi], a.whisper, language="en", audio=audio, vocab=vocab)
        words = flat_words(tr)
        with T.stage("signals+candidates"):
            sig = build_signals(audio, words, part.duration, part.offset, src.heatmap, src.chat)
            sents = C.sentences(words)
            ws = C.windows(sents, cl["min_seconds"], cl["max_seconds"], part_duration=part.duration)
            for c in ws:
                c["part"] = pi
                s0, s1 = part.offset + c["start"], part.offset + c["end"]
                if allowed and not any(s0 >= x - 0.5 and (y is None or s1 <= y + 0.5) for x, y in allowed):
                    continue
                cands.append(c)
        words_by[pi], sents_by[pi], sig_by[pi] = words, sents, sig
        del audio
    log(f"{len(cands)} sentence-aligned candidates")
    brief_warning = brief_mismatch(brief, src.title, " ".join(w["word"] for ws in words_by.values() for w in ws))
    if brief_warning:
        log("WARNING: " + brief_warning)
    if not cands:
        log("no candidates (check the brief's length and allowed_ranges)")
        return 2
    hm_max = max((float(s["heatmap"].max()) for s in sig_by.values() if len(s["heatmap"])), default=0.0)
    with T.stage("rank"):
        ranked, meta = R.score_all(cands, sents_by, sig_by, words_by, src.title, shortlist=max(a.shortlist, n),
                                   use_llm=not a.no_llm, model=a.llm, hm_max=hm_max, rounds=a.rounds,
                                   crowd_ctx={"duration": src.duration,
                                              "offsets": {i: p.offset for i, p in enumerate(src.parts)},
                                              "clippers": brief["campaign"].get("clippers")})
    from . import crowd as CR
    from . import frozen as FZ
    from . import mix as MX
    import zlib
    mixp = MX.for_run(n, brief["campaign"]["name"], a.account, off=a.no_mix, seed=zlib.crc32(f"{src_id}#mix".encode()))
    log("smarter mix: " + (mixp["why"] if mixp.get("active") else "off, " + mixp["reason"]))
    if "crowd" in meta:
        ranked = CR.portfolio(ranked, n, clippers=brief["campaign"].get("clippers"), sprint_max=mixp.get("sprint_max"))
        log(f"crowd avoidance: lambda {meta['crowd']['lambda']}, signal coverage {meta['crowd']['coverage']}, "
            f"{meta['crowd']['deep_slots_added']} deep-cut slot(s) added to the shortlist")
    from . import vision as VI
    if not a.no_llm and not a.no_vision and VI.mode() != "off":
        with T.stage("vision"):
            vmeta = VI.rerank(ranked, {i: p.path for i, p in enumerate(src.parts)}, k=n + 3, resort="crowd" not in meta)
        meta["vision"] = vmeta
        if vmeta.get("used"):
            log(f"vision check ({vmeta['provider']}) on {vmeta['clips']} pick(s)")
            if "crowd" in meta:
                ranked = CR.portfolio(ranked, n, clippers=brief["campaign"].get("clippers"),
                                      sprint_max=mixp.get("sprint_max"))
    picks = []
    if FZ.enabled():
        for c in ranked:
            part = src.parts[c["part"]]
            if FZ.is_frozen(part.path, c["start"], c["end"]):
                log(f"skip frozen window {fmt_t(part.offset + c['start'])}-{fmt_t(part.offset + c['end'])}")
                continue
            picks.append(c)
            if len(picks) >= n:
                break
        if not picks and ranked:
            log("all top-ranked windows looked like a frozen screen; keeping the first anyway")
            picks = ranked[:n]
    else:
        picks = ranked[:n]
    with T.stage("hooks"):
        names = _names(src.title, *(brief["campaign"].get("talent") or []))
        R.write_hooks(picks, sents_by, src.title, not a.no_llm, a.hook_llm or a.llm, cl.get("max_hook_words", 9), names)
    rows = []
    from . import ledger as LG, variants as VR
    con = LG.connect() if not a.no_ledger else None
    jobs = []  # (rank, pick, name, spec)
    for i, c in enumerate(picks, 1):
        if a.variants:
            from . import bandit as BD
            import zlib
            for spec in BD.suggest(con, rows=None if con else [], seed=zlib.crc32(f"{src_id}#{i}".encode())):
                jobs.append((i, c, f"clip_{i:02d}_{spec['variant_id']}", spec))
        else:
            jobs.append((i, c, f"clip_{i:02d}", None))
    for i, c, name, spec in jobs:
        part = src.parts[c["part"]]
        outp = run_dir / "clips" / f"{name}.mp4"
        moment_id = f"{src_id}@{part.offset + c['start']:.1f}"
        c = dict(c)
        from . import hook_formats as HF
        feats = {"hook_style": VR.hook_style(c["title"]), "hook_format": HF.format_id(c["title"]) or c.get("opening_format") or HF.NONE,
                 "start_mode": "picked", "length_mode": "full",
                 "caption_style": "default", "context_card": "none", "variant_id": "A"}
        mixed = None
        if spec is None and mixp.get("active") and i <= len(mixp["lengths"]):
            want = mixp["lengths"][i - 1]
            st, en, used = MX.apply_length(c, sents_by[c["part"]], want, cl["min_seconds"])
            if (st, en) != (c["start"], c["end"]):
                log(f"  mix: trimmed to {en - st:.0f}s for a {want} slot")
            c.update(start=st, end=en)
            mixed = {"slot": want, "used": used}
        cap_over = VR.caption_overrides(a.caption_preset) if a.caption_preset else None
        if a.caption_preset:
            feats["caption_style"] = a.caption_preset
        if spec:
            st, en, sm, lm = VR.window(c, sents_by[c["part"]], spec, cl["min_seconds"])
            title, hs = VR.pick_hook(c.get("hook_options"), c["title"], spec["hook_style"],
                                     spec.get("hook_format"))
            c.update(start=st, end=en, title=title)
            feats = {"hook_style": hs, "hook_format": HF.format_id(title) or HF.NONE,
                     "start_mode": sm, "length_mode": lm, "caption_style": spec["caption_style"],
                     "context_card": spec["context_card"], "variant_id": spec["variant_id"]}
            cap_over = VR.caption_overrides(spec["caption_style"])
        log(f"clip {name}: {fmt_t(part.offset + c['start'])} +{c['end']-c['start']:.0f}s  score {c['score']:.2f}  {c['title']}"
            + (f"  [{feats['hook_style']}/{feats.get('hook_format')}/{feats['start_mode']}/{feats['length_mode']}/{feats['caption_style']}/card={feats['context_card']}]" if spec else ""))
        with T.stage("reframe"):
            pl = F.plan(part.path, c["start"], c["end"], src.width, src.height, cl.get("layout", "auto"))
        with T.stage("render"):
            rr = V.render(part.path, c["start"], c["end"], pl["segments"], src.width, src.height, words_by[c["part"]],
                          outp, c["title"] if cl["hook_overlay"] else None, cl["hook_style"], cl.get("hook_seconds"),
                          caption_overrides=cap_over, punch_ins=a.punch_ins,
                          captions=cl["captions_required"] or not a.no_captions, hook_y=cl.get("hook_position", "auto"))
            cutinfo = V.silence_cut(outp) if a.silence_cut else None
            if cutinfo and cutinfo.get("cut"):
                log(f"  silence cut: {cutinfo['before']:.1f}s -> {cutinfo['after']:.1f}s")
            card = None
            if feats["context_card"] == "series":
                card = VR.context_card(VR.series_label(brief["campaign"].get("name"), src.title,
                                                       brief["campaign"].get("talent")),
                                       f"Part {i} · source: {src.uploader or 'original stream'}", outp.with_suffix(".card.mp4"))
                body = outp.with_suffix(".body.mp4")
                outp.rename(body)
                VR.prepend(card, body, outp)
                body.unlink(missing_ok=True)
            thumb = V.thumbnail(outp, run_dir / "clips" / f"{name}.jpg", 1.0 + (1.2 if feats["context_card"] == "series" else 0))
        caption = K.post_caption(brief, c["title"])
        row = {"rank": i, "name": name, "variant": feats, "path": str(outp), "thumb": str(thumb), "title": c["title"], "title_source": c["title_source"],
               "caption": caption, "score": c["score"], "heuristic": c["heuristic"], "features": c["features"],
               "llm_detail": c.get("llm_detail"), "hook_options": c.get("hook_options"), "why": c.get("why", ""),
               "hook_rejected": c.get("hook_rejected"), "text": c["text"], "text_llm": c.get("text_llm"), "part": c["part"],
               "part_path": part.path, "transcript_path": str(tpath_by[c["part"]]),
               "start": c["start"], "end": c["end"], "duration": round(c["end"] - c["start"], 2),
               "source_start": round(part.offset + c["start"], 2), "source_end": round(part.offset + c["end"], 2),
               "source_ts": f"{fmt_t(part.offset + c['start'])}-{fmt_t(part.offset + c['end'])}",
               "layout": pl["segments"], "first": pl["first"], "face_frames": pl.get("face_frames"),
               "ass": rr["ass"], "hook": rr["hook"], "silence_cut": cutinfo,
               "punch_ins": rr.get("punch_ins"), "card": str(card) if card else None, "caption_overrides": cap_over,
               "vision": c.get("vision"), "mix": mixed,
               "crowd": {k: c.get(k) for k in ("lane", "crowd_p", "herd", "craft", "blue_score", "deep_slot")}
               if "crowd_p" in c else None}
        with T.stage("compliance"):
            comp = K.check_clip(brief, {"path": str(outp), "title": c["title"], "caption": caption, "transcript": c["text"],
                                        "source_start": row["source_start"], "source_end": row["source_end"],
                                        "source_id": src_id, "ass": rr["ass"], "plan_first": pl["first"], "hook": rr["hook"]})
            hashes = comp.pop("_dhash", None)
        row["compliance"] = comp
        rows.append(row)
        if not a.no_ledger:
            K.ledger_add({"path": str(outp), "campaign": brief["campaign"]["name"],
                          "source": src_id, "range": row["source_ts"],
                          "s0": row["source_start"], "s1": row["source_end"],
                          "dhash": K.dhash_frames(str(outp), row["duration"]),
                          "at": dt.datetime.now().isoformat(timespec="seconds")})
            LG.add_clip(con, path=str(outp), run_dir=str(run_dir), source=src_id,
                        moment_id=moment_id, start_s=row["source_start"],
                        end_s=row["source_end"], duration=row["duration"], hook_text=c["title"],
                        campaign=brief["campaign"]["name"], lane=c.get("lane"), take_mode="none",
                        account=a.account, **feats)
    from . import originality as OR
    for row in rows:
        prior = OR.prior_renders(con, src_id, row["source_start"], row["source_end"], exclude_run=str(run_dir))
        row["originality"] = OR.check(row, prior, brief["campaign"]["name"])
        for w in row["originality"]["warnings"]:
            log(f"  {row['name']}: {w}")
    brief_clean = {k: v for k, v in brief.items() if not k.startswith("_")}
    meta["face_detector_frames"] = dict(F.STATS)
    meta["hook_model"] = (a.hook_llm or a.llm) if not a.no_llm else None
    meta["llm_warning"] = llm_warning
    timings = {"stages": T.stages, "total": T.total(), "source_seconds": round(src.duration, 1)}
    timings["realtime_factor"] = round(timings["total"] / max(1, src.duration), 3)
    out = {"title": src.title, "source": src.ref, "webpage_url": src.webpage_url, "campaign": brief["campaign"]["name"],
           "brief_path": brief.get("_path"), "brief": brief_clean, "created": dt.datetime.now().isoformat(timespec="seconds"),
           "src_width": src.width, "src_height": src.height, "source_id": src_id,
           "hot_windows": {"parts": [{"offset": p.offset, "duration": p.duration, "reasons": p.reasons} for p in src.parts],
                           "plan": {k: v for k, v in (src.plan or {}).items() if k != "windows"}},
           "brief_warning": brief_warning, "llm_warning": llm_warning,
           "render_opts": {"hook_overlay": bool(a.hook_overlay), "punch_ins": bool(a.punch_ins),
                           "silence_cut": bool(a.silence_cut), "caption_preset": a.caption_preset},
           "mix": {k: mixp.get(k) for k in ("active", "reason", "why", "lengths", "sprint_max", "take_mode", "n_scored")},
           "candidates": len(cands), "shortlist": len(ranked), "rank_meta": meta, "timings": timings, "clips": rows,
           "runners_up": [{k: c.get(k) for k in ("part", "start", "end", "score", "heuristic", "title", "text")}
                          for c in ranked[n:]]}
    write_json(run_dir / "scores.json", out)
    write_json(run_dir / "compliance.json", [{"clip": Path(r["path"]).name, **r["compliance"]} for r in rows])
    (run_dir / "compliance.md").write_text(K.report_md(brief, rows))
    page = W.build(run_dir)
    out["timings"]["total"] = T.total()
    write_json(run_dir / "scores.json", out)
    W.build(run_dir)
    log("")
    log(f"done in {T.total():.0f}s for a {fmt_t(src.duration)} source  ->  {run_dir}")
    for k, v in T.stages.items():
        log(f"  {k:<20} {v:7.1f}s")
    for r in rows:
        log(f"  #{r['rank']} {r['compliance']['status']:<4} {r['score']:.2f}  {r['source_ts']:<16} {r['title']}")
    log(f"review page: {page}")
    print(run_dir)
    return 0


def cmd_lint(a) -> int:
    _prepare()
    from . import compliance as K, reframe as F
    from .util import ffprobe
    brief = K.load_brief(a.brief)
    info = ffprobe(a.clip)
    frames, cuts = F.decode(a.clip, 0, min(1.6, info["duration"]), info["width"], info["height"])
    frs = F.analyse(frames)
    first = {"face": sum(1 for f in frs if f.faces) / max(1, len(frs)),
             "motion": float(sum(f.motion for f in frs[1:]) / max(1, len(frs) - 1)), "cut": bool(cuts)}
    ass = a.ass or (str(Path(a.clip).with_suffix(".ass")) if Path(a.clip).with_suffix(".ass").exists() else None)
    title = a.title or ""
    caption = a.caption if a.caption is not None else K.post_caption(brief, title)
    hook = {"seconds": "?"} if (a.title or a.has_hook) else None
    comp = K.check_clip(brief, {"path": a.clip, "title": title, "caption": caption, "transcript": a.transcript or "",
                                "source_start": a.source_start, "source_end": (a.source_start + info["duration"]) if a.source_start is not None else None,
                                "ass": ass, "plan_first": first, "hook": hook})
    comp.pop("_dhash", None)
    for ch in comp["checks"]:
        print(f"{ch['status']:<7} {ch['label']}" + (f"  ({ch['detail']})" if ch["detail"] else ""))
    print(f"\nRESULT: {comp['status']}  ({comp['fails']} fail, {comp['warns']} warn)")
    return 0 if comp["status"] == "PASS" else 1


def cmd_review(a) -> int:
    from .review import build
    print(build(Path(a.run_dir).resolve()))
    return 0


def cmd_posted(a) -> int:
    from .compliance import posted
    e = posted(Path(a.run).resolve(), Path(a.clip).name, a.platform, a.url)
    sb = dt.datetime.fromisoformat(e["submit_by"])
    import time as _t
    tz = sb.tzname() or ""
    if tz.startswith("UTC") or not tz:
        tz = _t.tzname[_t.localtime().tm_isdst > 0]
    print(f"Logged. Submit '{e['clip']}' to {e['campaign']} by {sb.strftime('%I:%M %p').lstrip('0')} {tz} "
          f"({sb.strftime('%Y-%m-%d')}). Posts older than the window are rejected.")
    return 0


def cmd_rerender(a) -> int:
    _prepare()
    from .edit import apply_picks, rerender
    if a.picks:
        rows = apply_picks(Path(a.run_dir), Path(a.picks))
        print(f"re-rendered {len(rows)} clip(s)")
    else:
        r = rerender(Path(a.run_dir), a.rank, a.title)
        print(f"{Path(r['path']).name}: {r['compliance']['status']}  hook: {r['title']}")
    return 0


def cmd_serve(a) -> int:
    _prepare()
    from .edit import serve
    serve(Path(a.run_dir), a.port)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="clipengine", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run", help="make ranked clips from a URL or file")
    r.add_argument("source")
    r.add_argument("--brief", required=False, help="campaign brief YAML")
    r.add_argument("-n", type=int, default=None, help="number of clips (default: brief clip.count)")
    r.add_argument("--out", help="output dir (default out/<title>-<time>)")
    r.add_argument("--whisper", default=os.environ.get("CLIPENGINE_WHISPER", "small.en"),
                   help="faster-whisper model: base.en (fast) | small.en (default) | large-v3-turbo (slow on CPU)")
    r.add_argument("--llm", default=os.environ.get("CLIPENGINE_LLM"),
                   help="Ollama model for ranking (default: first installed of clipengine-qwen2.5-3b, qwen2.5:3b, ...)")
    r.add_argument("--hook-llm", default=os.environ.get("CLIPENGINE_HOOK_LLM"),
                   help="Ollama model for hook writing (default: --llm). A 7B model writes noticeably better hooks.")
    r.add_argument("--no-llm", action="store_true", help="heuristic ranking only")
    r.add_argument("--shortlist", type=int, default=16, help="candidates sent to the LLM")
    r.add_argument("--rounds", type=int, default=4, help="Swiss tournament rounds (each = shortlist/2 pairings x2 orders)")
    r.add_argument("--no-chat", action="store_true", help="skip live-chat replay download")
    r.add_argument("--no-captions", action="store_true")
    r.add_argument("--hook-overlay", action="store_true",
                   help="burn the hook title (white pill) on screen; off by default, hooks still drive post captions")
    r.add_argument("--punch-ins", action="store_true", help="short zoom punch-ins on key words (numbers, strong words)")
    r.add_argument("--silence-cut", action="store_true", help="remove dead air with auto-editor after rendering")
    r.add_argument("--caption-preset", choices=["default", "hormozi", "pill", "lime", "oneword", "cine", "clean"],
                   default=os.environ.get("CLIPENGINE_CAPTIONS", "hormozi"),
                   help="caption look (default hormozi: words pop in as spoken; 'default' = plain white Anton)")
    r.add_argument("--variants", action="store_true",
                   help="render 2 bandit-chosen variants (A/B) per moment for the learning loop")
    r.add_argument("--no-ledger", action="store_true", help="don't record clips in the cross-campaign reuse ledger")
    r.add_argument("--account", help="the account these clips are for: the smarter mix uses what it learned there")
    r.add_argument("--no-mix", action="store_true",
                   help="ignore what the smarter mix learned (lengths, sprint/deep split) for this run")
    r.add_argument("--no-vision", action="store_true",
                   help="skip the vision check on the top picks (local vision model, or Gemini under CLIPENGINE_BUDGET_USD)")
    r.set_defaults(f=cmd_run)
    l = sp.add_parser("lint", help="check any clip against a brief")
    l.add_argument("clip")
    l.add_argument("--brief", required=True)
    l.add_argument("--caption", help="the post caption you will use")
    l.add_argument("--title", help="the on-screen hook text")
    l.add_argument("--has-hook", action="store_true", help="the clip has on-screen hook text")
    l.add_argument("--transcript", help="clip transcript text (for banned words)")
    l.add_argument("--ass", help="caption .ass used for the burn")
    l.add_argument("--source-start", type=float, help="clip start in the source (s), for allowed_ranges")
    l.set_defaults(f=cmd_lint)
    v = sp.add_parser("review", help="rebuild review.html for a run dir")
    v.add_argument("run_dir")
    v.set_defaults(f=cmd_review)
    rr = sp.add_parser("rerender", help="apply picked hooks (picks.json) or set one clip's hook, then re-render")
    rr.add_argument("run_dir")
    rr.add_argument("--picks", help="picks.json downloaded from review.html")
    rr.add_argument("--rank", type=int)
    rr.add_argument("--title")
    rr.set_defaults(f=cmd_rerender)
    se = sp.add_parser("serve", help="local review page with live hook picking (127.0.0.1 only)")
    se.add_argument("run_dir")
    se.add_argument("--port", type=int, default=8765)
    se.set_defaults(f=cmd_serve)
    po = sp.add_parser("posted", help="log a publish time and print the submit deadline")
    po.add_argument("clip")
    po.add_argument("--run", required=True)
    po.add_argument("--platform")
    po.add_argument("--url")
    po.set_defaults(f=cmd_posted)
    from .learn_cli import add_parsers
    add_parsers(sp)
    from .standout_cli import add_parsers as add_v3
    add_v3(sp)
    from .hub.cli import add_parsers as add_hub
    add_hub(sp)
    a = p.parse_args(argv)
    for k in ("brief", "out", "clip", "run", "run_dir", "ass", "picks", "audio"):
        if getattr(a, k, None):
            setattr(a, k, str(Path(getattr(a, k)).expanduser().resolve()))
    if getattr(a, "run_dirs", None):  # `clipengine plan run1 run2`: resolve before the chdir below
        a.run_dirs = [str(Path(x).expanduser().resolve()) for x in a.run_dirs]
    if getattr(a, "source", None) and not re.match(r"^https?://", a.source):
        a.source = str(Path(a.source).expanduser().resolve())
    os.chdir(REPO)
    return a.f(a)


if __name__ == "__main__":
    sys.exit(main())
