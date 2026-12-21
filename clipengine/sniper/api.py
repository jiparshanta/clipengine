"""HTTP routes of the campaign sniper inside the local ClipEngine app (webui.py delegates /sniper* and /api/sniper/*).

Same guards as the posting hub: only Host 127.0.0.1:PORT / localhost:PORT is answered, and every POST needs the
header X-ClipEngine-Sniper: 1 and, when the browser sends one, a local Origin. The Google API key is never sent back.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from . import mock as M, sources as S, store as T, watch as W
from .fetch import SourceError

PAGES = {"/sniper": "sniper.html", "/sniper/": "sniper.html", "/sniper.js": "sniper.js", "/sniper.css": "sniper.css"}
HEADER = "X-ClipEngine-Sniper"


def host_ok(headers, port: int) -> bool:
    h = (headers.get("Host") or "").lower()
    return h in (f"127.0.0.1:{port}", f"localhost:{port}")


def post_ok(headers, port: int) -> str | None:
    if headers.get(HEADER) != "1":
        return f"missing {HEADER} header"
    origin = headers.get("Origin")
    if origin and origin.lower() not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
        return "cross-site request refused"
    return None


def _source_view(s: dict) -> dict:
    meta = s.get("meta") or {}
    return {k: s[k] for k in ("id", "kind", "url", "interval_s", "last_check", "next_check", "status", "last_error",
                              "fails", "items_seen")} | {
        "label": T.kind_label(s["kind"]),
        "title": meta.get("channel_title") or meta.get("title") or "",
        "feed": meta.get("type") == "feed"}


def _run_view(r: dict, out: Path, safe_run) -> dict:
    v = {k: r.get(k) for k in ("id", "item_key", "url", "title", "status", "reason", "created", "started", "finished",
                               "exit_code", "found_after_s")}
    v["cmd"] = " ".join(r["cmd"]) if r.get("cmd") else None
    v["log_tail"] = (r.get("log_tail") or "")[-1500:]
    v["review"] = None
    if r.get("run_dir"):
        p = Path(r["run_dir"])
        run = safe_run(p.name) if p.is_absolute() else None
        if run and (run / "review.html").exists():
            v["review"] = f"/runs/{run.name}/review.html"
    return v


def state(con, out: Path, safe_run, briefs: Path) -> dict:
    camps = []
    for c in T.campaigns(con):
        rc = T.rule_changes(con, c["id"], 5)
        camps.append({**{k: c[k] for k in ("id", "name", "n", "flags", "caption", "mode", "max_age_h", "backfill",
                                            "include", "exclude", "min_minutes", "max_minutes", "hold_on_rules",
                                            "rules_pending", "paused", "demo")},
                      "brief": Path(c["brief"]).name if c.get("brief") else None,
                      "sources": [_source_view(s) for s in T.sources_of(con, c["id"])],
                      "runs": [_run_view(r, out, safe_run) for r in T.runs(con, 25, c["id"])],
                      "rule_changes": rc, "suggestions": T.suggestions(con, c["id"])})
    has_demo = any(c["demo"] for c in camps)
    return {"now": time.time(), "summary": W.summary(con), "key_set": bool(T.google_key(con)),
            "key_from_env": bool(__import__("os").environ.get("CLIPENGINE_GOOGLE_API_KEY")),
            "campaigns": camps, "events": T.events(con, 60),
            "briefs": sorted(p.name for p in briefs.glob("*.y*ml")) if briefs.exists() else [],
            "captions": list(T.CAPTIONS), "flags": list(T.FLAGS),
            "intervals": {k: {"default_min": v[0] // 60, "floor_min": v[1] // 60} for k, v in S.INTERVALS.items()},
            "demo_world": {"youtube": len(M.world().youtube), "drops": M.world().drops} if has_demo else None}


def _poll_soon(sid: str | None = None) -> None:
    """Poll now in the background (a source can take a few seconds per request because of the per-host gap)."""
    def go():
        con = T.connect()
        try:
            if sid:
                W.check_now(con, sid)
            W.tick(con, start_runs=True)
        finally:
            con.close()
    threading.Thread(target=go, name="clipengine-sniper-now", daemon=True).start()


def post(con, path: str, body: dict, briefs: Path, background: bool = True) -> tuple[int, dict]:
    try:
        if path == "/api/sniper/campaign/add":
            urls = [str(x).strip() for x in (body.get("sources") or []) if str(x).strip()][:10]
            for u in urls:      # refuse the whole campaign before anything is saved if one address can't be watched
                S.classify(u)
            c = T.add_campaign(con, body, briefs)
            for u in urls:
                T.add_source(con, c["id"], u)
            if background:
                _poll_soon()
            return 200, {"ok": True, "campaign": c["id"]}
        if path == "/api/sniper/campaign/update":
            T.update_campaign(con, str(body.get("id")), {k: v for k, v in body.items() if k != "id"}, briefs)
            return 200, {"ok": True}
        if path == "/api/sniper/campaign/remove":
            T.remove_campaign(con, str(body.get("id")))
            return 200, {"ok": True}
        if path == "/api/sniper/source/add":
            s = T.add_source(con, str(body.get("campaign")), str(body.get("url") or ""), body.get("interval_min"))
            if background:
                _poll_soon(s["id"])
            return 200, {"ok": True, "source": s["id"], "kind": s["kind"]}
        if path == "/api/sniper/source/remove":
            T.remove_source(con, str(body.get("id")))
            return 200, {"ok": True}
        if path == "/api/sniper/source/check":
            sid = str(body.get("id"))
            if not T.source(con, sid):
                return 404, {"ok": False, "error": "no such source"}
            W.check_now(con, sid)
            if background:
                _poll_soon(sid)
            return 200, {"ok": True}
        if path == "/api/sniper/check-all":
            for s in T.sources_of(con):
                if s["status"] != "paused":
                    T.update_source(con, s["id"], next_check=0)
            if background:
                _poll_soon()
            return 200, {"ok": True}
        if path == "/api/sniper/rules/ack":
            n = W.ack_rules(con, str(body.get("campaign")))
            if background and n:
                _poll_soon()
            return 200, {"ok": True, "released": n}
        if path == "/api/sniper/run/act":
            r = W.act(con, str(body.get("id")), str(body.get("action")))
            if background and r["status"] == "queued":
                _poll_soon()
            return 200, {"ok": True, "status": r["status"]}
        if path == "/api/sniper/clip-once":
            r = W.clip_once(con, str(body.get("campaign")), str(body.get("url") or ""))
            if background:
                _poll_soon()
            return 200, {"ok": True, "run": r["id"], "status": r["status"]}
        if path == "/api/sniper/suggestion/dismiss":
            with T._lock:
                con.execute("UPDATE suggestions SET dismissed=1 WHERE campaign_id=? AND url=?",
                            (str(body.get("campaign")), str(body.get("url"))))
                con.commit()
            return 200, {"ok": True}
        if path == "/api/sniper/key":
            T.set_google_key(str(body.get("key") or "").strip() or None)
            for s in T.sources_of(con):   # sources that stopped for want of a key get another try
                if s["status"] == "paused" and "API key" in (s.get("last_error") or ""):
                    W.check_now(con, s["id"])
            return 200, {"ok": True, "key_set": bool(T.google_key(con))}
        if path == "/api/sniper/demo/add":
            c = M.add_demo(con)
            if background:
                _poll_soon()
            return 200, {"ok": True, "campaign": c["id"]}
        if path == "/api/sniper/demo/drop":
            w = M.world()
            res = w.advance()
            for c in T.campaigns(con):
                if c["demo"]:
                    for s in T.sources_of(con, c["id"]):
                        W.check_now(con, s["id"])
            if background:
                _poll_soon()
            return 200, {"ok": True, **res}
    except (ValueError, SourceError) as e:
        return 400, {"ok": False, "error": str(e)}
    return 404, {"ok": False, "error": "unknown sniper route"}


def get(con, path: str, out: Path, safe_run, briefs: Path) -> tuple[int, dict]:
    if path == "/api/sniper/state":
        return 200, state(con, out, safe_run, briefs)
    return 404, {"ok": False, "error": "unknown sniper route"}


def dumps(obj) -> bytes:
    return json.dumps(obj, default=str).encode()
