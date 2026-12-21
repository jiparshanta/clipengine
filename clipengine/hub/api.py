"""HTTP routes of the posting hub inside the local ClipEngine app (webui.py delegates /hub* and /api/hub/* here).

Safety on a local server that holds account tokens:
* only requests whose Host is 127.0.0.1:PORT or localhost:PORT are answered (blocks DNS rebinding);
* every POST must carry the header X-ClipEngine-Hub: 1 and, if the browser sends an Origin, a local Origin
  (another website can't set that header without a CORS preflight, which this server never approves);
* tokens and app secrets are never sent back to the page.
"""
from __future__ import annotations

import html
import json
import os
import time
import urllib.parse
from pathlib import Path

from . import queue as Q, store
from .platforms import PostError, authorize_url, exchange, tiktok_creator_info

PAGES = {"/hub": "hub.html", "/hub/": "hub.html", "/hub.js": "hub.js", "/hub.css": "hub.css"}
STATE_TTL = 900
_pending: dict[str, dict] = {}     # OAuth state -> {app, verifier, redirect_uri, created}

APP_INFO = {
    "meta": {"label": "Meta (Instagram + Facebook Pages)", "id_label": "App ID", "secret_label": "App secret",
             "console": "https://developers.facebook.com/apps/", "platforms": ["instagram", "facebook"]},
    "tiktok": {"label": "TikTok", "id_label": "Client key", "secret_label": "Client secret",
               "console": "https://developers.tiktok.com/apps/", "platforms": ["tiktok"]},
    "google": {"label": "Google (YouTube)", "id_label": "OAuth client ID", "secret_label": "Client secret",
               "console": "https://console.cloud.google.com/apis/credentials", "platforms": ["youtube"]},
}


def host_ok(headers, port: int) -> bool:
    h = (headers.get("Host") or "").lower()
    return h in (f"127.0.0.1:{port}", f"localhost:{port}")


def post_ok(headers, port: int) -> str | None:
    if headers.get("X-ClipEngine-Hub") != "1":
        return "missing X-ClipEngine-Hub header"
    origin = headers.get("Origin")
    if origin and origin.lower() not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
        return "cross-site request refused"
    return None


def redirect_uri(app: str, port: int) -> str:
    return f"http://localhost:{port}/hub/callback/{app}/"


def _con():
    return Q.connect()


# ------------------------------------------------------------------ GET
def get(path: str, query: dict, port: int, out: Path, safe_run) -> tuple[int, str, bytes]:
    if path == "/api/hub/state":
        return _json(200, state(port, out))
    if path == "/api/hub/runs":
        return _json(200, {"ok": True, "runs": runs(out)})
    if path == "/api/hub/connect":
        app = (query.get("app") or [""])[0]
        creds = store.get_app(app) if app in store.APPS else None
        if not creds:
            return _json(400, {"ok": False, "error": "add this platform's app credentials first"})
        _gc()
        st = store.new_state()
        ru = redirect_uri(app, port)
        url, verifier = authorize_url(app, creds["client_id"], ru, st)
        _pending[st] = {"app": app, "verifier": verifier, "redirect_uri": ru, "created": time.time()}
        return _json(200, {"ok": True, "url": url, "redirect_uri": ru})
    if path == "/api/hub/tiktok_info":
        aid = (query.get("account") or [""])[0]
        try:
            a = store.get_account(aid)
            if a["platform"] != "tiktok":
                raise KeyError(aid)
            from .transport import MockTransport, Transport
            t = MockTransport() if a.get("demo") else Transport()
            info = tiktok_creator_info(t, store.get_token(aid))
        except KeyError:
            return _json(404, {"ok": False, "error": "unknown TikTok account"})
        except PostError as e:
            return _json(200, {"ok": False, "error": str(e)})
        return _json(200, {"ok": True, "info": info})
    if path.startswith("/hub/callback/"):
        params = {k: v[0] for k, v in query.items()}
        try:
            got = finish_oauth(path.strip("/").rsplit("/", 1)[-1], params)
            msg = "Connected: " + ", ".join(f"{x['name']} ({x['platform']})" for x in got)
            ok = True
        except (PostError, ValueError, KeyError) as e:
            msg, ok = f"Could not connect: {e}", False
        page = (f"<!doctype html><meta charset=utf-8><title>ClipEngine</title><body style='font:15px system-ui;"
                f"background:#0d0f13;color:#e8eaf0;padding:40px'><h2>{'Done' if ok else 'Not connected'}</h2>"
                f"<p>{html.escape(msg)}</p><p><a style='color:#9d87ff' href='/hub'>Back to the posting hub</a></p>")
        return 200, "text/html; charset=utf-8", page.encode()
    return _json(404, {"ok": False, "error": "not found"})


def state(port: int, out: Path) -> dict:
    con = _con()
    try:
        jobs = Q.list_jobs(con)
    finally:
        con.close()
    for j in jobs:
        try:
            rel = Path(j["file"]).resolve().relative_to(Path(out).resolve())
            j["preview"] = "/runs/" + "/".join(rel.parts)
        except ValueError:
            j["preview"] = None
        j.pop("file", None)
    apps = {}
    for app, info in APP_INFO.items():
        c = store.get_app(app)
        apps[app] = {**info, "configured": bool(c), "client_id": (c or {}).get("client_id"),
                     "redirect_uri": redirect_uri(app, port)}
    return {"ok": True, "dry_run": store.global_dry_run(), "encryption": store.encryption_status(), "apps": apps,
            "accounts": [store.public_account(a) for a in store.accounts()], "jobs": jobs, "limits": store.LIMITS,
            "now": time.time()}


def runs(out: Path, limit: int = 40) -> list[dict]:
    res = []
    if not Path(out).is_dir():
        return res
    dirs = sorted((d for d in Path(out).iterdir() if (d / "scores.json").exists()),
                  key=lambda d: d.stat().st_mtime, reverse=True)[:limit]
    for d in dirs:
        try:
            data = json.loads((d / "scores.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        clips = []
        for row in data.get("clips") or []:
            if not row.get("path"):
                continue
            vs = row.get("versions") or [{"v": 1, "path": row["path"], "message": "original"}]
            clips.append({"clip": Path(row["path"]).stem, "title": row.get("title") or "",
                          "rank": row.get("rank"), "compliance": (row.get("compliance") or {}).get("status"),
                          "current": row.get("version") or len(vs),
                          "versions": [{"v": x["v"], "message": x.get("message") or "", "file": Path(x["path"]).name}
                                       for x in vs],
                          "exports": sorted(x.get("account") for x in row.get("account_exports") or []
                                            if x.get("account"))})
        res.append({"run": d.name, "title": data.get("title") or d.name, "campaign": data.get("campaign") or "",
                    "clips": clips, "plan": (d / "post_plan.json").exists()})
    return res


# ------------------------------------------------------------------ OAuth callback
def finish_oauth(app: str, params: dict, transport=None) -> list[dict]:
    if app not in store.APPS:
        raise ValueError("unknown platform")
    if params.get("error"):
        raise ValueError(params.get("error_description") or params.get("error"))
    st = params.get("state") or ""
    p = _pending.pop(st, None)
    if not p or p["app"] != app or time.time() - p["created"] > STATE_TTL:
        raise ValueError("this sign-in link expired or was not started here; press Connect again")
    code = params.get("code")
    if not code:
        raise ValueError("the platform sent no authorization code")
    creds = store.get_app(app)
    if not creds:
        raise ValueError("app credentials are missing")
    from .transport import Transport
    found = exchange(app, creds, code, p["redirect_uri"], p["verifier"], transport or Transport())
    out = []
    for f in found:
        a = store.upsert_account(f["platform"], f["remote_id"], f["name"], f["token"], extra=f["extra"])
        out.append({"id": a["id"], "name": a["name"], "platform": a["platform"]})
    return out


def _gc():
    now = time.time()
    for k in [k for k, v in _pending.items() if now - v["created"] > STATE_TTL]:
        _pending.pop(k, None)


# ------------------------------------------------------------------ POST
def post(path: str, body: dict, port: int, out: Path, safe_run) -> tuple[int, dict]:
    try:
        return _post(path, body, port, out, safe_run)
    except (ValueError, KeyError, PostError) as e:
        return 400, {"ok": False, "error": str(e).strip("'\"")}


def _post(path, body, port, out, safe_run):
    if path == "/api/hub/app":
        app = str(body.get("app") or "")
        if body.get("remove"):
            store.remove_app(app)
        else:
            store.set_app(app, str(body.get("client_id") or ""), str(body.get("client_secret") or ""))
        return 200, {"ok": True}
    if path == "/api/hub/callback":   # paste the address the browser landed on, if the redirect didn't reach us
        u = urllib.parse.urlsplit(str(body.get("url") or ""))
        params = dict(urllib.parse.parse_qsl(u.query))
        app = u.path.strip("/").rsplit("/", 1)[-1] if u.path.startswith("/hub/callback/") else str(body.get("app"))
        return 200, {"ok": True, "connected": finish_oauth(app, params)}
    if path == "/api/hub/account":
        aid = str(body.get("id") or "")
        if body.get("remove"):
            store.remove_account(aid)
            return 200, {"ok": True}
        a = store.update_settings(aid, body.get("settings") or {}, body.get("brand"))
        return 200, {"ok": True, "account": store.public_account(a)}
    if path == "/api/hub/dry_run":
        store.set_global_dry_run(bool(body.get("on")))
        return 200, {"ok": True, "dry_run": store.global_dry_run()}
    if path == "/api/hub/demo":
        return 200, {"ok": True, "accounts": add_demo_accounts()}
    if path == "/api/hub/schedule":
        run = safe_run(str(body.get("run") or ""))
        if not run:
            raise ValueError("pick a run")
        ids = [str(x) for x in body.get("accounts") or []]
        if not ids:
            raise ValueError("pick at least one account")
        v = body.get("version")
        clip = Q.clip_info(run, str(body.get("clip") or ""), int(v) if v not in (None, "") else None)
        con = _con()
        try:
            res = Q.schedule(con, clip, ids, body.get("when") or "auto", body.get("tiktok") or None)
        finally:
            con.close()
        Q.start_worker()
        return 200, {"ok": True, **res}
    if path == "/api/hub/import_plan":
        run = safe_run(str(body.get("run") or ""))
        if not run or not (run / "post_plan.json").exists():
            raise ValueError("this run has no post_plan.json; make one with `clipengine plan`")
        con = _con()
        try:
            res = Q.import_plan(con, run / "post_plan.json", body.get("tiktok") or None)
        finally:
            con.close()
        Q.start_worker()
        return 200, {"ok": True, **res}
    if path == "/api/hub/job":
        con = _con()
        try:
            j = Q.act(con, str(body.get("id") or ""), str(body.get("action") or ""))
        finally:
            con.close()
        Q.start_worker()
        return 200, {"ok": True, "job": {k: j[k] for k in ("id", "status", "post_at")}}
    if path == "/api/hub/tick":
        if body.get("wait"):
            con = _con()
            try:
                done = Q.tick(con)
            finally:
                con.close()
            return 200, {"ok": True, "finished": len(done)}
        Q.tick_soon()
        return 200, {"ok": True, "started": True}
    return 404, {"ok": False, "error": "not found"}


def add_demo_accounts() -> list[dict]:
    """Four pretend accounts that post to the built-in mock APIs, so the whole flow can be tried with no
    developer apps and nothing leaving the computer."""
    made = []
    for plat, rid, name, extra in (("instagram", "17841400000000001", "@demo.clips (demo)", {"page_id": "1001"}),
                                   ("facebook", "1001", "Demo Clips Page (demo)", {"kind": "page"}),
                                   ("tiktok", "mock-open-id", "Demo TikTok (demo)", {"username": "democlips"}),
                                   ("youtube", "UCmockchannel00000000001", "Demo Shorts (demo)", {})):
        a = store.upsert_account(plat, rid, name, {"access_token": f"demo-{plat}", "expires_at": None}, brand="demo",
                                 extra=extra, demo=True)
        if plat == "youtube" and a["settings"].get("made_for_kids") is None:
            store.update_settings(a["id"], {"made_for_kids": False})
        made.append(a["id"])
    return made


def _json(status: int, obj) -> tuple[int, str, bytes]:
    return status, "application/json; charset=utf-8", json.dumps(obj).encode()


def worker_enabled() -> bool:
    return os.environ.get("CLIPENGINE_HUB_WORKER", "1") != "0"
