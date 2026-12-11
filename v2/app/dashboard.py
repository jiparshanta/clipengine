"""Local dashboard: FastAPI on 127.0.0.1 plus one static page (`static/index.html`).

Queue (submit URLs/paths, watch job stages and live chunks), Clips (A/B/C players side by side with tension_score and
setup/climax/payoff timestamps), Metrics (log posts and retention numbers) and Feedback Export (retention_report.md).
It never posts or uploads anything. Mutating requests need the `X-V2: 1` header, so another website open in the same
browser cannot drive it (a custom header forces a CORS preflight this server never answers)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from ..config import Settings
from ..schemas import CampaignBrief
from . import analytics, feedback
from .queue import JobQueue

STATIC = Path(__file__).parent / "static"
MEDIA_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".json": "application/json", ".md": "text/markdown", ".ass": "text/plain", ".jsonl": "text/plain"}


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
        made = [q.submit(r, brief, start=body.get("start") or None, end=body.get("end") or None,
                         chat=body.get("chat") or None, mock=True if body.get("mock") else None,
                         max_render=int(body["max_render"]) if body.get("max_render") else None) for r in refs]
        return made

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
