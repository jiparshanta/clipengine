"""File-backed job queue in `v2/queue/jobs/`: one JSON file per job, written atomically, so the CLI, the dashboard
and a crashed run all see the same state. One worker runs jobs one at a time (GPU/CPU heavy)."""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import log
from ..config import Settings
from ..schemas import CampaignBrief

STATUSES = ("queued", "running", "done", "failed", "cancelled")
JOB_KINDS = ("run", "franken", "pitch")
RUN_OPTION_KEYS = ("brand", "translate_to", "source_lang")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class JobQueue:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.dir = settings.queue_dir / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()

    # -- storage
    def _path(self, job_id: str) -> Path:
        if not job_id.replace("-", "").isalnum():
            raise ValueError("bad job id")
        return self.dir / f"{job_id}.json"

    def _write(self, job: dict) -> dict:
        p = self._path(job["id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, indent=2, default=str))
        os.replace(tmp, p)
        return job

    def get(self, job_id: str) -> dict | None:
        p = self._path(job_id)
        return json.loads(p.read_text()) if p.exists() else None

    def list(self, limit: int = 100) -> list[dict]:
        jobs = []
        for p in self.dir.glob("*.json"):
            try:
                jobs.append(json.loads(p.read_text()))
            except (OSError, json.JSONDecodeError):
                continue
        return sorted(jobs, key=lambda j: j.get("seq", 0), reverse=True)[:limit]

    def update(self, job_id: str, **fields) -> dict:
        with self._lock:
            job = self.get(job_id) or {}
            job.update(fields)
            return self._write(job)

    # -- api
    def submit(self, ref: str, brief: CampaignBrief, *, start=None, end=None, chat: str | None = None,
               mock: bool | None = None, transcript_fixture: str | None = None, max_render: int | None = None,
               kind: str = "run", options: dict | None = None, origin: str | None = None) -> dict:
        """kind: run (the clipping pipeline), franken (multi-source storyboard), pitch (B2B pitch pack).
        options: extra RunOptions fields (brand, translate_to, source_lang) or the franken/pitch request."""
        if kind not in JOB_KINDS:
            raise ValueError(f"unknown job kind {kind!r}")
        seq = time.time_ns()
        job = {"id": f"{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}", "seq": seq, "ref": ref,
               "kind": kind, "options": options or {}, "origin": origin,
               "brief": brief.model_dump(exclude={"v1"}), "start": start, "end": end, "chat": chat, "mock": mock,
               "transcript_fixture": transcript_fixture, "max_render": max_render, "status": "queued",
               "stage": "", "created_at": _now(), "started_at": None, "finished_at": None, "run_id": None,
               "summary": None, "error": None}
        with self._lock:
            return self._write(job)

    def cancel(self, job_id: str) -> dict | None:
        job = self.get(job_id)
        if job and job["status"] == "queued":
            return self.update(job_id, status="cancelled", finished_at=_now())
        return job

    def requeue_stale(self) -> int:
        """Jobs left `running` by a crashed process go back to the queue (the run resumes from its stage files)."""
        n = 0
        for j in self.list(10_000):
            if j["status"] == "running":
                self.update(j["id"], status="queued", stage="requeued after restart")
                n += 1
        return n

    def next_queued(self) -> dict | None:
        q = [j for j in self.list(10_000) if j["status"] == "queued"]
        return min(q, key=lambda j: j.get("seq", 0)) if q else None

    def run_job(self, job: dict) -> dict:
        kind = job.get("kind") or "run"
        if kind == "franken":
            return self._run_other(job, self._franken)
        if kind == "pitch":
            return self._run_other(job, self._pitch)
        from ..pipeline import orchestrate
        brief = CampaignBrief.model_validate(job["brief"])
        run_id = job.get("run_id") or orchestrate.new_run_id(brief.campaign_id, job["ref"])
        self.update(job["id"], status="running", started_at=_now(), run_id=run_id, stage="starting", error=None)
        opts = {k: v for k, v in (job.get("options") or {}).items() if k in RUN_OPTION_KEYS and v}
        try:
            res = orchestrate.run(orchestrate.RunOptions(
                ref=job["ref"], brief=brief, start=job.get("start"), end=job.get("end"), chat=job.get("chat"),
                run_id=run_id, mock=job.get("mock"), transcript_fixture=job.get("transcript_fixture"),
                max_render=job.get("max_render"), **opts), self.settings,
                on_stage=lambda s: self.update(job["id"], stage=s))
            summary = {"candidates": len(res.candidates), "kept": len(res.clips),
                       "rendered": sum(1 for c in res.clips if c.get("rendered")), "errors": res.errors[:5]}
            return self.update(job["id"], status="done", finished_at=_now(), stage="done", summary=summary)
        except Exception as e:
            log.warn(f"job {job['id']} failed: {type(e).__name__}: {e}")
            return self.update(job["id"], status="failed", finished_at=_now(), stage="failed",
                               error=f"{type(e).__name__}: {e}"[:600], trace=traceback.format_exc()[-2000:])

    def _run_other(self, job: dict, fn) -> dict:
        self.update(job["id"], status="running", started_at=_now(), stage="starting", error=None)
        try:
            summary = fn(job, lambda s: self.update(job["id"], stage=s))
            return self.update(job["id"], status="done", finished_at=_now(), stage="done", summary=summary,
                               run_id=summary.get("run_id"))
        except Exception as e:
            log.warn(f"job {job['id']} failed: {type(e).__name__}: {e}")
            return self.update(job["id"], status="failed", finished_at=_now(), stage="failed",
                               error=f"{type(e).__name__}: {e}"[:600], trace=traceback.format_exc()[-2000:])

    def _franken(self, job: dict, stage) -> dict:
        from ..pipeline import franken_clip
        req = franken_clip.FrankenRequest.model_validate(job["options"])
        res = franken_clip.run(req, self.settings, on_stage=stage, mock=job.get("mock"))
        return {"run_id": res.run_id, "video": res.video, "seconds": res.duration, "errors": res.errors[:5]}

    def _pitch(self, job: dict, stage) -> dict:
        from ..monetization import trojan_horse
        o = job.get("options") or {}
        pack = trojan_horse.build_pack(job["ref"], o["target_name"], self.settings, mock=job.get("mock"),
                                       sender=o.get("sender"), variant=o.get("variant") or "B_headline",
                                       start=job.get("start"), end=job.get("end"),
                                       transcript_fixture=job.get("transcript_fixture"), on_stage=stage)
        return {"run_id": pack["run_id"], "pack_dir": pack["pack_dir"], "clips": len(pack["clips"]),
                "errors": pack.get("errors", [])[:5]}

    def drain(self) -> list[dict]:
        """Run every queued job now, in order (CLI batch mode)."""
        out = []
        while (job := self.next_queued()) is not None:
            out.append(self.run_job(job))
        return out

    def start_worker(self, poll_s: float = 2.0) -> None:
        if self._worker and self._worker.is_alive():
            return
        self.requeue_stale()

        def loop():
            while not self._stop.is_set():
                job = self.next_queued()
                if job is None:
                    self._stop.wait(poll_s)
                    continue
                self.run_job(job)

        self._worker = threading.Thread(target=loop, name="v2-queue", daemon=True)
        self._worker.start()

    def stop_worker(self) -> None:
        self._stop.set()
