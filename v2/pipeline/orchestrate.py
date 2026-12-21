"""Stage runner: ingest -> chat spikes -> scout -> (fetch video sections) -> transcripts -> score -> cards ->
3 hook variants -> compliance -> run manifest (+ analytics.db rows).

Every stage writes its JSON into `output/<run_id>/`; `resume=True` reuses a stage output that is already there, so
a crash or a rate limit costs only the unfinished stage.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import log
from ..config import Settings
from ..schemas import CampaignBrief, Candidate, ClipScore, SourceInfo
from . import chat_spikes, ingest, inject_context, scout_audio, score_multimodal, split_hooks, transcribe


@dataclass
class RunOptions:
    ref: str
    brief: CampaignBrief
    start: float | str | None = None
    end: float | str | None = None
    chat: str | None = None              # path to a chat log, "auto" (public replay), or None
    run_id: str | None = None
    transcript_fixture: str | None = None
    mock: bool | None = None             # force the mock scorer
    render: bool = True
    compliance: bool = True
    loop: bool | None = None             # None = trim for a loop when the scorer says it can loop
    max_render: int | None = None        # cap on rendered clips (best first)
    retention_report: str | None = None
    source: SourceInfo | None = None     # already ingested (live chunks)
    resume: bool = True
    skip_spans: list[tuple[float, float]] = field(default_factory=list)   # source-time spans already covered (live overlap)
    brand: str | None = None             # brand profile name (overrides brief.brand_profile)
    translate_to: str | None = None      # subtitles + post copy in this language (sourcing/localize.py)
    source_lang: str | None = None       # force the transcription language (default: autodetect when translating)
    kinds: tuple[str, ...] | None = None # render only these variants (default: all three)
    render_top: int | None = None        # render the N best-scored clips, whatever their score (pitch packs)


@dataclass
class RunResult:
    run_id: str
    run_dir: Path
    source: SourceInfo | None = None
    candidates: list[Candidate] = field(default_factory=list)
    scores: list[dict] = field(default_factory=list)
    clips: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def manifest(self) -> dict:
        return {"run_id": self.run_id, "run_dir": str(self.run_dir),
                "source": self.source.model_dump() if self.source else None,
                "candidates": len(self.candidates), "scored": len(self.scores),
                "kept": sum(1 for s in self.scores if s.get("kept")), "clips": self.clips, "errors": self.errors,
                "seconds": round(self.seconds, 1), "finished_at": datetime.now(timezone.utc).isoformat()}


def new_run_id(campaign: str, ref: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tail = re.sub(r"[^A-Za-z0-9]+", "", Path(ref).stem if not ingest.is_url(ref) else ref.rstrip("/").split("/")[-1])[:12]
    return f"{split_hooks.safe_name(campaign)}_{stamp}_{tail or 'src'}"


def clip_name(src: SourceInfo, cand: Candidate) -> str:
    base = split_hooks.safe_name((src.uploader or src.title or src.kind)[:20])
    return f"{base}_{cand.id}"


def _spikes(opts: RunOptions, src: SourceInfo, settings: Settings, run_dir: Path) -> list[dict]:
    if not opts.chat:
        return []
    try:
        if opts.chat == "auto":
            if src.kind not in ("twitch", "youtube"):
                log.warn("chat replay is only fetched for Twitch and YouTube; pass a chat log file for other sources")
                return []
            msgs = chat_spikes.fetch_chat(src.ref, Path(src.workdir) / "chat.json")
        else:
            msgs = chat_spikes.load_chat(opts.chat)
    except Exception as e:
        log.warn(f"chat log unusable: {type(e).__name__}: {e}")
        return []
    import soundfile as sf
    dur = sf.info(src.wav).duration
    spikes = chat_spikes.spikes_from_log(msgs, dur, settings.chat_spike_factor, offset=src.wav_offset)
    (run_dir / "chat_spikes.json").write_text(json.dumps({"messages": len(msgs), "spikes": spikes}, indent=2))
    log.event(f"chat: {len(msgs)} messages, {len(spikes)} spikes over {settings.chat_spike_factor:g}x")
    return spikes


def run(opts: RunOptions, settings: Settings, on_stage=None) -> RunResult:
    t0 = time.time()
    if opts.mock is not None:
        settings.mock_gemini = bool(opts.mock)
    run_id = opts.run_id or new_run_id(opts.brief.campaign_id, opts.ref)
    run_dir = settings.output_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    handler = log.to_file(run_dir / "run.log.jsonl")
    res = RunResult(run_id=run_id, run_dir=run_dir)
    stage = on_stage or (lambda name: None)
    from ..monetization import brands
    prof = brands.get_profile(opts.brand or opts.brief.brand_profile)
    opts.brief = brands.apply_to_brief(opts.brief, prof)
    loc = None
    if opts.translate_to:
        from ..sourcing import localize
        opts.brief = opts.brief.model_copy(update={"caption_language": localize.check_lang(opts.translate_to)})
    try:
        (run_dir / "campaign_brief.json").write_text(opts.brief.model_dump_json(indent=2, exclude={"v1"}))
        # 1. ingest
        stage("ingest")
        src_json = run_dir / "source.json"
        if opts.source is not None:
            src = opts.source
        elif opts.resume and src_json.exists():
            src = SourceInfo.model_validate_json(src_json.read_text())
        else:
            with log.stage("ingest", ref=opts.ref):
                src = ingest.ingest(opts.ref, settings, opts.start, opts.end)
        src_json.write_text(src.model_dump_json(indent=2))
        res.source = src
        if opts.brief.aspect_ratio != "9:16":
            log.warn(f"brief asks for {opts.brief.aspect_ratio}; v2 renders 9:16 only for now")

        # 2. chat + scout
        stage("scout")
        cand_json = run_dir / "candidates.json"
        if opts.resume and cand_json.exists():
            cands = scout_audio.read_candidates(cand_json)
        else:
            spikes = _spikes(opts, src, settings, run_dir)
            cands = scout_audio.scout(src, opts.brief, settings, spikes=spikes, out=cand_json)
        if opts.skip_spans:
            before = len(cands)
            cands = [c for c in cands if not any(
                max(0.0, min(c.end, b) - max(c.start, a)) > 0.5 * c.duration for a, b in opts.skip_spans)]
            if before != len(cands):
                log.event(f"skipped {before - len(cands)} windows already covered by the previous live chunk")
        res.candidates = cands
        if not cands:
            res.errors.append("the scout found no usable windows (source too short or silent?)")
            return res
        feats_path = Path(src.wav).with_suffix(".features.npz")
        feats = scout_audio.AudioFeatures.load(feats_path) if feats_path.exists() else None

        # 3. video for the candidate windows (long URL sources)
        if src.deferred_video:
            stage("fetch")
            with log.stage("fetch_sections", n=len(cands)):
                src = ingest.fetch_sections(src, [(c.start, c.end) for c in cands], settings)
            src_json.write_text(src.model_dump_json(indent=2))
            res.source = src

        # 4. transcripts for the windows only
        stage("transcribe")
        model = transcribe.multilingual(settings.whisper_model) if (opts.translate_to or opts.source_lang) else settings.whisper_model
        if opts.source_lang and opts.source_lang.startswith("en"):
            model = settings.whisper_model
        tr = transcribe.make(settings.transcriber, model,
                             vocab=" ".join(opts.brief.talent + ([src.uploader] if src.uploader else [])),
                             fixture=opts.transcript_fixture, language=opts.source_lang)
        transcripts: dict[str, dict] = {}
        with log.stage("transcribe", n=len(cands), engine=tr.name):
            for c in cands:
                try:
                    transcripts[c.id] = tr.window(src.wav, src.wav_offset, c.start, c.end, Path(src.workdir) / "transcripts")
                except Exception as e:
                    log.warn(f"{c.id}: transcription failed: {e}")
                    transcripts[c.id] = {"segments": []}

        # 5. score
        stage("score")
        rr = opts.retention_report or str(settings.output_dir / "retention_report.md")
        ctx = score_multimodal.ScoringContext(src=src, brief=opts.brief, transcripts=transcripts,
                                              retention_notes=score_multimodal.load_retention_notes(Path(rr)),
                                              features=feats)
        results = score_multimodal.score_all(cands, ctx, settings, run_dir)
        res.scores = [r.to_json() for r in results]
        kept = sorted([r for r in results if r.kept and r.score], key=lambda r: -r.score.tension_score)
        to_render = [r for r in kept if r.score.tension_score >= settings.tension_render]
        if opts.render_top:
            scored = sorted([r for r in results if r.score], key=lambda r: -r.score.tension_score)
            to_render = scored[: opts.render_top]
            seen = {id(r) for r in kept}
            kept = sorted(kept + [r for r in to_render if id(r) not in seen], key=lambda r: -r.score.tension_score)
        if opts.max_render:
            to_render = to_render[: opts.max_render]
        if opts.translate_to:
            from ..sourcing import localize
            loc = localize.Localizer(opts.translate_to, settings, run_dir, topic=src.title, talent=opts.brief.talent)
        log.event(f"{len(kept)} clips kept (>= {settings.tension_keep}), {len(to_render)} to render "
                  f"(>= {settings.tension_render})")

        # 6. cards + variants
        manifest_ov = {}
        for r in kept:
            sc: ClipScore = r.score
            name = clip_name(src, r.candidate)
            entry = {"clip_id": name, "candidate_id": r.candidate.id, "tension_score": sc.tension_score,
                     "setup_start": sc.setup_start, "climax_start": sc.climax_start, "payoff_end": sc.payoff_end,
                     "hook_headline": sc.hook_headline, "headline_problems": sc.headline_problems,
                     "visual_proof_cues": [c.model_dump() for c in sc.visual_proof_cues],
                     "loop_possible": sc.loop_possible, "loop_bridge_note": sc.loop_bridge_note,
                     "reasoning": sc.reasoning, "model": r.model, "scout": r.candidate.model_dump(),
                     "pinned_comment_bait": sc.pinned_comment_bait, "caption_copy": sc.caption_copy.model_dump(),
                     "copy_problems": sc.copy_problems, "kept": r.kept, "brand_profile": prof.name if prof else None,
                     "rendered": False, "variants": []}
            if any(r is x for x in to_render) and opts.render:
                stage(f"render {name}")
                try:
                    with inject_context.use_style(prof.card_style() if prof else None):
                        ov = inject_context.build_overlays(sc, run_dir / "overlays" / name,
                                                           assets=settings.proof_assets, seconds=settings.proof_seconds)
                    manifest_ov[name] = ov.model_dump()
                    tx = transcripts.get(r.candidate.id) or {}
                    override = None
                    if loc is not None:
                        from . import llm as _llm
                        try:
                            override = loc.for_clip(name, tx, min(sc.setup_start, sc.climax_start) - 0.5,
                                                    sc.payoff_end + 0.5, prof.caption_style() if prof else None)
                        except _llm.BudgetExceeded as e:   # cap reached: original-language captions, still rendered
                            log.warn(f"{name}: not translated, spending cap reached; keeping the original captions")
                            res.errors.append(f"{name}: not translated (spending cap: {e})"[:400])
                    vs = split_hooks.render_clip(sc, src, ov, tx, opts.brief, settings, run_dir / "clips", name=name,
                                                 kinds=opts.kinds, loop=opts.loop, compliance=opts.compliance,
                                                 brand=prof, captions_override=override)
                    entry["variants"] = [v.model_dump() for v in vs]
                    entry["rendered"] = all(v.ffmpeg_ok for v in vs)
                    for v in vs:
                        if not v.ffmpeg_ok:
                            res.errors.append(f"{name} {v.kind}: {(v.error or 'ffmpeg failed')[-300:]}")
                except Exception as e:
                    log.warn(f"{name}: render failed: {type(e).__name__}: {e}")
                    res.errors.append(f"{name}: {type(e).__name__}: {e}"[:400])
            res.clips.append(entry)
        (run_dir / "overlay_manifest.json").write_text(json.dumps(manifest_ov, indent=2))
        return res
    except Exception as e:
        res.errors.append(f"{type(e).__name__}: {e}"[:800])
        log.warn(f"run failed: {type(e).__name__}: {e}")
        raise
    finally:
        res.seconds = time.time() - t0
        (run_dir / "run.json").write_text(json.dumps(res.manifest(), indent=2, default=str))
        try:
            from ..app import analytics
            analytics.record_run(settings.analytics_db, res, opts.brief)
        except Exception as e:  # analytics must never break a run
            log.warn(f"analytics not recorded: {type(e).__name__}: {e}")
        log.remove(handler)
