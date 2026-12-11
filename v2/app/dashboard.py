"""Local dashboard: FastAPI on 127.0.0.1 plus one static page (`static/index.html`).

Queue (submit URLs/paths with a brand profile and subtitle language, watch job stages and live chunks), Clips (A/B/C
players side by side with tension_score, setup/climax/payoff timestamps, comment bait and captions), Franken-Clip
(storyboard builder), Pitch packs (one click: clip a target's latest episode and write pitch_dm.txt), Metrics (log
posts and retention numbers) and Feedback Export (retention_report.md).
It never posts, uploads or sends anything: pitch packs are files on disk. Mutating requests need the `X-V2: 1` header, so another website open in the same
browser cannot drive it (a custom header forces a CORS preflight this server never answers)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from ..config import Settings
from ..monetization import brands
from ..pipeline.inject_context import fonts_dir
from ..schemas import CampaignBrief
from ..sourcing import localize
from . import analytics, feedback
from .queue import JobQueue

STATIC = Path(__file__).parent / "static"
MEDIA_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".json": "application/json", ".md": "text/markdown", ".ass": "text/plain", ".jsonl": "text/plain",
               ".srt": "text/plain", ".txt": "text/plain"}


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def create_app(settings: Settings, queue: JobQueue | None = None) -> FastAPI:
    app = FastAPI(title="ClipEngine v2", docs_url=None, redoc_url=None, openapi_url=None)
    q = queue or JobQueue(settings)
    out_root = settings.output_dir.resolve()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method not in ("GET", "HEAD") and request.headers.get("x-v2") != "1":
            return PlainTextResponse("missing X-V2 header", status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse((STATIC / "index.html").read_text())

    # ---------------------------------------------------------------- queue
    @app.get("/api/jobs")
    def jobs():
        return q.list(100)

    @app.post("/api/jobs")
    def submit(body: dict = Body(...)):
        refs = [r.strip() for r in (body.get("refs") or "").splitlines() if r.strip() and not r.strip().startswith("#")]
        if not refs:
            raise HTTPException(400, "paste at least one URL or file path")
        try:
            raw = body.get("brief")
            brief = CampaignBrief.model_validate(json.loads(raw) if isinstance(raw, str) and raw.strip() else raw or {})
            upd = {k: body[k] for k in ("campaign_id", "niche", "watermark_text") if body.get(k)}
            brief = brief.model_copy(update=upd)
        except Exception as e:
            raise HTTPException(400, f"campaign brief: {e}")
        opts = _run_options(body)
        made = [q.submit(r, brief, start=body.get("start") or None, end=body.get("end") or None,
                         chat=body.get("chat") or None, mock=True if body.get("mock") else None,
                         max_render=int(body["max_render"]) if body.get("max_render") else None,
                         options=opts, origin="dashboard") for r in refs]
        return made

    def _run_options(body: dict) -> dict:
        opts = {}
        if body.get("brand"):
            if body["brand"] not in brands.load_profiles():
                raise HTTPException(400, f"unknown brand profile {body['brand']!r}")
            opts["brand"] = body["brand"]
        for k in ("translate_to", "source_lang"):
            if body.get(k):
                try:
                    opts[k] = localize.check_lang(str(body[k]).strip())
                except ValueError as e:
                    raise HTTPException(400, f"{k}: {e}")
        return opts

    # ---------------------------------------------------------------- brands, franken, pitch packs
    @app.get("/api/brands")
    def brand_list():
        out = []
        for name, p in brands.load_profiles().items():
            out.append({"name": name, "description": p.description, "font": p.font, "accent": p.accent,
                        "watermark_text": p.watermark_text, "watermark_position": p.watermark_position,
                        "caption_preset": p.caption_preset, "missing_fonts": p.missing_fonts(fonts_dir())})
        return out

    @app.post("/api/franken")
    def franken_submit(body: dict = Body(...)):
        from ..pipeline.franken_clip import FrankenRequest, _brief
        mock = bool(body.pop("mock", False))
        try:
            req = FrankenRequest.model_validate(body)
            if req.brand and req.brand not in brands.load_profiles():
                raise ValueError(f"unknown brand profile {req.brand!r}")
        except Exception as e:
            raise HTTPException(400, f"storyboard request: {e}")
        return q.submit(req.sources[0].ref, _brief(req), kind="franken", mock=True if mock else None,
                        options=json.loads(req.model_dump_json()), origin="dashboard")

    @app.get("/api/franken")
    def franken_list():
        root = settings.output_dir / "franken"
        out = []
        if root.exists():
            for d in sorted((x for x in root.iterdir() if x.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
                r = _read_json(d / "result.json")
                if not r:
                    continue
                sb = _read_json(d / "storyboard.json", {})
                kit = _read_json(d / "franken.post_kit.json", {})
                out.append({**r, "topic": (_read_json(d / "request.json", {}) or {}).get("topic"),
                            "video_url": f"/franken-media/{d.name}/franken.mp4" if (d / "franken.mp4").is_file() else None,
                            "thumb": f"/franken-media/{d.name}/franken.jpg" if (d / "franken.jpg").is_file() else None,
                            "storyboard": sb, "post_kit": kit})
        return out

    @app.post("/api/pitch")
    def pitch_submit(body: dict = Body(...)):
        from ..monetization import trojan_horse
        from ..schemas import VARIANT_KINDS
        url, target = (body.get("url") or "").strip(), (body.get("target_name") or "").strip()
        if not url or not target:
            raise HTTPException(400, "give the episode/channel URL and the target's name")
        try:
            slug = trojan_horse.slug(target)
        except ValueError as e:
            raise HTTPException(400, str(e))
        variant = body.get("variant") or "B_headline"
        if variant not in VARIANT_KINDS:
            raise HTTPException(400, f"variant must be one of {', '.join(VARIANT_KINDS)}")
        return q.submit(url, CampaignBrief(campaign_id=f"pitch_{slug}"[:40]), kind="pitch",
                        start=body.get("start") or None, end=body.get("end") or None,
                        mock=True if body.get("mock") else None, origin="dashboard",
                        options={"target_name": target, "sender": (body.get("sender") or "").strip() or None,
                                 "variant": variant})

    @app.get("/api/pitch")
    def pitch_list():
        root = settings.pitch_dir
        out = []
        if root.exists():
            for d in sorted((x for x in root.iterdir() if x.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)[:100]:
                pk = _read_json(d / "pitch_pack.json")
                if not pk:
                    continue
                dm = d / "pitch_dm.txt"
                for c in pk.get("clips", []):
                    c["url"] = f"/pitch-media/{d.name}/{c['file']}"
                    thumb = (d / c["file"]).with_suffix(".jpg")
                    c["thumb"] = f"/pitch-media/{d.name}/{thumb.name}" if thumb.is_file() else None
                out.append({**pk, "dir": d.name, "pitch_dm": dm.read_text() if dm.is_file() else ""})
        return out

    def _file_under(root: Path, sub: str, path: str) -> Path:
        base = root.resolve()
        d = (base / sub).resolve()
        if d.parent != base or not d.is_dir():
            raise HTTPException(404, "not found")
        f = (d / path).resolve()
        if d not in f.parents or not f.is_file() or f.suffix.lower() not in MEDIA_TYPES:
            raise HTTPException(404, "not found")
        return f

    @app.get("/franken-media/{run_id}/{path:path}")
    def franken_media(run_id: str, path: str):
        f = _file_under(settings.output_dir / "franken", run_id, path)
        return FileResponse(f, media_type=MEDIA_TYPES[f.suffix.lower()])

    @app.get("/pitch-media/{slug}/{path:path}")
    def pitch_media(slug: str, path: str):
        f = _file_under(settings.pitch_dir, slug, path)
        return FileResponse(f, media_type=MEDIA_TYPES[f.suffix.lower()])

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str):
        try:
            j = q.cancel(job_id)
        except ValueError:
            raise HTTPException(400, "bad job id")
        if not j:
            raise HTTPException(404, "no such job")
        return j

    @app.get("/api/live")
    def live_chunks():
        d = settings.live_chunks
        files = sorted(d.glob("*.mp4"), key=lambda p: p.name, reverse=True)[:50] if d.exists() else []
        return [{"name": f.name, "mb": round(f.stat().st_size / 1e6, 1),
                 "run_id": f"live_{f.stem}" if (settings.output_dir / f"live_{f.stem}").exists() else None}
                for f in files]

    # ---------------------------------------------------------------- runs and clips
    @app.get("/api/runs")
    def runs():
        out = []
        if not out_root.exists():
            return out
        for d in sorted(out_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            m = _read_json(d / "run.json") if d.is_dir() else None
            if not m:
                continue
            src = m.get("source") or {}
            out.append({"run_id": m["run_id"], "title": src.get("title") or src.get("ref"), "kind": src.get("kind"),
                        "candidates": m.get("candidates"), "kept": m.get("kept"),
                        "rendered": sum(1 for c in m.get("clips", []) if c.get("rendered")),
                        "errors": len(m.get("errors") or []), "finished_at": m.get("finished_at")})
            if len(out) >= 200:
                break
        return out

    def _run_dir(run_id: str) -> Path:
        d = (out_root / run_id).resolve()
        if d.parent != out_root or not d.is_dir():
            raise HTTPException(404, "no such run")
        return d

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        d = _run_dir(run_id)
        m = _read_json(d / "run.json", {})
        for c in m.get("clips", []):
            for v in c.get("variants", []):
                p = Path(v.get("path") or "")
                try:
                    rel = p.resolve().relative_to(d)
                    v["url"] = f"/media/{run_id}/{rel.as_posix()}"
                except ValueError:
                    v["url"] = None
                thumb = Path(v.get("thumb") or p.with_suffix(".jpg"))
                try:
                    v["thumb"] = f"/media/{run_id}/{thumb.resolve().relative_to(d).as_posix()}" if thumb.is_file() else None
                except ValueError:
                    v["thumb"] = None
                v["variant_id"] = f"{run_id}/{c['clip_id']}/{v['kind']}"
                for key in ("post_kit",):
                    pk = Path(v.get(key) or "")
                    try:
                        v[key + "_url"] = f"/media/{run_id}/{pk.resolve().relative_to(d).as_posix()}" if pk.is_file() else None
                    except ValueError:
                        v[key + "_url"] = None
                subs = v.get("subtitles") or {}
                v["subtitle_urls"] = {}
                for ext, sp in subs.items():
                    try:
                        v["subtitle_urls"][ext] = f"/media/{run_id}/{Path(sp).resolve().relative_to(d).as_posix()}"
                    except ValueError:
                        pass
                v["posts"] = analytics.posts(settings.analytics_db, v["variant_id"])
        m["scores"] = _read_json(d / "scores.json", [])
        return m

    @app.get("/media/{run_id}/{path:path}")
    def media(run_id: str, path: str):
        d = _run_dir(run_id)
        f = (d / path).resolve()
        if d not in f.parents or not f.is_file() or f.suffix.lower() not in MEDIA_TYPES:
            raise HTTPException(404, "not found")
        return FileResponse(f, media_type=MEDIA_TYPES[f.suffix.lower()])

    # ---------------------------------------------------------------- analytics
    @app.post("/api/posts")
    def add_post(body: dict = Body(...)):
        try:
            pid = analytics.add_post(settings.analytics_db, body["variant_id"], body.get("platform") or "tiktok",
                                     body.get("url") or "")
        except KeyError as e:
            raise HTTPException(404, str(e))
        return {"post_id": pid}

    @app.get("/api/posts")
    def list_posts(variant_id: str | None = None):
        return analytics.posts(settings.analytics_db, variant_id)

    @app.post("/api/metrics")
    def add_metric(body: dict = Body(...)):
        try:
            mid = analytics.add_metric(settings.analytics_db, int(body["post_id"]), views=body.get("views"),
                                       hold_3s_pct=body.get("hold_3s_pct"), avg_pct_viewed=body.get("avg_pct_viewed"),
                                       likes=body.get("likes"), shares=body.get("shares"),
                                       payout_usd=body.get("payout_usd"))
        except KeyError as e:
            raise HTTPException(404, str(e))
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e))
        return {"metric_id": mid}

    @app.post("/api/feedback/export")
    def export(body: dict = Body(default={})):
        out = feedback.export(settings.analytics_db, settings.output_dir / "retention_report.md",
                              body.get("campaign_id") or None)
        return {"path": str(out), "markdown": out.read_text()}

    return app


def serve(settings: Settings, port: int = 8770, worker: bool = True) -> None:
    import uvicorn
    q = JobQueue(settings)
    if worker:
        q.start_worker()
    print(f"ClipEngine v2 dashboard: http://127.0.0.1:{port}")
    uvicorn.run(create_app(settings, q), host="127.0.0.1", port=port, log_level="warning")
